from pathlib import Path
from urllib.parse import quote, urlparse
import concurrent.futures, subprocess, json, hashlib, datetime

root=Path('/Users/anastasia/Projects/erp_system/docs/normative_evidence/2026_11_28_completion/official_alternatives')
root.mkdir(parents=True,exist_ok=True)
sources=[('order243_print.html','https://zakon.rada.gov.ua/laws/show/z0751-26/print'),
 ('order4_dated_print.html','https://zakon.rada.gov.ua/laws/show/z0111-15/ed20260717/print'),
 ('tax_code_print.html','https://zakon.rada.gov.ua/laws/show/2755-17/print'),
 ('usc_law_print.html','https://zakon.rada.gov.ua/laws/show/2464-17/print'),
 ('labour_code_print.html','https://zakon.rada.gov.ua/laws/show/322-08/print'),
 ('average100_print.html','https://zakon.rada.gov.ua/laws/show/100-95-%D0%BF/print'),
 ('order4_20250101_print.html','https://zakon.rada.gov.ua/laws/show/z0111-15/ed20250101/print'),
 ('order4_20260101_print.html','https://zakon.rada.gov.ua/laws/show/z0111-15/ed20260101/print')]
def acquire(item):
 name,url=item
 row={'file':name,'url':url,'authority_host':urlparse(url).hostname,'retrieved_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'normative_approval':False}
 target=root/name
 assert not target.exists(),name
 r=subprocess.run(['curl','--fail','--location','--silent','--show-error','--proto','=https','--proto-redir','=https','--connect-timeout','10','--max-time','25','--max-filesize','20971520','--user-agent','Mozilla/5.0','--url',url],capture_output=True,timeout=30)
 valid=r.returncode==0 and bool(r.stdout)
 if valid and name.endswith('.pdf'):valid=r.stdout.startswith(b'%PDF-')
 if valid and name.endswith('.html'):valid=b'<html' in r.stdout.lower() or b'<!doctype html' in r.stdout.lower()
 if valid and any(t in r.stdout[:10000].lower() for t in [b'captcha',b'access denied',b'403 forbidden']):valid=False
 row.update(curl_exit=r.returncode,status='ACQUIRED_REQUIRES_CONTENT_REVIEW' if valid else 'FETCH_UNAVAILABLE')
 if valid:
  target.write_bytes(r.stdout);row.update(sha256=hashlib.sha256(r.stdout).hexdigest(),bytes=len(r.stdout))
 else:row['error']=r.stderr.decode(errors='replace')[:500]
 print(name,row['status'],flush=True)
 return row
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool: results=list(pool.map(acquire,sources))
(root/'acquisition.json').write_text(json.dumps({'sources':results,'approved_mappings':0,'web_alternatives':{'mof_index':'accessible via web tool','rada_order243':'web timeout','rada_order4_dated':'web timeout'}},ensure_ascii=False,indent=2))
