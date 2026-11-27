"""Adopt one user-created receipt in place, retaining its title and manual notes."""
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

TZ=timezone(timedelta(hours=8))
BEGIN='【法院材料自动登记】'
END='【自动登记结束】'
MARKER='法院材料事项ID：'
DB=Path.home()/'Library/Group Containers/group.com.apple.calendar/Calendar.sqlitedb'


def compact(value):
    return re.sub(r'\s+', '', value or '').replace('(', '（').replace(')', '）')


def local(value):
    return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(TZ)


def test_letter(label):
    """A short and a full testing-letter heading must identify the same specimen and test."""
    match=re.fullmatch(r'(?:关于)?拟委托第三方(?:检测机构)?(?:开展|对)?(?:案涉)?'
                       r'([\u4e00-\u9fffA-Za-z0-9]{2,24}?)(?:材料)?(?:进行)?'
                       r'(拉伸试验|压缩试验|抗压试验|抗拉试验|弯曲试验)的函',compact(label))
    return match.groups() if match else None


def material_match(event, old, documents):
    title=compact(old['title'])
    for member in event['receipt_documents']:
        doc=documents.get(member['id'],{})
        pages=doc.get('pages') or []
        quote=member.get('source_quote','')
        text=pages[0].get('text','') if pages else quote
        label=compact(member.get('material_type',''))
        if len(label)>=4 and label in compact(text+'\n'+quote) and label in title:
            return {'member_id':member['id'],'source_label':label,'title_label':label}
        lines=[s.strip() for s in text.splitlines() if s.strip()][:5]
        for start in range(len(lines)):
            for stop in range(start+1,min(start+3,len(lines))+1):
                source=compact(''.join(lines[start:stop]))
                if not (4<=len(source)<=85 and re.search('通知书|告知书|决定书|回证|的函$',source)):
                    continue
                if source in title:
                    return {'member_id':member['id'],'source_label':source,'title_label':source}
                signature=test_letter(source)
                if signature:
                    for short in re.findall(r'(?:关于)?拟委托第三方[^，、。｜|；;]{3,55}?的函',title):
                        if test_letter(short)==signature:
                            return {'member_id':member['id'],'source_label':source,'title_label':short}
    return None


def check_private_event(uid):
    with closing(sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        rows=db.execute('SELECT c.title,i.organizer_id,i.has_attendees,i.self_attendee_id,i.has_recurrences,'
                        'i.orig_item_id,i.phantom_master,i.recurrence_set FROM CalendarItem i '
                        'JOIN Calendar c ON i.calendar_id=c.ROWID WHERE i.UUID=?',(uid,)).fetchall()
    if len(rows)!=1 or rows[0][0]!=os.environ.get('COURT_CALENDAR_NAME','法院工作日历') or any(rows[0][1:]):
        raise ValueError('人工收件日程的唯一性、邀请或重复状态未核实，已保留原日程')


def bind_manual_receipt(event, existing, documents, old=None, prior=None):
    if event.get('event_kind')!='receipt':return old
    for key in ('manual_receipt_origin','manual_receipt_snapshot','manual_receipt_match'):
        event.pop(key,None)
    marker=MARKER+event['event_key']
    prior=prior or {}
    retained=bool(prior.get('manual_receipt_origin') and old and old['uid']==prior.get('existing_uid'))
    if old and marker in old.get('notes','').splitlines() and not retained:
        return old
    event['sms_manual_receipt_check']=True
    case=compact(event['case_number'])
    current_date=event['received_date']
    candidates=[r for r in existing if r.get('uid') and case in compact(r.get('title')) and
                local(r['start_utc']).date().isoformat()==current_date and
                re.search('收到|收件',compact(r.get('title'))) and
                (MARKER not in r.get('notes','') or (retained and r['uid']==old['uid']))]
    if not candidates:
        if old:raise ValueError('已有日程未能与收件的完整案号、日期和材料名称对应')
        return None
    if len(candidates)!=1 or (old and candidates[0]['uid']!=old['uid']):
        raise ValueError('同案同日存在多个可能的人工收件日程，保留现状核实')
    found=candidates[0]
    start,end=local(found['start_utc']),local(found['end_utc'])
    if (found.get('all_day') is not True or start.time().isoformat()!='00:00:00'
            or (end-start).total_seconds() not in (86399,86400)):
        raise ValueError('同案人工收件已有自定义时段，保留原时间并停止新建')
    match=material_match(event,found,documents) or (prior.get('manual_receipt_match') if retained else None)
    if not match or compact(match['title_label']) not in compact(found['title']):
        raise ValueError('人工收件已存在，但材料抬头尚不能与其标题唯一对应，停止另建')
    notes=found.get('notes') or ''
    if retained and notes!=prior.get('notes','') and BEGIN in notes:
        # A user may edit around a managed block. Within-block edits need reconciliation.
        def block(value):
            if value.count(BEGIN)!=1 or value.count(END)!=1:return None
            return value.split(BEGIN,1)[1].split(END,1)[0]
        if block(notes) is None or block(notes)!=block(prior.get('notes','')):
            raise ValueError('人工收件的自动备注区已有改动，须核实')
    if not retained and any(m in notes for m in (BEGIN,END,MARKER)):
        raise ValueError('人工收件含未识别的旧登记标记，保留原日程')
    check_private_event(found['uid'])
    snapshot={key:found.get(key,'') for key in ('uid','title','notes','location','all_day','start_utc','end_utc')}
    event.update(existing_uid=found['uid'],metadata_only=True,manual_receipt_origin=True,
                 manual_receipt_snapshot=snapshot,manual_receipt_match=match,
                 title=found['title'],location=found.get('location') or '',all_day=True,
                 start=start.isoformat(),end=end.isoformat())
    return found


def finish_manual_receipt(event,old):
    if not event.get('manual_receipt_origin'):return
    before=old.get('notes') or ''
    generated=event['notes']
    if generated.count(BEGIN)!=1 or generated.count(END)!=1:raise ValueError('自动收件备注边界不完整')
    managed=BEGIN+generated.split(BEGIN,1)[1].split(END,1)[0]+END
    if BEGIN in before:
        prefix,rest=before.split(BEGIN,1)
        tail=rest.split(END,1)[1]
        event['notes']=prefix+managed+tail
    else:event['notes']=before+('\n\n' if before else '')+managed
    event['title']=old['title']
