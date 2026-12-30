#!/usr/bin/env python3
"""Monitor the WWM HMT official news archive using only Python's standard library.

Modes: scan (shared queue and routing), test/test-pvp (explicit delivery tests),
preview/preview-routing (read-only). State lives in the existing dedicated Issue.
"""

from __future__ import annotations

from official_dispatch import dedicated_balance,dedicated_product,combat_heading as shared_combat_heading,mixed_heading
from delivery_receipts import validate_claims,validate_receipts,merge_receipts,send_once,locate_receipt,confirm_receipt

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

SOURCE_URL = "https://www.wherewindsmeetgame.com/hmt/news/"
SOURCE_HOST = "www.wherewindsmeetgame.com"
STATE_TITLE = "[WWM HMT Official News] Monitor state"
STATE_MARKER = "<!-- wwm-hmt-official-news-monitor-state:v1 -->"
USER_AGENT = "Mozilla/5.0 (compatible; WWM-HMT-Official-NewsMonitor/1.0)"
MAX_PAGES = 50
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
             "link", "meta", "param", "source", "track", "wbr"}
FIELD_CLASSES = {"news_tit": "title", "news_text": "summary",
                 "date_day": "day", "date_year": "year"}
ID_PATTERN = re.compile(r"[0-9a-f]{32}")


class MonitorError(Exception):
    """An actionable error that can be printed without leaking a token."""


class ImageOnlyArticle(MonitorError):
    """Visible image-only body: general news is safe, combat routing is unresolved."""


class HTTPRequestError(MonitorError):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def clean_text(value: str) -> str:
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value)
    return " ".join(value.split())


def official_url(href: str, base: str, *, article: bool) -> str:
    parts = urllib.parse.urlsplit(urllib.parse.urljoin(base, href))
    pattern = (r"/hmt/news/(?:[A-Za-z0-9_-]+/)+[^/]+\.html" if article else
               r"/hmt/news/(?:index(?:_\d+)?\.html)?")
    is_campaign = article and bool(re.fullmatch(
        r"/jm/activity/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?", parts.path))
    if (parts.scheme != "https" or parts.netloc != SOURCE_HOST or
            not (re.fullmatch(pattern, parts.path) or is_campaign)):
        raise MonitorError("官網列表出現未支援的公告連結，已停止並保留紀錄。")
    query = ""
    if is_campaign:
        # HMT news cards also link to official campaigns. Preserve the language
        # parameter, but exclude marketing tracking from the deduplication key.
        values = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        if values.get("lang") != ["zh-TW"]:
            raise MonitorError("官網活動連結缺少台港澳語系，已停止並保留紀錄。")
        query = "lang=zh-TW"
    return urllib.parse.urlunsplit(("https", SOURCE_HOST, parts.path, query, ""))


@dataclass(frozen=True)
class Article:
    url: str
    title: str
    summary: str
    published: str  # The official list's date; not the activity start date.

    @property
    def key(self) -> str:
        return hashlib.sha256(self.url.encode("utf-8")).hexdigest()[:32]


class NewsListParser(HTMLParser):
    """Extract only news cards within ul.news_list, never the global menu."""

    def __init__(self, page_url: str):
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.stack: list[tuple[str, set[str]]] = []
        self.current: dict[str, Any] | None = None
        self.anchor_depth = 0
        self.articles: list[Article] = []
        self.next_url: str | None = None
        self.total_pages: int | None = None
        self.saw_list = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = set((values.get("class") or "").split())
        if tag == "ul" and "news_list" in classes:
            self.saw_list = True
        if tag == "a" and "next-btn" in classes:
            self.next_url = official_url(values.get("href") or "", self.page_url,
                                         article=False)
        if tag == "a" and "jump-btn" in classes:
            try:
                self.total_pages = int(values.get("data-all") or "")
            except ValueError:
                raise MonitorError("官網分頁數字無法解析；請檢查網站版型。") from None
        inside_list = any(t == "ul" and "news_list" in c for t, c in self.stack)
        if tag == "a" and "news" in classes and inside_list:
            if self.current is not None:
                raise MonitorError("官網公告卡片結構異常，未修改去重紀錄。")
            self.current = {
                "url": official_url(values.get("href") or "", self.page_url,
                                    article=True),
                "fallback_title": values.get("title") or "",
                "title": [], "summary": [], "day": [], "year": [],
            }
            self.anchor_depth = len(self.stack) + 1
        if tag not in VOID_TAGS:
            self.stack.append((tag, classes))
        elif tag == "br":
            self.handle_data(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self.current is None:
            return
        for tag, classes in reversed(self.stack):
            if tag in {"script", "style"}:
                return
            for cls, field in FIELD_CLASSES.items():
                if cls in classes:
                    self.current[field].append(data)
                    return

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] != tag:
                continue
            if self.current is not None and i + 1 == self.anchor_depth:
                self.finish_article()
            del self.stack[i:]
            return

    def finish_article(self) -> None:
        assert self.current is not None
        item = self.current
        title = clean_text("".join(item["title"])) or clean_text(item["fallback_title"])
        day = clean_text("".join(item["day"]))
        year = clean_text("".join(item["year"]))
        if not title or not re.fullmatch(r"\d{1,2}[./-]\d{1,2}", day):
            raise MonitorError("官網公告標題或日期無法解析，未修改去重紀錄。")
        try:
            month, dom = re.split(r"[./-]", day)
            published = date(int(year), int(month), int(dom)).isoformat()
        except ValueError:
            raise MonitorError("官網公告日期無法解析，未修改去重紀錄。") from None
        self.articles.append(Article(item["url"], title,
                                     clean_text("".join(item["summary"])), published))
        self.current = None

    def validate(self) -> None:
        if not self.saw_list or not self.articles or self.current is not None:
            raise MonitorError("官網未解析出完整公告；可能暫時異常或版型改變。紀錄保留。")
        if self.total_pages is None or not 1 <= self.total_pages <= MAX_PAGES:
            raise MonitorError("官網分頁結構異常或超出安全上限，未修改去重紀錄。")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Do not forward authentication or webhook tokens to a redirect destination.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HTTPClient:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, url: str, service: str, *, method: str = "GET",
                payload: Any = None, headers: dict[str, str] | None = None) -> bytes:
        request_headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
        request_headers.update(headers or {})
        body = None
        if payload is not None:
            request_headers["Content-Type"] = "application/json; charset=utf-8"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # A GET or identical Issue PATCH is safe to retry. An ambiguous POST
        # (Discord message or Issue creation) must not be blindly repeated.
        idempotent = method in {"GET", "PATCH"}
        for attempt in range(3):
            req = urllib.request.Request(url, data=body, method=method,
                                         headers=request_headers)
            try:
                with self.opener.open(req, timeout=20) as response:
                    result = response.read(MAX_RESPONSE_BYTES + 1)
                if len(result) > MAX_RESPONSE_BYTES:
                    raise MonitorError(f"{service} 回應過大，已停止。")
                return result
            except urllib.error.HTTPError as exc:
                status = exc.code
                error_body = exc.read(4096)
                retry_after = exc.headers.get("Retry-After", "")
                exc.close()
                # A 429 explicitly rejects the operation and can be retried.
                retryable = status == 429 or (idempotent and status in {500, 502, 503, 504})
                delay = float(2 ** attempt)
                if status == 429:
                    try:
                        data = json.loads(error_body)
                        delay = float(data.get("retry_after", retry_after or delay))
                    except (ValueError, TypeError, AttributeError):
                        try:
                            delay = float(retry_after)
                        except ValueError:
                            pass
                if retryable and attempt < 2 and 0 <= delay <= 30:
                    time.sleep(max(1, delay))
                    continue
                hints = {
                    ("GitHub", 403): "請確認工作流程具有 issues: write 權限。",
                    ("GitHub", 404): "請確認專案名稱正確且已開啟 Issues。",
                    ("GitHub", 410): "請確認專案已開啟 Issues。",
                    ("Discord", 401): "請確認 Webhook 網址有效。",
                    ("Discord", 403): "請確認 Webhook 所在頻道及權限。",
                    ("Discord", 404): "Webhook 可能已刪除，請更新 Secret。",
                    ("Discord", 429): "已達發送速率限制，保留狀態待下次重試。",
                }
                hint = hints.get((service, status), "已停止並保留已儲存的紀錄。")
                raise HTTPRequestError(f"{service} HTTP {status}。{hint}", status) from None
            except (urllib.error.URLError, TimeoutError, OSError):
                if idempotent and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                extra = "POST 的送出結果不確定；請查看紀錄。" if not idempotent else "下次排程會再嘗試。"
                raise MonitorError(f"{service} 連線失敗或逾時。{extra}") from None
        raise MonitorError(f"{service} 連線失敗。")

    def json(self, url: str, service: str, **kwargs) -> Any:
        raw = self.request(url, service, **kwargs)
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise MonitorError(f"{service} 未回傳有效 JSON，已停止。") from None


def fetch_news(http: HTTPClient, *, all_pages: bool = True) -> list[Article]:
    url: str | None = SOURCE_URL
    visited: set[str] = set()
    items: dict[str, Article] = {}
    expected_total = None
    page_number = 0
    while url is not None:
        if url in visited or len(visited) >= MAX_PAGES:
            raise MonitorError("官網分頁循環或超出上限，未修改去重紀錄。")
        visited.add(url)
        page_number += 1
        raw = http.request(url, "官網")
        try:
            html = raw.decode("utf-8-sig")
        except UnicodeError:
            raise MonitorError("官網頁面編碼無法解析，未修改去重紀錄。") from None
        parser = NewsListParser(url)
        try:
            parser.feed(html)
            parser.close()
            parser.validate()
        except MonitorError as exc:
            raise MonitorError(f"官網第 {page_number} 頁：{exc}") from None
        if expected_total is None:
            expected_total = parser.total_pages
        if parser.total_pages != expected_total:
            raise MonitorError("官網分頁數在掃描途中變動，留待下次完整重試。")
        for item in parser.articles:
            items.setdefault(item.url, item)
        if not all_pages:
            break
        if page_number < expected_total:
            expected_next = f"https://{SOURCE_HOST}/hmt/news/index_{page_number + 1}.html"
            if parser.next_url != expected_next:
                raise MonitorError("官網下一頁連結缺失或改變，未修改去重紀錄。")
        elif parser.next_url is not None:
            raise MonitorError("官網末頁仍有下一頁，未修改去重紀錄。")
        url = parser.next_url
        if url is not None:
            time.sleep(0.2)
    return sorted(items.values(), key=lambda item: (item.published, item.url))


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_state(articles: list[Article]) -> dict[str, Any]:
    return {"schema": 1, "source": SOURCE_URL, "initialized_at": utc_now(),
            "seen": sorted({item.key for item in articles}), "pending": {}}


def backfill_key(request_id: str, url: str) -> str:
    return hashlib.sha256(("pvp-history:v1:" + request_id + ":" + url).encode()).hexdigest()[:32]


def validate_backfill_history(state: dict[str, Any]) -> None:
    history = state.get("pvp_history", {})
    if not isinstance(history, dict):
        raise MonitorError("止戈歷史補發紀錄格式錯誤，保留原紀錄。")
    for key, record in history.items():
        try:
            request_id, url = record["request_id"], record["url"]
            if (not isinstance(request_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", request_id) or
                    official_url(url,SOURCE_URL,article=True) != url or key != backfill_key(request_id,url) or
                    not isinstance(record["title"],str) or not record["title"] or
                    not all(re.fullmatch(r"[0-9]{17,20}",str(record.get(field,""))) for field in ["guild_id","thread_id","message_id"]) or
                    not isinstance(record["sent_at"],str)):
                raise ValueError
        except (KeyError,TypeError,ValueError,MonitorError):
            raise MonitorError("止戈歷史補發回執無法驗證，未清空或重送。") from None


def queue_pvp_backfills(http: HTTPClient, articles: list[Article], store: GitHubIssueStore,
                       state: dict[str,Any], requests: list[dict[str,Any]]) -> int:
    """Queue only explicitly named historical URLs, using separate receipt keys."""
    if not isinstance(requests,list) or len(requests)>20:
        raise MonitorError("止戈歷史補發清單格式錯誤。")
    validate_state(state)
    existing = {a.url:a for a in articles}
    created = {}
    for spec in requests:
        try:
            request_id = spec["request_id"]
            url = official_url(spec["url"],SOURCE_URL,article=True)
            if (not isinstance(request_id,str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}",request_id) or
                    url != spec["url"] or "/hmt/news/" not in url):
                raise ValueError
            for field in ["title","section_title"]:
                if field in spec and (not isinstance(spec[field],str) or not 1 <= len(spec[field]) <= 256):
                    raise ValueError
            if "section_date" in spec:
                date.fromisoformat(spec["section_date"])
                if not spec.get("section_title"):
                    raise ValueError
        except (KeyError,TypeError,ValueError,MonitorError):
            raise MonitorError("止戈歷史補發項目無法驗證。") from None
        key = backfill_key(request_id,url)
        if key in state.get("pvp_history",{}) or key in state["pending"] or key in created:
            continue
        original = existing.get(url)
        if original is None:
            raise MonitorError("官網列表找不到指定的歷史公告，保留原紀錄。")
        routing = route_article(http,original,within_heading=spec.get("section_title",""))
        if routing["kind"] not in {"balance","sections"}:
            raise MonitorError("指定歷史公告沒有符合規則的止戈章節，未補發。")
        if spec.get("section_date"):
            routing["section_date"] = spec["section_date"]
        display = Article(url,spec.get("title") or original.title,original.summary,original.published)
        created[key] = {"article":asdict(display),"delivered_to":[],"routing":routing,"backfill_request":request_id}
    if created:
        state["pending"].update(created)
        store.save(state)
        print(f"已排入指定止戈歷史公告 {len(created)} 篇；只投遞止戈論壇。")
    return len(created)


def read_pvp_backfill_requests() -> list[dict[str,Any]]:
    path = Path(__file__).with_name("official-pvp-backfill.json")
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        requests = data["requests"]
        if not isinstance(requests,list):
            raise ValueError
        return requests
    except (OSError,ValueError,KeyError,TypeError):
        raise MonitorError("無法讀取指定止戈歷史補發清單。") from None


def validate_state(state: Any) -> None:
    if (not isinstance(state, dict) or state.get("schema") != 1 or
            state.get("source") != SOURCE_URL or
            not isinstance(state.get("initialized_at"), str) or
            not state["initialized_at"] or not isinstance(state.get("seen"), list) or
            not isinstance(state.get("pending"), dict)):
        raise MonitorError("官網去重 Issue 格式不符；已停止，避免把舊文重新推播。")
    if any(not isinstance(key, str) or not ID_PATTERN.fullmatch(key) for key in state["seen"]):
        raise MonitorError("官網去重紀錄損壞，已停止；請保留 Issue 並檢查內容。")
    if len(state["seen"]) != len(set(state["seen"])):
        raise MonitorError("官網去重紀錄有重複識別碼，已停止。")
    validate_backfill_history(state)
    try:validate_receipts(state,ID_PATTERN,ID_PATTERN)
    except (ValueError,TypeError):raise MonitorError("一般公告訊息回執損壞，保留原紀錄。") from None
    validate_revision_watch(state)
    updates = state.get("forum_updates", {})
    if not isinstance(updates, dict):
        raise MonitorError("論壇修訂回執格式錯誤，保留原紀錄。")
    for key, record in updates.items():
        try:
            if not ID_PATTERN.fullmatch(key) or not isinstance(record, dict):
                raise ValueError
            if not isinstance(record["revision"], str) or not re.fullmatch(r"[a-z0-9-]{1,80}", record["revision"]):
                raise ValueError
            if official_url(record["url"], SOURCE_URL, article=True) != record["url"]:
                raise ValueError
            if key != hashlib.sha256((record["revision"] + ":" + record["url"]).encode()).hexdigest()[:32]:
                raise ValueError
            if not all(re.fullmatch(r"[0-9]{17,20}", str(record["pvp_message"].get(f, "")))
                       for f in ["guild_id", "thread_id", "message_id"]):
                raise ValueError
            if not isinstance(record.get("complete", False), bool):
                raise ValueError
            if not record.get("complete"):
                item = Article(**record["article"])
                if item.url != record["url"] or record["routing"].get("version") not in {2, 3} or not isinstance(record["routing"]["excerpt"], str) or len(record["routing"]["excerpt"]) > 24000:
                    raise ValueError
            ids = record.get("pvp_part_ids", [])
            if not isinstance(ids, list) or len(ids) > 40 or any(not re.fullmatch(r"[0-9]{17,20}", str(i)) for i in ids):
                raise ValueError
            if not ids or ids[0] != record["pvp_message"]["message_id"] or len(set(ids)) != len(ids):
                raise ValueError
            if "pvp_part_sending" in record and (type(record["pvp_part_sending"]) is not int or record["pvp_part_sending"] != len(ids)):
                raise ValueError
            if "pvp_cards_edited" in record and (type(record["pvp_cards_edited"]) is not int or not 0 <= record["pvp_cards_edited"] <= len(ids)):
                raise ValueError
            if "pvp_index_complete" in record and type(record["pvp_index_complete"]) is not bool:
                raise ValueError
        except (KeyError, TypeError, ValueError, MonitorError):
            raise MonitorError("論壇修訂回執無法驗證，未重送或重建貼文。") from None
    for key, entry in state["pending"].items():
        try:
            if not ID_PATTERN.fullmatch(key) or key in state["seen"] or key in state.get("pvp_history",{}) or not isinstance(entry, dict):
                raise ValueError
            item = Article(**entry["article"])
            if any(not isinstance(value, str) for value in asdict(item).values()):
                raise ValueError
            expected_key = item.key
            if "backfill_request" in entry:
                request_id = entry["backfill_request"]
                if not isinstance(request_id,str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}",request_id):
                    raise ValueError
                expected_key = backfill_key(request_id,item.url)
                if entry.get("routing",{}).get("kind") not in {"balance","sections"}:
                    raise ValueError
            if not item.title or expected_key != key or official_url(item.url, SOURCE_URL, article=True) != item.url:
                raise ValueError
            date.fromisoformat(item.published)
            receipts = entry["delivered_to"]
            if (not isinstance(receipts, list) or any(not isinstance(receipt, str) or
                    not ID_PATTERN.fullmatch(receipt) for receipt in receipts)):
                raise ValueError
            validate_claims(entry,ID_PATTERN)
            if "routing_pending" in entry and entry["routing_pending"] is not True:
                raise ValueError
            if "routing" in entry:
                routing = entry["routing"]
                if (not isinstance(routing, dict) or routing.get("version") not in {1, 2, 3} or
                        routing.get("kind") not in {"news", "balance", "sections", "product"} or
                        not isinstance(routing.get("excerpt"), str) or len(routing["excerpt"]) > (6400 if routing.get("version") == 1 else 24000)):
                    raise ValueError
                if routing["kind"] == "sections" and not routing["excerpt"]:
                    raise ValueError
                if "section_date" in routing:
                    date.fromisoformat(routing["section_date"])
            if "pvp_message" in entry:
                if not isinstance(entry["pvp_message"],dict) or not all(re.fullmatch(r"[0-9]{17,20}",str(entry["pvp_message"].get(field,""))) for field in ["guild_id","thread_id","message_id"]):
                    raise ValueError
            if "pvp_part_ids" in entry and (not isinstance(entry["pvp_part_ids"], list) or
                    len(entry["pvp_part_ids"]) > 40 or any(not re.fullmatch(r"[0-9]{17,20}", str(i)) for i in entry["pvp_part_ids"])):
                raise ValueError
            if "pvp_part_sending" in entry and (type(entry["pvp_part_sending"]) is not int or not 1 <= entry["pvp_part_sending"] <= 39):
                raise ValueError
            if "pvp_cards_edited" in entry and (type(entry["pvp_cards_edited"]) is not int or not 0 <= entry["pvp_cards_edited"] <= len(entry.get("pvp_part_ids", []))):
                raise ValueError
            if "pvp_index_complete" in entry and type(entry["pvp_index_complete"]) is not bool:
                raise ValueError
            if "pvp_sending" in entry and ("routing" not in entry or
                    not isinstance(entry["pvp_sending"], str) or
                    not ID_PATTERN.fullmatch(entry["pvp_sending"])):
                raise ValueError
        except (TypeError, ValueError, KeyError, MonitorError):
            raise MonitorError("官網待發紀錄損壞，已停止；未重建或清空原有紀錄。") from None


def encode_state(state: dict[str, Any]) -> str:
    validate_state(state)
    body = (STATE_MARKER + "\n"
            "這是台港澳官網公告監控的獨立去重紀錄，請勿刪除或手動修改內文。\n"
            "公告以網址的雜湊識別；不儲存 Discord Webhook 或權杖。\n\n"
            "```json\n" + json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n```\n")
    if len(body) > 60000:
        raise MonitorError("官網去重 Issue 接近容量上限，已停止；需升級紀錄格式。")
    return body


def decode_state(body: str) -> dict[str, Any]:
    if not body.startswith(STATE_MARKER):
        raise MonitorError("官網去重 Issue 標記缺失，已停止；請勿刪除後重跑。")
    match = re.search(r"```json\s*\n(.*?)\n```", body, re.DOTALL)
    if match is None:
        raise MonitorError("官網去重 Issue 的 JSON 區塊缺失，已停止。")
    try:
        state = json.loads(match.group(1))
    except ValueError:
        raise MonitorError("官網去重 Issue 的 JSON 損壞，已停止。") from None
    validate_state(state)
    return state


def merge_states(states: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep all known articles and recipient receipts from valid duplicates.

    A seen key includes the first-run baseline as well as delivered articles.
    It therefore wins over an older pending copy. Keep the oldest Issue's
    initialization date, and never mutate any input or discard unreadable data.
    """
    if not states:
        raise MonitorError("沒有可合併的官網去重紀錄，已停止。")
    for state in states:
        validate_state(state)
    seen = {key for state in states for key in state["seen"]}
    history = {}
    for state in states:
        for key, record in state.get("pvp_history",{}).items():
            if key in history and history[key] != record:
                raise MonitorError("止戈歷史補發回執有衝突，已停止並保留紀錄。")
            history[key] = copy.deepcopy(record)
    pending: dict[str, Any] = {}
    for state in states:
        for key, entry in state["pending"].items():
            if key in seen or key in history:
                continue
            if key not in pending:
                pending[key] = copy.deepcopy(entry)
                pending[key]["delivered_to"] = sorted(set(entry["delivered_to"]))
            else:
                if pending[key]["article"]["url"] != entry["article"]["url"]:
                    raise MonitorError("官網待發紀錄的網址識別衝突，已停止並保留原紀錄。")
                for field in ["routing", "pvp_sending", "pvp_message", "backfill_request", "pvp_part_ids", "pvp_part_sending", "pvp_cards_edited", "pvp_index_complete"]:
                    if field in entry:
                        if field in pending[key] and pending[key][field] != entry[field]:
                            raise MonitorError("官網分流快照或待確認傳送有衝突，已保留原紀錄。")
                        pending[key][field] = copy.deepcopy(entry[field])
                claims=set(pending[key].get("delivery_claims",[]))|set(entry.get("delivery_claims",[]))
                claims-=set(pending[key]["delivered_to"])|set(entry["delivered_to"])
                if claims:pending[key]["delivery_claims"]=sorted(claims)
                else:pending[key].pop("delivery_claims",None)
                if entry.get("routing_pending") and "routing" not in pending[key]:
                    pending[key]["routing_pending"] = True
                if "routing" in pending[key]:
                    pending[key].pop("routing_pending", None)
                pending[key]["delivered_to"] = sorted(
                    set(pending[key]["delivered_to"]) | set(entry["delivered_to"]))
    merged = {"schema": 1, "source": SOURCE_URL,
              "initialized_at": states[0]["initialized_at"],
              "seen": sorted(seen), "pending": pending}
    try:receipts=merge_receipts(states)
    except ValueError:raise MonitorError("一般公告訊息回執衝突，保留原紀錄。") from None
    if receipts:merged["delivery_receipts"]=receipts
    if history:
        merged["pvp_history"] = history
    updates = {}
    for state in states:
        for key, record in state.get("forum_updates", {}).items():
            if key in updates and updates[key] != record:
                if record.get("complete") and not updates[key].get("complete"):
                    updates[key] = copy.deepcopy(record)
                elif not updates[key].get("complete") or record.get("complete"):
                    raise MonitorError("論壇修訂回執有衝突，保留原紀錄。")
            else:
                updates[key] = copy.deepcopy(record)
    if updates:
        merged["forum_updates"] = updates
    watch={}
    for state in states:
        for key,record in state.get("revision_watch",{}).items():
            if key in watch and watch[key]!=record:
                raise MonitorError("公告修訂監控回執衝突，保留原紀錄。")
            watch[key]=copy.deepcopy(record)
    if watch:merged["revision_watch"]=watch
    encode_state(merged)  # Check format and capacity before any Issue is changed.
    return merged


class GitHubIssueStore:
    def __init__(self, http: HTTPClient, token: str, repository: str):
        if not token or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise MonitorError("缺少 GITHUB_TOKEN 或 GITHUB_REPOSITORY；請透過套件的工作流程執行。")
        self.http = http
        self.api = f"https://api.github.com/repos/{repository}/issues"
        self.headers = {"Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28"}
        self.number: int | None = None

    def load(self) -> dict[str, Any] | None:
        self.number = None
        matches: dict[int, dict[str, Any]] = {}
        for page in range(1, 51):
            query = urllib.parse.urlencode({"state": "all", "sort": "created",
                                            "direction": "asc", "per_page": 100, "page": page})
            issues = self.http.json(self.api + "?" + query, "GitHub", headers=self.headers)
            if not isinstance(issues, list):
                raise MonitorError("GitHub Issue 清單格式異常，已停止。")
            for issue in issues:
                if not isinstance(issue, dict) or "pull_request" in issue:
                    continue
                body = issue.get("body") or ""
                if (issue.get("title") == STATE_TITLE or
                        isinstance(body, str) and body.startswith(STATE_MARKER)):
                    number = issue.get("number")
                    if type(number) is not int or number <= 0:
                        raise MonitorError("GitHub 去重 Issue 編號異常，已停止。")
                    matches[number] = issue
            if len(issues) < 100:
                break
        else:
            raise MonitorError("專案 Issue 數量超出查找上限，已停止，未建立新紀錄。")
        if not matches:
            return None
        states = []
        # The oldest number is stable even if another Issue is closed or updated.
        for number in sorted(matches):
            body = matches[number].get("body") or ""
            try:
                if not isinstance(body, str):
                    raise MonitorError("Issue 內文格式異常。")
                states.append(decode_state(body))
            except MonitorError as exc:
                raise MonitorError(f"官網去重 Issue #{number} 無法讀取：{exc}") from None
        state = merge_states(states) if len(states) > 1 else states[0]
        self.number = min(matches)
        if state != states[0]:
            # Persist the full union before the source scan or any Discord send.
            # Other Issues remain intact; subsequent runs converge on this one.
            self.save(state)
        if len(states) > 1:
            print(f"已整合 {len(states)} 份官網去重紀錄，沿用 Issue #{self.number}；"
                  f"已記錄 {len(state['seen'])} 篇，待發 {len(state['pending'])} 篇。")
        return state

    def save(self, state: dict[str, Any]) -> None:
        body = encode_state(state)
        if self.number is None:
            result = self.http.json(self.api, "GitHub", method="POST",
                                    payload={"title": STATE_TITLE, "body": body}, headers=self.headers)
            if not isinstance(result, dict) or not isinstance(result.get("number"), int):
                raise MonitorError("GitHub 未確認去重 Issue 建立結果；請檢查 Issues 再重跑。")
            self.number = result["number"]
        else:
            self.http.json(f"{self.api}/{self.number}", "GitHub", method="PATCH",
                           payload={"body": body}, headers=self.headers)


def parse_webhooks(value: str) -> list[str]:
    result = []
    for line in value.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = urllib.parse.urlsplit(line)
        valid_hosts = {"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"}
        if (parts.scheme != "https" or parts.netloc not in valid_hosts or parts.fragment or
                not re.fullmatch(r"/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9._-]+", parts.path)):
            raise MonitorError("OFFICIAL_DISCORD_WEBHOOK_URLS 格式錯誤；請一行只貼一條完整 Webhook。")
        query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        if (set(query) - {"wait", "thread_id"} or
                ("thread_id" in query and (len(query["thread_id"]) != 1 or
                                           not query["thread_id"][0].isdigit()))):
            raise MonitorError("Webhook 含不支援的參數；請使用 Discord 複製的原始網址。")
        # Normalise wait=true so equivalent URLs share the same delivery receipt.
        query["wait"] = ["true"]
        url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                       urllib.parse.urlencode(sorted(query.items()), doseq=True), ""))
        if url not in result:
            result.append(url)
    if not result:
        raise MonitorError("OFFICIAL_DISCORD_WEBHOOK_URLS 未設定；請在 discord-production 新增此 Secret。")
    return result


def webhook_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


def clip(value: str, units: int) -> str:
    # Discord limits count UTF-16 units; emoji can occupy two units.
    raw = value.encode("utf-16-le")
    if len(raw) <= units * 2:
        return value
    return raw[:(units - 1) * 2].decode("utf-16-le", errors="ignore") + "…"


def discord_payload(article: Article, *, test: bool = False) -> dict[str, Any]:
    return {
        "username": "燕雲快報｜官網公告",
        "content": ("🧪 **官網公告測試成功！**以下為既有公告示範。" if test else
                    "📜 **《燕雲十六聲》台港澳官方新公告**"),
        "allowed_mentions": {"parse": []},
        "embeds": [{
            "title": clip(article.title, 256), "url": article.url,
            "description": clip(article.summary, 600) or "點擊標題閱讀官方完整公告。",
            "color": 0xC59A52,
            "fields": [{"name": "官方發布日期", "value": article.published.replace("-", "/"),
                        "inline": True}],
            "footer": {"text": "台港澳官方網站｜摘要摘自公告列表"},
        }],
    }


def send_discord(http: HTTPClient, webhook: str, article: Article, *, test: bool = False) -> str:
    result = http.json(webhook, "Discord", method="POST",
                       payload=discord_payload(article, test=test))
    if not isinstance(result, dict) or not re.fullmatch(r"[0-9]{17,20}",str(result.get("id",""))):
        raise MonitorError("Discord 未確認訊息建立結果，未記錄為推播成功。")
    return str(result["id"])


@dataclass(frozen=True)
class BodyBlock:
    text: str
    level: int = 0


class ArticleBodyParser(HTMLParser):
    """Read visible article blocks; menus, scripts and footers are excluded."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.root: int | None = None
        self.found = False
        self.parts: list[str] = []
        self.block_tag = ""
        self.blocks: list[BodyBlock] = []
        self.hidden_at: list[int] = []
        self.body_images = 0
        self.body_image_urls: list[str] = []

    def flush(self) -> None:
        text = clean_text("".join(self.parts))
        if text:
            level = int(self.block_tag[1]) if re.fullmatch(r"h[1-6]", self.block_tag) else 0
            self.blocks.append(BodyBlock(text, level))
        self.parts = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "artText" in (a.get("class") or "").split():
            self.root = len(self.stack) + 1
            self.found = True
        if tag not in VOID_TAGS:
            self.stack.append(tag)
            if (tag in {"script", "style", "noscript"} or "hidden" in a or
                    a.get("aria-hidden") == "true" or
                    re.search(r"display\s*:\s*none", a.get("style") or "", re.I)):
                self.hidden_at.append(len(self.stack))
        if self.root and not self.hidden_at:
            if (tag == "img" and "hidden" not in a and a.get("aria-hidden") != "true"
                    and not re.search(r"display\s*:\s*none", a.get("style") or "", re.I)
                    and any((a.get(attr) or "").strip() and not (a.get(attr) or "").strip().lower().startswith(("data:", "javascript:", "#"))
                            for attr in ("src", "data-src", "data-original"))):
                self.body_images += 1
                for attr in ("data-original","data-src","src"):
                    value=(a.get(attr) or "").strip()
                    if value and not value.lower().startswith(("data:","javascript:","#")):
                        self.body_image_urls.append(value)
                        break
            if tag in {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6"}:
                self.flush()
                self.block_tag = tag
            elif tag == "br":
                self.flush()

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index] == tag:
                if self.root and not self.hidden_at and (tag == self.block_tag or index + 1 == self.root):
                    self.flush()
                    self.block_tag = ""
                if self.root and index + 1 <= self.root:
                    self.root = None
                self.hidden_at = [depth for depth in self.hidden_at if depth <= index]
                del self.stack[index:]
                return

    def handle_data(self, text):
        if self.root and not self.hidden_at:
            self.parts.append(text)


def heading_level(block: BodyBlock) -> int:
    if block.level:
        return block.level
    text = block.text
    # The older site uses short standalone paragraphs instead of h4 headings.
    if len(text) > 55 or re.search(r"[。！？；]", text) or re.match(r"\d+\s*[、.．]", text):
        return 0
    if re.fullmatch(r"[〖【].+[〗】]", text):
        return 5
    if re.fullmatch(r"(?:鳴金|牽絲|裂石|破竹)[·・．.]?.{1,3}(?:流派)?[：:]?", text):
        return 6
    if re.search(r"優化|最佳化|改善|改良|調整|修復|修正|平衡|更新|體驗", text):
        return 6
    return 0


def pvp_heading(text: str) -> bool:
    # Negations such as 非止戈 must never count as PvP confirmation.
    return (len(text) <= 55 and bool(re.search(r"止戈|\bPvP\b", text, re.I)) and
            not re.search(r"非止戈|止戈以外|止戈外|非\s*PvP|\bPvE\b|副本|非玩家", text, re.I) and
            bool(re.search(r"優化|最佳化|改善|改良|提升|調整|修復|修正|平衡|更新", text)))


def extract_pvp_sections(html: str, *, within_heading: str = "") -> str:
    parser = ArticleBodyParser()
    parser.feed(html)
    parser.close()
    parser.flush()
    if not parser.found or not parser.blocks:
        raise MonitorError("公告內文未能完整解析，保留待分流紀錄。")
    if within_heading:
        normalize = lambda text: re.sub(r"\s+","",text).replace("(","（").replace(")","）")
        matches = [i for i,b in enumerate(parser.blocks) if normalize(b.text) == normalize(within_heading) and heading_level(b)]
        if len(matches) != 1:
            raise MonitorError("指定日期的公告章節無法唯一確認，未混用其他日期內容。")
        start = matches[0]
        level = heading_level(parser.blocks[start])
        end = next((i for i in range(start+1,len(parser.blocks)) if parser.blocks[i].level and parser.blocks[i].level <= level),len(parser.blocks))
        parser.blocks = parser.blocks[start+1:end]
    output: list[str] = []
    index = 0
    while index < len(parser.blocks):
        block = parser.blocks[index]
        level = heading_level(block)
        if not level or not pvp_heading(block.text):
            index += 1
            continue
        lines = [block.text]
        last_number = 0
        index += 1
        while index < len(parser.blocks):
            following = parser.blocks[index]
            boundary = heading_level(following)
            if boundary and boundary <= level:
                break
            number = re.match(r"^(\d{1,2})\s*[、.．]", following.text)
            # Some old patch notes concatenate the next numbered list without a
            # heading. Stop at a numbering reset rather than append that list.
            if number and last_number and int(number[1]) < last_number:
                break
            if number:
                last_number = int(number[1])
            lines.append(following.text)
            index += 1
        if len(lines) > 1:
            output.append("\n".join(lines))
    return "\n\n".join(output)


def balance_title(title: str) -> bool:
    return dedicated_balance(title)


def combat_heading(text: str) -> bool:
    """Shared PVE/PVP heading rule; cosmetic repairs never become combat."""
    return shared_combat_heading(text)

def extract_combat_sections(html: str, *, dedicated: bool = False,
                            within_heading: str = "") -> str:
    parser = ArticleBodyParser()
    parser.feed(html)
    parser.close()
    parser.flush()
    blocks = parser.blocks
    if parser.found and not blocks and parser.body_images:
        raise ImageOnlyArticle("官方正文僅有圖片，無法自動確認流派與戰鬥章節。")
    if not parser.found or not blocks:
        raise MonitorError("公告內文未能完整解析，保留待分流紀錄。")
    if within_heading:
        normalize = lambda t: re.sub(r"\s+", "", t).replace("(", "（").replace(")", "）")
        matches = [i for i, b in enumerate(blocks)
                   if heading_level(b) and normalize(b.text) == normalize(within_heading)]
        if len(matches) != 1:
            raise MonitorError("指定日期的公告章節無法唯一確認，未混用其他日期內容。")
        start = matches[0]
        level = heading_level(blocks[start])
        end = next((i for i in range(start + 1, len(blocks))
                    if blocks[i].level and blocks[i].level <= level), len(blocks))
        blocks = blocks[start + 1:end]
    selected = []
    index = 0
    while index < len(blocks):
        block = blocks[index]
        level = heading_level(block)
        if dedicated:
            selected.append(block)
            index += 1
        elif level and combat_heading(block.text):
            selected.append(block)
            index += 1
            while index < len(blocks):
                following = blocks[index]
                boundary = heading_level(following)
                if boundary and boundary <= level:
                    break
                selected.append(following)
                index += 1
        else:
            index += 1
    lines = []
    for block in selected:
        level = heading_level(block)
        # Discord renders real heading sizes in message content. Embeds only
        # contain the source/date card; article sections stay in message content.
        prefix = ("## " if level <= 5 else "### ") if level else ""
        lines.append(prefix + ("**" + block.text + "**" if level else block.text))
    body = "\n\n".join(lines)
    if len(body.encode("utf-16-le")) // 2 > 24000:
        raise MonitorError("流派與戰鬥章節超出單篇整理上限，已保留待人工核對。")
    return body


def route_article(http: HTTPClient, article: Article, *, within_heading: str = "",force_general:bool=False) -> dict[str, Any]:
    dedicated = balance_title(article.title)
    product = not within_heading and not force_general and "/hmt/news/official/" in article.url and dedicated_product(article.title)
    if "/jm/activity/" in article.url and not dedicated:
        return {"version": 3, "kind": "news", "excerpt": ""}
    # Only pending/new articles reach this function. Previously seen history is
    # not downloaded again or backfilled into the new forum.
    try:
        raw = http.request(article.url, "官網")
        html=raw.decode("utf-8-sig")
        if product:
            parser=ArticleBodyParser();parser.feed(html);parser.close();parser.flush()
            if any(heading_level(block) and mixed_heading(block.text) for block in parser.blocks):product=False
        excerpt = extract_combat_sections(html, dedicated=dedicated,
                                          within_heading=within_heading)
    except ImageOnlyArticle:
        if within_heading:
            raise MonitorError("指定日期的公告章節為圖片，未能確認完整文字。") from None
        if product:
            return {"version":3,"kind":"product","excerpt":""}
        if not dedicated:
            raise
        print("::warning::流派平衡公告正文為圖片，本次只提供官方完整公告連結。")
        excerpt = ""
    except (MonitorError, UnicodeError) as exc:
        if product:
            return {"version":3,"kind":"product","excerpt":""}
        if not dedicated or within_heading:
            reason = str(exc) if isinstance(exc, MonitorError) else "官網頁面編碼無法解析。"
            raise MonitorError("一般公告內文暫時無法核對流派與戰鬥章節，保留待分流紀錄。"
                               + " 原因：" + reason + "｜" + article.url) from None
        # The exact title alone is sufficient to route a dedicated announcement.
        # An unavailable body must never produce an invented PvP summary.
        print("::warning::流派平衡公告內文暫時無法擷取，本次只提供官方完整公告連結。")
        excerpt = ""
    return {"version": 3, "kind": "balance" if dedicated else "sections" if excerpt else "product" if product else "news",
            "excerpt": excerpt, **({"dispatch_contract":1} if excerpt else {})}


def pvp_target(http: HTTPClient, value: str, *, strict:bool=False) -> dict[str, str] | None:
    if not value.strip():
        print("::notice::止戈論壇尚未設定 PVP_DISCORD_WEBHOOK_URL；相關公告會保留待發。")
        return None
    try:
        hooks = parse_webhooks(value)
    except MonitorError:
        raise MonitorError("PVP_DISCORD_WEBHOOK_URL 格式錯誤，請設定論壇的原始 Webhook 網址。") from None
    if len(hooks) != 1:
        raise MonitorError("PVP_DISCORD_WEBHOOK_URL 請只設定一個止戈論壇 Webhook。")
    parts = urllib.parse.urlsplit(hooks[0])
    if "thread_id" in urllib.parse.parse_qs(parts.query):
        raise MonitorError("止戈分流會為每篇公告建立論壇貼文，Webhook 請不要附上 thread_id。")
    hook = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    info = http.json(hook, "Discord")
    if (not isinstance(info, dict) or info.get("type") != 1 or
            info.get("id") != parts.path.split("/")[-2] or
            not all(re.fullmatch(r"[0-9]{17,20}", str(info.get(k, ""))) for k in ["guild_id", "channel_id"])):
        raise MonitorError("止戈論壇 Webhook 資料無法驗證，未發送訊息。")
    if strict:
        config=Path(__file__).with_name("official-forum-settings.json")
        allowed=json.loads(config.read_text(encoding="utf-8")).get("channels",{}) if config.exists() else {}
        if info["channel_id"] not in allowed:
            raise MonitorError("流派 Webhook 與既有論壇設定不符，未發送或另建貼文。")
    print("止戈論壇 Webhook 已驗證。伺服器 ID：" + info["guild_id"] + "；論壇頻道 ID：" + info["channel_id"])
    identity = "pvp-forum:" + info["guild_id"] + ":" + info["channel_id"]
    return {"url": hook + "?wait=true", "key": webhook_key(identity),
            "guild": info["guild_id"], "channel": info["channel_id"], "webhook_id": info["id"]}


def verify_general_targets(http, webhooks, forum):
    """Read-only identity check. No credentials or chat data are printed."""
    known_forums=set()
    for filename in ("official-forum-settings.json","discord-product-tags.json"):
        cfg=Path(__file__).with_name(filename)
        if cfg.exists():
            known_forums.update(json.loads(cfg.read_text(encoding="utf-8")).get("channels",{}))
    if forum:known_forums.add(forum["channel"])
    destinations=set(); metadata={}
    for url in webhooks:
        parts=urllib.parse.urlsplit(url)
        hook=url.split("?")[0];info=http.json(hook,"Discord")
        if not isinstance(info,dict) or info.get("type")!=1 or info.get("id")!=parts.path.split("/")[-2] or not all(re.fullmatch(r"[0-9]{17,20}",str(info.get(k,""))) for k in ("guild_id","channel_id")):
            raise MonitorError("一般公告 Webhook 身分無法確認，保留原去重紀錄。")
        channel=info["channel_id"];thread=urllib.parse.parse_qs(parts.query).get("thread_id",[""])[0]
        if channel in known_forums:
            raise MonitorError("一般公告 Webhook 指向既有流派或商品論壇，停止避免錯發。")
        dest=(info["guild_id"],thread or channel)
        if dest in destinations:
            raise MonitorError("一般公告有重複目的頻道，停止避免重發，保留原去重紀錄。")
        destinations.add(dest);metadata[webhook_key(url)]={"guild":dest[0],"channel":dest[1],"webhook_id":info["id"],"url":url,"thread":thread}
        print("一般公告 Webhook 已核對：伺服器 "+dest[0]+"；目的頻道 "+dest[1])
    return metadata

def combat_metadata(article, routing):
    text=article.title+"\n"+routing.get("excerpt","")
    version=re.search(r"(?<![0-9.])([0-9]+(?:\.[0-9]+){1,3}[A-Za-z]?)\s*版本",text)
    # Distinct explicit modes, never infer PvE/PvP from game names.
    modes=[]
    if re.search(r"\bPvE\b|副本|非止戈",text,re.I):modes.append("PVE")
    if re.search(r"\bPvP\b|(?<!非)止戈",text,re.I):modes.append("PVP")
    effective=[]
    for match in re.finditer(r"(20[0-9]{2})\s*[年/.-]\s*([0-9]{1,2})\s*[月/.-]\s*([0-9]{1,2})\s*日?[^。\n]{0,10}(?:生效|實施|实施)",text):
        try:effective.append(date(int(match[1]),int(match[2]),int(match[3])).isoformat())
        except ValueError:pass
    return {"server":"國際服（台港澳）","version":version[1] if version else "未明示",
            "mode":"／".join(modes) if modes else "未明示",
            "effective":"／".join(sorted(set(effective))) if effective else "未明示（發布日不等於生效日）"}


def legacy_pvp_payload(article: Article, routing: dict[str, Any], *, test: bool = False) -> dict[str, Any]:
    dedicated = routing["kind"] == "balance"
    excerpt = routing["excerpt"]
    description = ("完整流派平衡公告，適用範圍依官方各段說明。" if dedicated else
                   "以下摘錄官方明確標示的止戈調整章節。")
    if excerpt:
        description += "\n\n" + excerpt
        if excerpt.endswith("…"):
            description += "\n其餘內容請查看官方完整公告。"
    elif dedicated:
        description += "\n請開啟官方原文，查看完整調整內容。"
    payload = discord_payload(article, test=test)
    payload["username"] = "燕雲茶館｜止戈情報"
    payload["thread_name"] = clip(("【測試】" if test else "") + article.title +
                                  ("" if dedicated else "｜止戈調整"), 100)
    payload["content"] = "⚔️ **" + ("止戈分流測試" if test else
                                "台港澳官方流派平衡公告" if dedicated else "台港澳官方止戈調整") + "**"
    embed = payload["embeds"][0]
    embed["description"] = clip(description, 3800)
    if routing.get("section_date"):
        embed["fields"][0] = {"name":"本次調整日期","value":routing["section_date"].replace("-","/"),"inline":True}
    embed["color"] = 0x55734C
    embed["footer"] = {"text": "台港澳官方網站｜止戈段落依官方章節標題摘錄"}
    return payload


def forum_chunks(article: Article, routing: dict[str, Any]) -> list[str]:
    if routing.get("version", 1) == 1:
        return [legacy_pvp_payload(article, routing)["content"]]
    intro = "⚔️ **台港澳官方流派與戰鬥調整**\n\n"
    body = routing["excerpt"] or "請開啟下方官方原文，查看完整調整內容。"
    chunks = []
    current = intro
    paragraphs = body.split("\n\n")
    # Keep each heading with its first paragraph whenever they fit together.
    groups = []
    for paragraph in paragraphs:
        if groups and groups[-1].startswith("#") and "\n\n" not in groups[-1]:
            groups[-1] += "\n\n" + paragraph
        else:
            groups.append(paragraph)
    for group in groups:
        while len(group.encode("utf-16-le")) // 2 > 1850:
            piece = clip(group, 1850)[:-1]
            split = max(piece.rfind("。") + 1, piece.rfind("\n") + 1)
            if split < len(piece) // 2:
                split = len(piece)
            paragraphs_piece, group = piece[:split], group[split:]
            if current.strip():
                chunks.append(current.strip())
            chunks.append(paragraphs_piece)
            current = ""
        candidate = current + ("\n\n" if current and not current.endswith("\n\n") else "") + group
        if len(candidate.encode("utf-16-le")) // 2 > 1850:
            chunks.append(current.strip())
            current = group
        else:
            current = candidate
    if current.strip():
        chunks.append(current.strip())
    if len(chunks) > 20:
        raise MonitorError("公告整理段數超出上限，保留原文待核對。")
    return chunks


def forum_title(article: Article, routing: dict[str, Any]) -> str:
    if balance_title(article.title):
        return article.title
    version = re.search(r"(\d+(?:\.\d+)?)版本", article.title)
    day = routing.get("section_date", "")
    if version and day:
        parsed = date.fromisoformat(day)
        return f"{parsed.month}月{parsed.day}日{version[1]}版本流派平衡調整公告"
    return article.title + "｜流派與戰鬥調整"


FLOW_CARD_COLORS = {"鳴金": 0xD3AF63, "牽絲": 0x59A99C,
                    "裂石": 0xBD8068, "破竹": 0x9782BF}


def utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def flow_card_name(title: str) -> str:
    match = re.fullmatch(r"(鳴金|牽絲|裂石|破竹)[·・．.\s]?([^\W\d_]{1,2}?)(?:流派)?[：:]?", title.strip())
    if not match or match[2] in {"流派", "調整", "體驗"}:
        return ""
    return match[1] + "·" + match[2]


def clean_card_title(title: str) -> str:
    title = title.strip("【】〖〗：: ")
    return re.sub(r"^[一二三四五六七八九十百\d]+[、.．]\s*", "", title).strip("：: ")


def split_card_text(text: str, limit: int = 3800) -> list[str]:
    chunks, current = [], ""
    for paragraph in text.split("\n\n"):
        while utf16_units(paragraph) > limit:
            piece = clip(paragraph, limit)[:-1]
            boundary = max(piece.rfind("。") + 1, piece.rfind("\n") + 1)
            if boundary < len(piece) // 2:
                boundary = len(piece)
            if current:
                chunks.append(current)
                current = ""
            chunks.append(paragraph[:boundary])
            paragraph = paragraph[boundary:]
        candidate = current + ("\n\n" if current else "") + paragraph
        if utf16_units(candidate) > limit:
            chunks.append(current)
            current = paragraph
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def forum_cards(article: Article, routing: dict[str, Any]) -> list[dict[str, Any]]:
    """Use official headings as boundaries; never infer a skill's flow or PvP scope."""
    sections, preamble, current = [], [], None
    scope = ""
    for paragraph in routing["excerpt"].split("\n\n"):
        heading = re.fullmatch(r"(#{2,3})\s+\*\*(.+?)\*\*", paragraph.strip())
        if heading:
            if current is not None:
                sections.append(current)
            title = clean_card_title(heading[2])
            if len(heading[1]) == 2:
                scope = title
            current = {"title": title, "scope": scope, "flow": flow_card_name(title), "paragraphs": []}
        elif paragraph.strip():
            (current["paragraphs"] if current is not None else preamble).append(paragraph.strip())
    if current is not None:
        sections.append(current)
    # Introductory greetings are replaced by the compact source/date overview.
    # Bodies without recognizable headings still retain their full content.
    if not sections and preamble:
        sections = [{"title": "調整內容", "scope": "", "flow": "", "paragraphs": preamble}]
    flows, common = {}, []
    for section in sections:
        if not section["paragraphs"]:
            continue
        if section["flow"]:
            flows.setdefault(section["flow"], []).append(section)
        else:
            common.append(section)
    groups = []
    for name, items in flows.items():
        bodies = []
        for item in items:
            body = "\n\n".join(item["paragraphs"])
            if len(items) > 1 and item["scope"]:
                body = "**" + item["scope"] + "**\n\n" + body
            bodies.append(body)
        groups.append((name, "flow", "\n\n".join(bodies)))
    groups.extend((s["title"], "common", "\n\n".join(s["paragraphs"])) for s in common)
    version = re.search(r"\d+(?:\.\d+)?版本", article.title)
    footer = version[0] if version else "官方調整公告"
    cards = []
    for name, kind, body in groups:
        body = re.sub(r"^(\d{1,2})\s*[、.．]\s*", r"**\1.** ", body, flags=re.M)
        body = re.sub(r"「[^「」\n]{1,36}」", lambda m: "**" + m[0] + "**", body)
        color = FLOW_CARD_COLORS[name[:2]] if kind == "flow" else 0x77838E
        if kind != "flow":
            if "止戈" in name:
                color = 0xCE925C
            elif "覺障林" in name or "副本" in name:
                color = 0x729A78
            elif "奇術" in name:
                color = 0x709AC0
        for index, description in enumerate(split_card_text(body)):
            title = name + ("（續）" if index else "")
            cards.append({"name": name, "kind": kind, "embed": {
                "title": clip(title, 256), "description": description, "color": color,
                "author": {"name": "流派調整" if kind == "flow" else "共通與玩法調整"},
                "footer": {"text": footer}}})
    if len(cards) > 39:
        raise MonitorError("流派小卡超出單篇整理上限，保留待核對。")
    return cards


def forum_overview(article: Article, routing: dict[str, Any], cards: list[dict[str, Any]],
                   *, post=None, ids=None) -> dict[str, Any]:
    fields = [{"name": "本次調整日期" if routing.get("section_date") else "官方發布日期",
               "value": routing.get("section_date", article.published).replace("-", "/"), "inline": True}]
    if routing.get("dispatch_contract")==1:
        meta=combat_metadata(article,routing)
        fields.extend({"name":label,"value":meta[key],"inline":True} for key,label in [("server","伺服器"),("version","適用版本"),("mode","適用玩法"),("effective","生效日期")])
    for kind, label in [("flow", "流派調整"), ("common", "共通與玩法調整")]:
        seen, labels = set(), []
        for index, card in enumerate(cards, 1):
            if card["kind"] != kind or card["name"] in seen:
                continue
            seen.add(card["name"])
            name = clip(card["name"], 24)
            if post and ids and len(ids) > index:
                name = "[" + name + "](https://discord.com/channels/" + post["guild_id"] + "/" + post["thread_id"] + "/" + ids[index] + ")"
            labels.append(name)
        value = ""
        for name in labels:
            candidate = value + ("\n" if value else "") + name
            if utf16_units(candidate) > 950:
                fields.append({"name": label, "value": value, "inline": False})
                value = name
            else:
                value = candidate
        if value:
            fields.append({"name": label, "value": value, "inline": False})
    return {"title": clip(forum_title(article, routing), 256), "url": article.url,
            "description": "點選名稱，直接查看對應調整。" if ids else
                           "流派調整各自分卡；共通調整與玩法內容另外整理。" if cards else
                           "[閱讀官方完整公告](" + article.url + ")",
            "color": 0xC59A52, "fields": fields,
            "footer": {"text": "台港澳官方公告"}}


def forum_messages(article: Article, routing: dict[str, Any]) -> list[dict[str, Any]]:
    if routing.get("version", 1) < 3:
        return [{"content": text, "embeds": []} for text in forum_chunks(article, routing)]
    cards = forum_cards(article, routing)
    return [{"content": "", "embeds": [forum_overview(article, routing, cards)]}] + [
        {"content": "", "embeds": [card["embed"]]} for card in cards]


def canonical_embeds(embeds) -> list[dict[str, Any]]:
    return [{k: e[k] for k in ["title", "url", "description", "color", "fields", "footer", "author"] if k in e}
            for e in embeds]


def same_forum_message(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    return ((actual.get("content") or "") == (expected.get("content") or "") and
            canonical_embeds(actual.get("embeds", [])) == canonical_embeds(expected.get("embeds", [])))


def pvp_payload(article: Article, routing: dict[str, Any], *, test: bool = False) -> dict[str, Any]:
    if routing.get("version", 1) == 1:
        return legacy_pvp_payload(article, routing, test=test)
    if routing.get("version") == 3:
        return {**forum_messages(article, routing)[0], "username": "燕雲茶館｜流派情報",
                "thread_name": clip(("【測試】" if test else "") + forum_title(article, routing), 100),
                "allowed_mentions": {"parse": []}}
    payload = discord_payload(article)
    payload["username"] = "燕雲茶館｜流派情報"
    payload["thread_name"] = clip(("【測試】" if test else "") + forum_title(article, routing), 100)
    payload["content"] = forum_chunks(article, routing)[0]
    if test:
        payload["content"] = "🧪 **論壇格式測試**\n\n" + payload["content"]
    embed = payload["embeds"][0]
    embed["title"] = clip(forum_title(article, routing), 256)
    embed["description"] = "[閱讀官方完整公告](" + article.url + ")"
    embed["color"] = 0x55734C
    embed["footer"] = {"text": "台港澳官方網站｜流派、PvE 與 PvP 調整"}
    if routing.get("section_date"):
        embed["fields"][0] = {"name": "本次調整日期", "value": routing["section_date"].replace("-", "/"), "inline": True}
    return payload


def forum_bot_settings(http: HTTPClient, target: dict[str, Any], token: str) -> None:
    """Use an existing bot only to read forum tags and edit thread metadata."""
    config_path = Path(__file__).with_name("official-forum-settings.json")
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
        tag = config.get("channels", {}).get(target["channel"], {}).get("更新情報")
        if tag:
            if not re.fullmatch(r"[0-9]{17,20}", str(tag)):
                raise MonitorError("更新情報標籤 ID 格式錯誤。")
            target["tags"] = [tag]
            print("已載入論壇「更新情報」自動標籤設定。標籤 ID：" + tag)
    if not token:
        print("::notice::未提供論壇 Bot 權杖；可更新訊息內文，論壇標題編輯須由管理員操作。")
        return
    headers = {"Authorization": "Bot " + token}
    channel = http.json("https://discord.com/api/v10/channels/" + target["channel"], "Discord", headers=headers)
    if channel.get("id") != target["channel"] or channel.get("guild_id") != target["guild"] or channel.get("type") != 15:
        raise MonitorError("Bot 讀取到的論壇與 Webhook 不符，未套用標籤。")
    tags = [t["id"] for t in channel.get("available_tags", []) if t.get("name", "").strip() == "更新情報"]
    if len(tags) != 1 or not re.fullmatch(r"[0-9]{17,20}", str(tags[0])):
        raise MonitorError("論壇找不到唯一的「更新情報」標籤，未自動建立或猜測標籤。")
    target["tags"] = tags
    target["bot_headers"] = headers
    print("已讀取論壇「更新情報」標籤 ID：" + tags[0])


def webhook_message_url(target: dict[str, Any], thread: str, message_id: str) -> str:
    return target["url"].split("?")[0] + "/messages/" + message_id + "?thread_id=" + thread


def send_forum_parts(http: HTTPClient, target: dict[str, Any], article: Article,
                     routing: dict[str, Any], entry: dict[str, Any], save) -> None:
    messages = forum_messages(article, routing)
    post = entry["pvp_message"]
    ids = entry.setdefault("pvp_part_ids", [post["message_id"]])
    for index in range(len(ids), len(messages)):
        if entry.get("pvp_part_sending") is not None:
            raise MonitorError("論壇有一段傳送結果尚待核對，未重複發送。")
        entry["pvp_part_sending"] = index
        try:
            save()
        except MonitorError:
            del entry["pvp_part_sending"]
            raise
        try:
            url = target["url"] + "&thread_id=" + post["thread_id"]
            result = http.json(url, "Discord", method="POST", payload={
                **messages[index], "username": "燕雲茶館｜流派情報",
                "allowed_mentions": {"parse": []}, "flags": 4096})
            if (not isinstance(result, dict) or result.get("channel_id") != post["thread_id"] or
                    not re.fullmatch(r"[0-9]{17,20}", str(result.get("id", "")))):
                raise MonitorError("論壇段落發送結果尚未確認，未重送。")
            if routing.get("version") == 3 and not same_forum_message(result, messages[index]):
                raise MonitorError("Discord 尚未確認小卡內容，保留待核對，未重送。")
        except HTTPRequestError as exc:
            if exc.status in {400, 401, 403, 404, 405, 413, 415, 429}:
                del entry["pvp_part_sending"]
                save()
            raise
        ids.append(result["id"])
        del entry["pvp_part_sending"]
        if routing.get("version") == 3:
            entry["pvp_cards_edited"] = len(ids)
        save()


def update_forum_cards(http: HTTPClient, target: dict[str, Any], article: Article,
                       routing: dict[str, Any], entry: dict[str, Any], save) -> None:
    """Reuse the bot's recorded messages and then add cards within that thread."""
    post = entry["pvp_message"]
    ids = entry.setdefault("pvp_part_ids", [post["message_id"]])
    messages = forum_messages(article, routing)
    if len(ids) > len(messages):
        raise MonitorError("原訊息數多於本次小卡數，保留原文待核對；未刪除討論。")
    if entry.get("pvp_part_sending") is not None:
        raise MonitorError("論壇有一張小卡尚待確認發送結果，未重複發布。")
    for index in range(entry.get("pvp_cards_edited", 0), len(ids)):
        url = webhook_message_url(target, post["thread_id"], ids[index])
        existing = http.json(url, "Discord")
        if existing.get("webhook_id") != target["webhook_id"] or existing.get("channel_id") != post["thread_id"]:
            raise MonitorError("小卡修訂訊息不屬於此論壇 Webhook，未覆蓋。")
        payload = {**messages[index], "allowed_mentions": {"parse": []}}
        result = http.json(url, "Discord", method="PATCH", payload=payload)
        if result.get("id") != ids[index] or result.get("channel_id") != post["thread_id"] or not same_forum_message(result, payload):
            raise MonitorError("Discord 尚未確認小卡更新結果，保留修訂回執。")
        entry["pvp_cards_edited"] = index + 1
        save()
    send_forum_parts(http, target, article, routing, entry, save)
    if not entry.get("pvp_index_complete"):
        cards = forum_cards(article, routing)
        payload = {"content": "", "embeds": [forum_overview(article, routing, cards, post=post, ids=ids)],
                   "allowed_mentions": {"parse": []}}
        result = http.json(webhook_message_url(target, post["thread_id"], post["message_id"]),
                           "Discord", method="PATCH", payload=payload)
        if result.get("id") != post["message_id"] or result.get("channel_id") != post["thread_id"] or not same_forum_message(result, payload):
            raise MonitorError("Discord 尚未確認流派目錄更新，保留修訂回執。")
        entry["pvp_index_complete"] = True
        save()


def finish_forum_post(http: HTTPClient, target: dict[str, Any], article: Article,
                      routing: dict[str, Any], entry: dict[str, Any], save) -> None:
    if routing.get("version") == 3:
        update_forum_cards(http, target, article, routing, entry, save)
    else:
        send_forum_parts(http, target, article, routing, entry, save)


def send_pvp(http: HTTPClient, target: dict[str, str], article: Article,
             routing: dict[str, Any], *, test: bool = False) -> dict[str, Any]:
    payload = pvp_payload(article, routing, test=test)
    if target.get("tags"):
        payload["applied_tags"] = target["tags"]
    result = http.json(target["url"], "Discord", method="POST", payload=payload)
    if (not isinstance(result, dict) or
            not re.fullmatch(r"[0-9]{17,20}", str(result.get("id", ""))) or
            not re.fullmatch(r"[0-9]{17,20}", str(result.get("channel_id", ""))) or
            result["channel_id"] == target["channel"]):
        raise MonitorError("Discord 尚未確認論壇貼文建立結果；已保留傳送狀態，請核對論壇。")
    if routing.get("version") == 3 and not same_forum_message(result, payload):
        raise MonitorError("Discord 尚未確認小卡目錄內容；已保留傳送狀態，請核對論壇。")
    return result


def process_scan(articles: list[Article], store: GitHubIssueStore, state: dict[str, Any] | None,
                 webhooks: list[str], send, *, route=None, forum=None, send_forum=None,
                 finish_forum=None) -> str:
    """Use one durable queue; record news and forum receipts independently."""
    if not articles or not webhooks:
        raise MonitorError("官網清單或一般公告 Webhook 為空，未修改紀錄。")
    if state is None:
        store.save(new_state(articles))
        return f"初始化完成：已記錄 {len(articles)} 篇既有公告；沒有推播舊文。"
    validate_state(state)
    known = set(state["seen"])
    added = 0
    for article in articles:
        if article.key not in known and article.key not in state["pending"]:
            entry = {"article": asdict(article), "delivered_to": []}
            if route is not None:
                entry["routing_pending"] = True
            state["pending"][article.key] = entry
            added += 1
    if added:
        store.save(state)
    targets = [(url, webhook_key(url)) for url in webhooks]
    completed = 0
    product_only = 0
    image_review = 0
    errors: list[str] = []
    pending_keys = sorted(state["pending"], key=lambda key: (
        state["pending"][key]["article"]["published"], state["pending"][key]["article"]["url"]))
    for key in pending_keys:
        entry = state["pending"][key]
        article = Article(**entry["article"])
        try:
            if entry.get("routing_pending"):
                if route is None:
                    raise MonitorError("有尚待分流的公告，請使用新版工作流程繼續。")
                try:
                    entry["routing"] = route(article)
                except ImageOnlyArticle:
                    # The title is not a dedicated balance announcement. The
                    # ordinary news link must not be held hostage by image OCR.
                    # Keep unresolved forum routing in the durable queue and
                    # acknowledge each successful ordinary-news recipient.
                    if balance_title(article.title) or entry.get("backfill_request"):
                        raise
                    for url, target_key in targets:
                        if target_key not in entry["delivered_to"]:
                            try:send_once(state,entry,key,target_key,lambda:send(url,article),store.save,encode_state,MonitorError)
                            except MonitorError as err:errors.append(str(err));print("::warning::"+str(err))
                    if all(target_key in entry["delivered_to"] for _,target_key in targets):
                        image_review += 1
                        print("圖片公告已確認一般公告推播回執，戰鬥章節待核對；"
                              "未送往論壇，後續掃描會再檢查正文。｜" + article.title + "｜" + article.url)
                    continue
                del entry["routing_pending"]
                store.save(state)
            # Entries queued before this upgrade keep their original delivery
            # plan, including recipients already acknowledged by the old code.
            routing = entry.get("routing", {"version": 1, "kind": "news", "excerpt": ""})
            needs_forum = routing["kind"] in {"balance", "sections"}
            general_done=True
            if routing["kind"] in {"news","sections"} and not entry.get("backfill_request"):
                for url, target_key in targets:
                    if target_key not in entry["delivered_to"]:
                        try:send_once(state,entry,key,target_key,lambda:send(url,article),store.save,encode_state,MonitorError)
                        except MonitorError as err:errors.append(str(err));print("::warning::"+str(err))
                general_done=not entry.get("delivery_claims") and all(target_key in entry["delivered_to"] for _,target_key in targets)
            if needs_forum:
                if forum is None:
                    continue
                if forum["key"] not in entry["delivered_to"]:
                    if entry.get("pvp_sending"):
                        print("::warning::止戈論壇有一筆傳送尚待確認，未重新建立貼文；" + article.title)
                        continue
                    entry["pvp_sending"] = forum["key"]
                    try:
                        store.save(state)
                    except MonitorError:
                        del entry["pvp_sending"]
                        raise
                    try:
                        result = send_forum(forum, article, routing)
                        if entry.get("backfill_request") or routing.get("version", 1) >= 2:
                            if not isinstance(result,dict) or not all(re.fullmatch(r"[0-9]{17,20}",str(result.get(field,""))) for field in ["id","channel_id"]):
                                raise MonitorError("歷史補發結果尚未確認，保留傳送狀態。")
                            entry["pvp_message"] = {"guild_id":forum["guild"],"thread_id":result["channel_id"],"message_id":result["id"]}
                    except HTTPRequestError as exc:
                        if exc.status in {400,401,403,404,405,413,415,429}:
                            del entry["pvp_sending"]
                            store.save(state)
                        raise
                    entry["delivered_to"].append(forum["key"])
                    del entry["pvp_sending"]
                    store.save(state)
                if routing.get("version", 1) >= 2:
                    if finish_forum is None:
                        raise MonitorError("新版論壇段落尚未完成，保留待發紀錄。")
                    finish_forum(forum, article, routing, entry, lambda: store.save(state))
            if not general_done:continue
            if entry.get("backfill_request"):
                post = entry.get("pvp_message")
                if not post:
                    raise MonitorError("歷史補發缺少論壇回執，未重新建立貼文。")
                state.setdefault("pvp_history",{})[key] = {"request_id":entry["backfill_request"],"url":article.url,"title":article.title,"sent_at":utc_now(),**post}
            else:
                if needs_forum and entry.get("pvp_message"):
                    post=entry["pvp_message"]
                    auto_key=backfill_key("automatic",article.url)
                    state.setdefault("pvp_history",{})[auto_key]={"request_id":"automatic","url":article.url,"title":article.title,"sent_at":utc_now(),**post}
                    ids=entry.get("pvp_part_ids",[post["message_id"]])
                    revision="auto-initial"
                    update_key=hashlib.sha256((revision+":"+article.url).encode()).hexdigest()[:32]
                    state.setdefault("forum_updates",{})[update_key]={"revision":revision,"url":article.url,"title":forum_title(article,routing),"complete":True,"metadata_complete":True,"pvp_message":post,"pvp_part_ids":ids,"updated_at":utc_now()}
                state["seen"].append(key)
                state["seen"].sort()
            del state["pending"][key]
            store.save(state)
            completed += 1
            if entry.get("backfill_request"):
                print("已補發歷史公告："+article.title+"｜https://discord.com/channels/"+post["guild_id"]+"/"+post["thread_id"]+"/"+post["message_id"])
            elif routing["kind"]=="product":
                product_only+=1
                print("商品專篇由既有商品監控處理，不重複推播一般公告："+article.title)
            else:
                print(f"已推播：{article.published}｜{clip(article.title,120)}｜分流：{routing['kind']}")
        except MonitorError as exc:
            errors.append(str(exc))
            print("::warning::" + str(exc))
    message = (f"掃描完成：官網共 {len(articles)} 篇；新增 {added} 篇；完成處理 {completed} 篇；"
               f"待發 {len(state['pending'])} 篇。")
    if product_only:message+=f" 其中商品專篇 {product_only} 篇已分流（非一般推播）。"
    if image_review:
        message += f" 其中 {image_review} 篇圖片公告已送一般公告，僅戰鬥分流待核對。"
    uncertain=sum(len(e.get("delivery_claims",[])) for e in state["pending"].values())
    if uncertain:message += f" 一般公告傳送結果待確認 {uncertain} 個目的地；不自動重送。"
    if errors:
        raise MonitorError(message + "部分公告保留待重試：" + errors[0])
    return message


def recover_pvp(http: HTTPClient, store: GitHubIssueStore, state: dict[str, Any],
                target: dict[str, str], message_url: str) -> str:
    match = re.fullmatch(r"https://(?:ptb\.|canary\.)?discord\.com/channels/([0-9]{17,20})/([0-9]{17,20})/([0-9]{17,20})", message_url.strip())
    if not match or match[1] != target["guild"]:
        raise MonitorError("請填同一伺服器的完整 Discord 訊息連結。")
    thread, message_id = match[2], match[3]
    hook = target["url"].split("?")[0]
    message = http.json(hook + "/messages/" + message_id + "?thread_id=" + thread, "Discord")
    if message.get("webhook_id") != target["webhook_id"] or message.get("channel_id") != thread:
        raise MonitorError("訊息與止戈論壇 Webhook 不符，未修改紀錄。")
    part_matches = []
    for entry in list(state["pending"].values()) + list(state.get("forum_updates", {}).values()):
        index = entry.get("pvp_part_sending")
        post = entry.get("pvp_message", {})
        if index is None or post.get("thread_id") != thread or message_id in entry.get("pvp_part_ids", []):
            continue
        messages = forum_messages(Article(**entry["article"]), entry["routing"])
        if index < len(messages) and same_forum_message(message, messages[index]):
            part_matches.append(entry)
    if len(part_matches) == 1:
        entry = part_matches[0]
        entry["pvp_part_ids"].append(message_id)
        del entry["pvp_part_sending"]
        store.save(state)
        return "已核對同篇論壇的待確認段落並補記回執，沒有重送。下次掃描會接續整理。"
    if part_matches:
        raise MonitorError("論壇段落與多筆待確認快照相符，未修改回執。")
    matches = []
    for key, entry in state["pending"].items():
        if entry.get("pvp_sending") != target["key"] or "routing" not in entry:
            continue
        expected = pvp_payload(Article(**entry["article"]), entry["routing"])
        if same_forum_message(message, expected):
            matches.append(key)
    if len(matches) != 1:
        raise MonitorError("找不到唯一符合待發快照的論壇訊息，未重送或修改紀錄。")
    entry = state["pending"][matches[0]]
    entry["delivered_to"] = sorted(set(entry["delivered_to"] + [target["key"]]))
    del entry["pvp_sending"]
    if entry.get("backfill_request") or entry["routing"].get("version", 1) >= 2:
        entry["pvp_message"] = {"guild_id":target["guild"],"thread_id":thread,"message_id":message_id}
    store.save(state)
    return "已核對止戈論壇訊息並補記回執，沒有重送；下次掃描會完成佇列。"


def refresh_forum_posts(http: HTTPClient, store: GitHubIssueStore, state: dict[str, Any],
                        target: dict[str, Any], articles: list[Article], requests: list[dict[str, Any]]) -> None:
    """Edit named, previously acknowledged posts; never replace or delete a thread."""
    if not isinstance(requests, list) or len(requests) > 20:
        raise MonitorError("論壇修訂清單格式錯誤。")
    by_url = {a.url: a for a in articles}
    for spec in requests:
        revision = spec.get("revision", "")
        if not re.fullmatch(r"[a-z0-9-]{1,80}", revision):
            raise MonitorError("論壇修訂識別碼錯誤。")
        url = official_url(spec["url"], SOURCE_URL, article=True)
        history = state.get("pvp_history", {}).get(backfill_key(spec["history_request_id"], url))
        if not history or history["guild_id"] != target["guild"]:
            raise MonitorError("找不到同一伺服器的原貼文回執，未建立替代貼文。")
        key = hashlib.sha256((revision + ":" + url).encode()).hexdigest()[:32]
        record = state.setdefault("forum_updates", {}).get(key)
        if record is None:
            if url not in by_url:
                raise MonitorError("官網找不到指定修訂公告，保留原貼文。")
            original = by_url[url]
            routing = route_article(http, original, within_heading=spec.get("section_title", ""))
            if routing["kind"] not in {"balance","sections"}:
                raise MonitorError("指定修訂公告沒有流派或戰鬥章節，保留原貼文。")
            if spec.get("section_date"):
                date.fromisoformat(spec["section_date"])
                routing["section_date"] = spec["section_date"]
            article = Article(url, spec.get("title") or original.title, original.summary, original.published)
            previous_ids = [history["message_id"]]
            if spec.get("reuse_revision"):
                previous_key = hashlib.sha256((spec["reuse_revision"] + ":" + url).encode()).hexdigest()[:32]
                previous = state["forum_updates"].get(previous_key)
                if not previous or not previous.get("complete") or previous["pvp_message"]["message_id"] != history["message_id"]:
                    raise MonitorError("找不到已完成的上一版貼文回執，未追加重複內容。")
                previous_ids = list(previous["pvp_part_ids"])
                if len(previous_ids) > len(forum_messages(article, routing)):
                    raise MonitorError("本次小卡數少於原訊息數，保留原篇待核對。")
            record = {"revision": revision, "url": url, "title": forum_title(article, routing),
                      "article": asdict(article), "routing": routing, "complete": False,
                      "pvp_message": {f: history[f] for f in ["guild_id", "thread_id", "message_id"]},
                      "pvp_part_ids": previous_ids}
            state["forum_updates"][key] = record
            store.save(state)
        post = record["pvp_message"]
        if not record.get("complete"):
            article = Article(**record["article"])
            routing = record["routing"]
            if routing.get("version") == 3:
                update_forum_cards(http, target, article, routing, record, lambda: store.save(state))
            else:
                refresh_legacy_forum_body(http, target, article, routing, record, lambda: store.save(state))
            record["complete"] = True
            record["updated_at"] = utc_now()
            record.pop("article", None)
            record.pop("routing", None)
            store.save(state)
            print("已原篇更新流派小卡：" + record["title"] + "｜訊息數 " + str(len(record["pvp_part_ids"])) +
                  "｜https://discord.com/channels/" + post["guild_id"] + "/" + post["thread_id"] + "/" + post["message_id"])
        if target.get("bot_headers") and not record.get("metadata_complete"):
            channel_url = "https://discord.com/api/v10/channels/" + post["thread_id"]
            channel = http.json(channel_url, "Discord", headers=target["bot_headers"])
            if channel.get("guild_id") != target["guild"] or channel.get("parent_id") != target["channel"]:
                raise MonitorError("論壇貼文的父頻道不符，未修改標題或標籤。")
            tags = sorted(set(channel.get("applied_tags", []) + target.get("tags", [])))
            if len(tags) > 5:
                raise MonitorError("原貼文標籤已達上限，未覆蓋原標籤。")
            changed = http.json(channel_url, "Discord", method="PATCH", headers=target["bot_headers"],
                                payload={"name": clip(record["title"], 100), "applied_tags": tags})
            if changed.get("name") != clip(record["title"], 100) or not set(tags).issubset(changed.get("applied_tags", [])):
                raise MonitorError("Discord 尚未確認論壇標題與標籤，保留待修訂。")
            record["metadata_complete"] = True
            store.save(state)
            print("已統一論壇標題並套用更新情報標籤：" + record["title"])


def refresh_legacy_forum_body(http, target, article, routing, record, save) -> None:
    post = record["pvp_message"]
    message_url = webhook_message_url(target, post["thread_id"], post["message_id"])
    message = http.json(message_url, "Discord")
    if message.get("webhook_id") != target["webhook_id"] or message.get("channel_id") != post["thread_id"]:
        raise MonitorError("原貼文不屬於此論壇 Webhook，未修改。")
    thread_info = message.get("thread", {})
    if thread_info:
        print("原貼文公開中繼資料：" + json.dumps({f: thread_info[f] for f in ["id", "name", "parent_id", "applied_tags"] if f in thread_info}, ensure_ascii=False))
    payload = pvp_payload(article, routing)
    edited = http.json(message_url, "Discord", method="PATCH", payload={
        "content": payload["content"], "embeds": payload["embeds"],
        "allowed_mentions": {"parse": []}})
    if (edited.get("id") != post["message_id"] or edited.get("channel_id") != post["thread_id"] or
            edited.get("content") != payload["content"]):
        raise MonitorError("Discord 尚未確認原貼文更新結果，保留修訂回執。")
    send_forum_parts(http, target, article, routing, record, save)

def read_forum_updates() -> list[dict[str, Any]]:
    path = Path(__file__).with_name("official-forum-updates.json")
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["requests"]
    except (OSError, ValueError, KeyError, TypeError):
        raise MonitorError("無法讀取論壇原篇修訂清單。") from None


# Only the recent official URLs are revisited; the website remains the full
# append-only historical archive. No earlier URL without receipts is sent.
REVISION_LIMIT=8
REVISION_WATCH_LIMIT=24
def validate_revision_watch(state):
    rows=state.get("revision_watch",{})
    if not isinstance(rows,dict) or len(rows)>REVISION_WATCH_LIMIT:
        raise MonitorError("公告修訂監控格式錯誤，保留紀錄。")
    for key,row in rows.items():
        try:
            if not ID_PATTERN.fullmatch(key) or key not in state["seen"] or not isinstance(row,dict):
                raise ValueError
            url=official_url(row["url"],SOURCE_URL,article=True)
            if hashlib.sha256(url.encode()).hexdigest()[:32]!=key:raise ValueError
            date.fromisoformat(row["published"])
            if not re.fullmatch(r"[a-f0-9]{64}",row["head"]):raise ValueError
            known=row["known"]
            if not isinstance(known,list) or len(known)>24 or len(set(known))!=len(known) or row["head"] not in known or any(not re.fullmatch(r"[a-f0-9]{64}",x) for x in known):raise ValueError
            if row.get("archive_version") and not re.fullmatch(r"[a-f0-9]{64}",row["archive_version"]):raise ValueError
            if row.get("forum_revision") and not re.fullmatch(r"auto-(?:initial|[a-f0-9]{24})",row["forum_revision"]):raise ValueError
            if pending:=row.get("pending"):
                if not re.fullmatch(r"[a-f0-9]{64}",pending["digest"]) or pending["digest"] in known:raise ValueError
                if set(pending)-{"digest","date","delivered_to","delivery_claims"}:raise ValueError
                date.fromisoformat(pending["date"])
                if not isinstance(pending["delivered_to"],list) or len(set(pending["delivered_to"]))!=len(pending["delivered_to"]) or any(not ID_PATTERN.fullmatch(x) for x in pending["delivered_to"]):raise ValueError
                validate_claims(pending,ID_PATTERN)
        except (KeyError,TypeError,ValueError,MonitorError):
            raise MonitorError("公告修訂監控回執無法驗證，停止以保護原資料。") from None

def revision_snapshot(http,article):
    """Only complete visible text can produce an automatic material change.
    Image-only / partial pages stay pending and are not negative evidence."""
    if "/hmt/news/" not in article.url:return None
    raw=http.request(article.url,"官網")
    parser=ArticleBodyParser()
    parser.feed(raw.decode("utf-8-sig"));parser.close();parser.flush()
    if not parser.found or not parser.blocks:return None
    data={"title":clean_text(article.title),"summary":clean_text(article.summary),
          "blocks":[(b.level,b.text) for b in parser.blocks],"images":parser.body_image_urls}
    digest=hashlib.sha256(json.dumps(data,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    return digest,raw

def general_revision_payload(article,observed,*,increment=False,digest=""):
    p=discord_payload(article)
    p["content"]="📜 **《燕雲十六聲》台港澳官方公告更新**" if increment else p["content"]+"\n📝 官方原文已更新"
    p["embeds"][0]["fields"].append({"name":"本次發現修訂","value":observed.replace("-","/"),"inline":True})
    if increment and digest:p["embeds"][0]["footer"]["text"]+="｜修訂 "+digest[:16]
    return p

def revise_general_receipt(http,store,state,entry,article,digest,target_key,message_id,target):
    if target_key in entry["delivered_to"]:return
    if target_key in entry.get("delivery_claims",[]):raise MonitorError("修訂增量通知已有待確認傳送，不重送。")
    event=hashlib.sha256(("official-revision:"+article.url+":"+digest).encode()).hexdigest()[:32]
    hook=target["url"].split("?")[0]
    endpoint=hook+"/messages/"+message_id+("?" + urllib.parse.urlencode({"thread_id":target["thread"]}) if target["thread"] else "")
    fallback=False
    # Check the exact original message and URL before overwriting anything.
    try:
        original=http.json(endpoint,"Discord")
    except HTTPRequestError as exc:
        if exc.status not in {403,404}:raise
        fallback=True
    if not fallback:
        if not isinstance(original,dict) or original.get("id")!=message_id or original.get("channel_id")!=target["channel"] or original.get("webhook_id")!=target["webhook_id"] or "測試" in original.get("content","") or not any(e.get("url")==article.url for e in original.get("embeds",[]) if isinstance(e,dict)):
            raise MonitorError("原公告訊息與既有回執不符，不覆寫或另發。")
        # Publication date on the original receipt wins over any later list rewrite.
        original_dates=[f.get("value","").replace("/","-") for e in original.get("embeds",[]) if e.get("url")==article.url for f in e.get("fields",[]) if f.get("name")=="官方發布日期"]
        if len(original_dates)==1:
            try:article=Article(article.url,article.title,article.summary,date.fromisoformat(original_dates[0]).isoformat())
            except ValueError:pass
        p=general_revision_payload(article,entry["date"])
        edit={k:p[k] for k in ("content","embeds","allowed_mentions")}
        try:
            revised=http.json(endpoint,"Discord",method="PATCH",payload=edit)
            if not isinstance(revised,dict) or revised.get("id")!=message_id or revised.get("channel_id")!=target["channel"] or not same_forum_message(revised,edit):
                raise MonitorError("原公告修訂回執不完整，保留待確認，不另發。")
        except HTTPRequestError as exc:
            if exc.status not in {403,404}:raise
            fallback=True
    if fallback:
        # A known previous destination and explicit refusal, not an ambiguous
        # timeout. Send only one incremental notice using the durable claim.
        def send():
            msg=http.json(target["url"],"Discord",method="POST",payload=general_revision_payload(article,entry["date"],increment=True,digest=digest))
            if not isinstance(msg,dict) or msg.get("channel_id")!=target["channel"]:
                raise MonitorError("增量通知回執的頻道未確認，保留待確認。")
            return str(msg.get("id",""))
        if not send_once(state,entry,event,target_key,send,store.save,encode_state,MonitorError):
            raise MonitorError("修訂增量通知已有待確認傳送，不重送。")
        print("已發送單則公告修訂通知（無原訊息編輯權限）："+article.url)
    else:
        entry["delivered_to"].append(target_key);store.save(state)
        print("已原訊息修訂，未另發："+article.url+"｜訊息 ID："+message_id)

def recover_revision_notification(http,store,state,targets,message_url):
    """Exact receipt verification only. A message for another revision of the
    same URL or another webhook cannot resolve the claim."""
    match=re.fullmatch(r"https://(?:ptb\.|canary\.)?discord\.com/channels/([0-9]{17,20})/([0-9]{17,20})/([0-9]{17,20})",message_url.strip())
    if not match:raise MonitorError("請填完整 Discord 訊息連結。")
    guild,channel,message_id=match.groups()
    candidates=[]
    for key,row in state.get("revision_watch",{}).items():
        entry=row.get("pending",{})
        for target_key in entry.get("delivery_claims",[]):
            target=targets.get(target_key)
            if not target or (target["guild"],target["channel"])!=(guild,channel):continue
            endpoint=target["url"].split("?")[0]+"/messages/"+message_id+("?" + urllib.parse.urlencode({"thread_id":target["thread"]}) if target["thread"] else "")
            try:msg=http.json(endpoint,"Discord")
            except MonitorError:continue
            if not isinstance(msg,dict) or msg.get("id")!=message_id or msg.get("channel_id")!=channel or msg.get("webhook_id")!=target["webhook_id"]:continue
            if msg.get("content")!="📜 **《燕雲十六聲》台港澳官方公告更新**":continue
            if not any(e.get("url")==row["url"] and e.get("footer",{}).get("text","").endswith("｜修訂 "+entry["digest"][:16]) for e in msg.get("embeds",[]) if isinstance(e,dict)):continue
            event=hashlib.sha256(("official-revision:"+row["url"]+":"+entry["digest"]).encode()).hexdigest()[:32]
            candidates.append((event,entry,target_key))
    if len(candidates)!=1:raise MonitorError("找不到唯一相符的原公告修訂回執；未重送或修改紀錄。")
    event,entry,target_key=candidates[0]
    confirm_receipt(state,entry,event,target_key,message_id,store.save)
    return "已核對原公告修訂通知並補記回執，沒有重送。"

def reconcile_recent_revisions(http,store,state,articles,targets,forum,manifest=None):
    """Observe a bounded recent set; never dispatch a baseline or historical
    backfill. General original-message PATCH is idempotent, a fallback POST
    is claimed durably. Known auto forum threads are updated in place."""
    if not state:return
    watch=state.setdefault("revision_watch",{})
    latest=[a for a in articles if a.key in state["seen"] and "/hmt/news/" in a.url][-REVISION_LIMIT:]
    live={a.key for a in latest}
    for key in list(watch):
        if key not in live and not watch[key].get("pending"):
            del watch[key]
    for article in latest:
        try:
            signal=(manifest or {}).get(article.url,{}).get("fingerprint")
            old_row=watch.get(article.key)
            if manifest is not None and (not signal or old_row and old_row.get("archive_version")==signal and not old_row.get("pending")):continue
            found=revision_snapshot(http,article)
            if found is None:
                print("圖片或無可靠正文：保留既有公告，未判為修訂。｜"+article.url);continue
            digest,raw=found
            row=watch.get(article.key)
            if row is None:
                if len(watch)>=REVISION_WATCH_LIMIT:
                    print("修訂監控待確認容量已達上限，保留既有紀錄。");continue
                watch[article.key]={"url":article.url,"published":article.published,"head":digest,"known":[digest],**({"archive_version":signal} if signal else {})}
                store.save(state);continue
            pending=row.get("pending")
            if pending and pending["digest"]!=digest:
                print("同網址再度變更但上一筆修訂未完成，保留待核對。｜"+article.url);continue
            if not pending and digest in row["known"]:
                if digest!=row["head"] or signal and row.get("archive_version")!=signal:
                    row["head"]=digest
                    if signal:row["archive_version"]=signal
                    store.save(state)
                continue
            if len(row["known"])>=24:
                print("單網址修訂上限，保留原始歷史並待核對。｜"+article.url);continue
            receipts=state.get("delivery_receipts",{}).get(article.key,{})
            auto=state.get("pvp_history",{}).get(backfill_key("automatic",article.url))
            if not pending and not receipts and not auto:
                # An old baseline or legacy forum with no provable delivery
                # mapping cannot authorise a new message. Website retains diff.
                row["known"].append(digest);row["head"]=digest
                if signal:row["archive_version"]=signal
                store.save(state)
                print("偵測同網址修訂，但缺少可核對的原訊息回執；保留資料，不推播。｜"+article.url);continue
            entry=row.setdefault("pending",{"digest":digest,"date":datetime.now(timezone(timedelta(hours=8))).date().isoformat(),"delivered_to":[]})
            store.save(state)
            display=Article(article.url,article.title,article.summary,row["published"])
            for target_key,message_id in receipts.items():
                target=targets.get(target_key)
                if not target:raise MonitorError("原公告的目的地不再可核對，保留修訂待查。")
                revise_general_receipt(http,store,state,entry,display,digest,target_key,message_id,target)
            if auto:
                if not forum:raise MonitorError("原流派論壇暫時無法確認，保留修訂，不建立新帖。")
                class SnapshotHTTP:
                    def request(self,url,*args,**kwargs):
                        if url==article.url:return raw
                        return http.request(url,*args,**kwargs)
                    def json(self,*args,**kwargs):return http.json(*args,**kwargs)
                frozen=SnapshotHTTP()
                routing=route_article(frozen,display)
                if routing["kind"] not in {"balance","sections"}:
                    raise MonitorError("原流派內容不再可確認，保留原帖，不刪除或重發。")
                revision="auto-"+digest[:24]
                prior=[r for r in state.get("forum_updates",{}).values() if r.get("url")==article.url and r.get("complete") and r.get("pvp_message",{}).get("message_id")==auto["message_id"] and r.get("revision","").startswith("auto-") and r.get("revision")!=revision]
                previous=row.get("forum_revision") or (max(prior,key=lambda r:r.get("updated_at",""))["revision"] if prior else "auto-initial")
                refresh_forum_posts(frozen,store,state,forum,[display],[{"url":article.url,"revision":revision,"history_request_id":"automatic","reuse_revision":previous}])
                row["forum_revision"]=revision
            row["head"]=digest;row["known"].append(digest);row.pop("pending",None)
            if signal:row["archive_version"]=signal
            store.save(state)
        except (MonitorError,UnicodeError) as exc:
            print("::warning::修訂保留待核對；未盲目重送。｜"+article.url+"｜"+str(exc))
    if watch:store.save(state)

DISPATCH_INDEX="https://ruanni-yanwu-teahouse.besideocean.chatgpt.site/api/news-archive?source=official&mode=dispatch"
def fetch_dispatch_index(http):
    """Reuse the public archive's verified fingerprint and manual general
    routing decision. Never ask the website to refresh or write data."""
    try:
        value=http.json(DISPATCH_INDEX,"茶館唯讀清冊")
        if value.get("version")!=1 or value.get("source")!="official" or not isinstance(value.get("items"),list) or len(value["items"])>24:raise ValueError
        result={}
        for row in value["items"]:
            url=official_url(row["url"],SOURCE_URL,article=True)
            fp=row.get("fingerprint")
            if url!=row["url"] or type(row["general"]) is not bool or (fp is not None and not re.fullmatch(r"[a-f0-9]{64}",fp)):raise ValueError
            result[url]={"general":row["general"],"fingerprint":fp}
        print("茶館唯讀分流清冊已確認："+str(len(result))+" 篇；不觸發網站抓取。")
        return result
    except (MonitorError,TypeError,ValueError,KeyError,AttributeError):
        print("::notice::茶館唯讀清冊暫無法核對；使用共用標題規則，修訂續查保留，不增加背景抓取。")
        return {}

def write_summary(message: str, *, failed: bool = False) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with Path(summary_path).open("a", encoding="utf-8") as stream:
                stream.write("## 台港澳官網公告監控\n\n")
                stream.write(("❌ " if failed else "✅ ") + message + "\n")
        except OSError:
            print("無法寫入 Actions 摘要；執行結果仍可在日誌查看。")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("scan", "test", "preview", "preview-routing", "test-pvp"), default="scan")
    parser.add_argument("--article-url", default="")
    parser.add_argument("--recover-pvp-message-url", default="")
    parser.add_argument("--recover-news-message-url", default="")
    args = parser.parse_args()
    try:
        if (args.recover_news_message_url or args.recover_pvp_message_url) and args.mode!="scan":raise MonitorError("回執復原僅支援 scan 模式，且不發送訊息。")
        if args.recover_news_message_url and args.recover_pvp_message_url:raise MonitorError("一次僅復原一個訊息回執。")
        http = HTTPClient()
        if args.mode in {"preview", "preview-routing"}:
            articles = fetch_news(http)
            if os.environ.get("OFFICIAL_DISCORD_WEBHOOK_URLS","").strip():
                preview_hooks=parse_webhooks(os.environ["OFFICIAL_DISCORD_WEBHOOK_URLS"])
                preview_forum=pvp_target(http,os.environ.get("PVP_DISCORD_WEBHOOK_URL",""),strict=True)
                verify_general_targets(http,preview_hooks,preview_forum)
                fetch_dispatch_index(http)
            if args.mode == "preview-routing":
                chosen = [a for a in articles if a.url == official_url(args.article_url,SOURCE_URL,article=True)] if args.article_url else articles[-10:]
                if not chosen:
                    raise MonitorError("官網列表找不到指定公告，請核對完整網址。")
                print(json.dumps([{"article":asdict(a),"routing":route_article(http,a)} for a in chosen],ensure_ascii=False,indent=2))
            else:
                print(json.dumps({"source":SOURCE_URL,"article_count":len(articles),"latest":asdict(articles[-1]),"discord_preview":discord_payload(articles[-1],test=True)},ensure_ascii=False,indent=2))
            message = f"預覽完成：解析 {len(articles)} 篇公告；未推播、未修改去重紀錄。"
        else:
            webhooks = parse_webhooks(os.environ.get("OFFICIAL_DISCORD_WEBHOOK_URLS", ""))
            if args.mode == "test":
                article = fetch_news(http,all_pages=False)[-1]
                for webhook in webhooks:
                    send_discord(http,webhook,article,test=True)
                message = f"測試完成：已向 {len(webhooks)} 個一般公告 Webhook 發送各 1 則測試；未修改去重紀錄。"
            else:
                forum = None
                try:
                    forum = pvp_target(http,os.environ.get("PVP_DISCORD_WEBHOOK_URL", ""),strict=True)
                    if forum and any(url.split("?")[0] == forum["url"].split("?")[0] for url in webhooks):
                        raise MonitorError("止戈分流與燕雲快報請設定不同的 Webhook。")
                    if forum:
                        try:
                            forum_bot_settings(http, forum, os.environ.get("PVP_DISCORD_BOT_TOKEN", ""))
                        except MonitorError as exc:
                            print("::warning::" + str(exc) + "訊息內文仍使用原 Webhook 處理。")
                except MonitorError as exc:
                    if args.mode == "test-pvp" or args.recover_pvp_message_url:
                        raise
                    print("::warning::"+str(exc)+"一般公告會照常處理，止戈分流保留待發。")
                    forum = None
                if args.mode == "test-pvp":
                    if not forum:
                        raise MonitorError("請先設定 PVP_DISCORD_WEBHOOK_URL。")
                    articles = fetch_news(http)
                    chosen = [a for a in articles if a.url == official_url(args.article_url,SOURCE_URL,article=True)] if args.article_url else [a for a in articles if balance_title(a.title)]
                    if not chosen:
                        raise MonitorError("官網列表找不到可測試的流派平衡公告。")
                    article = chosen[-1]
                    routing = route_article(http,article)
                    if routing["kind"] not in {"balance","sections"}:
                        raise MonitorError("指定公告沒有符合止戈分流規則的標題或章節，沒有發送測試。")
                    result = send_pvp(http,forum,article,routing,test=True)
                    if routing.get("version") == 3:
                        entry = {"pvp_message": {"guild_id": forum["guild"],
                                 "thread_id": result["channel_id"], "message_id": result["id"]}}
                        try:
                            finish_forum_post(http, forum, article, routing, entry, lambda: None)
                        except MonitorError:
                            raise MonitorError("測試貼文已建立，但部分小卡尚未確認；請先核對論壇，再決定是否重新測試。貼文：https://discord.com/channels/" + forum["guild"] + "/" + result["channel_id"]) from None
                    message = "止戈論壇測試完成；未修改去重紀錄。貼文：https://discord.com/channels/"+forum["guild"]+"/"+result["channel_id"]
                else:
                    store = GitHubIssueStore(http,os.environ.get("GITHUB_TOKEN", ""),os.environ.get("GITHUB_REPOSITORY", ""))
                    state = store.load()
                    if args.recover_news_message_url:
                        if state is None:raise MonitorError("缺少原去重紀錄，無法復原。")
                        try:
                            key,entry,target,message_id=locate_receipt(args.recover_news_message_url,[(u,webhook_key(u)) for u in webhooks],list(state["pending"].items()),lambda e:e["article"]["url"],lambda u:http.json(u,"Discord"),MonitorError)
                        except MonitorError:
                            message=recover_revision_notification(http,store,state,verify_general_targets(http,webhooks,forum),args.recover_news_message_url)
                        else:
                            confirm_receipt(state,entry,key,target,message_id,store.save)
                            message="已核對一般公告原訊息並補記回執，未重送。"
                    elif args.recover_pvp_message_url:
                        if state is None or forum is None:
                            raise MonitorError("缺少既有去重紀錄或止戈論壇設定，無法復原。")
                        message = recover_pvp(http,store,state,forum,args.recover_pvp_message_url)
                    else:
                        target_meta=verify_general_targets(http,webhooks,forum)
                        articles = fetch_news(http)
                        dispatch_index=fetch_dispatch_index(http)
                        if state is not None:
                            queue_pvp_backfills(http,articles,store,state,read_pvp_backfill_requests())
                            if forum:
                                refresh_forum_posts(http, store, state, forum, articles, read_forum_updates())
                        message = process_scan(articles,store,state,webhooks,lambda url,a:send_discord(http,url,a),route=lambda a:route_article(http,a,force_general=dispatch_index.get(a.url,{}).get("general",False)),forum=forum,send_forum=lambda target,a,r:send_pvp(http,target,a,r),
                                               finish_forum=lambda target,a,r,e,save:finish_forum_post(http,target,a,r,e,save))
                        if state is not None:reconcile_recent_revisions(http,store,state,articles,target_meta,forum,dispatch_index)
        print(message)
        write_summary(message)
        return 0
    except MonitorError as exc:
        message = str(exc)
        print("ERROR: "+message,file=sys.stderr)
        write_summary(message,failed=True)
        return 1
    except Exception as exc:
        message = f"未預期的錯誤（{type(exc).__name__}）；未自動清空去重紀錄，請檢查程式。"
        print("ERROR: "+message,file=sys.stderr)
        write_summary(message,failed=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
