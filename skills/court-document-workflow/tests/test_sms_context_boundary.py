import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import workflow_worker as worker


class ContextBoundary(unittest.TestCase):
    def test_independent_target_does_not_receive_other_sms_pdfs(self):
        own = {'id': 'one', 'deliveries': []}
        sms = {'id': 'two', 'workflow_origin': 'court_sms'}
        with patch.object(worker, '_process_case_unclaimed', new_callable=AsyncMock) as review:
            asyncio.run(worker.process_case('demo', [own, sms], ['one'], False))
        review.assert_awaited_once_with('demo', [own], ['one'], False, 0)

    def test_sms_context_and_free_text_calendar_fields_stay_local(self):
        doc = {'id': 'one', 'pages': [{'page': 1, 'text': 'allowed'}], 'same_case_messages': ['private']}
        calendar = [{'uid': 'A', 'title': '私人内容 开庭', 'notes': '私密备注', 'location': '私密地址'},
                    {'uid': 'B', 'notes': '法院短信来源：短信片段'}]
        wire_docs, wire_calendar = worker.independent_context([doc], calendar)
        self.assertEqual(wire_docs, [{'id': 'one', 'pages': doc['pages']}])
        self.assertEqual(wire_calendar, [{'uid': 'A', 'title': '开庭'}])
        self.assertIn('same_case_messages', doc)

    def test_late_native_message_binding_blocks_independent_route(self):
        doc = {'id': 'one','received_metadata': [{'source_rowid': 7}]}
        with patch.object(worker,'model') as model:
            with self.assertRaisesRegex(ValueError,'短信来源'):
                asyncio.run(worker.review_case('demo',[doc],['one'],[],Path('.')))
            model.assert_not_called()
