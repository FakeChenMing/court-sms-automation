"""The public activation step must not discard prior work or move its cutoff."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from sms_model_guard import identity, initialize_from_monitor


class AdmissionInitialization(unittest.TestCase):
    def test_uses_saved_scan_cursor_and_preserves_existing_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            doc = {'id': 'sample-document', 'sha256': 'a' * 64, 'workflow_origin': 'court_sms'}
            (root / 'state.json').write_text(json.dumps({'last_rowid': 3}))
            (root / 'document_review.json').write_text(json.dumps({'documents': {'sample-document': doc}}))
            self.assertEqual(initialize_from_monitor(root, root), 1)
            policy = root / 'sms_model_admission.json'
            initial = policy.read_bytes()
            state = json.loads(initial)
            self.assertEqual(state['source_rowid_watermark'], 3)
            self.assertEqual(state['baseline'], [identity(doc)])
            with self.assertRaises(FileExistsError):
                initialize_from_monitor(root, root)
            self.assertEqual(policy.read_bytes(), initial)
