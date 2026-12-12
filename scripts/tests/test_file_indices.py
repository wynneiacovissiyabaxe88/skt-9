import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from export_catalog import skt_files

def table(rows):
 return '<div id="files"><table><tr><td>Nazov</td><td>Velkost</td></tr>'+''.join('<tr><td>'+name+'</td><td>'+size+'</td>' for name,size in rows)+'</table></div>'
class FileIndexTests(unittest.TestCase):
 def test_counts_all_files_before_filtering(self):
  files=skt_files(table([('readme.txt','1 KB'),('S01E02.mkv','1.2 GB'),('S01E02.srt','23 KB'),('S01E01.mkv','850 MB')]))
  self.assertEqual([(f['path'],f['file_index']) for f in files],[('S01E02.mkv',1),('S01E01.mkv',3)])
 def test_keeps_zero_and_html_entities(self):
  self.assertEqual(skt_files(table([('Film &amp; bonus.mp4','123 B')]))[0]['file_index'],0)
 def test_unknown_row_cannot_silently_shift_indices(self):
  with self.assertRaises(ValueError):skt_files(table([('readme.txt','unknown'),('movie.mkv','1 GB')]))
 def test_no_table_is_empty(self):self.assertEqual(skt_files('<html/>'),[])

 def test_empty_filename_still_occupies_a_torrent_index(self):
  self.assertEqual(skt_files(table([('', '10 B'),('movie.mkv','1 GB')]))[0]['file_index'],1)
