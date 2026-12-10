import contextlib
import copy
import io
import json
import pathlib
import sys
import unittest

sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
import scan_official_news as m

NEWS='https://discord.com/api/webhooks/123456789012345678/news-token?wait=true'
PVP={'url':'https://discord.com/api/webhooks/123456789012345679/forum-token?wait=true','key':'a'*32,'guild':'111111111111111111','channel':'222222222222222222','webhook_id':'123456789012345679'}
THREAD='333333333333333333'

def article(name='一般更新公告',suffix='example'):
    return m.Article('https://www.wherewindsmeetgame.com/hmt/news/official/'+suffix+'.html',name,'官方摘要','2026-12-10')

def plan(kind,excerpt=''):
    return {'version':1,'kind':kind,'excerpt':excerpt}

class Store:
    def __init__(self,state):
        self.saved=copy.deepcopy(state);self.writes=[];self.fail_claim=False;self.fail_receipt=False
    def save(self,state):
        m.validate_state(state)
        entries=state['pending'].values()
        if self.fail_claim and any(e.get('pvp_sending') for e in entries):
            raise m.MonitorError('claim write failed')
        if self.fail_receipt and any(PVP['key'] in e['delivered_to'] for e in entries):
            raise m.MonitorError('receipt write failed')
        self.saved=copy.deepcopy(state);self.writes.append(copy.deepcopy(state))

class HTTP:
    def __init__(self,html='',result=None,error=None):self.html=html;self.result=result;self.error=error;self.calls=[]
    def request(self,url,service,**kwargs):
        self.calls.append((url,kwargs))
        if self.error:raise self.error
        return self.html.encode()
    def json(self,url,service,**kwargs):
        self.calls.append((url,kwargs))
        if self.error:raise self.error
        return self.result

class ExtractionTests(unittest.TestCase):
    def test_exact_title_with_spacing_and_no_whole_text_classification(self):
        self.assertTrue(m.balance_title('12月11日2.5版本流派平衡調整公告'))
        self.assertTrue(m.balance_title('流派 平衡 調整公告'))
        self.assertFalse(m.balance_title('調整與修復公告'))
        self.assertFalse(m.balance_title('流派平衡討論'))
    def test_modern_heading_keeps_numbered_skill_entries_and_stops_at_same_level(self):
        html='<nav><h4>止戈體驗優化</h4><p>選單雜訊</p></nav><div class="artText"><h4>基礎體驗優化</h4><p>非玩家傷害調整</p><h4>止戈體驗優化</h4><p>1、武學甲調整。</p><h5>輕擊</h5><p>2、武學乙調整。</p><h4>異常問題修復</h4><p>不相關修復</p></div><footer>頁尾</footer>'
        out=m.extract_pvp_sections(html)
        for value in ['武學甲','武學乙','輕擊']:self.assertIn(value,out)
        for value in ['非玩家傷害','不相關修復','選單雜訊','頁尾']:self.assertNotIn(value,out)
    def test_numbered_chapter_and_legacy_strong_paragraphs_are_supported(self):
        html='<div class="artText"><h4>五、提升止戈體驗</h4><p>1.止戈改動</p><h4>六、異常問題修復</h4><p>一般修復</p><p><strong>改善止戈網路</strong></p><p>1.網路甲<br />2.網路乙</p><p><strong>提升止戈體驗</strong></p><p>1.止戈甲<br />2.止戈乙</p><p>〖培養優化〗</p><p>1.裝備培養</p></div>'
        out=m.extract_pvp_sections(html)
        for value in ['止戈改動','網路甲','網路乙','止戈甲','止戈乙']:self.assertIn(value,out)
        for value in ['一般修復','裝備培養']:self.assertNotIn(value,out)
    def test_mentions_negations_and_pve_headings_do_not_route_as_pvp_sections(self):
        for text in ['<p>非止戈玩法中，技能傷害提升。</p>','<h4>非止戈體驗優化</h4><p>內容</p>','<h4>副本體驗優化</h4><p>與止戈活動不同。</p>','<p>下週開放止戈活動</p>','<h4>PvP 與 PvE 平衡調整</h4><p>混合內容</p>','<h4>止戈與副本調整</h4><p>混合內容</p>']:
            self.assertEqual(m.extract_pvp_sections('<div class="artText">'+text+'</div>'),'')
    def test_hidden_and_script_content_are_ignored_and_broken_bodies_are_retried(self):
        html='<div class="artText"><script>止戈體驗優化</script><div hidden><h4>止戈體驗優化</h4><p>隱藏</p></div><h4>一般活動</h4><p>正常</p></div>'
        self.assertEqual(m.extract_pvp_sections(html),'')
        with self.assertRaises(m.MonitorError):m.extract_pvp_sections('<h4>止戈體驗優化</h4><p>站外選單</p>')
    def test_unlabelled_number_reset_does_not_append_next_list(self):
        out=m.extract_pvp_sections('<div class="artText"><p>提升止戈體驗</p><p>1.甲<br>2.乙<br>1.裝備清單</p></div>')
        self.assertIn('乙',out);self.assertNotIn('裝備清單',out)
    def test_routing_fetches_one_body_and_uses_only_explicit_chapters(self):
        http=HTTP('<div class="artText"><h4>提升止戈體驗</h4><p>明確內容</p></div>')
        r=m.route_article(http,article());self.assertEqual(r['kind'],'sections');self.assertEqual(len(http.calls),1)
        self.assertEqual(m.route_article(http,article('流派平衡調整公告'))['kind'],'balance')
        self.assertEqual(m.route_article(HTTP('<div class="artText"><p>非玩家傷害提升。</p></div>'),article())['kind'],'news')
    def test_unavailable_general_body_is_not_silently_classified_but_exact_title_can_link(self):
        http=HTTP(error=m.MonitorError('network'))
        with self.assertRaises(m.MonitorError):m.route_article(http,article())
        with contextlib.redirect_stdout(io.StringIO()):r=m.route_article(http,article('流派平衡調整公告'))
        self.assertEqual(r,plan('balance'))
    def test_forum_payload_is_one_thread_per_article_with_no_mentions_and_bounded_text(self):
        a=article();payload=m.pvp_payload(a,plan('sections',m.clip('⚔️'*4000,3200)))
        self.assertTrue(payload['thread_name'].endswith('｜止戈調整'));self.assertEqual(payload['allowed_mentions'],{'parse':[]})
        self.assertEqual(payload['embeds'][0]['url'],a.url)
        self.assertLessEqual(len(payload['embeds'][0]['description'].encode('utf-16-le'))//2,3800)
        self.assertIn('【測試】',m.pvp_payload(a,plan('balance'),test=True)['thread_name'])
    def test_pvp_target_requires_a_single_original_hook_and_confirms_metadata(self):
        result={'type':1,'id':PVP['webhook_id'],'guild_id':PVP['guild'],'channel_id':PVP['channel']}
        http=HTTP(result=result)
        with contextlib.redirect_stdout(io.StringIO()):target=m.pvp_target(http,PVP['url'])
        self.assertEqual(target['url'],PVP['url']);self.assertEqual(target['channel'],PVP['channel'])
        for value in [PVP['url']+'&thread_id='+THREAD,PVP['url']+'\n'+NEWS,'https://evil.test/webhook']:
            with self.assertRaises(m.MonitorError):m.pvp_target(http,value)
        with contextlib.redirect_stdout(io.StringIO()):self.assertIsNone(m.pvp_target(http,''))
    def test_forum_send_rejects_a_plain_channel_response(self):
        http=HTTP(result={'id':THREAD,'channel_id':PVP['channel']})
        with self.assertRaises(m.MonitorError):m.send_pvp(http,PVP,article(),plan('balance'))
        http.result={'id':THREAD,'channel_id':THREAD};m.send_pvp(http,PVP,article(),plan('balance'))
        self.assertIn('thread_name',http.calls[-1][1]['payload'])

class QueueTests(unittest.TestCase):
    def setUp(self):self.old=article('歷史公告','old');self.state=m.new_state([self.old]);self.sent=[];self.forum_sent=[];self.store=Store(self.state)
    def scan(self,articles,route=lambda a:plan('news'),forum=PVP,send_forum=None):
        def news(url,a):self.sent.append(a.key)
        def pvp(target,a,r):self.forum_sent.append(a.key)
        with contextlib.redirect_stdout(io.StringIO()):return m.process_scan(articles,self.store,self.state,[NEWS],news,route=route,forum=forum,send_forum=send_forum or pvp)
    def test_baseline_and_existing_history_are_never_backfilled_to_new_forum(self):
        calls=[];self.scan([self.old],route=lambda a:calls.append(a))
        self.assertEqual(calls,[]);self.assertEqual(self.sent,[]);self.assertEqual(self.forum_sent,[])
        store=Store(None)
        with contextlib.redirect_stdout(io.StringIO()):m.process_scan([self.old],store,None,[NEWS],lambda *a:self.fail('must not send'),route=lambda a:self.fail('must not fetch'))
        self.assertIn(self.old.key,store.saved['seen'])
    def test_balance_only_forum_general_only_news_and_sections_both(self):
        balance=article('流派平衡調整公告','balance');general=article('活動','general');mixed=article('更新','mixed')
        lookup={balance.key:plan('balance'),general.key:plan('news'),mixed.key:plan('sections','提升止戈體驗\n內容')}
        self.scan([self.old,balance,general,mixed],route=lambda a:lookup[a.key])
        self.assertCountEqual(self.sent,[general.key,mixed.key]);self.assertCountEqual(self.forum_sent,[balance.key,mixed.key])
        self.assertEqual(self.state['pending'],{});self.scan([self.old,balance,general,mixed],route=lambda a:self.fail('already seen'))
        self.assertEqual(len(self.sent),2);self.assertEqual(len(self.forum_sent),2)
    def test_missing_forum_keeps_pvp_pending_without_blocking_news_or_repeating_successful_channel(self):
        mixed=article('綜合更新');calls=[]
        self.scan([self.old,mixed],route=lambda a:(calls.append(a.key) or plan('sections','提升止戈體驗\n內容')),forum=None)
        self.assertEqual(self.sent,[mixed.key]);self.assertIn(mixed.key,self.state['pending']);self.assertNotIn(mixed.key,self.state['seen'])
        self.scan([self.old,mixed],route=lambda a:self.fail('snapshot already stored'))
        self.assertEqual(self.sent,[mixed.key]);self.assertEqual(self.forum_sent,[mixed.key]);self.assertEqual(len(calls),1)
    def test_known_rejection_releases_forum_claim_while_news_receipt_survives(self):
        a=article();
        def reject(*args):raise m.HTTPRequestError('Discord HTTP 400',400)
        with self.assertRaises(m.MonitorError):self.scan([self.old,a],route=lambda a:plan('sections','止戈優化\n內容'),send_forum=reject)
        self.assertNotIn('pvp_sending',self.store.saved['pending'][a.key]);self.assertEqual(self.sent,[a.key])
        self.state=copy.deepcopy(self.store.saved);self.scan([self.old,a]);self.assertEqual(self.sent,[a.key]);self.assertEqual(self.forum_sent,[a.key])
    def test_ambiguous_forum_post_and_failed_receipt_never_create_a_second_thread(self):
        a=article()
        def ambiguous(*args):self.forum_sent.append(a.key);raise m.MonitorError('timeout')
        with self.assertRaises(m.MonitorError):self.scan([self.old,a],route=lambda a:plan('balance'),send_forum=ambiguous)
        self.state=copy.deepcopy(self.store.saved);self.scan([self.old,a]);self.assertEqual(self.forum_sent,[a.key]);self.assertEqual(self.state['pending'][a.key]['pvp_sending'],PVP['key'])
        self.setUp();self.store.fail_receipt=True
        with self.assertRaises(m.MonitorError):self.scan([self.old,a],route=lambda a:plan('balance'))
        self.state=copy.deepcopy(self.store.saved);self.scan([self.old,a]);self.assertEqual(self.forum_sent,[a.key]);self.assertIn('pvp_sending',self.state['pending'][a.key])
    def test_failed_claim_write_prevents_post_and_does_not_leave_a_false_in_memory_claim(self):
        self.store.fail_claim=True;a=article()
        with self.assertRaises(m.MonitorError):self.scan([self.old,a],route=lambda a:plan('balance'))
        self.assertEqual(self.forum_sent,[]);self.assertNotIn('pvp_sending',self.state['pending'][a.key])
    def test_body_failure_keeps_unknown_route_and_does_not_block_other_articles(self):
        a=article('讀取失敗','bad');b=article('正常','good')
        def router(x):
            if x.key==a.key:raise m.MonitorError('body missing')
            return plan('news')
        with self.assertRaises(m.MonitorError):self.scan([self.old,a,b],route=router)
        self.assertEqual(self.sent,[b.key]);self.assertTrue(self.state['pending'][a.key]['routing_pending']);self.assertIn(b.key,self.state['seen'])
    def test_upgrade_preserves_legacy_pending_recipient_receipts(self):
        a=article();self.state['pending'][a.key]={'article':m.asdict(a),'delivered_to':[m.webhook_key(NEWS)]}
        self.scan([self.old,a],route=lambda a:self.fail('legacy route must remain'))
        self.assertEqual(self.sent,[]);self.assertEqual(self.forum_sent,[]);self.assertIn(a.key,self.state['seen'])
    def test_duplicate_state_merge_preserves_routing_claims_and_source_data(self):
        a=article();self.state['pending'][a.key]={'article':m.asdict(a),'delivered_to':[m.webhook_key(NEWS)],'routing':plan('sections','止戈優化\n內容'),'pvp_sending':PVP['key']}
        before=copy.deepcopy(self.state);merged=m.merge_states([m.new_state([self.old]),self.state]);self.assertEqual(self.state,before);self.assertEqual(merged['pending'],self.state['pending'])
        other=copy.deepcopy(self.state);other['pending'][a.key]['routing']=plan('balance')
        with self.assertRaises(m.MonitorError):m.merge_states([self.state,other])
    def test_recovery_checks_saved_content_and_acknowledges_without_posting(self):
        a=article();routing=plan('balance','止戈體驗優化\n官方內容')
        self.state['pending'][a.key]={'article':m.asdict(a),'delivered_to':[],'routing':routing,'pvp_sending':PVP['key']}
        payload=m.pvp_payload(a,routing);message={'webhook_id':PVP['webhook_id'],'channel_id':THREAD,'content':payload['content'],'embeds':payload['embeds']}
        http=HTTP(result=message);m.recover_pvp(http,self.store,self.state,PVP,'https://discord.com/channels/'+PVP['guild']+'/'+THREAD+'/'+THREAD)
        self.assertNotIn('pvp_sending',self.state['pending'][a.key]);self.assertIn(PVP['key'],self.state['pending'][a.key]['delivered_to']);self.assertNotIn('method',http.calls[0][1])
        self.scan([self.old,a]);self.assertEqual(self.forum_sent,[])
    def test_corrupt_routing_is_rejected_without_resetting_original_state(self):
        a=article();self.state['pending'][a.key]={'article':m.asdict(a),'delivered_to':[],'routing':plan('wrong')}
        with self.assertRaises(m.MonitorError):m.validate_state(self.state)
        self.assertIn(a.key,self.state['pending'])

if __name__=='__main__':unittest.main()
