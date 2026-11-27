"""Turn SMS extraction into independent, source-bound appointments and receipt materials."""
from copy import deepcopy
import re

# Old responses did not classify receipt materials. Only unambiguous court
# document headings can supply a missing classification during local recovery.
HEADINGS = re.compile(r'案件受理通知书|受理案件通知书|受理通知书|应诉通知书|立案通知书|举证通知书|'
                      r'交纳诉讼费用通知书|诉讼费用交纳通知书|缴费通知书|交费通知书|'
                      r'民事答辩状|答辩状|司法鉴定申请书|民事判决书|民事裁定书|民事调解书')
DEADLINE_HEADING = re.compile(r'举证通知|诉讼费用|缴费通知|交费通知')
EXCLUDED = re.compile(r'司法公正码|诉讼风险提示书|退费银行账户信息确认书')
# An explicit conflict concerning the nominated activity must win over the proposal.
BLOCKING_FIELDS = {'start', 'date', 'action', 'location', 'conflict', 'anchor', 'calculation'}

def compact(value):
    return re.sub(r'\s+', '', value or '')


_PAYMENT = r'(?:款项|诉讼费(?:用)?|受理费|申请费|费用|缴费|交费|付款|缴款|缴纳|交纳|支付|预交|预缴|缴清|付清|到账)'
_PAYMENT_STATUS = re.compile(
    r'(?:是否|有无)(?:已经|已)?(?:缴|交款|付款)'
    + r'|(?:是否|有无|尚未|并未|尚无|已经|实际已|尚待|仍未|未见|已)' + _PAYMENT
    + r'|(?:是否|有无)(?:已(?:经)?|实际|完成)?' + _PAYMENT
    + r'|' + _PAYMENT + r'(?:是否|状态|情况|凭证|回单|回执|完成情况|已完成)'
    + r'|(?:核实|确认|核对|跟踪|查询|查明|检查)(?:实际|有无|是否|已)?' + _PAYMENT
)
_DEADLINE = re.compile(r'届满|截止|到期|期限|期间|起算|开庭前|举证|签收日|送达日|生效日|具体庭期')
_UNKNOWN = re.compile(r'待核|待定|待确认|需(?:补|核实|核对|确认)|须(?:补|核实|核对|确认)|待补|待明确|待取得|另行(?:通知|确定)|尚无|未(?:载|列|明|定|知|提供|确定|取得|成就|核实|确认)|不(?:详|明确|确定|清楚|足)|无(?:法|明确|具体)|缺(?:少|失)')
_TECHNICAL = re.compile(r'OCR|识别|图像|读回|回读|法源|法律数据库|法条|节假日|休假日|工作日历|矛盾|冲突|不一致|不符|错误|失败|原句|引文|已明确|已核实到期|精确下载|本件收到日期|本件收件日期|日程缺失|漏登', re.I)


def receipt_only_issue(issue, check=None):
    """Whether an SMS scheduling issue is outside the user's tracking scope."""
    note=compact(issue)
    if any(s in note for s in ('未取得与文书关联的真实起算原句','起算事实尚在未来',
                               '所引起算句含条件、否定或预定表述','起算日期或签收、送达、生效、实施事实未得到原句证明')):
        return True
    if not note or _TECHNICAL.search(note):
        return False
    if _PAYMENT_STATUS.search(note):
        return True
    check=check or {}
    if check.get('field')=='anchor':
        return True
    return bool((_DEADLINE.search(note) or check.get('deadline_related') is True) and _UNKNOWN.search(note))


def payment_check_event(event):
    label=compact(event.get('action_label') or event.get('subject'))
    return bool(_PAYMENT_STATUS.search(label))


def scheduling_checks(decision, extra=()):
    checks=decision.get('pending_checks',[])
    def issue(c):
        return c.get('issue') if isinstance(c,dict) else c
    suppressed={issue(c) for c in checks if receipt_only_issue(issue(c),c if isinstance(c,dict) else None)}
    active=[c for c in checks if issue(c) not in suppressed]
    issues=[s for s in [*decision.get('unresolved',[]),*extra]
            if s not in suppressed and not receipt_only_issue(s)]
    return active,issues


def scheduling_summary(summary, receipt=False):
    # Work only on the generated summary. User text outside the managed block
    # and original OCR quotations remain untouched.
    if not summary:
        return ''
    survivor=[]
    for segment in re.split(r'(?<=[。；;，])|(?<=,)(?!\d{3}(?:\D|$))',summary):
        if not segment.strip():
            continue
        match=_PAYMENT_STATUS.search(segment)
        if match:
            # "12月3日应缴2,476元，是否已缴待核" may also lack punctuation
            # before the status. Keep the concrete preceding obligation verbatim.
            prefix=segment[:match.start()].rstrip(' ，,，；;（(')
            if re.search(r'\d\s*元|\d[年月日]|\d{4}-\d{2}-\d{2}',prefix) and not _UNKNOWN.search(prefix):
                survivor.append(prefix+'。')
            suffix=segment[match.end():]
            stated=re.search(r'(?:应(?:当)?(?:于|在)?[^，。；]{0,22}?(?:预交|预缴|缴纳|交纳|缴付)|'
                             r'(?:截止日期|届满日)(?:为|是|在|[：:]))[^，。；]*',suffix)
            if stated and re.search(r'\d',stated.group()) and not _UNKNOWN.search(stated.group()):
                survivor.append(stated.group()+'。')
        elif not receipt_only_issue(segment) and not (receipt and re.search(r'开庭前|庭审前|另行通知后|待(?:送达|生效|签收)后',segment)
                                                     and not re.search(r'\d{1,2}月\d{1,2}日|\d{4}-\d{2}-\d{2}',segment)):
            survivor.append(segment)
    text=''.join(survivor).rstrip(' ，,，；;')
    return text+'。' if text and text!=summary and text[-1] not in '。.!！' else text

def source_matches(byid, owner, item):
    doc = byid.get(owner)
    page = item.get('source_page')
    quote = compact(item.get('source_quote'))
    return bool(doc and type(page) is int and 1 <= page <= len(doc['pages'])
                and len(quote) >= 4 and quote in compact(doc['pages'][page-1]['text']))

def legacy_material(info):
    for p in info['pages'][:1]:
        for line in p['text'].splitlines()[:15]:
            title = compact(line)
            if len(title) > 42 or EXCLUDED.search(title):
                continue
            match = HEADINGS.search(title)
            if match and not re.search(r'[，。；：:]|附送|提交|收到|本院.*(?:作出|办理)', title):
                return dict(owner_doc=info['id'], document_label=match.group(), source_page=p['page'],
                            source_quote=line.strip(), deadline_related=bool(DEADLINE_HEADING.search(match.group())))
    return None

def court_fee_ticket(info):
    """A court fee ticket establishes receipt, including when the ticket predates the SMS."""
    if not info.get('pages'):
        return None
    page = info['pages'][0]
    text = compact(page['text'])
    if not re.search(r'交款人|缴款人|付款人', text) or not re.search(r'合计|金额', text):
        return None
    for line in page['text'].splitlines()[:15]:
        title = compact(line)
        if re.fullmatch(r'[\u3400-\u9fff]{0,14}(?:人民法院票据|非税收入统一票据)[（(]电子[）)]', title):
            return dict(owner_doc=info['id'], document_label=title, source_page=page['page'],
                        source_quote=line.strip(), deadline_related=False)
    return None


def receipt_materials(result, documents):
    byid = {d['id']: d for d in documents}
    explicit = {}
    for material in result.get('receipt_materials', []):
        owner = material.get('owner_doc')
        label = compact(material.get('document_label'))
        if not source_matches(byid, owner, material) or not label or len(label) > 42:
            raise ValueError('收到材料的名称、页码或引文待核')
        if label not in compact(material['source_quote']):
            raise ValueError('收到材料名称未在所引原文中出现')
        if EXCLUDED.fullmatch(label) and not material.get('deadline_related'):
            continue
        explicit[owner] = deepcopy(material)
    classes = {d['id']: d.get('receipt_class') for d in result['documents']}
    for d in documents:
        owner = d['id']
        if owner in explicit or classes.get(owner) == 'appointment_only':
            continue
        material = court_fee_ticket(d)
        if not material and classes.get(owner) != 'none':
            material = legacy_material(d)
        if material is not None:
            explicit[owner] = material
        elif classes.get(owner) in ('receipt_only', 'receipt_deadline'):
            raise ValueError('模型标注了实际收件，但缺少材料名称所在页的原句')
    return list(explicit.values())

def blocking_checks(event, checks, unresolved, display_note):
    owner = event['owner_doc']
    issues = [c for c in checks if c.get('owner_doc') == owner]
    for check in issues:
        target = check.get('blocks_action')
        if receipt_only_issue(check.get('issue'),check):
            if _PAYMENT_STATUS.search(compact(check.get('issue'))) or target not in (event.get('action_label'),'*'):
                continue
        if target == event.get('action_label') and check.get('field') in BLOCKING_FIELDS:
            return str(check['issue'])
        if target == '*' and check.get('field') in BLOCKING_FIELDS:
            return str(check['issue'])
        if target is None and not display_note(check.get('issue'), [event]):
            # An old response may have an unscoped conflict. Limit it to the
            # owning document; new responses must identify the affected action.
            return str(check['issue'])
    for note in unresolved:
        if display_note(note, [event]) or receipt_only_issue(note) or any(c.get('issue') == note for c in issues):
            continue
        if re.search(r'冲突|无法确定|不能确认|待核|不明|不清|未确认|未核实', note):
            return note
    return ''

def dedup_appointment(e, existing, case):
    """Bind an unmarked manual appointment only when its identity is unambiguous."""
    from datetime import datetime
    when = datetime.fromisoformat(e['start'])
    matches = []
    for old in existing:
        title = old.get('title') or ''
        notes = old.get('notes') or ''
        if case not in title + notes or e['action_label'] not in title + notes:
            continue
        if datetime.fromisoformat(old['start_utc'].replace('Z','+00:00')) == when:
            matches.append(old)
    if e.get('existing_uid') and not any(x['uid'] == e['existing_uid'] for x in matches):
        raise ValueError('拟复用的日程时间或事项不同，须核实变更')
    if len(matches) > 1:
        raise ValueError('同案同事项同一开始时间的日程有多条，须核对UID')
    if matches:
        old = matches[0]
        if compact(old.get('location')) and compact(old.get('location')) != compact(e.get('location')):
            raise ValueError('已有日程地点与本次传票不一致，须核实')
        e['existing_uid'] = old['uid']
        existing_key = next((s.removeprefix('法院材料事项ID：') for s in (old.get('notes') or '').splitlines()
                             if s.startswith('法院材料事项ID：')), None)
        if existing_key:
            e['event_key'] = existing_key
    # Distinct sessions of the same activity must never collide merely because
    # the model happens to repeat the same category and subject.
    e.setdefault('event_key', '|'.join([case, e['action_label'], when.isoformat()]))

def appointment_end(event, documents):
    """A missing end is display metadata. A sourced, explicit end stays intact."""
    from datetime import datetime, timedelta
    if event.get('event_kind') != 'appointment':
        return
    start = datetime.fromisoformat(event['start'])
    proof = event.get('end_evidence')
    # A saved extraction can predate the explicit-end field. Recover a clear
    # end from the quoted interval only if it begins at this event's own start.
    if not proof:
        quote=event.get('source_quote') or ''
        normalized=compact(quote)
        h=start.hour; minute=start.minute
        start_label=(f'{h}(?:[:：]{minute:02d}|[时点]{minute}分?)' if minute
                     else f'{h}(?:[:：]00|[时点](?:00?分|整)?)')
        if re.search(start_label+r'(?:至|到|[-—～~])(?=(?:上午|下午|中午|晚上|凌晨)?\d)|结束(?:时间|时刻)[：:为]?\d',normalized):
            proof=dict(source_page=event.get('source_page'),source_quote=quote)
            event['end_evidence']=proof
    if proof:
        if not source_matches(documents,event['owner_doc'],proof):
            raise ValueError('法院明示结束时间的页码或原句未核实')
        quote=compact(proof['source_quote'])
        # Check the time directly after a range/end label, not the first number on the page.
        match=re.search(r'(?:至|到|[-—～~]|结束(?:时间|时刻)?[：:为]?)(?:(20\d{2})年(\d{1,2})月(\d{1,2})日)?'
                        r'(上午|下午|中午|晚上|凌晨)?(\d{1,2})(?:[:：](\d{2})|[时点](?:(\d{1,2})分?)?)',quote)
        if not match:raise ValueError('引文未明确对应结束时刻')
        y,m,d,period,h,minute1,minute2=match.groups()
        hour=int(h)+(12 if period in ('下午','中午','晚上') and int(h)<12 else 0)
        date=start.date().isoformat() if y is None else f'{int(y):04d}-{int(m):02d}-{int(d):02d}'
        end_proved=datetime.fromisoformat(f'{date}T{hour:02d}:{int(minute1 or minute2 or 0):02d}:00+08:00')
        if end_proved<=start or (event.get('end') and datetime.fromisoformat(event['end'])!=end_proved):
            raise ValueError('结束时刻或时区与原文不一致')
        event['end']=end_proved.isoformat()
        event['end_basis']='document_explicit'
    else:
        event['end']=(start+timedelta(hours=1)).isoformat()
        event['end_basis']='calendar_display'
        if '预留' not in event.get('explanation',''):
            event['explanation']=(event.get('explanation','')+' 结束时间仅作日历显示预留。').strip()

def resolved_receipt_anchor(issue, event):
    if not (event.get('anchor_evidence',{}).get('kind')=='receipt_of_this_notice'
            and event.get('legal_audit_ids') and not event.get('sms_calculation_error')):
        return False
    note=compact(issue)
    if re.search(r'冲突|付款期限有误|金额|付款状态|附条件|其他|另一|他人|对方|开庭|举证|裁判|生效|财产保全|冻结',note):
        return False
    return bool(re.search(r'收到|接收|收件|签收|送达|起算',note)
                and re.search(r'无|不|缺|待核|未|不能',note))
