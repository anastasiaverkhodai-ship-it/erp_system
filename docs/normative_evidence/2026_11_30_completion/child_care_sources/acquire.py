from pathlib import Path
import hashlib,json,urllib.request,datetime
out=Path('/Users/anastasia/Projects/erp_system/docs/normative_evidence/2026_11_30_completion/child_care_sources');out.mkdir(parents=True,exist_ok=True)
sources={
 'chornobyl_law_print.html':'https://zakon.rada.gov.ua/laws/show/796-12/print',
 'pfu_care_explanation.html':'https://www.pfu.gov.ua/vn/416559-osoblyvosti-nadannya-dopomogy-po-tymchasovij-nepratsezdatnosti-po-doglyadu-2/',
 'government_chornobyl_guarantees.html':'https://ukc.gov.ua/knowdledge/sotsialnyj-zahyst-garantiyi-ta-pilgy-dityam-yaki-nalezhat-do-poterpilyh-vid-chornobylskoyi-katastrofy/',
 'pfu_secondary_amendment_effective.html':'https://www.pfu.gov.ua/vn/416967-vneseno-zmino-do-poryadku-obchyslennya-serednoyi-zarobitnoyi-platy/',
 'amendment533_print.html':'https://zakon.rada.gov.ua/laws/show/533-2026-%D0%BF/print',
}
rows=[]
for name,url in sources.items():
 row={'url':url,'retrieved_at':datetime.datetime.now(datetime.timezone.utc).isoformat()}
 try:
  request=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0'})
  with urllib.request.urlopen(request,timeout=25) as response:
   body=response.read();row.update(status=response.status,final_url=response.url)
  (out/name).write_bytes(body);row.update(file=name,bytes=len(body),sha256=hashlib.sha256(body).hexdigest())
 except Exception as exc:row['error']=str(exc)
 rows.append(row)
 print(name,row.get('status',row.get('error')))
(out/'acquisition.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2))
