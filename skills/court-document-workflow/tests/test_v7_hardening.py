"""Isolated tests for v7 hardening: OCR noise vs sensitive lines, placeholder damage, SQLite calendar prefilter, unassigned case resolution, diagnostic compaction and orthogonal health."""
import asyncio
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
RUNTIME = SCRIPTS / 'runtime'
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(RUNTIME))

import local_ocr
import sms_model_input as model_input
import workflow_worker as worker
import court_document_review as review_ledger
import sms_model_guard as guard


class V7HardeningTests(unittest.TestCase):
    def test_ocr_line_analysis_separates_seal_fragment_from_sensitive_digits(self):
        # Benign seal fragment ('印' score 0.61) alongside high-confidence substantive lines -> not anomaly
        anomaly, low = local_ocr.analyze_ocr_lines(
            ['某区人民法院', '举证通知书', '（2098）测01民初5号', '请于收到后七日内提交证据', '印'],
            [0.99, 0.98, 0.99, 0.97, 0.61],
            [[[0, 0], [10, 0], [10, 10], [0, 10]]] * 5,
        )
        self.assertFalse(anomaly)
        self.assertEqual(len(low), 1)
        self.assertEqual(low[0]['classification'], 'benign_edge_or_seal_fragment')
        self.assertEqual(low[0]['bbox'], [0.0, 0.0, 10.0, 10.0])

        # Low score on a date/digit/negation line MUST trigger anomaly
        for bad_line in ('2098年12月8日', '不予准许', '1500元', '原告甲'):
            anomaly2, low2 = local_ocr.analyze_ocr_lines(
                ['某区人民法院', '通知书', '正文清晰行', bad_line],
                [0.99, 0.99, 0.96, 0.70],
            )
            self.assertTrue(anomaly2, msg=bad_line)
            self.assertEqual(low2[0]['classification'], 'substantive_uncertain')

    def test_placeholder_corruption_detected_without_guessing(self):
        case = '（2098）测01民初9号'
        doc = dict(id='doc-1', pages=[dict(page=1, text=case + ' 账号：6222021234567890123，请核对。')])
        wire, mapping = model_input.export_payload(dict(
            case_number=case, documents=[doc], target_document_ids=['doc-1'], existing_calendar=[]
        ))
        token = wire['case_number']  # e.g. 【隐abcd1234-1】
        truncated = token[:-2]       # missing closing bracket
        with self.assertRaises(model_input.PlaceholderDamagedError):
            model_input.restore({'quote': truncated}, mapping)

    def test_sqlite_calendar_case_prefilter_skips_zero_match_osascript(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'Calendar.sqlitedb'
            with sqlite3.connect(db_path) as conn:
                conn.executescript(
                    'CREATE TABLE Calendar(ROWID INTEGER PRIMARY KEY, title TEXT);'
                    'CREATE TABLE CalendarItem(UUID TEXT, summary TEXT, description TEXT, calendar_id INTEGER);'
                )
                conn.execute('INSERT INTO Calendar(ROWID, title) VALUES (1, ?)', (review_ledger.CALENDAR_NAME,))
                conn.execute(
                    'INSERT INTO CalendarItem VALUES (?, ?, ?, 1)',
                    ('uid-hit', '(2098)测01民初8号 开庭', '备注'),
                )
            with patch.object(review_ledger, 'CALENDAR_DB', db_path):
                self.assertEqual(review_ledger.calendar_case_uids('（2098）测01民初999号'), [])
                self.assertEqual(review_ledger.calendar_case_uids('（2098）测01民初8号'), ['uid-hit'])
            with patch.object(worker.ledger, 'CALENDAR_DB', db_path), patch.object(worker.subprocess, 'run') as sub_run:
                self.assertEqual(worker.calendar_read('（2098）测01民初999号'), [])
                sub_run.assert_not_called()

    def test_transport_diagnostics_compaction_keeps_recent_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            at_dir = root / 'attachment_transport'
            at_dir.mkdir()
            for i in range(12):
                (at_dir / f'diagnostic-20981130-1200{i:02d}-000000.json').write_text(json.dumps({
                    'checked_at': '2098-11-30T12:00:00',
                    'mode': 'review-inspect',
                    'reason': 'helper_stderr',
                    'result_code': 75,
                }))
            archived = review_ledger.compact_transport_diagnostics(root, keep_recent=5, trigger_threshold=8)
            self.assertEqual(archived, 7)
            self.assertEqual(len(list(at_dir.glob('diagnostic-*.json'))), 5)
            summary = json.loads((at_dir / 'archived_summary.json').read_text())
            self.assertEqual(summary['total_archived'], 7)
            self.assertEqual(summary['buckets']['2098-11-30|review-inspect|helper_stderr|75'], 7)

    def test_unassigned_case_resolution_and_orthogonal_health(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = datetime.now(timezone.utc)
            guard.initialize(root, [], 10, now - timedelta(minutes=5))
            pdf_path = root / 'notice.pdf'
            with worker.pymupdf.open() as pdf:
                page = pdf.new_page()
                page.insert_text((72, 72), 'Notice (2098)TestCase88No', fontsize=12)
                pdf.save(pdf_path)
            # Use Chinese case number via mock on _extract_first_page_cases for font-independent test
            sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
            doc = {
                'id': 'u1',
                'case_number': '',
                'sha256': sha,
                'paths': [str(pdf_path)],
                'workflow_origin': 'court_sms',
                'ocr_status': 'pending',
                'review_status': 'pending',
                'deliveries': [{
                    'source_rowid': 15,
                    'received_at': now.isoformat(),
                    'received_time_source': 'messages_db.date',
                    'original_received_at': now.isoformat(),
                }],
            }
            conflict_doc = {
                'id': 'c1',
                'case_number': '（2098）测01民初1号',
                'sha256': 'b' * 64,
                'paths': ['/tmp/c1.pdf'],
                'workflow_origin': 'court_sms',
                'ocr_status': 'complete',
                'review_status': 'attention',
                'decision': {'sms_calendar_policy': 'sms-local-calendar-v1', 'unresolved': ['原件日期矛盾'], 'pending_checks': []},
                'deliveries': [{
                    'source_rowid': 16,
                    'received_at': now.isoformat(),
                    'received_time_source': 'messages_db.date',
                    'original_received_at': now.isoformat(),
                }],
            }
            adm = guard.read_json(root / 'sms_model_admission.json')
            adm['claims'][guard.identity(conflict_doc)] = {'status': 'completed'}
            guard.atomic(root / 'sms_model_admission.json', adm)
            ledger_file = root / 'document_review.json'
            data = {'version': 1, 'documents': {'u1': doc, 'c1': conflict_doc}, 'cases': {}, 'events': {}}
            ledger_file.write_text(json.dumps(data))
            (root / 'sms_model_health').mkdir()
            guard.atomic(root / 'sms_model_health' / 'model_service.json', {'available': True, 'service': 'codex-cli', 'model': 'gpt-6.1-sol', 'reasoning_effort': 'max'})

            with patch.object(worker, 'STATE', root), patch.object(worker.ledger, 'STATE_DIR', root), patch.object(worker.ledger, 'LEDGER', ledger_file):
                # Before resolution: unassigned document makes technical_status='attention'
                worker.write_health(data, 0, {'available': True}, sms_only=True)
                h1 = json.loads((root / 'workflow_health.json').read_text())
                self.assertEqual(h1['unassigned_case_documents'], 1)
                self.assertEqual(h1['technical_status'], 'attention')

                # Unambiguous first-page case resolves u1; if u1 is then completed, technical_status becomes 'ok' even with c1 source conflict
                with patch.object(worker, '_extract_first_page_cases', return_value=({'（2098）测01民初77号'}, '（2098）测01民初77号')):
                    resolved = asyncio.run(worker.resolve_unassigned_documents(data, sms_only=True, preview=False))
                self.assertEqual(resolved['documents']['u1']['case_number'], '（2098）测01民初77号')
                resolved['documents'].pop('u1')
                worker.write_health(resolved, 0, {'available': True}, sms_only=True)
                h2 = json.loads((root / 'workflow_health.json').read_text())
                self.assertEqual(h2['status'], 'attention')
                self.assertEqual(h2['technical_status'], 'ok')
                self.assertEqual(h2['source_conflict_documents'], 1)

    def test_real_pdf_per_document_resolution_rejects_blank_sibling_and_non_case_numbers(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cutoff = datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc)
            guard.initialize(root, [], 10, cutoff)
            now = datetime(2026, 11, 28, 11, 0, tzinfo=timezone.utc)
            shared_dir = root / '待核案号' / '2026-11-28_batch'
            shared_dir.mkdir(parents=True)

            def make_pdf(filename, text):
                p = shared_dir / filename
                with worker.pymupdf.open() as pdf:
                    page = pdf.new_page()
                    if text:
                        page.insert_htmlbox(worker.pymupdf.Rect(50, 50, 520, 260), text)
                    pdf.save(p)
                return p, worker.ledger.digest(p)

            p_valid, s_valid = make_pdf('valid.pdf', '某区人民法院传票 案号：（2098）测01民初88号 当事人到庭通知')
            p_blank, s_blank = make_pdf('blank_sibling.pdf', '送达地址确认书 请如实填写收件地址与联系方式，本表首页无案号')
            p_fake, s_fake = make_pdf('non_standard.pdf', '法院行政告知单 编号：（2098）普通通知号 请仔细阅读注意事项')
            p_dual, s_dual = make_pdf('dual_cases.pdf', '执行裁定书 （2098）测01执19号 原审案号（2097）测01民初88号')

            def doc_entry(doc_id, path, sha, rowid):
                return {
                    'id': doc_id, 'case_number': '', 'sha256': sha, 'paths': [str(path)],
                    'workflow_origin': 'court_sms', 'ocr_status': 'complete', 'review_status': 'pending',
                    'deliveries': [{'source_rowid': rowid, 'received_at': now.isoformat(),
                                    'received_time_source': 'messages_db.date', 'original_received_at': now.isoformat()}],
                }

            # valid.pdf and blank_sibling.pdf intentionally share BOTH folder AND source_rowid=88
            docs = {
                'd_valid': doc_entry('d_valid', p_valid, s_valid, 88),
                'd_blank': doc_entry('d_blank', p_blank, s_blank, 88),
                'd_fake': doc_entry('d_fake', p_fake, s_fake, 89),
                'd_dual': doc_entry('d_dual', p_dual, s_dual, 90),
            }
            ledger_file = root / 'document_review.json'
            data = {'version': 1, 'documents': docs, 'cases': {}, 'events': {}}
            ledger_file.write_text(json.dumps(data))
            (root / 'sms_model_health').mkdir()
            guard.atomic(root / 'sms_model_health' / 'model_service.json', {'available': True, 'service': 'codex-cli', 'model': 'gpt-6.1-sol', 'reasoning_effort': 'max'})

            with patch.object(worker, 'STATE', root), patch.object(worker.ledger, 'STATE_DIR', root), patch.object(worker.ledger, 'LEDGER', ledger_file):
                resolved = asyncio.run(worker.resolve_unassigned_documents(data, sms_only=True, preview=False))
                self.assertEqual(resolved['documents']['d_valid']['case_number'], '（2098）测01民初88号')
                # Blank sibling in the same batch MUST remain unassigned!
                self.assertEqual(resolved['documents']['d_blank']['case_number'], '')
                # Non-standard "（2098）普通通知号" MUST be rejected!
                self.assertEqual(resolved['documents']['d_fake']['case_number'], '')
                # Dual case numbers MUST remain unassigned!
                self.assertEqual(resolved['documents']['d_dual']['case_number'], '')
                worker.write_health(resolved, 0, {'available': True}, sms_only=True)
                health = json.loads((root / 'workflow_health.json').read_text())
                self.assertEqual(health['unassigned_case_documents'], 3)
                self.assertEqual(health['sms']['unassigned_case_documents'], 3)
                self.assertEqual(health['technical_status'], 'attention')


if __name__ == '__main__':
    unittest.main()
