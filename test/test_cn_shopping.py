"""Shopping monitor regression tests; no production network or credentials."""
import http.client
import json
import shutil
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from io import BytesIO
from io import StringIO
from contextlib import redirect_stderr
from PIL import Image
from pathlib import Path
from unittest.mock import Mock, patch

import scan_cn_shopping as scanner

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
CN = scanner.SOURCE
HMT = 'https://www.wherewindsmeetgame.com/hmt/news/'
A = CN + 'official/20261217/a.html'
B = HMT + 'official/b.html'
OLD = CN + 'official/20261110/old.html'
IMAGE = 'https://nie.res.netease.com/shop.png'


def item(url, title='商城外觀上架'):
    return dict(url=url, title=title, summary='12.17 2026', image='', publishedAt='2026-12-17')


def listing(url, title='商城外觀上架', pages=1, page=1, day='12.17', year='2026', extra='', next_href=None):
    base=CN if url.startswith(CN) else HMT
    if next_href is None and page<pages:next_href=base+f'index_{page+1}.html'
    next_tag=f'<a class="next next-btn" href="{next_href}"></a>' if next_href else ''
    return f'<div data-all="{pages}"><a class="news" href="{url}" title="{title}"><p class="date_day">{day}</p><p class="date_year">{year}</p></a>{extra}{next_tag}</div>'.encode()

def small_png(width=32,height=32):
    raw=BytesIO();Image.new('RGB',(width,height),'white').save(raw,format='PNG');return raw.getvalue()


def detail(text='商城外觀上架'):
    return f'<div class="artText"><p>{text}</p></div>'.encode()


def response(payload, length=None):
    r = Mock()
    r.headers = {'Content-Length': str(len(payload) if length is None else length)}
    r.read.return_value = payload
    r.__enter__ = Mock(return_value=r)
    r.__exit__ = Mock(return_value=False)
    return r


class RequestTest(unittest.TestCase):
    @patch.object(scanner.time, 'sleep')
    @patch.object(scanner.urllib.request, 'build_opener')
    def test_incomplete_read_retries_get(self, build, sleep):
        opener = build.return_value
        broken = response(b'ab')
        broken.read.side_effect = http.client.IncompleteRead(b'ab', 3)
        opener.open.side_effect = [broken, response(b'abcde')]
        self.assertEqual(scanner.request(CN), b'abcde')
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_called_once()

    @patch.object(scanner.time, 'sleep')
    @patch.object(scanner.urllib.request, 'build_opener')
    def test_bounded_read_with_short_content_length_retries(self, build, sleep):
        opener = build.return_value
        opener.open.side_effect = [response(b'ab', 5), response(b'abcde')]
        self.assertEqual(scanner.request(CN), b'abcde')
        self.assertEqual(opener.open.call_count, 2)

    @patch.object(scanner.time, 'sleep')
    @patch.object(scanner.urllib.request, 'build_opener')
    def test_repeated_short_reads_are_not_returned_as_content(self, build, sleep):
        opener = build.return_value
        opener.open.return_value = response(b'ab', 5)
        with self.assertRaisesRegex(scanner.MonitorError, 'IncompleteRead'):
            scanner.request(CN)
        self.assertEqual(opener.open.call_count, 3)

    @patch.object(scanner.time, 'sleep')
    @patch.object(scanner.urllib.request, 'build_opener')
    def test_writes_never_retry_ambiguous_response(self, build, sleep):
        for method in ('POST', 'PATCH'):
            with self.subTest(method=method):
                opener = build.return_value
                opener.reset_mock()
                opener.open.return_value = response(b'ab', 5)
                with self.assertRaisesRegex(scanner.MonitorError, '未自動重送'):
                    scanner.request(scanner.SITE + '/api/products/notifications', method=method, body={})
                self.assertEqual(opener.open.call_count, 1)
        sleep.assert_not_called()

    @patch.object(scanner.urllib.request, 'build_opener')
    def test_incomplete_error_body_keeps_http_status(self, build):
        body = Mock(spec=BytesIO)
        body.read.side_effect = http.client.IncompleteRead(b'x', 2)
        build.return_value.open.side_effect = urllib.error.HTTPError(CN, 404, 'Not Found', {}, body)
        with self.assertRaises(scanner.HttpError) as ctx:
            scanner.request(CN)
        self.assertEqual(ctx.exception.status, 404)

    @patch.object(scanner.urllib.request, 'build_opener')
    def test_response_size_limit(self, build):
        build.return_value.open.return_value = response(b'abc', 3)
        with self.assertRaisesRegex(scanner.MonitorError, '大小限制'):
            scanner.request(CN, max_bytes=2)


class CollectionTest(unittest.TestCase):
    def collect(self, replies, **kwargs):
        def fetch(url, **kw):
            result = replies[url]
            if isinstance(result, Exception):
                raise result
            return result
        with patch.object(scanner, 'request', side_effect=fetch):
            return scanner.collect(pages=2, now=NOW, **kwargs)

    def test_one_failed_article_other_is_collected(self):
        result = self.collect({CN: listing(A), HMT: listing(B), A: scanner.MonitorError('斷線'), B: detail()})
        self.assertEqual([x['url'] for x in result.articles], [B])
        self.assertEqual([x['url'] for x in result.pending], [A])
        self.assertFalse(result.retry_full)
        self.assertEqual(result.successful_details, 1)

    def test_pending_article_outside_latest_pages_gets_retried(self):
        result = self.collect({CN: listing(A), HMT: listing(B), A: detail(), B: detail(), OLD: detail()},
                              pending=[{**item(OLD), 'publishedAt':'2026-11-10'}])
        self.assertEqual({x['url'] for x in result.articles}, {A, B, OLD})
        self.assertEqual(result.pending, [])

    def test_one_failed_list_preserves_other_server_and_requests_full_scan(self):
        result = self.collect({CN: scanner.MonitorError('斷線'), HMT: listing(B), B: detail()})
        self.assertTrue(result.retry_full)
        self.assertEqual(result.list_failures, 1)
        self.assertEqual([x['url'] for x in result.articles], [B])

    def test_later_failed_list_retains_already_read_page(self):
        result = self.collect({CN: listing(A, pages=2), CN+'index_2.html': scanner.MonitorError('斷線'),
                               HMT: listing(B), A: detail(), B: detail()})
        self.assertTrue(result.retry_full)
        self.assertEqual({x['url'] for x in result.articles}, {A, B})

    @patch.object(scanner, 'image_article_text', side_effect=scanner.MonitorError('圖片下載失敗'))
    def test_incomplete_ocr_not_ingested(self, image):
        html = f'<div class="artText"><img src="{IMAGE}"></div>'.encode()
        result = self.collect({CN: listing(A), HMT: listing(B), A: html, B: detail()})
        self.assertEqual([x['url'] for x in result.articles], [B])
        self.assertEqual([x['url'] for x in result.pending], [A])
        image.assert_called_once_with([IMAGE], 'chi_sim', strict=True)

    @patch.object(scanner, 'image_article_text', side_effect=AssertionError('reference-only posters need no OCR'))
    def test_version_overview_with_maintenance_intro_is_retained(self, image):
        title='「海岱有朋來」10月15日2.3版本內容一覽'
        html=f'<div class="artText"><p>遊俠親啟：東風樓將進行維護更新。</p><img src="{IMAGE}"></div>'.encode()
        self.assertFalse(scanner.shopping_article(title+'維護更新'))
        result=self.collect({CN: listing(A, '維護公告'), HMT: listing(B,title), A: detail('維護公告'), B: html})
        self.assertEqual([x['url'] for x in result.articles],[B])
        self.assertEqual(result.articles[0]['media'][0]['url'],IMAGE)
        self.assertFalse(result.articles[0]['contentUnavailable'])
        self.assertEqual(result.pending,[])
        image.assert_not_called()

    @patch.object(scanner, 'image_article_text', side_effect=AssertionError('reference-only posters need no OCR'))
    def test_image_only_reference_and_empty_reference_retry(self,image):
        html=f'<div class="artText"><img src="{IMAGE}"></div>'.encode()
        result=self.collect({CN: listing(A,'2.5版本内容一览'),HMT: listing(B,'2.5 版本內容一覽'),A:html,B:detail('')})
        self.assertEqual([x['url'] for x in result.articles],[A])
        self.assertTrue(result.articles[0]['contentUnavailable'])
        self.assertEqual(result.articles[0]['image'],IMAGE)
        self.assertEqual([x['url'] for x in result.pending],[B])
        image.assert_not_called()

    def test_version_role_matches_site_and_keeps_mixed_titles_ambiguous(self):
        self.assertTrue(scanner.version_image_reference('2.3 版 本 內 容 一 覽'))
        self.assertTrue(scanner.version_image_reference('2.3版本内容一览'))
        self.assertFalse(scanner.version_image_reference('2.3版本內容一覽及全新外觀一覽'))
        self.assertFalse(scanner.version_image_reference('2.3版本調整與修復公告'))

    @patch.object(scanner, 'image_article_text', return_value='商城 长图 凌波踏月')
    def test_mainland_update_reference_retained_and_ocr_used_for_matching(self,image):
        cn=CN+'update/20261217/poster.html'
        title='12月18日2.9.5C版本「清秋乐游原」更新公告'
        html=f'<div class="artText"><p>维护说明</p><img src="{IMAGE}"></div>'.encode()
        result=self.collect({CN:listing(cn,title),HMT:listing(B),cn:html,B:detail()})
        ref=next(a for a in result.articles if a['url']==cn)
        self.assertEqual(ref['contentMethod'],'image-ocr')
        self.assertIn('凌波踏月',ref['text'])
        self.assertFalse(ref['contentUnavailable'])
        image.assert_called_once_with([IMAGE],'chi_sim',strict=True)
        self.assertFalse(scanner.mainland_update_reference(item(cn,'12月18日2.9.5C版本在线修复公告')))

    @patch.object(scanner, 'image_article_text', side_effect=scanner.MonitorError('OCR failed'))
    def test_mainland_poster_failure_keeps_source_and_retries(self,image):
        cn=CN+'update/20261217/poster.html'
        title='12月18日2.9.5C版本「清秋乐游原」更新公告'
        html=f'<div class="artText"><img src="{IMAGE}"></div>'.encode()
        result=self.collect({CN:listing(cn,title),HMT:listing(B),cn:html,B:detail()})
        ref=next(a for a in result.articles if a['url']==cn)
        self.assertTrue(ref['contentUnavailable'])
        self.assertEqual(ref['image'],IMAGE)
        self.assertEqual([a['url'] for a in result.pending],[cn])

    def test_invalid_detail_does_not_become_falsely_complete(self):
        result = self.collect({CN: listing(A), HMT: listing(B), A: b'<html>service unavailable</html>', B: detail()})
        self.assertEqual([x['url'] for x in result.pending], [A])

    def test_complete_nonshopping_article_not_a_failure(self):
        result = self.collect({CN: listing(A, '伺服器維護'), HMT: listing(B), A: detail('維護公告'), B: detail()})
        self.assertEqual([x['url'] for x in result.articles], [B])
        self.assertEqual(result.pending, [])
        self.assertEqual(result.successful_details, 2)


class CheckpointTest(unittest.TestCase):
    def test_checkpoint_round_trip_and_corrupt_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.json'
            self.assertEqual(scanner.read_recovery_state(path), ([], False))
            scanner.write_recovery_state(path, [item(A)], True)
            self.assertEqual(scanner.read_recovery_state(path), ([item(A)], True))
            path.write_text('broken', encoding='utf-8')
            self.assertEqual(scanner.read_recovery_state(path), ([], True))

    def test_ingest_failure_retains_candidates_for_replay(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.json'
            data = scanner.CollectionResult([item(B)], [item(A),item(B)], [item(A)], True, 1,1,1,1)
            with patch.object(scanner, 'state_path', return_value=path), patch.object(scanner, 'collect', return_value=data), patch.object(scanner, 'oidc_token', return_value='fake'), patch.object(scanner, 'json_request', side_effect=scanner.MonitorError('write failed')), patch('sys.argv', ['scan']):
                self.assertEqual(scanner.main(),1)
            self.assertEqual(scanner.read_recovery_state(path), ([item(A),item(B)],True))

    def test_partial_success_persists_only_failed_article_and_keeps_delivery(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.json'
            data = scanner.CollectionResult([item(B)], [item(A),item(B)], [item(A)], True, 1,1,1,1)
            with patch.object(scanner, 'state_path', return_value=path), patch.object(scanner, 'collect', return_value=data), patch.object(scanner, 'oidc_token', return_value='fake'), patch.object(scanner, 'json_request', return_value={}), patch.object(scanner, 'maintenance'), patch.object(scanner, 'deliver', return_value=0) as deliver, patch.object(scanner, 'run_mainland_history', return_value=(0,0,False)), patch('sys.argv', ['scan']):
                self.assertEqual(scanner.main(),0)
                deliver.assert_called_once_with('fake')
            self.assertEqual(scanner.read_recovery_state(path), ([item(A)],True))

    def test_complete_outage_does_not_ingest_and_is_failure(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.json'
            data = scanner.CollectionResult([], [item(A)], [item(A)], True, 2,1,0,0)
            with patch.object(scanner, 'state_path', return_value=path), patch.object(scanner, 'collect', return_value=data), patch.object(scanner, 'oidc_token') as token, patch('sys.argv', ['scan']):
                self.assertEqual(scanner.main(),1)
                token.assert_not_called()
            self.assertEqual(scanner.read_recovery_state(path), ([item(A)],True))

    def test_previous_list_failure_expands_scope_next_run(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.json'
            scanner.write_recovery_state(path,[item(A)],True)
            data = scanner.CollectionResult([],[],[],False,0,0,1,0)
            with patch.object(scanner,'state_path',return_value=path),patch.object(scanner,'collect',return_value=data) as collect,patch.object(scanner,'oidc_token',return_value='fake'),patch.object(scanner,'json_request',return_value={}),patch.object(scanner,'maintenance'),patch.object(scanner,'deliver',return_value=0),patch.object(scanner,'run_mainland_history',return_value=(0,0,False)),patch('sys.argv',['scan','--scope','latest']):
                self.assertEqual(scanner.main(),0)
                collect.assert_called_once_with(pages=None,pending=[item(A)])
            self.assertEqual(scanner.read_recovery_state(path),([],False))


    def test_full_ingestion_marked_historical_and_latest_stays_regular(self):
        for scope,flag in [('full',True),('latest',False)]:
            with tempfile.TemporaryDirectory() as d,patch.object(scanner,'state_path',return_value=Path(d)/'state.json'),patch.object(scanner,'collect',return_value=scanner.CollectionResult([item(A)],[item(A)],[],False,0,0,1,1)),patch.object(scanner,'oidc_token',return_value='fake'),patch.object(scanner,'json_request',return_value={}) as request,patch.object(scanner,'maintenance'),patch.object(scanner,'deliver',return_value=0),patch.object(scanner,'run_mainland_history',return_value=(0,0,False)),patch('sys.argv',['scan','--scope',scope]):
                self.assertEqual(scanner.main(),0)
                self.assertEqual(request.call_args.kwargs['body']['historicalBackfill'],flag)
    def test_legacy_checkpoint_migrates_without_losing_pending_and_refetches_lists(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json'
            p.write_text(json.dumps({'version':1,'pending':[item(A)],'retryFull':False}),encoding='utf-8')
            self.assertEqual(scanner.read_recovery_state(p),([item(A)],True))

class ProductTagTest(unittest.TestCase):
    def test_youguang_resolves_to_the_forum_specific_tag(self):
        tags = scanner.forum_tag_config()['1573175558924140596']
        self.assertEqual(scanner.product_tag_ids({'product': {'category': '游光'}}, tags), ['1584189498642665522'])
        self.assertEqual(scanner.product_tag_ids({'product': {'category': '遊光'}}, tags), ['1584189498642665522'])
        self.assertEqual(scanner.product_tag_ids({'product': {'category': '奇術特效'}}, tags), [tags['奇術特效']])
        self.assertEqual(scanner.product_tag_ids({'product': {'category': '游光'}}, {}), [])






class DateAndPagingTest(unittest.TestCase):
    def parse(self,html,base=CN):
        parser=scanner.ListParser(base);parser.feed(html.decode());parser.close();return parser

    def test_cn_list_date_beats_path_and_headline(self):
        url=CN+'official/20261220/a.html'
        html=listing(url,'12月25日套裝上架',day='12/14',year='')
        self.assertEqual(self.parse(html).items[0]['publishedAt'],'2026-12-14')
        # Nearest year across December/January boundary, not URL month/day.
        self.assertEqual(scanner.list_publication_date(CN+'official/20270102/b.html','12/31',''),'2026-12-31')
        self.assertEqual(scanner.list_publication_date(url,'02/30',''),'')
    def test_day_must_come_from_date_markup(self):
        html=b'<div data-all="1"><a class="news" href="https://www.yysls.cn/news/official/20261220/a.html" title="12.20 2026">12.20 2026</a></div>'
        with self.assertRaises(scanner.MonitorError):self.parse(html)
    def test_nested_detail_date_beats_title_without_body_override(self):
        parser=scanner.DetailParser();parser.feed('<div class="date artDate"><span class="txt">2026-12-14</span></div><div class="artText"><p class="date">2026-12-25</p></div>');parser.close()
        self.assertEqual(parser.date,'2026-12-14')
    def test_bad_pagination_rejected(self):
        for bad in ('https://evil.test/news/index_2.html',CN+'index_4.html',CN+'index_1.html',''):
            with self.subTest(bad=bad):
                with self.assertRaises(scanner.MonitorError):scanner.validated_next(CN,bad,1,2)
        self.assertIsNone(scanner.validated_next(CN,'',2,2))
        with self.assertRaises(scanner.MonitorError):scanner.validated_next(CN,CN+'index_3.html',2,2)
    def test_first_old_page_does_not_stop_before_later_current_card(self):
        old=CN+'official/20260901/old.html';new=CN+'official/20261217/new.html'
        replies={CN:listing(old,pages=3,day='09/01'),CN+'index_2.html':listing(new,pages=3,page=2,day='12/17'),CN+'index_3.html':listing(old,pages=3,page=3,day='09/01'),HMT:listing(B),new:detail(),B:detail()}
        with patch.object(scanner,'request',side_effect=lambda url,**kw:replies[url]):
            result=scanner.collect(now=NOW)
        self.assertIn(new,{i['url'] for i in result.articles})
        self.assertTrue(result.retry_full) # last page repeated an earlier page
    def test_truncated_next_retains_prior_page_and_retries(self):
        replies={CN:listing(A,pages=2),CN+'index_2.html':listing(OLD,pages=3,page=2),HMT:listing(B),A:detail(),B:detail()}
        with patch.object(scanner,'request',side_effect=lambda url,**kw:replies[url]):
            result=scanner.collect(now=NOW)
        self.assertTrue(result.retry_full);self.assertEqual({i['url'] for i in result.articles},{A,B})

class SegmentedOcrTest(unittest.TestCase):
    def test_segmented_actual_png_checkpoint_resume_and_dedup(self):
        raw=small_png(16,105)
        with tempfile.TemporaryDirectory() as d, patch.object(scanner,'OCR_SEGMENT_HEIGHT',40),patch.object(scanner,'OCR_OVERLAP',5),patch.object(scanner,'ocr_one',side_effect=['first\nboundary',scanner.MonitorError('retry later')]) as ocr:
            with self.assertRaises(scanner.MonitorError):scanner.image_ocr_segments(raw,'chi_sim',Path(d))
            self.assertEqual(ocr.call_count,2)
            # First segment is cached; retries resume failed and remaining parts.
            ocr.side_effect=['boundary\nsecond','third'];ocr.reset_mock()
            self.assertEqual(scanner.image_ocr_segments(raw,'chi_sim',Path(d)),'first\nboundary\nsecond\nthird')
            self.assertEqual(ocr.call_count,2)
            ocr.reset_mock();self.assertEqual(scanner.image_ocr_segments(raw,'chi_sim',Path(d)),'first\nboundary\nsecond\nthird');ocr.assert_not_called()
    def test_ocr_checkpoint_resumes_on_new_runner_and_changed_image_is_not_reused(self):
        raw=small_png(16,105)
        with tempfile.TemporaryDirectory() as d,patch.object(scanner,'OCR_SEGMENT_HEIGHT',40),patch.object(scanner,'OCR_OVERLAP',5),patch.object(scanner,'ocr_one',side_effect=['first',scanner.MonitorError('pending')]) as ocr:
            first=Path(d)/'first-run';restored=Path(d)/'second-run'
            with self.assertRaises(scanner.MonitorError):scanner.image_ocr_segments(raw,'chi_sim',first)
            shutil.copytree(first,restored)
            ocr.reset_mock();ocr.side_effect=['second','third']
            self.assertEqual(scanner.image_ocr_segments(raw,'chi_sim',restored),'first\nsecond\nthird')
            self.assertEqual(ocr.call_count,2)
            ocr.reset_mock();ocr.side_effect=['changed','second','third']
            self.assertEqual(scanner.image_ocr_segments(small_png(17,105),'chi_sim',restored),'changed\nsecond\nthird')
            self.assertEqual(ocr.call_count,3)
    def test_tall_image_checked_before_ocr(self):
        raw=small_png(16,100)
        with tempfile.TemporaryDirectory() as d,patch.object(scanner,'OCR_MAX_PIXELS',1000),patch.object(scanner,'ocr_one') as ocr:
            with self.assertRaises(scanner.MonitorError):scanner.image_ocr_segments(raw,'chi_tra',Path(d))
            ocr.assert_not_called()
    def test_strict_partial_does_not_return_uncertain_text(self):
        urls=[IMAGE,IMAGE.replace('.png','2.png')]
        with tempfile.TemporaryDirectory() as d,patch.dict(scanner.os.environ,{'OCR_CACHE_DIR':d}),patch.object(scanner.shutil,'which',return_value='/usr/bin/tesseract'),patch.object(scanner,'request',return_value=b'dummy'),patch.object(scanner,'image_ocr_segments',side_effect=['完整字',scanner.MonitorError('failed')]):
            with self.assertRaises(scanner.MonitorError):scanner.image_article_text(urls,'chi_sim',strict=True)
    def test_historical_completed_documents_cached_for_retry(self):
        html=listing(A,day='12.17')
        replies={CN:html,A:detail()}
        with tempfile.TemporaryDirectory() as d,patch.dict(scanner.os.environ,{'OCR_CACHE_DIR':d}),patch.object(scanner,'request',side_effect=lambda url,**kw:replies[url]) as req:
            first=scanner.mainland_history_page(1)
            second=scanner.mainland_history_page(1)
            self.assertEqual(first,second)
            self.assertEqual([c.args[0] for c in req.call_args_list],[CN,A,CN])


class WorkflowSafetyTest(unittest.TestCase):
    def test_push_preview_reuses_public_ocr_only_and_existing_schedule_kept(self):
        root=Path(scanner.__file__).parent
        path=root/'.github/workflows/scan-cn-shopping.yml'
        if not path.is_file():path=root/'scan-cn-shopping.yml'
        workflow=path.read_text(encoding='utf-8')
        self.assertIn("github.event_name == 'push' && 'preview' || inputs.mode || 'scan'",workflow)
        self.assertIn("github.event_name == 'push' && 'latest' || (github.event_name == 'schedule' && github.event.schedule == '7 21 * * *') && 'full' || inputs.scope || 'latest'",workflow)
        self.assertIn("github.event_name != 'push' && inputs.mode != 'preview'",workflow)
        self.assertIn("8,23,38,53 * * * *",workflow)
        self.assertIn("7 21 * * *",workflow)
        self.assertIn("Restore announcement OCR checkpoint",workflow)
        self.assertIn("Save announcement OCR checkpoint even when scan fails",workflow)
        ocr_restore=workflow.split('name: Restore announcement OCR checkpoint',1)[1].split('- name:',1)[0]
        ocr_save=workflow.split('name: Save announcement OCR checkpoint',1)[1].split('- name:',1)[0]
        retry_restore=workflow.split('name: Restore shopping retry checkpoint',1)[1].split('- name:',1)[0]
        retry_save=workflow.split('name: Save shopping retry checkpoint',1)[1].split('- name:',1)[0]
        self.assertNotIn("inputs.mode != 'preview'",ocr_restore)
        self.assertNotIn("inputs.mode != 'preview'",ocr_save)
        self.assertIn("steps.collect.outcome == 'failure'",ocr_save)
        self.assertIn("inputs.mode != 'preview'",retry_restore)
        self.assertIn("inputs.mode != 'preview'",retry_save)
        self.assertIn('Restore source health checkpoint',workflow)
        self.assertIn('Save source health checkpoint even when scan fails',workflow)
        self.assertIn("announcement-ocr-v1-"+"${{ github.run_id }}"+"-"+"${{ github.run_attempt }}",workflow)
        self.assertIn("restore-keys: announcement-ocr-v1-",workflow)
    def test_preview_does_not_touch_site_or_delivery_operations(self):
        data=scanner.CollectionResult([item(A)],[item(A)],[],False,0,0,1,1)
        with tempfile.TemporaryDirectory() as d,patch.dict(scanner.os.environ,{'SHOPPING_HEALTH_DIR':d}),patch.object(scanner,'collect',return_value=data),patch.object(scanner,'oidc_token') as oidc,patch.object(scanner,'json_request') as http,patch.object(scanner,'deliver') as send,patch.object(scanner,'write_recovery_state') as cache,patch('sys.argv',['scan','--mode','preview','--scope','latest']):
            self.assertEqual(scanner.main(),0)
            oidc.assert_not_called();http.assert_not_called();send.assert_not_called();cache.assert_not_called()

class HealthAndSummaryTest(unittest.TestCase):
    def test_health_six_hour_reminders_and_recovery_reset_across_runs(self):
        with tempfile.TemporaryDirectory() as d,redirect_stderr(StringIO()) as log:
            path=Path(d)/'health.json'
            record=scanner.record_health
            self.assertTrue(record(path,'source','outage','來源中斷',now=10))
            self.assertFalse(record(path,'source','outage','來源中斷',now=11))
            self.assertFalse(record(path,'source','outage','來源中斷',now=21609))
            self.assertTrue(record(path,'source','outage','來源中斷',now=21610))
            self.assertFalse(record(path,'source',None,now=21611))
            self.assertTrue(record(path,'source','outage','新事件',now=21612))
            self.assertEqual(log.getvalue().count('::error::'),3)
            self.assertEqual(log.getvalue().count('已恢復'),1)
    def test_preview_partial_is_not_failure_and_is_read_only(self):
        data=scanner.CollectionResult([item(B)],[item(A),item(B)],[item(A)],False,0,1,2,1)
        with tempfile.TemporaryDirectory() as d,patch.dict(scanner.os.environ,{'SHOPPING_HEALTH_DIR':d,'GITHUB_STEP_SUMMARY':str(Path(d)/'summary')}),patch.object(scanner,'collect',return_value=data),patch.object(scanner,'oidc_token') as token,patch.object(scanner,'json_request') as http,patch.object(scanner,'deliver') as send,patch.object(scanner,'write_recovery_state') as write,patch('sys.argv',['scan','--mode','preview']),redirect_stderr(StringIO()) as log:
            self.assertEqual(scanner.main(),0)
            self.assertEqual(scanner.main(),0)
            self.assertEqual(log.getvalue().count('::warning::本次部分完成'),1)
            self.assertIn('預覽部分完成', (Path(d)/'summary').read_text())
            self.assertTrue((Path(d)/'preview.json').exists())
            self.assertFalse((Path(d)/'scan.json').exists())
            token.assert_not_called();http.assert_not_called();send.assert_not_called();write.assert_not_called()
    def test_total_outage_repeated_is_throttled_but_does_not_ingest(self):
        data=scanner.CollectionResult([], [item(A)], [item(A)], True,2,1,0,0)
        with tempfile.TemporaryDirectory() as d,patch.dict(scanner.os.environ,{'SHOPPING_HEALTH_DIR':d,'GITHUB_STEP_SUMMARY':str(Path(d)/'summary')}),patch.object(scanner,'state_path',return_value=Path(d)/'state.json'),patch.object(scanner,'collect',return_value=data),patch.object(scanner,'oidc_token') as token,patch.object(scanner,'json_request') as http,patch('sys.argv',['scan']):
            self.assertEqual(scanner.main(),1)
            self.assertEqual(scanner.main(),0)
            token.assert_not_called();http.assert_not_called()
            self.assertEqual(scanner.read_recovery_state(Path(d)/'state.json'),([item(A)],True))
            summary=(Path(d)/'summary').read_text()
            self.assertIn('相同故障提醒已限頻',summary)
            self.assertNotIn('✅ 掃描完成',summary)
    def test_hard_failure_is_never_throttled(self):
        data=scanner.CollectionResult([item(A)],[item(A)],[],False,0,0,2,1)
        with tempfile.TemporaryDirectory() as d,patch.dict(scanner.os.environ,{'SHOPPING_HEALTH_DIR':d,'GITHUB_STEP_SUMMARY':str(Path(d)/'summary')}),patch.object(scanner,'state_path',return_value=Path(d)/'state.json'),patch.object(scanner,'collect',return_value=data),patch.object(scanner,'oidc_token',return_value='fake'),patch.object(scanner,'json_request',side_effect=scanner.MonitorError('write failure')),patch('sys.argv',['scan']):
            self.assertEqual(scanner.main(),1)
            self.assertEqual(scanner.main(),1)
            self.assertEqual(scanner.read_recovery_state(Path(d)/'state.json'),([item(A)],False))
            self.assertIn('程式／同步／交付故障',(Path(d)/'summary').read_text())
    def test_historical_source_exception_is_distinct_from_api_failure(self):
        with patch.object(scanner,'oidc_token',return_value='fake'),patch.object(scanner,'json_request',return_value={'page':1,'targets':['x']}),patch.object(scanner,'mainland_history_page',side_effect=scanner.MonitorError('來源異常')):
            with self.assertRaises(scanner.SourceUnavailable):scanner.run_mainland_history()
        with patch.object(scanner,'oidc_token',return_value='fake'),patch.object(scanner,'json_request',side_effect=[{'page':1,'targets':['x']},scanner.MonitorError('write failure')]),patch.object(scanner,'mainland_history_page',return_value=([item(A)],False,False)):
            with self.assertRaises(scanner.MonitorError) as error:scanner.run_mainland_history()
            self.assertNotIsInstance(error.exception,scanner.SourceUnavailable)

if __name__=='__main__':unittest.main()
