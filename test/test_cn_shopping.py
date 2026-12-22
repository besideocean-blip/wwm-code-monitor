"""Shopping monitor regression tests; no production network or credentials."""
import http.client
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from io import BytesIO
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


def listing(url, title='商城外觀上架', pages=1):
    return f'<div data-all="{pages}"><a class="news" href="{url}" title="{title}">12.17 2026</a></div>'.encode()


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
            with patch.object(scanner, 'state_path', return_value=path), patch.object(scanner, 'collect', return_value=data), patch.object(scanner, 'oidc_token', return_value='fake'), patch.object(scanner, 'json_request', return_value={}), patch.object(scanner, 'maintenance'), patch.object(scanner, 'deliver', return_value=0) as deliver, patch.object(scanner, 'run_mainland_history', return_value=(0,0)), patch('sys.argv', ['scan']):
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
            with patch.object(scanner,'state_path',return_value=path),patch.object(scanner,'collect',return_value=data) as collect,patch.object(scanner,'oidc_token',return_value='fake'),patch.object(scanner,'json_request',return_value={}),patch.object(scanner,'maintenance'),patch.object(scanner,'deliver',return_value=0),patch.object(scanner,'run_mainland_history',return_value=(0,0)),patch('sys.argv',['scan','--scope','latest']):
                self.assertEqual(scanner.main(),0)
                collect.assert_called_once_with(pages=None,pending=[item(A)])
            self.assertEqual(scanner.read_recovery_state(path),([],False))


class ProductTagTest(unittest.TestCase):
    def test_youguang_resolves_to_the_forum_specific_tag(self):
        tags = scanner.forum_tag_config()['1573175558924140596']
        self.assertEqual(scanner.product_tag_ids({'product': {'category': '游光'}}, tags), ['1584189498642665522'])
        self.assertEqual(scanner.product_tag_ids({'product': {'category': '遊光'}}, tags), ['1584189498642665522'])
        self.assertEqual(scanner.product_tag_ids({'product': {'category': '奇術特效'}}, tags), [tags['奇術特效']])
        self.assertEqual(scanner.product_tag_ids({'product': {'category': '游光'}}, {}), [])


if __name__ == '__main__':
    unittest.main()
