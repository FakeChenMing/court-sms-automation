import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
import sms_model_input as model_input


class SmsModelInput(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = datetime.now(timezone.utc)
        self.case = '（2026）测0101民初100号'
        self.private = ['12345678901234567X', '1234 5678 9012 3456', '123456',
                        '13800001111', 'https://example.test/hear?token=test-only', '/Users/demo/private.pdf']
        self.text = (self.case + ' 开庭时间：2098年3月18日09时30分，金额12345.67元。身份号码' + self.private[0] +
                     '，银行账号：'+self.private[1]+'，验证码：'+self.private[2]+'，电话'+self.private[3]+'。'+self.private[4])
        self.doc = dict(id='private-id', source_sha256='private-sha',source_path=self.private[5],
                        received_metadata=[dict(source_rowid=55, original_received_at=self.now.isoformat(),
                                                received_time_source='messages_db.date')],
                        receipt_binding=dict(received_at='2098-03-11',binding_source=self.private[5]),
                        pages=[dict(page=1,text=self.text,side_note='do-not-send')])

    def test_consent_only_applies_to_future_documents_including_context(self):
        self.assertFalse(model_input.allowed(self.root,[self.doc]))
        cli=['x','--state-dir',str(self.root),'--enable-future']
        with patch.object(sys,'argv',cli):model_input.main()
        self.assertFalse(model_input.allowed(self.root,[self.doc]))
        path=self.root/model_input.CONSENT_FILE
        consent=json.loads(path.read_text());consent['received_after']=(self.now-timedelta(seconds=5)).isoformat();model_input.atomic(path,consent)
        with patch.object(sys,'argv',cli):model_input.main()
        self.assertTrue(model_input.allowed(self.root,[self.doc]))
        self.assertFalse(model_input.allowed(self.root,[self.doc,{'received_metadata':[]}]))
        with patch.object(sys,'argv',['x','--state-dir',str(self.root),'--disable']):model_input.main()
        self.assertFalse(model_input.allowed(self.root,[self.doc]))

    def test_wire_is_minimal_and_exact_quotes_can_be_restored_locally(self):
        payload=dict(case_number=self.case,documents=[self.doc],target_document_ids=['private-id'],existing_calendar=[
            dict(uid='private-uid',title=self.case+'开庭',location='第一法庭',start_utc='2098-03-18T01:30:00Z',notes='do-not-send')])
        wire,lookup=model_input.export_payload(payload)
        joined=json.dumps(wire,ensure_ascii=False)
        for item in [*self.private,self.case,'private-id','private-sha','private-uid','do-not-send','source_rowid']:
            self.assertNotIn(item,joined)
        self.assertIn('2098年3月18日09时30分',joined);self.assertIn('12345.67元',joined)
        restored=model_input.restore(wire,lookup)
        self.assertEqual(restored['documents'][0]['pages'][0]['text'],self.text)
        self.assertEqual(restored['existing_calendar'][0]['uid'],'private-uid')
        self.assertEqual(restored['case_number'],self.case)

    def test_new_target_omits_earlier_context_and_redelivery_does_not_renew_consent(self):
        import copy
        earlier=(self.now-timedelta(minutes=10)).isoformat()
        cutoff=(self.now-timedelta(minutes=5)).isoformat()
        model_input.atomic(self.root/model_input.CONSENT_FILE,dict(enabled=True,scope=model_input.SCOPE,
                           recipient=model_input.SERVICE,received_after=cutoff))
        old=copy.deepcopy(self.doc);old.update(id='earlier',context_only=True)
        old['received_metadata'][0]['original_received_at']=earlier
        old['received_metadata'].extend(self.doc['received_metadata'])
        new_scope=copy.deepcopy(self.doc);new_scope.update(id='new-context',context_only=True)
        docs=[old,self.doc,new_scope]
        self.assertEqual([d['id'] for d in model_input.permitted_documents(self.root,docs,['private-id'])],
                         ['private-id','new-context'])
        with self.assertRaisesRegex(ValueError,'CONSENT_REQUIRED'):
            model_input.permitted_documents(self.root,docs,['earlier'])

    def test_ocr_separators_and_access_codes_preserve_following_deadlines_and_amounts(self):
        private_values=['３３０１０１\n１９８９１２３１　１２３Ｘ','６２２６　１００１\n２３４５　６７８９',
                        'A1B23','C3D45','F7G89','H100S','https：／／example.test/session?key=abc',
                        'case.court.gov.cn/t/synthetic']
        notes=('身份证号码：'+private_values[0]+'。银行账号：'+private_values[1]+'\n2098年3月18日开庭，金额12345.67元。'
               +'查询码：'+private_values[2]+'；签收码：'+private_values[3]+'；访问码：'+private_values[4]
               +'；登录口令：'+private_values[5]+'。'+private_values[6]+'，开庭09时30分。'+private_values[7]+'。')
        self.doc['pages'][0]['text']=notes
        wire,mapping=model_input.export_payload(dict(case_number=self.case,documents=[self.doc],
                      target_document_ids=[self.doc['id']],existing_calendar=[]))
        text=wire['documents'][0]['pages'][0]['text']
        for value in private_values:
            self.assertNotIn(value,text)
        for fragment in ('３３０１０１','１９８９１２３１','６２２６','２３４５','６７８９'):
            self.assertNotIn(fragment,text)
        for required in ('2098年3月18日开庭','金额12345.67元','开庭09时30分'):
            self.assertIn(required,text)
        self.assertEqual(model_input.restore(text,mapping),notes)
