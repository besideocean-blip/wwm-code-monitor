import contextlib,io,unittest
import news_archive_maintenance as m

class MaintenanceTests(unittest.TestCase):
 def test_independent_two_rounds_and_persistent_failure(self):
  calls=[]
  def fetch(src):
   calls.append(src)
   return {"heads":[{"initialized":True,"failures":0,"stale":False}],"refreshOk":src!="mainland","persistent":src=="mainland"}
  with contextlib.redirect_stdout(io.StringIO()) as out:r=m.run(fetch)
  self.assertEqual(r,1)
  self.assertEqual(sorted(calls),sorted(m.SOURCES*2))
  self.assertIn("mainland|保留資料／待補查",out.getvalue())
 def test_transport_failure_not_false_success(self):
  with contextlib.redirect_stdout(io.StringIO()):self.assertEqual(m.run(lambda s:None),1)
 def test_transient_not_failed_run_but_reported_degraded(self):
  with contextlib.redirect_stdout(io.StringIO()) as out:
   r=m.run(lambda s:{"heads":[{"initialized":True,"failures":1,"stale":False}],"refreshOk":False,"persistent":False})
  self.assertEqual(r,0)
  self.assertIn("保留資料／待補查",out.getvalue())

class IncidentTests(unittest.TestCase):
 def test_persistent_only_once_then_recovery_and_new_incident(self):
  from pathlib import Path
  from tempfile import TemporaryDirectory
  with TemporaryDirectory() as folder,contextlib.redirect_stdout(io.StringIO()):
   p=Path(folder)/"state.json"
   def result(persistent=False):
    return {"heads":[{"initialized":True,"failures":3 if persistent else 0,"stale":False}],"refreshOk":not persistent,"persistent":persistent}
   fetch=lambda s:result(s=="official")
   self.assertEqual(m.run(fetch,p),1)
   self.assertEqual(m.run(fetch,p),0)
   self.assertEqual(m.run(lambda s:result(),p),0)
   self.assertEqual(m.run(fetch,p),1)
 def test_transport_requires_three_natural_runs(self):
  from pathlib import Path
  from tempfile import TemporaryDirectory
  with TemporaryDirectory() as folder,contextlib.redirect_stdout(io.StringIO()):
   p=Path(folder)/"state.json"
   self.assertEqual([m.run(lambda s:None,p) for _ in range(4)],[0,0,1,0])
