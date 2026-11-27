import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from sms_calendar_plan import receipt_materials


class FeeTicketReceipts(unittest.TestCase):
    def classify(self, text):
        response = {'documents': [{'id': 'fee', 'receipt_class': 'none'}]}
        document = {'id': 'fee', 'pages': [{'page': 1, 'text': text}]}
        return receipt_materials(response, [document])

    def test_court_ticket_with_historical_issue_date_generates_only_receipt(self):
        text = '示例省人民法院票据（电子)\n开票日期 2023-01-01\n交款人 甲\n金额合计 23.00'
        result, = self.classify(text)
        self.assertEqual(result['source_quote'], text.splitlines()[0])
        self.assertFalse(result['deadline_related'])

    def test_mention_of_another_ticket_is_not_a_receipt(self):
        self.assertEqual(self.classify('缴费须知\n说明：请下载示例省人民法院票据（电子）\n金额见原票'), [])
