#!/usr/bin/env python3
"""Explicit data-only EP sidecars. No runtime, profile, host settings or key files."""
from __future__ import annotations
import argparse, collections, io, sys, hashlib, json, os, re, shutil, sqlite3, stat, subprocess, tarfile, tempfile, time, uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parent))
import ep7_state_paths as ep7  # EP 7.0 new state: one list shared with health-watch, retention and release-check

SCHEMA='evolving-profile.data-sidecars.v1'
FILES=(
 'process-memory/records.json',
 'guidance-v1/guidance.sqlite3','guidance-v1/worker-state.json','guidance-v1/worker-baseline.json','retention/worker-state.json',
 'memory-os/state.sqlite3',
 # The store is the current index; the JSON is the state before its import, or the index itself after a rollback.
 'context/context-index.sqlite','context/context-index.json','context/context-bank-associations.json','context/context-incremental.sqlite',
 'control-plane/semantic-directives.jsonl','control-plane/verified-actions.jsonl',
 'control-plane/guidance-source-review.json','control-plane/entity-resolution-state.json',
 'control-plane/project-current-state.json',
 'knowledge-plane/config.json','knowledge-plane/golden.json','knowledge-plane/audit.jsonl',
 'knowledge-plane/config-history.jsonl','knowledge-plane/golden-results.jsonl',
 'knowledge-plane/friction-candidates.jsonl','knowledge-plane/friction-verdicts.jsonl',
 'knowledge-plane/correction-candidates.jsonl','knowledge-plane/regression-candidates.jsonl',
 'knowledge-plane/replay-results.jsonl','knowledge-plane/review-state.json','knowledge-plane/source-checks.json',
 'knowledge-plane/bundle-status.json',
)+ep7.BACKUP_FILES
TREES={'context/coverage':{'.json','.sqlite','.sqlite3'},
       'claude-code/rollouts':{'.jsonl'},'claude-code/transcripts':{'.jsonl'},
       'claude-code/rollouts-pending':{'.jsonl'},
       'knowledge-plane/bundles':{'.bundle','.gz'}}
EXCLUDED={
 'audit/':'prior build/release copies and operational audits; original evidence retained via data stores and referenced sources',
 'runtime/,bin/,releases/,profiles/':'programs, installations, environments and credentials',
 'config/,codex.json,host-integrations/,LaunchAgents,host client settings':'system and client configuration; reconfigure separately',
 'backups/,migration-archive/,eval/ (except the 7.0 eval state listed in ep7_state_paths)':'old backup sets, migration copies and test artifacts',
 'logs/,codex/state/,task-state/,process-memory/workspaces/':'logs and reconstructable retrieval/TTL/session caches',
 'catalog/,control-plane/*cache*,guidance-v1/semantic-vectors.json,process-memory/records.search-view.sqlite':'rebuildable indexes and embeddings (process-memory view: process-search-view.py build)',
 'guidance-v1/worker-runs/,receipts/,instruction-receipts/':'operational delivery/run history, not active guidance records',
 'knowledge-plane/index.sqlite,knowledge-plane/friction-cache.json':'rebuildable search index and cache; the knowledge repos themselves travel as git bundles',
 'context/pilot-*/,context/summary-checkpoints/,*.pre-*,*.bak*,*.tmp,*.lock,SQLite WAL/SHM':'old drafts, backups, scratch and cache files',
}
PATH_KEYS={'transcript_path','source_path','source_files','raw_source_files','source_paths'}
SESSION_KEYS={'session_id','source_session_id','parent_session_id','session_ids','source_session_ids'}
QUESTION_TOOLS={'request_user_input','request_user_input_async'}


def now():return datetime.now(timezone.utc).isoformat()
def sha(path):
 h=hashlib.sha256()
 with Path(path).open('rb') as f:
  for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
 return h.hexdigest()
def plain_file(path,root):
 path=Path(path);root=Path(root)
 path.relative_to(root)
 if '..' in path.parts:raise ValueError('source_path_traversal')
 for part in [path,*path.parents]:
  if part.is_symlink():raise ValueError('symlink_not_allowed')
  if part==root:break
 if not stat.S_ISREG(path.stat().st_mode):raise ValueError('non_regular_file')
 return path

def sqlite_source(source):
 """Read-only where possible. macOS's own Python cannot open a cleanly closed WAL database that way (no -shm to map)."""
 db=sqlite3.connect('file:'+str(source)+'?mode=ro',uri=True,timeout=10)
 try:db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchall();return db
 except sqlite3.OperationalError:db.close()
 db=sqlite3.connect('file:'+str(source)+'?mode=rw',uri=True,timeout=10);db.execute('PRAGMA query_only=1')
 return db

def sqlite_snapshot(source,target):
 started=now();deadline=time.monotonic()+120
 def progress(*_):
  if time.monotonic()>deadline:raise TimeoutError('sqlite_snapshot_timeout')
 with sqlite_source(source) as src, sqlite3.connect(target) as dst:
  src.backup(dst,pages=256,progress=progress,sleep=.02)
  if dst.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('sqlite_snapshot_integrity_failed')
 return {'method':'sqlite_online_backup','started_at':started,'finished_at':now(),'integrity_check':'ok'}

def copy_snapshot(source,target):
 started=now()
 with source.open('rb') as src,target.open('wb') as dst:
  before=os.fstat(src.fileno());remaining=before.st_size
  while remaining:
   data=src.read(min(1024*1024,remaining))
   if not data:raise ValueError('source_truncated_during_snapshot')
   dst.write(data);remaining-=len(data)
  after=os.fstat(src.fileno())
  if source.suffix!='.jsonl' and (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
   raise ValueError('source_mutated_during_snapshot')
 # JSONL is an append-only captured prefix, ending only at a complete line.
 trimmed=0
 if source.suffix=='.jsonl' and target.stat().st_size:
  with target.open('r+b') as dst:
   end=dst.seek(0,2);dst.seek(end-1)
   if dst.read(1)!=b'\n':
    position=end;boundary=0
    while position:
     size=min(position,65536);position-=size;dst.seek(position);block=dst.read(size)
     found=block.rfind(b'\n')
     if found>=0:boundary=position+found+1;break
    trimmed=end-boundary;dst.truncate(boundary)
 if source.suffix=='.json':
  with target.open() as stream:json.load(stream)
 return {'method':'complete_jsonl_prefix' if source.suffix=='.jsonl' else 'stable_open_file',
         'started_at':started,'finished_at':now(),'source_bytes_at_open':before.st_size,'incomplete_tail_bytes_excluded':trimmed}

def references(value,paths,ids):
 if isinstance(value,dict):
  for key,item in value.items():
   if key in PATH_KEYS:
    for entry in item if isinstance(item,list) else [item]:
     if isinstance(entry,str) and entry.endswith(('.jsonl','.jsonl.zst')):paths.add(entry)
   if key in SESSION_KEYS:
    for entry in item if isinstance(item,list) else [item]:
     if isinstance(entry,str):
      try:ids.add(str(uuid.UUID(entry.removeprefix('session:').split('/turn/')[0])))
      except ValueError:pass
   if isinstance(item,(dict,list)):references(item,paths,ids)
 elif isinstance(value,list):
  for item in value:references(item,paths,ids)


def staged_documents(source,staged):
 """JSON values inside a staged file that may name evidence sources: a JSON file, or the rows of the summary index store."""
 if source.suffix=='.json':
  with staged.open() as stream:yield json.load(stream)
 elif source.name=='context-index.sqlite':
  with sqlite3.connect('file:'+str(staged)+'?mode=ro&immutable=1',uri=True) as db:
   names={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
   for table in ('sessions','projects'):
    if table in names:
     for row in db.execute(f'SELECT data FROM {table}'):yield json.loads(row[0])
  db.close()


def raw_references(value,hashes):
 if isinstance(value,dict):
  for key,item in value.items():
   if key in {'raw_line_sha256','raw_record_sha256'} and isinstance(item,str) and re.fullmatch('[a-f0-9]{64}',item):hashes.add(item)
   if isinstance(item,(dict,list)):raw_references(item,hashes)
 elif isinstance(value,list):
  for item in value:raw_references(item,hashes)


def native_filename(path):return Path(path).name.removesuffix('.zst')


def native_session_id(path):
 try:return str(uuid.UUID(native_filename(path).removesuffix('.jsonl')[-36:]))
 except ValueError:return None


@contextmanager
def source_stream(source):
 """A zstd path is present source data; offsets are in decoded JSONL space."""
 if source.name.endswith('.jsonl.zst'):
  executable=shutil.which('zstd') or next((str(p) for p in (Path('/opt/homebrew/bin/zstd'),Path('/usr/local/bin/zstd')) if p.is_file()),None)
  if not executable:raise ValueError('required_zstd_decoder_unavailable')
  process=subprocess.Popen([executable,'-d','-q','-c','--',str(source)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
  try:
   yield process.stdout,None
   if process.wait(timeout=30)!=0:raise ValueError('compressed_source_decode_failed')
  finally:
   if process.poll() is None:process.kill();process.wait(timeout=10)
   process.stdout.close()
 else:
  with source.open('rb') as stream:yield stream,os.fstat(stream.fileno()).st_size


def source_witness(source,target_dir,referenced_hashes=(),cas=None,side=None):
 """Keep exact selected records, never forge gaps or impersonate a whole file."""
 target_dir.mkdir(parents=True,exist_ok=True);started=now();kept={};turn=None;turn_record=None
 calls=set();categories=collections.Counter();category_bytes=collections.Counter();whole=hashlib.sha256();source_size=0;keep_next=False
 with source_stream(source) as (stream,limit):
  while limit is None or source_size<limit:
   offset=source_size
   raw=stream.readline(min(256*1024*1024+1,limit-source_size) if limit is not None else 256*1024*1024+1)
   if len(raw)>256*1024*1024:raise ValueError('source_witness_record_exceeds_safe_limit')
   if not raw:break
   source_size+=len(raw);whole.update(raw)
   if not raw.endswith(b'\n'):break
   try:row=json.loads(raw)
   except (ValueError,UnicodeError):raise ValueError('source_witness_invalid_native_record') from None
   if not isinstance(row,dict):raise ValueError('source_witness_invalid_native_record')
   payload=row.get('payload') or {};kind=row.get('type');reason=None;role=None;forced_next=keep_next;keep_next=False
   if not isinstance(payload,dict):payload={}
   digest=hashlib.sha256(raw).hexdigest()
   if kind=='turn_context':
    turn=payload.get('turn_id');turn_record=(offset,raw,digest,turn)
   if kind=='session_meta':reason='native_identity_header'
   elif kind=='response_item' and payload.get('type')=='message':
    role=payload.get('role')
    if role=='user':
     reason='original_user_message'
     keep_next=any(isinstance(block,dict) and isinstance(block.get('text'),str) and
       any(tag in block['text'] for tag in ('<hook_prompt','<send_user_message_question_reply>'))
       for block in payload.get('content') or [])
    elif role=='assistant' and (payload.get('phase') in {'final','final_answer'} or (payload.get('phase') is None and payload.get('channel')=='final')):reason='original_final_assistant'
   elif kind=='response_item' and payload.get('type') in {'function_call','custom_tool_call'}:
    name=str(payload.get('name') or '').split('__')[-1].split('.')[-1]
    if name in QUESTION_TOOLS:
     reason='native_user_question_call';keep_next=True
     if isinstance(payload.get('call_id'),str):calls.add(payload['call_id'])
   elif kind=='response_item' and payload.get('type') in {'function_call_output','custom_tool_call_output'} and payload.get('call_id') in calls:
    reason='native_user_question_call_output'
   elif kind=='event_msg' and payload.get('type')=='item_completed':
    item=payload.get('item') or {}
    if isinstance(item,dict):
     if item.get('type')=='HookPrompt':reason='native_hook_receipt'
     elif item.get('type')=='UserMessage':reason='native_user_message_receipt'
     elif item.get('type')=='AgentMessage' and item.get('id') in calls:reason='native_user_question_receipt'
   elif kind=='event_msg' and payload.get('type')=='user_message':reason='native_user_event'
   elif row.get('role') in {'user','assistant'} and 'content' in row:
    role=row['role'];reason='flat_visible_message'
   if reason is None and forced_next:reason='native_adjacency_witness'
   if digest in referenced_hashes and reason is None:reason='explicit_EP_raw_record_reference'
   if reason:
    if turn_record:
     off,data,raw_sha,tid=turn_record
     kept.setdefault(off,(data,{'original_byte_offset':off,'raw_line_sha256':raw_sha,'turn_id':tid,'role':None,'selection_reason':'required_native_turn_context'}))
    kept[offset]=(raw,{'original_byte_offset':offset,'raw_line_sha256':digest,'turn_id':turn,'role':role,'selection_reason':reason})
   category=reason or 'excluded_host_execution_or_internal_record';categories[category]+=1;category_bytes[category]+=len(raw)
 projected=target_dir/'source.jsonl';entries=[];position=0;blob=None;skip_write=False
 if cas is not None:
  # The projection is deterministic and already in memory: if every chunk is in the CAS, never write it to disk.
  blob=b''.join(raw for _,(raw,_entry) in sorted(kept.items()))
  ids,skip_write=cas.plan_bytes(blob)
  if side is not None:side['chunks']=ids if skip_write else None
 if skip_write:
  for offset,(raw,entry) in sorted(kept.items()):
   entries.append({**entry,'projected_byte_offset':position,'bytes':len(raw)});position+=len(raw)
  cas.note_reused(ids,position)
 else:
  with projected.open('xb') as out:
   os.chmod(projected,0o600)
   for offset,(raw,entry) in sorted(kept.items()):
    out.write(raw);entries.append({**entry,'projected_byte_offset':position,'bytes':len(raw)});position+=len(raw)
 index={'schema':'evolving-profile.source-witness.v1','source_locator':str(source),
  'original_filename':native_filename(source),'original_physical_filename':source.name,
  'source_codec':'zstd_jsonl' if source.name.endswith('.zst') else 'plain_jsonl',
  'offset_space':'decompressed_jsonl','physical_source_bytes':source.stat().st_size,
  'physical_source_sha256':sha(source),
  'original_captured_bytes':source_size,'original_captured_sha256':whole.hexdigest(),
  'projection_kind':'selected_original_record_bytes_not_full_host_history',
  'scope':'all_original_user_and_final_assistant_records_plus_required_native_interaction_witnesses_and_explicit_EP_raw_hash_references',
  'source_file_complete_restored':False,'external_fact_verified':False,'requires_locator_revalidation':True,
  'started_at':started,'finished_at':now(),'projected_bytes':position,'projected_sha256':(hashlib.sha256(blob).hexdigest() if skip_write else sha(projected)),
  'record_count':len(entries),'records':entries,'classification_records':dict(categories),'classification_bytes':dict(category_bytes),
  'content_preservation':'Selected native records retain all original content blocks, including images, without text/image rewriting.'}
 index_path=target_dir/'index.json'
 # In CAS mode the per-run timestamps stay in the set manifest (witness metadata); keeping them out of index.json makes it byte-stable so unchanged sources dedup completely.
 stored_index={k:v for k,v in index.items() if k not in ('started_at','finished_at')} if cas is not None else index
 index_path.write_text(json.dumps(stored_index,ensure_ascii=False,indent=2));os.chmod(index_path,0o600)
 verify_witness(target_dir,blob if skip_write else None)
 return index


def verify_witness(directory,projection_bytes=None):
 directory=Path(directory);index=json.loads((directory/'index.json').read_text());projection=directory/'source.jsonl'
 if projection_bytes is not None:projected_digest=hashlib.sha256(projection_bytes).hexdigest()
 else:projected_digest=sha(projection)
 if index.get('schema')!='evolving-profile.source-witness.v1' or projected_digest!=index['projected_sha256']:raise ValueError('source_witness_hash_invalid')
 offset=0;last_original=-1
 with (io.BytesIO(projection_bytes) if projection_bytes is not None else projection.open('rb')) as stream:
  for row in index['records']:
   if row['projected_byte_offset']!=offset or row['original_byte_offset']<=last_original:raise ValueError('source_witness_order_invalid')
   raw=stream.read(row['bytes'])
   if not raw.endswith(b'\n') or hashlib.sha256(raw).hexdigest()!=row['raw_line_sha256']:raise ValueError('source_witness_record_hash_invalid')
   native=json.loads(raw)
   role=(native.get('payload') or {}).get('role',native.get('role'))
   if row['role'] is not None and row['role']!=role:raise ValueError('source_witness_role_invalid')
   offset+=len(raw);last_original=row['original_byte_offset']
  if stream.read(1):raise ValueError('source_witness_unlisted_bytes')
 if offset!=index['projected_bytes'] or len(index['records'])!=index['record_count']:raise ValueError('source_witness_count_invalid')
 return {'original_record_hashes_verified':True,'record_count':index['record_count'],
         'projected_bytes':offset,'full_original_file_restored':False,'requires_locator_revalidation':True}


def materialize_witness(directory,restore_root):
 """Explicit isolated projection, never overwrite an existing native chat."""
 directory=Path(directory);verified=verify_witness(directory);index=json.loads((directory/'index.json').read_text())
 root=Path(restore_root)
 if root.exists():raise ValueError('restore_root_must_be_new_and_isolated')
 name=index['original_filename']
 if Path(name).name!=name or not name.endswith('.jsonl'):raise ValueError('source_witness_filename_invalid')
 root.mkdir(parents=True,mode=0o700);target=root/name;shutil.copyfile(directory/'source.jsonl',target);os.chmod(target,0o600)
 mapping={'schema':'evolving-profile.source-witness-relocation.v1','source_kind':'selected_record_projection',
  'original_source_locator':index['source_locator'],'restored_projection_locator':str(target),
  'full_original_file_restored':False,'reuse_old_acceptance_without_revalidation':False,
  'records':[{k:row[k] for k in ('original_byte_offset','projected_byte_offset','raw_line_sha256','bytes','turn_id','role')} for row in index['records']]}
 (root/'SOURCE_WITNESS_RELOCATION.json').write_text(json.dumps(mapping,ensure_ascii=False,indent=2))
 return {**verified,'restored_projection_locator':str(target),'source_kind':'selected_record_projection'}


def permitted_archive_path(name):
 if name=='DATA_MANIFEST.json':return True
 if re.fullmatch(r'source-witnesses/[a-f0-9]{64}/(?:index.json|source.jsonl)',name):return True
 if not name.startswith('ep/'):return False
 relative=name[3:]
 if '..' in Path(relative).parts:return False
 if relative in FILES or relative in {'memory-os/capture/capture-replay-baseline.json','restore-metadata/pg-source-dependencies.json'}:return True
 if relative.startswith(ep7.CONFIG_ARCHIVE_DIR+'/'):return relative.count('/')==1 and relative.split('/',1)[1] in set(ep7.CONFIG_NAMES)|set(ep7.LOCAL_CONFIG_NAMES)
 flat=ep7.BACKUP_FLAT_DIRS.get(str(Path(relative).parent))
 if flat and Path(relative).suffix in flat:
  return not any(part.startswith('.') or any(marker in part for marker in ('.pre-','.bak','.tmp')) for part in Path(relative).parts)
 for tree,suffixes in ep7.BACKUP_TREES.items():
  if relative.startswith(tree+'/') and Path(relative).suffix in suffixes:
   return not any(part.startswith('.') or any(marker in part for marker in ('.pre-','.bak','.tmp')) for part in Path(relative).parts)
 if relative.startswith('context/coverage/') and Path(relative).suffix in {'.json','.sqlite','.sqlite3'}:
  return not any(part.startswith('.') or any(marker in part for marker in ('.pre-','.bak','.tmp')) for part in Path(relative).parts)
 if re.fullmatch(r'knowledge-plane/bundles/[A-Za-z0-9._-]+[.](?:bundle|uncommitted[.]tar[.]gz)',relative) and not relative.rsplit('/',1)[1].startswith('.'):return True
 match=re.fullmatch(r'memory-os/capture/tool-response-archive/objects/([a-f0-9]{2})/([a-f0-9]{64})[.]bin',relative)
 return bool(match and match[2].startswith(match[1]))


def verify_archive(path):
 with tarfile.open(path,'r:gz') as archive:
  members=archive.getmembers();names=[m.name for m in members]
  if len(names)!=len(set(names)) or any(not m.isfile() or not permitted_archive_path(m.name) or m.name.startswith('/') or '..' in Path(m.name).parts for m in members):
   raise ValueError('archive_members_invalid')
  manifest=json.load(archive.extractfile('DATA_MANIFEST.json'))
  if manifest.get('schema')!=SCHEMA or manifest.get('content_kind')!='data_only_sidecars':raise ValueError('manifest_invalid')
  declared={row['archive_path']:row for row in manifest['files']}
  if len(declared)!=len(manifest['files']) or set(names)!=set(declared)|{'DATA_MANIFEST.json'}:raise ValueError('manifest_file_count_mismatch')
  for member in members:
   if member.name=='DATA_MANIFEST.json':continue
   row=declared[member.name];h=hashlib.sha256();total=0
   with archive.extractfile(member) as stream:
    for block in iter(lambda:stream.read(1024*1024),b''):h.update(block);total+=len(block)
   if total!=row['bytes'] or total!=member.size or h.hexdigest()!=row['sha256']:raise ValueError('archive_payload_hash_mismatch')
  if manifest['file_count']!=len(declared):raise ValueError('manifest_file_count_mismatch')
  return {'verified_file_count':len(declared),'verified_payload_bytes':sum(r['bytes'] for r in declared.values())}


def postgres_snapshot(dump_path,locator_path,*,dsn=None):
 """One exported read-only PG snapshot for both dump and source dependencies.

 Connection credentials remain in internal libpq/env state, never argv/reports.
 Only structured locator fields are exported; fact/document bodies are not read.
 """
 import psycopg2
 from psycopg2 import sql
 from psycopg2.extensions import parse_dsn
 dump_path=Path(dump_path);locator_path=Path(locator_path)
 if dump_path.exists() or locator_path.exists():raise ValueError('postgres_snapshot_output_exists')
 dsn=dsn or os.environ.get('EVOLVING_PROFILE_API_DATABASE_URL')
 if not dsn:raise ValueError('postgres_connection_not_configured')
 started=now();records=[];native_paths=[];other_references=[];file_checks=[];row_counts={}
 try:
  with psycopg2.connect(dsn) as db:
   db.set_session(isolation_level='REPEATABLE READ',readonly=True,autocommit=False)
   with db.cursor() as cur:
    # This transaction stays idle while pg_dump reads its exported snapshot; the
    # server's idle_in_transaction_session_timeout (60s) killed it once the dump
    # grew past a minute. Lift the limit for this one transaction only.
    cur.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
    cur.execute('SELECT pg_export_snapshot()');snapshot_id=cur.fetchone()[0]
    cur.execute("SELECT table_schema FROM information_schema.columns WHERE table_name='memory_units' AND column_name='metadata' AND data_type='jsonb' AND table_schema NOT IN ('pg_catalog','information_schema')")
    schemas=sorted({r[0] for r in cur.fetchall()})
    for schema in schemas:
     cur.execute(sql.SQL("SELECT metadata->>'source_record',count(*) FROM {}.memory_units WHERE metadata ? 'source_record' GROUP BY metadata->>'source_record'").format(sql.Identifier(schema)))
     entries=cur.fetchall();row_counts[schema]=sum(r[1] for r in entries)
     for text,count in entries:
      try:value=json.loads(text)
      except (TypeError,ValueError):value=None
      if not isinstance(value,dict):
       other_references.append({'kind':'malformed_pg_source_record','schema':schema,'fact_count':count});continue
      record={k:value[k] for k in ('transcript_path','source_path','byte_offset','raw_line_sha256','session_id','turn_id','message_id') if k in value}
      records.append({**record,'database_schema':schema,'fact_count':count})
     # Legacy path fields are structural references. Non-native project files
     # and generated caches are listed, not silently expanded into the backup.
     for table,meta in [('memory_units',sql.SQL('metadata')),('documents',sql.SQL("retain_params->'metadata'"))]:
      for field in ('source_paths','evidence_paths','transcript_path','source_path'):
       cur.execute(sql.SQL('SELECT DISTINCT {meta}->{field} FROM {schema}.{table} WHERE {meta} ? {field}').format(meta=meta,field=sql.Literal(field),schema=sql.Identifier(schema),table=sql.Identifier(table)))
       for (value,) in cur.fetchall():
        if isinstance(value,str) and value.lstrip().startswith('['):
         try:value=json.loads(value)
         except ValueError:pass
        for path in value if isinstance(value,list) else [value]:
         if not isinstance(path,str):continue
         if path.endswith(('.jsonl','.jsonl.zst')):native_paths.append({'source_path':path,'database_schema':schema,'metadata_field':field})
         else:other_references.append({'kind':'non_native_source_metadata','database_schema':schema,'metadata_field':field,'locator':path})
     cur.execute(sql.SQL('SELECT count(*),count(f.storage_key),COALESCE(sum(octet_length(f.data)),0),count(*) FILTER(WHERE d.original_text IS NOT NULL AND length(d.original_text)>0) FROM {s}.documents d LEFT JOIN {s}.file_storage f ON f.storage_key=d.file_storage_key WHERE d.file_storage_key IS NOT NULL').format(s=sql.Identifier(schema)))
     total,present,size,text_present=cur.fetchone();file_checks.append({'database_schema':schema,'referenced_objects':total,'present_in_postgresql':present,'bytes_in_postgresql':size,'documents_with_text_in_postgresql':text_present})
    pg_env=dict(os.environ)
    mapping={'host':'PGHOST','port':'PGPORT','user':'PGUSER','password':'PGPASSWORD','dbname':'PGDATABASE','sslmode':'PGSSLMODE','sslrootcert':'PGSSLROOTCERT','sslcert':'PGSSLCERT','sslkey':'PGSSLKEY','connect_timeout':'PGCONNECT_TIMEOUT'}
    for key,value in parse_dsn(dsn).items():
     if key in mapping:pg_env[mapping[key]]=value
    executable=shutil.which('pg_dump')
    if not executable:raise ValueError('postgres_dump_executable_missing')
    result=subprocess.run([executable,'--format=custom','--snapshot='+snapshot_id,'--file',str(dump_path)],env=pg_env,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    if result.returncode:
     # Keep pg_dump's own reason (no credentials: they travel in env, not argv).
     sys.stderr.write('pg_dump failed: '+result.stderr.decode('utf-8','replace')[-2000:]+'\n')
     raise ValueError('postgres_dump_failed')
    finished=now()
 except Exception as exc:
  # The DSN must not leak into reports, so only the exception type and our own codes are kept.
  stage=str(exc) if isinstance(exc,ValueError) and str(exc).startswith('postgres_') else type(exc).__name__
  sys.stderr.write('postgres snapshot failed at: '+stage+'\n')
  raise ValueError('postgres_data_snapshot_failed') from None
 dependencies={'schema':'evolving-profile.pg-source-dependencies.v1','started_at':started,'finished_at':finished,
  'snapshot_id':snapshot_id,'snapshot_method':'same_exported_read_only_repeatable_read_as_pg_dump',
  'fact_rows_with_source_record':row_counts,'record_locators':records,'native_path_locators':native_paths,
  'non_native_source_references':other_references,'file_storage_checks':file_checks,'fact_or_document_bodies_exported':False}
 locator_path.write_text(json.dumps(dependencies,ensure_ascii=False,indent=2));os.chmod(locator_path,0o600)
 return {'method':'pg_dump_custom_shared_exported_snapshot','started_at':started,'finished_at':finished,
  'snapshot_id':snapshot_id,'artifact_sha256':sha(dump_path),'artifact_bytes':dump_path.stat().st_size,
  'source_dependency_sha256':sha(locator_path),'raw_locator_count':len(records),'file_storage_checks':file_checks}


def freeze_core(state_root,target):
 """Capture replay/cursor state before PostgreSQL snapshot, without stopping hosts."""
 root=Path(state_root).absolute();target=Path(target).absolute()
 if target.exists() and any(target.iterdir()):raise ValueError('core_snapshot_target_not_empty')
 target.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(target,0o700)
 started=now();files=[];capture=root/'memory-os/capture/capture.sqlite3'
 baseline={'schema':'evolving-profile.capture-replay-baseline.v1','started_at':now(),'rows':[]}
 if capture.exists():
  plain_file(capture,root)
  with sqlite3.connect('file:'+str(capture)+'?mode=ro',uri=True) as db:
   db.execute('BEGIN')
   baseline['rows']=[{'capture_order':row[0],'identity_key':row[1],'input_hash':row[2],'status':row[3]}
    for row in db.execute('SELECT capture_order,identity_key,input_hash,status FROM captures ORDER BY capture_order')]
 baseline['finished_at']=now();baseline['maximum_capture_order']=max((r['capture_order'] for r in baseline['rows']),default=0)
 relative='ep/memory-os/capture/capture-replay-baseline.json';path=target/relative;path.parent.mkdir(parents=True)
 path.write_text(json.dumps(baseline,ensure_ascii=False));os.chmod(path,0o600)
 files.append({'archive_path':relative,'source_locator':'capture_delivery_baseline_before_local_cursors_and_PostgreSQL',
  'category':'replay_metadata','bytes':path.stat().st_size,'sha256':sha(path),
  'snapshot':{'method':'sqlite_read_transaction_metadata','started_at':baseline['started_at'],'finished_at':baseline['finished_at']}})
 sources=[root/name for name in FILES if (root/name).exists()]
 coverage=root/'context/coverage'
 if coverage.exists():
  for directory,dirs,names in os.walk(coverage,followlinks=False):
   dirs[:]=[d for d in dirs if not d.startswith('.')]
   sources.extend(Path(directory)/name for name in names if Path(name).suffix in {'.json','.sqlite','.sqlite3'} and not any(x in name for x in ('.pre-','.bak','.tmp')))
 for source in sources:
  plain_file(source,root);relative='ep/'+str(source.relative_to(root));dest=target/relative;dest.parent.mkdir(parents=True,exist_ok=True)
  snap=sqlite_snapshot(source,dest) if source.suffix in {'.sqlite','.sqlite3'} else copy_snapshot(source,dest)
  os.chmod(dest,0o600)
  files.append({'archive_path':relative,'source_locator':str(source),'category':'coverage_data' if source.is_relative_to(coverage) else 'sqlite_data' if source.suffix in {'.sqlite','.sqlite3'} else 'active_data',
    'bytes':dest.stat().st_size,'sha256':sha(dest),'snapshot':snap})
 index={'schema':'evolving-profile.pre-database-data-snapshot.v1','started_at':started,'finished_at':now(),
  'ordering':'capture_delivery_baseline_then_local_queues_cursors_then_PostgreSQL_dump_then_later_capture_and_source_witnesses',
  'files':files,'capture_replay_baseline':'ep/memory-os/capture/capture-replay-baseline.json'}
 (target/'core.json').write_text(json.dumps(index,ensure_ascii=False,indent=2));os.chmod(target/'core.json',0o600)
 return {'schema':index['schema'],'started_at':started,'finished_at':index['finished_at'],'file_count':len(files),
         'snapshot_sha256':sha(target/'core.json'),'capture_baseline_rows':len(baseline['rows'])}


def prepare_capture_replay(snapshot,baseline_path,output):
 """Write a new restore copy; never mutate input/live capture or grant permission."""
 snapshot=Path(snapshot);output=Path(output)
 if output.exists():raise ValueError('replay_output_already_exists')
 baseline=json.loads(Path(baseline_path).read_text())
 if baseline.get('schema')!='evolving-profile.capture-replay-baseline.v1':raise ValueError('capture_baseline_invalid')
 old={r['identity_key']:r for r in baseline['rows']};changed=0;blocked=0
 if len(old)!=len(baseline['rows']):raise ValueError('capture_baseline_invalid')
 sqlite_snapshot(snapshot,output);os.chmod(output,0o600)
 try:
  with sqlite3.connect(output) as db:
   for order,identity,digest,status in db.execute('SELECT capture_order,identity_key,input_hash,status FROM captures').fetchall():
    before=old.get(identity)
    if before and (before['capture_order']!=order or before['input_hash']!=digest):raise ValueError('capture_baseline_identity_changed')
    if status!='delivered' or (before and before['status']=='delivered'):continue
    target='blocked' if before and before['status']=='blocked' else 'pending'
    db.execute('UPDATE captures SET status=?,next_attempt_at=0,last_error=? WHERE capture_order=?',
     (target,'restored_from_pre_database_baseline; recheck permissions before replay',order))
    changed+=target=='pending';blocked+=target=='blocked'
   if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('capture_replay_integrity_failed')
 except Exception:
  output.unlink(missing_ok=True);raise
 return {'prepared_copy':str(output),'pending_replay_rows':changed,'blocked_for_permission_review_rows':blocked,
  'input_unchanged':True,'identity_keys_input_hashes_and_attempt_counts_preserved':True,'automatic_delivery_performed':False,
  'permission_revalidation_required':True}


def reference_report(paths,ids,missing,relocations,wanted,witnesses,pg_metadata=None):
 """Separate available dependencies, unresolved identities and intentional scope."""
 groups=collections.defaultdict(set);identities=set();details=[]
 for path in paths:
  identity='session:'+native_session_id(path) if native_session_id(path) else 'path:'+path
  identities.add(identity)
 for sid in ids:identities.add('session:'+sid)
 for row in missing:
  if row['kind']=='session_id':kind='unresolved_session_identity_no_available_native_candidate';identity='session:'+row['session_id']
  else:
   path=row['locator'];identity='session:'+native_session_id(path) if native_session_id(path) else 'path:'+path
   if '/.codex/' in path or '/.claude/' in path or '/.evolving-profile/claude-code/' in path:kind='preexisting_unresolved_native_locator'
   elif path.startswith(('/tmp/','/private/var/','/var/folders/')):kind='intentional_exclusion_temporary_frame_locator'
   else:kind='intentional_exclusion_external_project_locator'
  groups[kind].add(identity);details.append({**row,'classification':kind,'backup_induced_loss':False})
 for row in (pg_metadata or {}).get('non_native_source_references',[]):
  path=row.get('locator')
  if not isinstance(path,str):continue
  if any(part in path for part in ('/.codex/memories','/rollout_summaries/','/cache/','/catalog/')):kind='derived_cache_metadata_retained_in_postgresql'
  elif path.startswith(('/tmp/','/private/var/','/var/folders/')):kind='intentional_exclusion_temporary_project_reference'
  elif any(token in path for token in ('/.hindsight/audits/','/.hindsight/change-sets/')):kind='retired_audit_or_program_metadata_retained_in_postgresql'
  elif not path.startswith(('/', '~/')) and path.endswith('.md'):kind='logical_imported_document_reference_retained_in_postgresql'
  elif path.startswith(('/', '~/')):kind='intentional_exclusion_external_project_file'
  else:kind='non_file_metadata_reference_retained_in_postgresql'
  groups[kind].add('metadata:'+path)
 groups['unresolved_session_identity_no_available_native_candidate']-=groups['preexisting_unresolved_native_locator']
 by_source={w['source_locator']:w for w in witnesses}
 available=set(wanted);backed=set(by_source)
 return {'schema':'evolving-profile.backup-source-coverage.v1','reference_path_count':len(paths),
  'reference_session_id_count':len(ids),'unique_reference_identity_count':len(identities),
  'cross_kind_or_path_alias_duplicate_count':len(paths)+len(ids)-len(identities),
  'available_required_source_files':len(available),'available_required_plain_files':sum(not p.endswith('.zst') for p in available),
  'available_required_zstd_files':sum(p.endswith('.zst') for p in available),
  'source_witness_files_created':len(backed),'present_required_files_omitted':len(available-backed),
  'unique_reference_classification_counts':{k:len(v) for k,v in groups.items()},
  'resolved_retired_or_compressed_path_aliases':len(relocations),
  'unresolved_details':details,
  'boundary':'Available candidate files are not proof of historic byte locators. PG hash/offset results are separate; no missing source is fabricated.'}


def verify_pg_witness_locators(metadata,witness_indexes):
 counts=collections.Counter();details=[]
 for locator in (metadata or {}).get('record_locators',[]):
  expected=locator.get('raw_line_sha256');offset=locator.get('byte_offset')
  path=locator.get('transcript_path') or locator.get('source_path');sid=locator.get('session_id')
  candidates=[w for w in witness_indexes if path and w['source_locator']==path]
  if not candidates and path:candidates=[w for w in witness_indexes if native_filename(w['source_locator'])==native_filename(path)]
  if not candidates and sid:candidates=[w for w in witness_indexes if native_session_id(w['source_locator'])==sid]
  matches=[(w,r) for w in candidates for r in w['records'] if r['raw_line_sha256']==expected]
  exact=[(w,r) for w,r in matches if type(offset) is int and r['original_byte_offset']==offset]
  if not candidates:status='preexisting_native_candidate_unavailable'
  elif not isinstance(expected,str) or not re.fullmatch('[a-f0-9]{64}',expected) or type(offset) is not int or offset<0:status='preexisting_locator_shape_unverified'
  elif len(exact)==1:status='original_logical_offset_and_raw_hash_verified' if exact[0][0]['source_locator']==path else 'relocated_candidate_logical_offset_and_raw_hash_verified'
  elif len(exact)>1:status='matching_offset_hash_in_multiple_available_versions'
  elif len(matches)==1:status='raw_hash_found_but_original_offset_changed'
  elif len(matches)>1:status='raw_hash_found_at_multiple_other_locations'
  else:status='raw_hash_not_found_in_current_available_versions'
  counts[status]+=1
  details.append({'source_locator':path,'session_id':sid,'expected_byte_offset':offset,'raw_line_sha256':expected,
   'status':status,'available_candidate_count':len(candidates),'matching_hash_count':len(matches),
   'source_fact_attribution_rewritten':False})
 return {'schema':'evolving-profile.pg-source-witness-verification.v1','locator_count':sum(counts.values()),
  'classification_counts':dict(counts),'locators':details,'external_fact_verified':False,
  'boundary':'Exact recorded byte/hash witness only; no automatic historic locator repair or fact endorsement.'}


def build(state_root,home_root,output,report_path,*,capture_snapshot=None,core_snapshot=None,pg_source_locators=None,cas=None):
 state_root=Path(state_root).absolute();home_root=Path(home_root).absolute();output=Path(output).absolute()
 if output.exists():raise ValueError('output_already_exists')
 output.parent.mkdir(parents=True,exist_ok=True);started=now();paths=set();ids=set();rows=[];selected={};missing=[];raw_hashes=set();owned_sources=set();witnesses=[];witness_indexes=[]
 host_roots={'codex-sessions':home_root/'.codex/sessions','codex-archived':home_root/'.codex/archived_sessions',
             'claude-projects':home_root/'.claude/projects','ep-claude-rollouts':state_root/'claude-code/rollouts',
             'ep-claude-transcripts':state_root/'claude-code/transcripts'}
 with tempfile.TemporaryDirectory(prefix='.data-sidecars-',dir=output.parent) as temp:
  stage=Path(temp)
  def add(source,archive_path,category,*,expected_sha=None,expected_bytes=None,scan_refs=True):
   source=Path(source)
   if str(source) in selected:return selected[str(source)]
   # The pre-database core snapshot already staged some archive paths (BACKUP_FILES entries); a later tree/flat-dir pass over the
   # same file must not stage it again, or the CAS ingest unlinks the first copy and the second put_file fails.
   prior=next((r for r in rows if r['archive_path']==archive_path),None)
   if prior is not None:selected[str(source)]=prior;return prior
   owner=state_root if source.is_relative_to(state_root) else next((p for p in host_roots.values() if source.is_relative_to(p)),None)
   if owner is None:raise ValueError('source_outside_allowlist')
   plain_file(source,owner)
   if cas is not None and expected_sha is not None:
    t0=now();res=cas.put_file(source,expected_sha,expected_bytes)
    row={'archive_path':archive_path,'source_locator':str(source),'category':category,'bytes':res['bytes'],'sha256':res['sha256'],
         'snapshot':{'method':'immutable_content_addressed_blob_hash_verified','started_at':t0,'finished_at':now()},'cas':{'chunks':res['chunks']}}
    rows.append(row);selected[str(source)]=row
    return row
   target=stage/archive_path;target.parent.mkdir(parents=True,exist_ok=True)
   snap=sqlite_snapshot(source,target) if source.suffix in {'.sqlite','.sqlite3'} else copy_snapshot(source,target)
   digest=sha(target);size=target.stat().st_size
   if expected_sha is not None and (digest!=expected_sha or size!=expected_bytes):raise ValueError('referenced_blob_hash_mismatch')
   os.chmod(target,0o600)
   row={'archive_path':archive_path,'source_locator':str(source),'category':category,'bytes':size,'sha256':digest,'snapshot':snap}
   rows.append(row);selected[str(source)]=row
   if scan_refs:
    for value in staged_documents(source,target):references(value,paths,ids);raw_references(value,raw_hashes)
   return row
  core_metadata=None;pg_metadata=None
  if core_snapshot:
   frozen=Path(core_snapshot);core=json.loads((frozen/'core.json').read_text())
   if core.get('schema')!='evolving-profile.pre-database-data-snapshot.v1':raise ValueError('core_snapshot_invalid')
   for row in core['files']:
    relative=row['archive_path']
    if not relative.startswith('ep/') or not permitted_archive_path(relative):raise ValueError('core_snapshot_path_invalid')
    source=plain_file(frozen/relative,frozen)
    if sha(source)!=row['sha256'] or source.stat().st_size!=row['bytes']:raise ValueError('core_snapshot_hash_changed')
    dest=stage/relative;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,dest);os.chmod(dest,0o600)
    rows.append(row)
    for value in staged_documents(source,source):references(value,paths,ids);raw_references(value,raw_hashes)
   core_metadata={k:v for k,v in core.items() if k!='files'}
   core_metadata['snapshot_sha256']=sha(frozen/'core.json')
  else:
   for name in FILES:
    source=state_root/name
    if source.exists():add(source,'ep/'+name,'sqlite_data' if source.suffix in {'.sqlite','.sqlite3'} else 'active_data')
  for name,suffixes in TREES.items():
   if core_snapshot and name=='context/coverage':continue
   root=state_root/name
   if not root.exists():continue
   if root.is_symlink():raise ValueError('symlink_not_allowed')
   for directory,dirs,files in os.walk(root,followlinks=False):
    dirs[:]=[d for d in dirs if not d.startswith('.')]
    for filename in sorted(files):
     source=Path(directory)/filename
     if source.suffix in suffixes and not any(marker in filename for marker in ('.pre-','.bak','.tmp')):
      if name.startswith('claude-code/'):owned_sources.add(source)
      else:add(source,'ep/'+str(source.relative_to(state_root)),'coverage_data')
  # EP 7.0 new state: evaluation bank and results, turn traces, model tiers, preference backfill workdir. Evaluation
  # output and traces are not evidence sources, so their JSON is not scanned for source references.
  ep7_included=[];ep7_skipped_config=[]
  for name in ep7.BACKUP_TREES:
   root=state_root/name
   if not root.exists():continue
   if root.is_symlink():raise ValueError('symlink_not_allowed')
   for directory,dirs,files in os.walk(root,followlinks=False):
    dirs[:]=[d for d in dirs if not d.startswith('.')]
    for filename in sorted(files):
     source=Path(directory)/filename
     if source.suffix in ep7.BACKUP_TREES[name] and not any(marker in filename for marker in ('.pre-','.bak','.tmp')):
      add(source,'ep/'+str(source.relative_to(state_root)),'ep7_state',scan_refs=False);ep7_included.append(str(source.relative_to(state_root)))
  for name,suffixes in ep7.BACKUP_FLAT_DIRS.items():
   root=state_root/name
   if not root.is_dir() or root.is_symlink():continue
   for source in sorted(root.iterdir()):
    if source.is_file() and not source.is_symlink() and source.suffix in suffixes and not source.name.startswith('.') and not any(marker in source.name for marker in ('.pre-','.bak','.tmp')):
     add(source,'ep/'+str(source.relative_to(state_root)),'ep7_state',scan_refs=False);ep7_included.append(str(source.relative_to(state_root)))
  for filename in ep7.CONFIG_NAMES+ep7.LOCAL_CONFIG_NAMES:
   source=state_root/('config' if filename in ep7.LOCAL_CONFIG_NAMES else 'runtime/config')/filename
   if not source.is_file():continue
   if ep7.config_has_secret(source.read_text(encoding='utf-8',errors='replace')):ep7_skipped_config.append(filename);continue
   add(source,'ep/'+ep7.CONFIG_ARCHIVE_DIR+'/'+filename,'ep7_config',scan_refs=False);ep7_included.append(ep7.CONFIG_ARCHIVE_DIR+'/'+filename)
  if pg_source_locators:
   pg_path=Path(pg_source_locators);pg_metadata=json.loads(pg_path.read_text())
   if pg_metadata.get('schema')!='evolving-profile.pg-source-dependencies.v1':raise ValueError('pg_source_dependencies_invalid')
   for locator in pg_metadata.get('record_locators',[]):references(locator,paths,ids);raw_references(locator,raw_hashes)
   for locator in pg_metadata.get('native_path_locators',[]):references(locator,paths,ids)
   relative='ep/restore-metadata/pg-source-dependencies.json';dest=stage/relative;dest.parent.mkdir(parents=True,exist_ok=True)
   shutil.copyfile(pg_path,dest);os.chmod(dest,0o600)
   rows.append({'archive_path':relative,'source_locator':'same_PostgreSQL_exported_snapshot_structured_metadata',
    'category':'replay_metadata','bytes':dest.stat().st_size,'sha256':sha(dest),
    'snapshot':{'method':'same_pg_export_snapshot','started_at':pg_metadata['started_at'],'finished_at':pg_metadata['finished_at']}})
  # Read exactly the same capture snapshot packaged by the caller, not a later
  # live capture state. It references immutable external tool-response objects.
  capture=Path(capture_snapshot) if capture_snapshot else state_root/'memory-os/capture/capture.sqlite3'
  capture_basis={'included_separately':bool(capture_snapshot),'reference_read_started_at':now()}
  if capture_snapshot and not capture.exists():raise ValueError('capture_snapshot_missing')
  if capture.exists():
   objects={}
   with sqlite3.connect('file:'+str(capture)+'?mode=ro',uri=True) as db:
    db.execute('BEGIN')
    for (raw,) in db.execute('SELECT envelope_json FROM captures'):
     envelope=json.loads(raw)
     # Only capture's own provenance frame is a strong dependency. Never
     # recursively promote tool-response examples/candidates into source needs.
     source_payload=envelope.get('source_payload') or {}
     frame={k:envelope[k] for k in SESSION_KEYS|PATH_KEYS if k in envelope}
     frame.update({k:source_payload[k] for k in SESSION_KEYS|PATH_KEYS if k in source_payload})
     record=source_payload.get('source_record')
     if isinstance(record,dict):frame['source_record']=record
     references(frame,paths,ids);raw_references(frame,raw_hashes)
     receipt=(envelope.get('source_payload') or {}).get('tool_response_archive')
     if receipt is not None:
      digest=receipt.get('sha256','');expected=f'tool-response-archive/objects/{digest[:2]}/{digest}.bin'
      if (receipt.get('schema')!='ham.tool-response-archive.v1' or not re.fullmatch('[a-f0-9]{64}',digest)
          or receipt.get('object_path')!=expected or type(receipt.get('bytes')) is not int):raise ValueError('referenced_blob_receipt_invalid')
      objects[expected]=(digest,receipt['bytes'])
   for name,(digest,size) in sorted(objects.items()):
    add(state_root/'memory-os/capture'/name,'ep/memory-os/capture/'+name,'original_tool_evidence',expected_sha=digest,expected_bytes=size)
   if capture_snapshot:capture_basis.update(snapshot_sha256=sha(capture),snapshot_bytes=capture.stat().st_size)
  capture_basis['reference_read_finished_at']=now()
  # Resolve only EP-linked session IDs/locators; do not include whole host history.
  by_name=collections.defaultdict(list);by_id=collections.defaultdict(list)
  for key,root in host_roots.items():
   if not root.exists():continue
   if root.is_symlink():raise ValueError('symlink_not_allowed')
   for directory,dirs,files in os.walk(root,followlinks=False):
    dirs[:]=[d for d in dirs if not (Path(directory)/d).is_symlink()]
    for name in files:
     if not name.endswith(('.jsonl','.jsonl.zst')):continue
     path=Path(directory)/name;by_name[native_filename(path)].append((key,root,path))
     sid=native_session_id(path)
     if sid:by_id[sid].append((key,root,path))
  wanted={};relocations=[]
  for original in sorted(paths):
   source=Path(original);matches=[]
   for key,root in host_roots.items():
    if source.is_relative_to(root) and source.is_file():matches=[(key,root,source)];break
   if not matches:matches=by_name.get(native_filename(source),[])
   if matches:
    for key,root,path in matches:
     wanted[str(path)]=(key,root,path)
     if str(path)!=original:relocations.append({'recorded_locator':original,'available_locator':str(path),'basis':'matching_filename_candidate; revalidate_source_identity_on_restore'})
   else:missing.append({'kind':'recorded_source_locator','locator':original,'status':'not_available_at_backup'})
  for sid in sorted(ids):
   matches=by_id.get(sid,[])
   if matches:
    for key,root,path in matches:wanted[str(path)]=(key,root,path)
   else:missing.append({'kind':'session_id','session_id':sid,'status':'not_available_at_backup'})
  for path in owned_sources:
   wanted[str(path)]=('ep-owned',state_root,path)
  for key,root,path in sorted(wanted.values(),key=lambda item:str(item[2])):
   plain_file(path,root)
   prefix='source-witnesses/'+hashlib.sha256(str(path).encode()).hexdigest()
   side={};witness=source_witness(path,stage/prefix,raw_hashes,cas,side);witness_indexes.append(witness);witnesses.append({k:v for k,v in witness.items() if k!='records'})
   for filename in ('source.jsonl','index.json'):
    target=stage/prefix/filename
    if filename=='source.jsonl' and side.get('chunks') is not None:
     rows.append({'archive_path':prefix+'/'+filename,'source_locator':str(path),'category':'source_record_witnesses','bytes':witness['projected_bytes'],
       'sha256':witness['projected_sha256'],'snapshot':{'method':'selected_original_records','started_at':witness['started_at'],'finished_at':witness['finished_at']},
       'cas':{'chunks':side['chunks']}});continue
    rows.append({'archive_path':prefix+'/'+filename,'source_locator':str(path),'category':'source_record_witnesses',
      'bytes':target.stat().st_size,'sha256':sha(target),'snapshot':{'method':'selected_original_records',
      'started_at':witness['started_at'],'finished_at':witness['finished_at']}})
  source_coverage=reference_report(paths,ids,missing,relocations,wanted,witnesses,pg_metadata)
  pg_witness_check=verify_pg_witness_locators(pg_metadata,witness_indexes)
  if source_coverage['present_required_files_omitted']:raise ValueError('available_source_dependency_not_archived')
  if not rows:raise ValueError('no_data_sidecars_found')
  totals=collections.Counter()
  for row in rows:totals[row['category']]+=row['bytes']
  manifest={'schema':SCHEMA,'content_kind':'data_only_sidecars','backup_scope':'data_only',
   'started_at':started,'finished_at':now(),'file_count':len(rows),'payload_bytes':sum(r['bytes'] for r in rows),
   'category_bytes':dict(totals),'files':rows,'capture_reference_basis':capture_basis,'pre_database_core_snapshot':core_metadata,
   'source_relocations':relocations,'source_witnesses':witnesses,'source_reference_coverage':source_coverage,'pg_source_witness_verification':pg_witness_check,
   'unavailable_source_references':[r for r in source_coverage['unresolved_details'] if r['classification'].startswith(('preexisting_','unresolved_'))],
   'source_coverage':'selected_original_record_witnesses_for_available_EP_sources; host_execution_logs_excluded; preexisting_unavailable_sources_not_fabricated',
   'excluded_system_components':EXCLUDED,
   'ep7_state':{'included_tree_and_config_files':len(ep7_included),'config_skipped_for_secret_like_content':ep7_skipped_config,
    'backed_up_lists':'ep7_state_paths.BACKUP_FILES, BACKUP_TREES, CONFIG_NAMES','not_backed_up_by_design':ep7.NOT_BACKED_UP},
   'consistency':'Each SQLite is an online-backup snapshot; JSON files are stable opened-file copies; JSONL files are complete prefixes. Components are sequential snapshots, not a cross-database atomic point.',
   'restore':{'namespace_bindings':{'ep':'EP_STATE_ROOT','source-witnesses':'EP_STATE_ROOT/source-witnesses'},
      'required_external_artifacts':['same-set PostgreSQL custom dump','same-set capture SQLite snapshot'],
      'order':['Install compatible EP separately with recording/automatic workers disabled.',
       'Restore PostgreSQL and integrity-check capture SQLite; verify this archive before extraction.',
       'Restore sidecar SQLite snapshots without old WAL/SHM; verify source witnesses. Materialize only into a new isolated EP source root; never overwrite native host history.',
       'Apply explicit old-to-projected locator mappings through an owning source migration. Existing automatic native relocation does not accept arbitrary projection roots.',
       'Prepare a NEW capture restore copy with --replay-capture and the pre-PostgreSQL baseline; do not trust later delivered statuses. Preserve blocked rows and attempts/idempotency identities.',
       'Revalidate scope, permissions, source paths/revisions and accepted summaries before enabling workers.',
       'Rebuild derived artifacts that are not in the archive: '+'; '.join(f'{k}: {v}' for k,v in ep7.REBUILD_AFTER_RESTORE.items())+'. PostgreSQL restore must come from the full pg_dump (it carries memory_units/invalidated_memory_units superseded_by_id and supersession_scope, superseded_claim_tombstones and memory_unit_warm); the hindsight-admin zip backup needs the table list from the 7.0 patch (see api tools backup_drill).',
       'EP 7.0 state: ep/eval/memory-golden (bank + results; contains personal data), ep/eval/outcome-signals and ep/eval/utility (SQLite snapshots, restore without WAL/SHM), ep/audit/turn-traces (append-only; restore before any new trace is written), ep/model-tiers, ep/mechanisms, ep/guidance-v1/preference-review-queue.json and ep/guidance-v1/preference-backfill, ep/knowledge-plane governance ledgers. Copy them back under EP_STATE_ROOT with the same relative path while workers are stopped; ep/config-7/* are reference copies of the release config files (compare with the installed config, do not overwrite blindly).'],
      'operational_credential_files_included':False,'encryption_key_included':False,
      'original_data_may_contain_sensitive_text':True,'programs_and_host_settings_included':False}}
  (stage/'DATA_MANIFEST.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2));os.chmod(stage/'DATA_MANIFEST.json',0o600)
  if cas is not None:
   # Content-addressed mode: ingest what was staged (unchanged chunks are not rewritten), then write the small set manifest.
   for row in rows:
    if 'cas' in row:continue
    staged=stage/row['archive_path'];res=cas.put_file(staged,row['sha256'],row['bytes']);row['cas']={'chunks':res['chunks']};staged.unlink()
   manifest['storage']={'format':'ep-cas-v1','chunk_bytes':4194304,'compression':'zstd-3','encryption':'AES-256-GCM; key=PBKDF2-HMAC-SHA256(600000 iter) of the same Keychain secret',
     'object_id':'HMAC-SHA256(plaintext chunk)','run':dict(cas.stats)}
   cas.write_set(output,manifest);os.chmod(output,0o600);verified=cas.verify_set(output,deep_ids=cas.new_ids)
  else:
   partial=output.with_name(output.name+'.partial')
   try:
    partial.touch(mode=0o600,exist_ok=False)
    with tarfile.open(partial,'w:gz',compresslevel=6) as archive:
     for row in sorted(rows,key=lambda item:item['archive_path']):archive.add(stage/row['archive_path'],arcname=row['archive_path'],recursive=False)
     archive.add(stage/'DATA_MANIFEST.json',arcname='DATA_MANIFEST.json',recursive=False)
    os.chmod(partial,0o600);verified=verify_archive(partial);os.replace(partial,output)
   finally:
    if partial.exists():partial.unlink()
 report={'schema':SCHEMA,'content_kind':'data_only_sidecars','backup_scope':'data_only',
  'started_at':started,'finished_at':now(),'compressed_bytes':output.stat().st_size,'archive_sha256':sha(output),
  **verified,'category_bytes':dict(totals),'source_relocation_count':len(relocations),'source_witness_count':len(witnesses),
  'original_source_bytes':sum(w['original_captured_bytes'] for w in witnesses),
  'selected_source_record_bytes':sum(w['projected_bytes'] for w in witnesses),
  'unavailable_source_reference_count':sum(v for k,v in source_coverage['unique_reference_classification_counts'].items() if k.startswith(('preexisting_','unresolved_'))),
  'source_reference_coverage':{k:v for k,v in source_coverage.items() if k!='unresolved_details'},
  'pg_source_witness_verification':{k:v for k,v in pg_witness_check.items() if k!='locators'},'capture_snapshot_sha256':capture_basis.get('snapshot_sha256'),
  'excluded_system_components':EXCLUDED,'consistency':manifest['consistency'],'pre_database_core_snapshot':core_metadata}
 if cas is not None:report['storage']=manifest['storage']
 Path(report_path).write_text(json.dumps(report,ensure_ascii=False,indent=2));os.chmod(report_path,0o600)
 return report


def main():
 p=argparse.ArgumentParser();p.add_argument('--state-root',type=Path);p.add_argument('--home-root',type=Path)
 p.add_argument('--output',type=Path);p.add_argument('--report',type=Path);p.add_argument('--capture-snapshot',type=Path)
 p.add_argument('--verify',type=Path);p.add_argument('--verify-witness',type=Path);p.add_argument('--freeze-core',type=Path);p.add_argument('--core-snapshot',type=Path);p.add_argument('--pg-source-locators',type=Path);p.add_argument('--postgres-dump',type=Path)
 p.add_argument('--replay-capture',type=Path);p.add_argument('--replay-baseline',type=Path);p.add_argument('--replay-output',type=Path)
 p.add_argument('--materialize-witness',type=Path);p.add_argument('--restore-root',type=Path)
 p.add_argument('--cas-root',type=Path);p.add_argument('--cas-key-file',type=Path);a=p.parse_args()
 if a.postgres_dump:
  if not a.pg_source_locators:p.error('postgres dump requires pg-source-locators output')
  result=postgres_snapshot(a.postgres_dump,a.pg_source_locators)
 elif a.freeze_core:
  if not a.state_root:p.error('freeze-core requires state-root')
  result=freeze_core(a.state_root,a.freeze_core)
 elif a.replay_capture:
  if not a.replay_baseline or not a.replay_output:p.error('replay requires baseline and a new output path')
  result=prepare_capture_replay(a.replay_capture,a.replay_baseline,a.replay_output)
 elif a.verify:result=verify_archive(a.verify)
 elif a.verify_witness:result=verify_witness(a.verify_witness)
 elif a.materialize_witness:
  if not a.restore_root:p.error('materialization requires a new restore-root')
  result=materialize_witness(a.materialize_witness,a.restore_root)
 else:
  if not all((a.state_root,a.home_root,a.output,a.report)):p.error('build requires state-root, home-root, output and report')
  cas=None
  if a.cas_root:
   if not a.cas_key_file:p.error('cas requires --cas-key-file')
   sys.path.insert(0,str(Path(__file__).resolve().parent));import ep_cas;cas=ep_cas.Store(a.cas_root,a.cas_key_file)
  result=build(a.state_root,a.home_root,a.output,a.report,capture_snapshot=a.capture_snapshot,core_snapshot=a.core_snapshot,pg_source_locators=a.pg_source_locators,cas=cas)
 print(json.dumps(result,ensure_ascii=False))
if __name__=='__main__':main()
