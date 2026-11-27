"""Exercise the worker and native-transport boundary without changing any actual calendar."""
import asyncio
import copy
import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

scripts=Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0,str(scripts))
import workflow_worker as worker
import test_calendar_review_io as fixtures


class CalendarItems(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.CalendarIOTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.ledger=fixtures.m
        self.scope=patch.multiple(worker,STATE=self.fixture.root,ledger=self.ledger)
        self.scope.start()
        self.addCleanup(self.scope.stop)

    def test_conflicting_installment_does_not_block_two_others_or_create_duplicates(self):
        f=self.fixture
        events=[]
        for num in (1,2,3):
            event=f.event()
            event.update(event_key=f.key+str(num),notes='原告：甲\n法院材料事项ID：'+f.key+str(num))
            events.append(event)
        decision=f.decision()
        decision['events']=events
        self.ledger.record_review(f.docid,decision)
        state=f.state()
        state['documents'][f.docid]['partial_receipts']={events[0]['event_key']:{'uid':'prior','metadata_verified':True,'notes':'人工备注'}}
        self.ledger.atomic(self.ledger.LEDGER,state)
        written=[]
        native=f.fake_process()
        def transport(args,**kwargs):
            result=native(args,**kwargs)
            if args[0]=='/usr/bin/osascript':
                row=json.loads(Path(args[-1]).read_text())
                key,receipt=next(iter(row.items()))
                receipt['uid']='unique-'+key
                Path(args[-1]).write_text(json.dumps(row))
                written.append(key)
            return result
        with patch('subprocess.run',side_effect=transport):
            for _ in range(2):
                with self.assertRaisesRegex(AssertionError,'中断回执'):
                    self.ledger.apply_calendar(f.docid)
        state=f.state()
        self.assertEqual(written,[e['event_key'] for e in events[1:]])
        self.assertEqual(len({e['uid'] for e in state['events'].values()}),2)
        self.assertEqual(set(state['documents'][f.docid]['calendar_recovery_errors']),{events[0]['event_key']})
        self.assertEqual(state['documents'][f.docid]['partial_receipts'][events[0]['event_key']]['notes'],'人工备注')

    def test_ready_recovery_targets_only_own_receipt_and_still_runs_deadlines(self):
        f=self.fixture
        event=f.event()
        decision=f.decision(event)
        decision['receipt_group_keys']=[f.receipt_key]
        self.ledger.record_review(f.docid,decision)
        state=f.state()
        state['receipt_groups']={'old':{'case_number':f.case,'receipt_review_status':'ready'}}
        self.ledger.atomic(self.ledger.LEDGER,state)
        with patch.object(self.ledger,'apply_receipt_group_calendar',side_effect=ValueError('旧标题不符')) as groups, \
             patch.object(self.ledger,'apply_calendar') as deadlines,patch.object(worker,'model',side_effect=AssertionError):
            result=asyncio.run(worker._process_case_unclaimed(f.case,[state['documents'][f.docid]],[f.docid],False))
        groups.assert_called_once_with(f.receipt_key)
        deadlines.assert_called_once_with(f.docid)
        self.assertTrue((result/'calendar-pending.json').is_file())
        self.assertEqual(f.state()['documents'][f.docid]['review_status'],'ready')

    def test_full_decision_and_receipt_plan_survive_or_rollback_together(self):
        f=self.fixture
        decision=f.decision()
        group=f.receipt_decision()
        for fail in (True,False):
            try:
                with self.ledger.calendar_plan_transaction():
                    self.ledger.record_review(f.docid,decision)
                    self.ledger.record_receipt_group_review(f.receipt_key,group)
                    # A reader cannot observe a half-saved plan between either call.
                    self.assertNotIn('decision',f.state()['documents'][f.docid])
                    if fail:raise ValueError('interrupted before commit')
            except ValueError:
                self.assertTrue(fail)
        self.assertIn('decision',f.state()['documents'][f.docid])
        self.assertIn(f.receipt_key,f.state()['receipt_groups'])

    def test_rejects_date_clause_under_incorrect_physical_page(self):
        from document_ocr import fitz
        fixture=self.fixture.root/'native.pdf'
        with fitz.open() as pdf:
            pdf.new_page().insert_text((55,72),'general facts')
            pdf.new_page().insert_text((55,72),'2098-02-01 pay 23')
            pdf.save(fixture)
        doc={'ocr':{'page_count':2},'paths':[str(fixture)],'sha256':hashlib.sha256(fixture.read_bytes()).hexdigest()}
        event={'basis_type':'document_explicit','source_quote':'2098-02-01 pay 23','source_page':1}
        with self.assertRaisesRegex(ValueError,'物理第2页'):
            self.ledger.verify_physical_date_page(event,doc)
        event['source_page']=2
        self.ledger.verify_physical_date_page(event,doc)

if __name__=='__main__':unittest.main()
