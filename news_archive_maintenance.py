"""Bounded maintenance for the existing website archive schedule. No Discord,
no secrets and no write to repository state; the Site owns durable cursors."""
import concurrent.futures
import json
import os
from pathlib import Path
import sys
import time
import urllib.request

ORIGIN = "https://ruanni-yanwu-teahouse.besideocean.chatgpt.site"
SOURCES = ("official", "mainland", "youtube", "bahamut")
EXPECTED_HEADS = {
    "official": {"hmt:head", "global:head"},
    "mainland": {"mainland:head", "mainland-update:head"},
    "youtube": {"youtube:head"},
    "bahamut": {"bahamut:head"},
}
MIN_ROUNDS = 2
MAX_ROUNDS = 6  # two heads + two history jobs + one article + one margin
FRESH_HEAD_MS = 45 * 60 * 1000  # 30-minute schedule + grace
ALERT_INTERVAL = 6 * 60 * 60


def request_source(source):
    try:
        req = urllib.request.Request(f"{ORIGIN}/api/news-archive?source={source}&mode=maintenance", headers={"Accept": "application/json", "User-Agent": "TeaArchiveMaintenance/3.8"})
        with urllib.request.urlopen(req, timeout=25) as r:
            if r.geturl() != req.full_url:
                raise ValueError("unexpected redirect")
            raw = r.read(262145)
            if len(raw) > 262144:
                raise ValueError("unexpected large reply")
        data = json.loads(raw)
        if data.get("source") != source or data.get("ok") is not True or not isinstance(data.get("heads"), list):
            raise ValueError("unverified health")
        if type(data.get("refreshOk")) is not bool or type(data.get("persistent")) is not bool:
            raise ValueError("invalid health")
        heads = data["heads"]
        if len(heads) != len(EXPECTED_HEADS[source]) or {h.get("key") for h in heads} != EXPECTED_HEADS[source]:
            raise ValueError("missing or duplicate source heads")
        for h in heads:
            if (type(h.get("initialized")) is not bool or type(h.get("stale")) is not bool
                or type(h.get("failures")) is not int or h["failures"] < 0
                or type(h.get("lastSuccessAt")) is not int or h["lastSuccessAt"] < 0):
                raise ValueError("invalid head health")
        return data
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def needs_catch_up(data, now_ms):
    # A stale/never-run head without a recorded error deserves additional
    # scheduling opportunities. Respect D1's retry/backoff for failed heads.
    return any(not h["failures"] and (
        not h["initialized"] or h["stale"] or now_ms - h["lastSuccessAt"] > FRESH_HEAD_MS
    ) for h in data["heads"])


def catch_up(source, fetch, now_ms):
    # Each API invocation claims only ONE due D1 job. Two invocations can
    # leave a sibling head behind when history/article work is also due.
    # Keep single-source checks independent and bound the extra work.
    limit = MAX_ROUNDS if len(EXPECTED_HEADS[source]) > 1 else MIN_ROUNDS
    result = None
    for attempt in range(1, limit + 1):
        result = fetch(source)
        if attempt >= MIN_ROUNDS and (result is None or not needs_catch_up(result, now_ms)):
            break
    return result, attempt


def incident_checkpoint(result, path, now=None):
    """Keep the existing v1 checkpoint keys and migrate in place. A partial
    or transient probe does not reset an incident or its six-hour cooldown."""
    now = int(time.time()) if now is None else now
    old = {}
    if path.exists():
        old = json.loads(path.read_text())
        if not isinstance(old, dict) or any(k not in SOURCES or not isinstance(v, dict)
            or type(v.get("transport")) is not int or not 0 <= v["transport"] <= 3
            or type(v.get("reported")) is not bool
            or ("last_alert_at" in v and (type(v["last_alert_at"]) is not int or v["last_alert_at"] < 0))
            for k, v in old.items()):
            raise ValueError("invalid prior health checkpoint")
    next_state = {}
    alerts = []
    for source, data in result.items():
        prior = old.get(source, {"transport": 0, "reported": False})
        count = min(3, prior["transport"] + 1) if data is None else 0
        confirmed_recovery = data is not None and data["refreshOk"] and not data["persistent"]
        active = count >= 3 or data is not None and data["persistent"] or prior["reported"] and not confirmed_recovery
        # The v1 checkpoint has already sent a failure notification. Import
        # that fact without sending another one simply because of the upgrade.
        last = prior.get("last_alert_at", now if prior["reported"] else 0)
        if active and (not last or now - last >= ALERT_INTERVAL or now < last):
            alerts.append(source)
            last = now
        next_state[source] = {"transport": count, "reported": bool(active), "last_alert_at": last}
    if next_state != old:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(next_state, separators=(",", ":")))
        tmp.replace(path)
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write("checkpoint_changed=true\n")
    return alerts


def run(fetch=request_source, checkpoint=None, now_ms=None):
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = dict(zip(SOURCES, pool.map(lambda source: catch_up(source, fetch, now_ms), SOURCES)))
    result = {source: value[0] for source, value in outcomes.items()}
    lines = ["## 茶館情報清冊維護", "", "|來源|讀取狀態|已確認來源|請求輪數|持續異常|", "|---|---|---|---|---|"]
    for source, data in result.items():
        attempts = outcomes[source][1]
        if data is None:
            lines.append(f"|{source}|無法確認|—|{attempts}|待下次檢查|")
            continue
        heads = data["heads"]
        ready = sum(1 for h in heads if h["initialized"] and not h["stale"] and not h["failures"])
        current = not needs_catch_up(data, now_ms)
        label = "已確認" if data["refreshOk"] and current else "保留資料／待補查"
        lines.append(f"|{source}|{label}|{ready}/{len(heads)}|{attempts}|{'是' if data['persistent'] else '否'}|")
    lines.extend(["", "分區最新成功時間（UTC）："])
    for source, data in result.items():
        if data is None:
            continue
        for h in data["heads"]:
            last = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(h["lastSuccessAt"] / 1000)) if h["lastSuccessAt"] else "尚未確認"
            lines.append(f"- {h['key']}：{last}；連續失敗 {h['failures']} 次")
    bad = any(data is None or data["persistent"] for data in result.values())
    if checkpoint is not None:
        alerts = incident_checkpoint(result, checkpoint, now=now_ms // 1000)
        bad = bool(alerts)
        lines.append("首次／六小時持續故障提醒：" + ("、".join(alerts) if alerts else "無；冷卻期間不重複通知"))
    lines.extend(["", "無正式推播；暫時失敗由網站保留進度自動續查。", "工作流程成功只表示維護流程完成，不代表每項來源健康；請依上表判讀。"])
    text = "\n".join(lines)
    print(text)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 1 if bad else 0


if __name__ == "__main__":
    path = os.getenv("ARCHIVE_HEALTH_CHECKPOINT")
    sys.exit(run(checkpoint=Path(path) if path else None))
