"""Versioned deterministic title/section routing shared with the tea website."""
import json
import re
import unicodedata
from pathlib import Path

RULES=json.loads(Path(__file__).with_name("official-dispatch-rules.json").read_text(encoding="utf-8"))
def normalize(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
def hit(key,text):
    return bool(re.search(RULES[key],text,re.I))
def dedicated_balance(title):
    t=normalize(title)
    return hit("dedicatedCombat",t) and not hit("combatExclude",t) and not hit("negative",t)
def dedicated_product(title):
    t=normalize(title)
    return (hit("productSeries",t) or (hit("product",t) and hit("sale",t))) and not hit("mixed",t) and not hit("negative",t) and not dedicated_balance(t)
def combat_heading(text):
    t=normalize(text)
    return len(t)<=55 and hit("combatSubject",t) and hit("combatChange",t) and not hit("combatExclude",t) and not hit("negative",t)
def route_title(title):
    return "balance" if dedicated_balance(title) else "product" if dedicated_product(title) else "news"

def mixed_heading(text):
    t=normalize(text)
    return len(t)<=55 and hit("mixedHeading",t) and not hit("combatExclude",t) and not hit("negative",t)
