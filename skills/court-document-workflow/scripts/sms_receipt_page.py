"""Use a source-bound first-page heading for receipt only while other text is incomplete."""
import hashlib
import json
import re
from pathlib import Path


# Full heading lines only. An appointment or a blank form needs its normal review.
TITLES = re.compile(
    r'(?:(?:案件)?受理通知书|受理案件通知书|立案通知书|应诉通知书|举证通知书|缴费通知书|'
    r'(?:预交|交纳|缴纳)(?:案件受理费|诉讼费(?:用)?)通知书|'
    r'(?:民事)?(?:起诉状|答辩状|上诉状|反诉状|判决书|调解书|裁定书)|'
    r'(?:司法)?鉴定申请书|补充证据通知书|补正通知书)'
    r'(?:[（(](?:民事案件)?(?:原告|被告|当事人)用[）)])?'
)
TIME_SENSITIVE = re.compile(r'举证|预交|交纳|缴纳|缴费|补充证据|补正')
FIRST_PAGE = 'sms-local-page-1.json'
PARTIAL_HEADING = 'sms-local-partial-heading.json'


def heading(document, state_dir, record):
    from sms_local_policy import NATIVE_ENGINE, PADDLE_ENGINE
    if record not in (FIRST_PAGE, PARTIAL_HEADING):
        return None
    sha = document['sha256']
    if not re.fullmatch(r'[0-9a-f]{64}', sha):
        return None
    path = Path(state_dir) / 'document_ocr' / sha / record
    if not path.is_file():
        return None
    page = json.loads(path.read_text())
    if page.get('source_sha256') != sha or page.get('page') != 1:
        return None
    if record == FIRST_PAGE:
        if page.get('engine') not in (NATIVE_ENGINE, PADDLE_ENGINE) or page.get('ocr_anomaly') is not False:
            return None
        lines = [(s, 1) for s in page['text'].splitlines() if s.strip()][:8]
    else:
        if page.get('engine') != PADDLE_ENGINE or page.get('ocr_anomaly') is not True:
            return None
        lines = page.get('heading_lines', [])[:8]
    for line, confidence in lines:
        label = re.sub(r'\s+', '', line)
        if confidence >= 0.95 and TITLES.fullmatch(label):
            return label, line.strip()
    return None


def validate_member(member, document, state_dir):
    from sms_model_guard import is_sms
    if not is_sms(document) or member.get('source_page') != 1:
        raise ValueError('局部收件证据与短信文书不符')
    proof = heading(document, state_dir, member.get('heading_record'))
    if not proof or proof != (member.get('material_type'), member.get('source_quote')):
        raise ValueError('局部收件无法核实首页材料名称')
    source = Path(member['source_path'])
    if str(source) not in document['paths'] or hashlib.sha256(source.read_bytes()).hexdigest() != document['sha256']:
        raise ValueError('局部收件的原件已变化')


def partial_receipt(document, state_dir, transport):
    from dual_nodes import add_receipt_nodes
    from receipt_binding import attach_binding
    from sms_model_guard import is_sms
    if not is_sms(document):
        return None
    for record in (FIRST_PAGE, PARTIAL_HEADING):
        proof = heading(document, state_dir, record)
        if proof:
            break
    else:
        return None
    binding = attach_binding(document, transport)
    if not binding:
        return None
    manifest_dir = Path(binding['binding_source']).parent.resolve()
    source = next((p for p in document['paths'] if Path(p).resolve().parent == manifest_dir
                   and Path(p).is_file() and hashlib.sha256(Path(p).read_bytes()).hexdigest() == document['sha256']), None)
    if source is None:
        return None
    label, quote = proof
    material = dict(owner_doc=document['id'], source_page=1, source_quote=quote, document_label=label,
                    deadline_related=bool(TIME_SENSITIVE.search(label)))
    result = dict(case_number=document['case_number'], events=[], pending_checks=[], receipt_materials=[material])
    doc = dict(id=document['id'], source_path=source, source_sha256=document['sha256'], receipt_binding=binding)
    event = add_receipt_nodes(result, [doc])['events'][0]
    event['sms_calendar_policy'] = True
    member = event['receipt_documents'][0]
    member.update(review_basis='sms_receipt_page', heading_record=record, deadline_related=material['deadline_related'])
    validate_member(member, document, state_dir)
    return event
