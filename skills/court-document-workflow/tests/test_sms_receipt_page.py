import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

scripts = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(scripts))
import sms_receipt_page as page
import sms_local_policy as policy


class ReceiptPageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.source = self.state / '材料.pdf'
        self.source.write_bytes(b'source PDF')
        sha = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.doc = dict(id='d1', sha256=sha, paths=[str(self.source)],
                        case_number='（2026）测01民初1号', workflow_origin='court_sms')
        self.cache = self.state / 'document_ocr' / sha
        self.cache.mkdir(parents=True)
        self.row = dict(page=1, source_sha256=sha, engine=policy.PADDLE_ENGINE)

    def write(self, name, **fields):
        (self.cache / name).write_text(json.dumps(dict(self.row, **fields)))

    def test_incomplete_page_only_proves_receipt(self):
        self.write(page.PARTIAL_HEADING, ocr_anomaly=True, heading_lines=[
            ['某法院', .98], ['交纳诉讼费用通知书', .99], ['数字不清', .4]])
        binding = dict(received_at='2098-01-15T10:00:00+08:00',
                       binding_source=str(self.state / '.delivery_manifest.json'))
        with patch('receipt_binding.attach_binding', return_value=binding):
            result = page.partial_receipt(self.doc, self.state, {})
        member = result['receipt_documents'][0]
        self.assertEqual(member['review_basis'], 'sms_receipt_page')
        self.assertEqual(result['event_kind'], 'receipt')
        self.assertEqual(result['due_dates'], [])
        self.assertTrue(member['deadline_related'])
        self.assertNotIn('review_status', self.doc)
        page.validate_member(member, self.doc, self.state)
        self.source.write_bytes(b'replaced PDF')
        with self.assertRaises(ValueError):
            page.validate_member(member, self.doc, self.state)

    def test_body_reference_low_score_and_appointment_are_excluded(self):
        for rows in [[['答辩状', .72]], [['申请人提过答辩状', .99]], [['传票', .99]]]:
            self.write(page.PARTIAL_HEADING, ocr_anomaly=True, heading_lines=rows)
            self.assertIsNone(page.partial_receipt(self.doc, self.state, {}))

    def test_valid_header_needs_receipt_evidence(self):
        self.write(page.FIRST_PAGE, engine=policy.NATIVE_ENGINE, ocr_anomaly=False,
                   text='某人民法院\n受理案件通知书\n立案通知书')
        self.assertIsNone(page.partial_receipt(self.doc, self.state, {}))

    def test_native_pdf_is_one_local_source_and_can_be_reused(self):
        with policy.fitz.open() as pdf:
            pdf.new_page().insert_text((40, 65), 'An unambiguous original text layer.')
            native = self.state / 'text.pdf'
            pdf.save(native)
        doc = dict(sha256=hashlib.sha256(native.read_bytes()).hexdigest(), paths=[str(native)])
        with patch.object(policy, 'recognize_page', side_effect=AssertionError('unexpected additional OCR')):
            first = policy.prepare(doc, self.state)
            next_read = policy.prepare(doc, self.state, allow_new=False)
        self.assertEqual(first['pages'][0]['engine'], policy.NATIVE_ENGINE)
        self.assertEqual(first['sms_local_evidence'], next_read['sms_local_evidence'])
