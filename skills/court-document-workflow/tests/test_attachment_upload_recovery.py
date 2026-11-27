import copy
import hashlib
import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import attachment_upload_recovery as upload


class FutureAttachmentRecovery(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        source=self.root/'one.pdf';source.write_bytes(b'%PDF-test only');self.sha=hashlib.sha256(source.read_bytes()).hexdigest()
        self.uid='future-calendar-uid';self.key='future-event';self.old='attachment-before'
        self.note='法院材料事项ID：'+self.key
        self.proof=dict(source_path=str(source),sha256=self.sha)
        self.event=dict(event_key=self.key,sms_calendar_policy=True,attachment_manifest=[self.proof],notes=self.note)
        self.target=dict(attachment_uuid=self.old,file_name='one.pdf',sha256=self.sha,remote_available=False)
        self.peer=dict(attachment_uuid='human-attachment',file_name='manual.pdf',sha256='8'*64,remote_available=True)
        self.snap=dict(metadata='protected-human-fields-and-alarms',inventory=upload.inventory([self.target,self.peer]))
        self.native_alarms=[dict(type=5,absolute_timestamp=None,relative_minutes=-10080)]
        self.start=10000.;self.grant=9000.
        self.created=datetime.fromtimestamp(self.start,timezone.utc).isoformat()
        self.receipt=dict(uid=self.uid,notes=self.note,verified=True,metadata_verified=True,workflow_created_at=self.created,workflow_attachment_writer=upload.BUNDLE_ID,
             title='synthetic',all_day=False,location='test',start_utc='2027-01-01T00:00:00Z',end_utc='2027-01-01T01:00:00Z',
             attachment_sync_scope='icloud',attachment_inventory=[self.target,self.peer],new_workflow_attachments=[self.target])
        self.path=self.root/'ledger.json';upload.atomic(self.root/upload.CONSENT,dict(policy=upload.POLICY,enabled=True,created_after=self.grant))
        self.data={'events':{self.key:self.receipt},'documents':{'doc':{'decision':{'events':[self.event]}}}}
        @contextmanager
        def transaction():
            state=json.loads(self.path.read_text());yield state;upload.atomic(self.path,state)
        self.ledger=SimpleNamespace(STATE_DIR=self.root,LEDGER=self.path,CALENDAR_NAME='Test',transaction=transaction,
              digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest(),receipt_snapshot=lambda r:{k:r[k] for k in ('uid','location','all_day','notes','title')})
        upload.record_creation(self.data,self.event,self.receipt,self.root);upload.atomic(self.path,self.data)
        self.mode='save';self.writes=0
        def shell(ledger,mode,plan):
            if mode=='review-inspect':return {'attachment_inventory':copy.deepcopy(self.snap['inventory']),'alarms':self.native_alarms}
            self.assertEqual(mode,'repair-local-upload');self.assertEqual(plan['expected_alarms'],self.native_alarms)
            self.assertEqual(plan['expected_attachment_inventory'],self.snap['inventory']);self.assertEqual(plan['attachment_paths'],[self.proof['source_path']]);self.assertEqual(len(plan['repair_attachments']),1)
            self.assertEqual(self.entry()['status'],'reserved');self.writes+=1
            if self.mode=='crash_before_write':raise SystemExit()
            if self.mode=='unknown':raise TimeoutError()
            row=next(r for r in self.snap['inventory'] if r['sha256']==self.sha);row['attachment_uuid']='replacement'
            self.snap['inventory']=upload.inventory(self.snap['inventory'])
            if self.mode=='lost_receipt':raise TimeoutError()
            return {'repair_saved':True,'metadata_preserved':True}
        self.addCleanup(patch.stopall)
        patch.object(upload,'helper',side_effect=shell).start()
        patch.object(upload,'snapshot',side_effect=lambda *_:copy.deepcopy(self.snap)).start()

    def entry(self):return json.loads(self.path.read_text()).get('sms_upload_recovery',{}).get(self.uid,{}).get(self.sha,{})
    def run_at(self,t):return upload.advance(self.ledger,self.key,t)

    def test_two_observations_and_lost_response_reconcile_without_second_write(self):
        self.mode='lost_receipt';self.run_at(self.start);self.run_at(self.start+1799)
        self.assertEqual(self.writes,0);self.run_at(self.start+1800)
        self.assertEqual(self.writes,1);self.assertEqual(self.entry()['status'],'replaced_pending')
        self.run_at(self.start+1900);self.assertEqual(self.writes,1)
        next(r for r in self.snap['inventory'] if r['sha256']==self.sha)['remote_available']=True
        self.run_at(self.start+2000);self.assertEqual(self.entry()['status'],'uploaded_verified');self.assertEqual(self.writes,1)

    def test_restart_after_reservation_and_timeout_never_resubmits(self):
        self.mode='crash_before_write';self.run_at(self.start)
        with self.assertRaises(SystemExit):self.run_at(self.start+1801)
        self.assertEqual(self.entry()['status'],'reserved');self.mode='save';self.run_at(self.start+2000)
        self.assertEqual(self.entry()['status'],'attempt_unconfirmed');self.assertEqual(self.writes,1)
        self.run_at(self.start+3000);self.assertEqual(self.writes,1)

    def test_manual_existing_historical_or_unproven_addition_cannot_acquire_ownership(self):
        for change in ({'existing_uid':'manual'},{'metadata_only':True},{'manual_receipt_origin':True},{'sms_calendar_policy':False}):
            data={};upload.record_creation(data,{**self.event,**change},self.receipt,self.root);self.assertFalse(data)
        for change in ({'workflow_attachment_writer':'legacy'}, {'workflow_created_at':'1970-01-01T00:00:01+00:00'},{'new_workflow_attachments':[]},
                {'new_workflow_attachments':[{**self.target,'attachment_uuid':'changed'}]},{'attachment_sync_scope':'local'}):
            data={};upload.record_creation(data,self.event,{**self.receipt,**change},self.root);self.assertFalse(data)
        upload.atomic(self.root/upload.CONSENT,dict(enabled=False));self.run_at(self.start);self.run_at(self.start+9000)
        self.assertEqual(self.writes,0);self.assertFalse(self.entry())

    def test_manual_or_attachment_change_resets_window_and_hash_change_blocks_mutation(self):
        self.run_at(self.start);self.snap['metadata']='changed';self.run_at(self.start+1810);self.assertEqual(self.writes,0)
        self.assertEqual(self.entry()['first_pending_at'],self.start+1810)
        Path(self.proof['source_path']).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'原PDF'):self.run_at(self.start+4000)
        self.assertEqual(self.writes,0)

    def test_other_attachment_or_alarm_change_cannot_pass_reconciliation(self):
        self.run_at(self.start);self.run_at(self.start+1800)
        peer=next(r for r in self.snap['inventory'] if r['attachment_uuid']=='human-attachment');peer['file_name']='renamed'
        self.run_at(self.start+2000);self.assertEqual(self.entry()['status'],'protection_check_failed')
        self.assertEqual(self.writes,1)

    def test_only_separately_verified_binary_can_issue_ownership_receipt_or_receive_repair(self):
        import importlib.util
        import subprocess
        runtime=Path(__file__).resolve().parents[1]/'scripts/runtime/court_document_review.py'
        spec=importlib.util.spec_from_file_location('attachment_future_ledger_fixture',runtime)
        ledger=importlib.util.module_from_spec(spec);spec.loader.exec_module(ledger)
        legacy=self.root/'CourtEventAttachment.app/Contents/MacOS/court_event_attachment'
        new=self.root/'CourtSMSFutureAttachments.app/Contents/MacOS/court_event_attachment'
        for exe in (legacy,new):exe.parent.mkdir(parents=True);exe.write_text(exe.parents[2].name)
        ledger.ATTACHMENT_HELPER=legacy;ledger.STATE_DIR=self.root
        plan=self.root/'request.json';plan.write_text(json.dumps({'uid':self.uid,'event_key':self.key,'attachment_manifest':[self.proof]}))
        calls=[]
        def launch(cmd,**kwargs):
            calls.append(cmd[cmd.index('--args')-1]);out=Path(cmd[cmd.index('--stdout')+1]);out.write_text(json.dumps(dict(
                uid=self.uid,event_key=self.key,extras_verified=True,metadata_preserved=True,repair_saved=True,
                attachments=[{**self.proof,'content_verified':True}])))
            return subprocess.CompletedProcess(cmd,0,'','')
        with patch('subprocess.run',side_effect=launch):
            r=ledger.run_attachment_helper('review-sync',plan,force_native=True,use_future=True)
            self.assertNotIn('workflow_attachment_writer',json.loads(r.stdout));self.assertEqual(calls[-1],str(legacy.parents[2]))
            with self.assertRaises(RuntimeError):ledger.run_attachment_helper('repair-local-upload',plan,force_native=True,use_future=True)
            import plistlib
            (new.parents[1]/'Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier':upload.BUNDLE_ID,'CFBundleExecutable':new.name}))
            mark=dict(executable_path=str(new),bundle_id=upload.BUNDLE_ID,ready=True,verified_at=datetime.now(timezone.utc).isoformat(),
                      executable_sha256=hashlib.sha256(new.read_bytes()).hexdigest())
            upload.atomic(self.root/'attachment_future_helper.json',mark)
            r=ledger.run_attachment_helper('review-sync',plan,force_native=True,use_future=True)
            self.assertEqual(Path(calls[-1]).resolve(),new.parents[2].resolve());self.assertEqual(json.loads(r.stdout)['workflow_attachment_writer'],upload.BUNDLE_ID)
            ledger.ATTACHMENT_HELPER=self.root/'uninstalled.app/Contents/MacOS/court_event_attachment'
            ordinary=ledger.run_attachment_helper('review-inspect',plan,force_native=True)
            self.assertEqual(Path(calls[-1]).resolve(),new.parents[2].resolve())
            self.assertNotIn('workflow_attachment_writer',json.loads(ordinary.stdout))
            r=ledger.run_attachment_helper('repair-local-upload',plan,force_native=True,use_future=True)
            self.assertTrue(json.loads(r.stdout)['repair_saved']);new.write_text('updated executable')
            with self.assertRaises(RuntimeError):ledger.run_attachment_helper('repair-local-upload',plan,force_native=True,use_future=True)
