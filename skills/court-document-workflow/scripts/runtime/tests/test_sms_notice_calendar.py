import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sms_notice_calendar as notice

CASE='（2026）测0101民终77号'
DATE=dt.datetime(2026,5,15,10,0,tzinfo=notice.TZ)
B='如对鉴定结果有异议，请在2026-06-02前提交异议'
SOURCE='【测试人民法院】您'+CASE+'案件的委托鉴定已出具鉴定结果，请及时查看。'+B+'。请登录：https://example.invalid/?token=fake。'
SIGN='【测试人民法院】您参与的案件'+CASE+'有一份文书需要签字确认，请查阅。'

class Tests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        (self.root/'sms_model_admission.json').write_text('{"version":1,"effective_at_utc":"2026-05-10T00:00:00+00:00"}')
        self.db=self.root/'chat.db'
        with sqlite3.connect(self.db) as c:c.execute('create table message(text,attributedBody,date,is_from_me)')
        self.jobs={};self.live={}
        parties=patch.object(notice,'verified_parties',return_value=('测试双方',''));parties.start();self.addCleanup(parties.stop)

    def add(self,rowid,text,day=DATE,status='manual'):
        raw=int((day-notice.EPOCH).total_seconds()*1e9)
        with sqlite3.connect(self.db) as c:c.execute('insert into message(rowid,text,date,is_from_me) values(?,?,?,0)',(rowid,text,raw))
        self.jobs[str(rowid)]=dict(status=status,message=dict(rowid=rowid,text=text,date=raw))

    def apply(self,root,p,verify=False):
        key=p['event_key'];uid=hashlib.sha256(key.encode()).hexdigest()
        if verify and key not in self.live:raise ValueError('missing')
        self.live[key]=uid
        return {'uid':uid,'event_key':key,'verified':True,'match_count':1}

    def runqueue(self,apply=None,**o):
        return notice.reconcile(self.root,self.jobs,self.db,lambda t,b:t,lambda t:True,lambda t:CASE,
                                lambda t:'可下载' in t,write_calendar=apply or self.apply,**o)

    def test_real_dates_and_idempotence(self):
        self.add(1,SIGN);self.add(2,SOURCE);self.add(3,SIGN,DATE-dt.timedelta(days=8));self.add(4,'可下载：'+CASE+'在此查收',status='done')
        a=self.runqueue();self.assertEqual(a['errors'],[]);self.assertEqual(len(a['plans']),3)
        self.assertEqual(len(self.live),2);self.assertNotIn('3',notice.load(self.root)['messages'])
        self.assertEqual(a['plans'][-1]['source_line'].split('）。')[-1],B+'。')
        self.assertNotIn('https://',str(notice.load(self.root)))
        uids=dict(self.live);self.runqueue(force=True);self.runqueue(verify=True)
        self.assertEqual(uids,self.live)

    def test_doc_fallback_after_download_failure(self):
        self.add(1,'可下载：'+CASE+'在此查收',status='pending')
        self.assertEqual(self.runqueue()['plans'],[])
        self.jobs['1']['status']='retry';self.assertEqual(len(self.runqueue()['plans']),1)
        self.jobs['1']['status']='done';self.assertEqual(len(self.runqueue(verify=True)['plans']),1)

    def test_durable_before_failure_independent_retry(self):
        self.add(1,SOURCE)
        def failing(root,p,v):
            self.assertEqual(len(notice.load(root)['messages']['1']['plans']),2)
            if p['kind']=='receipt':raise RuntimeError('calendar busy')
            return self.apply(root,p,v)
        self.assertEqual(len(self.runqueue(failing)['errors']),1)
        self.assertEqual(len(self.live),1)
        self.assertEqual(self.runqueue(force=True)['errors'],[])
        self.assertEqual(len(self.live),2)

    def test_exact_source_required(self):
        self.add(1,SOURCE);self.jobs['1']['message']['text']=SIGN
        self.assertEqual(len(self.runqueue()['errors']),1);self.assertFalse(self.live)
        self.assertIsNone(notice.source_case(CASE+'、（2025）测0202民初88号',CASE))

    def test_uninterpreted_explicit_date_retains_visible_diagnostic(self):
        self.add(1,'【测试法院】'+CASE+'法院通知，时间暂定为2026年6月2日。')
        self.runqueue()
        snapshot=notice.health(self.root)
        self.assertEqual(snapshot['status'],'attention')
        self.assertEqual(snapshot['issues'][0]['source_rowid'],1)
        self.assertIn('暂定',snapshot['issues'][0]['source_issue'])

    def test_relative_deadline_receipt_only(self):
        nodes,err=notice.classify('法院通知：请收到后七日内提交材料。',CASE,DATE,True)
        self.assertEqual([n['kind'] for n in nodes],['receipt']);self.assertFalse(err)

    def test_physical_deadline_matches_posted_sms_once(self):
        nodes,_=notice.classify(SOURCE,CASE,DATE)
        plan=notice.plan_node(CASE,1,DATE.isoformat(),notice.digest(SOURCE),nodes[1],('',''))
        key=plan['event_key']
        row={'uid':'uid','title':plan['title'],'start_utc':'2026-06-01T16:00:00Z','notes':'\n'.join([notice.SMS_MARK+key,notice.SOURCE+B,notice.KIND_MARK+'boundary｜提交异议',notice.TITLE_MARK+plan['title']])}
        e={'case_number':CASE,'start':plan['start'],'event_kind':'deadline','action_label':'提交异议','source_quote':B}
        self.assertIs(notice.match_document_event(e,[row]),row)
        self.assertEqual(notice.generated_title(row),plan['title'])
        self.assertEqual(notice.generated_title({**row,'title':'人工编辑'}),'')
        with self.assertRaises(ValueError):notice.match_document_event(e,[row,row])
