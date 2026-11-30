import copy
import hashlib
import json
import sys
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import sms_model_guard as guard


class SMSRecovery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = datetime.now(timezone.utc)
        guard.initialize(self.root, [], 4, self.now-timedelta(minutes=3))
        self.doc = dict(id='a', sha256='abc', paths=['a.pdf'], case_number='test',
                        workflow_origin='court_sms', review_status='pending', ocr_status='pending',
                        deliveries=[dict(source_rowid=5,original_received_at=self.now.isoformat(),
                                         received_time_source='messages_db.date')])
        self.info = dict(id='a',source_sha256='abc',pages=[
            dict(page=1, text='2027年1月3日15时',engine='test',source_sha256='abc')])
        self.run = self.root / 'workflow_runs' / 'attempt'
        self.run.mkdir(parents=True)
        self.state = self.root/'sms_model_admission.json'

    def write(self,name,data):
        (self.run/name).write_text(json.dumps(data))

    def test_terminal_and_legacy_admission_remain_held(self):
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),['a'])
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),[])
        self.write('error.json', {'message':'推理进程退出，远端状态未知'})
        guard.finish(self.root,[self.doc],['a'],[],run_dir=self.run)
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),[])
        with self.assertRaisesRegex(ValueError,'恢复方式'):
            guard.request_recovery(self.root,self.doc,'model')
        data=guard.read_json(self.state)
        data['claims'][guard.identity(self.doc)]={'status':'held','claimed_at':self.now.isoformat()}
        guard.atomic(self.state,data)
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),[])
        altered=copy.deepcopy(self.doc)
        altered['deliveries'][0]['source_rowid']=4
        with self.assertRaisesRegex(ValueError,'切换'):
            guard.request_recovery(self.root,altered,'ocr')

    def test_cached_reply_resume_validates_every_page_and_model_route(self):
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),['a'])
        self.write('input.json',dict(documents=[self.info],target_document_ids=['a']))
        response={'type':'message','content':[{'type':'text','text':'{}'}]}
        trace=[dict(service='codex-cli',model='gpt-6.1-sol',reasoning_effort='max')]
        self.write('model-step-0.json',response)
        self.write('model-runtime.json',trace)
        self.write('error.json',{'message':'原句冲突不符'})
        guard.finish(self.root,[self.doc],['a'],[],run_dir=self.run)
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),[])
        guard.request_recovery(self.root,self.doc,'saved_response')
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),['a'])
        self.assertEqual(guard.saved_response(self.root,[self.info],['a']),(response,trace))
        changed=copy.deepcopy(self.info)
        changed['pages'][0]['text']='different'
        with self.assertRaisesRegex(ValueError,'变化'):
            guard.saved_response(self.root,[changed],['a'])
        self.write('model-runtime.json',[dict(service='other')])
        with self.assertRaisesRegex(ValueError,'路由'):
            guard.saved_response(self.root,[self.info],['a'])

    def test_each_mixed_batch_failure_is_named_and_classified(self):
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),['a'])
        self.write('ocr-unavailable.json',[dict(id='a',reason='SMS_LOCAL_OCR_UNCLEAR_OR_UNTRUSTED page=2')])
        guard.finish(self.root,[self.doc],['a'],[],run_dir=self.run)
        rows,health=guard.report_status(self.root,{'documents':{'a':self.doc}},[])
        self.assertEqual(health['claims'],{'held':1})
        self.assertEqual(rows[0]['sms_stage'],'OCR')
        self.assertIn('page=2',rows[0]['issues'][0])
        with self.assertRaisesRegex(ValueError,'恢复方式'):
            guard.request_recovery(self.root,self.doc,'model')
        guard.request_recovery(self.root,self.doc,'ocr')
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),['a'])

    def test_rejected_model_requests_respect_provider_cooldown_and_resume_after_outage(self):
        provider_retry=self.now+timedelta(hours=1)
        health=self.root/'sms_model_health';health.mkdir()
        guard.atomic(health/'model_ladder_health.json',{'providers':{'codex-cli':dict(
            model='gpt-6.1-sol',retry_at=provider_retry.isoformat())}})
        for index,code in enumerate(('MODEL_GPT_RATE_LIMIT','MODEL_GPT_AUTH','MODEL_GPT_CONFIG','MODEL_GPT_QUOTA')):
            self.write('error.json',dict(message='全部可用审查服务失败，保留待处理：codex-cli:'+code))
            self.assertEqual(guard.claim(self.root,[self.doc],['a']),['a'])
            guard.finish(self.root,[self.doc],['a'],[],run_dir=self.run)
            state=guard.read_json(self.state)
            record=state['claims'][guard.identity(self.doc)]
            self.assertEqual(record['attempts'],index+1)
            self.assertEqual(record['status'],'retry')
            self.assertGreaterEqual(datetime.fromisoformat(record['retry_at']),provider_retry)
            self.assertEqual(guard.claim(self.root,[self.doc],['a']),[])
            record['retry_at']=self.now.isoformat();guard.atomic(self.state,state)
        for unknown in ('MODEL_GPT_TIMEOUT','MODEL_GPT_BAD_RESPONSE','MODEL_GPT_TRANSPORT'):
            self.write('error.json',dict(message='全部可用审查服务失败，保留待处理：codex-cli:'+unknown))
            self.assertEqual(guard.failure_detail(self.root,self.doc,{},self.run)[0],'unknown_acceptance')
        # Unknown remote acceptance without saved reply stays held (never re-sends full text blindly).
        state=guard.read_json(self.state);state['claims'].clear();guard.atomic(self.state,state)
        self.write('error.json',dict(message='全部可用审查服务失败，保留待处理：codex-cli:MODEL_GPT_TIMEOUT'))
        self.assertEqual(guard.claim(self.root,[self.doc],['a']),['a'])
        guard.finish(self.root,[self.doc],['a'],[],run_dir=self.run)
        self.assertEqual(guard.read_json(self.state)['claims'][guard.identity(self.doc)]['status'],'held')
        self.write('error.json',dict(message='SMS_MODEL_CONSENT_REQUIRED：未获授权'))
        self.assertEqual(guard.failure_detail(self.root,self.doc,{},self.run)[0],'consent')

    def test_transient_ocr_failures_stop_after_bounded_attempts(self):
        self.write('ocr-unavailable.json',[dict(id='a',reason='本地 PaddleOCR 执行失败')])
        for index in range(6):
            self.assertEqual(guard.claim(self.root,[self.doc],['a']),['a'])
            guard.finish(self.root,[self.doc],['a'],[],run_dir=self.run)
            state=guard.read_json(self.state);record=state['claims'][guard.identity(self.doc)]
            self.assertEqual(record['status'],'retry' if index<5 else 'held')
            if index<5:
                record['retry_at']=self.now.isoformat();guard.atomic(self.state,state)

    def test_explicit_fresh_evidence_is_scoped_to_the_target(self):
        with patch.object(guard,'evidence_pages',return_value={'context_only':True}):
            guard.claim(self.root,[self.doc],['a'])
            self.write('input.json',{'documents':[self.info]})
            self.doc.update(review_status='attention',decision={'unresolved':['缺送达回证']})
            guard.finish(self.root,[self.doc],['a'],['a'],run_dir=self.run)
            support={**self.doc,'id':'b','sha256':'bsha'}
            with self.assertRaisesRegex(ValueError,'同案'):
                guard.request_recovery(self.root,self.doc,'evidence',True,{**support,'case_number':'other'})
            guard.request_recovery(self.root,self.doc,'evidence',True,support)
            self.assertEqual(guard.claim(self.root,[self.doc,support],['a']),['a'])
            self.assertTrue(guard.support_for(self.root,self.doc,{'documents':{'b':support}})['context_only'])
            state=guard.read_json(self.state)
            self.assertNotIn(guard.identity(support),state['claims'])
            guard.finish(self.root,[self.doc],['a'],['a'],run_dir=self.run)
            with self.assertRaisesRegex(ValueError,'已经用于'):
                guard.request_recovery(self.root,self.doc,'evidence',True,support)

    def test_health_differentiates_missing_ambiguous_and_matching_calendar_slots(self):
        dbpath=self.root/'cal.sqlite'
        db=sqlite3.connect(dbpath)
        db.executescript('CREATE TABLE Calendar(title);'
                         'CREATE TABLE CalendarItem(UUID,summary,description,calendar_id,start_date);'
                         'CREATE TABLE OccurrenceCache(event_id,calendar_id,occurrence_start_date);')
        db.execute('INSERT INTO Calendar VALUES (?)',('test',))
        starts=[self.now+timedelta(days=i) for i in range(1,4)]
        for i in [1,2]:
            db.execute('INSERT INTO CalendarItem VALUES (?,?,?,?,?)',
                       (str(i),'人工' if i==1 else 'test 鉴定质证','',1,starts[i].timestamp()-978307200))
        db.commit();db.close()
        row={'document_id':'a','case_number':'test','proposed_events':[
            {'action_label':'鉴定质证','start':s.isoformat()} for s in starts]}
        alerts=guard.check_upcoming_calendar([row],dbpath,'test')
        self.assertEqual([e['calendar_lookup'] for e in alerts],['missing','same_time_needs_identity'])
        self.assertEqual(row['proposed_events'][-1]['matched_uid'],'2')

if __name__=='__main__':
    unittest.main()
