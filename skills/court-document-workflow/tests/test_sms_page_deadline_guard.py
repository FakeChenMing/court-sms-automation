import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from sms_model_guard import recorded_upcoming,report_status
from sms_page_deadline import guard_previous_deadline


class ManualDeadlineTest(unittest.TestCase):
    def setUp(self):
        self.case='（2026）测01民初1号'
        self.key=self.case+'|诉讼费缴纳|预交案件受理费'
        self.row=dict(uid='u',notes='收件、期限及办理记录',title=self.case+'｜缴费截止',all_day=True)
        self.rec=dict(self.row,verified=True,extras_verified=True,metadata_verified=True)
        self.event=dict(case_number=self.case,event_key=self.key,event_kind='deadline',owner_doc='d',
                        start='2026-12-03T00:00:00+08:00',subject='预交案件受理费',due_date='2026-12-03',
                        all_day=True,parties_status='verified')
        self.doc=dict(id='d',case_number=self.case,sha256='sha',paths=['原件.pdf'],
                      manual_deadline_reviews={self.key:dict(event=self.event,uid='u',source_sha256='sha')})

    def test_missing_or_replaced_manual_uid_stays_untouched(self):
        guard_previous_deadline(self.doc,self.key,self.row,self.rec)
        for changed in ({},dict(self.row,uid='v'),dict(self.row,notes='经办人新记录')):
            with self.assertRaises(ValueError):guard_previous_deadline(self.doc,self.key,changed,self.rec)

    def test_manual_event_without_a_verified_snapshot_stays_untouched(self):
        row=dict(self.row,notes='已缴清，详见回执')
        with self.assertRaisesRegex(ValueError,'核验回执'):
            guard_previous_deadline(self.doc,self.key,row,{})

    def test_health_accepts_one_bound_manual_deadline_and_rejects_different_source(self):
        data=dict(documents={'d':self.doc},events={self.key:self.rec},
                  sms_page_deadlines={'d':dict(decision=dict(events=[self.event]),review_status='complete')})
        pending=[dict(document_id='d',case_number=self.case,source='原件.pdf',issues=['第2页未读'])]
        with TemporaryDirectory() as state:
            rows,_=report_status(state,data,pending)
        self.assertEqual(len(rows[0]['registered_deadlines']),1)
        self.assertEqual(rows[0]['registered_deadlines'][0]['parties_status'],'verified')
        saved=recorded_upcoming(data)[0]['proposed_events']
        self.assertEqual([(e['source'],e['recorded_uid']) for e in saved],[('manual_deadline_review','u')])
        self.doc['manual_deadline_reviews'][self.key]['source_sha256']='different'
        self.assertEqual(recorded_upcoming(data)[0]['proposed_events'][0]['source'],'verified_first_page')
