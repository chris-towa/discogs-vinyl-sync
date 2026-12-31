"""Small, read-only retailer reference index. Python stdlib only."""
from __future__ import annotations
import argparse
import datetime as dt
import json
import re
import time
import unicodedata
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError

UA = "ChrisVinylReferenceScanner/1.0 (+https://github.com/chris-towa/discogs-vinyl-sync)"
PRODUCT_AGENT = "chrisvinylreferencescanner"
MAX_BYTES = 5_000_000
MAX_DETAILS = 12
MIN_DELAY = 10
UTC = dt.timezone.utc

class ScanError(Exception):
    pass

def now():
    return dt.datetime.now(UTC).isoformat()

class Node:
    def __init__(self, tag="", attrs=()):
        self.tag, self.a, self.children = tag, dict(attrs), []
    def walk(self):
        yield self
        for c in self.children:
            if isinstance(c, Node):
                yield from c.walk()
    def text(self):
        if self.tag in ("script", "style", "template", "noscript") or "hidden" in self.a or self.a.get("aria-hidden") == "true":
            return ""
        return " ".join(c.text() if isinstance(c, Node) else c for c in self.children).strip()
    def raw(self):
        return "".join(c for c in self.children if isinstance(c, str))
    def find(self, tag=None, **attrs):
        return [n for n in self.walk() if (not tag or n.tag == tag) and all(n.a.get(k)==v for k,v in attrs.items())]

class DOM(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root=Node()
        self.stack=[self.root]
        self.feed(html)
    def handle_starttag(self, tag, attrs):
        n=Node(tag, attrs)
        self.stack[-1].children.append(n)
        if tag not in {"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}:
            self.stack.append(n)
    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(Node(tag,attrs))
    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1,0,-1):
            if self.stack[i].tag==tag:
                del self.stack[i:]
                break
    def handle_data(self,data):
        self.stack[-1].children.append(data)

def nodes_json(x):
    if isinstance(x,dict):
        yield x
        for v in x.values():
            yield from nodes_json(v)
    elif isinstance(x,list):
        for v in x:
            yield from nodes_json(v)

def structured(root):
    for script in root.find("script",type="application/ld+json"):
        try:
            yield from nodes_json(json.loads(script.raw()))
        except (ValueError,TypeError):
            continue

def typ(x,t):
    v=x.get("@type",[])
    return t in (v if isinstance(v,list) else [v])

def textval(x):
    if isinstance(x,dict):
        return str(x.get("name") or "")
    return str(x or "")

def normalize(x):
    return "".join(c for c in unicodedata.normalize("NFKD", str(x)).casefold() if c.isalnum() and not unicodedata.combining(c))

def title_norm(s):
    return normalize(re.sub(r"\s*\((?:\d{4}\s+)?(?:repress|reissue|remaster(?:ed)?|vinyl edition)[^)]*\)\s*$","",str(s),flags=re.I))

def canonical(url):
    p=urlsplit(url)
    return urlunsplit((p.scheme,p.netloc,p.path,"",""))

def same_host(url, home):
    p,h=urlsplit(url),urlsplit(home)
    return p.scheme=="https" and p.netloc==h.netloc and not p.username and not p.password

def links(root, shop, base):
    found=[]
    for a in root.find("a"):
        u=canonical(urljoin(base,a.a.get("href","")))
        if same_host(u,shop["home"]) and re.fullmatch(shop["pattern"],urlsplit(u).path) and u not in found:
            found.append(u)
    return found

def amount(s):
    try:
        v=Decimal(str(s).replace(",","."))
        if v.is_finite() and 0<v<10000:
            return str(v.quantize(Decimal("0.01")))
    except (InvalidOperation,ValueError):
        pass
    return None

def stock(v):
    return {"InStock":"in_stock","OutOfStock":"out_of_stock","SoldOut":"out_of_stock","PreOrder":"preorder","PreSale":"preorder","BackOrder":"backorder","Discontinued":"out_of_stock"}.get(str(v).rsplit("/",1)[-1],"unknown")

def safe_link(u):
    p=urlsplit(str(u))
    return str(u) if p.scheme=="https" and p.hostname and not p.username and not p.password else None

def record(shop,url,artist,title,label,cat,price,currency,availability,fmt,evidence,tracks=None,condition=None):
    if not all(isinstance(x,str) for x in (artist,title,label,cat)):
        raise ScanError("Identity fields not strings")
    return dict(shop=shop["id"],url=url,artist=artist,title=title,label=label,catalog_number=cat,
                price=amount(price),currency=currency,availability=availability,format=fmt,
                condition=condition,checked_at=now(),evidence=evidence,tracks=tracks or [],
                listening_url=url)

def parse_schema(shop,url,root):
    data=list(structured(root))
    products=[p for p in data if typ(p,"Product") and p.get("mpn")]
    if len(products)!=1:
        raise ScanError("Expected one Product with manufacturer/catalogue number")
    p=products[0]
    offers=p.get("offers",[])
    if isinstance(offers,dict):
        offers=[offers]
    # One unambiguous product-specific offer only. Aggregate or mixed variants are not safe.
    offers=[o for o in offers if isinstance(o,dict) and typ(o,"Offer")]
    if len(offers)!=1:
        raise ScanError("Ambiguous offer/variant")
    o=offers[0]
    if o.get("url") and canonical(o["url"])!=url:
        raise ScanError("Offer URL differs from detail URL")
    albums=[x for x in data if typ(x,"MusicAlbum") and canonical(x.get("url",url))==url]
    album=albums[0] if len(albums)==1 else {}
    artist=textval(album.get("byArtist"))
    title=textval(album.get("name"))
    if not artist or not title:
        parts=re.split(r"\s+[–—-]\s+",p.get("name",""),maxsplit=1)
        if len(parts)==2:
            artist,title=parts
    label=textval(p.get("brand"))
    release=album.get("albumRelease",{})
    vinyl="Vinyl" in str(release.get("musicReleaseFormat","")) or bool(re.search(r"\bvinyl\b",p.get("description","")+" "+p.get("category",""),re.I))
    status=stock(o.get("availability"))
    # Explicit human-visible negatives on the primary product area override structured stock.
    # HHV details carry their own Product offer; unrelated recommendation cards are not inspected.
    if status=="in_stock" and shop["id"]=="hhv":
        text=root.text()
        if not re.search(r"\b(?:sofort lieferbar|versandfertig|auf lager|lieferbar in 1.2 werktagen)\b",text,re.I):
            status="unknown"
        if re.search(r"lieferbar ab \d{1,2}\.\d{1,2}\.\d{4}",text,re.I):
            status="unknown"
    if shop["id"]=="deejay" and status=="in_stock":
        if not re.search(r"Ready to ship",root.text(),re.I):
            status="unknown"
    tracks=[]
    for x in nodes_json(album.get("track",{})):
        if typ(x,"MusicRecording") and x.get("name"):
            # Reference only, no request against media servers; link the product player by default.
            tracks.append({"name":x["name"],"preview_page":url})
    return record(shop,url,artist,title,label,p["mpn"],o.get("price"),o.get("priceCurrency"),status,
                  "vinyl" if vinyl else "unknown","Product/Offer: "+str(o.get("availability")),tracks,
                  str(o.get("itemCondition","")).rsplit("/",1)[-1] or None)

def parse_hardwax(shop,url,root):
    headings=[h for h in root.find("h2") if any("/act/" in a.a.get("href","") for a in h.find("a"))]
    if len(headings)!=1:
        raise ScanError("No unique release heading")
    h=headings[0]; a=next(a for a in h.find("a") if "/act/" in a.a.get("href",""))
    artist=a.text().rstrip(":")
    title=h.text().removeprefix(a.text()).strip()
    labels=[a for a in root.find("a") if a.a.get("href","").startswith("/label/")]
    cats=[a.text() for a in root.find("a") if canonical(urljoin(url,a.a.get("href","")))==url and a.a.get("title","")==artist+": "+title and a.text()]
    if len(labels)!=1 or len(cats)!=1:
        raise ScanError("No unique label/catalogue")
    item=urlsplit(url).path.split("/")[1]
    add=[a for a in root.find("a") if a.a.get("href")=="#add/"+item and "to your order" in a.a.get("title","")]
    fmt="unknown"; price=None; status="unknown"
    if len(add)==1:
        t=add[0].text()
        m=re.fullmatch(r"(.+?)\s*€\s*([0-9]+(?:[.,][0-9]+)?)",t)
        if m:
            fmt,price=m.groups()
            if re.fullmatch(r"(?:(?:Do|\d+x)\s+)?(?:12\"|10\"|7\"|LP|EP)",fmt,re.I):
                status="in_stock"
    elif re.search(r"\b(?:out of stock|sold out|not available)\b",root.text(),re.I):
        status="out_of_stock"
    tracks=[]
    for a in root.find("a"):
        href=a.a.get("href","")
        if href.startswith("https://media.hardwax.com/audio/"+item+"_") and a.a.get("title"):
            # Store a named player reference instead of downloading or mirroring the clip.
            tracks.append({"name":a.a["title"].removeprefix(artist+": "),"preview_page":url})
    return record(shop,url,artist,title,labels[0].text(),cats[0],price,"EUR",status,
                  "vinyl" if status=="in_stock" else fmt,"Product-specific physical order control" if status=="in_stock" else "No confirmed physical order control",tracks)

def has_class(node, name):
    return name in node.a.get("class","").split()

def unique_class(root, name):
    items=[n for n in root.walk() if has_class(n,name)]
    if len(items)!=1:
        raise ScanError("Expected one "+name)
    return items[0]

def parse_oye(shop,url,root):
    info=unique_class(root,"product__info")
    artist=unique_class(info,"product__info__artist").text()
    title=unique_class(info,"product__info__name").text()
    label=unique_class(info,"product__info__label").text()
    price=re.fullmatch(r"(\d+(?:[.,]\d{2}))\s*€",unique_class(info,"product__info__price").text())
    part=" ".join(root.text().split()).split("More from",1)[0].split("Other people bought",1)[0]
    m=re.search(r"Cat No\s+([A-Za-z0-9._/-]+)",part,re.I)
    if not m or not price:
        raise ScanError("OYE catalogue or detail price unavailable")
    footers=[n for n in info.walk() if has_class(n,"product__info__footer")]
    statuses=[n.text() for n in footers]
    available=bool(statuses) and all("In Stock, Shipping 1-2 Days" in t for t in statuses)
    cart=any(has_class(n,"add-to-cart-button") and has_class(n,"available") for n in info.walk())
    status="in_stock" if available and cart else "unknown"
    if statuses and all(re.search(r"out of stock|sold out",t,re.I) for t in statuses): status="out_of_stock"
    if statuses and all(re.search(r"backorder",t,re.I) for t in statuses): status="backorder"
    vinyl=any(re.search(r'(?:12|10|7)[“”"]|\bLP\b',t) for t in statuses)
    tracks=[{"name":x,"preview_page":url} for x in dict.fromkeys(re.findall(r"\bTrack \d+\b",part))]
    return record(shop,url,artist,title,label,m[1],price[1],"EUR",status,
                  "vinyl" if vinyl else "unknown","; ".join(dict.fromkeys(statuses)),tracks)

def parse_clone(shop,url,root):
    rows=[n for n in root.find("tr") if n.find(itemprop="catalogNumber")]
    if len(rows)!=1: raise ScanError("Clone ambiguous pressing")
    row=rows[0]
    def field(name):
        found=row.find(itemprop=name)
        if len(found)!=1: raise ScanError("Clone missing "+name)
        return found[0].text()
    cat,label,fmt=field("catalogNumber"),field("recordLabel"),field("material")
    artists=root.find("h1",itemprop="author"); titles=root.find("h2")
    if len(artists)!=1 or not titles: raise ScanError("Clone identity ambiguous")
    artist,title=artists[0].text(),titles[0].text()
    st=unique_class(row,"status").text().lower()
    status={"in stock":"in_stock","out of stock":"out_of_stock","pre-order":"preorder","backorder":"backorder"}.get(st,"unknown")
    item=re.search(r"/item(\d+)\.html$",urlsplit(url).path)
    if not item: raise ScanError("Clone product ID missing")
    buttons=[b for b in row.find("button") if has_class(b,"addtocart") and b.a.get("data-url")=="/cart/add/"+item[1]]
    price=None
    if len(buttons)==1:
        m=re.fullmatch(r"€\s*(\d+(?:[.,]\d{2}))",buttons[0].text())
        if m: price=m[1]
    if status=="in_stock" and price is None: status="unknown"
    vinyl=bool(re.fullmatch(r"(?:(?:\d+\s*[xX]?)\s+)?(?:12inch|10inch|7inch|EP|LP)",fmt,re.I))
    tracks=[{"name":a.text(),"preview_page":url} for a in root.find("a") if a.a.get("href","").startswith(("/platen/mp3/"+item[1]+"/","https://clone.nl/platen/mp3/"+item[1]+"/")) and a.text()]
    return record(shop,url,artist,title,label,cat,price,"EUR",status,"vinyl" if vinyl else "unknown",st,tracks)


PARSERS={"schema":parse_schema,"hardwax":parse_hardwax,"oye":parse_oye,"clone":parse_clone}

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def robots_rules(text,agent=PRODUCT_AGENT):
    """Longest matching group and path, allow wins ties. Fail closed on explicit AI-use restrictions."""
    if re.search(r"(?im)^\s*Content-Signal\s*:.*(?:ai-input\s*=\s*no|use\s*=\s*reference)",text):
        raise ScanError("Content-Signal restricts AI use; shop disabled pending permission")
    groups=[]; agents=[]; rules=[]; delay=0.; directives=False
    def finish():
        if agents:
            groups.append((agents[:],rules[:],delay))
    for raw in text.splitlines():
        line=raw.split("#",1)[0].strip()
        if ":" not in line:
            continue
        key,val=(s.strip() for s in line.split(":",1)); key=key.lower()
        if key=="user-agent":
            if directives:
                finish(); agents=[]; rules=[]; delay=0.; directives=False
            agents.append(val.lower())
        elif agents and key in ("allow","disallow","crawl-delay"):
            directives=True
            if key=="crawl-delay":
                try: delay=max(delay,float(val))
                except ValueError: raise ScanError("Invalid crawl-delay")
            elif val:
                rules.append((key=="allow",val))
    finish()
    selected=[]; best=-1
    for aas,rr,dd in groups:
        match=max([len(a) if a!="*" else 0 for a in aas if a=="*" or a in agent.lower()]+[-1])
        if match>best: selected=[]; best=match
        if match>=0 and match==best: selected.append((rr,dd))
    return [r for rr,_ in selected for r in rr],max([MIN_DELAY]+[d for _,d in selected])

def allowed(rules,url):
    p=urlsplit(url); path=p.path+("?" + p.query if p.query else "")
    matched=[]
    for allow,pattern in rules:
        end=pattern.endswith("$"); pattern=pattern.removesuffix("$")
        expr="^"+re.escape(pattern).replace(r"\*",".*")+("$" if end else "")
        if re.search(expr,path):
            matched.append((len(pattern.replace("*","")),allow))
    return max(matched,default=(0,True))[1]

class Client:
    def __init__(self,shop):
        self.shop=shop; self.last=0; self.delay=MIN_DELAY; self.rules=[]
        self.opener=build_opener(NoRedirect())
        raw=self.fetch(shop["home"]+"/robots.txt",robots=True)
        if "<html" in raw[:500].lower() or "user-agent:" not in raw.lower():
            raise ScanError("Robots response not recognized; no crawling")
        self.rules,self.delay=robots_rules(raw)
        if self.delay>120:
            raise ScanError("Crawl delay exceeds daily scan budget")
    def fetch(self,url,robots=False):
        if not same_host(url,self.shop["home"]):
            raise ScanError("Outside approved origin")
        if not robots and not allowed(self.rules,url):
            raise ScanError("Disallowed by robots.txt")
        if not robots and re.search(r"/(?:admin|cart|basket|checkout|account|api|audio|download)(?:/|$)",urlsplit(url).path,re.I):
            raise ScanError("Transactional or media route prohibited")
        time.sleep(max(0,self.delay-(time.monotonic()-self.last)))
        self.last=time.monotonic()
        try:
            with self.opener.open(Request(url,headers={"User-Agent":UA,"Accept":"text/html,text/plain;q=0.8","Cache-Control":"no-cache"}),timeout=20) as r:
                if not same_host(r.geturl(),self.shop["home"]):
                    raise ScanError("Unexpected origin")
                age=r.headers.get("Age")
                if age and (not age.isdigit() or int(age)>3600):
                    raise ScanError("Cached response older than one hour")
                data=r.read(MAX_BYTES+1)
                if len(data)>MAX_BYTES:
                    raise ScanError("Response too large")
                s=data.decode(r.headers.get_content_charset() or "utf-8",errors="replace")
                if re.search(r"<title>\s*(?:Just a moment|Access Denied|Attention Required|Verify you are human)",s,re.I):
                    raise ScanError("Access challenge; stop shop")
                return s
        except HTTPError as e:
            raise ScanError(f"HTTP {e.code}; no retries or alternate routes") from e

def index_discogs(data_dir):
    status=json.loads((data_dir/"status.json").read_text())
    col=json.loads((data_dir/"collection.json").read_text())["releases"]
    wants=json.loads((data_dir/"wantlist.json").read_text())["wants"]
    sync=dt.datetime.fromisoformat(status["last_successful_sync"])
    age=dt.datetime.now(UTC)-sync
    if not (dt.timedelta(minutes=-5)<=age<=dt.timedelta(hours=48)):
        raise ScanError("Discogs sync too old or invalid")
    if not isinstance(col,list) or not isinstance(wants,list) or len(col)!=status["collection_items"] or len(wants)!=status["wantlist_items"]:
        raise ScanError("Discogs counts mismatch")
    def make(items):
        ids=set(); identities=set(); cats=defaultdict(set)
        for e in items:
            b=e["basic_information"]
            names=[a["name"] for a in b["artists"]]
            artist=normalize(" ".join(re.sub(r"\s+\(\d+\)$","",a) for a in names))
            title=title_norm(b["title"])
            identities.add((artist,title))
            for l in b["labels"]:
                cat=normalize(l["catno"])
                if cat not in ("","none","unknown","na"):
                    cats[cat].add((normalize(l["name"]),artist,title))
            ids.add(b["id"])
        return identities,cats,ids
    return make(col),make(wants),status

def match(rec,idx):
    identities,cats,_=idx
    artist=normalize(rec["artist"]); title=title_norm(rec["title"]); cn=normalize(rec["catalog_number"]); label=normalize(rec["label"])
    if (artist,title) in identities and artist and title:
        return "exact_artist_title"
    if cn in cats:
        for l,a,t in cats[cn]:
            if (label and label==l) or (artist==a and artist) or (title==t and title):
                return "catalogue_confirmed"
        return "ambiguous_catalogue"
    return "no_exact_match"

def qualify(rec,col,wants):
    rec["collection_match"]=match(rec,col); rec["wantlist_match"]=match(rec,wants)
    rec["eligible"]=(rec["availability"]=="in_stock" and rec["price"] is not None
                     and rec["currency"] in ("EUR","GBP") and rec["format"]=="vinyl"
                     and all(rec[k] for k in ("artist","title","catalog_number","label"))
                     and rec["collection_match"]=="no_exact_match")
    return rec

def changes(old,new):
    before={(x["shop"],x["url"]):x for x in old}
    result=[]
    for x in new:
        y=before.get((x["shop"],x["url"])); event=None
        if y is None: event="first_seen"
        elif y["availability"] in ("out_of_stock","backorder") and x["availability"]=="in_stock": event="restock"
        elif y["availability"]=="preorder" and x["availability"]=="in_stock": event="released"
        elif y["availability"]!=x["availability"]: event="availability_changed"
        if event: result.append({"shop":x["shop"],"url":x["url"],"event":event})
        if y and y["price"] and x["price"] and y["currency"]==x["currency"] and y["price"]!=x["price"]:
            result.append({"shop":x["shop"],"url":x["url"],"event":"price_changed","old":y["price"],"new":x["price"],"currency":x["currency"]})
    return result

def write(path,obj):
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj,ensure_ascii=False,indent=2)+"\n")
    tmp.replace(path)

def run(data_dir,out,config,limit):
    out.mkdir(parents=True,exist_ok=True)
    old=json.loads((out/"history.json").read_text()).get("items",[]) if (out/"history.json").exists() else []
    try:
        col,wants,discogs=index_discogs(data_dir)
    except Exception as e:
        write(out/"status.json",{"checked_at":now(),"status":"discogs_unverified","error":str(e),"eligible_count":0})
        write(out/"inventory.json",{"items":[],"checked_at":now()})
        write(out/"changes.json",{"events":[]})
        return 2
    records=[]; shops=[]
    for shop in config:
        report={"shop":shop["id"],"policy":shop["policy"],"status":"disabled","checked_at":now(),"detail_count":0,"errors":[]}
        shops.append(report)
        if not shop["enabled"] or shop["parser"] not in PARSERS: continue
        try:
            client=Client(shop)
            candidates=[]
            lists=[]
            for path in shop["lists"]:
                u=urljoin(shop["home"],path)
                lists.append(links(DOM(client.fetch(u)).root,shop,u))
            # Round-robin categories then recheck previously observed out-of-stock items.
            for i in range(max(map(len,lists),default=0)):
                for batch in lists:
                    if i<len(batch) and batch[i] not in candidates: candidates.append(batch[i])
            previous=[x["url"] for x in old if x["shop"]==shop["id"] and x["availability"] in ("out_of_stock","backorder","preorder") and same_host(x["url"],shop["home"]) and re.fullmatch(shop["pattern"],urlsplit(x["url"]).path)]
            chosen=list(dict.fromkeys(previous[:max(1,limit//3)]+candidates))[:limit]
            report["discovered"]=len(candidates); report["attempted"]=len(chosen)
            for url in chosen:
                html=client.fetch(url)
                try:
                    rec=PARSERS[shop["parser"]](shop,url,DOM(html).root)
                    records.append(qualify(rec,col,wants)); report["detail_count"]+=1
                except (ScanError,ValueError,TypeError,KeyError) as e:
                    report["errors"].append({"url":url,"error":str(e)})
            report["status"]="ok" if chosen and not report["errors"] else "partial" if report["detail_count"] else "no_verified_details"
        except Exception as e:
            report["status"]="stopped"; report["errors"].append({"error":str(e)})
    records.sort(key=lambda r:(not r["eligible"],r["wantlist_match"] not in ("exact_artist_title","catalogue_confirmed"),r["shop"],r["url"]))
    write(out/"inventory.json",{"checked_at":now(),"items":records})
    write(out/"changes.json",{"checked_at":now(),"events":changes(old,records)})
    history={(r["shop"],r["url"]):r for r in old}
    history.update({(r["shop"],r["url"]):r for r in records if r["availability"]!="unknown" or (r["shop"],r["url"]) not in history})
    retained=sorted(history.values(),key=lambda r:r["checked_at"],reverse=True)[:3000]
    write(out/"history.json",{"items":retained})
    write(out/"status.json",{"checked_at":now(),"status":"ok" if any(s["status"]=="ok" for s in shops) else "partial","discogs_sync":discogs["last_successful_sync"],"shops":shops,"eligible_count":sum(r["eligible"] for r in records)})
    return 0 if any(s["detail_count"] for s in shops) else 3

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--data",type=Path,default=Path("data"))
    p.add_argument("--out",type=Path,default=Path("shop-data"))
    p.add_argument("--config",type=Path,default=Path(__file__).with_name("shops.json"))
    p.add_argument("--limit",type=int,default=MAX_DETAILS)
    a=p.parse_args()
    return run(a.data,a.out,json.loads(a.config.read_text()),max(1,min(a.limit,MAX_DETAILS)))

if __name__=="__main__":
    raise SystemExit(main())
