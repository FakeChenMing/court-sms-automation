import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from sms_batch_attachments import include_batch_documents, validate_batch


class BatchDocumentsTest(unittest.TestCase):
    def test_companion_files_require_same_document_case_and_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest = root / '.delivery_manifest.json'
            stamp = '2098-01-15T10:00:00+08:00'
            binding = dict(binding_kind='download_manifest', binding_source=str(manifest),
                           source_rowid=8, received_at=stamp)
            case = '（2026）测初1号'
            event = dict(case_number=case, receipt_documents=[dict(binding=binding)], attachment_paths=[])
            ledger = dict(documents={})
            items = []
            for i, name in enumerate(['立案通知书', '空表', '另案文件']):
                path = root / (name + '.pdf')
                path.write_bytes(('%PDF-' + str(i)).encode())
                sha = hashlib.sha256(path.read_bytes()).hexdigest()
                items.append(dict(path=str(path), sha256=sha, name=name))
                ledger['documents'][str(i)] = dict(id=str(i), case_number=case if i<2 else '另案',
                    paths=[str(path)], sha256=sha, deliveries=[dict(source_rowid=8, received_at=stamp)])
            manifest.write_text(json.dumps(dict(received_at=stamp, documents=items)))
            include_batch_documents(event, ledger)
            self.assertEqual([p['name'] for p in event['sms_delivery_attachments']], ['立案通知书.pdf', '空表.pdf'])
            self.assertEqual(len(event['sms_batch_attachment_issues']), 1)
            event['attachment_manifest'] = [dict(sha256=r['sha']) for r in event['sms_delivery_attachments']]
            validate_batch(event, ledger)
            Path(items[1]['path']).write_bytes(b'%PDF-updated')
            with self.assertRaisesRegex(ValueError, '发生变化'):
                validate_batch(event, ledger)
