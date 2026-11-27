"""Read-only per-file reconciliation. Never mark ledger state complete."""
import os
import argparse, hashlib, json
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from sms_calendar_plan import scheduling_checks
from sms_model_guard import reviewed_deadlines
TZ=ZoneInfo('Asia/Shanghai')
STATE=Path(os.environ.get('COURT_STATE_DIR',str(Path.home()/'Library/Application Support/CourtSMSMonitor')))
ARCHIVE=Path(os.environ.get('COURT_DOWNLOAD_ROOT',str(Path.home()/'Desktop/法院材料汇总')))
def parse_time(value):
 try:
  d=datetime.fromisoformat(str(value).replace('Z','+00:00'))
  return d.replace(tzinfo=TZ) if d.tzinfo is None else d.astimezone(TZ)
 except (ValueError,TypeError):return None

def track_document(doc,state,deadlines=None):
 decision=doc.get('decision',{}); expected=list(decision.get('events',[]))
 keys=set(decision.get('receipt_group_keys',[]))
 if deadlines is None:deadlines=reviewed_deadlines(state)
 keys.update(deadlines.get(doc.get('id'),{}))
 keys.update(e.get('event_key') for e in expected if e.get('event_key'))
 for key,g in state.get('receipt_groups',{}).items():
  for e in g.get('receipt_decision',{}).get('events',[]):
   if any(m.get('id')==doc.get('id') for m in e.get('receipt_documents',[])):keys.add(key)
 # Source-backed event keys may be recorded on the document instead of decision.
 keys.update(k for k in doc.get('events',[]) if isinstance(k,str))
 # Follow merged aliases; old removed receipt entries are not extra obligations.
 resolved=set()
 for key in keys:
  seen=set()
  while state.get('events',{}).get(key,{}).get('merged_into') and key not in seen:
   seen.add(key);key=state['events'][key]['merged_into']
  resolved.add(key)
 keys=resolved
 receipts=[state.get('events',{}).get(k,{}) for k in sorted(keys)]
 checks=decision.get('pending_checks',[]);unresolved=decision.get('unresolved',[])
 if decision.get('sms_calendar_policy'):
  checks,unresolved=scheduling_checks(decision)
 issues=[]
 if doc.get('ocr_status') not in ('complete','partial'):issues.append('OCR未完成')
 if not decision.get('all_pages_reviewed') or doc.get('review_status')=='pending':issues.append('全文审查未完成')
 elif doc.get('review_status')=='ready':issues.append('日程回读未完成')
 if doc.get('context_refresh_needed'):issues.append('新材料关联待复核')
 if len(keys)<len(expected):issues.append('审查事项缺少登记标识')
 for key,receipt in zip(sorted(keys),receipts):
  if not receipt.get('uid') or not receipt.get('verified'):issues.append('日程缺失或未核验：'+key)
  elif not receipt.get('extras_verified'):issues.append('附件内容未核验：'+key)
  elif receipt.get('sync_pending') or receipt.get('attachment_sync_state')!='uploaded':issues.append('附件云端状态待核：'+key)
 if checks or unresolved:issues.append('存在待核事项')
 if not issues and not keys and not expected and decision.get('all_pages_reviewed') and not checks and not unresolved and doc.get('review_status')=='complete':outcome='已审查，无需日程'
 elif issues:outcome='待处理或待核'
 elif keys:outcome='登记台账已核验，仍须核对实际日历'
 else:outcome='去向未明确';issues.append(outcome)
 return {'document_id':doc.get('id'),'case_number':doc.get('case_number'),'sha256':doc.get('sha256'),'paths':doc.get('paths',[]),'ocr_status':doc.get('ocr_status'),'review_status':doc.get('review_status'),'outcome':outcome,'issues':issues,'event_keys':sorted(keys),'calendar_uids':[r.get('uid') for r in receipts if r.get('uid')],'pending_checks':checks,'unresolved':unresolved,'worker_retry_at':doc.get('worker_retry_at')}

def reconcile(state,archive,now):
 start=datetime.combine((now-timedelta(days=1)).date(),datetime.min.time(),TZ)
 documents=state.get('documents',{});index={}
 deadlines=reviewed_deadlines(state)
 for d in documents.values():
  for p in d.get('paths',[]):index[(str(Path(p)),d.get('sha256'))]=d
 rows={};errors=[];matched=set()
 for file in archive.rglob('.delivery_manifest.json'):
  try:
   manifest=json.loads(file.read_text());downloaded=parse_time(manifest.get('verified_at'))
   if downloaded is None:errors.append({'manifest':str(file),'issue':'缺少可验证下载时间'});continue
   if downloaded>now:continue
   for item in manifest.get('documents',[]):
    p=Path(item.get('path',''));p=p if p.is_absolute() else file.parent/p
    sha=item.get('sha256');doc=index.get((str(p),sha));key=(str(p),sha)
    if downloaded<start and doc is not None:continue
    if key in matched:continue
    matched.add(key)
    row=track_document(doc,state,deadlines) if doc else {'document_id':None,'case_number':file.parent.parent.name,'paths':[str(p)],'sha256':sha,'outcome':'下载后未进入逐份台账','issues':['下载后未入队'],'event_keys':[],'calendar_uids':[]}
    row.update(download_verified_at=manifest.get('verified_at'),received_at=manifest.get('received_at'),scope='今日及前一日下载' if downloaded>=start else '历史下载未入队')
    if not p.is_file():row['issues'].append('原文件缺失')
    elif hashlib.sha256(p.read_bytes()).hexdigest()!=sha:row['issues'].append('原文件哈希与下载清单不符')
    rows[doc['id'] if doc else str(key)]=row
  except (OSError,ValueError,TypeError) as e:errors.append({'manifest':str(file),'issue':type(e).__name__})
 for id,d in documents.items():
  if id in rows:continue
  row=track_document(d,state,deadlines)
  if row['issues']:row['scope']='历史未完成';rows[id]=row
 return {'checked_at':now.isoformat(),'window_start':start.isoformat(),'window_end':now.isoformat(),'read_only':True,'actual_calendar_checked':False,'manifest_errors':errors,'files':list(rows.values()),'file_count':len(rows),'attention_count':sum(bool(r['issues']) for r in rows.values()),'note':'文件与日程为多对多关系，不直接比较数量。此输出只核对原件与台账，必须继续读取实际日历；无法读取不得报告全部正常。'}

def main():
 p=argparse.ArgumentParser();p.add_argument('--output',type=Path);a=p.parse_args()
 state=json.loads((STATE/'document_review.json').read_text());result=reconcile(state,ARCHIVE,datetime.now(TZ));text=json.dumps(result,ensure_ascii=False,indent=2)
 if a.output:a.output.parent.mkdir(parents=True,exist_ok=True);a.output.write_text(text+'\n')
 else:print(text)
if __name__=='__main__':main()
