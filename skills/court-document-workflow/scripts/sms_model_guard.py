"""Durable SMS admission, exact-source recovery and per-document reporting.

Unknown model outcomes remain held. Only known stages can resume.
Installation explicitly snapshots existing IDs and the SMS scan cursor. Missing
or invalid policy fails closed; it never infers a historical date cutoff.
"""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from collections import defaultdict
from collections import Counter
import tempfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

SMS_TIERS = ({'service': 'codex-cli', 'model': 'gpt-6.1-sol',
              'reasoning_effort': 'max', 'bridge': 'gpt_bridge.cjs'},)

def record_loaded(state_dir, component, build):
    path=Path(state_dir)/'sms_model_admission.json'
    if not path.exists(): return
    policy=json.loads(path.read_text())
    atomic(Path(state_dir)/('sms_policy_loaded_'+component+'.json'),
           {'component':component,'build':build,
            'loaded_at_utc':datetime.now(timezone.utc).isoformat(),
            'effective_at_utc':policy.get('effective_at_utc')})

def message_after_cutoff(state_dir, raw_date):
    """Apple Messages original receipt time, never the queue/sync timestamp."""
    if type(raw_date) not in (int, float) or raw_date <= 0: return False
    try:
        state = json.loads((Path(state_dir)/'sms_model_admission.json').read_text())
        if state.get('version') != 1: return False
        cutoff = datetime.fromisoformat(state['effective_at_utc'])
        seconds = float(raw_date)
        if seconds > 10_000_000_000: seconds /= 1_000_000_000
        received = datetime(2001,1,1,tzinfo=timezone.utc) + timedelta(seconds=seconds)
        return cutoff.tzinfo is not None and cutoff < received <= datetime.now(timezone.utc)+timedelta(minutes=5)
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return False

def is_sms(doc):
    return doc.get('workflow_origin') == 'court_sms' or any(
        type(d.get('source_rowid')) is int and d['source_rowid'] > 0
        for d in doc.get('deliveries', []))

def identity(doc):
    return hashlib.sha256((doc['id'] + '|' + doc['sha256']).encode()).hexdigest()

def atomic(path, data):
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix='.sms-guard-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(name): os.unlink(name)

@contextmanager
def locked(state_dir):
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / 'sms_model_admission.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield state_dir / 'sms_model_admission.json'

def initialize(state_dir, documents, source_rowid_watermark, activation=None):
    if type(source_rowid_watermark) is not int or source_rowid_watermark < 0:
        raise ValueError('SMS scan watermark must be verified before activation')
    activation = activation or datetime.now(timezone.utc)
    if activation.tzinfo is None: raise ValueError('Activation time must be timezone-aware')
    from datetime import timedelta
    with locked(state_dir) as path:
        if path.exists(): raise FileExistsError('SMS policy already initialized')
        state = {'version': 1, 'initialized_at': activation.astimezone(timezone.utc).isoformat(),
                 'effective_at_utc': activation.astimezone(timezone.utc).isoformat(),
                 'effective_at_beijing': activation.astimezone(timezone(timedelta(hours=8))).isoformat(),
                 'source_rowid_watermark': source_rowid_watermark,
                 'baseline': sorted(identity(d) for d in documents if is_sms(d)),
                 'claims': {}}
        atomic(path, state)
        return len(state['baseline'])

def within_policy(state, doc):
    if state.get('version') != 1 or not is_sms(doc) or identity(doc) in state.get('baseline', ()):
        return False
    watermark = state.get('source_rowid_watermark')
    if type(watermark) is not int:
        return False
    try:
        cutoff = datetime.fromisoformat(state['effective_at_utc'])
        deliveries = doc['deliveries']
        return bool(deliveries and cutoff.tzinfo and all(
            type(d.get('source_rowid')) is int and d['source_rowid'] > watermark
            and d.get('received_time_source') == 'messages_db.date'
            and datetime.fromisoformat(d['original_received_at']) > cutoff
            for d in deliveries))
    except (KeyError, TypeError, ValueError):
        return False


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def claim(state_dir, docs, target_ids, reserve=True):
    with locked(state_dir) as path:
        state = read_json(path, {})
        now = datetime.now(timezone.utc)
        selected = []
        for doc in docs:
            if doc['id'] not in target_ids or not within_policy(state, doc):
                continue
            key = identity(doc)
            record = state['claims'].get(key)
            if record:
                if record['status'] != 'retry' or datetime.fromisoformat(record['retry_at']) > now:
                    continue
                if record.get('mode') not in ('calendar','evidence') and doc.get('decision') and not (record.get('mode')=='saved_response' and record.get('evidence_document')):
                    continue
            elif doc.get('review_status') != 'pending' or doc.get('decision'):
                continue
            if reserve:
                record = state['claims'].setdefault(key, {})
                record.update(status='claimed', claimed_at=now.isoformat(),
                              attempts=record.get('attempts', 0) + 1)
            selected.append(doc['id'])
        if reserve and selected:
            atomic(path, state)
        return selected


def run_path(state_dir, path):
    root = (Path(state_dir) / 'workflow_runs').resolve()
    if not path:
        return None
    target = Path(path).resolve()
    return target if target.parent == root and target.is_dir() else None


def failure_detail(state_dir, doc, record, run_dir=None):
    """Use a document-owned error or its actual claim run, including mixed OCR batches."""
    root = Path(state_dir)
    error = doc.get('worker_error') or {}
    run = run_path(root, run_dir or record.get('run_path') or error.get('run_path'))
    if run is None and record.get('claimed_at') and doc.get('case_number'):
        stamp = datetime.fromisoformat(record['claimed_at']).astimezone(timezone(timedelta(hours=8)))
        suffix = hashlib.sha256(doc['case_number'].encode()).hexdigest()[:10]
        for seconds in range(0, 3):
            name = (stamp + timedelta(seconds=seconds)).strftime('%Y%m%d-%H%M%S') + '-' + suffix
            run = run_path(root, root / 'workflow_runs' / name)
            if run:
                break
    if doc.get('decision') and not (record.get('mode')=='evidence' and run and (run/'model-step-0.json').exists() and (run/'error.json').exists()):
        return 'calendar', '已有审查决定，按已有事项标识核对日历及附件回执', run
    if run is None:
        return 'manual', '运行结果尚未确认', None
    unavailable = read_json(run / 'ocr-unavailable.json', [])
    for row in unavailable:
        if row.get('id') == doc['id']:
            return 'ocr', row.get('reason', '该文书 OCR 未完成'), run
    error = read_json(run / 'error.json', {})
    message = str(error.get('message') or '尚无逐件处理结果')[:260]
    if (run / 'model-step-0.json').is_file():
        return 'saved_response', message, run
    if not (run/'input.json').exists() and re.search(r'LOCAL_OCR|本地 OCR|本地 PaddleOCR|资源|Resource deadlock|批量OCR', message, re.I):
        return 'ocr', message, run
    if message.startswith('SMS_MODEL_CONSENT_REQUIRED'):
        return 'consent', message, run
    # These codes prove that the request was refused or failed before submission.
    # Timeouts, bad replies and generic transport errors have unknown remote acceptance
    # unless model-step-0.json was saved; never re-transmit full text automatically.
    if re.search(r'\b(?:MODEL_GPT_(?:CONFIG|RUNTIME|AUTH|QUOTA|RATE_LIMIT)|MODEL_HTTP_(?:401|402|403|429))\b', message):
        return 'model', message, run
    if re.search(r'\bMODEL_GPT_(?:TIMEOUT|BAD_RESPONSE|TRANSPORT)\b', message):
        return 'unknown_acceptance', message, run
    return 'manual', message, run


def evidence_pages(state_dir, support):
    from sms_local_policy import pages_evidence, fitz
    sha = support['sha256']
    source = next((Path(p) for p in support['paths'] if Path(p).is_file()
                   and hashlib.sha256(Path(p).read_bytes()).hexdigest()==sha), None)
    if not source:
        raise ValueError('补充凭据原件与台账指纹不符')
    info = read_json(Path(state_dir)/'document_ocr'/sha/'sms-local-pages.json',{})
    if info.get('source_sha256')!=sha or not info.get('pages'):
        raise ValueError('补充凭据缺完整短信专用逐页文字')
    pages_evidence(info)
    with fitz.open(source) as pdf:
        if len(pdf)!=len(info['pages']) or info.get('page_count')!=len(pdf):
            raise ValueError('补充凭据的原件页数与文字缓存不符')
    markdown=Path(state_dir)/'document_ocr'/sha/'sms-local-fulltext.md'
    rendered='\n\n'.join(f"## 第{p['page']}页\n{p['text']}" for p in info['pages'])
    if markdown.read_text()!=rendered:raise ValueError('补充凭据页文本与完整文字稿不符')
    info.update(id=support['id'],source_path=str(source),context_only=True,
                received_metadata=support.get('deliveries',[]),
                receipt_binding=support.get('receipt_binding'))
    return info


def request_recovery(state_dir, doc, mode, worker_locked=False, support=None):
    """Re-admit exactly one held document after inspecting its evidence."""
    with locked(state_dir) as path:
        state = read_json(path, {})
        if not within_policy(state, doc):
            raise ValueError('文书超出短信切换范围')
        record = state['claims'].get(identity(doc), {})
        if mode=='evidence':
            decision=doc.get('decision',{})
            if (not worker_locked or not support or not within_policy(state,support)
                    or support['case_number']!=doc['case_number'] or support['sha256']==doc['sha256']
                    or record.get('status')!='completed'
                    or not (decision.get('pending_checks') or decision.get('unresolved'))):
                raise ValueError('须精确指定同案尚有未决事项的已审文书及不同的新增凭据')
            if support['sha256'] in record.get('reviewed_evidence',[]):
                raise ValueError('该补充凭据已经用于本件审查')
            _,_,prior=failure_detail(state_dir,doc,record)
            original=read_json(prior/'input.json',{}) if prior else {}
            included={d.get('source_sha256') for d in original.get('documents',[])}
            if not original:
                reviewed=datetime.fromisoformat(doc['reviewed_at'])
                if not reviewed.tzinfo:reviewed=reviewed.replace(tzinfo=timezone(timedelta(hours=8)))
                if min(datetime.fromisoformat(d['original_received_at']) for d in support['deliveries'])<=reviewed:
                    raise ValueError('无法验证该补充凭据未参加原审查')
            if support['sha256'] in included:
                raise ValueError('该补充凭据已在原审查输入之中')
            evidence_pages(state_dir,support)
            record.update(status='retry',mode=mode,evidence_document=support['id'],
                          evidence_sha256=support['sha256'],retry_at=datetime.now(timezone.utc).isoformat())
            atomic(path,state)
            return
        if record.get('status') not in ('held', 'claimed', 'retry'):
            raise ValueError('该文书没有需要恢复的领取记录')
        if record.get('status') == 'claimed' and not worker_locked:
            raise ValueError('领取状态尚未终结，定点恢复须持有工作进程排他锁')
        observed, issue, run = failure_detail(state_dir, doc, record)
        if record.get('status') == 'claimed' and observed not in ('calendar','saved_response'):
            raise ValueError('中断前的模型结果不能核实，不能自动再次提交')
        if mode != observed or mode == 'manual':
            raise ValueError('恢复方式与保存证据不符：' + observed)
        record.setdefault('first_claimed_at', record.get('claimed_at'))
        record['attempts'] = record.get('attempts', 1)
        record.update(status='retry', mode=mode, issue=issue, retry_at=datetime.now(timezone.utc).isoformat())
        if run:
            record['run_path'] = str(run)
        atomic(path, state)


def finish(state_dir, docs, selected, completed_ids, run_dir=None):
    with locked(state_dir) as path:
        state = read_json(path)
        now = datetime.now(timezone.utc)
        for doc in docs:
            if doc['id'] not in selected:
                continue
            record = state['claims'][identity(doc)]
            record['finished_at'] = now.isoformat()
            if doc['id'] in completed_ids:
                if run_dir:record['run_path']=str(run_dir)
                if record.get('mode') in ('evidence','saved_response') and record.get('evidence_sha256'):
                    hashes=record.setdefault('reviewed_evidence',[])
                    if record['evidence_sha256'] not in hashes:hashes.append(record['evidence_sha256'])
                record['status'] = 'completed'
                record.pop('retry_at', None)
                record.pop('issue', None)
                continue
            # Existing saved replies must survive a failed/pre-model resumption.
            mode, issue, run = failure_detail(state_dir, doc, record, run_dir)
            if record.get('mode')=='evidence':
                if run and (run/'error.json').is_file():
                    issue=read_json(run/'error.json',{}).get('message') or issue
                mode='evidence'
            if record.get('mode') == 'saved_response' and mode not in ('saved_response', 'calendar'):
                mode, run = 'saved_response', run_path(state_dir, record.get('run_path'))
            record.update(status='held', mode=mode, issue=issue)
            record.pop('retry_at', None)
            if run:
                record['run_path'] = str(run)
            if mode == 'model':
                minutes = min(360, 5 * 2 ** min(max(record.get('attempts', 1) - 1, 0), 7))
                retry_at = now + timedelta(minutes=minutes)
                health = read_json(Path(state_dir) / 'sms_model_health' / 'model_ladder_health.json', {})
                provider = health.get('providers', {}).get('codex-cli', {})
                if provider.get('model') == SMS_TIERS[0]['model'] and provider.get('retry_at'):
                    try:
                        provider_retry = datetime.fromisoformat(provider['retry_at'])
                        if provider_retry.tzinfo:
                            retry_at = max(retry_at, provider_retry)
                    except (TypeError, ValueError):
                        pass
                record.update(status='retry', retry_at=retry_at.isoformat())
                continue
            # Unknown remote acceptance (timeout/transport without saved reply) stays held
            # so full case text is never re-sent blindly. Zero-export local stages retry safely.
            saved_transient = (
                mode == 'saved_response' and not re.search(r'冲突|不符|不一致|不在本批|未逐份覆盖', issue)
            )
            transient = mode == 'calendar' or saved_transient or (
                mode == 'ocr' and any(word in issue for word in ('Resource deadlock', '批量OCR', '执行失败', 'AWAITING_RESULT')))
            if transient and record.get('attempts', 1) < 6:
                delay = timedelta(minutes=min(90, 5 * 2 ** (max(1, record.get('attempts', 1)) - 1)))
                record.update(status='retry', retry_at=(now + delay).isoformat())
        atomic(path, state)


def recovery_mode(state_dir, doc):
    state = read_json(Path(state_dir) / 'sms_model_admission.json', {})
    record = state.get('claims', {}).get(identity(doc), {})
    return record.get('mode', '')


def support_for(state_dir, doc, data):
    state=read_json(Path(state_dir)/'sms_model_admission.json',{})
    record=state.get('claims',{}).get(identity(doc),{})
    if record.get('mode') not in ('evidence','saved_response') or not record.get('evidence_document'):return None
    support=data['documents'][record['evidence_document']]
    if (support.get('sha256')!=record.get('evidence_sha256')
            or support.get('case_number')!=doc.get('case_number') or not within_policy(state,support)):
        raise ValueError('补充凭据身份或范围已变化')
    return evidence_pages(state_dir,support)


def saved_response(state_dir, documents, targets):
    state = read_json(Path(state_dir) / 'sms_model_admission.json', {})
    records = [state.get('claims', {}).get(identity({'id':d['id'], 'sha256':d['source_sha256']}), {})
               for d in documents if d['id'] in targets]
    if not any(r.get('mode') == 'saved_response' for r in records):
        return None
    if not records or any(r.get('mode') != 'saved_response' for r in records):
        raise ValueError('恢复批次混入未审文件')
    directories = {run_path(state_dir, r.get('run_path')) for r in records}
    if len(directories) != 1 or None in directories:
        raise ValueError('恢复批次的历史运行不唯一')
    run = directories.pop()
    original = read_json(run / 'input.json')
    original_docs = {d['id']:d for d in original['documents']}
    target_set = set(targets)
    if not target_set or len(records)!=len(target_set) or not target_set <= set(original['target_document_ids']):
        raise ValueError('历史结果没有覆盖本次恢复文书')
    def pages(d):
        return [(p['page'], p.get('source_sha256'), p.get('engine'), p['text']) for p in d['pages']]
    for d in documents:
        old = original_docs.get(d['id'])
        if not old or d['source_sha256'] != old['source_sha256'] or pages(d) != pages(old):
            raise ValueError('历史模型输入的原件或逐页正文已变化')
    trace = read_json(run / 'model-runtime.json', [])
    if not trace or any((p.get('service'),p.get('model'),p.get('reasoning_effort')) !=
                        ('codex-cli','gpt-6.1-sol','max') for p in trace):
        raise ValueError('历史模型路由未核实')
    response = read_json(run / 'model-step-0.json')
    if set(original['target_document_ids']) != target_set:
        text = '\n'.join(c['text'] for c in response['content'] if c.get('type') == 'text').strip()
        fenced = re.fullmatch(r'```(?:json)?\s*(\{.*\})\s*```', text, re.S)
        result = json.loads(fenced.group(1) if fenced else text)
        for field, owner in [('documents','id'),('events','owner_doc'),('parties','source_doc'),
                             ('pending_checks','owner_doc'),('receipt_materials','owner_doc')]:
            result[field] = [r for r in result.get(field, []) if r.get(owner) in target_set]
        response = {**response, 'content':[{'type':'text', 'text':json.dumps(result, ensure_ascii=False)}]}
    return response, trace


def reviewed_deadlines(data):
    result=defaultdict(dict)
    receipts=data.get('events',{})
    for doc in data.get('documents',{}).values():
        for key,review in doc.get('manual_deadline_reviews',{}).items():
            event=review.get('event',{}); rec=receipts.get(key,{})
            if (event.get('event_key')!=key or event.get('event_kind')!='deadline' or
                    event.get('case_number')!=doc['case_number'] or event.get('owner_doc')!=doc['id'] or
                    not doc.get('sha256') or review.get('source_sha256')!=doc['sha256'] or not review.get('uid') or
                    review['uid']!=rec.get('uid') or not all(rec.get(f) is True for f in ('verified','extras_verified','metadata_verified'))):
                continue
            result[doc['id']][key]=(event,'manual_deadline_review','complete',rec)
    for id,slot in data.get('sms_page_deadlines',{}).items():
        for event in slot.get('decision',{}).get('events',[]):
            key=event['event_key']
            result[id].setdefault(key,(event,'verified_first_page',slot.get('review_status'),receipts.get(key,{})))
    return result


def report_status(state_dir, data, pending):
    from sms_calendar_plan import payment_check_event, scheduling_checks
    root = Path(state_dir)
    state = read_json(root / 'sms_model_admission.json', {})
    claims = state.get('claims', {})
    rows = {row['document_id']:dict(row) for row in pending}
    receipt_groups = defaultdict(list)
    for key,group in data.get('receipt_groups', {}).items():
        receipt = data.get('events', {}).get(key,{})
        for event in group.get('receipt_decision',{}).get('events',[]):
            for member in event.get('receipt_documents',[]):
                receipt_groups[member['id']].append({'key':key,
                    'uid':receipt.get('uid'), 'verified':receipt.get('verified') is True})
    counts = Counter()
    ocr = Counter()
    review = Counter()
    labels = {'model':'模型服务', 'unknown_acceptance':'模型受理结果待核实（防重复外送）', 'ocr':'OCR', 'saved_response':'已取得模型结果，待校验',
              'calendar':'日历回读', 'consent':'短信文字外送授权', 'evidence':'补充凭据复核', 'manual':'结果待核实'}
    for doc in data.get('documents', {}).values():
        if not within_policy(state, doc):
            continue
        record = claims.get(identity(doc), {})
        status = record.get('status', 'queued')
        counts[status] += 1
        ocr[doc.get('ocr_status','pending')] += 1
        review[doc.get('review_status','pending')] += 1
        if status == 'completed' or (not record and doc.get('decision')):
            continue
        mode, issue, run = failure_detail(root, doc, record)
        row = rows.setdefault(doc['id'], {'case_number':doc['case_number'], 'document_id':doc['id'],
                                         'source':doc['paths'][0], 'issues':[]})
        row['issues'] = list(dict.fromkeys([*row['issues'], record.get('issue') or issue]))
        mode=record.get('mode') or mode
        row.update(sms_stage=labels.get(mode, mode), sms_status=status, ocr=doc.get('ocr_status'),
                   received_at=min((d['original_received_at'] for d in doc['deliveries']), default=None),
                   registered_receipts=receipt_groups.get(doc['id'], []),
                   retry_at=record.get('retry_at'), run_path=str(run) if run else None)
        if run:
            partial=read_json(run / 'partial-receipts.json', {})
            if partial.get('status')=='pending':
                row['issues'].append('首页收件日程回读未通过：'+str(partial.get('issue',''))[:180])
            for unavailable in read_json(run/'ocr-unavailable.json',[]):
                if unavailable.get('id')==doc['id']:
                    for field in ('partial_receipt_issue','partial_deadline_issue'):
                        if unavailable.get(field):row['issues'].append(str(unavailable[field])[:250])
        if mode=='saved_response' and run:
            try:
                reply=read_json(run/'model-step-0.json', {})
                content='\n'.join(c['text'] for c in reply.get('content',[]) if c.get('type')=='text').strip()
                parsed=json.loads(re.sub(r'^\s*```(?:json)?\s*|\s*```\s*$','',content))
                row['proposed_events']=[{f:e.get(f) for f in ('action_label','start','location','all_day','event_kind')}
                                        for e in parsed.get('events',[]) if e.get('owner_doc')==doc['id']
                                        and e.get('basis_type')=='document_explicit' and not payment_check_event(e)]
            except (KeyError, TypeError, ValueError):
                pass
    for id,deadlines in reviewed_deadlines(data).items():
        d=data['documents'][id]
        slot=data.get('sms_page_deadlines',{}).get(id,{})
        if id not in rows and slot.get('review_status') in (None,'complete'):continue
        row=rows.setdefault(id,{'case_number':d['case_number'],'document_id':id,'source':d['paths'][0],'issues':[]})
        row['registered_deadlines']=[dict(date=e['due_date'],subject=e['subject'],event_key=key,
                         status=status,uid=rec['uid'],source=source,parties_status=e.get('parties_status'))
                         for key,(e,source,status,rec) in deadlines.items() if rec.get('verified') and rec.get('uid')]
        if slot:row['first_page_deadlines']=[dict(date=e['due_date'],subject=e['subject'],status=slot['review_status'],
                uid=data.get('events',{}).get(e['event_key'],{}).get('uid')) for e in slot['decision']['events']]
        if slot.get('last_error') and slot['review_status']!='complete':
            row['issues'].append('首页明确期限日历回读未完成：'+slot['last_error'])
    for id,row in list(rows.items()):
        doc=data.get('documents',{}).get(id,{})
        if not within_policy(state, doc):
            continue
        _, row['issues']=scheduling_checks({'pending_checks':doc.get('decision',{}).get('pending_checks',[]),
                                            'unresolved':row['issues']})
        if not row['issues'] and not row.get('sms_status') and not row.get('registered_deadlines'):
            del rows[id]
    return list(rows.values()), {'claims':dict(counts), 'ocr':dict(ocr), 'review':dict(review), 'model_service':read_json(root/'sms_model_health'/'model_service.json', {})}


def recorded_upcoming(data):
    from sms_calendar_plan import payment_check_event
    rows=[];seen=set()
    limited=reviewed_deadlines(data)
    for doc in data.get('documents',{}).values():
        decision=doc.get('decision',{})
        if not decision.get('sms_calendar_policy'):continue
        events=[]
        for e in decision.get('events',[]):
            if e.get('event_kind') not in ('appointment','deadline'):continue
            if payment_check_event(e):continue
            receipt=data.get('events',{}).get(e.get('event_key'),{})
            if receipt.get('merged_into') or receipt.get('calendar_removed_by_receipt_merge'):continue
            if e.get('event_key') in limited.get(doc['id'],{}):continue
            seen.add((doc['id'],e.get('event_key')))
            events.append({**{k:e.get(k) for k in ('action_label','start','location','all_day','event_kind')},
                           'recorded_uid':receipt.get('uid'),'source':'saved_decision'})
        if events:
            rows.append({'document_id':doc['id'],'case_number':doc['case_number'],'source':doc['paths'][0],
                         'proposed_events':events})
    for id,deadlines in limited.items():
        doc=data['documents'][id]
        rows.append({'document_id':id,'case_number':doc['case_number'],'source':doc['paths'][0],
                     'proposed_events':[dict(action_label=e['subject'],start=e['start'],location=e.get('location',''),
                                             all_day=e.get('all_day'),event_kind='deadline',source=source,
                                             recorded_uid=rec.get('uid'))
                                        for key,(e,source,_,rec) in deadlines.items() if (id,key) not in seen]})
    return rows


def check_upcoming_calendar(rows, database, calendar_name):
    """Inspect the real local calendar, preserving ambiguous same-time human entries."""
    upcoming=[]
    now=datetime.now(timezone.utc)
    for row in rows:
        for event in row.get('proposed_events',[]):
            try:start=datetime.fromisoformat(event['start'])
            except (KeyError,TypeError,ValueError):continue
            if not start.tzinfo or start < now:continue
            upcoming.append((start,row,event))
    if not upcoming:return []
    ordered=sorted(upcoming,key=lambda item:item[0])
    try:
        with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            selected=db.execute('SELECT ROWID FROM Calendar WHERE title=?',(calendar_name,)).fetchall()
            if len(selected)!=1:raise ValueError('目标日历不唯一或不可见')
            calendar_id=selected[0][0]
            for start,row,event in ordered:
                absolute=start.timestamp()-978307200
                floating=absolute+start.utcoffset().total_seconds()
                times=(absolute,floating if event.get('all_day') else absolute)
                items=db.execute(
                    'SELECT UUID,summary,description FROM CalendarItem WHERE calendar_id=? AND start_date IN (?,?) '
                    'UNION SELECT i.UUID,i.summary,i.description FROM OccurrenceCache o JOIN CalendarItem i ON i.ROWID=o.event_id '
                    'WHERE o.calendar_id=? AND o.occurrence_start_date IN (?,?)',
                    (calendar_id,*times,calendar_id,*times)).fetchall()
                compact=lambda text:re.sub(r'\s+','',text or '').replace('(','（').replace(')','）')
                case=compact(row['case_number'])
                action=compact(event.get('action_label'))
                matched=[uid for uid,title,notes in items if case and action and
                         case in compact((title or '')+(notes or '')) and action in compact((title or '')+(notes or ''))]
                uid=event.get('recorded_uid')
                if uid and uid not in matched:
                    actual=db.execute('SELECT start_date FROM CalendarItem WHERE calendar_id=? AND UUID=?',(calendar_id,uid)).fetchall()
                    event['calendar_lookup']=('recorded_uid_changed' if actual else
                                              'recorded_uid_missing_identity_changed' if matched else 'recorded_uid_missing')
                    continue
                event['calendar_lookup']=('matched' if len(matched)==1 else 'multiple_matches' if matched else
                                          'same_time_needs_identity' if items else 'missing')
                if len(matched)==1:event['matched_uid']=matched[0]
    except (OSError,sqlite3.Error,TypeError,ValueError):
        for _,_,event in ordered:event.setdefault('calendar_lookup','unavailable')
    return [dict(case_number=row['case_number'],document_id=row['document_id'],**event)
            for _,row,event in ordered if event.get('calendar_lookup')!='matched']

def initialize_from_monitor(state_dir, download_root):
    """Use the installed scanner cursor and ledger under the normal writer locks."""
    state_dir, download_root = Path(state_dir), Path(download_root)
    with (download_root / '.court_sms_monitor.lock').open('a+') as monitor_lock:
        fcntl.flock(monitor_lock, fcntl.LOCK_EX)
        with (state_dir / 'document_review.lock').open('a+') as ledger_lock:
            fcntl.flock(ledger_lock, fcntl.LOCK_EX)
            monitor = read_json(state_dir / 'state.json')
            if not isinstance(monitor, dict):
                raise ValueError('先完成监控器的状态初始化')
            docs = read_json(state_dir / 'document_review.json', {'documents': {}})['documents']
            return initialize(state_dir, docs.values(), monitor['last_rowid'])


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--initialize', required=True, action='store_true',
                        help='按当前时刻和已持久化的扫描游标启用后续短信')
    parser.parse_args()
    state = os.environ.get('COURT_STATE_DIR', Path.home() / 'Library/Application Support/CourtSMSMonitor')
    archive = os.environ.get('COURT_DOWNLOAD_ROOT', Path.home() / 'Desktop/法院材料汇总')
    print('已启用后续短信；已有文书基线数', initialize_from_monitor(state, archive))
