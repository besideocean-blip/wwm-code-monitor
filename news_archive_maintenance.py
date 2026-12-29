"""Bounded maintenance for the existing website archive schedule. No Discord,
no secrets and no write to repository state; the Site owns durable cursors."""
import concurrent.futures
import json
import os
from pathlib import Path
import sys
import urllib.request

ORIGIN="https://ruanni-yanwu-teahouse.besideocean.chatgpt.site"
SOURCES=("official","mainland","youtube","bahamut")

def request_source(source):
    try:
        req=urllib.request.Request(f"{ORIGIN}/api/news-archive?source={source}&mode=maintenance",headers={"Accept":"application/json","User-Agent":"TeaArchiveMaintenance/3.8"})
        with urllib.request.urlopen(req,timeout=25) as r:
            if r.geturl()!=req.full_url:raise ValueError("unexpected redirect")
            raw=r.read(262145)
            if len(raw)>262144:raise ValueError("unexpected large reply")
        data=json.loads(raw)
        if data.get("source")!=source or data.get("ok") is not True or not isinstance(data.get("heads"),list) or not data["heads"]:
            raise ValueError("unverified health")
        if type(data.get("refreshOk")) is not bool or type(data.get("persistent")) is not bool:
            raise ValueError("invalid health")
        return data
    except (OSError,ValueError,TypeError,AttributeError):
        return None

def incident_checkpoint(result,path):
    """Persist only transitions and up to three transport failures. The tiny
    Actions cache is ancillary; D1 remains the authoritative source cursor."""
    old={}
    if path.exists():
        old=json.loads(path.read_text())
        if not isinstance(old,dict) or any(k not in SOURCES or not isinstance(v,dict) or type(v.get("transport")) is not int or not 0<=v["transport"]<=3 or type(v.get("reported")) is not bool for k,v in old.items()):
            raise ValueError("invalid prior health checkpoint")
    next_state={};new=[]
    for source,data in result.items():
        prior=old.get(source,{"transport":0,"reported":False})
        count=min(3,prior["transport"]+1) if data is None else 0
        active=count>=3 or data is not None and data["persistent"]
        # A transient unavailable probe must not reset an already alerted outage.
        if data is None and prior["reported"]:active=True
        if active and not prior["reported"]:new.append(source)
        next_state[source]={"transport":count,"reported":active}
    if next_state!=old:
        path.parent.mkdir(parents=True,exist_ok=True)
        tmp=path.with_suffix(".tmp");tmp.write_text(json.dumps(next_state,separators=(",",":")));tmp.replace(path)
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"],"a") as f:f.write("checkpoint_changed=true\n")
    return new

def run(fetch=request_source,checkpoint=None):
    # One independent round plus one bounded catch-up; no recursive dispatch.
    result={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for _ in range(2):
            for source,data in zip(SOURCES,pool.map(fetch,SOURCES)):
                result[source]=data
    lines=["## 茶館情報清冊維護","", "|來源|讀取狀態|已確認來源|持續異常|", "|---|---|---|---|"]
    for source,data in result.items():
        if data is None:
            lines.append(f"|{source}|無法確認|—|待下次檢查|")
            continue
        heads=data["heads"]
        ready=sum(1 for h in heads if h.get("initialized") and not h.get("stale") and not h.get("failures"))
        lines.append(f"|{source}|{'已確認' if data['refreshOk'] else '保留資料／待補查'}|{ready}/{len(heads)}|{'是' if data['persistent'] else '否'}|")
    # Failed transport or persistent upstream failure is NOT a successful scan.
    # The schedule does not send Discord alerts; cross-run cursors/backoff remain
    # in D1. Workflow results are separate from the product/official/YouTube bots.
    bad=any(data is None or data["persistent"] for data in result.values())
    if checkpoint is not None:
        new=incident_checkpoint(result,checkpoint)
        bad=bool(new)
        lines.append("新增持續故障："+("、".join(new) if new else "無；已通知的同一故障不重複通知"))
    lines.extend(["","無正式推播；暫時失敗由網站保留進度自動續查。"])
    lines.append("工作流程成功只表示維護流程完成，不代表每項來源健康；請依上表判讀。")
    text="\n".join(lines)
    print(text)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as f:f.write(text+"\n")
    return 1 if bad else 0

if __name__=="__main__":
    path=os.getenv("ARCHIVE_HEALTH_CHECKPOINT")
    sys.exit(run(checkpoint=Path(path) if path else None))
