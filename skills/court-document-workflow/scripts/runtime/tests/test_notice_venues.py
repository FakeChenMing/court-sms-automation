import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from court_schedule_notices import parse_notice


class NoticeVenueTests(unittest.TestCase):
    def parse(self, ending):
        return parse_notice(
            '开庭通知。请于2030年6月12日上午9时30分' + ending,
            Path('开庭通知.pdf'), '（2030）测01民初1号', datetime(2030, 6, 1),
        )

    def test_courtroom_and_hearing_action(self):
        cases = {
            '到本院第2法庭参加开庭。': '本院第2法庭',
            '在测试区人民法院第二法庭开庭。': '测试区人民法院第二法庭',
            '，在本院三楼第十审判庭开庭。': '本院三楼第十审判庭',
            '在测试人民法庭开庭。': '测试人民法庭',
        }
        for text, venue in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.parse(text)['event']['location'], venue)

    def test_label_without_colon(self):
        for text in ['。地点第二法庭。', '，开庭地点为第二法庭。', '地点第二法庭。',
                     '\n地点：\n第二法庭\n联系人：示例', '\n地点第二法庭\n联系人：示例']:
            with self.subTest(text=text):
                self.assertEqual(self.parse(text)['event']['location'], '第二法庭')

    def test_unrelated_sentences_and_uncertain_venues(self):
        for text in [
            '在材料室。请参加开庭。', '在材料室；请参加开庭。',
            '在材料室！请参加开庭。', '在材料室?请参加开庭。', '在材料室.请参加开庭。',
            '在材料室\n请参加开庭。', '。咨询地点第二法庭。', '。咨询地点：第二法庭。',
            '。地点第二法庭旁边咨询。',
            '到指定地点参加开庭。', '在法庭开庭。', '。地点：指定地点。',
            '。地点：第二法庭或第三法庭。', '在相关地点，参加开庭。',
            '。地点第二法庭。开庭地点第三法庭。',
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.parse(text)['status'], 'manual')
