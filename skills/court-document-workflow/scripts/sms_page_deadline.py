"""Register a deadline proved by a complete trustworthy first page, independently of full review."""
import asyncio
import hashlib
import json
import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from calendar_content import POLICY_VERSION, calendar_title, concise_notes
from dual_nodes import add_receipt_nodes
from sms_model_guard import read_json
from sms_receipt_page import FIRST_PAGE, validate_member


def input_document(document, member, state):
    validate_member(member,document,state)
    if member['heading_record']!=FIRST_PAGE:return None
    page=read_json(Path(state)/'document_ocr'/document['sha256']/FIRST_PAGE,{})
    if page.get('ocr_anomaly') is not False or page.get('source_sha256')!=document['sha256']:return None
    return dict(id=document['id'],source_sha256=document['sha256'],source_path=member['source_path'],
                receipt_binding=member['binding'],pages=[page])


def source_digest(info):
    return hashlib.sha256(info['pages'][0]['text'].encode()).hexdigest()


def verify_decision(decision, document, state):
    from sms_deadline_audit import (PKU,YUANDIAN,anchor_checked,compact,current_clause,
                                    direct_receipt_candidates,verify_period)
    info=input_document(document,decision['receipt_member'],state)
    if (not info or decision.get('basis')!='sms_verified_first_page_deadline' or
        decision.get('source_sha256')!=document['sha256'] or decision.get('first_page_sha256')!=source_digest(info)
        or decision.get('calendar_policy_version')!=POLICY_VERSION or decision.get('all_pages_reviewed') is not False):
        raise ValueError('首页期限核验未绑定当前原件与可用首页')
    raw=direct_receipt_candidates(document['case_number'],info)
    audit={a['id']:a for a in decision['legal_audit']}
    keys=[e.get('event_key') for e in decision['events']]
    if not keys or len(keys)!=len(set(keys)):
        raise ValueError('缺少可唯一定位的首页期限')
    for event in decision['events']:
        if (event.get('case_number')!=document['case_number'] or event.get('all_day') is not True or
                event.get('basis_type')!='calculated' or event['event_key']!='|'.join(
                    [document['case_number'],event['category'],event['subject']])):
            raise ValueError('首页期限事项标识、全天属性或计算依据与原件不一致')
        fields=('owner_doc','event_kind','action_label','subject','category','anchor_evidence','source_quote',
                'source_page','start','end','calculation_spec','law_requirements')
        if not any(not r.get('sms_calculation_error') and all(r.get(k)==event.get(k) for k in fields) for r in raw):
            raise ValueError('局部期限与首页重新提取的唯一事项不一致')
        if event['source_page']!=1 or event['anchor_evidence']['source_page']!=1:
            raise ValueError('局部期限含未核实页')
        answer=anchor_checked(event,{info['id']:info})
        if answer['date']!=event['due_date'] or answer['calendar']!=event['holiday_check']['official_url']:
            raise ValueError('期限日历复算不一致')
        rows=[audit[r] for r in event['legal_audit_ids']]
        for rule in event['law_requirements']:
            title=rule['regulation_name'];number=rule['article_number'];day=event['anchor_evidence']['date']
            providers=set()
            for row in rows:
                if row.get('isError') or row.get('arguments')!={'title':title,'article':number,'at':day}:continue
                provider=row['server']
                if provider not in (PKU,YUANDIAN,'lawmcp-flk'):continue
                clause=current_clause(json.loads(row['content'][0]['text']),title,number,day,provider)
                if compact(rule['quote']) in compact(clause.get('content') or clause.get('article_content')):
                    providers.add(provider)
            if PKU not in providers or not providers.intersection({YUANDIAN,'lawmcp-flk'}):
                raise ValueError('首页期限所据条文缺少双源逐字回执')
        verify_period(event,[rule['quote'] for rule in event['law_requirements']])
        if event.get('alarm_minutes')!=-10080 or event.get('attachment_paths')!=[info['source_path']]:
            raise ValueError('局部期限提醒或绑定的原件附件不全')


def guard_previous_deadline(document, key, snapshot, previous):
    manual=document.get('manual_deadline_reviews',{}).get(key,{})
    identities={item['uid'] for item in (manual,previous) if item.get('uid')}
    if identities and identities!={snapshot.get('uid')}:
        raise ValueError('已登记期限的原UID缺失或变化，保留人工处理状态')
    if previous.get('verified') and any(previous.get(k)!=snapshot.get(k) for k in ('title','notes','all_day')):
        raise ValueError('已登记期限的标题、备注或全天属性经人工调整，保留现有日程')
    if snapshot and manual and not previous.get('verified'):
        raise ValueError('已有人工登记的期限缺少原日程核验回执，保留现有日程')


async def prepare(document, receipt, state, out, existing):
    from sms_deadline_audit import direct_receipt_candidates,verify_calculations
    member=receipt['receipt_documents'][0]
    info=input_document(document,member,state)
    if not info or not member.get('deadline_related'):return None
    case=document['case_number'];owner=document['id']
    candidates=direct_receipt_candidates(case,info)
    if not candidates:return None
    result=dict(case_number=case,events=candidates,receipt_materials=[],pending_checks=[])
    audit=await verify_calculations(result,[info],state,out)
    if any(e.get('sms_calculation_error') for e in candidates):
        raise ValueError('；'.join(e['sms_calculation_error'] for e in candidates if e.get('sms_calculation_error')))
    add_receipt_nodes(result,[info])
    events=[e for e in result['events'] if e['event_kind']=='deadline']
    rows=await asyncio.to_thread(existing,case)
    registered=read_json(Path(state)/'document_review.json',{}).get('events',{})
    parties=[]
    compact=lambda s:re.sub(r'\s+','',s or '').replace('(','（').replace(')','）')
    for event in events:
        key=event['event_key'];mark='法院材料事项ID：'+key
        matches=[r for r in rows if mark in r.get('notes','').splitlines()]
        if len(matches)>1:raise ValueError('同一首页期限已有多个日程，须核实')
        old=matches[0] if matches else {}
        guard_previous_deadline(document,key,old,registered.get(key,{}))
        if old and datetime.fromisoformat(old['start_utc'].replace('Z','+00:00'))!=datetime.fromisoformat(event['start']):
            raise ValueError('既有期限日期不同，须核实变更关系')
        if not old:
            from receipt_binding import timestamp
            for row in rows:
                if (timestamp(row['start_utc']).date().isoformat()==event['due_date'] and case in compact(row['title']+' '+row.get('notes','')) and
                    any(s in compact(row['title']) for s in (event['subject'],event['action_label'],'缴费','诉讼费','举证'))):
                    raise ValueError('到期日已有同案可能相关的人工事项，须先核实')
        event.update(case_number=case,parties_status='unknown',parties={},party_sources=[],
                     is_deadline=True,alarm_minutes=-10080,attachment_paths=[info['source_path']])
        if old:
            old_end=datetime.fromisoformat(old['end_utc'].replace('Z','+00:00'))
            expected_end=datetime.fromisoformat(event['end'])
            if (not old.get('all_day') or (expected_end-old_end).total_seconds() not in (0,1)
                    or not all(v in old['notes'] for v in (mark,event['due_date'],event['received_date'],Path(info['source_path']).name))):
                raise ValueError('已有同标识期限与本次文书、收件日期、到期日或全天属性不一致')
            event.update(existing_uid=old['uid'],expected_previous_title=old['title'],expected_previous_notes=old['notes'],
                         metadata_only=True,location=old.get('location',''))
        event['sms_calendar_policy']=True
        event['title']=old.get('title') or calendar_title(dict(event,action_label=event['subject']),parties)
        event['notes']=old['notes'] if old else concise_notes(event,parties,owner,{owner:info})
    decision=dict(basis='sms_verified_first_page_deadline',all_pages_reviewed=False,source_sha256=document['sha256'],
                  first_page_sha256=source_digest(info),receipt_member=deepcopy(member),legal_audit=audit,
                  calendar_policy_version=POLICY_VERSION,events=events)
    verify_decision(decision,document,state)
    due=[dict(event_key=e['event_key'],date=e['due_date'],subject=e['action_label']) for e in events]
    receipt['due_dates']=member['due_dates']=due
    generic='期限材料正文尚未完整核实，须核对具体期限及起算依据。'
    member['sms_verified_page_deadline']=True
    for item in (receipt,member):
        item['pending_deadlines']=[s for s in item.get('pending_deadlines',[]) if s!=generic]
    return decision
