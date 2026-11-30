"""Local OCR evidence policy, exclusively for SMS calendar extraction.

This is not an independent legal review or a source-image attestation.
Existing OCR and review records are never overwritten.
"""
import copy, fcntl, hashlib, json, re
try:
    from runtime.local_ocr import PADDLE_ENGINE, complete_layer, recognize_page, save, fitz
except ModuleNotFoundError as exc:
    if exc.name not in ('runtime', 'runtime.local_ocr'):
        raise
    from local_ocr import PADDLE_ENGINE, complete_layer, recognize_page, save, fitz
from pathlib import Path

POLICY='sms-local-calendar-v1'
NATIVE_ENGINE = 'PDF文字层'
SMS_ENGINES = (PADDLE_ENGINE, NATIVE_ENGINE)

def pages_evidence(info):
    pages=info.get('pages',[])
    if not pages or [p.get('page') for p in pages]!=list(range(1,len(pages)+1)):
        raise ValueError('SMS_LOCAL_OCR_INCOMPLETE_PAGES')
    evidence=[]
    for p in pages:
        text=p.get('text')
        if (p.get('engine') not in SMS_ENGINES or
            p.get('source_sha256')!=info.get('source_sha256') or
            p.get('ocr_anomaly') is not False or not isinstance(text,str) or
            len(text.strip())<8 or re.search(r'[\ufffd\x00-\x08]',text)):
            raise ValueError('SMS_LOCAL_OCR_UNCLEAR_OR_UNTRUSTED')
        evidence.append({'page':p['page'],'engine':p['engine'],
                         'text_sha256':hashlib.sha256(text.encode()).hexdigest()})
    return evidence

def text_only(info):
    evidence=pages_evidence(info)
    result=copy.deepcopy(info)
    for p in result['pages']:
        p.pop('secondary_ocr',None);p.pop('source_visual_review',None)
        p['original_needs_visual_review']=p.pop('needs_visual_review',False)
        p['visual_review_policy']='not_required_for_sms_calendar'
    result.pop('visual_reviewed_pages',None)
    result.pop('same_case_messages',None)
    result['uncertain_pages']=[]
    result['sms_calendar_policy']=POLICY
    result['sms_local_evidence']=evidence
    return result

# Only the end of a display slot may be supplied by the calendar. All conflicts
# about the activity itself, the date, the start or the venue remain actionable.
DISPLAY_NOTE = re.compile(
    r'^(?:(?:原文|传票|文书|法院)?(?:未(?:载明|列明|写明|注明|明确|指定|提供)|没有(?:载明|写明|注明))'
    r'(?:实际|具体)?(?:结束时间|结束时刻)[。；;，,、 ]*)?'
    r'(?:(?:事件|日历)?结束(?:时间|时刻)|(?:结束|时段)时间)?'
    r'(?:仅为|仅作|仅作(?:为)?|为)?(?:一小时|1小时)?(?:日历)?(?:显示)?预留(?:时段|时间)?[。.]?$')
# Legacy results may only say which field is absent, with the fuller statement
# in the event explanation. Never discard a compound issue mentioning another field.
MISSING_END = re.compile(
    r'^(?:原文|传票|文书|法院)?(?:未载明|未列明|未写明|未注明|未明确|未指定|未提供)'
    r'(?:实际|具体)?结束(?:时间|时刻)[。.]?$')

def compact(text):
    return re.sub(r'\s+', '', text or '')

def display_note(issue, events):
    if not isinstance(issue, str) or not any(
            e.get('event_kind') == 'appointment' and '预留' in e.get('explanation', '')
            for e in events):
        return False
    return bool(DISPLAY_NOTE.fullmatch(compact(issue)) or MISSING_END.fullmatch(compact(issue)))

def validate_event(event, documents):
    basis = event.get('basis_type')
    if basis not in ('document_explicit', 'calculated') or event.get('date_reference'):
        raise ValueError('短信事项缺少已核实日期依据')
    kind = event.get('event_kind')
    if kind not in ('appointment', 'deadline') or (kind == 'appointment' and basis != 'document_explicit'):
        raise ValueError('短信事件类型或依据不符')
    if not event.get('start') or not event.get('end') or not event.get('action_label'):
        raise ValueError('短信事件缺少日期、时段或具体办理事项')
    doc = documents.get(event.get('owner_doc'))
    page = event.get('source_page')
    if not doc or type(page) is not int or not 1 <= page <= len(doc['pages']):
        raise ValueError('短信事件缺少有效原文页码')
    quote = compact(event.get('source_quote'))
    if compact(event['action_label']) not in quote:
        raise ValueError('具体办理事项不在所引原句中')
    if not event.get('all_day') and not re.search(r'\d{1,2}(?:[:：]\d{2}|[时点])', quote):
        raise ValueError('短信原句缺少活动开始时刻')
    if kind == 'appointment':
        if event.get('all_day') is not False:
            raise ValueError('预约须有明确开始时刻')
        venue = compact(event.get('location'))
        if not venue or re.search(r'待定|待核|另行通知|未明确|未载明', venue):
            raise ValueError('预约地点或参加方式待核')
        # Addresses and room numbers can be reordered when formatting the field.
        venue_parts = [v for v in re.split(r'[，,；;、]', venue) if v]
        source = compact(doc['pages'][page-1]['text'])
        if not venue_parts or any(v not in source for v in venue_parts):
            raise ValueError('预约地点或参加方式与原文不符')

def validate_result(result, documents):
    for doc in documents:
        pages_evidence(doc)
    byid = {d['id']: d for d in documents}
    for event in result.get('events', []):
        validate_event(event, byid)

def prepare(doc,state,allow_new=True):
    """Read one verified local OCR result per original page, resuming after interruption."""
    sha = doc['sha256']
    cache = Path(state) / 'document_ocr' / sha
    source = next((Path(p) for p in doc['paths'] if Path(p).is_file() and
                   hashlib.sha256(Path(p).read_bytes()).hexdigest() == sha), None)
    if source is None:
        raise ValueError('SMS_LOCAL_OCR_SOURCE_CHANGED')
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / 'sms-local.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with fitz.open(source) as pdf:
            rows = []
            for number, page in enumerate(pdf, 1):
                cached = cache / f'sms-local-page-{number}.json'
                row = json.loads(cached.read_text()) if cached.is_file() else {}
                if not (row.get('page') == number and row.get('source_sha256') == sha and
                        row.get('engine') in SMS_ENGINES and row.get('ocr_anomaly') is False):
                    if not allow_new:
                        raise ValueError(f'SMS_LOCAL_OCR_AWAITING_RESULT page={number}')
                    native = page.get_text(sort=True).strip()
                    lines = []
                    ocr_diag = {}
                    if len(native) >= 8 and complete_layer(page, native):
                        text, engine, anomaly = native, NATIVE_ENGINE, False
                    else:
                        try:
                            text, engine, anomaly = recognize_page(
                                page, line_evidence=lines if number == 1 else None, diagnostics=ocr_diag
                            )
                        except TypeError:
                            text, engine, anomaly = recognize_page(page, line_evidence=lines if number == 1 else None)
                    row = dict(page=number, text=text, engine=engine, source_sha256=sha, ocr_anomaly=anomaly)
                    if ocr_diag.get('low_score_lines'):
                        row['low_score_lines'] = ocr_diag['low_score_lines']
                    if anomaly:
                        save(cache / f'sms-local-anomaly-page-{number}.json', json.dumps(row, ensure_ascii=False))
                        if number == 1 and lines:
                            # A reliable heading can prove receipt even when body lines are unclear.
                            partial = dict(row, text='', heading_lines=lines[:8])
                            save(cache / 'sms-local-partial-heading.json', json.dumps(partial, ensure_ascii=False))
                        raise ValueError(f'SMS_LOCAL_OCR_UNCLEAR_OR_UNTRUSTED page={number}')
                    save(cached, json.dumps(row, ensure_ascii=False))
                rows.append(row)
        if hashlib.sha256(source.read_bytes()).hexdigest() != sha:
            raise ValueError('SMS_LOCAL_OCR_SOURCE_CHANGED')
        info = text_only({'source_sha256': sha, 'pages': rows})
        text_path = cache / 'sms-local-fulltext.md'
        save(text_path, '\n\n'.join(f"## 第{p['page']}页\n{p['text']}" for p in info['pages']))
        info.update(source_path=str(source), page_count=len(rows), text_path=str(text_path),
                    skill_path=str(Path(__file__).resolve().parents[1]/'SKILL.md'))
        save(cache/'sms-local-pages.json', json.dumps(info, ensure_ascii=False))
        return info

def verify_saved_evidence(doc,decision,state):
    from sms_model_guard import is_sms
    if not is_sms(doc) or decision.get('sms_calendar_policy')!=POLICY:
        raise ValueError('SMS_POLICY_SCOPE_MISMATCH')
    cache=Path(state)/'document_ocr'/doc['sha256']
    saved=json.loads((cache/'sms-local-pages.json').read_text())
    if saved.get('source_sha256')!=doc['sha256'] or pages_evidence(saved)!=decision.get('sms_local_evidence'):
        raise ValueError('SMS_LOCAL_OCR_EVIDENCE_CHANGED')
    text_path=cache/'sms-local-fulltext.md'
    fulltext='\n\n'.join(f"## 第{p['page']}页\n{p['text']}" for p in saved['pages'])
    if text_path.read_text()!=fulltext:
        raise ValueError('SMS_LOCAL_OCR_MARKDOWN_CHANGED')
    if decision.get('independent_review_status')!='not_required_by_sms_policy':
        raise ValueError('SMS_REVIEW_STATUS_MISREPRESENTED')
    if decision.get('visual_reviewed_pages'):
        raise ValueError('SMS_POLICY_MUST_NOT_CLAIM_VISUAL_REVIEW')
    trace=decision.get('model_trace',[])
    if not trace or any(t.get('service')!='codex-cli' or t.get('model')!='gpt-6.1-sol' or t.get('reasoning_effort')!='max' for t in trace):
        raise ValueError('SMS_MODEL_ROUTE_MISMATCH')
