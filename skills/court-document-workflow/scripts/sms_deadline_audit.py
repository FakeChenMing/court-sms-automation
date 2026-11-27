"""Verify a proposed relative deadline without transmitting any case content to a law service."""
import asyncio
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re

from deadline_math import DATA, calculate
from legal_sources import isolated
from sms_calendar_plan import compact, source_matches

# The lookup accepts only these public regulation names and numeric article
# numbers. Search text for the second database comes from the first database.
PROCEDURAL_LAWS = {
    '中华人民共和国民事诉讼法', '最高人民法院关于适用《中华人民共和国民事诉讼法》的解释',
    '最高人民法院关于民事诉讼证据的若干规定', '诉讼费用交纳办法', '人民法院在线诉讼规则',
    '最高人民法院关于人民法院办理财产保全案件若干问题的规定',
    '最高人民法院关于人民法院民事执行中查封、扣押、冻结财产的规定',
    '中华人民共和国仲裁法', '中华人民共和国行政诉讼法', '中华人民共和国民法典',
}
PKU = 'mcp-law'
YUANDIAN = 'yuandian-law'

def payload(response):
    if not isinstance(response, dict):
        raise ValueError('法律数据库未返回有效条文')
    if response.get('isError'):
        message=' '.join(str(x.get('text','')) for x in response.get('content',[]) if x.get('type')=='text')
        raise ValueError('法律数据库账户余额不足' if '余额不足' in message else '法律数据库未返回有效条文')
    result = response.get('structuredContent')
    if isinstance(result, dict):
        return result
    for block in response.get('content', []):
        if block.get('type') != 'text':
            continue
        try:
            value = json.loads(block['text'])
        except (KeyError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    rendered='\n'.join(b.get('text','') for b in response.get('content',[]) if b.get('type')=='text')
    if rendered.startswith('命中约'):
        return {'rendered_articles':rendered}
    raise ValueError('法律数据库条文结构不可核验')

def same_title(name, title):
    return re.sub(r'[（(][^()（）]*[修正订][^()（）]*[）)]$', '', compact(name)) == title

def current_clause(row, title, number, day, source):
    if source in (YUANDIAN,'lawmcp-flk'):
        keys = ('regulation_name','number','effective_date','validity_status','content')
    else:
        keys = ('law_title','article_number','implement_date','timeliness','article_content')
    name, n, enacted, validity, clause = (row.get(k) for k in keys)
    if not (same_title(name, title) and str(n) == number and enacted
            and str(enacted)[:10] <= day and validity in ('现行有效', '有效')
            and isinstance(clause,str) and len(compact(clause)) >= 8):
        raise ValueError('法条名称、条号、效力、适用日期或正文未核实')
    # Only non-access-bearing, directly verifiable fields go into the audit.
    return {k: row[k] for k in keys if k in row} | {
        k:row[k] for k in ('article_id','gid','article_label','article_number','document_no','issue_department','issuing_authority','publication_date','fallback_reason') if k in row}

def lookup(title, number, day):
    def call(server, tool, args):
        return payload(isolated(dict(server=server, operation='call', name=tool, arguments=args)))
    try:
        yd = call(YUANDIAN, 'yuandian_get_legal_article_detail',
                  dict(regulation_name=title, article_number=number, reference_date=day))
        ydrow = yd.get('data')
        if not isinstance(ydrow, dict) or ydrow.get('type') not in ('article','法条'):
            raise ValueError('元典未定位有效单条法条')
        first_source,tool=YUANDIAN,'yuandian_get_legal_article_detail'
        first=current_clause(ydrow,title,number,day,first_source)
    except (RuntimeError,ValueError,TypeError,OSError,KeyError) as error:
        from sms_statute_source import statute_article
        first_source,tool='lawmcp-flk','get_flk_law_detail'
        first=current_clause(statute_article(title,number),title,number,day,first_source)
        first['fallback_reason']='元典账户余额不足' if '余额不足' in str(error) else '元典未取得有效条文'
    body = re.sub(r'^第[〇零一二三四五六七八九十百千万\d]+条(?:之[一二三四五六七八九十]+)?','',compact(first['content']))
    term = re.search(r'[\u3400-\u9fff]{4,16}', body)
    if not term:raise ValueError('元典返回的法条正文不足以交叉核验')
    pku = call(PKU, 'search_law_articles_by_keyword',
               dict(title=title, fulltext=first.get('article_number') or term.group(), timeliness=['现行有效'],page_size=10))
    rows=pku.get('items') or []
    if not rows and pku.get('rendered_articles'):
        # Older PKU transports expose formatted text instead of structuredContent.
        for section in re.split(r'(?m)^- ',pku['rendered_articles'])[1:]:
            header, _, body=section.partition('\n')
            header_match=re.fullmatch(r'《(.+)》(第[〇零一二三四五六七八九十百千万]+条(?:之[一二三四五六七八九十]+)?)（([^，]+)，(\d{4}-\d{2}-\d{2})）',header.strip())
            if not header_match or header_match[2]!=first.get('article_number'):continue
            clause=re.split(r'(?m)^\s*(?:https?://|链接[：:])',body)[0].strip()
            rows.append(dict(law_title=header_match[1],article_number=number,article_label=header_match[2],
                             timeliness=header_match[3],implement_date=header_match[4],article_content=clause))
    for row in rows:
        try:second=current_clause(row,title,number,day,PKU)
        except (TypeError,ValueError):continue
        return [(first_source,tool,first), (PKU,'search_law_articles_by_keyword',second)]
    raise ValueError('法宝未返回同一有效法条正文')

DIRECT_PERIOD=re.compile(
    r'(?:收到|接到|收悉)本(?:通知书|举证通知书|缴费通知书|交费通知书|裁定书|决定书|判决书|文书)'
    r'(?:之|的)?(?:次日(?:起)?|之日起|日起|后)([一二三四五六七八九十百零\d]+)(?:个)?'
    r'(工作日|日|天|月|年)内(?:向本院|向人民法院|向法院|依法|及时)?'
    r'((?:预交|预缴)(?:上述费用|上列费用|案件受理费|诉讼费)|交纳案件受理费|缴纳案件受理费|交纳诉讼费|缴纳诉讼费|'
    r'提交证据材料|提交书面证据|提交证据|提交答辩状|提交书面意见|提交补正材料|提出书面异议|提出异议)')
UNIT={'日':'calendar_days','天':'calendar_days','工作日':'working_days','月':'months','年':'years'}

COURT_NOTICE_HEADINGS={
    'fee':r'(?:交纳|缴纳|预交|补交)?(?:诉讼费(?:用)?|案件受理费|申请费|保全申请费)(?:交纳|缴纳|预交|补交)?通知书|缴费通知书|交费通知书',
    'evidence':r'举证通知书|限期举证通知书|提交证据通知书',
    'other':r'应诉通知书|补正通知书|限期补正通知书|提交书面意见通知书|异议通知书',
}
PARTY_DOCUMENT=re.compile(r'答辩状|起诉状|上诉状|鉴定申请|代理词|证据目录|证据清单|情况说明|答辩意见|诉讼风险提示|空白模板')

def notice_family(doc):
    """A quoted court notice inside a party's submission cannot start a new period."""
    first=next((p for p in doc.get('pages',[]) if p.get('page')==1 and
               p.get('source_sha256')==doc.get('source_sha256') and p.get('ocr_anomaly') is False),None)
    if not first:return ''
    name=Path(doc.get('source_path','')).stem
    if PARTY_DOCUMENT.search(name) or re.search(r'(?:模板|范本|样[本式张])',name):return ''
    # OCR occasionally flattens the header and first sentence. Recognize the
    # heading only at the front, with an optional court name on the same line.
    header=first.get('text','').lstrip()[:320]
    leading=compact(re.split(r'[。；;：:]',header,maxsplit=1)[0])
    if re.search(r'附件|附录|范本|模板|样[本式张]|引述|摘录|复印件|答辩状|起诉状|申请书|代理词',leading[:55]):return ''
    for family,titles in COURT_NOTICE_HEADINGS.items():
        prefix=r'^(?:(?:中华人民共和国)?[\u3400-\u9fff]{0,35}?(?:人民法院|知识产权法院|海事法院|金融法院|互联网法院))?'
        match=re.match(prefix+r'('+titles+r')(?=[（(\s。；;：:0-9]|$)',header) or re.match(
                prefix+r'('+titles+r')(?=[（(。；;：:0-9]|$)',leading)
        if not match:continue
        covered=match.group()
        if ('法院' not in covered and not re.search(titles,name) and
            not re.search(r'(?:人民法院|知识产权法院|海事法院|金融法院|互联网法院)',header[:80])):
            return ''
        return family
    return ''

def direct_receipt_candidates(case, doc):
    from datetime import timedelta
    from receipt_binding import timestamp
    from sms_statute_source import chinese_number
    binding=doc.get('receipt_binding') or {}
    if not (binding.get('binding_kind') in ('download_manifest','download_job') and binding.get('kind')=='delivery_sms'
            and binding.get('document_sha256')==doc.get('source_sha256') and binding.get('source_doc')==doc.get('id')
            and type(binding.get('source_rowid')) is int and binding['source_rowid']>0
            and binding.get('binding_source') and binding.get('received_at')):
        return []
    if not re.search(r'民(?:初|终|再|申|特|辖|撤)|执',case):return []
    family=notice_family(doc)
    if not family:return []
    day=timestamp(binding['received_at']).date().isoformat();matching=[]
    for p in doc.get('pages',[]):
        if p.get('source_sha256')!=doc['source_sha256'] or p.get('ocr_anomaly') is not False:continue
        text=p.get('text',''); positions=[i for i,c in enumerate(text) if not c.isspace()]
        stream=''.join(text[i] for i in positions)
        for m in DIRECT_PERIOD.finditer(stream):
            left=max(stream.rfind('。',0,m.start())+1, m.start()-100)
            if re.search(r'如|倘|若|如果|仅当|应当另行|他人|对方|被告收到|原告收到',stream[left:m.start()]):continue
            q=text[positions[left]:positions[m.end()-1]+1];action=m[3]
            fee=any(v in action for v in ('费','预交'))
            if (fee and family!='fee') or (not fee and family=='fee'):continue
            if '证据' in action and family!='evidence':continue
            if not fee and '证据' not in action and family!='other':continue
            if re.search(r'他人|复述|引述|引用|原通知载明|原通知书载明|旧通知书|样例|示例|范本',stream[max(0,left-50):m.start()]):continue
            # The common form says "上述费用". Link those words to their concrete
            # object on the very same source page before naming the deadline.
            if fee and not re.search(r'诉讼费用|案件受理费|申请费',stream[:m.start()]):continue
            amount=int(m[1]) if m[1].isdecimal() else next((i for i in range(1,1000) if chinese_number(i)==m[1]),0)
            spec=dict(anchor_date=day,amount=amount,unit=UNIT[m[2]],direction=1,adjustment='next_working')
            if not amount:continue
            evidence=dict(kind='receipt_of_this_notice',source_doc=doc['id'],source_page=p['page'],source_quote=q,date=day,
                          source_rowid=binding['source_rowid'],document_sha256=binding['document_sha256'])
            rules=[dict(regulation_name='中华人民共和国民事诉讼法',article_number='85',
                        quote='期间开始的时和日，不计算在期间内。'),
                   dict(regulation_name='中华人民共和国民事诉讼法',article_number='85',
                        quote='以法定休假日后的第一日为期间届满的日期')]
            if fee and ('费' in action or '预交' in action) and amount==7 and m[2] in ('日','天'):
                rules.append(dict(regulation_name='诉讼费用交纳办法',article_number='22',
                                  quote='自接到人民法院交纳诉讼费用通知次日起7日内交纳案件受理费'))
            subject='预交案件受理费' if fee and '案件受理费' in stream else ('缴纳诉讼费' if fee else action)
            entry=dict(owner_doc=doc['id'],event_kind='deadline',category='诉讼费缴纳' if fee else action,subject=subject,
                       title=case+' '+subject+'截止',action_label=action,source_page=p['page'],source_quote=q,all_day=True,
                       basis_type='calculated',anchor_evidence=evidence,location='',law_requirements=rules,legal_audit_ids=[],
                       calculation_spec=spec,calculation='从本通知首次实收日按文书指定期间计算并按已核实的休假日规则处理。',
                       explanation='原件明确以收到本通知为起算条件，已精确对应本次送达清单与文书原件。')
            try:
                due=calculate(spec)['date']
                start=timestamp(due+'T00:00:00+08:00')
                entry.update(start=start.isoformat(),end=(start+timedelta(days=1)).isoformat())
            except (AssertionError,TypeError,ValueError,KeyError):
                entry['sms_calculation_error']='官方休假日历对该期间的覆盖不足，期限待核'
            matching.append(entry)
    # Distinct per-action periods require itemization; ambiguous repeated rules
    # about the very same action stay in the receipt audit for targeted review.
    for event in matching:
        if sum(x['action_label']==event['action_label'] for x in matching)>1:
            event['sms_calculation_error']='本件同一事项出现多个起算或期间表述，须逐项核对'
    return matching

def add_direct_receipt_candidates(result, documents, targets):
    for doc in documents:
        if doc.get('id') not in targets:continue
        generated=direct_receipt_candidates(result['case_number'],doc)
        if not generated:continue
        def is_same_action(candidate, local):
            if candidate.get('owner_doc')!=doc['id'] or candidate.get('event_kind')!='deadline':return False
            candidate_quote=compact(candidate.get('source_quote'))
            return (local['action_label']==candidate.get('action_label') or
                    (candidate_quote and (compact(local['source_quote']) in candidate_quote or candidate_quote in compact(local['source_quote']))))
        result['events']=[e for e in result['events'] if not any(is_same_action(e,x) for x in generated)]
        result['events'].extend(generated)

def anchor_checked(e, docs):
    proof=e.get('anchor_evidence') or {}
    if not source_matches(docs,proof.get('source_doc'),proof):
        raise ValueError('未取得与文书关联的真实起算原句')
    if proof.get('kind')=='receipt_of_this_notice':
        doc=docs.get(e.get('owner_doc'),{})
        candidates=direct_receipt_candidates(e.get('case_number') or doc.get('case_number') or '民初',doc)
        bound=next((x for x in candidates if x['anchor_evidence']==proof and x['action_label']==e.get('action_label') and
                    x['calculation_spec']==e.get('calculation_spec') and x.get('start')==e.get('start')
                    and not x.get('sms_calculation_error')),None)
        if not bound:raise ValueError('本通知收到日、期间原句、动作和收件清单未精确对应')
        return calculate(e['calculation_spec'])
    q=compact(proof['source_quote'])
    if len(q)>350:raise ValueError('起算原句须定位到实际发生的具体事实')
    dates={f'{int(y):04d}-{int(m):02d}-{int(d):02d}' for y,m,d in re.findall(r'(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})',q)}
    if dates!={proof.get('date')} or not re.search(r'已(?:经)?(?:实际)?签收|签收(?:时间|日期|人|成功)|确认收悉|送达(?:成功|时间|日期)|已(?:于.{0,12})?送达|生效日期|已(?:于.{0,12})?生效|实施日期|冻结起始日期|实际查封日期|实际收到',q):
        raise ValueError('起算日期或签收、送达、生效、实施事实未得到原句证明')
    if re.search(r'如(?:果)?|(?:之|次)日起|视为|拟于|预计|预计于|待签收|待送达|未送达|尚未|未签收',q):
        raise ValueError('所引起算句含条件、否定或预定表述')
    if proof['source_doc']!=e['owner_doc']:
        label=compact(proof.get('served_document'))
        owner=docs[e['owner_doc']]
        if len(label)<4 or label not in q or not any(label in compact(p['text']) for p in owner['pages']):
            raise ValueError('跨文书签收记录未指向具体期限材料')
    if proof['date']>datetime.now().astimezone().date().isoformat():
        raise ValueError('起算事实尚在未来')
    spec=e['calculation_spec']
    if spec.get('anchor_date')!=proof['date'] or spec.get('amount',0)<=0:
        raise ValueError('起算事实与期限算式不一致')
    answer=calculate(spec)
    if answer['date']!=str(e.get('start',''))[:10]:
        raise ValueError('拟登记日期与独立复算结果不符')
    return answer

def verify_period(e, law_texts):
    """Only promote an unambiguous period and adjustment actually stated in the evidence."""
    from datetime import date
    from sms_statute_source import chinese_number
    from deadline_math import working
    spec=e['calculation_spec'];source=compact(e['source_quote'])
    expected=spec['amount'];index={chinese_number(i):i for i in range(1,1000)}
    units={'日':'calendar_days','天':'calendar_days','工作日':'working_days','月':'months','年':'years'}
    pattern=re.compile(r'([1-9]\d{0,3}|[一二三四五六七八九十百千零]+)(?:个)?(工作日|日|天|月|年)(?:内|前|后|届满|以内|以前|之内)')
    def periods(text):
        return {(int(n) if n.isdecimal() else index.get(n),units[u]) for n,u in pattern.findall(text)}
    actual=periods(source)
    if not actual:
        # A statutory period from the returned law must specifically identify
        # the same obligation; an arbitrary seven-day clause cannot supply it.
        action=compact(e['action_label'])
        relevant=[q for q in law_texts if action in q]
        actual=set().union(*(periods(q) for q in relevant))
    if actual!={(expected,spec['unit'])}:
        raise ValueError('原件或对应法条的期间数量、单位与算式不唯一匹配')
    body=source+'。'+'。'.join(law_texts)
    direction=spec.get('direction',1)
    if direction!=1 or re.search(r'提前|届满前|期满前',source):
        raise ValueError('反向推算须另核提前办理依据')
    if not re.search(r'(?:起算|起始|开始)的?(?:时和)?日.{0,12}不(?:计|算)入|次日(?:起|开始)|开始的时和日.{0,6}不计算在期间内',body):
        raise ValueError('起算当日是否计入的依据尚未核实')
    anchor=e['anchor_evidence']['source_quote']
    if re.search(r'签收|送达|收到|接到',source):
        if e['anchor_evidence'].get('kind')!='receipt_of_this_notice' and not re.search(r'签收|送达|实际收到|确认收悉',anchor):
            raise ValueError('期间起算行为与回证不一致')
    elif not any(tag in anchor and tag in source for tag in ('生效','查封','冻结','实施')):
        raise ValueError('未将起算事实与该事项的期间原句对应')
    answer=calculate(spec)
    for year in range(int(spec['anchor_date'][:4]),int(answer['date'][:4])+1):
        if str(year) not in DATA['years']:raise ValueError('期间跨越尚未核实官方安排的年份')
    adj=spec.get('adjustment','none')
    holiday_rule=bool(re.search(r'(?:休假日|节假日|休息日).{0,35}(?:后的第一日|后第一个工作日|后第一日|顺延|下一工作日)',body))
    if adj=='next_working' and not holiday_rule:raise ValueError('顺延至工作日的适用依据未核实')
    if adj=='previous_working':raise ValueError('提前至工作日的适用依据须专门核实')
    if adj=='none' and not working(date.fromisoformat(answer['unadjusted'])):
        if holiday_rule or not re.search(r'不(?:予)?顺延|遇(?:节|休)假日.{0,10}照常',body):
            raise ValueError('遇休假日的处理与原算式不符或尚无充分依据')

async def verify_calculations(result, documents, state, out):
    proposals=[e for e in result.get('events',[]) if e.get('basis_type')=='calculated']
    if not proposals:return []
    # Load rule-check skills only for an actual calculated deadline.
    for name in ('trial-scheduling-and-deadline-monitoring','legal-article-retrieval','legal-norm-validity-check'):
        path=Path.home()/'.codex/skills'/name/'SKILL.md'
        if not path.is_file() or not path.read_text().strip():
            for e in proposals:e['sms_calculation_error']='期限核验技能未加载：'+name
            return []
    docs={d['id']:d for d in documents};audit=[];memory={}
    for e in proposals:
        e['legal_audit_ids']=[]
        try:
            if e.get('sms_calculation_error'):raise ValueError(e['sms_calculation_error'])
            answer=anchor_checked(e,docs)
            if not e.get('explanation') or not e.get('calculation'):
                raise ValueError('缺少条文适用说明及从原件导出的期间算式')
            required=e.get('law_requirements')
            if not isinstance(required,list) or not 1<=len(required)<=8:
                raise ValueError('待核实所适用的法条及原文')
            day=e['anchor_evidence']['date'];ids=[];law_texts=[]
            for rule in required:
                title=rule.get('regulation_name');number=str(rule.get('article_number',''))
                quote=compact(rule.get('quote'))
                if title not in PROCEDURAL_LAWS or not re.fullmatch(r'[1-9]\d{0,3}(?:\.\d{1,2})?',number) or len(quote)<8:
                    raise ValueError('所需法条未精确定位，转单项法律核验')
                # Cache passes only on the same check day and for the exact
                # reference date, law and article; each claimed quote is rechecked.
                key=(title,number,day,datetime.now().astimezone().date().isoformat())
                if key not in memory:
                    cache=Path(state)/'sms_law_cache'/(hashlib.sha256(json.dumps(key,ensure_ascii=False).encode()).hexdigest()+'.json')
                    if cache.exists():
                        rows=json.loads(cache.read_text())
                    else:
                        rows=await asyncio.to_thread(lookup,title,number,day)
                        from sms_model_guard import atomic
                        cache.parent.mkdir(parents=True,exist_ok=True)
                        atomic(cache,rows)
                    memory[key]=rows
                rows=memory[key]
                law_texts.append(quote)
                if {r[0] for r in rows} not in ({PKU,YUANDIAN},{PKU,'lawmcp-flk'}) or len(rows)!=2:
                    raise ValueError('两家法律数据库的回执不全')
                for server,tool,row in rows:
                    checked=current_clause(row,title,number,day,server)
                    if quote not in compact(checked.get('content') or checked.get('article_content')):
                        raise ValueError('所依据的法律原句无法在两家数据库中逐字核实')
                    identifier='legal-'+str(len(audit)+1);ids.append(identifier)
                    audit.append(dict(id=identifier,server=server,tool=tool,arguments={'title':title,'article':number,'at':day},
                                      isError=False,queried_at=key[3],content=[dict(type='text',text=json.dumps(checked,ensure_ascii=False))]))
            verify_period(e,law_texts)
            e.update(legal_audit_ids=ids,legal_sources=required,
                     holiday_check=dict(official_url=answer['calendar'],checked_at=answer['calendar_checked_at']),
                     cross_check='已核对两家数据库的同条原文、引用和独立期限复算')
        except (OSError,ValueError,TypeError,KeyError,IndexError,RuntimeError,AssertionError) as error:
            e['sms_calculation_error']=str(error) or '相对期限依据待核'
    from sms_model_guard import atomic
    atomic(Path(out)/'legal-audit.json',{'calls':audit,'issues':[e['sms_calculation_error'] for e in proposals if e.get('sms_calculation_error')]})
    return audit
