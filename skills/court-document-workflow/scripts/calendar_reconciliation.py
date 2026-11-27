"""Read-only Calendar/PDF inspection for a document_tracking report.
No ledger transaction, Calendar write or attachment replacement is allowed here.
"""
import os
import argparse,json,sys,tempfile
from pathlib import Path
from datetime import datetime
sys.path.insert(0,str(Path(os.environ.get('COURT_RUNTIME_DIR',str(Path(__file__).resolve().parent/'runtime')))))
import court_document_review as ledger
from attachment_cache import inspect_cache
from sms_model_guard import reviewed_deadlines

def inspect_report(tracking,state):
 keys={key for row in tracking['files'] if row.get('scope')=='今日及前一日下载' for key in row.get('event_keys',[])}
 entries=list(state.get('documents',{}).values())+list(state.get('receipt_groups',{}).values());results=[]
 verified_deadlines={key:record[0] for grouped in reviewed_deadlines(state).values() for key,record in grouped.items()}
 for key in sorted(keys):
  previous=state.get('events',{}).get(key,{})
  event=verified_deadlines.get(key) or next((e for item in entries for slot in ('decision','receipt_decision') for e in item.get(slot,{}).get('events',[]) if e.get('event_key')==key),None)
  item={'event_key':key,'uid':previous.get('uid'),'checked':False,'checked_at':datetime.now().astimezone().isoformat()}
  if not previous.get('uid') or not event:
   item['reason']='缺少UID或原始方案';results.append(item);continue
  try:
   # Inspect rejects changed metadata and checks actual attachment bytes and alarms.
   plan={**event,**ledger.receipt_snapshot(previous),'calendar':ledger.CALENDAR_NAME,
    'start_timestamp':datetime.fromisoformat(previous['start_utc'].replace('Z','+00:00')).timestamp(),
    'end_timestamp':datetime.fromisoformat(previous['end_utc'].replace('Z','+00:00')).timestamp()}
   try:
    from types import SimpleNamespace
    cached=inspect_cache(plan)
    run=SimpleNamespace(returncode=0,stdout=json.dumps(cached))
   except (AssertionError,OSError,ValueError):
    with tempfile.TemporaryDirectory(prefix='court-read-only-') as tmp:
     p=Path(tmp)/'plan.json';p.write_text(json.dumps(plan,ensure_ascii=False));run=ledger.run_attachment_helper('review-inspect',p)
   if run.returncode==75:
    extra=inspect_cache(plan);ledger.verify_extras_receipt(event,extra)
    item.update(checked=True,extras_verified=True,metadata_preserved=True,cache_verified=True,remote_urls_registered=extra['remote_urls_registered'],attachment_count=len(extra['attachments']))
   elif run.returncode:
    item.update(reason={70:'日历信息与已核验方案不符',73:'无法找到唯一日程',74:'提醒未核验',75:'实际附件内容未能读回，不能判定丢失',77:'日历权限不可用'}.get(run.returncode,'日历附件检查未通过'),code=run.returncode)
   else:
    extra=json.loads(run.stdout);ledger.verify_extras_receipt(event,extra)
    assert extra.get('uid')==previous['uid'] and extra.get('event_key')==key
    item.update(checked=True,extras_verified=True,metadata_preserved=extra.get('metadata_preserved'),attachment_sync_state=extra.get('attachment_sync_state'),attachment_count=len(extra.get('attachments',[])),cache_verified=extra.get('cache_verified',False),remote_urls_registered=extra.get('remote_urls_registered'))
  except Exception as error:item.update(reason='未完成实际核验',error_type=type(error).__name__)
  results.append(item)
 return {'read_only':True,'scope':'今日及前一日下载所关联日程，历史未完成另列待办','checked_at':datetime.now().astimezone().isoformat(),'events':results,'all_expected_events_verified':bool(results) and all(x['checked'] for x in results),'note':'收件及确定截止分别核对。短信届满日期不详时只核对收件。全文审查状态单列。'}

def main():
 parser=argparse.ArgumentParser();parser.add_argument('--tracking',type=Path,required=True);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
 report=inspect_report(json.loads(args.tracking.read_text()),json.loads(ledger.LEDGER.read_text()))
 args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
 print(json.dumps({'events':len(report['events']),'verified':sum(x['checked'] for x in report['events']),'all_expected_events_verified':report['all_expected_events_verified']}))
if __name__=='__main__':main()
