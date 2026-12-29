import contextlib,copy,io,unittest
from unittest.mock import patch
import delivery_receipts as d
import scan_youtube as y
import scan_official_news as n
MESSAGE="123456789012345678"
VIDEO="abc1234defg"
CHANNEL="123456789012345679"
GUILD="123456789012345680"
WEBHOOK="123456789012345681"
HOOK="https://discord.com/api/webhooks/"+WEBHOOK+"/"+"x"*40
class Store:
 def __init__(self,state):self.state=copy.deepcopy(state);self.fail_receipt=False
 def load(self):return copy.deepcopy(self.state)
 def save(self,state):
  if self.fail_receipt and state.get("delivery_receipts"):raise y.MonitorError("receipt write failure")
  self.state=copy.deepcopy(state)
class ReceiptTests(unittest.TestCase):
 def setUp(self):
  self.v=y.Video(VIDEO,"影片","2026-12-30T00:00:00+00:00")
  self.dest=y.parse_webhooks(HOOK)[0]
  self.store=Store({"version":1,"channel_id":y.DEFAULT_CHANNEL_ID,"initialized_at":"2026-12-28T00:00:00+00:00","seen_video_ids":[],"pending":[]})
 def scan(self,side_effect):
  with patch.object(y,"fetch_videos",return_value=[self.v]),patch.object(y,"post_discord",side_effect=side_effect) as send,contextlib.redirect_stdout(io.StringIO()):
   try:y.scan(self.store,y.DEFAULT_CHANNEL_ID,[self.dest])
   except y.MonitorError:pass
   return send.call_count
 def test_ambiguous_timeout_never_resends_and_verified_recovery(self):
  self.assertEqual(self.scan(y.MonitorError("timeout")),1)
  self.assertEqual(self.scan(lambda *x:MESSAGE),0)
  state=self.store.load();entry=state["pending"][0]
  self.assertEqual(entry["delivery_claims"],[self.dest.key]);self.assertEqual(entry["delivered_to"],[])
  key,e,target,mid=d.locate_receipt("https://discord.com/channels/"+GUILD+"/"+CHANNEL+"/"+MESSAGE,[(HOOK,self.dest.key)],[(VIDEO,entry)],lambda e:"https://www.youtube.com/watch?v="+VIDEO,lambda u:{"id":MESSAGE,"channel_id":CHANNEL,"webhook_id":WEBHOOK,"embeds":[{"url":"https://www.youtube.com/watch?v="+VIDEO}]},y.MonitorError)
  d.confirm_receipt(state,e,key,target,mid,self.store.save)
  self.assertEqual(self.scan(lambda *x:MESSAGE),0);self.assertEqual(self.store.state["pending"],[])
  self.assertEqual(self.store.state["delivery_receipts"][VIDEO][self.dest.key],MESSAGE)
 def test_rejected_retry_and_ack(self):
  self.assertEqual(self.scan(y.MonitorError("rate limit",http_status=429)),1)
  self.assertNotIn("delivery_claims",self.store.state["pending"][0])
  self.assertEqual(self.scan(lambda *x:MESSAGE),1)
  self.assertEqual(self.store.state["delivery_receipts"][VIDEO][self.dest.key],MESSAGE)
  self.assertEqual(self.scan(lambda *x:MESSAGE),0)
 def test_receipt_storage_failure_no_redelivery_after_restart(self):
  self.store.fail_receipt=True
  self.assertEqual(self.scan(lambda *x:MESSAGE),1)
  self.store.fail_receipt=False
  self.assertEqual(self.scan(lambda *x:MESSAGE),0)
  self.assertEqual(self.store.state["pending"][0]["delivery_claims"],[self.dest.key])
 def test_recovery_mismatch_no_change(self):
  self.scan(y.MonitorError("timeout"))
  st=self.store.load();e=st["pending"][0]
  with self.assertRaises(y.MonitorError):
   d.locate_receipt("https://discord.com/channels/"+GUILD+"/"+CHANNEL+"/"+MESSAGE,[(HOOK,self.dest.key)],[(VIDEO,e)],lambda e:"https://www.youtube.com/watch?v="+VIDEO,lambda u:{"id":MESSAGE,"channel_id":CHANNEL,"webhook_id":WEBHOOK,"embeds":[{"url":"https://wrong.invalid"}]},y.MonitorError)
  self.assertEqual(st,self.store.state)
 def test_official_ambiguous_and_duplicate_merge(self):
  a=n.Article("https://www.wherewindsmeetgame.com/hmt/news/official/test.html","test","summary","2026-12-29")
  state=n.new_state([]);store=Store(state)
  def scan(send):
   with contextlib.redirect_stdout(io.StringIO()):return n.process_scan([a],store,state,[HOOK],send)
  with self.assertRaises(n.MonitorError):scan(lambda *x:(_ for _ in ()).throw(n.MonitorError("timeout")))
  state=store.load();self.assertIn(n.webhook_key(HOOK),state["pending"][a.key]["delivery_claims"])
  scan(lambda *x:self.fail("must not retry"));merged=n.merge_states([state,copy.deepcopy(state)])
  self.assertEqual(merged["pending"][a.key]["delivery_claims"],[n.webhook_key(HOOK)])

class YouTubeMergeTests(unittest.TestCase):
 def test_old_issues_union_and_fail_closed_conflict(self):
  old={"version":1,"channel_id":y.DEFAULT_CHANNEL_ID,"initialized_at":"2026-12-28T00:00:00+00:00","seen_video_ids":[VIDEO],"pending":[]}
  later=copy.deepcopy(old);later["initialized_at"]="2026-12-29T00:00:00+00:00";later["seen_video_ids"]=["abcdefg1234"]
  merged=y.merge_youtube_states([later,old],y.DEFAULT_CHANNEL_ID)
  self.assertEqual(set(merged["seen_video_ids"]),{VIDEO,"abcdefg1234"})
  self.assertEqual(merged["initialized_at"],old["initialized_at"])
  later["seen_video_ids"].append(VIDEO)
  later["pending"]=[y.Video(VIDEO,"test","2026-12-30T00:00:00+00:00").record()]
  with self.assertRaises(y.MonitorError):y.merge_youtube_states([later,old],y.DEFAULT_CHANNEL_ID)
