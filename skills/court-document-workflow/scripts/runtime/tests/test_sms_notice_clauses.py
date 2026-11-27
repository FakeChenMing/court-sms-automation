from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from datetime import datetime
import unittest

from sms_notice_calendar import classify, plan_node, TZ

CASE = '（2098）测0101民初77号'
RECEIVED = datetime(2098, 11, 1, 10, tzinfo=TZ)


def items(text):
    nodes, issue = classify(text, CASE, RECEIVED, generic=True)
    if issue:
        raise AssertionError(issue)
    return [plan_node(CASE, 1, RECEIVED.isoformat(), 'a'*64, node, ('', '')) for node in nodes]


class NoticeClauseTest(unittest.TestCase):
    def test_codes_before_and_after_deadline(self):
        direction = '请在2098年12月8日前提交异议'
        for text in (direction+'，验证码667788。', '验证码667788，'+direction,
                     '提取码为ABCD77'+direction, direction+'验证码为ABCD77',
                     direction+'，联系电话12345678901。'):
            with self.subTest(text=text):
                receipt, boundary = items(text)
                self.assertEqual((receipt['kind'], boundary['kind']), ('receipt', 'boundary'))
                self.assertTrue(boundary['source_line'].endswith(direction+'。'))
                self.assertTrue(boundary['all_day'])

    def test_split_condition(self):
        for punctuation in ('。', '，', ','):
            text = '如对鉴定结果有异议'+punctuation+'请在2098-12-08前提交异议'
            receipt, boundary = items(text)
            self.assertIn(text, boundary['source_line'])
            self.assertIn('有异议时', boundary['caption'])

    def test_appointment_with_separate_label(self):
        for text in ('请于2098年12月3日上午9时30分到本院第2法庭参加开庭。',
                     '开庭时间：2098年12月3日上午9时30分。地点：本院第2法庭。'):
            with self.subTest(text=text):
                appointment, = items(text)
                self.assertEqual(appointment['kind'], 'appointment')
                self.assertEqual(appointment['location'], '本院第2法庭')
                self.assertEqual(appointment['start'], '2098-12-03T09:30:00+08:00')

    def test_explicit_time(self):
        for text in ('请在2098年12月8日17:05前提交证据','提交证据截止时间为2098年12月8日下午5时05分'):
            with self.subTest(text=text):
                _, deadline = items(text)
                self.assertFalse(deadline['all_day'])
                self.assertEqual(deadline['start'], '2098-12-08T17:05:00+08:00')
                self.assertEqual(deadline['end'], '2098-12-08T17:06:00+08:00')
                self.assertEqual(deadline['alarm_minutes'], -10080)

    def test_negative_direction(self):
        self.assertEqual([x['kind'] for x in items('无需在2098年12月8日前提交证据。')], ['receipt'])

    def test_multiple_directions_and_consequences(self):
        receipt, first, second = items('请在2098年12月8日前提交异议，请于2098年12月9日前提交证据，逾期视为放弃。')
        self.assertEqual([(n['kind'], n['date']) for n in (receipt, first, second)],
                         [('receipt', '2098-11-01'), ('boundary', '2098-12-08'), ('boundary', '2098-12-09')])
