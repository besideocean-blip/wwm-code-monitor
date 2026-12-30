import copy,json,pathlib,sys,unittest
from unittest import mock
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
import official_dispatch as shared
import scan_official_news as m
from test_official_news import article,Store,HTTP,NEWS,PVP,THREAD
class DispatchTests(unittest.TestCase):
 def test_shared_cases(self):
  for c in json.loads(pathlib.Path('official-dispatch-cases.json').read_text()):
   if 'title' in c:self.assertEqual(shared.route_title(c['title']),c['kind'],c)
   else:self.assertEqual(shared.combat_heading(c['heading']),c['combat'],c)
 def test_product_route_skips_general_only_when_product_monitor_covers_source(self):
  a=article('全新套裝即將上架');h=HTTP('<div class="artText"><p>套裝介紹。</p></div>')
  self.assertEqual(m.route_article(h,a)['kind'],'product')
  state=m.new_state([article('old','old')]);store=Store(state)
  m.process_scan([a],store,state,[NEWS],lambda *x:self.fail('must not send'),route=lambda a:m.route_article(h,a))
  self.assertIn(a.key,state['seen']);self.assertNotIn(a.key,state['pending'])
  mixed=HTTP('<div class="artText"><h4>流派平衡調整</h4><p>無名劍法傷害提升。</p></div>')
  self.assertEqual(m.route_article(mixed,a)['kind'],'sections')
 def test_metadata_uses_confirmed_version_and_explicit_effective_date_only(self):
  a=article('12月25日2.5.2版本流派平衡調整公告')
  r={'version':3,'kind':'balance','excerpt':'PVE 與 PVP 調整，2027年1月1日生效。','dispatch_contract':1}
  meta=m.combat_metadata(a,r)
  self.assertEqual(meta,{'server':'國際服（台港澳）','version':'2.5.2','mode':'PVE／PVP','effective':'2027-01-01'})
  self.assertIn('未明示',m.combat_metadata(article(),{'excerpt':''})['effective'])
 def test_targets_validate_without_posts_and_reject_same_destination(self):
  info={'type':1,'id':'123456789012345678','guild_id':'111111111111111111','channel_id':'999999999999999999'}
  h=HTTP(result=info);out=m.verify_general_targets(h,[NEWS],None)
  self.assertEqual(out[m.webhook_key(NEWS)]['channel'],info['channel_id'])
  self.assertEqual(h.calls[0][1],{})
  with self.assertRaises(m.MonitorError):m.verify_general_targets(h,[NEWS,NEWS],None)
  h.result={**info,'channel_id':'1504172855921868880'}
  with self.assertRaises(m.MonitorError):m.verify_general_targets(h,[NEWS],None)
class RevisionTests(unittest.TestCase):
 def setUp(self):
  self.a=article();self.state=m.new_state([self.a]);self.store=Store(self.state)
  self.t=m.webhook_key(NEWS);self.mid='123456789012345688';self.channel='999999999999999999'
  self.target={'url':NEWS,'channel':self.channel,'thread':'','guild':'1'*18,'webhook_id':'123456789012345678'}
  self.state['delivery_receipts']={self.a.key:{self.t:self.mid}}
 def http(self,body,fail_edit=None,post_error=False):
  a=self.a;mid=self.mid;target=self.target
  class Fake:
   def __init__(self):self.calls=[]
   def request(self,*x,**y):return ('<div class="artText"><h4>公告</h4><p>'+body+'</p></div>').encode()
   def json(self,url,service,**kw):
    method=kw.get('method','GET');self.calls.append(method)
    base={'id':mid,'channel_id':target['channel'],'webhook_id':target['webhook_id']}
    if method=='GET':
     return {**base,'content':'原文','embeds':[{'url':a.url}]}
    if method=='PATCH':
     if fail_edit:raise m.HTTPRequestError('拒絕編輯',fail_edit)
     return {**base,**kw['payload']}
    if post_error:raise m.MonitorError('結果未確認')
    return {**base,'id':'123456789012345699'}
  return Fake()
 def run_revision(self,h):m.reconcile_recent_revisions(h,self.store,self.state,[self.a],{self.t:self.target},None)
 def test_baseline_then_revision_edits_original_once_and_restored_content_is_not_reposted(self):
  first=self.http('原始公告');self.run_revision(first);self.assertEqual(first.calls,[])
  revised=self.http('更新公告：時間修訂');self.run_revision(revised);self.assertEqual(revised.calls,['GET','PATCH'])
  again=self.http('更新公告：時間修訂');self.run_revision(again);self.assertEqual(again.calls,[])
  self.run_revision(first);self.assertEqual(first.calls,[])
 def test_known_edit_denial_sends_only_one_increment_not_full_original(self):
  self.run_revision(self.http('基準'))
  revised=self.http('新段落',403)
  self.run_revision(revised);self.assertEqual(revised.calls,['GET','PATCH','POST'])
  self.run_revision(revised);self.assertEqual(revised.calls,['GET','PATCH','POST'])
 def test_ambiguous_increment_claim_is_not_retried(self):
  self.run_revision(self.http('基準'))
  revised=self.http('新段落',403,True);self.run_revision(revised)
  self.assertEqual(revised.calls,['GET','PATCH','POST'])
  self.run_revision(revised);self.assertEqual(revised.calls,['GET','PATCH','POST'])
  row=self.state['revision_watch'][self.a.key];self.assertEqual(row['pending']['delivery_claims'],[self.t])
 def test_historical_seen_without_receipt_never_sends_or_edits(self):
  self.state.pop('delivery_receipts');self.run_revision(self.http('基準'))
  changed=self.http('更新');self.run_revision(changed);self.assertEqual(changed.calls,[])
 def test_wrong_message_not_overwritten(self):
  self.run_revision(self.http('基準'))
  fake=self.http('更新')
  fake.json=lambda *a,**k:{'id':self.mid,'channel_id':self.channel,'webhook_id':'0'*18,'embeds':[{'url':self.a.url}]}
  self.run_revision(fake);self.assertIn('pending',self.state['revision_watch'][self.a.key])
 def test_image_only_not_treated_as_new_material_revision(self):
  self.run_revision(self.http('基準'))
  h=HTTP('<div class="artText"><img src="poster.png"></div>')
  self.run_revision(h);self.assertNotIn('pending',self.state['revision_watch'][self.a.key])
 def test_manifest_fingerprint_reuses_archive_and_avoids_repeat_official_fetch(self):
  h=self.http('基準');calls=[]
  h.request=lambda *a,**k:(calls.append('GET'),b'<div class="artText"><p>baseline text</p></div>')[1]
  manifest={self.a.url:{'fingerprint':'a'*64,'general':True}}
  m.reconcile_recent_revisions(h,self.store,self.state,[self.a],{self.t:self.target},None,manifest)
  m.reconcile_recent_revisions(h,self.store,self.state,[self.a],{self.t:self.target},None,manifest)
  m.reconcile_recent_revisions(h,self.store,self.state,[self.a],{self.t:self.target},None,{})
  self.assertEqual(calls,['GET'])
 def test_new_completed_forum_post_retains_mapping_and_parts(self):
  a=article('流派平衡調整公告','forum-new')
  state=m.new_state([article('old','old')]);store=Store(state)
  routing={'version':3,'kind':'balance','excerpt':'','dispatch_contract':1}
  def finish(target,article,r,entry,save):entry['pvp_part_ids']=[THREAD];save()
  m.process_scan([a],store,state,[NEWS],lambda *x:self.fail('no general'),route=lambda a:routing,forum=PVP,send_forum=lambda *x:{'id':THREAD,'channel_id':THREAD},finish_forum=finish)
  self.assertIn(a.key,state['seen']);self.assertEqual(state['pvp_history'][m.backfill_key('automatic',a.url)]['message_id'],THREAD)
  self.assertEqual(next(iter(state['forum_updates'].values()))['pvp_part_ids'],[THREAD])
  m.validate_state(state)
 def test_index_rejects_wrong_source_and_bad_fingerprint(self):
  h=HTTP(result={'source':'official','version':1,'items':[{'url':self.a.url,'general':True,'fingerprint':'a'*64}]})
  self.assertEqual(m.fetch_dispatch_index(h)[self.a.url]['fingerprint'],'a'*64)
  h.result['items'][0]['fingerprint']='invalid'
  self.assertEqual(m.fetch_dispatch_index(h),{})
 def test_partial_general_recipient_failure_does_not_block_other_or_forum(self):
  a=article('綜合公告','two-targets');state=m.new_state([article('old','old')]);store=Store(state)
  second='https://discord.com/api/webhooks/123456789012345679/second?wait=true';calls=[];forum=[]
  def send(url,a):
   calls.append(url)
   if url==NEWS:raise m.HTTPRequestError('明確拒絕',403)
   return '123456789012345678'
  with self.assertRaises(m.MonitorError):
   m.process_scan([a],store,state,[NEWS,second],send,route=lambda a:{'version':1,'kind':'sections','excerpt':'止戈改善'},forum=PVP,send_forum=lambda *a:forum.append(1))
  self.assertCountEqual(calls,[NEWS,second]);self.assertEqual(forum,[1])
  self.assertIn(m.webhook_key(second),state['pending'][a.key]['delivered_to'])
  self.assertNotIn(a.key,state['seen'])
  m.process_scan([a],store,state,[NEWS,second],lambda url,a:'123456789012345679',route=lambda a:self.fail('saved plan'),forum=PVP,send_forum=lambda *a:self.fail('must not duplicate'))
  self.assertIn(a.key,state['seen'])
 def test_wrong_configured_forum_rejected_before_send(self):
  result={'type':1,'id':PVP['webhook_id'],'guild_id':PVP['guild'],'channel_id':PVP['channel']}
  with self.assertRaises(m.MonitorError):m.pvp_target(HTTP(result=result),PVP['url'],strict=True)
 def test_ambiguous_revision_recovery_requires_same_fingerprint_and_does_not_post(self):
  self.run_revision(self.http('基準'))
  revised=self.http('修訂',403,True);self.run_revision(revised)
  entry=self.state['revision_watch'][self.a.key]['pending'];digest=entry['digest']
  url='https://discord.com/channels/'+self.target['guild']+'/'+self.channel+'/'+self.mid
  def receipt(tag):
   p=m.general_revision_payload(self.a,entry['date'],increment=True,digest=tag)
   return {**p,'id':self.mid,'channel_id':self.channel,'webhook_id':self.target['webhook_id']}
  wrong=HTTP(result=receipt('b'*64))
  with self.assertRaises(m.MonitorError):m.recover_revision_notification(wrong,self.store,self.state,{self.t:self.target},url)
  exact=HTTP(result=receipt(digest));m.recover_revision_notification(exact,self.store,self.state,{self.t:self.target},url)
  self.assertEqual(entry['delivered_to'],[self.t]);self.assertNotIn('delivery_claims',entry)
  self.assertTrue(all(not c[1] for c in exact.calls))
