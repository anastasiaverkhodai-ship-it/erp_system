from pathlib import Path
from urllib.parse import quote, urlparse
import concurrent.futures, subprocess, json, hashlib, datetime

root=Path('/Users/anastasia/Projects/erp_system/docs/normative_evidence/2026_11_28_completion/official_sources')
root.mkdir(parents=True,exist_ok=True)
sources=[('order243.pdf','https://mof.gov.ua/storage/files/'+quote('Наказ 243.pdf')),
 ('order284.pdf','https://mof.gov.ua/storage/files/'+quote('Наказ 284.pdf')),
 ('amendments284.pdf','https://mof.gov.ua/storage/files/'+quote('Зміни наказ 284.pdf')),
 ('mof_index.html','https://www.mof.gov.ua/uk/orders_of_the_Ministry_of_Finance_of_Ukraine_in_2026.'),
 ('order243_rada.html','https://zakon.rada.gov.ua/laws/show/z0751-26'),
 ('order284_rada.html','https://zakon.rada.gov.ua/laws/show/z0780-26'),
 ('order4_20260717.html','https://zakon.rada.gov.ua/laws/show/z0111-15/ed20260717'),
 ('order4_current.html','https://zakon.rada.gov.ua/laws/show/z0111-15'),
 ('order4_print.html','https://zakon.rada.gov.ua/laws/show/z0111-15/print'),
 ('tax_code.html','https://zakon.rada.gov.ua/laws/show/2755-17'),
 ('usc_law.html','https://zakon.rada.gov.ua/laws/show/2464-17'),
 ('labour_code.html','https://zakon.rada.gov.ua/laws/show/322-08'),
 ('average100.html','https://zakon.rada.gov.ua/laws/show/100-95-%D0%BF'),
 ('insurance1266.html','https://zakon.rada.gov.ua/laws/show/1266-2001-%D0%BF'),
 ('pfu_effective.html','https://www.pfu.gov.ua/kr/438643-pro-zminy-do-poryadku-podannya-ob-yednanoyi-zvitnosti-z-yesv-ta-pdfo/'),
 ('dps_forms.html','https://www.tax.gov.ua/data/material/000/006/58768/Forms_deklar.htm')]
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
