"""Prospective, per-event-and-content recovery of locally verified iCloud attachments."""
import argparse
import fcntl
import hashlib
import json
import os
import plistlib
import re
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path

from sms_model_guard import atomic, read_json

POLICY = 'court-sms-future-upload-once-v1'
CONSENT = 'attachment_upload_repair_consent.json'
BUNDLE_ID = os.environ.get('COURT_ATTACHMENT_BUNDLE_ID','org.courtworkflow.attachments')
WINDOW = 30 * 60
INVENTORY = ('attachment_uuid', 'file_name', 'sha256', 'remote_available')
METADATA = ('summary description location_id original_location_id start_date start_tz end_date end_tz '
            'all_day calendar_id url organizer_id status availability recurrence_id structured_location_id '
            'has_recurrences priority sequence attendees time_zone conference_url virtual_conference').split()


def consent_time(state):
    try:consent = read_json(Path(state)/CONSENT, {})
    except (ValueError, OSError):return None
    if not isinstance(consent,dict):return None
    stamp = consent.get('created_after')
    if consent.get('policy') == POLICY and consent.get('enabled') is True and type(stamp) in (int, float) and stamp > 0:
        return stamp
    return None


def ready_helper(state, legacy_binary):
    try:
        mark=read_json(Path(state)/'attachment_future_helper.json', {})
        candidate=Path(mark['executable_path']).resolve()
        app=candidate.parents[2]
        if app.suffix!='.app' or candidate.parent!=app/'Contents/MacOS':return None
        bundle=plistlib.loads((app/'Contents/Info.plist').read_bytes())
        if bundle.get('CFBundleIdentifier')!=BUNDLE_ID or bundle.get('CFBundleExecutable')!=candidate.name:return None
        if (mark.get('ready') is True and mark.get('bundle_id')==BUNDLE_ID
                and datetime.fromisoformat(mark['verified_at']).tzinfo is not None
                and mark.get('executable_sha256')==hashlib.sha256(candidate.read_bytes()).hexdigest()):
            return candidate
    except (AttributeError,ValueError,KeyError,IndexError,TypeError,OSError,plistlib.InvalidFileException):
        pass
    return None


def record_creation(state, event, receipt, state_dir):
    """Both claims come from successful native writes, never from OCR or guessed dates."""
    if not (event.get('sms_calendar_policy') is True and receipt.get('workflow_attachment_writer')==BUNDLE_ID
            and receipt.get('verified') is True
            and receipt.get('metadata_verified') is True and not event.get('existing_uid')
            and not event.get('manual_receipt_origin') and not event.get('metadata_only')
            and receipt.get('attachment_sync_scope') == 'icloud' and receipt.get('new_workflow_attachments')):
        return
    grant = consent_time(state_dir)
    try:
        created = datetime.fromisoformat(receipt['workflow_created_at'].replace('Z','+00:00')).timestamp()
    except (KeyError, TypeError, ValueError, AttributeError):
        return
    if grant is None or not grant < created <= time.time():
        return
    uid, key = receipt['uid'], event['event_key']
    if not uid or not key or '法院材料事项ID：'+key not in (receipt.get('notes') or '').splitlines():
        return
    if not isinstance(receipt['new_workflow_attachments'],list):return
    origins = {}
    for entry in receipt['new_workflow_attachments']:
        if not isinstance(entry,dict):return
        h, aid = entry.get('sha256'), entry.get('attachment_uuid')
        if (not isinstance(h,str) or not re.fullmatch(r'[0-9a-f]{64}',h) or not aid or h in origins):
            return
        sources = [s for s in event.get('attachment_manifest',[]) if s['sha256']==h]
        matches = [s for s in receipt.get('attachment_inventory',[]) if s.get('sha256')==h]
        if (len(sources)!=1 or len(matches)!=1 or matches[0].get('attachment_uuid')!=aid
                or matches[0].get('file_name')!=entry.get('file_name')):
            return
        if matches[0].get('remote_available') is False:
            origins[h] = dict(uuid=aid, file_name=entry['file_name'], source_path=sources[0]['source_path'])
    if origins:
        state.setdefault('sms_upload_origins',{}).setdefault(uid,dict(key=key,created=created,sources=origins))


def inventory(rows):
    projected = [{key:r[key] for key in INVENTORY} for r in rows]
    if (not projected or len({r['attachment_uuid'] for r in projected})!=len(projected)
            or any(not r['attachment_uuid'] or not r['file_name'] or not re.fullmatch(r'[0-9a-f]{64}',r['sha256'])
                   or type(r['remote_available']) is not bool for r in projected)):
        raise ValueError('无法核实完整附件库存')
    return sorted(projected,key=lambda r:r['attachment_uuid'])


def fingerprint(value):
    return hashlib.sha256(repr(value).encode()).hexdigest()


def snapshot(ledger, plan):
    from attachment_cache import inspect_cache
    cache=inspect_cache(plan,ledger.CALENDAR_DB.parent)
    if not (cache.get('cache_verified') and cache.get('attachment_sync_scope')=='icloud' and cache.get('uid')==plan['uid']):
        raise ValueError('附件缓存或iCloud归属不符')
    with sqlite3.connect(ledger.CALENDAR_DB.as_uri()+'?mode=ro',uri=True,timeout=2) as conn:
        conn.row_factory=sqlite3.Row
        event,=conn.execute('SELECT rowid AS rid,* FROM CalendarItem WHERE UUID=?',(plan['uid'],)).fetchall()
        alarm_fields_to_ignore = {'rowid','external_id','calendaritem_owner_id','last_modified','change_tracking_hash'}
        alarms=sorted(fingerprint(tuple((k,row[k]) for k in row.keys() if k.lower() not in alarm_fields_to_ignore))
                      for row in conn.execute('SELECT * FROM Alarm WHERE calendaritem_owner_id=?',(event['rid'],)))
        protected=fingerprint((tuple((k,event[k]) for k in METADATA if k in event.keys()),alarms))
    return dict(metadata=protected,inventory=inventory(cache['attachment_inventory']))


def helper(ledger, mode, plan):
    with tempfile.TemporaryDirectory(prefix='court-upload-once-') as temp:
        path=Path(temp)/'request.json';path.write_text(json.dumps(plan,ensure_ascii=False))
        result=ledger.run_attachment_helper(mode,path,force_native=True,use_future=True)
    if result.returncode:
        raise RuntimeError('原生附件核验程序返回 '+str(result.returncode))
    receipt=json.loads(result.stdout)
    if receipt.get('uid')!=plan['uid'] or receipt.get('event_key')!=plan['event_key']:
        raise ValueError('原生附件回执非本事项')
    return receipt


def single_source_plan(ledger, data, key, rec, sha, origin):
    candidates=list(data.get('receipt_groups',{}).values())+list(data.get('sms_page_deadlines',{}).values())+list(data.get('documents',{}).values())
    events=[e for item in candidates for slot in ('receipt_decision','decision') for e in item.get(slot,{}).get('events',[]) if e.get('event_key')==key]
    if not events or any(e.get('sms_calendar_policy') is not True for e in events):
        raise ValueError('缺少短信事件来源')
    event=events[0]
    for copy in events:
        if not any(x['source_path']==origin['source_path'] and x['sha256']==sha for x in copy.get('attachment_manifest',[])):
            raise ValueError('附件不在现行事项依据内')
    source=Path(origin['source_path'])
    if not source.is_file() or source.suffix.lower()!='.pdf' or ledger.digest(source)!=sha:
        raise ValueError('原PDF内容已变化')
    return {**event,**ledger.receipt_snapshot(rec),'calendar':ledger.CALENDAR_NAME,'exact_uid_inspection':True,
            'start_timestamp':datetime.fromisoformat(rec['start_utc'].replace('Z','+00:00')).timestamp(),
            'end_timestamp':datetime.fromisoformat(rec['end_utc'].replace('Z','+00:00')).timestamp(),
            'attachment_paths':[str(source)],'attachment_manifest':[{'source_path':str(source),'sha256':sha}]}


def reconcile(before, after, sha, old_id):
    old=[i for i in before['inventory'] if i['sha256']==sha]
    selected=[i for i in after['inventory'] if i['sha256']==sha]
    if len(old)!=1 or len(selected)!=1 or before['metadata']!=after['metadata'] or old[0]['file_name']!=selected[0]['file_name']:
        return 'protection_check_failed'
    byid={i['attachment_uuid']:i for i in after['inventory'] if i['sha256']!=sha}
    peers=[i for i in before['inventory'] if i['sha256']!=sha]
    if len(byid)!=len(peers):return 'protection_check_failed'
    for peer in peers:
        item=byid.get(peer['attachment_uuid'])
        if not item or item['sha256']!=peer['sha256'] or item['file_name']!=peer['file_name'] or peer['remote_available'] and not item['remote_available']:
            return 'protection_check_failed'
    new=selected[0]
    if new['remote_available']:return 'uploaded_verified'
    return 'replaced_pending' if new['attachment_uuid']!=old_id else 'attempt_unconfirmed'


def save_entry(ledger,uid,sha,entry):
    with ledger.transaction() as state:
        state.setdefault('sms_upload_recovery',{}).setdefault(uid,{})[sha]=entry


def advance(ledger, key, now=None):
    """Serialize with the Calendar writer. A reservation survives a timeout, kill or UUID change."""
    now=time.time() if now is None else now
    grant=consent_time(ledger.STATE_DIR)
    if grant is None:return
    with (ledger.STATE_DIR/'calendar_review.lock').open('a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        data=read_json(ledger.LEDGER);rec=data.get('events',{}).get(key,{})
        uid=rec.get('uid');owner=data.get('sms_upload_origins',{}).get(uid,{})
        if (not owner or owner.get('key')!=key or owner['created']<=grant or rec.get('verified') is not True
                or rec.get('attachment_sync_scope')!='icloud' or rec.get('merged_into') or rec.get('calendar_removed_by_receipt_merge')):return
        attempts=data.get('sms_upload_recovery',{}).get(uid,{})
        for sha, origin in owner['sources'].items():
            entry=dict(attempts.get(sha,{}))
            if entry.get('status')=='uploaded_verified':continue
            plan=single_source_plan(ledger,data,key,rec,sha,origin)
            current=snapshot(ledger,plan)
            if 'reserved_at' in entry:
                status=reconcile(entry['before'],current,sha,origin['uuid'])
                if status!=entry.get('status'):
                    entry.update(status=status,checked_at=now);save_entry(ledger,uid,sha,entry)
                if status in ('attempt_unconfirmed','protection_check_failed'):return True
                continue
            matches=[a for a in current['inventory'] if a['sha256']==sha]
            if len(matches)!=1 or matches[0]['attachment_uuid']!=origin['uuid'] or matches[0]['file_name']!=origin['file_name']:
                if entry:save_entry(ledger,uid,sha,{})
                continue
            if matches[0]['remote_available']:
                save_entry(ledger,uid,sha,dict(status='uploaded_verified',checked_at=now))
                continue
            if entry.get('before')!=current or now<entry.get('first_pending_at',now):
                save_entry(ledger,uid,sha,dict(status='observed_pending',first_pending_at=now,before=current))
                continue
            if now-entry['first_pending_at']<WINDOW:continue
            native=helper(ledger,'review-inspect',plan)
            if inventory(native['attachment_inventory'])!=current['inventory'] or not isinstance(native.get('alarms'),list):
                raise ValueError('日历原生附件或提醒的当前状态无法核实')
            if snapshot(ledger,plan)!=current or consent_time(ledger.STATE_DIR)!=grant or ledger.digest(Path(origin['source_path']))!=sha:
                raise ValueError('写入前授权、原件或日历内容已变化')
            req={**plan,'repair_authorization_id':POLICY,'expected_attachment_inventory':native['attachment_inventory'],
                 'expected_alarms':native['alarms'],'repair_attachments':[dict(attachment_uuid=origin['uuid'],sha256=sha,source_path=origin['source_path'])]}
            entry.update(status='reserved',reserved_at=now,checked_at=now)
            save_entry(ledger,uid,sha,entry)
            fd=os.open(ledger.STATE_DIR,os.O_RDONLY)
            try:os.fsync(fd)
            finally:os.close(fd)
            try:
                receipt=helper(ledger,'repair-local-upload',req)
                if receipt.get('repair_saved') is not True or receipt.get('metadata_preserved') is not True:
                    raise ValueError('原生修复回执未获验证')
            except Exception as error:
                entry['dispatch_error']=type(error).__name__
            # A timeout or nonzero exit may follow the write. Only read after reservation.
            try:entry['status']=reconcile(current,snapshot(ledger,plan),sha,origin['uuid'])
            except Exception as error:
                entry.update(status='readback_pending',readback_error=type(error).__name__)
            save_entry(ledger,uid,sha,entry)
            return entry['status']!='uploaded_verified'


def main():
    parser=argparse.ArgumentParser(description='Configure one in-place repair per newly created SMS event and PDF.')
    parser.add_argument('--state-dir',type=Path,default=Path(os.environ.get('COURT_STATE_DIR',Path.home()/'Library/Application Support/CourtSMSMonitor')))
    opts=parser.add_mutually_exclusive_group(required=True);opts.add_argument('--enable-future',action='store_true');opts.add_argument('--disable',action='store_true')
    args=parser.parse_args();args.state_dir.mkdir(parents=True,exist_ok=True)
    with (args.state_dir/'calendar_review.lock').open('a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if args.enable_future and consent_time(args.state_dir) is not None:return
        atomic(args.state_dir/CONSENT,dict(policy=POLICY,enabled=args.enable_future,created_after=time.time()))


if __name__=='__main__':main()
