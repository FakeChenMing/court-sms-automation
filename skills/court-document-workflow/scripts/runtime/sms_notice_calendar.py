"""Calendar items evidenced by received court SMS, independent of PDF acquisition."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
import sys
import fcntl
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile

sys.path.insert(1, str(Path(__file__).resolve().parent.parent))
import sms_model_guard as guard
from court_schedule_notices import parse_notice

TZ = timezone(timedelta(hours=8))
EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)
URI = re.compile(r'https?://[^\s<>【】，。；、]+|(?<![A-Za-z0-9_.-])(?:[A-Za-z0-9-]+\.)+(?:gov\.cn|com\.cn|cn|com|net|org)/[A-Za-z0-9_./?=&%#-]+', re.I)
SECRET = re.compile(r'(?:校验码|验证码|提取码|密码|口令|访问码|签收码|查询码|庭审码|证件号|银行账号|联系电话|手机号码|身份证号)')
PAREN_SECRET = re.compile(r'[（(][^（）()\n]{0,24}(?:校验码|验证码|提取码|密码|口令|访问码|签收码|查询码|庭审码|证件号|银行账号|联系电话|手机号码|身份证号|咨询电话)[^（）()\n]{0,36}[）)]')
LABELLED_SECRET_VALUE = re.compile(
    r'(?:校验码|验证码|提取码|密码|口令|访问码|签收码|查询码|庭审码|证件号|银行账号|联系电话|手机号码|身份证号|咨询电话)'
    r'(?:为|是|[：:])?\s*(?:0\d{2,3}-\d{7,8}|[A-Za-z0-9-]{4,32})(?![A-Za-z0-9年月日时分点])'
)
BARE_LONG_DIGITS = re.compile(r'(?<!\d)(?:0\d{2,3}-\d{7,8}|\d{11,32}[Xx]?)(?!\d)')
CASE = re.compile(r'[（(]\s*(20\d{2})\s*[）)]\s*([\u3400-\u9fffA-Za-z0-9\s]{3,30}?号)')
ORIGIN_CASE = re.compile(r'原案案号[：:]?\s*[（(]\s*(20\d{2})\s*[）)]\s*([\u3400-\u9fffA-Za-z0-9\s]{3,30}?号)')
AUX_CASE = re.compile(r'委鉴|评估|执保|财保')
DATE = r'(20\d{2})(?:年|[-/.])(\d{1,2})(?:月|[-/.])(\d{1,2})日?'
ACTION = r'(?:提交|提出|递交|办理|预缴|预交|缴纳|交纳|补充|补交|完成|履行|支付|提供|答复|回复|反馈|签署|签字|确认|举证|申报)'
CLOCK = r'(?:(上午|下午|中午|晚上|凌晨)?(\d{1,2})(?:[:：](\d{2})|[时点](?:(\d{1,2})分?|整)?))'
DIRECT = re.compile(r'(?:^|[，,：:])\s*(?:请(?:您|你方)?|应当|须|务必|应)?\s*(?:于|在|最迟(?:于|在)?|不迟于)\s*'+DATE+r'\s*(?:'+CLOCK+r')?\s*(以前|之前|前|当日|当天|为止)?\s*[,，]?\s*('+ACTION+r'[\u3400-\u9fffA-Za-z0-9（）()、\s]{0,50})$')
END_DATE = re.compile(r'(截止(?:日(?:期)?|时间)?|届满(?:日(?:期)?)?|最后期限)(?:为|是|至|[：:])\s*'+DATE+r'\s*(?:'+CLOCK+r')?$')
SIGN = re.compile(r'(?:文书|材料)[^，。；;]{0,10}(?:需要?|请|待|须)(?:您|你)?(?:进行)?签字确认')
RESULT = re.compile(r'(?:已出具鉴定结果|鉴定结果已(?:经)?出具|已出具鉴定意见)')
CONDITION = re.compile(r'(?:如(?:果)?|若|倘|仅当|对于|对[^，,。]{1,18}有异议)[^。；;！？]{0,65}$')
MATERIAL = re.compile(r'缴费通知书|交纳诉讼费(?:用)?通知书|举证通知书|立案通知书|受理通知书|判决书|裁定书|鉴定意见书|开庭通知书|传票|调解书')
CHANGE = re.compile(r'取消|撤销|改期|更改|原定|延期|暂缓|另行通知|作废|暂定|拟于')
FREEZE_SPAN = re.compile(r'(冻结|查封|扣押)(?:时间|期限)?自\s*'+DATE+r'\s*至\s*'+DATE)
RENEW_BEFORE = re.compile(
    r'请(?:在|于)?(?:上述|该)?(?:冻结|查封|扣押)?(?:期满|到期|届满)前(一个月|1个月|\d{1,3}(?:日|天))(?:内)?'
    r'(?:向本院)?((?:递交|提交|申请|办理)[\u3400-\u9fff]{0,12}(?:续冻|续封|续保)(?:申请(?:书)?|材料)?)'
)
APPLY_INSPECTION = re.compile(r'申请(?:在|于)\s*'+DATE+r'.{0,24}(?:现场勘验|现场鉴定|勘验|鉴定)')
SOURCE = '法院短信来源：'
SMS_MARK = '法院短信事项ID：'
DOC_MARK = '法院材料事项ID：'
TITLE_MARK = '法院短信初始标题：'
KIND_MARK = '法院短信事项：'


def compact(text):
    return re.sub(r'\s+', '', text or '').replace('(', '（').replace(')', '）')


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def source_case(text, normalized):
    # Bind a single case, or an explicitly labelled original case paired only with an auxiliary appraisal/preservation ID.
    cases = {f'（{year}）'+compact(suffix) for year, suffix in CASE.findall(text)}
    if len(cases) == 1:
        return normalized if normalized in cases else None
    if len(cases) == 2:
        origins = {f'（{year}）'+compact(suffix) for year, suffix in ORIGIN_CASE.findall(text)}
        others = cases - origins
        if len(origins) == 1 and len(others) == 1 and AUX_CASE.search(next(iter(others))):
            origin = next(iter(origins))
            return origin if normalized in (origin, next(iter(others))) else None
    return None


def subtract_months_or_days(iso_day, spec):
    import calendar
    base = datetime.fromisoformat(iso_day).date()
    if spec in ('一个月', '1个月'):
        year = base.year if base.month > 1 else base.year - 1
        month = base.month - 1 if base.month > 1 else 12
        day = min(base.day, calendar.monthrange(year, month)[1])
        return f'{year:04d}-{month:02d}-{day:02d}'
    days = int(re.match(r'\d+', spec).group())
    return (base - timedelta(days=days)).isoformat()


def logical_action(text):
    for pattern, label in ((r'提交异议|提出异议|异议提交|鉴定.*异议', '提交异议'),
                           (r'续冻|续封|续保', '递交书面续冻'),
                           (r'冻结届满|查封届满|扣押届满', compact(text)),
                           (r'提交证据|举证', '举证'), (r'(?:缴纳|预交|交纳|预缴).*费', '缴费')):
        if re.search(pattern, text):
            return label
    return compact(text).strip('。；，, ')


def _strip_local_secrets(segment):
    s = PAREN_SECRET.sub('', segment)
    s = re.sub(r'^\s*' + LABELLED_SECRET_VALUE.pattern + r'\s*[，,；;：:]?\s*', '', s)
    s = re.sub(r'\s*[，,；;]?\s*' + LABELLED_SECRET_VALUE.pattern + r'\s*$', '', s)
    s = LABELLED_SECRET_VALUE.sub('', s)
    s = re.sub(r'\s*[，,]?\s*' + BARE_LONG_DIGITS.pattern + r'\s*', '', s)
    if SECRET.search(s):
        s = re.sub(r'[^，,。！？；;\n]*' + SECRET.pattern + r'[^，,。！？；;\n]*', '', s)
    return re.sub(r'[，,]{2,}', '，', s).strip('，, ')


def source_lines(text):
    # Remove credential/phone tokens locally while preserving dates and conditions in the same clause.
    safe = URI.sub('。', text)
    lines = []
    instruction = r'(?:请(?:您|你方)?|应当|须|应|务必)?(?:在|于|最迟于|不迟于)20\d{2}'
    for raw_sentence in re.split(r'[。！？；;\n]', safe):
        sentence = _strip_local_secrets(raw_sentence)
        if not sentence:
            continue
        parts = re.split(r'([，,])', sentence.strip('，, '))
        current = parts[0]
        for separator, clause in zip(parts[1::2], parts[2::2]):
            if re.search(DATE, current) and (re.match(instruction, clause.lstrip()) or
                                            re.match(r'(?:逾期|超期)(?:未|视为|将|不|按)', clause.lstrip())):
                lines.append(current.strip())
                current = clause
            else:
                current += separator + clause
        if current.strip():
            lines.append(current.strip())
    return lines


def explicit_time(day, period, hour, minute, han_minute):
    if hour is None:
        return {}
    h = int(hour)
    if period and not 1 <= h <= 12:
        raise ValueError('上午或下午的时刻无效')
    if (period in ('下午', '晚上') and h < 12) or (period == '中午' and h < 6):
        h += 12
    elif period in ('凌晨', '上午') and h == 12:
        h = 0
    at = datetime.fromisoformat(day).replace(hour=h, minute=int(minute or han_minute or 0), tzinfo=TZ)
    return {'start': at.isoformat()}


def preceding_condition(lines, index, sentence, body):
    if index == 0:
        return ''
    previous = lines[index - 1]
    match = re.search(r'(?:^|[：:，,])((?:如(?:果)?|若|倘|仅当)[^。；！？，,]{1,50})$', previous)
    if not match or re.search(DATE, match.group(1)) or re.search(r'请|应当|务必|不得', match.group(1)):
        return ''
    condition = match.group(1)
    original = re.search(re.escape(condition) + r'([。；;\n]\s*)' + re.escape(sentence), body)
    return condition + original.group(1) if original else ''


def date_value(year, month, day):
    return datetime(int(year), int(month), int(day), tzinfo=TZ).date().isoformat()


def classify(body, case, received, generic=False):
    """Extract only stated calendar facts. Never calculate a relative/legal deadline."""
    if not case:
        return [], '短信缺少可唯一绑定的完整案号'
    lines = source_lines(body)
    available = '。'.join(lines)
    nodes = []
    issues = []
    has_date = bool(re.search(DATE, available))
    sig = SIGN.search(available)
    result = RESULT.search(available)
    receipt = '收到法院文书签字确认通知' if sig else '收到法院鉴定结果通知' if result else ''
    for index, sentence in enumerate(lines):
        # Preserve the original condition, including its subject, rather than
        # upgrading conditional objections or options into mandatory deadlines.
        clean = re.sub(r'^【[^【】]*法院】', '', sentence).strip()
        if not re.search(DATE, clean):
            continue
        if re.search(r'(?:无需|无须|不必|不得|不再需要)[^，,。；;]{0,55}' + ACTION, clean) and not re.search(r'[，,].*?(?:请|须|应当)(?:您|你方)?(?:在|于)', clean):
            continue
        if CHANGE.search(clean):
            issues.append('原文含变更或暂定日期')
            continue
        if APPLY_INSPECTION.search(clean) and not re.search(r'(?:本院|法院)(?:定于|兹定于|安排于)', clean):
            if not receipt:
                receipt = '收到法院鉴定勘验相关通知'
            issues.append('原文系申请日期而非法院已确定排期，待正式排期确认')
            continue
        freeze = FREEZE_SPAN.search(clean)
        if freeze:
            try:
                kind_word, y1, m1, d1, y2, m2, d2 = freeze.groups()
                _ = date_value(y1, m1, d1)
                end_day = date_value(y2, m2, d2)
                quote = clean[:145]
                subject_prefix = '账户' if '账户' in clean else '财产'
                nodes.append(dict(kind='boundary', day=end_day, action=f'{kind_word}届满',
                                  quote=quote, caption=f'{subject_prefix}{kind_word}届满（见短信原文）', conditional=False))
                renew = RENEW_BEFORE.search(clean)
                if renew:
                    offset_spec, renew_act = renew.groups()
                    renew_day = subtract_months_or_days(end_day, offset_spec)
                    label = logical_action(renew_act)
                    nodes.append(dict(kind='boundary', day=renew_day, action=label,
                                      quote=quote, caption=f'{label}（见短信原文）', conditional=False))
            except ValueError:
                issues.append('短信冻结日期异常')
            continue
        matched = DIRECT.search(clean)
        ending = END_DATE.search(clean) if not matched else None
        if matched or ending:
            try:
                if matched:
                    year, month, day, period, hour, minute, han_minute, bound, action = matched.groups()
                    prefix = clean[:matched.start()].rstrip('，,')
                    conditional = CONDITION.search(prefix)
                    clause = (clean[conditional.start():] if conditional else matched.group().lstrip('，,：: '))
                    # Explicit directions tied to a different subject must not be stripped.
                    if prefix and not conditional:
                        clause = clean
                    if not prefix:
                        clause = preceding_condition(lines, index, sentence, body) + clause
                    label = logical_action(action)
                else:
                    _, year, month, day, period, hour, minute, han_minute = ending.groups()
                    clause = clean
                    verb = re.search(r'(举证|缴费|预缴|提交异议|提出异议|履行|提交证据|申报债权)', clean)
                    if not verb:
                        issues.append('日期所指事项不明确')
                        continue
                    label = logical_action(verb.group())
                if len(clause) > 145 or SECRET.search(clause) or re.search(r'\d{11,}', clause):
                    issues.append('含日期的原句需在本机辨明事项')
                    continue
                day_text = date_value(year,month,day)
                nodes.append(dict(kind='boundary',day=day_text,action=label,quote=clause,
                                  caption=f'{label}（见短信原文）', conditional=bool(CONDITION.search(re.split('[，,。；;\n]', clause)[0])),
                                  **explicit_time(day_text, period, hour, minute, han_minute)))
            except ValueError:
                issues.append('短信日期异常')
            continue
        appointment_quote = clean
        if index + 1 < len(lines) and re.match(r'(?:开庭地点|地点|应到处所|应到场所)', lines[index + 1]):
            joined = re.search(re.escape(clean) + r'([。；;\n]\s*)' + re.escape(lines[index + 1]), body)
            if joined:
                appointment_quote = joined.group(0)
        slot = parse_notice(appointment_quote, Path('法院排期通知.pdf'), case, now=received.replace(tzinfo=None))
        if slot.get('status') == 'event':
            event=slot['event']
            start=datetime.fromisoformat(event['start']).replace(tzinfo=TZ)
            purpose=event['title'][len(case):].strip()
            nodes.append(dict(kind='appointment', day=start.date().isoformat(), start=start.isoformat(),
                              location=event['location'], action=purpose,caption=purpose,quote=appointment_quote[:180]))
        elif slot.get('status') != 'past':
            issues.append('有明确日期线索，原文未能唯一提取日程')
    if not receipt and generic and (not nodes or any(n['kind'] != 'appointment' for n in nodes)):
        receipt = '收到法院送达通知短信' if re.search(r'送达文书|发送了.+文书|查收|送达材料',available) else '收到法院案件通知短信'
    if not receipt and (issues or any(n['kind']!='appointment' for n in nodes)):
        receipt = '收到法院案件通知短信'
    if receipt:
        nodes.insert(0,dict(kind='receipt',day=received.date().isoformat(),action='收到材料',
                            caption=receipt,quote=sig.group() if sig else result.group() if result else receipt))
    if has_date and not nodes and not issues:
        return [], ''
    return nodes, '；'.join(dict.fromkeys(issues))


def verified_parties(case, root, db_path):
    from party_context import collect_case_messages
    if '执' in case:
        history=collect_case_messages(case,{},[],db_path)
        pairs={}
        for msg in history['messages']:
            match=re.search(r'你好[，,]([\u3400-\u9fffA-Za-z（）()]{2,48})[，,]你申请执行'
                            r'([\u3400-\u9fffA-Za-z、（）()]{2,90}?)(?:借款合同|租赁合同|买卖合同|民间借贷|劳动争议|服务合同|建设工程施工合同)纠纷一案',msg['text'])
            if match:
                pairs.setdefault(match.groups(),[]).append(msg['id'])
        if len(pairs)==1:
            (applicant, respondents),ids=next(iter(pairs.items()))
            members=respondents.split('、')
            label=applicant+'申请执行'+members[0]+('等' if len(members)>1 else '')
            return label, f'申请执行人：{applicant}。被执行人：{respondents}。主体依据：同案法院短信 '+ '、'.join(ids)+'。'

    path=root/'calendar_title_sources.json'
    if not path.is_file():
        return '', ''
    matches=[]
    for audit in json.loads(path.read_text()).values():
        if audit.get('case_number') != case:
            continue
        names=audit.get('party_names') or []
        if len(names)<2:
            continue
        title=audit.get('title','').split('｜')
        if len(title)==3 and title[0]==case and all(x in names for x in re.split('诉|与',title[1].replace('等',''))):
            matches.append((len(names),title[1],names))
    if not matches:
        return '', ''
    _,_,names=max(matches,key=lambda x:x[0])
    return names[0]+'与'+names[1]+('等' if len(names)>2 else ''),'同案已核当事人：'+'、'.join(names)+'。来源：既有同案日历主体核验记录。'


def plan_node(case, rowid, received_at, body_hash, node, parties):
    parties,party_note=parties
    kind, day = node['kind'],node['day']
    start = datetime.fromisoformat(node['start']) if node.get('start') else datetime.fromisoformat(day+'T00:00:00+08:00')
    timed_boundary = kind == 'boundary' and 'start' in node
    duration = timedelta(minutes=1) if timed_boundary else timedelta(hours=1) if kind=='appointment' else timedelta(days=1)
    end = start + duration
    if kind=='receipt':
        key=case+'|收到材料|'+day
    else:
        # Same verb can describe different obligations or different conditions.
        identity='|'.join((kind,case,start.isoformat(),node['action'],compact(node['quote'])))
        key=case+'|短信事项|'+day+'|'+digest(identity)[:24]
    caption=node['caption']
    if node.get('conditional') and node['action']=='提交异议':
        caption='对鉴定结果有异议时提交异议（短信所列日期）' if '鉴定结果' in node['quote'] else '有异议时提交异议（短信所列日期）'
    title='｜'.join(v for v in (case,parties,caption) if v)
    source=SOURCE+f'{received_at} 收到（信息记录 {rowid}）。'+node['quote'].rstrip('。')+'。'
    if kind=='appointment':
        source+='结束时刻为日历预留一小时。'
    if timed_boundary:
        source+='截止时刻按短信原文登记。'
    return dict(event_key=key,all_day=kind != 'appointment' and not timed_boundary,case_number=case,kind=kind,date=day,start=start.isoformat(),end=end.isoformat(),title=title,
                location=node.get('location',''),party_note=party_note,action=node['action'],caption=caption,source_line=source,
                source_rowid=rowid,source_sha256=body_hash,alarm_minutes=-10080 if kind=='boundary' else None)


def generated_title(row):
    notes=(row or {}).get('notes') or ''
    for line in notes.splitlines():
        if line.startswith(TITLE_MARK) and row.get('title')==line[len(TITLE_MARK):]:
            return row['title']
    return ''


def match_document_event(event, existing):
    """Return the existing equivalent SMS appointment/deadline, or stop on ambiguity."""
    case=event['case_number']
    kind=event.get('event_kind') or ('deadline' if event.get('is_deadline') else 'appointment')
    if kind=='receipt':
        return None  # Standard receipt group key is shared by both paths.
    date=datetime.fromisoformat(event['start']).astimezone(TZ)
    kin='boundary' if kind=='deadline' else 'appointment'
    action=logical_action(event.get('action_label') or event.get('subject') or '')
    candidates=[]
    for row in existing:
        notes=(row.get('notes') or '').splitlines()
        if not any(line.startswith(SMS_MARK+case+'|短信事项|') for line in notes):
            continue
        at=datetime.fromisoformat(row['start_utc'].replace('Z','+00:00')).astimezone(TZ)
        same=at==date
        # An all-day document date cannot silently absorb an SMS with a stated clock time.
        if kin == 'boundary' and at.date() == date.date() and at != date and action in [
            line.split('｜', 1)[1] for line in notes if line.startswith(KIND_MARK+'boundary｜')
        ] and (at.time() == datetime.min.time() or date.time() == datetime.min.time()):
            raise ValueError('文书和短信对同一期限的截止时刻精度不同，保留已登记时间')
        if not same or not any(line.startswith(KIND_MARK+kin+'｜') for line in notes):
            continue
        labels=[line.split('｜',1)[1] for line in notes if line.startswith(KIND_MARK+kin+'｜')]
        if action in labels:
            if any(('如' in line or '若' in line) for line in notes if line.startswith(SOURCE)):
                quote=(event.get('source_quote') or '')
                if not re.search('如|若|异议',quote):
                    raise ValueError('同案同日短信事项有条件，须核对文书与短信后复用日程')
            candidates.append(row)
        elif any(a in action or action in a for a in labels if a and action):
            raise ValueError('同案同日已有相关短信事项，须核对后再写')
    if len(candidates)>1:
        raise ValueError('同一事项匹配多个已登记短信日程')
    return candidates[0] if candidates else None


def native_message(db_path, rowid, decode):
    with closing(sqlite3.connect(db_path.as_uri()+'?mode=ro', uri=True, timeout=5)) as db:
        row=db.execute('SELECT text,attributedBody,date FROM message WHERE ROWID=? AND is_from_me=0',(rowid,)).fetchone()
    if not row:
        raise ValueError('无法定位原始收到的短信')
    return decode(row[0],row[1]),row[2]


def calendar_apply(root, plan, verify=False):
    request={'calendar_name':os.environ.get('COURT_CALENDAR_NAME','法院工作日历'),'mode':'verify' if verify else 'apply','event':plan}
    with (root/'calendar_review.lock').open('a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(prefix='court-sms-notice-') as folder:
            p=Path(folder)/'input.json';p.write_text(json.dumps(request, ensure_ascii=False))
            run=subprocess.run(['/usr/bin/osascript','-l','JavaScript',str(Path(__file__).with_name('sms_notice_calendar.js')),str(p)],
                               capture_output=True,text=True,timeout=70)
            if run.returncode:
                # JavaScript errors contain operational causes only, never message URLs or codes.
                raise RuntimeError('日历回读失败 '+run.stderr.strip()[:200])
            receipt=json.loads(run.stdout)
            if receipt.get('event_key')!=plan['event_key'] or not receipt.get('uid') or receipt.get('match_count')!=1 or receipt.get('verified') is not True:
                raise ValueError('日历回执不完整')
            return receipt


def load(root):
    path=root/'sms_notice_calendar.json'
    if not path.exists():
        return {'version':1,'messages':{}}
    data=json.loads(path.read_text())
    if data.get('version')!=1 or not isinstance(data.get('messages'),dict):
        raise ValueError('短信事项台账无法读取，已保留原数据')
    return data


def reconcile(root, jobs, db_path, decode, is_court, normalize, supported, *, preview=False, verify=False, only=None, force=False, write_calendar=calendar_apply):
    """Called under the monitor lock. Each immutable native message has its own results and retry."""
    path=root/'sms_notice_calendar.json'; queue=load(root)
    items=queue['messages']; now=datetime.now(TZ); subset={str(x) for x in only} if only is not None else None
    candidates=[]; plans=[]; errors=[]
    for key,job in jobs.items():
        if subset is not None and key not in subset:
            continue
        msg=job['message']; stamp=msg.get('date')
        record=items.get(key)
        if job.get('split_merged_into') and subset is None:
            if not (preview or verify):
                if not record or record.get('status') != 'document_workflow':
                    items[key] = {'source_rowid': int(key), 'status': 'document_workflow',
                                  'split_merged_into': job['split_merged_into'], 'plans': [], 'receipts': {}, 'source_issue': ''}
                    guard.atomic(path, queue)
            continue
        if record and not (preview or verify or subset or force):
            if record.get('status') in ('complete','document_workflow','source_review') and not (record.get('generic') and job.get('status') in ('manual','retry') and record.get('status')=='document_workflow'):
                continue
            if record.get('next_retry_at','')>now.isoformat():
                continue
        if not is_court(msg['text']) or not guard.message_after_cutoff(root,stamp):
            continue
        candidates.append((key,job,record or {}))
    # First persist the source identities and plans, before any Calendar side effect.
    for key,job,old in candidates:
        try:
            m=job['message']; rowid=int(key)
            if m['rowid']!=rowid: raise ValueError('短信任务来源编号不符')
            body,stamp=native_message(db_path,rowid,decode)
            if body!=m['text'] or stamp!=m['date'] or not guard.message_after_cutoff(root,stamp):
                raise ValueError('原短信与任务记录或收到截点不符')
            sha=digest(body)
            if old and old.get('source_sha256') not in (None,sha):
                raise ValueError('原短信指纹发生变化')
            sec=stamp/1e9 if stamp>1e10 else stamp
            received=(EPOCH+timedelta(seconds=sec)).astimezone(TZ)
            eval_body=body
            split_prefix=job.get('split_prefix_rowid')
            if isinstance(split_prefix, int) and job.get('inherited_case_number'):
                p_job=jobs.get(str(split_prefix)) or {}
                p_msg=p_job.get('message') or {}
                p_hid=int(p_msg.get('handle_id') or 0)
                cur_hid=int(m.get('handle_id') or 0)
                if (rowid - split_prefix == 1 and p_job.get('split_merged_into') == rowid
                        and p_hid > 0 and p_hid == cur_hid):
                    p_body,p_stamp=native_message(db_path,split_prefix,decode)
                    p_sec=p_stamp/1e9 if p_stamp>1e10 else p_stamp
                    if (p_body == p_msg.get('text') and p_stamp == p_msg.get('date')
                            and guard.message_after_cutoff(root,p_stamp) and -0.5 <= sec - p_sec <= 5.0):
                        p_case=source_case(p_body,normalize(p_body))
                        if p_case and p_case == job.get('inherited_case_number'):
                            case=p_case
                            eval_body=p_body+'\n'+body
                        else:
                            case=source_case(body,normalize(body))
                    else:
                        case=source_case(body,normalize(body))
                else:
                    case=source_case(body,normalize(body))
            else:
                case=source_case(body,normalize(body))
            generic=not supported(body) or job.get('status') in ('retry','manual')
            nodes,issue=classify(eval_body,case,received,generic)
            parties=verified_parties(case,root,db_path) if nodes else ('','')
            entries=[plan_node(case,rowid,received.isoformat(timespec='seconds'),sha,n,parties) for n in nodes]
            # A prior SMS fallback remains valid after the attachment later succeeds.
            if old.get('plans') and not entries:
                entries=old['plans']
            rec={**old,'source_sha256':sha,'source_rowid':rowid,'received_at':received.isoformat(),'case_number':case,
                 'generic':not bool(classify(eval_body,case,received,False)[0]),'plans':entries,'source_issue':issue}
            if eval_body != body:
                rec['split_prefix_rowid'] = int(split_prefix)
            rec.setdefault('receipts',{})
            if not entries:rec['status']='source_review' if issue else 'document_workflow'
            else:rec['status']='pending'
            items[key]=rec
            plans.extend(entries)
        except Exception as exc:
            errors.append((key,str(exc)))
            items[key]={**old,'source_rowid':int(key),'status':'retry','next_retry_at':(now+timedelta(minutes=1)).isoformat(),'error':str(exc)[:240]}
    if candidates and not (preview or verify):
        guard.atomic(path,queue)
    if preview:
        return {'plans':plans,'errors':errors,'sources':len(candidates)}
    for key,_,_ in candidates:
        rec=items[key]
        if rec['status']!='pending':
            continue
        for plan in rec['plans']:
            k=plan['event_key']
            try:
                previous=rec['receipts'].get(k,{})
                if previous.get('uid'):plan={**plan,'expected_uid':previous['uid']}
                result=write_calendar(root,plan,verify)
                rec['receipts'][k]=result
            except Exception as exc:
                errors.append((key,str(exc)));rec['error']=str(exc)[:240]
                rec['status']='retry'
                rec['next_retry_at']=(now+timedelta(minutes=min(60,2**min(6,rec.get('attempts',0))))).isoformat()
            if not verify:guard.atomic(path,queue)
        if rec['status']=='pending':
            rec['status']='source_review' if rec['source_issue'] else 'complete'
            for field in ('error','next_retry_at','attempts'):rec.pop(field,None)
        else:rec['attempts']=rec.get('attempts',0)+1
        if not verify:guard.atomic(path,queue)
    return {'plans':plans,'errors':errors,'sources':len(candidates),'items':{key:items[key] for key,_,_ in candidates}}


def health(root, scan_error=''):
    from collections import Counter
    checked=datetime.now(TZ).isoformat(timespec='seconds')
    records=load(root)['messages'] if not scan_error else {}
    issues=[{k:row.get(k) for k in ('source_rowid','case_number','received_at','status','source_issue','error','next_retry_at') if row.get(k)}
            for row in records.values() if row.get('status') in ('source_review','retry','pending')]
    return dict(checked_at=checked, status='error' if scan_error else 'attention' if issues else 'ok',
                counts=dict(Counter(row.get('status','unknown') for row in records.values())),
                issues=issues, scan_error=scan_error)
