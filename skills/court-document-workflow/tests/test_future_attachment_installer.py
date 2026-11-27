"""Registration requires a matching receipt; tests use no real calendars or documents."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import install_future_attachment_helper as installer


class FutureAttachmentInstallerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        existing_umask = os.umask(0o077)
        self.addCleanup(os.umask, existing_umask)
        self.root = Path(folder.name).resolve()
        self.state = self.root / 'state'
        self.state.mkdir()
        self.marker = self.state / 'attachment_future_helper.json'
        self.pdf = self.root / 'synthetic.pdf'
        self.pdf.write_bytes(b'%PDF-1.4\nsynthetic read-only test')
        self.app = self.root / installer.APP
        self.expected = 'a' * 64
        self.reply = dict(native_readback=True, remote_url_registered=True, uid='synthetic-id',
                          source_sha256=installer.digest(self.pdf))
        self.calls = []

    def fake_open(self, command, **kwargs):
        self.assertEqual(command[-2], 'verify-install')
        plan = json.loads(Path(command[-1]).read_text())
        self.assertEqual(plan, dict(uid='synthetic-id', calendar='Example', source_path=str(self.pdf)))
        self.calls.append(command[-2])
        Path(command[command.index('--stdout') + 1]).write_text(json.dumps(self.reply))
        return type('Launch', (), {'returncode': 0})()

    def invoke(self, *args):
        with patch.object(sys, 'platform', 'darwin'), patch.object(installer, 'install', return_value=(self.app, self.expected)), \
             patch.object(installer, 'verify_build', return_value=self.expected), \
             patch.object(installer.subprocess, 'run', side_effect=self.fake_open), contextlib.redirect_stdout(io.StringIO()):
            installer.main(['--state-dir', str(self.state), *args])

    def verify(self):
        self.invoke('--calendar', 'Example', '--uid', 'synthetic-id', '--pdf', str(self.pdf))

    def test_ready_after_exact_native_proof(self):
        self.verify()
        mark = json.loads(self.marker.read_text())
        self.assertTrue(mark['ready'])
        self.assertEqual(mark['executable_sha256'], self.expected)
        self.assertEqual(mark['executable_path'], str(self.app / installer.ENTRY))
        self.assertNotIn('synthetic-id', self.marker.read_text())
        self.assertFalse((self.state / 'attachment_upload_repair_consent.json').exists())
        self.assertEqual(self.calls, ['verify-install'])

    def test_failure_preserves_previous_version(self):
        self.marker.write_text('existing verified build')
        for field, value in [('native_readback', False), ('remote_url_registered', False),
                             ('uid', 'other'), ('source_sha256', 'wrong')]:
            with self.subTest(field=field), patch.dict(self.reply, {field: value}), self.assertRaises(ValueError):
                self.verify()
            self.assertEqual(self.marker.read_text(), 'existing verified build')

    def test_build_only_leaves_first_install_unregistered(self):
        self.invoke('--build-only')
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.calls, [])
