import unittest,tempfile,pathlib,types,unittest.mock as mock,json,datetime
source=(pathlib.Path(__file__).resolve().parents[1]/'court_sms_monitor.py').read_text().replace('LOGGER = setup_logging()', 'LOGGER = logging.getLogger("repair-test")\nLOGGER.addHandler(logging.NullHandler())\nLOGGER.propagate = False')
m=types.ModuleType('repair');m.__file__=str(pathlib.Path(__file__).resolve().parents[1]/'court_sms_monitor.py');exec(compile(source,m.__file__,'exec'),m.__dict__)
class RepairTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=pathlib.Path(self.tmp.name)
  m.STATE_DIR=self.root;m.STATE_PATH=self.root/'state.json';m.BACKUP_PATH=self.root/'backup.json';m.ROOT=self.root;m.LOCK_PATH=self.root/'lock'
 def tearDown(self):self.tmp.cleanup()
 def state(self):return m.validate_state({'last_rowid':100})
 def test_missing_state_stops(self):
  with self.assertRaises(RuntimeError):m.load_state()
 def test_corrupt_primary_recovers_backup(self):
  m.STATE_PATH.write_text('{bad');m.BACKUP_PATH.write_text(json.dumps(self.state()));self.assertEqual(m.load_state()['last_rowid'],100)
 def test_save_keeps_all_pending(self):
  s=self.state();s['pending_summons']=[{'path':str(i)} for i in range(220)];m.save_state(s);self.assertEqual(len(m.load_state()['pending_summons']),220)
 def test_failure_persisted_and_cursor_advances_safely(self):
  m.sms_model_guard.initialize(self.root,[],100,datetime.datetime(2026,1,1,tzinfo=datetime.timezone.utc))
  m.save_state(self.state());date=(datetime.datetime(2026,10,15)-datetime.datetime(2001,1,1)).total_seconds()*1e9
  with mock.patch.object(m,'fetch_new_messages',return_value=[{'rowid':101,'date':date,'text':'法院'}]),mock.patch.object(m,'process_message',side_effect=TimeoutError()),mock.patch.object(m,'retry_pending_reports'),mock.patch.object(m,'retry_pending_summons'),mock.patch.object(m,'retry_pending_reminders'):
   self.assertEqual(m.main(),0)
  s=m.load_state();self.assertEqual(s['last_rowid'],101);self.assertEqual(s['message_jobs']['101']['status'],'retry');self.assertEqual(s['message_jobs']['101']['attempts'],1)
 def test_old_receipt_never_processed(self):
  m.save_state(self.state());date=(datetime.datetime(2025,10,15)-datetime.datetime(2001,1,1)).total_seconds()*1e9
  with mock.patch.object(m,'fetch_new_messages',return_value=[{'rowid':101,'date':date,'text':'法院'}]),mock.patch.object(m,'process_message') as process,mock.patch.object(m,'retry_pending_reports'),mock.patch.object(m,'retry_pending_summons'),mock.patch.object(m,'retry_pending_reminders'):
   m.main();process.assert_not_called()
 def test_bad_host_not_accepted(self):self.assertIsNone(m.parse_zxfw_params('https://notcourt.gov.cn/#/pagesAjkj/app/wssd/index?qdbh=a&sdbh=b'))
 def test_url_chinese_suffix(self):self.assertEqual(m.extract_urls('法院 https://example.org/a）查阅文书。'),['https://example.org/a'])
 def test_download_failure_raises(self):
  s=self.state();msg={'rowid':101,'date':0,'text':'人民法院 https://zxfw.court.gov.cn/#/pagesAjkj/app/wssd/index?qdbh=a&sdbh=b'}
  with mock.patch.object(m,'handle_zxfw_delivery',side_effect=TimeoutError()),mock.patch.object(m,'identify_case_cause',return_value=''):
   with self.assertRaises(RuntimeError):m.process_message(msg,s)
  self.assertEqual(len(s['pending_reports']),1);self.assertEqual(s['downloaded_urls'],[])
 def test_failed_report_batch_keeps_queue(self):
  s=self.state();s['pending_reports']=[{'report_id':'sms-101','title':'x','body':'y','attempts':0,'next_retry_at':''}]
  with mock.patch.object(m.subprocess,'run',side_effect=TimeoutError()):m.retry_pending_reports(s)
  self.assertEqual(len(s['pending_reports']),1);self.assertEqual(s['pending_reports'][0]['attempts'],1)
 def test_partial_native_receipt_preserves_unsent(self):
  s=self.state();s['pending_reports']=[{'report_id':'sms-'+str(i),'title':'x','body':'y','attempts':0,'next_retry_at':''} for i in [101,102]]
  def run(command,**kwargs):
   pathlib.Path(command[2]).write_text(json.dumps({'confirmed':['sms-102'],'receipts':{'sms-102':'native-id'}}))
   return types.SimpleNamespace(returncode=72)
  with mock.patch.object(m.subprocess,'run',side_effect=run):m.retry_pending_reports(s)
  self.assertEqual([i['report_id'] for i in s['pending_reports']],['sms-101']);self.assertIn('sms-102',s['report_receipts'])
 def test_legacy_calendar_retry_enters_full_document_review(self):
  s=self.state();file=self.root/'传票.pdf';file.write_bytes(b'test');s['pending_summons']=[{'path':str(file),'attempts':5,'next_retry_at':'','case_number':'test','received_at':'2026-11-13T00:00:00'}]
  with mock.patch.object(m,'enqueue_documents',return_value=['document-key']) as queue:m.retry_pending_summons(s)
  queue.assert_called_once();self.assertEqual(s['pending_summons'],[]);self.assertEqual(s['calendar_review_transfers'][0]['document_review_ids'],['document-key'])
 def test_unknown_receipt_is_not_retried(self):
  s=self.state();s['pending_summons']=[{'path':'missing','case_number':'test'}]
  with mock.patch.object(m,'enqueue_documents') as queue:m.retry_pending_summons(s)
  queue.assert_not_called();self.assertEqual(len(s['pending_summons']),1)
 def test_same_case_same_filename_different_delivery(self):
  import io,hashlib
  item={'c_wsmc':'传票','c_wjgs':'pdf','c_wsbh':'doc1','wjlj':'https://example.org/doc'}
  paths=[]
  for delivery,content in [('a',b'%PDF-first'),('b',b'%PDF-second')]:
   url='https://zxfw.court.gov.cn/#/pagesAjkj/app/wssd/index?qdbh=q&sdbh='+delivery
   with mock.patch.object(m,'http_json',return_value={'code':200,'data':[item]}),mock.patch.object(m,'urlopen',return_value=io.BytesIO(content)):
    new,available,_=m.handle_zxfw_delivery(url,'same-case',datetime.datetime(2026,10,15))
   paths.append(available[0]);self.assertEqual(available[0].read_bytes(),content)
   manifest=json.loads((available[0].parent/'.delivery_manifest.json').read_text());self.assertEqual(manifest['documents'][0]['sha256'],hashlib.sha256(content).hexdigest())
  self.assertNotEqual(paths[0],paths[1]);self.assertTrue(all(p.exists() for p in paths))
 def test_same_delivery_same_name_distinct_document_ids(self):
  import io
  items=[{'c_wsmc':'传票','c_wjgs':'pdf','c_wsbh':str(i),'wjlj':'https://example.org/doc'} for i in [1,2]]
  with mock.patch.object(m,'http_json',return_value={'code':200,'data':items}),mock.patch.object(m,'urlopen',side_effect=[io.BytesIO(b'%PDF-one'),io.BytesIO(b'%PDF-two')]):
   _,files,_=m.handle_zxfw_delivery('https://zxfw.court.gov.cn/#/pagesAjkj/app/wssd/index?qdbh=q&sdbh=a','case',datetime.datetime(2026,10,15))
  self.assertEqual(len(set(files)),2);self.assertNotEqual(files[0].read_bytes(),files[1].read_bytes())
 def test_changed_remote_file_preserves_prior_content(self):
  import io
  p=self.root/'doc.pdf';p.write_bytes(b'%PDF-old')
  with mock.patch.object(m,'urlopen',return_value=io.BytesIO(b'%PDF-new')):self.assertTrue(m.download_file('https://example.org/doc',p))
  self.assertEqual(p.read_bytes(),b'%PDF-new');self.assertEqual(next((self.root/'.versions').rglob('doc.pdf')).read_bytes(),b'%PDF-old')
 def test_existing_file_does_not_hide_invalid_remote_pdf(self):
  import io
  p=self.root/'doc.pdf';p.write_bytes(b'%PDF-existing')
  with mock.patch.object(m,'urlopen',return_value=io.BytesIO(b'<html>error</html>')):
   with self.assertRaises(ValueError):m.download_file('https://example.org/doc',p)
  self.assertEqual(p.read_bytes(),b'%PDF-existing')
 def test_retry_reuses_readable_batch_and_filename(self):
  import io
  item={'c_wsmc':'传票','c_wjgs':'pdf','c_wsbh':'1','wjlj':'https://example.org/doc'}
  url='https://zxfw.court.gov.cn/#/pagesAjkj/app/wssd/index?qdbh=q&sdbh=a'
  results=[]
  for _ in range(2):
   with mock.patch.object(m,'http_json',return_value={'code':200,'data':[item]}),mock.patch.object(m,'urlopen',return_value=io.BytesIO(b'%PDF-one')):
    results.append(m.handle_zxfw_delivery(url,'case',datetime.datetime(2026,10,15))[1][0])
  self.assertEqual(results[0],results[1]);self.assertEqual(results[0].name,'传票.pdf')
  self.assertEqual(results[0].parent.name,'2026-10-15 送达（第1批）')
 def test_missing_case_is_explicit_and_receipt_dated(self):
  folder=m.readable_delivery_folder(datetime.datetime(2026,10,12),None,'key')
  self.assertEqual(folder.parent.name,'待核案号');self.assertIn('2026-10-12',folder.name)
  self.assertEqual(m.readable_delivery_folder(datetime.datetime(2026,10,12),'new-case','key'),folder)
 def test_reordered_same_name_documents_keep_identity(self):
  import io
  items=[{'c_wsmc':'传票','c_wjgs':'pdf','c_wsbh':str(i),'wjlj':'https://example.org/'+str(i)} for i in [1,2]]
  url='https://zxfw.court.gov.cn/#/pagesAjkj/app/wssd/index?qdbh=q&sdbh=a'
  before=None
  for order in [items,list(reversed(items))]:
   with mock.patch.object(m,'http_json',return_value={'code':200,'data':order}),mock.patch.object(m,'urlopen',side_effect=lambda request,**kw:io.BytesIO(b'%PDF-'+request.full_url.encode())):
    files=m.handle_zxfw_delivery(url,'case',datetime.datetime(2026,10,15))[1]
   after={p.name:p.read_bytes() for p in files}
   if before is not None:self.assertEqual(before,after)
   before=after
 def test_broken_manifest_stops_instead_of_duplicate(self):
  folder=m.readable_delivery_folder(datetime.datetime(2026,10,15),'case','key')
  (folder/'.delivery_manifest.json').write_text('{')
  with self.assertRaises(RuntimeError):m.readable_delivery_folder(datetime.datetime(2026,10,15),'case','key')
 def test_specialized_court_and_split_sms_pairing_anti_crosscase(self):
  remote_sms='【云庭平台】当事人，（2098）测7101民初18号定于：2098-11-13 09:00远程开庭，庭审码：AB12CD。请访问example.cn/B/test——某铁路运输法院通知'
  self.assertTrue(m.is_court_message(remote_sms, m.extract_urls(remote_sms)))
  (self.root/'sms_model_admission.json').write_text(json.dumps({'version':1,'effective_at_utc':'2026-11-23T00:00:00+00:00'}))
  t0=(datetime.datetime(2026,11,28,10,0,0)-datetime.datetime(2001,1,1)).total_seconds()*1e9
  jobs={
   '201':{'status':'pending','message':{'rowid':201,'handle_id':9,'date':t0,'text':'【某区人民法院】请查收（2026）测01民初88号案件中你的送达文书。点击链接查阅：'}},
   '202':{'status':'pending','message':{'rowid':202,'handle_id':9,'date':t0+5e9,'text':'https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=q1&sdbh=s1'}},
  }
  paired=m.pair_split_court_messages(jobs,self.root)
  self.assertEqual(paired,[('201','202','（2026）测01民初88号')])
  self.assertEqual(jobs['202']['inherited_case_number'],'（2026）测01民初88号')
  self.assertEqual(jobs['201']['status'],'done')
  jobs['202']['status']='done'
  import sqlite3, sms_notice_calendar as snc
  db=self.root/'chat.db'
  with sqlite3.connect(db) as conn:
   conn.execute('CREATE TABLE message (ROWID INTEGER PRIMARY KEY, text TEXT, attributedBody BLOB, date INTEGER, is_from_me INTEGER)')
   conn.execute('INSERT INTO message VALUES (201, ?, NULL, ?, 0)', (jobs['201']['message']['text'], int(t0)))
   conn.execute('INSERT INTO message VALUES (202, ?, NULL, ?, 0)', (jobs['202']['message']['text'], int(t0+5e9)))
  snc.reconcile(self.root, jobs, db, m.decode_message_text, lambda t: m.is_court_message(t, m.extract_urls(t)),
                m.normalize_case_number, lambda t: any(m.parse_zxfw_params(u) for u in m.select_delivery_urls(m.extract_urls(t))))
  notice_ledger=snc.load(self.root)['messages']
  self.assertEqual(notice_ledger['201']['status'],'document_workflow')
  self.assertEqual(notice_ledger['202']['status'],'document_workflow')
  self.assertEqual(notice_ledger['202']['source_issue'],'')
  self.assertEqual(snc.health(self.root)['status'],'ok')
  self.assertEqual(snc.health(self.root)['issues'],[])
  # Non-adjacent rowids (diff=3) or explanatory text before/after URL must NOT merge
  gap_jobs={
   '401':{'status':'pending','message':{'rowid':401,'handle_id':9,'date':t0,'text':'【某区人民法院】请查收（2026）测01民初88号案件中你的送达文书。点击链接查阅：'}},
   '404':{'status':'pending','message':{'rowid':404,'handle_id':9,'date':t0+1e9,'text':'https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=q9&sdbh=s9'}},
  }
  self.assertEqual(m.pair_split_court_messages(gap_jobs,self.root),[])
  prefixed_url_jobs={
   '501':{'status':'pending','message':{'rowid':501,'handle_id':9,'date':t0,'text':'【某区人民法院】请查收（2026）测01民初88号案件中你的送达文书。点击链接查阅：'}},
   '502':{'status':'pending','message':{'rowid':502,'handle_id':9,'date':t0+1e9,'text':'补充材料请点击链接：https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=q8&sdbh=s8'}},
  }
  self.assertEqual(m.pair_split_court_messages(prefixed_url_jobs,self.root),[])
  glued_cjk_suffix_jobs={
   '511':{'status':'pending','message':{'rowid':511,'handle_id':9,'date':t0,'text':'【某区人民法院】请查收（2026）测01民初88号案件中你的送达文书。点击链接查阅：'}},
   '512':{'status':'pending','message':{'rowid':512,'handle_id':9,'date':t0+1e9,'text':'https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=q8&sdbh=s8请查阅'}},
  }
  self.assertEqual(m.extract_urls(glued_cjk_suffix_jobs['512']['message']['text']),['https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=q8&sdbh=s8'])
  self.assertEqual(m.pair_split_court_messages(glued_cjk_suffix_jobs,self.root),[])
  # Ambiguous two prefixes from same sender within 5s must NOT merge to prevent cross-case contamination
  ambig={
   '301':{'status':'pending','message':{'rowid':301,'handle_id':9,'date':t0,'text':'【某区人民法院】请查收（2026）测01民初1号送达文书。点击链接查阅：'}},
   '302':{'status':'pending','message':{'rowid':302,'handle_id':9,'date':t0+1e8,'text':'【某区人民法院】请查收（2026）测01民初2号送达文书。点击链接查阅：'}},
   '303':{'status':'pending','message':{'rowid':303,'handle_id':9,'date':t0+2e8,'text':'https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=q2&sdbh=s2'}},
  }
  self.assertEqual(m.pair_split_court_messages(ambig,self.root),[])
if __name__=='__main__':unittest.main()
