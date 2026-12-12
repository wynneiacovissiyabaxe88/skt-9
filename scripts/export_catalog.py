"""Compact, versioned catalogue export from stored Git HTML. No origin HTTP requests."""
import argparse,base64,gzip,hashlib,html,json,os,re,subprocess,tempfile
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).parent))
from export_sql import read_pages,available_branches

SCHEMA=1
VIDEO=re.compile(r'\.(?:mkv|mp4|avi|m4v|mov|wmv|mpg|mpeg|ts|m2ts|vob|webm)$',re.I)
CATEGORIES={1,3,5,14,15,16,17,19,20,28,29,31,42,43,44}
def clean(s):return ' '.join(html.unescape(re.sub(r'<[^>]*>',' ',s)).split())
def attr(tag,name):
 m=re.search(r'\b'+re.escape(name)+r'''\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))''',tag,re.I)
 return html.unescape(next((v for v in m.groups() if v is not None),'')) if m else ''
def block(s,tag,cls):
 m=re.search(r'<'+tag+r'''\b[^>]*class=["'][^"']*\b'''+re.escape(cls)+r'''\b[^"']*["'][^>]*>(.*?)</'''+tag+'>',s,re.S|re.I)
 return m[1] if m else ''
def film_id(url):
 if not re.search(r'(?:^|/)film/',url):return None
 ids=re.findall(r'/(\d+)(?:-|/|$)',url);return int(ids[-1]) if ids else None
def metadata(raw):
 first,_,body=raw.partition(b'\n');prefix=b'<!-- report-metadata: '
 if not first.startswith(prefix):raise ValueError('Missing report metadata')
 m=json.loads(first[len(prefix):].rstrip()[:-3])
 if m.get('removedFromSitemapAt'):return m,None,'removed'
 if not m.get('success') or not 200<=int(m.get('status') or 0)<300 or not body.strip():return m,None,'failed'
 return m,body.decode('utf-8-sig',errors='replace'),'exported'
def csfd(m,s):
 url=m['url'];cid=film_id(url)
 if not cid:return None
 profile=re.search(r'''data-recent-profile='([^']+)' ''',s+' ',re.X)
 data=json.loads(html.unescape(profile[1])) if profile else {}
 typ=data.get('type_translation') or clean(block(s,'span','type')).strip('()') or 'film'
 h=re.search(r'<h1\b[^>]*>(.*?)</h1>',s,re.S|re.I)
 title=clean(h[1]) if h else data.get('value')
 if not title:raise ValueError('Missing film title')
 rating=clean(block(s,'div','film-rating-average'));rm=re.fullmatch(r'(\d{1,3})\s*%',rating)
 rating=int(rm[1]) if rm else None
 if rating is not None and not 0<=rating<=100:raise ValueError('Invalid rating')
 ids=[int(x) for x in re.findall(r'/(\d+)(?:-|/)',url)]
 parents=[]
 for link in re.findall(r'<a\b[^>]*>',block(s,'div','film-series-content'),re.I):
  pid=film_id(attr(link,'href'))
  if pid and pid!=cid and pid not in parents:parents.append(pid)
 code=re.search(r'\((?:S(\d+))?E(\d+)\)',title,re.I)
 season=int(code[1]) if code and code[1] else None;episode=int(code[2]) if code else None
 if not season and typ in ['série','season']:
  sm=re.search(r'(?:Season|Série)\s+(\d+)',title,re.I);season=int(sm[1]) if sm else None
 aliases=[]
 for li in re.findall(r'<li\b[^>]*>(.*?)</li>',block(s,'ul','film-names'),re.S):
  value=clean(li.split('<span')[0])
  if value and value!=title and value not in aliases:aliases.append(value)
 genres=block(s,'div','genres');genres=re.sub(r'<span\b[^>]*class="bullet"[^>]*>.*?</span>','|',genres,flags=re.S)
 genres=[v.strip() for v in clean(genres).split('|') if v.strip()]
 poster=None
 for tag in re.findall(r'<script\b[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',s,re.S):
  try:
   obj=json.loads(tag)
   if isinstance(obj,dict):poster=obj.get('image');break
  except ValueError:pass
 if not isinstance(poster,str) or 'empty-image' in poster:poster=None
 if poster and poster.startswith('//'):poster='https:'+poster
 result=dict(id=cid,url=url,title=re.sub(r'\s*\((?:S\d+)?E\d+\)$','',title),rating=rating,kind=typ,year=data.get('year'),parent_id=parents[-1] if parents else (ids[0] if len(ids)>1 else None),series_id=parents[0] if parents else (ids[0] if len(ids)>1 else None),season=season,episode=episode,aliases=aliases,genres=genres,poster=poster if not episode else None)
 return {k:v for k,v in result.items() if v is not None and v!=[]}
def skt_files(s):
 """Preserve zero-based torrent order BEFORE filtering non-video rows."""
 fm=re.search(r"<div\b[^>]*id=[\"']files[\"'][^>]*>(.*?)</div>",s,re.S|re.I)
 if not fm:return []
 files=[];index=0
 for tr in re.split(r'<tr\b[^>]*>',fm[1],flags=re.I)[1:]:
  cells=re.findall(r'<td\b[^>]*>(.*?)</td>',tr,re.S|re.I)
  if not cells:continue
  values=[clean(c) for c in cells]
  if values==['Nazov','Velkost']:continue
  if len(values)!=2 or not re.fullmatch(r'[\d.,\s]+\s*(?:B|KB|MB|GB|TB|KiB|MiB|GiB|TiB)',values[1],re.I):
   raise ValueError('Unrecognized file-table row; cannot preserve torrent indices')
  if VIDEO.search(values[0]):files.append({'path':values[0],'file_index':index,'size_label':values[1]})
  index+=1
 return files

def skt(m,s):
 cat=re.search(r'Kateg(?:ó|o)ria:</td>\s*<td\b[^>]*>\s*<a\b[^>]*category=(\d+)[^>]*>(.*?)</a>',s,re.S|re.I)
 if not cat or int(cat[1]) not in CATEGORIES:return None
 title=None
 for tag in re.findall(r'<meta\b[^>]*>',s,re.I):
  if attr(tag,'property')=='og:title':title=attr(tag,'content');break
 date=re.search(r'''itemprop\s*=\s*["']datePublished["'][^>]*>([^<]+)''',s,re.I)
 if not title or not date:raise ValueError('Missing title/date')
 links=[];primary=[]
 for tag in re.findall(r'<a\b[^>]*>',s,re.I):
  href=attr(tag,'href')
  if re.search(r'csfd\.(?:cz|sk)/film/',href,re.I):
   cid=film_id(href)
   if cid and cid not in links:links.append(cid)
   if cid and attr(tag,'itemprop')=='sameAs' and cid not in primary:primary.append(cid)
 files=skt_files(s)
 match=re.search(r'[?&]id=([0-9a-f]{40})',m['url'],re.I)
 if not match:raise ValueError('Invalid torrent hash')
 peers=re.search(r'Seed\s*:\s*([\d\s,]+)\s*,\s*Leech\s*:\s*([\d\s,]+)',clean(s),re.I)
 seeds=int(re.sub(r'\D','',peers[1])) if peers else None
 leeches=int(re.sub(r'\D','',peers[2])) if peers else None
 return dict(seeds=seeds,leeches=leeches,id=match[1].lower(),url=m['url'],title=title,added=date[1].strip(),category=int(cat[1]),csfd_ids=primary,other_csfd_ids=[x for x in links if x not in primary],files=files,observed_at=m.get('attemptedAt'))
def export(owner,repository,branches,output,source,local=None):
 output.mkdir(parents=True,exist_ok=True);target=output/(repository+'.jsonl.gz');summary=dict(schema=SCHEMA,source=source,repository=f'{owner}/{repository}',exported=0,failed=0,removed=0,excluded=0,invalid=0,repaired_text=0,issues=[],branches=[])
 token=os.environ.get('REPORT_TOKEN')
 if token:os.environ.update(GIT_CONFIG_COUNT='1',GIT_CONFIG_KEY_0='http.https://github.com/.extraheader',GIT_CONFIG_VALUE_0='AUTHORIZATION: basic '+base64.b64encode(('x-access-token:'+token).encode()).decode())
 os.environ['GIT_TERMINAL_PROMPT']='0'
 with tempfile.TemporaryDirectory(prefix='catalog-',dir=os.environ.get('RUNNER_TEMP')) as tmp:
  directory=Path(local) if local else Path(tmp)/'repository'
  if not local:subprocess.run(['git','clone','--depth=1','--no-single-branch','--no-checkout','--no-tags',f'https://github.com/{owner}/{repository}.git',str(directory)],check=True)
  expected=[f'part-{i:04d}' for i in range(1,branches+1)]
  if local:
   refs=subprocess.check_output(['git','-C',str(directory),'for-each-ref','--format=%(refname:short) %(objectname)','refs/heads/'],text=True);heads=dict(line.split() for line in refs.splitlines());heads={b:heads[b] for b in expected if b in heads}
  else:heads=available_branches(directory,expected)
  summary['missing_branches']=[b for b in expected if b not in heads]
  with gzip.open(target,'wt',encoding='utf-8',compresslevel=6,newline='\n') as out:
   for branch,commit in heads.items():
    counts=dict(branch=branch,commit=commit,exported=0,failed=0,removed=0,excluded=0,invalid=0,repaired_text=0)
    for name,raw in read_pages(directory,commit):
     try:
      m,s,status=metadata(raw);row=(csfd if source=='csfd' else skt)(m,s) if s else None
      if status=='exported' and row is None:status='excluded'
      if row:
       if '\ufffd' in s:row['text_repaired']=True;counts['repaired_text']+=1
       out.write(json.dumps(row,ensure_ascii=False,separators=(',',':'))+'\n')
      counts[status]+=1
     except (ValueError,UnicodeError) as e:
      counts['invalid']+=1
      if len(summary['issues'])<30:summary['issues'].append({'branch':branch,'path':name,'error':str(e)[:200]})
    summary['branches'].append(counts)
    for k in ['exported','failed','removed','excluded','invalid','repaired_text']:summary[k]+=counts[k]
    print(json.dumps(counts),flush=True)
 summary.update(bytes=target.stat().st_size,sha256=hashlib.file_digest(target.open('rb'),'sha256').hexdigest())
 (output/(repository+'.manifest.json')).write_text(json.dumps(summary,indent=2)+'\n',encoding='utf-8')
 print(json.dumps({k:v for k,v in summary.items() if k!='branches'}),flush=True)
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--owner',required=True);p.add_argument('--repository',required=True);p.add_argument('--branches',type=int,required=True);p.add_argument('--source',choices=['csfd','skt'],required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--local');a=p.parse_args();export(a.owner,a.repository,a.branches,a.output,a.source,a.local)
