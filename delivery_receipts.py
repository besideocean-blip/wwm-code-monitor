"""Durable per-recipient claims and receipts; never retain webhook credentials.

The caller's state store must be durable and serialised by its workflow lock.
A timeout after POST or a crash after Discord acknowledged it must not turn
into another POST. Only explicit rejected HTTP statuses release a claim.
"""
import copy
import re

REJECTED = {400, 401, 403, 404, 405, 413, 415, 429}
MESSAGE = re.compile(r"^[0-9]{17,20}$")

def validate_claims(entry, target_pattern):
    claims=entry.get("delivery_claims", [])
    if not isinstance(claims,list) or len(claims)!=len(set(claims)) or any(not isinstance(x,str) or not target_pattern.fullmatch(x) or x in entry["delivered_to"] for x in claims):
        raise ValueError("invalid delivery claims")

def validate_receipts(state,event_pattern,target_pattern):
    records=state.get("delivery_receipts",{})
    if not isinstance(records,dict):raise ValueError("invalid receipt records")
    for key, targets in records.items():
        if not event_pattern.fullmatch(key) or not isinstance(targets,dict) or not targets:
            raise ValueError("invalid receipt event")
        for target,message in targets.items():
            if not target_pattern.fullmatch(target) or not isinstance(message,str) or not MESSAGE.fullmatch(message):
                raise ValueError("invalid message receipt")

def merge_receipts(states):
    merged={}
    for state in states:
        for event,targets in state.get("delivery_receipts",{}).items():
            row=merged.setdefault(event,{})
            for target,receipt in targets.items():
                if target in row and row[target]!=receipt:
                    raise ValueError("conflicting message receipts")
                row[target]=receipt
    return merged

def send_once(state, entry, event, target, send, save, encode, error_class):
    """Returns False for a previous uncertain claim (no send, no retry spam)."""
    if target in entry["delivered_to"]:return True
    # An older merged pending record may lack the acknowledged destination;
    # the independently persisted receipt dominates that stale snapshot.
    if target in state.get("delivery_receipts",{}).get(event,{}):
        if target in entry.get("delivery_claims",[]):entry["delivery_claims"].remove(target)
        if not entry.get("delivery_claims"):entry.pop("delivery_claims",None)
        entry["delivered_to"].append(target);save(state);return True
    if target in entry.get("delivery_claims",[]):return False
    # Validate enough capacity for the receipt BEFORE making any POST.
    trial=copy.deepcopy(state)
    trial.setdefault("delivery_receipts",{}).setdefault(event,{})[target]="9"*20
    encode(trial)
    claims=entry.setdefault("delivery_claims",[])
    claims.append(target)
    try:save(state)
    except Exception:
        claims.remove(target)
        if not claims:entry.pop("delivery_claims",None)
        raise
    try:
        receipt=send()
        if not isinstance(receipt,str) or not MESSAGE.fullmatch(receipt):
            raise error_class("Discord 未回傳可驗證的訊息 ID；保留待確認傳送，不重送。")
    except error_class as error:
        if getattr(error,"status",getattr(error,"http_status",None)) in REJECTED:
            claims.remove(target)
            if not claims:entry.pop("delivery_claims",None)
            save(state)
        raise
    claims.remove(target)
    if not claims:entry.pop("delivery_claims",None)
    entry["delivered_to"].append(target)
    state.setdefault("delivery_receipts",{}).setdefault(event,{})[target]=receipt
    save(state)
    return True

def confirm_receipt(state,entry,event,target,message,save):
    """Caller already verified the exact target, content URL and message ID."""
    if target not in entry.get("delivery_claims",[]) or not MESSAGE.fullmatch(message):
        raise ValueError("receipt does not match an outstanding claim")
    entry["delivery_claims"].remove(target)
    if not entry["delivery_claims"]:entry.pop("delivery_claims")
    entry["delivered_to"].append(target)
    state.setdefault("delivery_receipts",{}).setdefault(event,{})[target]=message
    save(state)

def locate_receipt(message_url,targets,pending,expected_url,read_message,error_class):
    """Read-only verification of a supplied existing Discord message link.
    targets are (webhook URL, destination hash). Never trust link content alone.
    """
    from urllib.parse import urlsplit,parse_qs,urlencode
    match=re.fullmatch(r"https://(?:ptb\.|canary\.)?discord\.com/channels/([0-9]{17,20})/([0-9]{17,20})/([0-9]{17,20})",message_url.strip())
    if not match:raise error_class("請填完整 Discord 訊息連結。")
    _,channel,message_id=match.groups()
    found=[]
    for hook,target in targets:
        candidates=[(key,entry) for key,entry in pending if target in entry.get("delivery_claims",[])]
        if not candidates:continue
        parts=urlsplit(hook);webhook_id=parts.path.split("/")[-2]
        query=parse_qs(parts.query)
        thread=query.get("thread_id",[""])[0]
        if thread and thread!=channel:continue
        endpoint=hook.split("?")[0]+"/messages/"+message_id+("?"+urlencode({"thread_id":thread}) if thread else "")
        try:msg=read_message(endpoint)
        except error_class:continue
        if not isinstance(msg,dict) or msg.get("id")!=message_id or msg.get("channel_id")!=channel or msg.get("webhook_id")!=webhook_id:continue
        urls={e.get("url") for e in msg.get("embeds",[]) if isinstance(e,dict)}
        # Exclude test messages and require the exact original article/video URL.
        if "測試" in str(msg.get("content","")) or any("測試" in str(e.get("author",{}).get("name","")) for e in msg.get("embeds",[]) if isinstance(e,dict)):continue
        for key,entry in candidates:
            if expected_url(entry) in urls:found.append((key,entry,target,message_id))
    if len(found)!=1:raise error_class("找不到唯一符合待確認傳送的訊息；保留原紀錄，不重送。")
    return found[0]
