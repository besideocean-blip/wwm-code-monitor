import contextlib
import copy
import io
import json
import pathlib
import sys
import unittest
from unittest import mock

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
        self.assertEqual(r,{'version':3,'kind':'balance','excerpt':''})
    def test_image_only_body_detected_without_mistaking_hidden_or_external_images(self):
        html = '<div class="artText"><h4></h4><p><img src="https://r.res.easebar.com/poster.png" alt="繁中"></p></div>'
        with self.assertRaises(m.ImageOnlyArticle):
            m.route_article(HTTP(html), article())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(m.route_article(HTTP(html), article('流派平衡調整公告')),
                             {'version': 3, 'kind': 'balance', 'excerpt': ''})
        for html in ('<img src="banner.png"><div class="artText"></div>',
                     '<div class="artText"><img src="hidden.png" hidden></div>',
                     '<div class="artText"><div hidden><img src="hidden.png"></div></div>',
                     '<div class="artText"><img src="data:image/png;base64,abc"></div>'):
            with self.assertRaises(m.MonitorError) as ctx:
                m.route_article(HTTP(html), article())
            self.assertNotIsInstance(ctx.exception, m.ImageOnlyArticle)
    def test_image_with_visible_combat_text_uses_normal_routing(self):
        html = '<div class="artText"><img src="poster.png"><h4>戰鬥調整</h4><p>官方內容</p></div>'
        self.assertEqual(m.route_article(HTTP(html), article())['kind'], 'sections')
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
        def news(url,a):self.sent.append(a.key);return "123456789012345678"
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
    def test_image_news_sent_once_then_combat_routing_retried_without_redelivery(self):
        image = article('圖片公告', 'image')
        other = article('正常公告', 'normal')
        def router(a):
            if a.key == image.key:
                raise m.ImageOnlyArticle('image')
            return plan('news')
        result = self.scan([self.old, image, other], route=router)
        self.assertIn('圖片公告已送一般公告', result)
        self.assertCountEqual(self.sent, [image.key, other.key])
        self.assertEqual(self.forum_sent, [])
        self.assertTrue(self.store.saved['pending'][image.key]['routing_pending'])
        self.assertEqual(self.store.saved['pending'][image.key]['delivered_to'], [m.webhook_key(NEWS)])
        self.state = copy.deepcopy(self.store.saved)
        self.scan([self.old, image, other], route=router)
        self.assertCountEqual(self.sent, [image.key, other.key])
        self.state = copy.deepcopy(self.store.saved)
        self.scan([self.old, image, other], route=lambda a:plan('sections', '官方戰鬥調整'))
        self.assertCountEqual(self.sent, [image.key, other.key])
        self.assertEqual(self.forum_sent, [image.key])
        self.assertIn(image.key, self.state['seen'])
        self.assertEqual(self.state['pending'], {})
    def test_image_news_delivery_failure_stays_a_real_error(self):
        a = article('圖片公告')
        def route(a): raise m.ImageOnlyArticle('image')
        def send(*args): raise m.MonitorError('Discord failed')
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(m.MonitorError):
            m.process_scan([self.old, a], self.store, self.state, [NEWS], send, route=route)
        self.assertEqual(self.store.saved['pending'][a.key]['delivered_to'], [])
        self.assertTrue(self.store.saved['pending'][a.key]['routing_pending'])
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

class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.old=article('歷史一般公告','old')
        self.a=article('流派平衡調整公告','historical')
        self.articles=[self.old,self.a]
        self.state=m.new_state(self.articles)
        self.store=Store(self.state)
        self.request={'request_id':'historical-v1','url':self.a.url}
        self.http=HTTP('<div class="artText"><h4>提升止戈體驗</h4><p>1.官方止戈調整。</p><h4>止戈天賦與定音改良</h4><p>1.官方定音改良。</p><h4>其他調整</h4><p>無關內容</p></div>')
        self.news=[];self.posts=[]
    def queue(self,requests=None):
        with contextlib.redirect_stdout(io.StringIO()):return m.queue_pvp_backfills(self.http,self.articles,self.store,self.state,requests or [self.request])
    def scan(self,send=None):
        def post(target,a,r):
            self.posts.append(a.key)
            return {'id':THREAD,'channel_id':THREAD}
        with contextlib.redirect_stdout(io.StringIO()):return m.process_scan(self.articles,self.store,self.state,[NEWS],lambda url,a:(self.news.append(a.key) or "123456789012345678"),route=lambda a:self.fail('historical snapshot must not be re-fetched'),forum=PVP,send_forum=send or post,finish_forum=lambda *args:None)
    def test_explicit_history_is_forum_only_and_keeps_the_original_seen_baseline(self):
        before=copy.deepcopy(self.state['seen']);self.assertEqual(self.queue(),1)
        self.assertEqual(self.queue(),0);self.assertEqual(len(self.http.calls),1)
        key=m.backfill_key('historical-v1',self.a.url);self.assertIn(key,self.state['pending']);self.assertEqual(self.state['seen'],before)
        self.scan();self.assertEqual(self.news,[]);self.assertEqual(self.posts,[self.a.key]);self.assertEqual(self.state['seen'],before)
        history=self.state['pvp_history'][key];self.assertEqual(history['thread_id'],THREAD);self.assertEqual(history['url'],self.a.url)
        self.state=m.merge_states([m.new_state(self.articles),copy.deepcopy(self.store.saved)])
        self.assertEqual(self.queue(),0);self.scan();self.assertEqual(self.posts,[self.a.key])
    def test_scoped_digest_uses_only_requested_date_and_displays_that_adjustment_date(self):
        html='<div class="artText"><h4>2.0版本調整與修復公告（8月14日）</h4><h5>提升止戈體驗</h5><p>八月內容</p><h4>2.0版本調整與修復公告（7月23日）</h4><h5>提升止戈體驗</h5><p>七月內容</p><h4>更早版本</h4><h5>提升止戈體驗</h5><p>更早內容</p></div>'
        self.http.html=html;self.a=article('2.0版本調整與修復公告（8月14日）','historical');self.articles=[self.old,self.a]
        spec={**self.request,'title':'2.0版本調整與修復公告（7月23日）','section_title':'2.0版本調整與修復公告（7月23日）','section_date':'2026-07-23'}
        self.queue([spec]);entry=next(iter(self.state['pending'].values()));routing=entry['routing']
        self.assertIn('七月內容',routing['excerpt']);self.assertNotIn('八月內容',routing['excerpt']);self.assertNotIn('更早內容',routing['excerpt'])
        payload=m.pvp_payload(m.Article(**entry['article']),routing)
        self.assertIn('7月23日',payload['thread_name']);self.assertEqual(payload['embeds'][0]['fields'][0],{'name':'本次調整日期','value':'2026/07/23','inline':True})
        self.scan();self.assertEqual(self.news,[])
    def test_missing_scope_and_non_pvp_article_are_not_silently_posted(self):
        with self.assertRaises(m.MonitorError):self.queue([{**self.request,'section_title':'不存在的日期'}])
        self.assertEqual(self.state['pending'],{})
        self.a=article('一般公告','historical');self.articles=[self.old,self.a];self.http.html='<div class="artText"><p>一般內容</p></div>'
        with self.assertRaises(m.MonitorError):self.queue()
        self.assertEqual(self.state['pending'],{})
    def test_history_ambiguous_send_keeps_claim_and_never_reposts_on_next_scan(self):
        self.queue()
        def uncertain(target,a,r):self.posts.append(a.key);raise m.MonitorError('timeout')
        with self.assertRaises(m.MonitorError):self.scan(uncertain)
        self.state=copy.deepcopy(self.store.saved);self.scan();self.assertEqual(self.posts,[self.a.key]);self.assertEqual(self.news,[])
        self.assertTrue(next(iter(self.state['pending'].values()))['pvp_sending'])
    def test_history_recovery_uses_original_snapshot_then_records_completed_history(self):
        self.queue();key=next(iter(self.state['pending']));entry=self.state['pending'][key];entry['pvp_sending']=PVP['key']
        payload=m.pvp_payload(m.Article(**entry['article']),entry['routing'])
        message={'webhook_id':PVP['webhook_id'],'channel_id':THREAD,'content':payload['content'],'embeds':payload['embeds']}
        http=HTTP(result=message)
        m.recover_pvp(http,self.store,self.state,PVP,'https://discord.com/channels/'+PVP['guild']+'/'+THREAD+'/'+THREAD)
        self.scan();self.assertEqual(self.posts,[]);self.assertEqual(self.news,[]);self.assertIn(key,self.state['pvp_history']);self.assertEqual(self.queue(),0)
    def test_duplicate_states_preserve_completed_history_and_do_not_revive_old_pending(self):
        self.queue();pending=copy.deepcopy(self.state);self.scan();completed=copy.deepcopy(self.state)
        merged=m.merge_states([pending,completed]);self.assertEqual(merged['pending'],{});self.assertEqual(merged['pvp_history'],completed['pvp_history'])
        original=copy.deepcopy(completed)
        next(iter(completed['pvp_history'].values()))['thread_id']='444444444444444444'
        with self.assertRaises(m.MonitorError):m.merge_states([completed,original])
    def test_improvement_heading_is_captured_and_backfill_keys_remain_separate_from_source_keys(self):
        self.queue();key=next(iter(self.state['pending']));self.assertNotEqual(key,self.a.key)
        self.assertIn('官方定音改良',self.state['pending'][key]['routing']['excerpt'])
        self.assertIn('其他調整',self.state['pending'][key]['routing']['excerpt'])


class CombatForumTests(unittest.TestCase):
    def setUp(self):
        self.a=article('2.0版本調整與修復公告（8月14日）')
        self.html='<div class="artText"><h4>2.0版本調整與修復公告（8月14日）</h4><h5>流派平衡調整</h5><p>較新內容</p><h4>2.0版本調整與修復公告（7月23日）</h4><p>【流派平衡調整】</p><p>提升基礎體驗</p><p>1.對非玩家單位的傷害調整。</p><p>鳴金·虹流派</p><p>1.流派調整。</p><p>改善止戈網路</p><p>1.網路調整。</p><p>提升止戈體驗</p><p>1.體驗調整。</p><p>【改善養成】</p><p>不屬本章的裝備。</p></div>'
        self.spec={'revision':'format-v2','history_request_id':'original-v1','url':self.a.url,'title':'7月23日2.0版本流派平衡調整公告','section_title':'2.0版本調整與修復公告（7月23日）','section_date':'2026-07-23'}
        self.state=m.new_state([self.a])
        self.state['pvp_history']={m.backfill_key('original-v1',self.a.url):{'request_id':'original-v1','url':self.a.url,'title':self.a.title,'sent_at':'2026-12-10T12:00:00+00:00','guild_id':PVP['guild'],'thread_id':THREAD,'message_id':THREAD}}
        self.store=Store(self.state)

    def test_general_announcement_includes_flow_and_pve_without_whole_text_guessing(self):
        body=m.extract_combat_sections(self.html,within_heading=self.spec['section_title'])
        for text in ['非玩家','流派調整','網路調整','體驗調整']:self.assertIn(text,body)
        for text in ['較新內容','不屬本章的裝備']:self.assertNotIn(text,body)
        self.assertIn('### **改善止戈網路**',body)
        self.assertIn('### **提升止戈體驗**',body)
        self.assertEqual(m.extract_combat_sections('<div class="artText"><h4>活動介紹</h4><p>止戈與流派玩家皆可參加。</p></div>'),'')
        out=m.extract_combat_sections('<div class="artText"><h4>副本體驗優化</h4><p>副本調整。</p><h4>活動</h4><p>送獎勵。</p></div>')
        self.assertIn('副本調整',out);self.assertNotIn('送獎勵',out)

    def test_long_body_survives_utf16_chunking_and_has_real_markdown_headings(self):
        text='## **改善止戈網路**\n\n'+('測試⚔️內容。'*1200)+'\n\n## **提升止戈體驗**\n\n末段資料。'
        routing={'version':2,'kind':'sections','excerpt':text,'section_date':'2026-07-23'}
        chunks=m.forum_chunks(self.a,routing)
        self.assertTrue(all(len(c.encode('utf-16-le'))//2<=1850 for c in chunks))
        all_text=''.join(chunks).replace('⚔️ **台港澳官方流派與戰鬥調整**','')
        self.assertEqual(''.join(all_text.split()),''.join(text.split()))
        payload=m.pvp_payload(self.a,routing)
        self.assertIn('7月23日2.0版本流派平衡調整公告',payload['thread_name'])
        self.assertNotIn('測試⚔️內容',payload['embeds'][0]['description'])

    def test_existing_tag_is_applied_when_creating_future_thread(self):
        target={**PVP,'tags':['444444444444444444']}
        http=HTTP(result={'id':THREAD,'channel_id':THREAD})
        m.send_pvp(http,target,self.a,{'version':2,'kind':'sections','excerpt':'## **流派調整**\n\n內容'})
        self.assertEqual(http.calls[0][1]['payload']['applied_tags'],target['tags'])

    def test_bot_reads_named_tag_from_verified_forum_without_printing_token(self):
        target=copy.deepcopy(PVP)
        http=HTTP(result={'id':PVP['channel'],'guild_id':PVP['guild'],'type':15,'available_tags':[{'id':'444444444444444444','name':'更新情報'}]})
        output=io.StringIO()
        with contextlib.redirect_stdout(output):m.forum_bot_settings(http,target,'private-test-token')
        self.assertEqual(target['tags'],['444444444444444444']);self.assertNotIn('private-test-token',output.getvalue())
        bad=HTTP(result={'id':PVP['channel'],'guild_id':'999999999999999999','type':15})
        with self.assertRaises(m.MonitorError):m.forum_bot_settings(bad,copy.deepcopy(PVP),'private-test-token')

    def live_http(self, *, ambiguous=False):
        parent=self
        class LiveHTTP(HTTP):
            def __init__(self):super().__init__(parent.html);self.next_id=444444444444444444
            def json(self,url,service,**kwargs):
                self.calls.append((url,kwargs))
                if kwargs.get('method')=='POST':
                    if ambiguous:raise m.MonitorError('timeout after POST')
                    self.next_id+=1
                    return {'id':str(self.next_id),'channel_id':THREAD}
                return {'id':THREAD,'channel_id':THREAD,'webhook_id':PVP['webhook_id'],'content':kwargs.get('payload',{}).get('content','')}
        return LiveHTTP()

    def refresh(self,http):
        original=m.route_article
        def legacy(*args,**kwargs):return {**original(*args,**kwargs),'version':2}
        with mock.patch.object(m,'route_article',side_effect=legacy), contextlib.redirect_stdout(io.StringIO()):
            m.refresh_forum_posts(http,self.store,self.state,PVP,[self.a],[self.spec])

    def test_refresh_edits_existing_message_once_and_preserves_history_and_baseline(self):
        before=copy.deepcopy(self.state);http=self.live_http();self.refresh(http)
        self.assertEqual(self.state['seen'],before['seen']);self.assertEqual(self.state['pvp_history'],before['pvp_history'])
        patch=[c for c in http.calls if c[1].get('method')=='PATCH']
        self.assertEqual(len(patch),1);self.assertIn('/messages/'+THREAD,patch[0][0]);self.assertIn('非玩家',patch[0][1]['payload']['content'])
        self.assertFalse(any(c[1].get('method')=='POST' for c in http.calls))
        calls=len(http.calls);self.refresh(http);self.assertEqual(len(http.calls),calls)
        merged=m.merge_states([m.new_state([self.a]),self.state]);self.assertEqual(merged['forum_updates'],self.state['forum_updates'])

    def test_ambiguous_followup_never_creates_a_duplicate_thread_or_segment(self):
        self.html=self.html.replace('1.流派調整。','1.流派調整。'*1000)
        http=self.live_http(ambiguous=True)
        with self.assertRaises(m.MonitorError):self.refresh(http)
        self.state=copy.deepcopy(self.store.saved)
        with self.assertRaises(m.MonitorError):self.refresh(http)
        posts=[c for c in http.calls if c[1].get('method')=='POST']
        self.assertEqual(len(posts),1);self.assertIn('thread_id='+THREAD,posts[0][0]);self.assertNotIn('thread_name',posts[0][1]['payload'])
        self.assertEqual(next(iter(self.state['forum_updates'].values()))['pvp_part_sending'],1)

    def test_explicit_followup_rejection_is_retryable_and_keeps_opening_receipt(self):
        routing={'version':2,'kind':'sections','excerpt':'## **流派調整**\n\n'+('內容。'*1500)}
        entry={'pvp_message':{'guild_id':PVP['guild'],'thread_id':THREAD,'message_id':THREAD}}
        http=HTTP(error=m.HTTPRequestError('rate limited',429));saved=[]
        with self.assertRaises(m.MonitorError):m.send_forum_parts(http,PVP,self.a,routing,entry,lambda:saved.append(copy.deepcopy(entry)))
        self.assertNotIn('pvp_part_sending',entry);self.assertEqual(entry['pvp_part_ids'],[THREAD])
        live=self.live_http();m.send_forum_parts(live,PVP,self.a,routing,entry,lambda:None)
        self.assertEqual(len(entry['pvp_part_ids']),len(m.forum_chunks(self.a,routing)))
        count=len(live.calls);m.send_forum_parts(live,PVP,self.a,routing,entry,lambda:None);self.assertEqual(len(live.calls),count)

    def test_followup_recovery_acknowledges_exact_snapshot_then_resumes(self):
        self.html=self.html.replace('1.流派調整。','1.流派調整。'*1000)
        with self.assertRaises(m.MonitorError):self.refresh(self.live_http(ambiguous=True))
        self.state=copy.deepcopy(self.store.saved)
        entry=next(iter(self.state['forum_updates'].values()));index=entry['pvp_part_sending']
        content=m.forum_chunks(m.Article(**entry['article']),entry['routing'])[index]
        message_id='444444444444444445'
        message={'id':message_id,'channel_id':THREAD,'webhook_id':PVP['webhook_id'],'content':content,'embeds':[]}
        http=HTTP(result=message)
        m.recover_pvp(http,self.store,self.state,PVP,'https://discord.com/channels/'+PVP['guild']+'/'+THREAD+'/'+message_id)
        self.assertNotIn('pvp_part_sending',entry);self.assertIn(message_id,entry['pvp_part_ids'])
        live=self.live_http();live.next_id=444444444444444445
        self.refresh(live);self.assertTrue(entry['complete'])
        self.assertTrue(all('thread_id='+THREAD in c[0] for c in live.calls if c[1].get('method')=='POST'))

    def test_normal_v2_article_keeps_forum_opening_when_finishing_parts_fails(self):
        old=article('已讀','old');state=m.new_state([old]);store=Store(state);posts=[];news=[];attempt=[0]
        routing={'version':2,'kind':'sections','excerpt':'## **流派調整**\n\n內容'}
        def post(*args):posts.append(True);return {'id':THREAD,'channel_id':THREAD}
        def finish(target,a,r,entry,save):
            attempt[0]+=1
            if attempt[0]==1:raise m.MonitorError('temporary segment error')
            self.assertEqual(entry['pvp_message']['message_id'],THREAD)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(m.MonitorError):m.process_scan([old,self.a],store,state,[NEWS],lambda *args:(news.append(True) or "123456789012345678"),route=lambda a:routing,forum=PVP,send_forum=post,finish_forum=finish)
            state=copy.deepcopy(store.saved)
            m.process_scan([old,self.a],store,state,[NEWS],lambda *args:(news.append(True) or "123456789012345678"),route=lambda a:self.fail('must keep snapshot'),forum=PVP,send_forum=post,finish_forum=finish)
        self.assertEqual(len(posts),1);self.assertEqual(len(news),1);self.assertEqual(state['pending'],{})

class FlowCardTests(unittest.TestCase):
    def setUp(self):
        self.a=article('7月23日2.0版本流派平衡調整公告')
        self.routing={'version':3,'kind':'balance','excerpt':'## **流派平衡調整**\n\n### **鳴金·虹流派：**\n\n1.「武學甲」傷害從10%提升至15%。\n\n### **鳴金·影**\n\n1.對非玩家單位傷害提升。\n\n## **提升止戈體驗**\n\n1.守關元效果調整。','section_date':'2026-07-23'}
        self.post={'guild_id':PVP['guild'],'thread_id':THREAD,'message_id':THREAD}

    def test_each_flow_has_one_colored_embed_and_shared_changes_are_separate(self):
        cards=m.forum_cards(self.a,self.routing)
        self.assertEqual([c['name'] for c in cards],['鳴金·虹','鳴金·影','提升止戈體驗'])
        self.assertIn('**「武學甲」**',cards[0]['embed']['description'])
        self.assertIn('10%',cards[0]['embed']['description']);self.assertIn('15%',cards[0]['embed']['description'])
        self.assertIn('非玩家',cards[1]['embed']['description']);self.assertNotIn('守關元',cards[1]['embed']['description'])
        self.assertNotEqual(cards[0]['embed']['color'],cards[2]['embed']['color'])
        messages=m.forum_messages(self.a,self.routing);self.assertEqual(len(messages),4)
        self.assertTrue(all(len(p['embeds'])==1 and not p['content'] for p in messages))
        self.assertEqual(messages[0]['embeds'][0]['fields'][0]['value'],'2026/07/23')
        self.assertEqual(m.pvp_payload(self.a,self.routing)['embeds'],messages[0]['embeds'])

    def test_flow_grouping_uses_headings_and_preserves_explicit_official_scope(self):
        r={**self.routing,'excerpt':'## **流派體驗調整**\n\n### **鳴金·虹**\n\n一般調整。\n\n## **提升止戈體驗**\n\n### **鳴金·虹**\n\n止戈專用調整。\n\n## **異常問題修復**\n\n文字提到牽絲·霖，但沒有官方流派小標題。'}
        cards=m.forum_cards(self.a,r);flows=[c for c in cards if c['kind']=='flow']
        self.assertEqual(len(flows),1);self.assertEqual(flows[0]['name'],'鳴金·虹')
        self.assertIn('**流派體驗調整**',flows[0]['embed']['description'])
        self.assertIn('**提升止戈體驗**',flows[0]['embed']['description'])
        self.assertFalse(any(c['name']=='牽絲·霖' for c in cards))

    def test_embed_limits_and_long_card_continuations_do_not_drop_text(self):
        text='調整⚔️測試。'*1500
        r={**self.routing,'excerpt':'## **提升止戈體驗**\n\n'+text}
        cards=m.forum_cards(self.a,r);self.assertGreater(len(cards),1)
        self.assertEqual(''.join(c['embed']['description'] for c in cards),text)
        for c in cards:
            embed=c['embed'];self.assertLessEqual(m.utf16_units(embed['description']),4096)
            total=sum(m.utf16_units(embed[k]) for k in ['title','description'])+m.utf16_units(embed['footer']['text'])+m.utf16_units(embed['author']['name'])
            self.assertLessEqual(total,6000)

    def test_overview_links_jump_to_actual_flow_and_common_messages(self):
        cards=m.forum_cards(self.a,self.routing);ids=[THREAD,'444444444444444441','444444444444444442','444444444444444443']
        embed=m.forum_overview(self.a,self.routing,cards,post=self.post,ids=ids)
        fields={f['name']:f['value'] for f in embed['fields']}
        self.assertIn('[鳴金·虹](https://discord.com/channels/'+PVP['guild']+'/'+THREAD+'/'+ids[1]+')',fields['流派調整'])
        self.assertIn(ids[3],fields['共通與玩法調整'])
        self.assertTrue(all(m.utf16_units(f['value'])<=1024 for f in embed['fields']))

    def migration(self, *, ambiguous=False):
        parent=self
        a=self.a;state=m.new_state([a]);store=Store(state)
        original='original-history';old_revision='text-v2'
        state['pvp_history']={m.backfill_key(original,a.url):{'request_id':original,'url':a.url,'title':a.title,'sent_at':'2026-12-10T12:00:00+00:00',**self.post}}
        old_ids=[THREAD,'444444444444444441','444444444444444442']
        old_key=m.hashlib.sha256((old_revision+':'+a.url).encode()).hexdigest()[:32]
        state['forum_updates']={old_key:{'revision':old_revision,'url':a.url,'title':a.title,'complete':True,'pvp_message':self.post,'pvp_part_ids':old_ids[:]}}
        spec={'revision':'cards-v3','url':a.url,'history_request_id':original,'reuse_revision':old_revision}
        class API(HTTP):
            def __init__(self):
                super().__init__();self.next_id=555555555555555551
                self.messages={i:{'id':i,'channel_id':THREAD,'webhook_id':PVP['webhook_id'],'content':'舊長文','embeds':[]} for i in old_ids}
            def request(self,*args,**kwargs):
                return b'<div class="artText"><h4>flow</h4><p>placeholder</p></div>'
            def json(self,url,service,**kwargs):
                self.calls.append((url,kwargs))
                method=kwargs.get('method','GET')
                if method=='POST':
                    if ambiguous:raise m.MonitorError('ambiguous POST')
                    i=str(self.next_id);self.next_id+=1
                    self.messages[i]={'id':i,'channel_id':THREAD,'webhook_id':PVP['webhook_id'],**copy.deepcopy(kwargs['payload'])}
                    return copy.deepcopy(self.messages[i])
                i=url.split('/messages/')[1].split('?')[0]
                if method=='PATCH':self.messages[i].update(copy.deepcopy(kwargs['payload']))
                return copy.deepcopy(self.messages[i])
        http=API()
        def run():
            with mock.patch.object(m,'route_article',return_value=copy.deepcopy(parent.routing)), contextlib.redirect_stdout(io.StringIO()):
                m.refresh_forum_posts(http,store,state,PVP,[a],[spec])
        return state,store,http,run,old_ids,old_key

    def test_existing_messages_are_reused_and_repeated_scan_never_reposts_cards(self):
        state,store,http,run,old_ids,old_key=self.migration();baseline=copy.deepcopy(state['seen']);run()
        record=next(v for k,v in state['forum_updates'].items() if k!=old_key)
        self.assertEqual(record['pvp_part_ids'][:3],old_ids);self.assertTrue(record['complete']);self.assertTrue(record['pvp_index_complete'])
        self.assertEqual(state['seen'],baseline);self.assertEqual(state['pending'],{})
        posts=[c for c in http.calls if c[1].get('method')=='POST']
        self.assertEqual(len(posts),1);self.assertIn('thread_id='+THREAD,posts[0][0]);self.assertNotIn('thread_name',posts[0][1]['payload'])
        self.assertFalse(any(c[1].get('method')=='DELETE' for c in http.calls))
        self.assertIn('444444444444444441',str(http.messages[THREAD]['embeds']))
        count=len(http.calls);run();self.assertEqual(len(http.calls),count)
        self.assertEqual(m.merge_states([m.new_state([self.a]),store.saved])['forum_updates'],store.saved['forum_updates'])

    def test_edit_rejects_a_message_from_a_different_webhook(self):
        state,store,http,run,old_ids,old_key=self.migration();http.messages[old_ids[1]]['webhook_id']='999999999999999999'
        with self.assertRaises(m.MonitorError):run()
        self.assertEqual(http.messages[old_ids[1]]['content'],'舊長文')
        self.assertFalse(any(c[1].get('method')=='POST' for c in http.calls))

    def test_ambiguous_card_can_be_recovered_by_exact_embed_without_duplicates(self):
        state,store,http,run,old_ids,old_key=self.migration(ambiguous=True)
        with self.assertRaises(m.MonitorError):run()
        with self.assertRaises(m.MonitorError):run()
        self.assertEqual(sum(c[1].get('method')=='POST' for c in http.calls),1)
        record=next(v for k,v in state['forum_updates'].items() if k!=old_key)
        pending=m.forum_messages(self.a,self.routing)[record['pvp_part_sending']]
        recovered='555555555555555551';http.messages[recovered]={'id':recovered,'channel_id':THREAD,'webhook_id':PVP['webhook_id'],**pending}
        m.recover_pvp(http,store,state,PVP,'https://discord.com/channels/'+PVP['guild']+'/'+THREAD+'/'+recovered)
        self.assertIn(recovered,record['pvp_part_ids']);self.assertNotIn('pvp_part_sending',record)
        run();self.assertTrue(record['complete']);self.assertEqual(sum(c[1].get('method')=='POST' for c in http.calls),1)

if __name__=='__main__':unittest.main()
