#!/usr/bin/env python3
"""Collect official CN shopping articles and deliver catalog notices.

Python standard library only. GitHub OIDC authenticates to the catalog; the
forum-only Discord secret stays in GitHub, never in the website bundle.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import time
import subprocess
import tempfile
import shutil
import threading
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
from html.parser import HTMLParser
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

SOURCE='https://www.yysls.cn/news/'
SITE='https://ruanni-yanwu-teahouse.besideocean.chatgpt.site'
KEYWORDS=re.compile(r'外[观觀]|套[装裝]|[时時][装裝]|武器|[发髮]型|[战戰]令|返[场場]|[礼禮]包|商城|[惠折]音券|和[鸣鳴]|特效|武[学學]|奇[术術]')
VOID={'br','img','input','meta','link','hr','source','area','base','embed','param','track','wbr'}

class MonitorError(Exception): pass
class MonitorFault(Exception): pass
class SourceUnavailable(MonitorError): pass

class HttpError(MonitorError):
    def __init__(self,status,service='來源／同步服務',detail='',api_code=None):
        self.status=status;self.api_code=api_code
        super().__init__(f'{service}回應 HTTP {status}'+('（'+detail+'）' if detail else '')+'；未清空整理紀錄。')

def response_error(url,raw):
    """Expose only service labels and API codes, never response text or tokens."""
    u=urllib.parse.urlsplit(url)
    discord=u.hostname in {'discord.com','discordapp.com','ptb.discord.com','canary.discord.com'}
    service='Discord 論壇' if discord else '網站公告同步' if url.startswith(SITE+'/api/products/ingest') else '網站推播回執' if url.startswith(SITE+'/api/products/notifications') else '陸服官網' if u.hostname=='www.yysls.cn' else '來源／同步服務'
    if not discord:return service,'',None
    try:data=json.loads(raw)
    except (ValueError,UnicodeError):return service,'',None
    if not isinstance(data,dict):return service,'',None
    details=['代碼 '+str(data['code'])] if isinstance(data.get('code'),int) else []
    if data.get('code')==10003:details.append('找不到指定頻道／貼文')
    keys={'embeds','fields','name','value','inline','title','description','footer','text','timestamp','image','url','thread_id','thread_name','applied_tags','content','username','avatar_url','allowed_mentions','flags'}
    def visit(value,path=(),depth=0):
        if not isinstance(value,dict) or depth>8 or len(details)>=9:return
        errors=value.get('_errors',[])
        if isinstance(errors,list):
            for item in errors[:3]:
                code=item.get('code') if isinstance(item,dict) else None
                if isinstance(code,str) and re.fullmatch('[A-Z0-9_]{1,80}',code):details.append(('.'.join(path) or 'payload')+':'+code)
        for key,child in value.items():
            if isinstance(key,str) and (key in keys or re.fullmatch('[0-9]{1,2}',key)):visit(child,(*path,key),depth+1)
    visit(data.get('errors'))
    return service,'；'.join(details[:9]),data.get('code') if isinstance(data.get('code'),int) else None

def source_url(value):
    u=urllib.parse.urlsplit(urllib.parse.urljoin(SOURCE,value))
    valid=(u.netloc=='www.yysls.cn' and re.fullmatch(r'/news/(?:official|update|activity)/\d{8}/[\w-]+\.html',u.path)) or (u.netloc=='www.wherewindsmeetgame.com' and re.fullmatch(r'/hmt/news/official/[\w-]+\.html',u.path))
    if u.scheme!='https' or not valid:raise MonitorError('公告出現未支援的來源網址。')
    return urllib.parse.urlunsplit(('https',u.netloc,u.path,'',''))

def version_image_reference(title):
    """Match the website's reference role; mixed main/reference titles stay ambiguous."""
    title = re.sub(r'\s+', '', unicodedata.normalize('NFKC', title))
    return bool(re.search(r'版本[內内]容一[覽览]', title)) and not bool(
        re.search(r'(?:全新|返場|返场)外[觀观]一[覽览]', title))


def mainland_update_reference(item):
    """Mirror the site's dated official CN version-update poster role."""
    if not item['url'].startswith('https://www.yysls.cn/news/update/'):
        return False
    title=re.sub(r'\s+','',unicodedata.normalize('NFKC',item['title']))
    m=re.fullmatch(r'(\d{1,2})月(\d{1,2})日\d+(?:\.\d+){1,3}[A-Z]?版本.{0,80}更新公告',title,re.I)
    return bool(m and not re.search(r'修[復复正]|[調调]整|[優优]化',title) and 1<=int(m[1])<=12 and 1<=int(m[2])<=31)


def shopping_article(text):
    product=r'外[观觀]|套[装裝]|[时時][装裝]|[发髮]型|[战戰]令|[礼禮]包|商城|特效|配[饰飾]|坐[骑騎]'
    sale=r'上架|上新|上[线線]|登[场場]|推出|返[场場]|[开開]售|[贩販]售|[发發]售|[购購][买買得入]|[兑兌][换換]|抽取|抽[奖獎]|售[价價]|[优優]惠[价價]'
    return bool(re.search(product,text) and re.search(sale,text))

def clean(value): return ' '.join(value.split())

def official_video(value):
    u=urllib.parse.urlsplit(value)
    return u.scheme=='https' and u.hostname in {'yysls.fp.ps.netease.com','nie.v.netease.com','nie.res.netease.com','www.yysls.cn','www.wherewindsmeetgame.com'} and not u.username and not u.password and u.port in {None,443} and bool(re.search(r'\.(?:mp4|webm)$',u.path,re.I))

def official_image(value):
    try:
        u=urllib.parse.urlsplit(value)
        return u.scheme=='https' and u.hostname in {'nie.res.netease.com','r.res.easebar.com','www.yysls.cn','www.wherewindsmeetgame.com'} and not u.username and not u.password and u.port in {None,443}
    except ValueError:return False

def valid_date(value):
    try:
        return date.fromisoformat(value).isoformat() if re.fullmatch(r'20\d{2}-\d{2}-\d{2}',value) else ''
    except ValueError:return ''

def list_publication_date(url,day,year):
    """Publication comes from date markup; the CN URL supplies only a year hint."""
    md=re.fullmatch(r'(\d{1,2})[./-](\d{1,2})',clean(day))
    if not md:return ''
    m,d=map(int,md.groups())
    if year:
        if not re.fullmatch(r'20\d{2}',clean(year)):return ''
        return valid_date(f'{int(clean(year)):04d}-{m:02d}-{d:02d}')
    path=re.search(r'/(20\d{2})(\d{2})(\d{2})/',url)
    if not path:return ''
    try:hint=date(*map(int,path.groups()))
    except ValueError:return ''
    candidates=[]
    for y in (hint.year-1,hint.year,hint.year+1):
        try:candidates.append(date(y,m,d))
        except ValueError:pass
    nearest=min(candidates,key=lambda value:abs(hint-value),default=None)
    return nearest.isoformat() if nearest and abs(hint-nearest)<=timedelta(days=60) else ''

def validated_next(base,href,page,total):
    if not 1<=page<=total<=2000:raise MonitorError('官網頁數資料異常。')
    if page==total:
        if href:raise MonitorError('官網末頁仍有下一頁。')
        return None
    if not href:raise MonitorError('官網缺少下一頁連結。')
    candidate=urllib.parse.urljoin(base,href)
    expected=base+f'index_{page+1}.html'
    if candidate!=expected:raise MonitorError('官網下一頁連結不符預期頁序。')
    return candidate

class ListParser(HTMLParser):
    def __init__(self,base=SOURCE):
        self.base=base
        super().__init__(convert_charrefs=True)
        self.items=[];self.current=None;self.last_page=None;self.next_url='';self.field=None;self.parts=[]
        self.day=[];self.year=[];self.totals=set();self.total_active=False
    def handle_starttag(self,tag,attrs):
        a=dict(attrs);classes=set((a.get('class') or '').split())
        if str(a.get('data-all','')).isdigit():self.totals.add(int(a['data-all']))
        if tag=='b' and a.get('id')=='total':self.total_active=True
        if tag=='a' and 'next-btn' in classes:
            if self.next_url:raise MonitorError('官網有多個下一頁連結。')
            self.next_url=a.get('href') or ''
        if tag=='a' and 'news' in classes:
            if self.current is not None:raise MonitorError('官網公告卡片巢狀。')
            try:url=source_url(urllib.parse.urljoin(self.base,a.get('href') or ''))
            except MonitorError:return
            self.current={'url':url,'title':clean(a.get('title') or ''),'summary':'','image':'','publishedAt':''}
            self.parts=[];self.day=[];self.year=[];self.field=None
        if self.current is not None:
            if tag=='img' and not self.current['image']:self.current['image']=a.get('src') or ''
            if tag=='p':
                if classes&{'date_day','date-day'}:self.field='day'
                elif classes&{'date_year','date-year'}:self.field='year'
    def handle_data(self,text):
        if self.total_active and text.strip().isdigit():self.totals.add(int(text.strip()))
        if self.current is not None:
            self.parts.append(text)
            if self.field=='day':self.day.append(text)
            elif self.field=='year':self.year.append(text)
    def handle_endtag(self,tag):
        if tag=='b':self.total_active=False
        if self.current is None:return
        if tag=='p':self.field=None
        if tag=='a':
            self.current['summary']=clean(' '.join(self.parts))[:800]
            self.current['publishedAt']=list_publication_date(self.current['url'],''.join(self.day),''.join(self.year))
            if not self.current['title'] or not self.current['publishedAt']:
                raise MonitorError('公告列表缺少標題或發布日期，保留補查。')
            self.items.append(self.current);self.current=None;self.field=None
    def close(self):
        super().close()
        if self.current is not None or not self.items or len(self.totals)!=1:
            raise MonitorError('公告列表或頁數未完整解析。')
        self.last_page=self.totals.pop()
        if not 1<=self.last_page<=2000:
            raise MonitorError('公告頁數超出安全範圍。')

class DetailParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True);self.stack=[];self.article_depth=None;self.parts=[];self.images=[];self.media=[];self.date='';self.date_depth=None;self.date_parts=[];self.found_article=False
    def handle_starttag(self,tag,attrs):
        a=dict(attrs);classes=(a.get('class') or '').split()
        if 'artText' in classes or 'art-text' in classes:
            self.article_depth=len(self.stack)+1;self.found_article=True
        if tag not in VOID:self.stack.append(tag)
        if self.article_depth:
            if tag=='img' and official_image(a.get('src') or '') and not re.search(r'video_cover_default|loading|spacer',a['src'],re.I):
                self.images.append(a['src'])
                self.media.append({'url':a['src'],'kind':'image','context':clean(''.join(self.parts)[-300:])[-240:]})
            video=a.get('data-movieurl') or (a.get('src') if tag in {'video','source'} else '')
            if video and official_video(video):self.media.append({'url':video,'kind':'video','context':clean(''.join(self.parts)[-300:])[-240:]})
            if tag in {'p','br','section','h2','h3'}:self.parts.append('\n')
        if not self.article_depth and ('date' in classes or 'artDate' in classes):
            self.date_depth=len(self.stack);self.date_parts=[]
    def handle_endtag(self,tag):
        if tag in VOID:return
        if self.article_depth and len(self.stack)==self.article_depth:self.article_depth=None
        if self.stack:
            for i in range(len(self.stack)-1,-1,-1):
                if self.stack[i]==tag:del self.stack[i:];break
        if self.date_depth is not None and len(self.stack)<self.date_depth:
            matches={valid_date(v.replace('/','-')) for v in re.findall(r'20\d{2}[-/]\d{2}[-/]\d{2}',clean(' '.join(self.date_parts)))}
            matches.discard('')
            if len(matches)>1 or self.date and matches and self.date not in matches:raise MonitorError('官方內文發布日期不唯一。')
            if matches:self.date=next(iter(matches))
            self.date_depth=None
    def handle_data(self,text):
        if self.article_depth and not any(t in {'script','style'} for t in self.stack):self.parts.append(text)
        if self.date_depth is not None:self.date_parts.append(text)
    def text(self):return '\n'.join(clean(p) for p in ''.join(self.parts).splitlines() if clean(p))[:100000]

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def request(url,method='GET',body=None,headers=None,max_bytes=8*1024*1024):
    payload=None if body is None else json.dumps(body,ensure_ascii=False).encode()
    h={'User-Agent':'WWM-CN-Shopping-Monitor/1.0','Accept-Encoding':'identity'};h.update(headers or {})
    if payload is not None:h['Content-Type']='application/json; charset=utf-8'
    attempts=3 if method=='GET' else 1
    for n in range(attempts):
        try:
            req=urllib.request.Request(url,data=payload,method=method,headers=h)
            with urllib.request.build_opener(NoRedirect()).open(req,timeout=25) as response:
                # Bounded read() can return fewer bytes than Content-Length
                # without raising IncompleteRead on a prematurely closed socket.
                length=response.headers.get('Content-Length','')
                expected=int(length) if length.isascii() and length.isdigit() and not response.headers.get('Transfer-Encoding') else None
                if expected is not None and expected>max_bytes:raise MonitorError('來源回應超出大小限制。')
                raw=response.read(max_bytes+1)
                if expected is not None and len(raw)!=expected:raise http.client.IncompleteRead(raw,expected-len(raw))
            if len(raw)>max_bytes:raise MonitorError('來源回應超出大小限制。')
            return raw
        except urllib.error.HTTPError as e:
            code=e.code
            try:error_body=e.read(32768)
            except (OSError,ValueError,http.client.HTTPException):error_body=b''
            finally:e.close()
            if method=='GET' and code in {429,500,502,503,504} and n+1<attempts:time.sleep(n+1);continue
            service,detail,api_code=response_error(url,error_body)
            raise HttpError(code,service,detail,api_code) from None
        except (urllib.error.URLError,TimeoutError,OSError,http.client.HTTPException) as error:
            # Only retry reads. A write can have succeeded before its response
            # was interrupted; existing notification claims must not be replayed.
            service=response_error(url,b'')[0]
            reason=type(error).__name__
            if n+1<attempts:
                print(f'[重試] {service}讀取中斷（{reason}），第 {n+1}/{attempts} 次；自動重試。',file=sys.stderr)
                time.sleep(2**n);continue
            if method!='GET':raise MonitorError(f'{service}傳送結果未確認（{reason}）；未自動重送寫入請求。') from None
            raise MonitorError(f'{service}讀取失敗（{reason}）；已完成 {attempts} 次嘗試。') from None

def json_request(url,**kwargs):
    try:return json.loads(request(url,**kwargs))
    except (ValueError,UnicodeError):raise MonitorError('服務未回傳有效 JSON。') from None

OCR_SLOTS=threading.Semaphore(2)
OCR_VERSION='segments-v2'
OCR_MAX_PIXELS=140_000_000
OCR_MAX_DIMENSION=60000
OCR_SEGMENT_HEIGHT=2400
OCR_OVERLAP=96
OCR_MAX_SEGMENTS=32
OCR_MAX_IMAGES=12
OCR_IMAGE_BUDGET=180
OCR_ARTICLE_BUDGET=240

def cache_text(path,text):
    tmp=None
    try:
        path.parent.mkdir(parents=True,exist_ok=True)
        # Unique temporary filename avoids concurrent cache races.
        with tempfile.NamedTemporaryFile('w',encoding='utf-8',dir=path.parent,delete=False) as f:
            tmp=Path(f.name);f.write(text);f.flush();os.fsync(f.fileno())
        tmp.replace(path)
    except OSError:
        raise MonitorFault('無法保存本機補查／OCR／健康紀錄；不應視為來源暫時異常。') from None
    finally:
        if tmp is not None and tmp.exists():tmp.unlink(missing_ok=True)

def ocr_one(path,language):
    result=subprocess.run(['tesseract',str(path),'stdout','-l',language+'+eng','--psm','11'],capture_output=True,timeout=45,check=True,env={**os.environ,'OMP_THREAD_LIMIT':'1'})
    text=result.stdout.decode('utf-8')[:100000]
    return re.sub(r'(?<=[\u3400-\u9fff])[^\S\n]+(?=[\u3400-\u9fff])','',text)

def image_ocr_segments(raw,language,cache,deadline=None):
    """Decode bounded official images and resume by verified image+segment hash."""
    from PIL import Image
    from io import BytesIO
    key=hashlib.sha256(raw+(language+OCR_VERSION).encode()).hexdigest()
    full=cache/(key+'.txt')
    if full.exists():return full.read_text(encoding='utf-8')[:100000]
    try:decoded=Image.open(BytesIO(raw))
    except Image.DecompressionBombError:raise MonitorError('圖片解碼尺寸超出安全上限。') from None
    with OCR_SLOTS,decoded as image,tempfile.TemporaryDirectory(prefix='wwm-ocr-') as directory:
        # Queue waiting must not consume an image's own processing budget.
        started=time.monotonic()
        w,h=image.size
        if not (0<w<=OCR_MAX_DIMENSION and 0<h<=OCR_MAX_DIMENSION and w*h<=OCR_MAX_PIXELS):
            raise MonitorError('圖片像素或尺寸超出安全上限。')
        if getattr(image,'n_frames',1)!=1:raise MonitorError('公告圖片不是單張靜態影像。')
        if w>10000:raise MonitorError('圖片寬度超出辨識上限。')
        starts=[0]
        while starts[-1]+OCR_SEGMENT_HEIGHT<h:starts.append(starts[-1]+OCR_SEGMENT_HEIGHT-OCR_OVERLAP)
        if len(starts)>OCR_MAX_SEGMENTS:raise MonitorError('圖片分段超出安全上限。')
        # Avoid wasting OCR time when previous invocations have already
        # completed segments. Every success is checkpointed independently.
        texts=[]
        work=Path(directory)
        for y in starts:
            end=min(h,y+OCR_SEGMENT_HEIGHT)
            segment=cache/(key+'-'+str(y)+'-'+str(end)+'.txt')
            if segment.exists():text=segment.read_text(encoding='utf-8')[:100000]
            else:
                if time.monotonic()-started>=OCR_IMAGE_BUDGET or deadline is not None and time.monotonic()>=deadline:
                    raise MonitorError('圖片分段辨識尚未完成；已保存分段進度。')
                path=work/'segment.png'
                image.crop((0,y,w,end)).convert('RGB').save(path,'PNG')
                text=ocr_one(path,language)
                cache_text(segment,text)
            # Only remove exact repeated boundary lines. No fuzzy merge or
            # inferred characters; uncertainty is resolved by a person.
            previous=texts[-1].splitlines() if texts else []
            current=text.splitlines()
            overlap=next((n for n in range(min(4,len(previous),len(current)),0,-1) if previous[-n:]==current[:n]),0)
            texts.append('\n'.join(current[overlap:]))
        text='\n'.join(texts)[:100000]
        if not text.strip():raise MonitorError('圖片已讀取但未取得可辨識文字。')
        cache_text(full,text)
    return text

def image_article_text(images,language='chi_tra',*,strict=False):
    """No external AI. Return only complete OCR; checkpoint partial images."""
    if not images:return ''
    if not shutil.which('tesseract'):
        if strict:raise MonitorFault('圖片辨識工具不可用，請修復執行環境。')
        return ''
    urls=list(dict.fromkeys(images))
    if len(urls)>OCR_MAX_IMAGES:
        if strict:raise MonitorError('公告圖片數超出辨識上限；保留人工核對。')
        urls=urls[:OCR_MAX_IMAGES]
    texts=[];deadline=time.monotonic()+OCR_ARTICLE_BUDGET
    for url in urls:
        if not official_image(url):
            if strict:raise MonitorError('公告圖片來源無法確認。')
            continue
        try:
            if time.monotonic()>=deadline:raise MonitorError('公告圖片辨識尚未完成；已保留分段進度。')
            raw=request(url,max_bytes=32*1024*1024)
            cache=Path(os.environ.get('OCR_CACHE_DIR','/tmp/wwm-announcement-ocr'))
            cache.mkdir(parents=True,exist_ok=True)
            texts.append(image_ocr_segments(raw,language,cache,deadline))
        except ImportError:
            raise MonitorFault('圖片辨識依賴未安裝，請修復執行環境。') from None
        except (MonitorError,OSError,ValueError,subprocess.SubprocessError,UnicodeError) as error:
            reason='辨識逾時' if isinstance(error,subprocess.TimeoutExpired) else str(error) if isinstance(error,MonitorError) else '圖片下載或辨識失敗（'+type(error).__name__+'）'
            print('[待補查] '+reason+'，保留來源等待下次補查。',file=sys.stderr)
            if strict:raise MonitorError(reason+'；未使用不完整的圖文資料。') from None
    return '\n'.join(texts)[:100000]

@dataclass
class CollectionResult:
    articles: list
    candidates: list
    pending: list
    retry_full: bool
    list_failures: int
    detail_failures: int
    successful_pages: int
    successful_details: int

def state_path():
    return Path(os.environ.get('SHOPPING_RETRY_FILE','.cache/shopping-retry/state.json'))

def read_recovery_state(path):
    """Cache only public article metadata; a cache miss defaults to the usual scope."""
    if not path.exists():return [],False
    try:
        data=json.loads(path.read_text(encoding='utf-8'))
        if data['version'] not in (1,2) or not isinstance(data['retryFull'],bool) or not isinstance(data['pending'],list):raise ValueError()
        pending=[]
        for item in data['pending']:
            if not isinstance(item,dict) or any(not isinstance(item.get(k),str) for k in ('url','title','summary','image','publishedAt')):raise ValueError()
            url=source_url(item['url'])
            if not item['title'] or not re.fullmatch(r'20\d{2}-\d{2}-\d{2}',item['publishedAt']):raise ValueError()
            pending.append({**{k:item[k] for k in ('title','summary','image','publishedAt')},'url':url})
        return pending,data['retryFull'] or data['version']==1
    except (OSError,ValueError,KeyError,TypeError,MonitorError):
        print('::warning::補查紀錄無法讀取，改為完整補查近 90 天。',file=sys.stderr)
        return [],True

def write_recovery_state(path,pending,retry_full):
    """Atomically checkpoint candidates before any website writes."""
    cache_text(path,json.dumps({'version':2,'pending':pending,'retryFull':retry_full},ensure_ascii=False))

HEALTH_REMINDER_SECONDS=6*60*60

def health_path(mode):
    # Preview and production must not acknowledge each other's alerts.
    root=Path(os.environ.get('SHOPPING_HEALTH_DIR',str(state_path().parent/'health')))
    return root/(mode+'.json')

def record_health(path,group,kind,message='',now=None):
    """One alert per incident/transition, then no more than once per six hours.

    The checkpoint contains only stable categories and timestamps. In particular,
    no tokens, article text, delivery claims, or Discord data enter this cache.
    """
    now=int(time.time() if now is None else now)
    health={}
    if path.exists():
        try:
            saved=json.loads(path.read_text(encoding='utf-8'))
            if saved.get('version')!=1 or not isinstance(saved.get('groups'),dict):raise ValueError()
            for name,entry in saved['groups'].items():
                if name not in {'source','history'} or not isinstance(entry,dict) or not isinstance(entry.get('kind'),str) or any(type(entry.get(k)) is not int or not 0<=entry[k]<=now for k in ('first','lastAlert')) or entry['first']>entry['lastAlert']:
                    raise ValueError()
                health[name]=entry
        except (OSError,ValueError,TypeError,AttributeError):
            print('[健康紀錄] 無法還原告警紀錄，本次重新建立。',file=sys.stderr)
    old=health.get(group)
    due=False
    if kind:
        same=old is not None and old['kind']==kind
        due=not same or now-old['lastAlert']>=HEALTH_REMINDER_SECONDS
        health[group]={'kind':kind,'first':old['first'] if same else now,'lastAlert':now if due else old['lastAlert']}
    else:
        health.pop(group,None)
    # Persist before emitting an annotation or returning a failing exit status.
    cache_text(path,json.dumps({'version':1,'groups':health},ensure_ascii=False))
    if kind:
        if due:
            level='error' if kind=='outage' else 'warning'
            print(f'::{level}::{message}（首次／每 6 小時提醒）',file=sys.stderr)
        else:
            print('[持續異常，已限頻] '+message,file=sys.stderr)
    elif old:
        print('::notice::'+('公告來源' if group=='source' else '陸服歷史回查')+'已恢復。',file=sys.stderr)
    return due

def summarize(status,message,coverage):
    summary=os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary,'a',encoding='utf-8') as f:
            f.write('## 兩服商品前瞻\n\n'+status+'\n\n'+message+'\n\n'+coverage+'\n\n')

def collect(pages=None,now=None,pending=None):
    today=(now or datetime.now(timezone(timedelta(hours=8)))).date()
    cutoff=(today-timedelta(days=89)).isoformat();today_iso=today.isoformat()
    items={item['url']:item for item in (pending or []) if cutoff<=item['publishedAt']<=today_iso}
    if pending and len(items)<len(pending):
        print('[待補查] 部分待補查來源已超出既有 90 天收集範圍。',file=sys.stderr)
    list_failures=successful_pages=0
    for base in [SOURCE,'https://www.wherewindsmeetgame.com/hmt/news/']:
        url=base;expected_total=None;visited=set();older_pages=0;seen_source={}
        for page in range(1,(pages or 100)+1):
            try:
                if url in visited:raise MonitorError('官網分頁循環。')
                parser=ListParser(base);parser.feed(request(url).decode('utf-8'));parser.close()
                if expected_total is not None and parser.last_page!=expected_total:raise MonitorError('官網頁數在補查中變動。')
                expected_total=parser.last_page
                next_url=validated_next(base,parser.next_url,page,expected_total)
                for item in parser.items:
                    if not valid_date(item['publishedAt']) or item['publishedAt']>today_iso:raise MonitorError('公告發布日期未解析或在未來。')
                    previous=seen_source.get(item['url'])
                    if previous is not None and previous!=item['publishedAt']:
                        raise MonitorError('相同公告在不同頁的發布日期衝突。')
                if page>1 and all(item['url'] in seen_source for item in parser.items):
                    raise MonitorError('官網分頁重複回傳前頁內容。')
            except (MonitorError,OSError,UnicodeError) as error:
                list_failures+=1
                print(f'[待補查] 公告列表暫時無法讀取：{base} 第 {page} 頁（{type(error).__name__}）；下一次完整補查。',file=sys.stderr)
                break
            visited.add(url);successful_pages+=1
            for item in parser.items:
                seen_source[item['url']]=item['publishedAt']
                if cutoff<=item['publishedAt']<=today_iso:items[item['url']]=item
            print('公告翻頁：'+base+' 第 '+str(page)+' 頁',file=sys.stderr)
            older_pages=older_pages+1 if all(i['publishedAt']<cutoff for i in parser.items) else 0
            if not next_url or older_pages>=2:break
            url=next_url
        else:
            if pages is None:
                list_failures+=1
                print('[待補查] 公告超過安全翻頁上限，保留完整補查標記。',file=sys.stderr)
    def detail(item):
        try:
            parser=DetailParser();parser.feed(request(item['url']).decode('utf-8'));parser.close()
            if not parser.found_article:raise MonitorError('官網未回傳可辨識的公告內文。')
            text=parser.text();method='html'
            cn_reference=mainland_update_reference(item)
            reference=version_image_reference(item['title']) or cn_reference
            # Version overview posters are reference-only on the site. Preserve
            # their official URL/media even when the introduction has no sale
            # words, and don't require OCR to recognize an image-only reference.
            if reference and not text and not parser.images:
                raise MonitorError('版本圖片公告未取得內文或圖片。')
            failed_ocr=False
            if cn_reference and parser.images:
                try:
                    ocr=image_article_text(parser.images,'chi_sim',strict=True)
                    if ocr:
                        text=(text+'\n'+ocr).strip()[:100000];method='image-ocr'
                except (MonitorError,OSError,UnicodeError,subprocess.SubprocessError):
                    # The URL and genuine image remain useful for manual pairing.
                    # Keep this evidence for retry rather than dropping the reference.
                    failed_ocr=True
                    print('[待補查] 陸服版本長圖辨識待補查：'+item['url'],file=sys.stderr)
            elif not reference and not text and parser.images:
                text=image_article_text(parser.images,'chi_sim' if 'www.yysls.cn/' in item['url'] else 'chi_tra',strict=True)
                if text:method='image-ocr'
            unavailable=not text or failed_ocr
            if unavailable:
                print('[人工核對] 公告無標準內文，保留商品摘要供手動整理：'+item['url'],file=sys.stderr)
                text=item['summary']
            if not reference and not shopping_article(item['title']+'\n'+text):return None,False
            article={**item,'text':text,'contentUnavailable':unavailable,'contentMethod':method,'publishedAt':parser.date or item['publishedAt'],'media':parser.media[:80]}
            if not cutoff<=article['publishedAt']<=today_iso:return None,False
            if parser.images:article['image']=parser.images[0]
            return article,failed_ocr
        except (MonitorError,OSError,UnicodeError) as error:
            print(f'[待補查] 公告原文待補查：{item["url"]}（{type(error).__name__}）；未提交不完整公告。',file=sys.stderr)
            return None,True
    candidates=list(items.values())
    with ThreadPoolExecutor(max_workers=6) as pool:results=list(pool.map(detail,candidates))
    articles=sorted([article for article,failed in results if article is not None],key=lambda i:(i['publishedAt'],i['url']))
    failures=[item for item,(_,failed) in zip(candidates,results) if failed]
    return CollectionResult(articles,candidates,failures,bool(list_failures),list_failures,len(failures),successful_pages,len(candidates)-len(failures))

def oidc_token():
    url=os.environ.get('ACTIONS_ID_TOKEN_REQUEST_URL','');token=os.environ.get('ACTIONS_ID_TOKEN_REQUEST_TOKEN','')
    parts=urllib.parse.urlsplit(url)
    if parts.scheme!='https' or not parts.hostname or not (parts.hostname.endswith('.actions.githubusercontent.com') or parts.hostname.endswith('.actions.githubusercontent.net')) or not token:
        raise MonitorError('請在專用 GitHub Actions 工作流程執行，並保留 id-token: write。')
    query=urllib.parse.parse_qs(parts.query);query['audience']=[SITE]
    url=urllib.parse.urlunsplit((parts.scheme,parts.netloc,parts.path,urllib.parse.urlencode(query,doseq=True),''))
    data=json_request(url,headers={'Authorization':'Bearer '+token})
    if not isinstance(data.get('value'),str):raise MonitorError('GitHub 未提供同步身分。')
    return data['value']

def webhooks(value):
    urls=[]
    for line in value.splitlines():
        line=line.strip()
        if not line:continue
        u=urllib.parse.urlsplit(line)
        if u.scheme!='https' or u.netloc not in {'discord.com','discordapp.com','ptb.discord.com','canary.discord.com'} or not re.fullmatch(r'/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9._-]+',u.path) or u.fragment:
            raise MonitorError('CN_SHOPPING_DISCORD_WEBHOOK_URLS 格式錯誤。')
        q=urllib.parse.parse_qs(u.query)
        if set(q)-{'wait'}:raise MonitorError('請使用論壇頻道的 Webhook 原始網址，不要指定單一貼文。')
        normal=urllib.parse.urlunsplit((u.scheme,u.netloc,u.path,'',''))
        if normal not in urls:urls.append(normal)
    if len(urls)>10:raise MonitorError('論壇推播最多設定 10 個頻道。')
    return urls

def snowflake(value):return isinstance(value,str) and re.fullmatch(r'[0-9]{17,20}',value) is not None

PRODUCT_TAG_NAMES = (
    '人物套裝', '髮型', '武器外觀', '夥伴配飾', '夥伴套裝',
    '武學特效', '奇術特效', '游光', '坐騎', '資源禮包',
    '人物配飾', '外觀禮包', '其他',
)

def forum_tag_config():
    path=Path(__file__).with_name('discord-product-tags.json')
    if not path.exists():return {}
    try:data=json.loads(path.read_text(encoding='utf-8'))
    except (ValueError,OSError):raise MonitorError('商品論壇標籤設定無法讀取。') from None
    channels=data.get('channels') if isinstance(data,dict) else None
    if not isinstance(channels,dict) or len(channels)>10:raise MonitorError('商品論壇標籤設定格式不正確。')
    for channel,tags in channels.items():
        if not snowflake(channel) or not isinstance(tags,dict) or set(tags)!=set(PRODUCT_TAG_NAMES) or not all(snowflake(v) for v in tags.values()) or len(set(tags.values()))!=len(PRODUCT_TAG_NAMES):
               raise MonitorError('每個商品論壇需為所有商品類型設定標籤 ID，且 ID 不得重複。')
    return channels

def product_tag_ids(notice, tags):
    category = (notice.get('product') or {}).get('category', '其他')
    category = {
        '配飾': '夥伴配飾',
        '伙伴配飾': '夥伴配飾',
        '寵物配飾': '夥伴配飾',
        '伙伴套裝': '夥伴套裝',
        '寵物套裝': '夥伴套裝',
        '套裝': '人物套裝',
        '遊光': '游光',
    }.get(category, category)
    name = category if category in PRODUCT_TAG_NAMES else '其他'
    return [tags[name]] if name in tags else []

def forum_targets(hooks):
    targets=[]
    for hook in hooks:
        info=json_request(hook)
        if info.get('type')!=1 or not all(snowflake(info.get(k)) for k in ['id','guild_id','channel_id']) or info['id']!=hook.split('/')[-2]:
            raise MonitorError('請使用伺服器內論壇頻道的傳入 Webhook。')
        destination=hashlib.sha256(('discord-forum:'+info['guild_id']+':'+info['channel_id']).encode()).hexdigest()[:32]
        if any(t['destination']==destination for t in targets):continue
        targets.append({'hook':hook,'destination':destination,'guildId':info['guild_id'],'channelId':info['channel_id'],'webhookId':info['id']})
    return targets

def period(value,precise=False):
    if not value:return '未確認'
    try:
        if 'T' not in value:return value
        return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(timezone(timedelta(hours=8))).strftime('%Y/%m/%d %H:%M:%S' if precise else '%Y/%m/%d %H:%M')+'（台灣時間）'
    except (ValueError,TypeError):return '未確認'

def latest_offer(product,server):
    offers=[o for o in product.get('offers',[]) if o['server']==server]
    return max(offers,key=lambda o:o.get('sourceDate') or o.get('startsAt') or '',default=None)

def regular_price_text(offer):
    if not offer:return '尚未查證'
    if offer.get('price') is None:return '固定價格未確認'
    return f"{offer['price']:,} {offer['currency']}"

def price_text(offer):
    if not offer or offer.get('salePrice') is None:return regular_price_text(offer)
    original='原價未確認' if offer.get('price') is None else '原價：'+regular_price_text(offer)
    return original+'\n上架優惠：'+f"{offer['salePrice']:,} {offer['currency']}"

def forum_payload_v1(notice,is_update=False,legacy=False,listing_dates=True):
    p=notice.get('product') or {};name=p.get('name') or notice['name'];image=p.get('image') or notice['image']
    if image.startswith('/'):image=SITE+image
    status={'unknown':'待查證','unreleased':'尚未上架','announced':'官方已預告','released':'曾於國際服上架'}.get(p.get('internationalStatus') or notice.get('internationalStatus'),'待查證')
    pricing=regular_price_text if legacy else price_text
    show_dates=listing_dates and not legacy
    def listing_date(o):return period(o.get('startsAt')) if o and o.get('startsAt') else '待確認'
    mainland=latest_offer(p,'mainland')
    fields=[{'name':'陸服價格','value':pricing(mainland)[:180],'inline':True}]
    if show_dates:fields.append({'name':'陸服上架日期','value':listing_date(mainland),'inline':True})
    international=latest_offer(p,'international')
    if international:fields.append({'name':'國際服價格','value':pricing(international)[:180],'inline':True})
    if international and show_dates:fields.append({'name':'國際服上架日期','value':listing_date(international),'inline':True})
    if legacy:fields.append({'name':'分類','value':p.get('category') or '其他','inline':True})
    fields.append({'name':'國際服狀態','value':status,'inline':True})
    if not legacy and p.get('autoPublishedAt') and not p.get('checkedAt'):fields.append({'name':'資料狀態','value':'自動整理・待核對','inline':True})
    if p.get('internationalEvidenceUrl'):fields.append({'name':'國際服依據','value':'[官方公告]('+p['internationalEvidenceUrl']+')'})
    if p.get('videoUrl'):fields.append({'name':'效果展示','value':'[觀看影片]('+p['videoUrl']+')'})
    fields.append({'name':'商品圖鑑','value':'[圖片與更多販售紀錄]('+SITE+notice['url']+')'})
    main={'title':name[:100],'url':p.get('sourceUrl') or notice['sourceUrl'],'description':(p.get('description') or notice.get('description') or '商品資料')[:600 if legacy else 400],'color':0x55734C,'fields':fields}
    if image:main['image']={'url':image}
    if notice.get('publishedAt'):main['timestamp']=notice['publishedAt']
    embeds=[main]
    for server,label in [('mainland','陸服'),('international','國際服')]:
        o=latest_offer(p,server)
        if not o:continue
        values=[{'name':'價格' if legacy else '原價／一般售價','value':regular_price_text(o)[:80],'inline':True},{'name':'取得方式','value':o['method'],'inline':True}]
        if show_dates:values.extend([{'name':'上架日期','value':listing_date(o),'inline':True},{'name':'販售結束','value':period(o.get('endsAt')),'inline':True}])
        else:values.append({'name':'期間','value':period(o.get('startsAt'))+' ～ '+period(o.get('endsAt'))})
        if not legacy and o.get('salePrice') is not None:
            values.extend([{'name':'上架優惠價','value':f"{o['salePrice']:,} {o['currency']}"[:80],'inline':True},{'name':'上架優惠期間','value':period(o.get('saleStartsAt'),True)+' ～ '+period(o.get('saleEndsAt'),True)}])
            if o.get('saleNote'):values.append({'name':'優惠說明','value':o['saleNote'][:200]})
        values.append({'name':'用券條件','value':(o.get('coupons') or '尚未確認')[:350 if legacy else 250]})
        if o.get('note'):values.append({'name':'說明','value':o['note'][:350 if legacy else 200]})
        embeds.append({'title':label+'｜販售紀錄','url':o['sourceUrl'],'color':0x55734C if server=='mainland' else 0xA6744F,'fields':values,'footer':{'text':'來源日期：'+(o.get('sourceDate') or '未確認')}})
    content=(('📝 **商品資料更新**' if is_update else '🛍️ **商品前瞻與購買資料**')+'\n陸服與國際服分別記錄；歷次整理保留在本篇。') if legacy else ''
    return {'username':'燕雲快報｜商品前瞻','content':content,'allowed_mentions':{'parse':[]},'embeds':embeds}

def acquisition(value):
    return {'直購':'商店直購','抽取':'其他'}.get(value,value or '未確認')

def offer_notes(offer):
    values=[]
    for key in ['note','coupons']:
        value=(offer.get(key) or '').strip()
        if not value or re.search(r'用券條件待核對|價格[／/]取得方式待核對|自動整理初稿|國際服資訊待查證',value):continue
        if value not in values:values.append(value)
    return '\n'.join(values)

def forum_payload_v2(notice,is_update=False,legacy=False,listing_dates=True):
    if legacy:return forum_payload_v1(notice,is_update,legacy,listing_dates)
    payload=forum_payload_v1(notice,is_update,False,listing_dates)
    p=notice.get('product') or {};main=payload['embeds'][0]
    # A deliberately cleared image on the current product must not fall back to
    # a stale snapshot image, especially for an item with only an official video.
    image=p.get('image','') if p else notice.get('image','')
    main.pop('image',None)
    if image:main['image']={'url':SITE+image if image.startswith('/') else image}
    fields=[f for f in main['fields'] if f['name'] not in {'資料狀態','商品圖鑑','國際服依據'}]
    methods=[]
    for server,label in [('mainland','陸服'),('international','國際服')]:
        o=latest_offer(p,server)
        if o:methods.append((label,acquisition(o.get('method'))))
    method='；'.join(label+'：'+value for label,value in methods) if len(methods)>1 else methods[0][1] if methods else '未確認'
    index=next((i for i,f in enumerate(fields) if f['name']=='國際服狀態'),len(fields))
    fields.insert(index,{'name':'取得方式','value':method[:300],'inline':True})
    if p.get('notes'):fields.append({'name':'備註','value':p['notes'][:700]})
    fields.append({'name':'\u200b','value':'[更多商品詳情]('+SITE+notice['url']+')'})
    main['fields']=fields
    for embed,server in zip(payload['embeds'][1:],[x for x in ['mainland','international'] if latest_offer(p,x)]):
        offer=latest_offer(p,server)
        embed['fields']=[f for f in embed['fields'] if f['name'] not in {'用券條件','說明'}]
        for field in embed['fields']:
            if field['name']=='取得方式':field['value']=acquisition(offer.get('method'))
        note=offer_notes(offer)
        if note:embed['fields'].append({'name':'備註','value':note[:700]})
    return payload

def forum_payload_v2_without_status(notice,is_update=False,legacy=False,listing_dates=True):
    payload=forum_payload_v2(notice,is_update,legacy,listing_dates)
    if not legacy:
        for embed in payload['embeds']:
            embed['fields']=[field for field in embed.get('fields',[]) if field['name']!='國際服狀態']
    return payload

def date_only(value):
    if not value:return '未確認'
    try:
        if 'T' not in value:return datetime.strptime(value,'%Y-%m-%d').strftime('%Y/%m/%d')
        return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(timezone(timedelta(hours=8))).strftime('%Y/%m/%d')
    except (ValueError,TypeError):return '未確認'

def forum_payload_compact(notice,is_update=False,legacy=False,listing_dates=True):
    if legacy:return forum_payload_v1(notice,is_update,True,listing_dates)
    p=notice.get('product') or {};name=p.get('name') or notice['name'];embeds=[]
    for server,label in [('mainland','陸服'),('international','國際服')]:
        o=latest_offer(p,server)
        if not o:continue
        fields=[{'name':'原價／一般售價','value':regular_price_text(o)[:100],'inline':True},{'name':'取得方式','value':acquisition(o.get('method')),'inline':True}]
        fields.extend([{'name':'上架日期','value':date_only(o.get('startsAt')),'inline':True},{'name':'販售結束','value':date_only(o.get('endsAt')),'inline':True}])
        if o.get('salePrice') is not None:
            fields.extend([{'name':'上架優惠價','value':f"{o['salePrice']:,} {o['currency']}"[:100],'inline':True},{'name':'上架優惠期間','value':date_only(o.get('saleStartsAt'))+' ～ '+date_only(o.get('saleEndsAt'))}])
            if o.get('saleNote'):fields.append({'name':'優惠說明','value':o['saleNote'][:700]})
        note=offer_notes(o)
        if note:fields.append({'name':'備註','value':note[:700]})
        fields.append({'name':'依據公告','value':'[官方公告]('+o['sourceUrl']+')・'+date_only(o.get('sourceDate'))})
        embed={'title':(name+'｜'+label+'商品資訊')[:180],'url':o['sourceUrl'],'color':0x55734C if server=='mainland' else 0xA6744F,'fields':fields}
        embeds.append(embed)
    if not embeds:
        embeds=[{'title':name[:100],'url':p.get('sourceUrl') or notice['sourceUrl'],'color':0x55734C,'fields':[]}]
    first=embeds[0];description=p.get('description') or notice.get('description') or ''
    if description:first['description']=description[:600]
    image=p.get('image','') if p else notice.get('image','')
    if image:first['image']={'url':SITE+image if image.startswith('/') else image}
    if p.get('videoUrl'):first['fields'].append({'name':'效果展示','value':'[觀看影片]('+p['videoUrl']+')'})
    if p.get('notes'):first['fields'].append({'name':'商品備註','value':p['notes'][:700]})
    embeds[-1]['fields'].append({'name':'\u200b','value':'[更多商品詳情]('+SITE+notice['url']+')'})
    return {'content':'','embeds':embeds,'allowed_mentions':{'parse':[]}}

def forum_payload_full(notice,is_update=False,legacy=False,listing_dates=True):
    if legacy:return forum_payload_v1(notice,is_update,True,listing_dates)
    payload=forum_payload_v2_without_status(notice,is_update,False,listing_dates)
    product=notice.get('product') or {};main=payload['embeds'][0]
    main.pop('timestamp',None)
    # Keep the established product cover plus one latest record per server.
    # Only the date values change; no separate server source is invented.
    for server,label in [('mainland','陸服'),('international','國際服')]:
        offer=latest_offer(product,server)
        if not offer:
            main['fields']=[f for f in main['fields'] if f['name'] not in {label+'價格',label+'上架日期'}]
            continue
        for field in main['fields']:
            if field['name']==label+'上架日期':field['value']=date_only(offer.get('startsAt')) if offer.get('startsAt') else '待確認'
    for embed,server in zip(payload['embeds'][1:],[server for server in ['mainland','international'] if latest_offer(product,server)]):
        offer=latest_offer(product,server)
        for field in embed['fields']:
            if field['name']=='上架日期':field['value']=date_only(offer.get('startsAt')) if offer.get('startsAt') else '待確認'
            elif field['name']=='販售結束':field['value']=date_only(offer.get('endsAt'))
            elif field['name']=='期間':field['value']=date_only(offer.get('startsAt'))+' ～ '+date_only(offer.get('endsAt'))
            elif field['name']=='上架優惠期間':field['value']=date_only(offer.get('saleStartsAt'))+' ～ '+date_only(offer.get('saleEndsAt'))
        embed['footer']={'text':'來源日期：'+date_only(offer.get('sourceDate'))}
    return payload

def forum_payload_compact_with_notes(notice,is_update=False,legacy=False,listing_dates=True):
    if legacy:return forum_payload_v1(notice,is_update,True,listing_dates)
    payload=forum_payload_compact(notice,is_update,False,listing_dates)
    hidden={'販售結束','上架優惠期間','依據公告'}
    for embed in payload['embeds']:
        embed['fields']=[field for field in embed.get('fields',[]) if field['name'] not in hidden]
    return payload

def forum_payload_before_pool_rename(notice,is_update=False,legacy=False,listing_dates=True):
    # Historical renderers remain available only to identify uncertain deliveries.
    # New posts and opening-message updates share this note-free display policy.
    payload=forum_payload_compact_with_notes(notice,is_update,legacy,listing_dates)
    hidden={'備註','商品備註','優惠說明'}
    for embed in payload['embeds']:
        embed['fields']=[field for field in embed.get('fields',[]) if field['name'] not in hidden]
    return payload

def forum_payload_with_description(notice,is_update=False,legacy=False,listing_dates=True):
    if (notice.get('product') or {}).get('category')=='配飾':
        notice={**notice,'product':{**notice['product'],'category':'伙伴配飾'}}
    payload=forum_payload_before_pool_rename(notice,is_update,legacy,listing_dates)
    for embed in payload['embeds']:
        for field in embed.get('fields',[]):
            if field['name']=='取得方式':field['value']=field['value'].replace('活動抽取','轉盤獎池')
    p=notice.get('product') or {};label={'武器外觀':'對應武器','武學特效':'對應武學','奇術特效':'對應奇術'}.get(p.get('category'))
    if label and p.get('baseName'):
        payload['embeds'][0]['fields'].insert(0,{'name':label,'value':p['baseName'][:80],'inline':True})
    return payload

def forum_payload(notice,is_update=False,legacy=False,listing_dates=True):
    payload=forum_payload_with_description(notice,is_update,legacy,listing_dates)
    for embed in payload['embeds']:
        embed.pop('description',None)
    return payload

def message_matches_payload(message,payload):
    def embed_value(e):
        value={k:e.get(k) for k in ['title','description','url','color'] if k in e}
        value['fields']=[{'name':f.get('name'),'value':f.get('value'),'inline':bool(f.get('inline',False))} for f in e.get('fields',[])]
        if e.get('image'):value['image']=e['image'].get('url')
        if e.get('footer'):value['footer']=e['footer'].get('text')
        if e.get('timestamp'):
            try:value['timestamp']=datetime.fromisoformat(e['timestamp'].replace('Z','+00:00')).astimezone(timezone.utc).isoformat()
            except (ValueError,TypeError):value['timestamp']=e['timestamp']
        return value
    return (message.get('content') or '')==payload.get('content','') and [embed_value(e) for e in message.get('embeds',[])]==[embed_value(e) for e in payload.get('embeds',[])]

def recovery_match(message,notice):
    # Old posts may still contain a visible recovery marker. New posts are matched
    # against the exact saved content, prices, sources and publication timestamp.
    legacy='商品編號：'+notice['productId']+'｜推播：'+notice['id']
    if any(e.get('footer',{}).get('text')==legacy for e in message.get('embeds',[])):return True
    for legacy_format,listing_dates in [(False,True),(False,False),(True,False)]:
        for update in [False,True]:
            for formatter in [forum_payload,forum_payload_with_description,forum_payload_before_pool_rename,forum_payload_compact_with_notes,forum_payload_full,forum_payload_compact,forum_payload_v2_without_status,forum_payload_v2,forum_payload_v1]:
                expected=formatter(notice,update,legacy_format,listing_dates)
                if message_matches_payload(message,expected):return True
    return False

def deliver(token,recover_url=''):
    hooks=webhooks(os.environ.get('CN_SHOPPING_DISCORD_WEBHOOK_URLS',''))
    if not hooks:
        if recover_url:raise MonitorError('請先設定商品論壇專用的 CN_SHOPPING_DISCORD_WEBHOOK_URLS。')
        print('::notice::已同步待整理公告；尚未設定商品論壇 Webhook，未發送任何 Discord 訊息。')
        return 0
    destinations=forum_targets(hooks);targets=[t['destination'] for t in destinations]
    tag_config=forum_tag_config()
    for t in destinations:
        if t['channelId'] not in tag_config:print('::notice::商品論壇尚未綁定標籤 ID；目前發文不套用標籤，等待 Discord 管理端設定。')
        else:print('商品論壇已載入九種分類標籤設定：'+t['channelId'])
    headers={'Authorization':'Bearer '+token}
    data=json_request(SITE+'/api/products/notifications',headers=headers)
    def receipt(notice,t,action,**extra):
        return json_request(SITE+'/api/products/notifications',method='POST',body={'id':notice['id'],'receipt':t['destination'],'targets':targets,'action':action,**extra},headers=headers)
    if recover_url:
        match=re.fullmatch(r'https://(?:ptb\.|canary\.)?discord\.com/channels/([0-9]{17,20})/([0-9]{17,20})/([0-9]{17,20})',recover_url.strip())
        if not match:raise MonitorError('復原請填完整的 Discord 訊息連結。')
        guild,thread,message=match.groups()
        for t in destinations:
            if t['guildId']!=guild:continue
            try:result=json_request(t['hook']+'/messages/'+message+'?thread_id='+thread)
            except HttpError as e:
                if e.status in {403,404}:continue
                raise
            if result.get('webhook_id')!=t['webhookId'] or result.get('channel_id')!=thread:continue
            matches=[n for n in data['notices'] if recovery_match(result,n)]
            if len(matches)!=1:continue
            receipt(matches[0],t,'complete',guildId=guild,threadId=thread,messageId=message)
            print('已復原論壇回執，沒有重送訊息。');return 0
        raise MonitorError('找不到與待確認傳送相符的論壇訊息；沒有修改紀錄或重送。')
    sent=0
    for notice in data['notices']:
        for t in destinations:
            if t['destination'] in notice.get('deliveredTo',[]):continue
            begun=receipt(notice,t,'begin')
            if begun.get('alreadyDelivered') or begun.get('cancelled'):continue
            thread=begun.get('threadId') or '';recreated=False
            def send_to_thread(thread_id):
                payload=forum_payload(notice,bool(thread_id));query={'wait':'true'}
                if thread_id:
                    body={key:payload[key] for key in ['content','embeds','allowed_mentions']}
                    return json_request(t['hook']+'/messages/'+thread_id+'?thread_id='+thread_id,method='PATCH',body=body)
                if thread_id:query['thread_id']=thread_id
                else:
                    category=(notice.get('product') or {}).get('category','商品')
                    title_category='套裝' if category=='人物套裝' else category
                    payload['thread_name']=('【'+title_category+'】'+notice['name'])[:100]
                    tags=product_tag_ids(notice,tag_config.get(t['channelId'],{}))
                    if tags:payload['applied_tags']=tags
                return json_request(t['hook']+'?'+urllib.parse.urlencode(query),method='POST',body=payload)
            rejected={400,401,403,404,405,413,415,429}
            try:result=send_to_thread(thread)
            except HttpError as e:
                if not (thread and e.status in {400,404} and e.api_code==10003):
                    if e.status in rejected:receipt(notice,t,'cancel')
                    raise
                # A definite rejection of the old thread is safe to replace. Keep
                # the same claim so a failed new send cannot start duplicate posts.
                receipt(notice,t,'recreate',threadId=thread,discordCode=10003)
                thread='';recreated=True
                try:result=send_to_thread('')
                except HttpError as retry:
                    if retry.status in rejected:receipt(notice,t,'cancel')
                    raise
            if not snowflake(result.get('id')) or not snowflake(result.get('channel_id')) or result['channel_id']==t['channelId'] or (thread and result['channel_id']!=thread):
                raise MonitorError('Discord 傳送結果尚未確認；已暫停該商品重送，請核對論壇後使用復原操作。')
            expected=forum_payload(notice,bool(thread))
            stored=json_request(t['hook']+'/messages/'+result['id']+'?thread_id='+result['channel_id']) if thread else result
            if not message_matches_payload(stored,expected):
                raise MonitorError('Discord 首篇內容核對未通過，已保留待確認狀態；未建立其他貼文。')
            if not thread and product_tag_ids(notice,tag_config.get(t['channelId'],{})):
                print('新商品首篇已帶入分類標籤：'+notice['productId']+'；'+(notice.get('product') or {}).get('category','其他'))
            receipt(notice,t,'complete',guildId=t['guildId'],threadId=result['channel_id'],messageId=result['id'])
            print('已核對商品首篇：'+notice['productId']+'；'+str(len(expected['embeds']))+' 張卡片。')
            if recreated:print('原商品論壇貼文不存在，已重新建立貼文；後續更新沿用新篇：https://discord.com/channels/'+t['guildId']+'/'+result['channel_id'])
            sent+=1
    return sent

def maintenance(token):
    path=Path(__file__).with_name('shopping-maintenance.json')
    if not path.exists():return
    try:data=json.loads(path.read_text(encoding='utf-8'))
    except (ValueError,OSError):raise MonitorError('商品維護清單無法讀取。') from None
    requests=data.get('requests') if isinstance(data,dict) else None
    if not isinstance(requests,list) or len(requests)>100:raise MonitorError('商品維護清單格式錯誤。')
    for item in requests:
        if not isinstance(item,dict) or item.get('action') not in {'delete','republish','refresh_all','repair_image'} or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,79}',str(item.get('requestId',''))):raise MonitorError('商品維護操作格式錯誤。')
        result=json_request(SITE+'/api/products/maintenance',method='POST',body=item,headers={'Authorization':'Bearer '+token})
        if not result.get('ok'):raise MonitorError('商品維護未完成；沒有繼續推播。')
        if not result.get('alreadyProcessed'):print('商品維護已完成：'+item['action']+'；排入同步 '+str(result.get('queued',0))+' 件。')
        if result.get('repaired'):print('商品圖片已修復：'+result['productId']+'｜'+result['name'])

def mainland_history_page(page):
    """Read one official archive page without applying the normal 90-day filter."""
    wanted=SOURCE if page==1 else SOURCE+f'index_{page}.html'
    parser=ListParser(SOURCE);parser.feed(request(wanted,max_bytes=2_000_000).decode('utf-8'));parser.close()
    validated_next(SOURCE,parser.next_url,page,parser.last_page)
    if not parser.items or parser.last_page<page or parser.last_page>2000:
        raise MonitorError(f'陸服歷史公告第 {page} 頁索引不完整，已保留進度。')
    incomplete=False
    def detail(item):
        fingerprint=hashlib.sha256(json.dumps([item['url'],item['title'],item['publishedAt'],OCR_VERSION],ensure_ascii=False).encode()).hexdigest()
        cache=Path(os.environ.get('OCR_CACHE_DIR','/tmp/wwm-announcement-ocr'))/'history-v2'/(fingerprint+'.json')
        try:
            if cache.is_file() and time.time()-cache.stat().st_mtime<172800:
                stored=json.loads(cache.read_text(encoding='utf-8'))
                if stored.get('url')==item['url'] and valid_date(stored.get('date','')):return stored,False
        except (OSError,ValueError,TypeError):pass
        try:
            detail=DetailParser();detail.feed(request(item['url'],max_bytes=2_000_000).decode('utf-8'));detail.close()
            title=item['title'];text=detail.text()
            summary=item['summary']
            # OCR is evidence for review, never for deciding a same-product merge.
            likely_goods=bool(KEYWORDS.search(title+' '+summary)) or bool(re.search(r'版本|更新|內容一覽|内容一览',title))
            images=list(dict.fromkeys(detail.images))
            image_text='\n'.join(image_article_text(images[i:i+2],'chi_sim',strict=True) for i in range(0,min(len(images),6),2)) if images and (not text or likely_goods and len(text)<450) else ''
            if not detail.found_article or not text and not detail.images:
                return None,True
            date=detail.date or item['publishedAt']
            if not valid_date(date):return None,True
            record={'url':item['url'],'title':title[:250],'date':date,'text':text[:28000],
                    'ocr':image_text[:12000],'images':list(dict.fromkeys(detail.images))[:30]}
            cache_text(cache,json.dumps(record,ensure_ascii=False))
            return record,False
        except (MonitorError,OSError,ValueError):
            return None,True
    with ThreadPoolExecutor(max_workers=6) as pool:
        results=list(pool.map(detail,parser.items[:40]))
    articles=[doc for doc,_ in results if doc is not None]
    incomplete=len(parser.items)>40 or any(failed for _,failed in results)
    # A failed page is retried on the next monitor run; do not mistake it for an empty page.
    if not articles and incomplete:raise MonitorError(f'陸服歷史公告第 {page} 頁原文暫時無法讀取。')
    return articles,page==parser.last_page,incomplete

def run_mainland_history():
    endpoint=SITE+'/api/products/mainland-history'
    saved=reviewed=0
    deadline=time.monotonic()+270
    for _ in range(8):
        if time.monotonic()>=deadline:break
        job=json_request(endpoint,headers={'Authorization':'Bearer '+oidc_token()})
        page=job.get('page',0);targets=job.get('targets',[])
        if not page or not targets:break
        try:articles,last,incomplete=mainland_history_page(page)
        except (MonitorError,OSError,ValueError) as error:
            raise SourceUnavailable('陸服歷史公告來源暫時無法核對；保留頁面進度。') from None
        result=json_request(endpoint,method='POST',
            body={'page':page,'targets':targets,'last':last,'incomplete':incomplete,'articles':articles},
            headers={'Authorization':'Bearer '+oidc_token()})
        saved+=result.get('saved',0);reviewed+=result.get('review',0)
        print(f'陸服歷史回查：第 {page} 頁，完成補錄 {saved} 件，待核對 {reviewed} 件。',file=sys.stderr)
        if incomplete:
            return saved,reviewed,True
    return saved,reviewed,False

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--mode',choices=['scan','preview'],default='scan');parser.add_argument('--scope',choices=['latest','full'],default='full');args=parser.parse_args()
    try:
        recover_url=os.environ.get('RECOVER_MESSAGE_URL','').strip()
        if recover_url and args.mode=='scan':
            deliver(oidc_token(),recover_url);return 0
        path=state_path()
        pending,retry_full=read_recovery_state(path) if args.mode=='scan' else ([],False)
        full=args.scope=='full' or retry_full
        print('收集範圍：'+('兩服近 90 天完整補查' if full else '兩服最新公告（各兩頁）')+f'；上次待補查 {len(pending)} 篇',file=sys.stderr)
        result=collect(pages=None if full else 2,pending=pending)
        articles=result.articles
        partial=bool(result.list_failures or result.detail_failures)
        coverage=f'公告列表失敗 {result.list_failures} 處；原文待補查 {result.detail_failures} 篇。'
        outage=partial and not result.successful_details and bool(result.candidates or not result.successful_pages)
        kind='outage' if outage else ('partial-list-detail' if result.list_failures and result.detail_failures else 'partial-list' if result.list_failures else 'partial-detail') if partial else None
        # Production checkpoint remains distinct; preview never writes article state.
        if args.mode=='scan':
            # Until every ingest batch is acknowledged, keep all candidates for replay.
            write_recovery_state(path,result.candidates,result.retry_full)
        health=health_path(args.mode)
        label='來源暫時全部無法核對' if outage else '本次部分完成' if partial else '掃描完成'
        due=record_health(health,'source',kind,label+'；'+coverage)
        if outage:
            message='沒有足夠已核實的公告；未同步、未推播。'
            if args.mode=='preview':message+='（唯讀預覽）'
            else:message+='已保留補查紀錄。'
            reminder='本次發出異常提醒。' if due else '相同故障提醒已限頻，來源仍異常；並非恢復正常。'
            summarize('⚠️ 來源暫時中斷',message,coverage+reminder)
            # First/6h reminder is red; intervening runs remain visibly degraded
            # in the summary without generating another GitHub failure email.
            return 1 if due else 0
        if args.mode=='preview':
            print(json.dumps({'count':len(articles),'partial':partial,'pendingCount':result.detail_failures,'listFailures':result.list_failures,'articles':[{'title':a['title'],'url':a['url'],'publishedAt':a['publishedAt']} for a in articles]},ensure_ascii=False,indent=2))
            summarize('⚠️ 預覽部分完成，待補查' if partial else '✅ 預覽完成',
                      f'讀取 {len(articles)} 篇公告；未同步網站、未推播、未修改正式去重或補查紀錄。',coverage)
            return 0
        # Replaying official sources uses the existing source-level deduplication.
        token=oidc_token();data={'added':0,'draftsCreated':0,'autoPublished':0}
        for start in range(0,max(1,len(articles)),5):
            batch=json_request(SITE+'/api/products/ingest',method='POST',body={'articles':articles[start:start+5],'runId':os.environ.get('GITHUB_RUN_ID',''),'historicalBackfill':full},headers={'Authorization':'Bearer '+token})
            for key in data:data[key]+=batch.get(key,0)
        write_recovery_state(path,result.pending,result.retry_full)
        if partial:print('本次部分完成；'+coverage+' 已保留補查紀錄，下一次執行自動續查。',file=sys.stderr)
        maintenance(token)
        sent=deliver(token)
        history_pending=False
        try:
            history_saved,history_review,history_pending=run_mainland_history()
            print(f'陸服歷史回查已執行；本批補錄 {history_saved} 件、交站主核對 {history_review} 件。')
        except SourceUnavailable:
            history_pending=True
        record_health(health,'history','pending' if history_pending else None,'陸服歷史公告仍有待補查項目，保留頁面進度，下次繼續。')
        message=f'已檢查 {len(articles)} 篇購物相關公告；新增公告 {data["added"]} 篇；自動新增商品 {data.get("draftsCreated",0)} 件；自動發布 {data.get("autoPublished",0)} 件；Discord 同步 {sent} 則。'
        print(message)
        summarize('⚠️ 部分完成，待補查' if partial or history_pending else '✅ 掃描完成',message,
                  coverage+(' 陸服歷史回查尚有待補查項目。' if history_pending else '')+'\n\n公告及候選依網站驗證、站主審核規則整理；僅既有合格通知佇列會推播。歷史補查不新建推播。')
        return 0
    except (MonitorError,MonitorFault) as e:
        print('ERROR: '+str(e),file=sys.stderr)
        summarize('❌ 程式／同步／交付故障',str(e),'需檢查工作流程紀錄；未將故障標記成來源正常。')
        return 1
    except Exception as e:
        message='未預期錯誤（'+type(e).__name__+'）；未輸出權杖或 Webhook。'
        print('ERROR: '+message,file=sys.stderr)
        summarize('❌ 程式／同步／交付故障',message,'需檢查工作流程紀錄。')
        return 1
if __name__=='__main__':sys.exit(main())
