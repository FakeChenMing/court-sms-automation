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
                     direction+'，联系电话12345678901。',
                     direction+'（联系电话：0571-88888888）。',
                     direction+'（联系电话13800138000）。'):
            with self.subTest(text=text):
                receipt, boundary = items(text)
                self.assertEqual((receipt['kind'], boundary['kind']), ('receipt', 'boundary'))
                self.assertTrue(boundary['source_line'].endswith(direction+'。'))
                self.assertNotIn('8888', boundary['source_line'])
                self.assertNotIn('13800', boundary['source_line'])
                self.assertTrue(boundary['all_day'])

    def test_remote_hearing_and_bare_shortlink_redaction(self):
        text = f'【云庭平台】测试人，{CASE}定于：2098-11-13 09:00远程开庭，庭审码：AB12CD。请务必提前访问example.cn/B/synthetic 查看庭审须知——某铁路运输法院通知'
        appointment, = items(text)
        self.assertEqual(appointment['kind'], 'appointment')
        self.assertEqual(appointment['start'], '2098-11-13T09:00:00+08:00')
        self.assertEqual(appointment['location'], '远程开庭')
        self.assertNotIn('AB12CD', appointment['source_line'])
        self.assertNotIn('example.cn', appointment['source_line'])

    def test_appraisal_origin_case_and_application_vs_scheduled(self):
        from sms_notice_calendar import source_case
        msg = f'【测试区人民法院】(2098)测0101委鉴字第12号：某检测机构申请在2098年11月09日进行现场勘验，请知晓。（原案案号：{CASE}）'
        self.assertEqual(source_case(msg, CASE), CASE)
        nodes, issue = classify(msg, CASE, RECEIVED, generic=True)
        self.assertEqual([n['kind'] for n in nodes], ['receipt'])
        self.assertIn('申请日期', issue)

    def test_account_freeze_expiry_and_advance_renewal(self):
        msg = f'【测试区人民法院】本院执行申请一案，执行案号{CASE}，冻结被执行人名下账户，冻结时间自2098年3月30日至2099年2月28日，请在冻结到期前一个月向本院递交书面续冻。'
        receipt, expiry, renewal = items(msg)
        self.assertEqual(receipt['kind'], 'receipt')
        self.assertEqual((expiry['kind'], expiry['date']), ('boundary', '2099-02-28'))
        self.assertEqual((renewal['kind'], renewal['date'], renewal['action']), ('boundary', '2099-01-28', '递交书面续冻'))
        self.assertEqual(expiry['alarm_minutes'], -10080)
        self.assertEqual(renewal['alarm_minutes'], -10080)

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
