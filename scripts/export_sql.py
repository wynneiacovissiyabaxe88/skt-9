"""Export stored HTML only; never request the original website."""
import argparse
import base64
import gzip
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.values = {}
        self.active = {}

    def handle_starttag(self, tag, attrs):
        for capture in self.active.values():
            if capture[0] == tag:
                capture[1] += 1
        classes = dict(attrs).get('class', '').split()
        key = tag if tag in ('h1', 'title') else 'rating' if 'film-rating-average' in classes else None
        if key and key not in self.values and key not in self.active:
            self.active[key] = [tag, 1, []]

    def handle_endtag(self, tag):
        for key, capture in list(self.active.items()):
            if capture[0] == tag:
                capture[1] -= 1
                if capture[1] == 0:
                    self.values[key] = ' '.join(''.join(capture[2]).split())
                    del self.active[key]

    def handle_data(self, data):
        for capture in self.active.values():
            capture[2].append(data)


def parse_page(raw):
    first, separator, body = raw.partition(b'\n')
    prefix = b'<!-- report-metadata: '
    if not separator or not first.startswith(prefix) or not first.rstrip().endswith(b'-->'):
        raise ValueError('Missing report metadata')
    metadata = json.loads(first[len(prefix):].rstrip()[:-3])
    if metadata.get('removedFromSitemapAt'):
        return None, 'removed'
    if not metadata.get('success') or not 200 <= (metadata.get('status') or 0) < 300 or not body.strip():
        return None, 'failed'
    url = metadata.get('url')
    if not isinstance(url, str) or not url.startswith(('https://', 'http://')):
        raise ValueError('Missing or invalid URL')
    parser = PageParser()
    parser.feed(body.decode('utf-8-sig'))
    title = parser.values.get('h1') or parser.values.get('title') or None
    rating = parser.values.get('rating', '')
    match = re.fullmatch(r'(\d{1,3})\s*%', rating)
    percent = int(match[1]) if match else None
    if percent is not None and not 0 <= percent <= 100:
        raise ValueError('Rating outside 0..100')
    return (url, title, percent), 'exported'


def quote(value):
    if value is None:
        return 'NULL'
    if isinstance(value, int):
        return str(value)
    return "'" + value.replace('\x00', '').replace("'", "''") + "'"


def write_rows(output, rows):
    if rows:
        output.write('INSERT INTO pages (url, title, rating_percent) VALUES\n')
        output.write(',\n'.join('(' + ', '.join(map(quote, row)) + ')' for row in rows))
        output.write('\nON CONFLICT (url) DO UPDATE SET title = EXCLUDED.title, rating_percent = EXCLUDED.rating_percent;\n')


def git(directory, *args):
    return subprocess.check_output(['git', '-C', str(directory), *args], text=True).strip()


def read_pages(directory, commit):
    entries = subprocess.check_output(['git', '-C', str(directory), 'ls-tree', '-r', '-z', commit, '--', 'pages/'])
    # One persistent local Git process per branch; no network or working tree.
    process = subprocess.Popen(['git', '-C', str(directory), 'cat-file', '--batch'],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        for entry in entries.split(b'\0'):
            if not entry:
                continue
            info, name = entry.split(b'\t', 1)
            _, kind, oid = info.split()
            if kind != b'blob' or not name.endswith(b'.html'):
                continue
            process.stdin.write(oid + b'\n')
            process.stdin.flush()
            header = process.stdout.readline().split()
            if len(header) != 3 or header[1] != b'blob':
                raise RuntimeError('Invalid git cat-file response')
            size = int(header[2])
            raw = process.stdout.read(size)
            if len(raw) != size or process.stdout.read(1) != b'\n':
                raise RuntimeError('Truncated git blob')
            yield name.decode('utf-8'), raw
        process.stdin.close()
        if process.wait() != 0:
            raise RuntimeError('git cat-file failed')
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()


def available_branches(directory, expected):
    refs = git(directory, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/remotes/origin/')
    heads = {ref.removeprefix('refs/remotes/origin/'): oid
             for ref, oid in (line.split() for line in refs.splitlines())}
    return {branch: heads[branch] for branch in expected if branch in heads}


def export(owner, repository, branches, output_dir):
    token = os.environ.get('REPORT_TOKEN', '')
    if token:
        auth = base64.b64encode(('x-access-token:' + token).encode()).decode()
        os.environ.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.https://github.com/.extraheader',
                          GIT_CONFIG_VALUE_0='AUTHORIZATION: basic ' + auth)
    os.environ['GIT_TERMINAL_PROMPT'] = '0'
    remote = f'https://github.com/{owner}/{repository}.git'
    expected = [f'part-{i:04d}' for i in range(1, branches + 1)]
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = {'repository': f'{owner}/{repository}', 'exported': 0, 'failed': 0, 'removed': 0, 'branches': []}
    target = output_dir / f'{repository}.sql.gz'
    with tempfile.TemporaryDirectory(prefix='sql-export-', dir=os.environ.get('RUNNER_TEMP')) as temporary:
        directory = Path(temporary) / 'repository'
        subprocess.run(['git', 'clone', '--depth=1', '--no-single-branch', '--no-checkout',
                        '--no-tags', remote, str(directory)], check=True)
        heads = available_branches(directory, expected)
        summary['expectedBranches'] = len(expected)
        summary['availableBranches'] = len(heads)
        summary['missingBranches'] = [branch for branch in expected if branch not in heads]
        if summary['missingBranches']:
            print('Exporting available branches; missing: ' + ', '.join(summary['missingBranches']), flush=True)
        with gzip.open(target, 'wt', encoding='utf-8', newline='\n') as output:
            output.write("-- PostgreSQL export of stored HTML\nSET client_encoding = 'UTF8';\nSET standard_conforming_strings = on;\nBEGIN;\n")
            output.write('CREATE TABLE IF NOT EXISTS pages (url text PRIMARY KEY, title text, rating_percent integer CHECK (rating_percent BETWEEN 0 AND 100));\n')
            for branch in heads:
                counts = {'branch': branch, 'commit': heads[branch], 'exported': 0, 'failed': 0, 'removed': 0}
                rows = []
                for name, raw in read_pages(directory, heads[branch]):
                    try:
                        row, status = parse_page(raw)
                    except Exception as error:
                        raise ValueError(f'{repository}/{branch}/{name}: {error}') from error
                    counts[status] += 1
                    if row is not None:
                        rows.append(row)
                    if len(rows) == 500:
                        write_rows(output, rows)
                        rows.clear()
                write_rows(output, rows)
                summary['branches'].append(counts)
                for key in ('exported', 'failed', 'removed'):
                    summary[key] += counts[key]
                print(json.dumps(counts), flush=True)
            output.write('COMMIT;\n')
    summary['sha256'] = hashlib.sha256(target.read_bytes()).hexdigest()
    summary['bytes'] = target.stat().st_size
    (output_dir / f'{repository}.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in summary.items() if key != 'branches'}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--owner', required=True)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--branches', type=int, default=100)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    export(args.owner, args.repository, args.branches, args.output)
