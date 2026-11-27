import unittest,tempfile,sqlite3,sys,hashlib
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from attachment_cache import inspect_cache
class CacheTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.pdf=self.root/'actual.pdf';self.pdf.write_bytes(b'%PDF calendar bytes')
  self.c=sqlite3.connect(self.root/'Calendar.sqlitedb');self.c.executescript("CREATE TABLE Store(type INT,name TEXT);INSERT INTO Store VALUES(2,'iCloud');CREATE TABLE Calendar(title TEXT,store_id INT);INSERT INTO Calendar VALUES('work',1);CREATE TABLE CalendarItem(UUID TEXT,calendar_id INT,summary TEXT,description TEXT,start_date REAL,end_date REAL,start_tz TEXT,end_tz TEXT,all_day INT,location_id INT);INSERT INTO CalendarItem VALUES('event',1,'title','notes',28800,115199,'_float','_float',1,NULL);CREATE TABLE Location(title TEXT);CREATE TABLE AttachmentFile(UUID TEXT,local_path TEXT,filename TEXT,url TEXT);INSERT INTO AttachmentFile VALUES('attachment','actual.pdf','file.pdf','https://example.invalid');CREATE TABLE Attachment(owner_id INT,file_id INT);INSERT INTO Attachment VALUES(1,1);CREATE TABLE Alarm(trigger_interval REAL,trigger_date REAL,calendaritem_owner_id INT,disabled INT);");self.c.commit()
  self.plan={'uid':'event','event_key':'key','calendar':'work','title':'title','notes':'notes','start_timestamp':978307200,'end_timestamp':978393599,'all_day':True,'attachment_manifest':[{'source_path':'/nonexistent/original.pdf','sha256':hashlib.sha256(self.pdf.read_bytes()).hexdigest()}]}
 def tearDown(self):self.c.close();self.tmp.cleanup()
 def test_reads_actual_calendar_bytes_without_source(self):
  r=inspect_cache(self.plan,self.root);self.assertTrue(r['extras_verified']);self.assertTrue(r['remote_urls_registered']);self.assertEqual(len(r['attachments']),1)
 def test_no_filename_substitution(self):
  self.pdf.write_bytes(b'wrong contents')
  with self.assertRaises(AssertionError):inspect_cache(self.plan,self.root)
 def test_duplicate_attachment_rejected(self):
  self.c.execute('INSERT INTO Attachment VALUES(1,1)');self.c.commit()
  with self.assertRaises(AssertionError):inspect_cache(self.plan,self.root)
 def test_metadata_change_rejected(self):
  self.plan['title']='changed'
  with self.assertRaises(AssertionError):inspect_cache(self.plan,self.root)
 def test_date_change_rejected(self):
  self.plan['start_timestamp']+=86400
  with self.assertRaises(AssertionError):inspect_cache(self.plan,self.root)
 def test_traversal_rejected(self):
  self.c.execute("UPDATE AttachmentFile SET local_path='../outside.pdf'");self.c.commit()
  with self.assertRaises(AssertionError):inspect_cache(self.plan,self.root)
 def test_symlink_outside_rejected(self):
  self.pdf.unlink();self.pdf.symlink_to('/etc/hosts')
  with self.assertRaises(AssertionError):inspect_cache(self.plan,self.root)
 def test_missing_cache_is_pending(self):
  self.pdf.unlink()
  with self.assertRaises(AssertionError):inspect_cache(self.plan,self.root)
if __name__=='__main__':unittest.main()
