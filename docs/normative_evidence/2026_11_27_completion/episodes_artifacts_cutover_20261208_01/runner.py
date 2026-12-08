import asyncio,os,sys,json,subprocess,uuid,hashlib,tarfile,io,shutil
from pathlib import Path
import xml.etree.ElementTree as ET
from sqlalchemy import text
from sqlalchemy.engine import URL,make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
ROOT=Path('/Users/anastasia/Projects/erp_system'); OUT=Path('/Users/anastasia/Projects/erp_system/docs/normative_evidence/2026_11_24_combined_gate')
os.chdir(ROOT);sys.path.insert(0,str(ROOT))
S={'status':'STOP','stages':[],'databases':[],'production_accessed':False,'approved_mappings':0,'official_generation':'BLOCKED','phase13':'OPEN','phase13_15':'NOT_STARTED'}

def catalog_json_default(value):
 import base64
 if isinstance(value, (bytes, bytearray, memoryview)):
  raw=bytes(value)
  encoded=base64.b64encode(raw).decode('ascii')
  assert base64.b64decode(encoded, validate=True)==raw
  return {'__postgres_binary__': True, 'encoding': 'base64', 'data': encoded}
 raise TypeError('Unsupported catalog value: '+type(value).__name__)
for sample in (b'', bytes(range(256)), bytearray(b'\x00\xff'), memoryview(b'\x80')):
 encoded=json.loads(json.dumps(sample,default=catalog_json_default))
 import base64
 assert base64.b64decode(encoded['data'],validate=True)==bytes(sample)

def save(): (OUT/'orchestration.json').write_text(json.dumps(S,indent=2))
def run(stage,args,env,root=ROOT):
 with (OUT/(stage+'.log')).open('w') as log:
  p=subprocess.run([sys.executable,*args],cwd=root,env=env,stdout=log,stderr=subprocess.STDOUT)
 row={'stage':stage,'exit':p.returncode};S['stages'].append(row);save();print(json.dumps(row),flush=True)
 if p.returncode:raise RuntimeError(stage)
def test(stage,paths,env,root=ROOT):
 run(stage,['-m','pytest',*paths,'-x','-q','-p','no:cacheprovider','--junitxml='+str(OUT/(stage+'.xml'))],env,root)
 tree=ET.parse(OUT/(stage+'.xml'))
 expected={'aggregate':52,'multirevision':37,'candidate_aggregate':52,'candidate_multirevision':37}.get(stage)
 if expected is not None and len(list(tree.iter('testcase')))!=expected:raise RuntimeError(stage+' unexpected test count')
 if any(x.find('skipped') is not None for x in tree.iter('testcase')):raise RuntimeError(stage+' unexpected skip')
async def db_stage(label,paths,root=ROOT,app=True):
 name='erp_r3_copy_'+uuid.uuid4().hex[:16]
 admin=URL.create('postgresql+asyncpg',username='anastasia',database='postgres')
 engine=create_async_engine(admin,isolation_level='AUTOCOMMIT',poolclass=NullPool)
 entry={'stage':label,'name':name,'created':False,'cleanup':False};S['databases'].append(entry)
 env={**os.environ,'PYTHONPATH':str(root)+':'+str(root/'tests/hr'),'JWT_SECRET':'isolated-phase13-test-only-secret-not-production-2026','PYTHONDONTWRITEBYTECODE':'1','RUN_POSTGRES_E2E':'1','ERP_TEST_ADMIN_USER':'anastasia','ERP_TEST_ADMIN_SOCKET':'/tmp','ERP_TEST_SQL_TABLE_AUDIT':str(OUT/'sql_tables.jsonl')}
 for key in ('ERP_MIGRATION_DATABASE_URL','ERP_MIGRATION_OWNER_ROLE'):env.pop(key,None)
 env['DATABASE_URL']=admin.set(database=name).render_as_string(hide_password=False)
 env['ERP_TEST_OBSERVER_DATABASE_URL']=env['DATABASE_URL']
 try:
  async with engine.connect() as c:
   await c.execute(text(f'CREATE DATABASE "{name}" OWNER erp_user TEMPLATE template0'));entry['created']=True
  run(label+'_upgrade',['-m','alembic','upgrade','head'],env,root)
  run(label+'_schema',['-m','alembic','check'],env,root)
  if app:
   from app.core.config import settings
   target=make_url(settings.database_url).set(database=name)
   assert target.host in ('localhost','127.0.0.1')
  else:target=admin.set(database=name,host='localhost')
  env['DATABASE_URL']=target.render_as_string(hide_password=False)
  diagnostics=[]
  for role,url in [('migration',admin.set(database=name)),('runtime',target)]:
   e=create_async_engine(url,poolclass=NullPool)
   try:
    async with e.connect() as c:
     await c.execute(text('SET TRANSACTION READ ONLY'))
     item=dict((await c.execute(text("SELECT current_database() AS database,current_user AS role,current_setting('search_path') AS search_path"))).mappings().one())
     assert item['database']==name
     item['tables']=[dict(row) for row in (await c.execute(text("SELECT c.relname,pg_get_userbyid(c.relowner) AS owner,c.relacl::text AS acl,has_table_privilege(current_user,c.oid,'INSERT') AS can_insert FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname IN ('companies','users','employees','payroll_regulatory_aggregate_snapshots','payroll_regulatory_correction_snapshots')"))).mappings()]
     item['schema']=[dict(r) for r in (await c.execute(text("SELECT nspname,pg_get_userbyid(nspowner) AS owner,nspacl::text AS acl,has_schema_privilege(current_user,oid,'USAGE') AS usage FROM pg_namespace WHERE nspname='public'"))).mappings()]
     item['triggers']=[dict(r) for r in (await c.execute(text("SELECT c.relname, pg_get_userbyid(c.relowner) AS table_owner,t.tgname,t.tgenabled::text AS tgenabled,pg_get_triggerdef(t.oid) AS trigger_definition,p.proname,pg_get_userbyid(p.proowner) AS function_owner,p.prosecdef,p.proconfig,p.proacl::text AS function_acl,has_function_privilege(current_user,p.oid,'EXECUTE') AS execute,pg_get_functiondef(p.oid) AS function_definition FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_proc p ON p.oid=t.tgfoid WHERE n.nspname='public' AND NOT t.tgisinternal ORDER BY c.relname,t.tgname"))).mappings()]
     item['all_table_acl']=[dict(r) for r in (await c.execute(text("SELECT c.relname,pg_get_userbyid(c.relowner) AS owner,c.relacl::text AS acl FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind IN ('r','S') ORDER BY c.relname"))).mappings()]
     diagnostics.append(item)
   finally:await e.dispose()
  (OUT/(label+'_roles.json')).write_text(json.dumps(diagnostics,indent=2,default=catalog_json_default))
  for item in diagnostics:
   for function in ('payroll_freeze_input_on_calculation','payroll_reject_used_source_mutation','payroll_seal_correction_basis'):
    rows=[r for r in item['triggers'] if r['proname']==function]
    assert rows, function
    assert all(r['tgenabled']=='O' and r['execute'] and not r['prosecdef'] and r['function_owner']=='anastasia' for r in rows), function
  S.setdefault('catalog_audits',[]).append({'stage':label,'status':'PASS','roles':[{'role':item['role'],'triggers':len(item['triggers'])} for item in diagnostics]});save()
  test(label,paths,env,root)
 finally:
  if entry['created']:
   async with engine.connect() as c:
    await c.execute(text(f'DROP DATABASE "{name}"'));entry['cleanup']=not bool(await c.scalar(text('SELECT 1 FROM pg_database WHERE datname=:n'),{'n':name}))
  await engine.dispose();save()
  if not entry['cleanup']:raise RuntimeError(label+' cleanup')
import argparse
parser=argparse.ArgumentParser()
parser.add_argument('label')
parser.add_argument('paths', nargs='+')
parser.add_argument('--owner',action='store_true')
parser.add_argument('--root')
args=parser.parse_args()
OUT=ROOT/'docs/normative_evidence/2026_11_27_completion'/args.label
OUT.mkdir(exist_ok=False)
shutil.copyfile(__file__, OUT/'runner.py')
def source_manifest():
 return {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()
         for folder in ('app','tests','alembic','scripts')
         for p in sorted((ROOT/folder).rglob('*'))
         if p.is_file() and p.suffix in ('.py','.json','.xsd') and '__pycache__' not in p.parts}
S['git_head']=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
S['source_manifest_before']=source_manifest()
S['pytest_paths']=args.paths
S['phase13_15']='TECHNICAL_VALIDATION_IN_PROGRESS_NORMATIVE_BLOCKED'

async def selected():
 try:
  await db_stage(args.label,args.paths,Path(args.root) if args.root else ROOT,not args.owner)
  S['status']='PASS'
 except Exception as exc:
  S['stop_reason']=str(exc)
 finally:
  after=source_manifest()
  S['source_changes_during_run']=[p for p in set(after)|set(S['source_manifest_before']) if after.get(p)!=S['source_manifest_before'].get(p)]
  if S['source_changes_during_run']: S['status']='STOP'; S['stop_reason']='source_changed_during_run'
  cases=[]
  for p in OUT.glob('*.xml'):
   for c in ET.parse(p).iter('testcase'):
    cases.append({'id':c.attrib.get('classname','')+'::'+c.attrib.get('name',''),
     'status':next((label for tag,label in [('failure','FAIL'),('error','ERROR'),('skipped','SKIP')] if c.find(tag) is not None),'PASS')})
  S['counts']={label:sum(c['status']==label for c in cases) for label in ['PASS','FAIL','ERROR','SKIP']}
  (OUT/'test_cases.json').write_text(json.dumps(cases,indent=2));save()
 return 0 if S['status']=='PASS' else 1
sys.exit(asyncio.run(selected()))
