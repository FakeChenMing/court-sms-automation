"""Local consent and data minimization for the court-SMS Codex route only."""
import os
import argparse
import json
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from sms_model_guard import atomic, read_json

CONSENT_FILE = 'sms_model_export_consent.json'
SCOPE = 'future_received_sms_minimized_v1'
SERVICE = 'OpenAI official Codex'


def allowed(state, documents):
    try:
        consent = read_json(Path(state) / CONSENT_FILE, {})
        if (consent.get('scope') != SCOPE or consent.get('enabled') is not True
                or consent.get('recipient') != SERVICE or not documents):
            return False
        since = datetime.fromisoformat(consent['received_after'])
        now = datetime.now(timezone.utc)
        for doc in documents:
            deliveries = doc.get('received_metadata')
            if not deliveries or not all(
                    row.get('received_time_source') == 'messages_db.date'
                    and type(row.get('source_rowid')) is int
                    and since < datetime.fromisoformat(row['original_received_at']) <= now
                    for row in deliveries):
                return False
        return since.tzinfo is not None
    except (TypeError, ValueError, KeyError, AttributeError, OSError):
        return False


def permitted_documents(state, documents, targets):
    by_id = {doc['id']: doc for doc in documents}
    if (not targets or any(i not in by_id for i in targets)
            or not allowed(state, [by_id[i] for i in targets])):
        raise ValueError('SMS_MODEL_CONSENT_REQUIRED：本件不在本机已授权的短信文字外送范围')
    target_set = set(targets)
    return [doc for doc in documents if doc['id'] in target_set
            or (doc.get('context_only') is True and allowed(state, [doc]))]


# Keep dates, clock times and amounts readable. Short account and access numbers
# need their field label; otherwise only complete identifier formats are masked.
FULLWIDTH = {char: char - 0xFEE0 for char in range(0xFF01, 0xFF5F)}
FULLWIDTH[0x3000] = ord(' ')
SAFE_END = r'[^\s,;，。；、)）】》“”<>]*'
SENSITIVE = re.compile(
    r'(?:https?\s*:\s*/\s*/|file://|www\.)' + SAFE_END +
    r'|(?:/(?:Users|private|Volumes|tmp|var|Library|Applications)/|~/)' + SAFE_END +
    r'|[\w.+%\-]+@[\w.\-]+\.[A-Za-z]{2,}'
    r'|(?<![a-z0-9_.-])(?:[a-z0-9-]+\.)+(?:cn|com|org|net|gov|edu|io|info|cc|top|xyz|test)(?![a-z0-9.-])' + SAFE_END +
    r'|(?P<label>身\s*份\s*证(?:件)?(?:\s*号(?:\s*码)?)?|公民身份号码|统一社会信用代码|组织机构代码|'
    r'(?:银行|收款|开户|支付)?[账帐]\s*[号户](?:名(?:称)?|号码)?|卡\s*号|护照号码|登录密码|登录口令|验\s*证\s*码|取件码|提取码|校验码|查询码|签收码|访问码|口令|密码)'
    r'(?P<sep>[ \t:为是]*(?:\n[ \t]*)?)(?P<number>[A-Za-z\d._@+-]+(?:[ \t\n-]+(?!\d{4}[年/-]|\d+[.元月日时点：:])[A-Za-z\d]+)*)'
    r'|(?<![\dA-Za-z])(?:\d{4}[- \n]){3}\d{4,7}(?!\d)'
    r'|(?<!\d)(?:\+?86[- ]?)?1[3-9]\d(?:[- ]?\d{4}){2}(?!\d)'
    r'|(?<![\dA-Za-z])[\dA-Z]{18}(?![\dA-Za-z])'
    r'|(?<!\d)\d{12,32}[Xx]?(?!\d)', re.I)


def export_payload(payload):
    token = secrets.token_hex(4)
    replacements, aliases = {}, {}

    def mask(value):
        if value not in aliases:
            alias = '【隐' + token + '-' + str(len(aliases) + 1) + '】'
            aliases[value] = alias
            replacements[alias] = value
        return aliases[value]

    case = payload['case_number']
    if not isinstance(case, str) or not case.strip():
        raise ValueError('SMS_MODEL_INPUT_CASE_MISSING')
    case_alias = mask(case)
    case_pattern = re.compile(r'\s*'.join('[（(]' if c in '（(' else '[）)]' if c in '）)' else re.escape(c)
                                       for c in case if not c.isspace()))

    def redact(value):
        # Translate only full-width characters whose mapping is one-to-one so
        # the original source offsets still select the exact private value.
        value = case_pattern.sub(lambda m: mask(m.group()), value)
        chunks, previous = [], 0
        for match in SENSITIVE.finditer(value.translate(FULLWIDTH)):
            start, end = match.span('number') if match.group('label') else match.span()
            chunks.extend((value[previous:start], mask(value[start:end])))
            previous = end
        return ''.join([*chunks, value[previous:]])

    def pick(row, fields):
        return {key: row[key] for key in fields if key in row}

    documents = []
    for doc in payload['documents']:
        row = {'id': mask(doc['id']), 'pages': [{'page': p['page'], 'text': redact(p['text'])} for p in doc['pages']]}
        if doc.get('context_only'):
            row['context_only'] = True
        binding = doc.get('receipt_binding')
        if binding:
            row['receipt_binding'] = pick(binding, ('kind', 'received_at', 'binding_kind'))
        documents.append(row)
    calendar = []
    for event in payload['existing_calendar']:
        row = pick(event, ('start_utc', 'end_utc', 'all_day'))
        row['uid'] = mask(event['uid'])
        # The actual event stays local for UID/conflict verification. Free-form
        # calendar titles and notes can contain unrelated private case history.
        activities = re.findall(r'开庭|鉴定质证|质证|证据交换|调查|询问|调解|听证|缴费|举证|付款|履行|收件|收到|截止|届满',
                                event.get('title') or '')
        row['title'] = '、'.join(dict.fromkeys(activities))
        calendar.append(row)
    wire = pick(payload, ('current_time', 'verified_holidays'))
    wire.update(case_number=case_alias, target_document_ids=[mask(i) for i in payload['target_document_ids']],
                documents=documents, existing_calendar=calendar)
    return wire, replacements


CORRUPTED_PLACEHOLDER = re.compile(r'【隐[0-9a-fA-F-]*|(?<!【)隐[0-9a-f]{8}-\d+】?')


class PlaceholderDamagedError(ValueError):
    """Raised when a model response truncates or mutates a redaction token."""


def verify_restored_placeholders(restored):
    def scan(item):
        if isinstance(item, str):
            if CORRUPTED_PLACEHOLDER.search(item):
                raise PlaceholderDamagedError('SMS_MODEL_PLACEHOLDER_DAMAGED：模型输出损坏了脱敏占位符，禁止猜测补全')
        elif isinstance(item, list):
            for v in item:
                scan(v)
        elif isinstance(item, dict):
            for v in item.values():
                scan(v)
    scan(restored)
    return restored


def restore(value, replacements):
    """Reconstruct exact original quotes/IDs only on the local validation path."""
    tokens = re.compile('|'.join(re.escape(k) for k in replacements)) if replacements else None
    def visit(item):
        if isinstance(item, str) and tokens:
            return tokens.sub(lambda m: replacements[m.group()], item)
        if isinstance(item, list):
            return [visit(v) for v in item]
        if isinstance(item, dict):
            return {k: visit(v) for k, v in item.items()}
        return item
    return verify_restored_placeholders(visit(value))


def main():
    parser = argparse.ArgumentParser(description='Configure future SMS text disclosure on this computer.')
    parser.add_argument('--state-dir', type=Path, default=Path(os.environ.get('COURT_STATE_DIR', Path.home()/'Library/Application Support/CourtSMSMonitor')))
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--enable-future', action='store_true')
    choice.add_argument('--disable', action='store_true')
    args = parser.parse_args()
    target = args.state_dir / CONSENT_FILE
    args.state_dir.mkdir(parents=True, exist_ok=True)
    if args.enable_future:
        current = read_json(target, {})
        if current.get('enabled') is True and current.get('recipient') == SERVICE and current.get('scope') == SCOPE:
            return
    atomic(target, {'scope': SCOPE, 'recipient': SERVICE, 'enabled': args.enable_future,
                    'received_after': datetime.now(timezone.utc).isoformat()})


if __name__ == '__main__':
    main()
