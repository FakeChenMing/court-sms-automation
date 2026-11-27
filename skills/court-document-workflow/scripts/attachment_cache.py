"""Read actual Calendar cached PDFs by exact event/attachment IDs, never sources."""
import hashlib,sqlite3
from pathlib import Path
from datetime import datetime
ROOT=Path.home()/'Library/Group Containers/group.com.apple.calendar'

def inspect_cache(plan,root=ROOT):
 root=Path(root).resolve()
 with sqlite3.connect((root/'Calendar.sqlitedb').as_uri()+'?mode=ro',uri=True,timeout=2) as c:
  c.row_factory=sqlite3.Row
  events=c.execute('SELECT i.ROWID AS event_rowid,i.*,c.title AS calendar_name FROM CalendarItem i JOIN Calendar c ON c.ROWID=i.calendar_id WHERE i.UUID=?',(plan['uid'],)).fetchall()
  assert len(events)==1,'日程UID不唯一或不存在'
  event=events[0]
  assert event['calendar_name']==plan['calendar'],'日历不匹配'
  for key,column in [('title','summary'),('notes','description')]:assert (event[column] or '')==(plan.get(key) or ''),'日历信息发生变化'
  for key,column,tz_column in [('start_timestamp','start_date','start_tz'),('end_timestamp','end_date','end_tz')]:
   # Calendar stores all-day floating wall-clock seconds without UTC offset.
   offset=28800 if event['all_day'] and event[tz_column]=='_float' else 0
   assert abs(event[column]+978307200-plan[key]-offset)<.01,'日历时间发生变化'
  assert bool(event['all_day'])==bool(plan['all_day']),'全天属性发生变化'
  location=c.execute('SELECT title FROM Location WHERE ROWID=?',(event['location_id'],)).fetchone() if event['location_id'] else None
  assert (location[0] if location else '')==(plan.get('location') or ''),'日历地点发生变化'
  rows=c.execute('SELECT f.UUID,f.local_path,f.filename,f.url FROM Attachment a JOIN AttachmentFile f ON f.ROWID=a.file_id WHERE a.owner_id=?',(event['event_rowid'],)).fetchall()
  assert rows and len({r['UUID'] for r in rows})==len(rows),'附件标识缺失或重复'
  actual=[]
  for row in rows:
   assert row['UUID'] and row['local_path'],'附件尚未缓存'
   relative=Path(row['local_path']);assert not relative.is_absolute(),'非相对缓存路径'
   path=(root/relative).resolve();assert root in path.parents and path.is_file(),'缓存缺失或越界'
   actual.append({'attachment_uuid':row['UUID'],'file_name':row['filename'],'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'remote_available':bool(row['url']),'content_verified':True,'cache_path':str(path)})
  expected=plan['attachment_manifest'];attachments=[]
  for source in expected:
   matches=[a for a in actual if a['sha256']==source['sha256']];assert len(matches)==1,'原件对应的实际附件内容缺失或重复'
   attachments.append({**matches[0],'source_path':source['source_path']})
  alarms=[{'relative_minutes':r['trigger_interval']/60 if r['trigger_interval'] is not None else None,'absolute_timestamp':r['trigger_date']+978307200 if r['trigger_date'] is not None else None} for r in c.execute('SELECT * FROM Alarm WHERE calendaritem_owner_id=? AND COALESCE(disabled,0)=0',(event['event_rowid'],))]
  if plan.get('alarm_minutes') is not None:assert any(a['relative_minutes']==plan['alarm_minutes'] and a['absolute_timestamp'] is None for a in alarms),'提醒不符'
  result={'uid':plan['uid'],'event_key':plan['event_key'],'extras_verified':True,'metadata_preserved':True,'attachments':attachments,'attachment_inventory':actual,'alarms':alarms,'cache_verified':True,'remote_urls_registered':all(a['remote_available'] for a in actual),'evidence':'readonly_calendar_db_exact_uid_attachment_uuid_and_actual_cached_bytes'}
  # Identify the actual backing store; a Calendar title alone is not cloud proof.
  store=c.execute('SELECT s.type,s.name FROM Calendar cal JOIN Store s ON s.ROWID=cal.store_id WHERE cal.ROWID=?',(event['calendar_id'],)).fetchone()
  if store and store['type']==2 and (store['name'] or '').lower()=='icloud':
   uploaded=result['remote_urls_registered']
   result.update(attachment_sync_scope='icloud',attachment_sync_state='uploaded' if uploaded else 'pending',sync_pending=not uploaded,attachment_sync_evidence='remote_url_registered',attachment_sync_checked_at=datetime.now().timestamp())
  else:result['attachment_sync_scope']='local' if store and store['type']==0 else 'other'
  return result
