import asyncio
import fcntl
from pathlib import Path
import sys
import tempfile
import threading
import subprocess
import signal
import unittest
from unittest.mock import patch

scripts=Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0,str(scripts))
import workflow_worker as w
import test_attachment_cache as caches


class ReviewedQueue(unittest.TestCase):
    def test_explicit_waits_while_background_returns_without_touching_ledger(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t)
            with (root/'workflow_worker.lock').open('a+') as owner:
                fcntl.flock(owner,fcntl.LOCK_EX)
                completed=threading.Event()
                seen=[]
                def run_request():
                    asyncio.run(w.run(resume_document='one'))
                    completed.set()
                with patch.multiple(w,STATE=root,LOG=root/'test.log'),patch.object(w,'resume_reviewed_calendar',side_effect=seen.append):
                    task=threading.Thread(target=run_request);task.start()
                    self.assertFalse(completed.wait(.12))
                    asyncio.run(w.run(sms_only=True))
                    self.assertFalse(completed.is_set())
                    fcntl.flock(owner,fcntl.LOCK_UN)
                    self.assertTrue(completed.wait(2))
                    task.join()
                self.assertEqual(seen,['one'])

    def test_one_interrupt_cancels_queued_request(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with (root/'workflow_worker.lock').open('a+') as owner:
                fcntl.flock(owner,fcntl.LOCK_EX)
                code=("from pathlib import Path; import sys,signal; signal.signal(signal.SIGINT,signal.default_int_handler);"
                      "sys.path.insert(0,sys.argv[1]); import workflow_worker as w;"
                      "w.STATE=Path(sys.argv[2]);print('ready',flush=True);w.run_reviewed_request('one')")
                with subprocess.Popen([sys.executable,'-c',code,str(scripts),folder],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as process:
                    self.assertEqual(process.stdout.readline().strip(),'ready')
                    process.send_signal(signal.SIGINT)
                    try:
                        _,err=process.communicate(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
                        raise
                    self.assertNotEqual(process.returncode,0)
                    self.assertIn('KeyboardInterrupt',err)

    def test_verified_cache_reads_metadata_source_and_actual_calendar_bytes(self):
        fixture=caches.CacheTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        root=fixture.root
        source=root/'source.pdf'
        source.write_bytes(b'%PDF-calendar bytes')
        fixture.pdf.write_bytes(source.read_bytes())
        # inspect_cache must compare calendar bytes independently of this original.
        event={**fixture.plan,'event_key':'key','start':'2001-01-01T00:00:00+00:00','end':'2001-01-01T23:59:59+00:00','location':'','attachment_paths':[str(source)],'basis_type':'document_explicit'}
        event['attachment_manifest']=w.ledger.calendar_event_requirements(event)
        fixture.c.execute("UPDATE Calendar SET title=?", (w.ledger.CALENDAR_NAME,));fixture.c.commit()
        saved={'title':event['title'],'notes':event['notes'],'uid':'event','start':event['start'],'end':event['end'],
               'start_utc':event['start'],'end_utc':event['end'],'location':'','all_day':True,'match_count':1,
               'metadata_preserved':True,'metadata_verified':True,'verified':True,'extras_verified':True,
               'attachments':[dict(event['attachment_manifest'][0],content_verified=True)]}
        with patch.object(w.ledger,'CALENDAR_DB',root/'Calendar.sqlitedb'),patch.object(w.ledger,'refresh_attachment_sync',return_value=saved) as fallback:
            result, method=w.read_back_completed_event(event,saved)
            self.assertEqual(method,'calendar_cache');fallback.assert_not_called()
            self.assertTrue(result['attachments'][0]['content_verified'])
            fixture.pdf.write_bytes(b'tampered cached bytes')
            self.assertEqual(w.read_back_completed_event(event,saved)[1],'calendar_inspection')
            fallback.assert_called_once_with('key')
            source.write_bytes(b'%PDF-changed original')
            with self.assertRaisesRegex(ValueError,'原PDF'):w.read_back_completed_event(event,saved)
            self.assertEqual(fallback.call_count,1)
