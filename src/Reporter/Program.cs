using System.Numerics;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Xml;
using RealityDismo.Csfd;

namespace Reports;

public record PartitionConfig(int Repositories, int Branches, int RefreshDays = 7);
public record PageMetadata(string Url, DateTimeOffset AttemptedAt, int? Status, string ContentType,
    bool Success, string? Error, int BodyBytes, int Partition, DateTimeOffset? RemovedFromSitemapAt = null,
    DateTimeOffset? LastAttemptAt = null, int? LastAttemptStatus = null, string? LastAttemptError = null);
public static class Report
{
    public static int Partition(string url, int count) =>
        (int)(new BigInteger(SHA256.HashData(Encoding.UTF8.GetBytes(url)), isUnsigned:true, isBigEndian:true) % count);
    public static string Filename(string url) => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(url))).ToLowerInvariant()+".html";
    public static string Comment(PageMetadata metadata) =>
        "<!-- report-metadata: " + JsonSerializer.Serialize(metadata, JsonOptions)
            .Replace("-", "\\u002d", StringComparison.Ordinal) + " -->\n";
    public static readonly JsonSerializerOptions JsonOptions = new() { PropertyNamingPolicy=JsonNamingPolicy.CamelCase, PropertyNameCaseInsensitive=true };

    public static IEnumerable<string> SelectUrls(string directory, int partition, int count)
    {
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var file in Directory.EnumerateFiles(directory,"*.xml").Order(StringComparer.Ordinal))
        {
            using var reader = XmlReader.Create(file, new XmlReaderSettings { DtdProcessing=DtdProcessing.Prohibit, XmlResolver=null });
            while (reader.Read())
            {
                if(reader.NodeType != XmlNodeType.Element || reader.LocalName != "url") continue;
                using var subtree=reader.ReadSubtree();
                while(subtree.Read())
                {
                    if(subtree.NodeType != XmlNodeType.Element || subtree.LocalName != "loc") continue;
                    var url=subtree.ReadElementContentAsString().Trim();
                    if (!Uri.TryCreate(url,UriKind.Absolute,out var uri) || uri.Scheme is not ("http" or "https"))
                        throw new InvalidDataException("Invalid sitemap URL");
                    if(Partition(url,count)==partition && seen.Add(url)) yield return url;
                }
            }
        }
    }
    public static async Task Save(string directory, string url, FetchResult result, int partition)
    {
        var metadata=new PageMetadata(url,DateTimeOffset.UtcNow,result.Status,result.ContentType,
            result.Error is null,result.Error,result.Body?.Length ?? 0,partition);
        await using var output=File.Create(Path.Combine(directory,Filename(url)));
        await output.WriteAsync(Encoding.UTF8.GetBytes(Comment(metadata)));
        if(result.Body is not null) await output.WriteAsync(result.Body);
    }

    public static PageMetadata? ReadMetadata(string path)
    {
        if (!File.Exists(path)) return null;
        using var reader = new StreamReader(path, Encoding.UTF8, detectEncodingFromByteOrderMarks: false);
        var line = reader.ReadLine();
        const string prefix = "<!-- report-metadata: ";
        if (line is null || !line.StartsWith(prefix, StringComparison.Ordinal) || !line.EndsWith(" -->", StringComparison.Ordinal)) return null;
        try { return JsonSerializer.Deserialize<PageMetadata>(line[prefix.Length..^4], JsonOptions); }
        catch (JsonException) { return null; }
    }
    public static async Task UpdateMetadata(string path, PageMetadata metadata)
    {
        var bytes = await File.ReadAllBytesAsync(path);
        var boundary = Array.IndexOf(bytes, (byte)'\n');
        if (boundary < 0) throw new InvalidDataException("Missing metadata line");
        await using var output = File.Create(path);
        await output.WriteAsync(Encoding.UTF8.GetBytes(Comment(metadata)));
        await output.WriteAsync(bytes.AsMemory(boundary + 1));
    }
    public static async Task<ReportSummary> Run(string directory, int repository, int branch, string sourceCommit,
        Func<string, CancellationToken, Task<FetchResult>> fetch, CrawlStatisticsFeature statistics, CancellationToken cancellation = default)
    {
        var config = JsonSerializer.Deserialize<PartitionConfig>(File.ReadAllText(Path.Combine(directory,"config.json")),JsonOptions)!;
        if (config.RefreshDays < 1 || config.Repositories < 1 || config.Branches < 1 || repository < 1 || repository > config.Repositories || branch < 1 || branch > config.Branches)
            throw new InvalidDataException("Invalid partition configuration");
        var count = checked(config.Repositories * config.Branches);
        var partition = (repository - 1) * config.Branches + branch - 1;
        var started = DateTimeOffset.UtcNow;
        var urls = SelectUrls(Path.Combine(directory,"sitemap"),partition,count).ToHashSet(StringComparer.Ordinal);
        var pages = Path.Combine(directory,"pages"); Directory.CreateDirectory(pages);
        var summary = new ReportSummary(partition,urls.Count) { SourceCommit = sourceCommit, Repository = repository, Branch = branch };
        foreach (var path in Directory.EnumerateFiles(pages,"*.html"))
        {
            cancellation.ThrowIfCancellationRequested();
            var metadata = ReadMetadata(path);
            if (metadata is null) continue;
            if (!urls.Contains(metadata.Url))
            {
                summary.Removed++;
                if (metadata.RemovedFromSitemapAt is null)
                    await UpdateMetadata(path,metadata with { RemovedFromSitemapAt = DateTimeOffset.UtcNow });
            }
            else if (metadata.RemovedFromSitemapAt is not null)
                await UpdateMetadata(path,metadata with { RemovedFromSitemapAt = null });
        }
        var last = started;
        foreach (var url in urls.Order(StringComparer.Ordinal))
        {
            cancellation.ThrowIfCancellationRequested();
            var metadata = ReadMetadata(Path.Combine(pages,Filename(url)));
            if (metadata?.Url == url && metadata.Success && metadata.Status is >= 200 and < 300 && metadata.BodyBytes > 0
                && metadata.AttemptedAt > started.AddDays(-config.RefreshDays))
            {
                summary.Skipped++;
                continue;
            }
            // One logical attempt per URL per run, including previously failed pages.
            var result = await fetch(url,cancellation);
            if (result.Error is not null && metadata?.Success == true && metadata.Status is >= 200 and < 300 && metadata.BodyBytes > 0)
                await UpdateMetadata(Path.Combine(pages,Filename(url)),metadata with {
                    LastAttemptAt = DateTimeOffset.UtcNow, LastAttemptStatus = result.Status, LastAttemptError = result.Error });
            else
                await Save(pages,url,result,partition);
            summary.Add(url,result);
            if (DateTimeOffset.UtcNow-last >= TimeSpan.FromMinutes(1)) { Log(); last=DateTimeOffset.UtcNow; }
        }
        Log();
        await File.WriteAllTextAsync(Path.Combine(directory,"README.md"),
            summary.Render(started,DateTimeOffset.UtcNow,statistics.DownloadBytes,statistics.UploadBytes),cancellation);
        return summary;
        void Log() => Console.WriteLine($"Report totals: partition={partition}/{count}; skipped={summary.Skipped}; successful={summary.Successful}; failed={summary.Failed}; assigned={urls.Count}; download_bytes={statistics.DownloadBytes}; upload_bytes={statistics.UploadBytes}");
    }
    public static async Task<int> Main(string[] args)
    {
        if(args.Length == 2 && args[0] == "sitemap") { await SkTorrent.MainDiscover(Path.GetFullPath(args[1])); return 0; }
        if(args.Length != 4) throw new ArgumentException("Expected directory, repository number, branch number and main commit");
        var statistics = new CrawlStatisticsFeature();
        var proxyUrl = Environment.GetEnvironmentVariable("PROXY_URL");
        using var fetcher = new CrawlFetcher(handler: () => CrawlTransport.CreateHandler(statistics, proxyUrl), statistics:statistics);
        using var stop = new CancellationTokenSource();
        Console.CancelKeyPress += (_,e) => { e.Cancel=true; stop.Cancel(); };
        await Run(Path.GetFullPath(args[0]),int.Parse(args[1]),int.Parse(args[2]),args[3],async (url,ct) => SkTorrent.ValidateDetail(url,await fetcher.Fetch(url,ct)),statistics,stop.Token);
        return 0;
    }
}
