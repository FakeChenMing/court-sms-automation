"""Isolated proof of receipt, appointment and relative-deadline behavior."""
import copy
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

SCRIPTS=Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0,str(SCRIPTS))
import workflow_worker as worker
import sms_deadline_audit as law
from dual_nodes import add_receipt_nodes,combine_receipt_events

class SmsCalendarRules(unittest.TestCase):
    def setUp(self):
        spec=importlib.util.spec_from_file_location('workspace_sms_policy',SCRIPTS/'sms_local_policy.py')
        policy=importlib.util.module_from_spec(spec);spec.loader.exec_module(policy)
        loader=patch.object(worker,'sms_local_policy',policy);loader.start();self.addCleanup(loader.stop)
        token=worker.MODEL_SCOPE.set('court_sms');self.addCleanup(worker.MODEL_SCOPE.reset,token)
        self.case='（2026）测01民初1号'
        self.source='案号：'+self.case+'。请于2098年12月14日15时到示例第4法庭鉴定质证。'
        self.doc=dict(id='d',source_sha256='ab'*32,source_path='/tmp/sample.pdf',sms_calendar_policy=policy.POLICY,
                      pages=[dict(page=1,engine=policy.PADDLE_ENGINE,source_sha256='ab'*32,text=self.source,ocr_anomaly=False)])
        self.raw=dict(case_number=self.case,documents=[dict(id='d',reviewed_pages=[1],date_inventory=[],conclusion='逐页已读')],
                      parties=[],events=[dict(owner_doc='d',category='鉴定质证',subject='鉴定质证',event_kind='appointment',
                      basis_type='document_explicit',action_label='鉴定质证',title=self.case+' 鉴定质证',
                      start='2098-12-14T15:00:00+08:00',all_day=False,location='示例第4法庭',source_page=1,source_quote=self.source)])
    def plan(self):
        return worker.prepare_sms_proposal(self.raw,[self.doc],['d'],self.case,[],[])
    def test_missing_end_optional_checks(self):
        result=self.plan()
        self.assertEqual(len(result['events']),1)
        self.assertEqual(result['events'][0]['end'],'2098-12-14T16:00:00+08:00')
        self.assertEqual(result['events'][0]['end_basis'],'calendar_display')
    def test_legacy_display_note_and_actual_blocker(self):
        self.raw['events'][0]['explanation']='结束时间仅为日历显示预留。'
        self.raw['documents'][0]['unresolved']=['原文未载明实际结束时间；事件结束时间仅为日历显示预留。']
        self.assertEqual(self.plan()['documents'][0]['unresolved'],[])
        self.raw['pending_checks']=[dict(owner_doc='d',source_page=1,source_quote=self.source,field='date',blocks_action='鉴定质证',issue='同份文书日期冲突')]
        self.assertFalse(self.plan()['events'])
    def test_explicit_end_and_unrelated_issue(self):
        self.doc['pages'][0]['text']+='安排为15时至16时30分。'
        self.raw['events'][0].update(end='2098-12-14T16:30:00+08:00',end_evidence=dict(source_page=1,source_quote='安排为15时至16时30分。'))
        self.raw['pending_checks']=[dict(owner_doc='d',source_page=1,source_quote=self.source,field='party',blocks_action='',issue='另一方名称待核')]
        result=self.plan();self.assertEqual(result['events'][0]['end_basis'],'document_explicit')
        self.assertEqual(result['events'][0]['end'],'2098-12-14T16:30:00+08:00')
    def test_clipped_or_wrong_venue_is_held(self):
        self.raw['events'][0]['location']='另一法院'
        self.assertFalse(self.plan()['events'])
    def test_receipt_only_and_dual_nodes(self):
        binding=dict(received_at='2098-02-02T10:00:00+08:00',source_rowid=77)
        self.doc['receipt_binding']=binding
        self.raw['events']=[]
        self.doc['pages'][0]['text']='立案通知书\n本院已经依法立案。'
        self.raw['receipt_materials']=[dict(owner_doc='d',document_label='立案通知书',source_page=1,source_quote='立案通知书',deadline_related=False)]
        r=self.plan();self.assertEqual([e['event_kind'] for e in r['events']],['receipt'])
        self.assertFalse(r['events'][0]['receipt_documents'][0]['deadline_related'])
        self.doc['pages'][0]['text']='缴费通知书\n请于2098年12月14日缴纳受理费。'
        self.raw['receipt_materials']=[dict(owner_doc='d',document_label='缴费通知书',source_page=1,source_quote='缴费通知书',deadline_related=True)]
        self.raw['events']=[dict(owner_doc='d',event_kind='deadline',basis_type='document_explicit',action_label='缴纳受理费',
                            category='缴费',subject='缴纳受理费',title=self.case+'缴纳受理费',all_day=True,start='2098-12-14T00:00:00+08:00',
                            end='2098-12-15T00:00:00+08:00',source_page=1,source_quote='请于2098年12月14日缴纳受理费。')]
        self.raw['documents'][0]['unresolved']=['是否已经缴费待核','另一项举证届满日期不详']
        self.raw['pending_checks']=[dict(owner_doc='d',source_page=1,source_quote='请于2098年12月14日缴纳受理费。',
            field='action',blocks_action='缴纳受理费',issue='是否已经缴费待核')]
        r=self.plan();due,receipt=r['events'];self.assertEqual(due['paired_receipt_key'],receipt['event_key'])
        self.assertEqual(receipt['due_dates'][0]['date'],'2098-12-14')
    def test_current_sms_receipt_retires_all_unknown_dates_on_merge(self):
        doc={**self.doc,'receipt_binding':dict(received_at='2098-02-02T10:00:00+08:00',source_rowid=77)}
        result=dict(case_number=self.case,events=[],receipt_materials=[dict(owner_doc='d',document_label='缴费通知书',
                    source_page=1,source_quote='缴费通知书',deadline_related=True)],pending_checks=[])
        current=add_receipt_nodes(result,[doc])['events'][0];old=copy.deepcopy(current)
        m=old['receipt_documents'][0];m.update(heading_record='heading.json',review_basis='verified_receipt',
            pending_deadlines=['期限材料正文尚未完整核实，须核对具体期限及起算依据。','另一项期限待核'])
        event=combine_receipt_events([current,old])[0];self.assertEqual(event['pending_deadlines'],[])
        self.assertEqual(event['receipt_documents'][0]['pending_deadlines'],[])

    def test_unconfirmed_deadline_only_registers_receipt(self):
        text='举证通知书\n请在本案开庭前提交证据。'
        self.doc['pages'][0]['text']=text
        self.doc['receipt_binding']=dict(received_at='2098-02-02T10:00:00+08:00',source_rowid=77)
        self.raw['events']=[]
        self.raw['documents'][0]['unresolved']=['开庭前举证，具体庭期尚未确定','是否已缴费待核']
        check=dict(owner_doc='d',source_page=1,source_quote='请在本案开庭前提交证据。',deadline_related=True,
                   issue='开庭前举证，具体庭期尚未确定',field='anchor',blocks_action='提交证据')
        self.raw['pending_checks']=[check,dict(check,issue='首页OCR日期冲突，须复核原件',field='conflict')]
        result=self.plan()
        self.assertEqual([e['event_kind'] for e in result['events']],['receipt'])
        receipt=result['events'][0]
        self.assertEqual(receipt['pending_deadlines'],[])
        self.assertEqual(result['documents'][0]['unresolved'],[])
        self.assertEqual([c['issue'] for c in result['pending_checks']],['首页OCR日期冲突，须复核原件'])
        from calendar_content import concise_notes
        receipt['action_summary']='须开庭前举证。'
        notes=concise_notes(receipt,[],'d',{'d':self.doc})
        self.assertNotIn('待核',notes)
        self.assertNotIn('到期日期',notes)
        self.assertNotIn('开庭前',notes)

    def test_old_flattened_issues_and_generated_summary(self):
        from sms_calendar_plan import scheduling_checks, scheduling_summary
        keep,issues=scheduling_checks(dict(pending_checks=['期限待核','日历读回失败'],unresolved=['期限待核']))
        self.assertEqual(keep,['日历读回失败']);self.assertEqual(issues,[])
        for text in ('2月3日应预交21元，是否已缴待核。','2月3日应预交21元是否已缴待核。'):
            self.assertEqual(scheduling_summary(text),'2月3日应预交21元。')
        self.assertEqual(scheduling_summary('是否已缴待核但应预交21元。'),'应预交21元。')

class DirectReceiptPeriod(unittest.TestCase):
    def test_direct_this_notice_binding_determines_relative_deadline(self):
        sha='aa'*32
        doc=dict(id='d',source_sha256=sha,source_path='交纳诉讼费用通知书.pdf',pages=[dict(page=1,source_sha256=sha,ocr_anomaly=False,
                 text='交纳诉讼费用通知书。预交案件受理费。收到本通知书次日起七日内预交上述费用。')],
                 receipt_binding=dict(received_at='2026-11-12T10:00:00+08:00',source_rowid=7,source_doc='d',
                                      kind='delivery_sms',binding_kind='download_manifest',binding_source='m.json',document_sha256=sha))
        events=law.direct_receipt_candidates('（2026）测01民初1号',doc)
        self.assertEqual(len(events),1)
        self.assertEqual(law.anchor_checked(events[0],{'d':doc})['date'],'2026-11-19')
        variant=copy.deepcopy(doc)
        variant['pages'][0]['text']=variant['pages'][0]['text'].replace('预交上述费用','预缴上述费用')
        payment,=law.direct_receipt_candidates('（2026）测01民初1号',variant)
        self.assertEqual(payment['action_label'],'预缴上述费用')
        self.assertEqual(law.anchor_checked(payment,{'d':variant})['date'],'2026-11-19')
        modified=copy.deepcopy(events[0]);modified['calculation_spec']['amount']=15
        with self.assertRaises(ValueError):law.anchor_checked(modified,{'d':doc})
        altered=copy.deepcopy(doc);altered['receipt_binding']['document_sha256']='wrong'
        self.assertFalse(law.direct_receipt_candidates('民初',altered))
        quoted=copy.deepcopy(doc);quoted['source_path']='被告答辩状.pdf'
        quoted['pages'][0]['text']='答辩状。原告曾引用以下原件：'+doc['pages'][0]['text']
        self.assertFalse(law.direct_receipt_candidates('民初',quoted))
        numbered=copy.deepcopy(doc);numbered['source_path']='举证通知书.pdf'
        numbered['pages'][0]['text']='某市人民法院\n举证通知书\n（2026）测01民初1号。收到本通知书次日起七日内预交案件受理费。'
        self.assertFalse(law.direct_receipt_candidates('民初',numbered))
        doc['pages'][0]['text']=doc['pages'][0]['text'].replace('收到本通知书','收到本院另行发出的缴费通知书')
        self.assertFalse(law.direct_receipt_candidates('民初',doc))
