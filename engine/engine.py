"""Finance job engine v1: reads jobs straight from company career sites (no LinkedIn / Naukri).

Flow per company:
  1. discover: open the careers page (plus iframes/scripts/job-search links), detect the hiring system (ATS)
  2. fetch: call that system's public job feed with finance keywords, India only where the feed allows
  3. filter: keep jobs whose TITLE is a finance role and whose location is in India
Output (engine/out/): jobs.json (all current), new.json (first seen this run), report.md (per company),
companies_report.json (machine report), state.json (seen ids), configs.json (cached ATS configs)

Option A anti-CAPTCHA / WAF stack (100% free by default, paid hooks optional & inactive unless secrets set):
  Tier 1: curl_cffi TLS/HTTP2 Chrome impersonation + realistic Chrome headers + cookie persistence + jitter
  Tier 2: Auto-retry with fresh session & alternate browser TLS profile on WAF/CAPTCHA/403/429/503
  Tier 3 (optional secret): PROXY_URL proxy routing
  Tier 4 (optional secret): FLARESOLVERR_URL or UNLOCKER_PROVIDER + UNLOCKER_API_KEY
  Tier 5 (optional free fallback): Patchright / Playwright headless Chromium for JS challenges (capped per run)
"""
import gzip
import hashlib
import html
import json
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote, urljoin, urlparse

import requests

try:
    from curl_cffi import requests as cffi_requests
    HAS_CFFI = True
except Exception:
    cffi_requests = None
    HAS_CFFI = False

try:
    from patchright.sync_api import sync_playwright as _sync_pw
    PW_FLAVOR = "patchright"
except Exception:
    try:
        from playwright.sync_api import sync_playwright as _sync_pw
        PW_FLAVOR = "playwright"
    except Exception:
        _sync_pw = None
        PW_FLAVOR = None

import seo
import sitenav

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")

# Realistic modern desktop browser profiles (aligned with curl_cffi TLS impersonation)
BROWSER_PROFILES = [
    ("chrome", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36", '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"', '"Windows"'),
    ("chrome124", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36", '"Chromium";v="124", "Google Chrome";v="124", "Not_A Brand";v="99"', '"Windows"'),
    ("chrome120", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36", '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"', '"macOS"'),
    ("safari17_0", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15", "", '"macOS"'),
]
UA = BROWSER_PROFILES[0][1]

T = 25
TERMS = ["finance", "accounting", "accountant", "tax", "audit", "treasury", "controller", "FP&A"]
NOW = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

# Anti-bot / optional fallback settings (all optional; defaults run 100% free)
PROXY_URL = (os.environ.get("PROXY_URL") or "").strip()
PROXY_ALWAYS = os.environ.get("PROXY_ALWAYS") == "1"
FLARESOLVERR_URL = (os.environ.get("FLARESOLVERR_URL") or "").strip().rstrip("/")
UNLOCKER_PROVIDER = (os.environ.get("UNLOCKER_PROVIDER") or "").strip().lower()
UNLOCKER_API_KEY = (os.environ.get("UNLOCKER_API_KEY") or "").strip()
ENABLE_BROWSER = os.environ.get("ENABLE_BROWSER", "1") != "0" and (_sync_pw is not None)
BROWSER_MAX_PAGES = int(os.environ.get("BROWSER_MAX_PAGES") or 30)

# ---------------- finance + India filters (on the job TITLE) ----------------
CATS = [
    ("FP&A / Business Finance", r"fp&a|fpa\b|financial planning|business finance|finance business partner|\bfbp\b|commercial finance|budget|forecast|management reporting|\bmis\b"),
    ("Accounts Payable / P2P", r"accounts payable|\bp2p\b|ptp\b|procure to pay|invoice processing|vendor payment"),
    ("Accounts Receivable / O2C", r"accounts receivable|\bo2c\b|otc\b|order to cash|ar collections?|credit control|billing|cash application|\bi2c\b"),
    ("Record to Report / GL", r"\br2r\b|\brtr\b|record to report|general ledger|\bgl\b|reconciliation|month.end|close\b|intercompany|fixed asset"),
    ("Controllership / Reporting", r"controller|controllership|financial reporting|statutory|consolidation|ifrs|ind ?as|us gaap|technical accounting|financial control|product control"),
    ("Tax", r"\btax|gst|transfer pricing|indirect tax|direct tax"),
    ("Audit / Assurance / SOX", r"audit|assurance|sox\b|internal control|ifc\b"),
    ("Treasury", r"treasury|cash management|liquidity"),
    ("Costing", r"cost account|costing|cost controller|product cost"),
    ("Deals / Valuation / IB", r"valuation|m&a|mergers|transaction|due diligence|deal advisory|investment banking|corporate development|equity research"),
    ("Risk / Credit", r"credit risk|credit analyst|market risk|financial risk|underwrit"),
    ("Payroll", r"payroll"),
    ("Finance Transformation / Systems", r"finance transformation|finance systems?|sap fi|fico|s/4hana finance|oracle financials|epm\b"),
    ("Accounting / Finance (general)", r"accountant|accounting|accounts\b|finance|financial|\bca\b|chartered accountant|\bcma\b|\bacca\b|cfo|f&a"),
]
CATS = [(n, re.compile(p, re.I)) for n, p in CATS]
NOT_FIN = re.compile(r"software|developer|engineer(?!ing finance)|architect|devops|\bqa\b|tester|designer|data scientist|"
                     r"full ?stack|front ?end|back ?end|sales executive|relationship manager|^rm\b|^rm[- ]|\brm-|field sales|"
                     r"workday hcm|oracle hcm|successfactors|servicenow|salesforce|cyber|security analyst|"
                     r"hr business partner|recruiter|talent acquisition|marketing|nurse|driver|technician|mechanic|electrical|mechanical|"
                     r"lending collection|collections? (executive|officer|agent)|area collection|collection manager|recovery|tele ?caller|"
                     r"quality (auditor|analyst)|\bvoice\b|design assurance|product manag|program manag|product team|"
                     r"strategic accounts|key accounts?|account (manager|executive|director)|\bit due diligence|"
                     r"housing finance.*(sales|product)|loan officer|\bsales\b(?! tax| accounting| audit| finance)|"
                     r"identity|governance user|access management|\biam\b|user reconciliation|business development|"
                     r"customer service|\bcse\b|\bdsmg\b|collections?\b.*(flows|bkt|bucket|motor|loans?|retail)|technical valuation|"
                     r"technical manager|bancassurance|relationship mgr|insurance (advisor|agent)|branch (manager|head)|\bteller\b|"
                     r"phone banking|call cent|customer (care|support)|loan (sales|counsel)|\bdsa\b|channel (manager|partner)|"
                     r"acquisition manager|wealth manager|privilege banker|personal banker|coding auditor|medical coding|clinical|\bcoder\b", re.I)
INDIA = re.compile(r"\bindia\b|\bind\b|, ?in\b|\bin[-/ ]|mumbai|navi mumbai|thane|pune|bengaluru|bangalore|hyderabad|chennai|gurgaon|gurugram|"
                   r"noida|delhi|ncr\b|kolkata|ahmedabad|vadodara|jaipur|kochi|coimbatore|chandigarh|indore|nagpur|lucknow|bhubaneswar|"
                   r"vizag|visakhapatnam|mysore|mysuru|trivandrum|thiruvananthapuram|goa|surat|jamnagar|bhopal|gift city|maharashtra|karnataka|"
                   r"telangana|tamil nadu|haryana|uttar pradesh|west bengal|gujarat|kerala|rajasthan|madhya pradesh|andhra pradesh|punjab|odisha", re.I)
FOREIGN = re.compile(r"\b(usa|u\.s\.a\.?|united states|united kingdom|\buk\b|england|scotland|wales|london|manchester|birmingham|leeds|glasgow|bristol|edinburgh|belfast|"
                     r"poland|warsaw|krakow|wroclaw|gdansk|philippines|manila|taguig|city of taguig|makati|cebu|quezon|"
                     r"mexico|mexico city|guadalajara|monterrey|brazil|sao paulo|são paulo|rio de janeiro|curitiba|"
                     r"singapore|dubai|abu dhabi|sharjah|uae|china|shanghai|beijing|shenzhen|guangzhou|chengdu|"
                     r"germany|mannheim|stuttgart|hamburg|berlin|frankfurt|munich|cologne|dusseldorf|düsseldorf|"
                     r"spain|madrid|barcelona|catalonia|valencia|portugal|lisbon|porto|costa rica|san jose|"
                     r"malaysia|kuala lumpur|penang|cyberjaya|hungary|budapest|romania|bucharest|cluj|czech|czechia|prague|brno|slovakia|bratislava|bulgaria|sofia|"
                     r"canada|toronto|vancouver|montreal|calgary|ottawa|australia|sydney|melbourne|brisbane|perth|adelaide|north rocks|"
                     r"new york|hoboken|jersey city|new jersey|boston|seattle|san francisco|los angeles|austin|dallas|houston|atlanta|charlotte|miami|denver|phoenix|philadelphia|washington|chicago|texas|california|florida|georgia|ohio|michigan|illinois|north carolina|virginia|massachusetts|maryland|pennsylvania|colorado|oregon|utah|"
                     r"rotterdam|netherlands|hoofddorp|amsterdam|utrecht|eindhoven|luxembourg|mauritius|port louis|belgium|anderlecht|brussels|antwerp|"
                     r"france|paris|lyon|toulouse|italy|milan|rome|turin|ireland|dublin|cork|switzerland|zurich|zürich|basel|geneva|austria|vienna|"
                     r"sweden|stockholm|gothenburg|denmark|copenhagen|norway|oslo|finland|helsinki|greece|athens|turkey|istanbul|ankara|"
                     r"egypt|cairo|kenya|nairobi|nigeria|lagos|south africa|johannesburg|cape town|angola|luanda|congo|kinshasa|ghana|accra|morocco|casablanca|tunisia|"
                     r"vietnam|ho chi minh|hanoi|cambodia|phnom penh|thailand|bangkok|indonesia|jakarta|japan|tokyo|osaka|korea|seoul|"
                     r"hong kong|taiwan|taipei|sri lanka|colombo|bangladesh|dhaka|nepal|kathmandu|pakistan|karachi|lahore|islamabad|myanmar|"
                     r"saudi|riyadh|jeddah|qatar|doha|oman|muscat|bahrain|kuwait|jordan|amman|israel|tel aviv|new zealand|auckland|wellington|"
                     r"argentina|buenos aires|chile|santiago|colombia|bogota|bogotá|peru|lima|uruguay|panama|kingston upon thames|ukraine|russia)\b", re.I)


def category(title):
    t = title or ""
    if not t or NOT_FIN.search(t):
        return None
    for name, rx in CATS:
        if rx.search(t):
            return name
    return None


def tidy_title(t):
    t = clean(str(t or "")).rstrip("_ ")
    t = re.sub(r"(_[0-9]{2,})+$", "", t)
    t = re.sub(r"\s*_\s*", " - ", t)
    t = re.sub(r"\s*[(\[]\s*$", "", t)
    return t.strip(" -")


def tidy_loc(l):
    l = clean(str(l or ""))
    l = re.sub(r"\b\d{6}\b", "", l)
    l = re.sub(r",\s*IN\b", ", India", l)
    parts, out = [p.strip(" ,|()") for p in re.split(r"[,|]", l)], []
    for p in parts:
        p = re.sub(r"\bIndia(\s+India)+\b", "India", p, flags=re.I)
        if p and p.lower() not in [o.lower() for o in out]:
            out.append(p)
    return ", ".join(out)


def in_india(loc, title="", default=None):
    s = f"{loc or ''} {title or ''}"
    if FOREIGN.search(s) and not INDIA.search(s):
        return False
    if INDIA.search(s):
        return True
    if FOREIGN.search(s):
        return False
    return default


# ---------------- WAF / CAPTCHA detection + multi-tier HTTP ----------------
class _SimpleResponse:
    """Minimal requests-like response wrapper for FlareSolverr / Unlocker / Browser outputs."""
    def __init__(self, status_code=200, text="", url="", headers=None, content=None):
        self.status_code = int(status_code)
        self.text = text or ""
        self.content = content if content is not None else self.text.encode("utf-8", errors="replace")
        self.url = url or ""
        self.headers = headers or {}
        self.ok = 200 <= self.status_code < 400

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code} for {self.url}")


_CF_RE = re.compile(r"just a moment\.\.\.|cf-turnstile|challenge-platform|_cf_chl_opt|attention required!\s*\|\s*cloudflare|checking your browser before accessing", re.I)
_AKAMAI_RE = re.compile(r"sec-if-cpt-container|_abck|akamaighost|edgesuite\.net.*access denied", re.I)
_DD_RE = re.compile(r"captcha-delivery\.com|geo\.captcha-delivery\.com|datadome", re.I)
_PX_RE = re.compile(r"px-captcha|perimeterx|press\s*&\s*hold.*human", re.I)
_INCAP_RE = re.compile(r"_incapsula_resource|request unsuccessful\.\s*incapsula|incapsula incident id", re.I)
_RECAP_RE = re.compile(r"g-recaptcha|recaptcha/api\.js|www\.google\.com/recaptcha", re.I)
_HCAP_RE = re.compile(r"h-captcha|hcaptcha\.com/1/api\.js", re.I)
_CHALLENGE_WORDS = re.compile(r"i am not a robot|verify you are human|unusual traffic|security check|bot protection|are you a robot|enable javascript and cookies|access denied|request blocked|forbidden", re.I)


def detect_block(r):
    """Return a short WAF/CAPTCHA tag if response looks blocked/challenged, else None."""
    if r is None:
        return "empty"
    st = getattr(r, "status_code", 0)
    hdrs = {str(k).lower(): str(v).lower() for k, v in (getattr(r, "headers", None) or {}).items()}
    ct = hdrs.get("content-type", "")
    txt = (getattr(r, "text", "") or "")[:12000]
    tlow = txt.lower()

    if st == 200 and ("json" in ct or txt.lstrip().startswith(("{", "["))) and not _DD_RE.search(txt[:800]):
        return None

    if hdrs.get("cf-mitigated") == "challenge" or _CF_RE.search(txt):
        return "cloudflare"
    if _DD_RE.search(hdrs.get("x-datadome", "") + " " + txt) or "datadome" in hdrs.get("server", ""):
        return "datadome"
    if _PX_RE.search(txt):
        return "perimeterx"
    if _INCAP_RE.search(txt) or "incapsula" in hdrs.get("x-cdn", ""):
        return "imperva"
    if _AKAMAI_RE.search(txt) or (st == 403 and "reference #" in tlow and "access denied" in tlow):
        return "akamai"

    short_or_err = st in (403, 429, 503) or len(txt) < 25000
    if short_or_err and _RECAP_RE.search(txt) and _CHALLENGE_WORDS.search(txt):
        return "recaptcha"
    if short_or_err and _HCAP_RE.search(txt) and _CHALLENGE_WORDS.search(txt):
        return "hcaptcha"
    if st == 403:
        return "waf_403"
    if st == 429:
        return "waf_429"
    if st == 503 and (_CHALLENGE_WORDS.search(txt) or len(txt) < 8000):
        return "waf_503"
    if st == 200 and len(txt) < 4000 and _CHALLENGE_WORDS.search(txt) and "job" not in tlow:
        return "js_challenge"
    return None


def _browser_headers(profile, url=None, is_api=False):
    _, ua, ch_ua, ch_plat = profile
    hdr = {
        "User-Agent": ua,
        "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
    }
    if ch_ua:
        hdr["Sec-CH-UA"] = ch_ua
        hdr["Sec-CH-UA-Mobile"] = "?0"
        hdr["Sec-CH-UA-Platform"] = ch_plat
    if is_api:
        hdr["Accept"] = "application/json, text/plain, */*"
        hdr["Sec-Fetch-Dest"] = "empty"
        hdr["Sec-Fetch-Mode"] = "cors"
        hdr["Sec-Fetch-Site"] = "same-origin"
    else:
        hdr["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
        hdr["Upgrade-Insecure-Requests"] = "1"
        hdr["Sec-Fetch-Dest"] = "document"
        hdr["Sec-Fetch-Mode"] = "navigate"
        hdr["Sec-Fetch-Site"] = "none"
        hdr["Sec-Fetch-User"] = "?1"
    return hdr
  def _make_session(profile):
    imp = profile[0]
    if HAS_CFFI:
        try:
            s = cffi_requests.Session(impersonate=imp)
            s._is_cffi = True
            return s
        except Exception:
            try:
                s = cffi_requests.Session(impersonate="chrome")
                s._is_cffi = True
                return s
            except Exception:
                pass
    s = requests.Session()
    s._is_cffi = False
    return s


_tl = threading.local()
_HOST_COOKIES = {}
_COOKIE_LOCK = threading.Lock()
_LAST_BLOCK = threading.local()
_HOST_NEXT_TS = {}
_RATE_LOCK = threading.Lock()


def _get_block_reason():
    return getattr(_LAST_BLOCK, "reason", None)


def _set_block_reason(reason):
    _LAST_BLOCK.reason = reason


def _host_wait(url, min_gap=0.45, max_gap=1.15):
    host = urlparse(url).netloc.lower()
    if not host:
        return
    with _RATE_LOCK:
        now = time.monotonic()
        due = _HOST_NEXT_TS.get(host, 0.0)
        wait = due - now
        _HOST_NEXT_TS[host] = max(now, due) + random.uniform(min_gap, max_gap)
    if wait > 0:
        time.sleep(min(wait, 4.0))


def sess(profile_idx=0, reset=False):
    sessions = getattr(_tl, "sessions", None)
    if sessions is None:
        sessions = {}
        _tl.sessions = sessions
    idx = profile_idx % len(BROWSER_PROFILES)
    if reset or idx not in sessions:
        sessions[idx] = _make_session(BROWSER_PROFILES[idx])
    return sessions[idx]


WD_LOCK = threading.Lock()
WD_BLOCKS = [0]
WD_BLOCK_LIMIT = 10

_BROWSER_LOCK = threading.Lock()
_BROWSER_STATE = {"count": 0, "pw": None, "browser": None, "dead": False}
_BROWSER_TRIED_HOSTS = set()


class Skipped(Exception):
    pass


def _close_browser():
    with _BROWSER_LOCK:
        b, p = _BROWSER_STATE.get("browser"), _BROWSER_STATE.get("pw")
        _BROWSER_STATE["browser"] = None
        _BROWSER_STATE["pw"] = None
        try:
            if b:
                b.close()
        except Exception:
            pass
        try:
            if p:
                p.stop()
        except Exception:
            pass


def _browser_fetch(url):
    """Tier 5 free fallback: Patchright/Playwright headless Chromium to clear JS/Cloudflare challenges."""
    if not ENABLE_BROWSER or _BROWSER_STATE["dead"]:
        return None
    host = urlparse(url).netloc.lower()
    if not host or host in _BROWSER_TRIED_HOSTS:
        return None
    with _BROWSER_LOCK:
        if _BROWSER_STATE["count"] >= BROWSER_MAX_PAGES:
            return None
        _BROWSER_STATE["count"] += 1
        try:
            if _BROWSER_STATE["pw"] is None:
                _BROWSER_STATE["pw"] = _sync_pw().start()
            if _BROWSER_STATE["browser"] is None:
                launch_args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"]
                kw = {"headless": True, "args": launch_args}
                if PROXY_URL:
                    kw["proxy"] = {"server": PROXY_URL}
                _BROWSER_STATE["browser"] = _BROWSER_STATE["pw"].chromium.launch(**kw)
            ctx = _BROWSER_STATE["browser"].new_context(
                user_agent=UA,
                locale="en-IN",
                viewport={"width": 1366, "height": 768},
                extra_http_headers={"Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8"},
            )
            page = ctx.new_page()
            page.set_default_timeout(15000)
            resp = page.goto(url, wait_until="domcontentloaded", timeout=15000)
            for _ in range(6):
                title = ""
                body = ""
                try:
                    title = page.title() or ""
                    body = page.content() or ""
                except Exception:
                    pass
                if not _CF_RE.search(title + " " + body[:3000]) and len(body) > 1500:
                    break
                page.wait_for_timeout(1800)
            html_out = page.content()
            final_url = page.url
            status = resp.status if resp else 200
            cookies = ctx.cookies()
            if cookies:
                with _COOKIE_LOCK:
                    jar = _HOST_COOKIES.setdefault(host, {})
                    for c in cookies:
                        if c.get("name") and c.get("value"):
                            jar[c["name"]] = c["value"]
            ctx.close()
            res = _SimpleResponse(status_code=status, text=html_out, url=final_url, headers={"content-type": "text/html"})
            if detect_block(res):
                _BROWSER_TRIED_HOSTS.add(host)
                return None
            return res
        except Exception as ex:
            print(f"browser fallback failed ({host}): {type(ex).__name__}: {str(ex)[:90]}", flush=True)
            _BROWSER_TRIED_HOSTS.add(host)
            if "Executable doesn't exist" in str(ex) or "BrowserType.launch" in str(ex):
                _BROWSER_STATE["dead"] = True
            return None


def _flaresolverr_fetch(url):
    """Tier 4 optional hook: FlareSolverr /v1 API (only active when FLARESOLVERR_URL secret is set)."""
    if not FLARESOLVERR_URL:
        return None
    try:
        r = requests.post(
            f"{FLARESOLVERR_URL}/v1",
            json={"cmd": "request.get", "url": url, "maxTimeout": 45000},
            timeout=50,
        )
        if not r.ok:
            return None
        sol = (r.json() or {}).get("solution") or {}
        if not sol.get("response"):
            return None
        host = urlparse(url).netloc.lower()
        cookies = sol.get("cookies") or []
        if cookies and host:
            with _COOKIE_LOCK:
                jar = _HOST_COOKIES.setdefault(host, {})
                for c in cookies:
                    if c.get("name") and c.get("value"):
                        jar[c["name"]] = c["value"]
        return _SimpleResponse(status_code=sol.get("status", 200), text=sol["response"], url=sol.get("url", url), headers={"content-type": "text/html"})
    except Exception:
        return None


def _unlocker_fetch(url):
    """Tier 4 optional hook: ZenRows / ScrapingBee / ScraperAPI (inactive unless secrets are set)."""
    if not (UNLOCKER_PROVIDER and UNLOCKER_API_KEY):
        return None
    try:
        if UNLOCKER_PROVIDER == "zenrows":
            api = "https://api.zenrows.com/v1/"
            params = {"apikey": UNLOCKER_API_KEY, "url": url, "js_render": "true", "antibot": "true"}
        elif UNLOCKER_PROVIDER == "scrapingbee":
            api = "https://app.scrapingbee.com/api/v1/"
            params = {"api_key": UNLOCKER_API_KEY, "url": url, "render_js": "true"}
        elif UNLOCKER_PROVIDER == "scraperapi":
            api = "https://api.scraperapi.com/"
            params = {"api_key": UNLOCKER_API_KEY, "url": url, "render": "true"}
        else:
            return None
        r = requests.get(api, params=params, timeout=60)
        return _SimpleResponse(status_code=r.status_code, text=r.text, url=url, headers=dict(r.headers))
    except Exception:
        return None


def _call(method, url, allow_browser=True, **kw):
    slow = "myworkdayjobs.com" in url
    if slow and WD_BLOCKS[0] >= WD_BLOCK_LIMIT:
        _set_block_reason("workday_ip_limited")
        raise Skipped("Workday is rate-limiting this server today, skipped")

    is_api = (method.upper() == "POST") or any(x in url.lower() for x in (
        "/api/", "search.json", "hcmrestapi", "boards-api.", "/postings", "/widgets", "candidatejobsearch", "sitemap", ".xml", ".rss"
    ))
    host = urlparse(url).netloc.lower()
    user_hdrs = dict(kw.pop("headers", None) or {})
    if PROXY_URL and PROXY_ALWAYS:
        kw.setdefault("proxies", {"http": PROXY_URL, "https": PROXY_URL})

    with _COOKIE_LOCK:
        saved_ck = dict(_HOST_COOKIES.get(host) or {})

    last_r = None
    last_block = None
    plans = [(0, 0), (1, 2.5)] if slow else [(0, 0), (1, 2.2), (3, 4.5)]
    for attempt_idx, (prof_idx, base_wait) in enumerate(plans):
        if base_wait:
            time.sleep(base_wait + random.uniform(0.3, 1.4))
        profile = BROWSER_PROFILES[prof_idx % len(BROWSER_PROFILES)]
        hdrs = _browser_headers(profile, url=url, is_api=is_api)
        hdrs.update(user_hdrs)
        s = sess(prof_idx, reset=(attempt_idx > 0))
        req_kw = dict(kw)
        req_kw["headers"] = hdrs
        req_kw.setdefault("timeout", T)
        req_kw.setdefault("allow_redirects", True)
        if saved_ck:
            req_kw["cookies"] = saved_ck
        if attempt_idx >= 1 and PROXY_URL and "proxies" not in req_kw:
            req_kw["proxies"] = {"http": PROXY_URL, "https": PROXY_URL}

        try:
            if slow:
                with WD_LOCK:
                    time.sleep(random.uniform(1.4, 2.6))
                    r = s.request(method, url, **req_kw)
            else:
                _host_wait(url)
                r = s.request(method, url, **req_kw)
        except Exception as ex:
            if attempt_idx == len(plans) - 1:
                raise
            last_block = f"net_{type(ex).__name__}"
            continue

        last_r = r
        blk = detect_block(r)
        if blk is None:
            if slow and r.ok:
                WD_BLOCKS[0] = 0
            return r
        last_block = blk
        if blk not in ("waf_429", "cloudflare", "akamai", "datadome", "perimeterx", "imperva", "waf_403", "waf_503", "js_challenge", "recaptcha", "hcaptcha"):
            break

    if method.upper() == "GET" and not is_api and last_block in ("cloudflare", "akamai", "datadome", "perimeterx", "imperva", "waf_403", "waf_503", "js_challenge", "recaptcha", "hcaptcha"):
        if FLARESOLVERR_URL:
            fr = _flaresolverr_fetch(url)
            if fr and not detect_block(fr):
                return fr
        if UNLOCKER_PROVIDER and UNLOCKER_API_KEY:
            ur = _unlocker_fetch(url)
            if ur and not detect_block(ur):
                return ur
        if allow_browser and ENABLE_BROWSER:
            br = _browser_fetch(url)
            if br:
                return br

    if last_block:
        _set_block_reason(last_block)
    if slow and last_r is not None and last_r.status_code in (429, 403):
        WD_BLOCKS[0] += 1
    return last_r


def get(url, **kw):
    return _call("GET", url, **kw)


def post(url, **kw):
    kw.setdefault("headers", {"Accept": "application/json", "Content-Type": "application/json"})
    return _call("POST", url, allow_browser=False, **kw)


def _safe_json(r):
    if r is None or not getattr(r, "ok", False):
        return None
    txt = (getattr(r, "text", "") or "").lstrip()
    if not txt or txt[0] not in ("{", "["):
        return None
    try:
        return r.json()
    except Exception:
        return None


def clean(s):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s.replace("<![CDATA[", "").replace("]]>", "")).strip()
      # ---------------- discovery ----------------
_BAD_EF_HOSTS = ("qa-sandbox", "-sandbox", "-dev.", "-staging.", "sandbox.eightfold")
_BAD_GH_TOKENS = {"embed", "stage", "static", "assets", "api", "careers", "jobs", "js", "css", "v1", "cdn", "www", "test"}


def identify(blob, url):
    """Return a platform config dict from page text + url, or None."""
    m = re.search(r"https?://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)", blob)
    if m and m.group(3).lower() not in ("wday", "login", "en-us", "static", "assets"):
        return {"platform": "workday", "tenant": m.group(1), "wd": m.group(2), "site": m.group(3)}
    m = re.search(r"https?://([\w.-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[a-z]{2}(?:-[A-Z]{2})?/sites/([\w-]+)", blob)
    if m:
        return {"platform": "oracle", "host": m.group(1), "site": m.group(2)}
    m = re.search(r"https?://([\w-]+\.darwinbox\.(?:in|com))(?:/ms/candidate(?:v2)?/([a-f0-9]{10,}))?", blob, re.I)
    if m and not m.group(1).lower().startswith(("www.", "blog.", "help.", "docs.", "support.")):
        cfg = {"platform": "darwinbox", "host": m.group(1).lower()}
        if m.group(2):
            cfg["hash"] = m.group(2)
        return cfg
    m = re.search(r"app\.pyjamahr\.com/careers\?[^\"'\s>]*company_uuid=([A-Za-z0-9-]+)", blob, re.I)
    if m:
        cm = re.search(r"company=([A-Za-z0-9_-]+)", blob, re.I)
        return {"platform": "pyjamahr", "uuid": m.group(1), "company": cm.group(1) if cm else ""}
    m = re.search(r"https?://([\w-]+\.peoplestrong\.com)", blob, re.I)
    if m and not m.group(1).lower().startswith(("www.", "cdn.", "static.", "help.")):
        return {"platform": "peoplestrong", "host": m.group(1).lower()}
    if re.search(r"jibeapply\.com|jibecdn\.com", blob, re.I):
        p = urlparse(url)
        return {"platform": "jibe", "origin": f"{p.scheme}://{p.netloc}"}
    m = re.search(r"(?:careers|jobs|api)\.smartrecruiters\.com/(?:v1/companies/)?([A-Za-z0-9_-]{2,})", blob)
    if m and m.group(1).lower() not in ("static", "assets", "api", "careers", "jobs", "js", "css", "v1"):
        return {"platform": "smartrecruiters", "company": m.group(1)}
    m = re.search(r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]{3,})", blob)
    if m and m.group(1).lower() not in _BAD_GH_TOKENS:
        return {"platform": "greenhouse", "token": m.group(1)}
    m = re.search(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.-]{2,})", blob)
    if m and m.group(1).lower() not in ("static", "api", "embed", "js"):
        return {"platform": "ashby", "board": m.group(1)}
    m = re.search(r"apply\.workable\.com/(?:j/)?([A-Za-z0-9_-]{2,})", blob)
    if m and m.group(1).lower() not in ("j", "api", "widgets", "assets"):
        return {"platform": "workable", "account": m.group(1)}
    m = re.search(r"([a-z0-9-]+)\.recruitee\.com", blob, re.I)
    if m and m.group(1).lower() not in ("www", "api", "cdn", "app", "docs", "help"):
        return {"platform": "recruitee", "host": m.group(1).lower() + ".recruitee.com"}
    m = re.search(r"([a-z0-9-]+)\.bamboohr\.com/(?:careers|jobs)", blob, re.I)
    if m and m.group(1).lower() not in ("www", "api", "cdn", "app", "help"):
        return {"platform": "bamboohr", "host": m.group(1).lower() + ".bamboohr.com"}
    m = re.search(r"https?://([a-z0-9-]+\.zohorecruit\.(?:in|com|eu|com\.au))", blob, re.I)
    if m and not m.group(1).lower().startswith(("www.", "help.", "docs.", "cdn.")):
        return {"platform": "zohorecruit", "host": m.group(1).lower()}
    for m in re.finditer(r"([a-z0-9-]+)\.keka\.com", blob, re.I):
        if m.group(1).lower() not in ("www", "cdn", "app", "help", "stkekastaticdev"):
            return {"platform": "keka", "host": m.group(1).lower() + ".keka.com"}
    m = re.search(r"([a-z0-9-]+)\.ripplehire\.com", blob, re.I)
    if m and m.group(1).lower() not in ("www", "cdn", "static"):
        return {"platform": "ripplehire", "host": m.group(1).lower() + ".ripplehire.com"}
    m = re.search(r"jobs\.lever\.co/([A-Za-z0-9_-]{2,})", blob)
    if m and m.group(1).lower() not in ("static", "api", "js", "css"):
        return {"platform": "lever", "name": m.group(1)}
    for m in re.finditer(r"https?://([\w-]+\.eightfold\.ai)", blob, re.I):
        ehost = m.group(1).lower()
        if any(bad in ehost for bad in _BAD_EF_HOSTS):
            continue
        d = re.search(r"domain[\"']?\s*[:=]\s*[\"']([\w.-]+\.[a-z]{2,})", blob)
        return {"platform": "eightfold", "host": ehost, "domain": d.group(1) if d else ""}
    if re.search(r"phenompeople|phApp\.|ph-page|\"phenom", blob, re.I):
        p = urlparse(url)
        lp = re.match(r"^/([a-z]{2,8}/[a-z]{2})(/|$)", p.path)
        return {"platform": "phenom", "origin": f"{p.scheme}://{p.netloc}", "prefix": "/" + lp.group(1) if lp else ""}
    m = re.search(r"(https?://[\w.-]+/[\w-]+)/(?:JobDetail|SearchJobs)\b", blob)
    if m and "avature" not in m.group(1):
        return {"platform": "avature", "base": m.group(1)}
    if re.search(r"rmkcdn\.successfactors\.|jobs2web\.com|/services/rss/job|performancemanager\d*\.successfactors\.|career\d*\.successfactors\.|class=\"data-row|j2w", blob, re.I) \
            or re.search(r"/job/[^/\"']+/\d{8,}/", blob):
        p = urlparse(url)
        if not re.search(r"health-card|training-academy|privacy|cookie", p.path, re.I):
            return {"platform": "successfactors", "origin": f"{p.scheme}://{p.netloc}"}
    return None


LINK_HINT = re.compile(r"job|career|opening|vacanc|search|position|opportunit|apply|join|hiring", re.I)
BAD_LINK = re.compile(r"\.(pdf|jpg|jpeg|png|svg|webp|zip|docx?)$|linkedin\.com|facebook\.|twitter\.|x\.com/|instagram\.|youtube\.|health-card|training-academy|diversity-equity|privacy|cookie|terms|investor|newsroom|blog", re.I)


def discover(name, url):
    direct_cfg = identify(url, url)
    if direct_cfg and direct_cfg.get("platform") not in ("sitemap",):
        direct_cfg["found_on"] = url
        return direct_cfg, None

    seen, queue, tried = set(), [url], 0
    was_blocked = False
    while queue and tried < 7:
        u = queue.pop(0)
        if u in seen:
            continue
        seen.add(u)
        tried += 1
        try:
            r = get(u)
        except Exception:
            continue
        if r is None:
            continue
        blk = detect_block(r)
        if blk:
            was_blocked = True
            _set_block_reason(blk)
            continue
        if r.status_code >= 400:
            continue
        blob = r.text[:800000] + " " + r.url
        iframes = re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', r.text, re.I)
        scripts = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', r.text, re.I)
        if iframes or scripts:
            blob += " " + " ".join(iframes[:20] + scripts[:30])
        cfg = identify(blob, r.url)
        if cfg:
            cfg["found_on"] = r.url
            return cfg, r
        if tried == 1:
            links = []
            for href, text in re.findall(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', r.text, re.S | re.I):
                full = urljoin(r.url, html.unescape(href))
                if full.startswith("http") and (LINK_HINT.search(href) or LINK_HINT.search(clean(text))):
                    if not BAD_LINK.search(full):
                        links.append(full)
            for ifr in iframes[:5]:
                full = urljoin(r.url, html.unescape(ifr))
                if full.startswith("http") and not BAD_LINK.search(full):
                    links.append(full)
            links.sort(key=lambda x: (urlparse(x).netloc == urlparse(r.url).netloc, not re.search(r"search|jobs?|openings?|apply", x, re.I)))
            for l in links[:12]:
                if l not in seen:
                    queue.append(l)

    cfg = probe_boards(name)
    if cfg:
        return cfg, None
    out = {"platform": "sitemap", "origin": "{0.scheme}://{0.netloc}".format(urlparse(url)), "probed": True}
    if was_blocked:
        out["_blocked_discover"] = True
    return out, None


def slugs(name):
    base = re.sub(r"\(.*?\)", " ", name).lower().replace("&", " and ")
    words = re.findall(r"[a-z0-9]+", base)
    drop = {"india", "bank", "group", "limited", "ltd", "the", "and", "inc", "technologies", "services", "holdings", "corp"}
    core = [w for w in words if w not in drop] or words
    out = []
    for s in ("".join(words), "".join(core), "-".join(core), core[0] if core else ""):
        if s and len(s) >= 3 and s not in out:
            out.append(s)
    return out[:4]


def probe_boards(name):
    """Ask public zero-CAPTCHA job-board APIs by company slug. Accepts only boards with jobs in India."""
    for s in slugs(name):
        tests = [
            ("greenhouse", f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs",
             lambda j: isinstance(j, dict) and any(INDIA.search((x.get("location") or {}).get("name") or "") for x in j.get("jobs") or []), {"token": s}),
            ("lever", f"https://api.lever.co/v0/postings/{s}?mode=json",
             lambda j: isinstance(j, list) and any(isinstance(x, dict) and INDIA.search(str((x.get("categories") or {}).get("location") or "")) for x in j), {"name": s}),
            ("smartrecruiters", f"https://api.smartrecruiters.com/v1/companies/{s}/postings?limit=1&country=in",
             lambda j: isinstance(j, dict) and j.get("totalFound"), {"company": s}),
            ("ashby", f"https://api.ashbyhq.com/posting-api/job-board/{s}",
             lambda j: isinstance(j, dict) and any(INDIA.search(str(x.get("location") or "")) for x in j.get("jobs") or []), {"board": s}),
            ("recruitee", f"https://{s}.recruitee.com/api/offers",
             lambda j: isinstance(j, dict) and any(INDIA.search(str(x.get("location") or "") + " " + str(x.get("country") or "")) for x in j.get("offers") or []), {"host": f"{s}.recruitee.com"}),
        ]
        for plat, u, ok, cfg in tests:
            try:
                r = get(u, allow_browser=False)
                data = _safe_json(r)
                if data is not None and ok(data):
                    return {"platform": plat, "found_on": u, **cfg}
            except Exception:
                pass
    return None


# ---------------- adapters: each returns list of dicts {id,title,location,url,posted} ----------------
def a_workday(c):
    base = f"https://{c['tenant']}.{c['wd']}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{c['tenant']}/{c['site']}/jobs"
    home = f"{base}/en-US/{c['site']}"
    try:
        get(home, allow_browser=False)
    except Exception:
        pass
    hdr = {"Accept": "application/json", "Content-Type": "application/json", "Origin": base, "Referer": home}
    facets = {}
    r = post(api, json={"limit": 1, "offset": 0, "searchText": "", "appliedFacets": {}}, headers=hdr)
    if r is None:
        raise RuntimeError("Workday empty response")
    blk = detect_block(r)
    if blk:
        _set_block_reason(blk)
        raise RuntimeError(f"BLOCKED:{blk}")
    j0 = _safe_json(r)
    if not isinstance(j0, dict):
        raise RuntimeError(f"Workday HTTP {r.status_code} non-JSON")

    def walk(node, param=None):
        if isinstance(node, list):
            for x in node:
                walk(x, param)
        elif isinstance(node, dict):
            param = node.get("facetParameter", param)
            if (node.get("descriptor") or "").strip().lower() == "india" and param and node.get("id"):
                facets.setdefault(param, []).append(node["id"])
            for v in node.values():
                if isinstance(v, (list, dict)):
                    walk(v, param)

    walk(j0.get("facets"))
    india_facet = {k: v for k, v in facets.items() if "country" in k.lower() or "location" in k.lower()} or facets
    out, ids = [], set()
    search_terms = TERMS[:6] if india_facet else ["finance India", "accounting India", "audit India", "tax India"]
    for term in search_terms:
        for off in range(0, 60, 20):
            body = {"limit": 20, "offset": off, "searchText": term, "appliedFacets": india_facet}
            rj = post(api, json=body, headers=hdr)
            j = _safe_json(rj)
            if not isinstance(j, dict):
                break
            posts = j.get("jobPostings", [])
            for p in posts:
                path = p.get("externalPath", "")
                if not path or path in ids:
                    continue
                ids.add(path)
                out.append({"id": path, "title": p.get("title"), "location": p.get("locationsText"),
                            "url": f"{base}/en-US/{c['site']}{path}", "posted": p.get("postedOn"),
                            "_detail": f"{base}/wday/cxs/{c['tenant']}/{c['site']}{path}",
                            "_india_facet": bool(india_facet)})
            if len(posts) < 20:
                break
    n = 0
    for j in out:
        if j["_india_facet"]:
            j["location"] = (j["location"] or "") + " (India)"
        elif category(j["title"]) and not INDIA.search(j["location"] or "") and n < 25:
            n += 1
            try:
                rd = get(j["_detail"], headers={"Accept": "application/json", "Referer": home}, allow_browser=False)
                dj = _safe_json(rd) or {}
                d = dj.get("jobPostingInfo", {}) if isinstance(dj, dict) else {}
                j["location"] = " | ".join([d.get("location") or ""] + (d.get("additionalLocations") or []) + [str((d.get("country") or {}).get("descriptor", ""))])
            except Exception:
                pass
    return out


def a_oracle(c):
    out, ids = [], set()
    loc = c.get("loc", "location=India,")
    hdr = {"Accept": "application/json", "Referer": f"https://{c['host']}/hcmUI/CandidateExperience/en/sites/{c['site']}/"}
    blocked = None
    for term in TERMS:
        for off in range(0, 200, 25):
            api = (f"https://{c['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
                   f"&expand=requisitionList.secondaryLocations&finder=findReqs;siteNumber={c['site']},"
                   f"keyword={quote(term)},{loc}limit=25,offset={off},sortBy=POSTING_DATES_DESC")
            r = get(api, headers=hdr, allow_browser=False)
            if r is None:
                break
            blk = detect_block(r)
            if blk:
                blocked = blk
                _set_block_reason(blk)
                break
            data = _safe_json(r)
            if not isinstance(data, dict):
                break
            it = (data.get("items") or [{}])[0]
            rl = it.get("requisitionList", []) or []
            for p in rl:
                pid = p.get("Id")
                if not pid or pid in ids:
                    continue
                ids.add(pid)
                out.append({"id": pid, "title": p.get("Title"), "location": (p.get("PrimaryLocation") or "") + (" India" if loc else ""),
                            "url": f"https://{c['host']}/hcmUI/CandidateExperience/en/sites/{c['site']}/job/{pid}",
                            "posted": p.get("PostedDate")})
            if len(rl) < 25:
                break
        if blocked:
            break
    if not out and blocked:
        raise RuntimeError(f"BLOCKED:{blocked}")
    if not out and loc and not c.get("loc_tried"):
        return a_oracle(dict(c, loc="", loc_tried=True))
    return out
  def a_smartrecruiters(c):
    out, ids = [], set()
    for term in TERMS:
        api = f"https://api.smartrecruiters.com/v1/companies/{c['company']}/postings?country=in&q={quote(term)}&limit=100"
        data = _safe_json(get(api, allow_browser=False)) or {}
        for p in data.get("content", []) or []:
            if p.get("id") in ids:
                continue
            ids.add(p.get("id"))
            loc = p.get("location") or {}
            out.append({"id": p.get("id"), "title": p.get("name"), "location": f"{loc.get('city', '')}, India",
                        "url": f"https://jobs.smartrecruiters.com/{c['company']}/{p.get('id')}", "posted": p.get("releasedDate")})
    return out


def a_greenhouse(c):
    data = _safe_json(get(f"https://boards-api.greenhouse.io/v1/boards/{c['token']}/jobs", allow_browser=False)) or {}
    return [{"id": p.get("id"), "title": p.get("title"), "location": (p.get("location") or {}).get("name"),
             "url": p.get("absolute_url"), "posted": p.get("updated_at")} for p in (data.get("jobs") or []) if isinstance(p, dict)]


def a_lever(c):
    j = _safe_json(get(f"https://api.lever.co/v0/postings/{c['name']}?mode=json", allow_browser=False))
    if not isinstance(j, list):
        return []
    return [{"id": p.get("id"), "title": p.get("text"), "location": (p.get("categories") or {}).get("location"),
             "url": p.get("hostedUrl"), "posted": p.get("createdAt")} for p in j if isinstance(p, dict)]


def a_ashby(c):
    """Ashby public zero-CAPTCHA JSON API."""
    j = _safe_json(get(f"https://api.ashbyhq.com/posting-api/job-board/{c['board']}?includeCompensation=true", allow_browser=False))
    if not isinstance(j, dict):
        return []
    out = []
    for p in j.get("jobs") or []:
        if not isinstance(p, dict):
            continue
        sec = ", ".join(x.get("location", "") for x in (p.get("secondaryLocations") or []) if isinstance(x, dict))
        loc = " | ".join(filter(None, [str(p.get("location") or ""), sec]))
        out.append({"id": p.get("id"), "title": p.get("title"), "location": loc,
                    "url": p.get("jobUrl") or f"https://jobs.ashbyhq.com/{c['board']}/{p.get('id')}",
                    "posted": p.get("publishedAt")})
    return out


def a_workable(c):
    """Workable public job board JSON API."""
    acct = c["account"]
    out, ids = [], set()
    r = post(f"https://apply.workable.com/api/v3/accounts/{acct}/jobs",
             json={"query": "", "location": [], "department": [], "worktype": [], "remote": []})
    j = _safe_json(r)
    if isinstance(j, dict) and j.get("results"):
        for p in j.get("results"):
            sc = p.get("shortcode") or p.get("id")
            if not sc or sc in ids:
                continue
            ids.add(sc)
            loc = p.get("location") or {}
            ltxt = ", ".join(filter(None, [loc.get("city", ""), loc.get("region", ""), loc.get("country", "")])) if isinstance(loc, dict) else str(loc)
            out.append({"id": sc, "title": p.get("title"), "location": ltxt,
                        "url": f"https://apply.workable.com/{acct}/j/{sc}/", "posted": p.get("published")})
        return out
    j2 = _safe_json(get(f"https://apply.workable.com/api/v1/widget/accounts/{acct}", allow_browser=False)) or {}
    for p in (j2.get("jobs") or []):
        sc = p.get("shortcode")
        if not sc or sc in ids:
            continue
        ids.add(sc)
        out.append({"id": sc, "title": p.get("title"),
                    "location": ", ".join(filter(None, [p.get("city"), p.get("state"), p.get("country")])),
                    "url": p.get("url") or f"https://apply.workable.com/{acct}/j/{sc}/", "posted": p.get("published_on")})
    return out


def a_recruitee(c):
    j = _safe_json(get(f"https://{c['host']}/api/offers", allow_browser=False)) or {}
    out = []
    for p in j.get("offers") or []:
        if not isinstance(p, dict):
            continue
        loc = ", ".join(filter(None, [p.get("city"), p.get("state"), p.get("country")])) or p.get("location")
        out.append({"id": p.get("id"), "title": p.get("title"), "location": loc,
                    "url": p.get("careers_url"), "posted": p.get("published_at")})
    return out


def a_bamboohr(c):
    j = _safe_json(get(f"https://{c['host']}/careers/list", headers={"Accept": "application/json"}, allow_browser=False)) or {}
    out = []
    for p in j.get("result") or []:
        loc = p.get("location") or {}
        ltxt = ", ".join(filter(None, [loc.get("city"), loc.get("state")])) if isinstance(loc, dict) else str(loc)
        out.append({"id": p.get("id"), "title": p.get("jobOpeningName"), "location": ltxt,
                    "url": f"https://{c['host']}/careers/{p.get('id')}", "posted": None})
    return out


def a_darwinbox(c):
    """Darwinbox public career portal (India startups/enterprises like PhysicsWallah)."""
    host = c["host"]
    chash = c.get("hash") or ""
    out, ids = [], set()
    urls = []
    if chash:
        urls += [
            f"https://{host}/ms/candidateapi/job/list?page=1&limit=100&company={chash}",
            f"https://{host}/ms/candidatev2/{chash}/careers/alljobs",
        ]
    urls += [f"https://{host}/ms/candidateapi/job/list?page=1&limit=100"]
    for u in urls:
        try:
            r = get(u, headers={"Accept": "application/json"}, allow_browser=False)
            j = _safe_json(r)
            if isinstance(j, dict):
                rows = j.get("message") or j.get("data") or j.get("jobs") or []
                if isinstance(rows, dict):
                    rows = rows.get("jobs") or rows.get("data") or []
                for p in rows if isinstance(rows, list) else []:
                    if not isinstance(p, dict):
                        continue
                    jid = p.get("id") or p.get("job_id") or p.get("req_id")
                    title = p.get("title") or p.get("job_title")
                    if not jid or not title or jid in ids:
                        continue
                    ids.add(jid)
                    loc = p.get("location") or p.get("locations") or p.get("city") or "India"
                    if isinstance(loc, list):
                        loc = ", ".join(str(x) for x in loc)
                    jurl = f"https://{host}/ms/candidatev2/{chash}/careers/jobDetails/{jid}" if chash else f"https://{host}/ms/candidate/careers/jobDetails/{jid}"
                    out.append({"id": jid, "title": title, "location": str(loc), "url": jurl, "posted": p.get("posted_date") or p.get("created_on")})
                if out:
                    return out
        except Exception:
            continue
    page_url = f"https://{host}/ms/candidatev2/{chash}/careers/alljobs" if chash else f"https://{host}/ms/candidate/careers/home"
    r = get(page_url)
    if r and r.ok:
        out = _jsonld_jobs_all(r.text)
        if not out:
            for href, text in re.findall(r'<a[^>]+href=["\']([^"\']*jobDetails/([^"\'/?#]+)[^"\']*)["\'][^>]*>(.*?)</a>', r.text, re.S | re.I):
                t = clean(text)
                if t and href not in ids:
                    ids.add(href)
                    out.append({"id": href, "title": t, "location": "India", "url": urljoin(page_url, href), "posted": None})
    return out


def a_zohorecruit(c):
    """Zoho Recruit public RSS/HTML portal."""
    host = c["host"]
    out, ids = [], set()
    r = get(f"https://{host}/jobs/Careers/rss", allow_browser=False)
    if r and r.ok and "<item" in r.text:
        for it in re.findall(r"<item>(.*?)</item>", r.text, re.S):
            title = clean((re.search(r"<title>(.*?)</title>", it, re.S) or [None, ""])[1])
            link = clean((re.search(r"<link>(.*?)</link>", it, re.S) or [None, ""])[1])
            desc = clean((re.search(r"<description>(.*?)</description>", it, re.S) or [None, ""])[1])
            if not link or link in ids:
                continue
            ids.add(link)
            out.append({"id": link, "title": title, "location": desc[:100] or "India", "url": link,
                        "posted": clean((re.search(r"<pubDate>(.*?)</pubDate>", it, re.S) or [None, ""])[1])})
        return out
    rp = get(f"https://{host}/jobs/Careers")
    if rp and rp.ok:
        return _jsonld_jobs_all(rp.text)
    return []


def a_pyjamahr(c):
    """PyjamaHR public job board (e.g. Smallcase)."""
    uuid = c.get("uuid") or ""
    comp = c.get("company") or ""
    out = []
    if uuid:
        for api in (f"https://app.pyjamahr.com/api/v1/careers/jobs/{uuid}/",
                    f"https://api.pyjamahr.com/careers/v1/jobs/?company_uuid={uuid}"):
            j = _safe_json(get(api, allow_browser=False))
            rows = (j.get("results") or j.get("jobs") or j.get("data")) if isinstance(j, dict) else (j if isinstance(j, list) else [])
            if isinstance(rows, list) and rows:
                for p in rows:
                    if not isinstance(p, dict):
                        continue
                    jid = p.get("id") or p.get("job_id")
                    out.append({"id": jid, "title": p.get("title") or p.get("name"),
                                "location": p.get("location") or p.get("city") or "India",
                                "url": p.get("apply_url") or f"https://app.pyjamahr.com/careers?company={comp}&company_uuid={uuid}",
                                "posted": p.get("created_at")})
                if out:
                    return out
    page_url = f"https://app.pyjamahr.com/careers?company={comp}&company_uuid={uuid}"
    r = get(page_url)
    if r and r.ok:
        out = _jsonld_jobs_all(r.text)
    return out


def a_peoplestrong(c):
    """PeopleStrong career portals (e.g. Bajaj Finance): try sitemap, JSON-LD, and HTML job links."""
    host = c["host"]
    origin = f"https://{host}"
    out = a_sitemap({"origin": origin})
    if out:
        return out
    r = get(origin)
    if r and r.ok:
        out = _jsonld_jobs_all(r.text)
        if not out:
            seen = set()
            for href, text in re.findall(r'<a[^>]+href=["\']([^"\']*(?:job|position|opening)[^"\']*)["\'][^>]*>(.*?)</a>', r.text, re.S | re.I):
                t = clean(text)
                if len(t) > 5 and href not in seen:
                    seen.add(href)
                    out.append({"id": href, "title": t, "location": "India", "url": urljoin(origin, href), "posted": None})
    return out


def a_keka(c):
    """Keka career portals: the portal's own public job widget feed."""
    host = c["host"]
    r = get(f"https://{host}/careers")
    if r is None or not r.ok:
        return []
    m = re.search(r"/ats/documents/([0-9a-f-]{36})/careerportal", r.text) or re.search(r"embedjobs/js/([0-9a-f-]{36})", r.text)
    if not m:
        return []
    jobs = _safe_json(get(f"https://{host}/careers/api/embedjobs/default/active/{m.group(1)}", allow_browser=False)) or []
    out = []
    for p in jobs if isinstance(jobs, list) else []:
        locs = p.get("jobLocations") or p.get("locations") or []
        loc = ", ".join(filter(None, ((x.get("city") or x.get("name") or "") if isinstance(x, dict) else str(x) for x in locs))) \
            or p.get("location") or p.get("city") or "India"
        out.append({"id": p.get("id"), "title": p.get("title"), "location": loc,
                    "url": f"https://{host}/careers/jobdetails/{p.get('id')}", "posted": p.get("publishedOn") or p.get("createdOn")})
    return out


def a_ripplehire(c):
    """RippleHire career sites (HDFC Bank, Axis Bank, Tata Steel ...): the page's own job search call."""
    host = c["host"]
    page = None
    for start in ("/candidate/careers", "/candidate/", "/ripplehire/careers"):
        r = get(f"https://{host}{start}")
        if r is None:
            continue
        m = re.search(r'id="token"\s+value="([^"]+)"', r.text) or re.search(r"token=(\w+)", r.url)
        if r.ok and m:
            page = m.group(1)
            break
    if not page:
        return []
    out = []
    for n in range(12):
        prm = {"page": n, "search": "*:*", "token": page, "source": "CAREERSITE", "pagesize": 100}
        rj = post(f"https://{host}/candidate/candidatejobsearch", data={"careerSiteUrlParams": json.dumps(prm), "lang": "en"},
                  headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"})
        j = _safe_json(rj) or {}
        jobs = j.get("jobVoList") or []
        for p in jobs:
            seq = p.get("jobSeq") or p.get("jobId")
            out.append({"id": seq, "title": p.get("jobTitle"), "location": p.get("locations") or p.get("jobLocation") or "India",
                        "url": f"https://{host}/candidate/?token={page}&source=CAREERSITE#detail/job/{seq}",
                        "posted": p.get("jobPostingDate") or p.get("careerSiteDate")})
        if len(jobs) < 100 or len(out) >= (j.get("totalJobCount") or 0):
            break
    return out


def a_eightfold(c):
    """Eightfold career sites. Older sites answer /api/apply/v2/jobs, newer ones /api/pcsx/search."""
    out, ids = [], set()
    dom = c.get("domain") or c.get("company_domain") or ""

    def add(p):
        pid = p.get("id") or p.get("positionId")
        if not pid or pid in ids:
            return
        ids.add(pid)
        loc = p.get("location") or ", ".join(p.get("locations") or []) or (p.get("standardizedLocations") and ", ".join(p["standardizedLocations"])) or ""
        url = p.get("canonicalPositionUrl") or p.get("positionUrl") or f"/careers/job/{pid}"
        if url.startswith("/"):
            url = f"https://{c['host']}{url}"
        out.append({"id": pid, "title": p.get("name") or p.get("title"), "location": loc, "url": url,
                    "posted": p.get("t_create") or p.get("postedTs")})

    for term in TERMS:
        got = False
        for api in (f"https://{c['host']}/api/apply/v2/jobs?domain={dom}&query={quote(term)}&location=India&start=0&num=50",
                    f"https://{c['host']}/api/pcsx/search?domain={dom}&query={quote(term)}&location=India&start=0"):
            try:
                r = get(api, allow_browser=False)
                j = _safe_json(r)
                if not isinstance(j, dict):
                    continue
                ps = j.get("positions") or (j.get("data") or {}).get("positions") or []
                for p in ps:
                    add(p)
                got = True
                break
            except Exception:
                continue
        if not got and term == TERMS[0]:
            break
    return out
def a_jibe(c):
    """Jibe (iCIMS) career sites: <origin>/api/jobs returns JSON."""
    origin = re.sub(r":443$", "", c["origin"].rstrip("/"))
    hdr = {"Accept": "application/json", "Referer": f"{origin}/jobs"}
    out, ids = [], set()
    queries = [
        f"{origin}/api/jobs?location=India&page={{p}}&limit=100&sortBy=posted_date&descending=true",
        f"{origin}/api/jobs?country=IN&page={{p}}&limit=100&sortBy=posted_date&descending=true",
        f"{origin}/api/jobs?keywords=finance&page={{p}}&limit=100&sortBy=posted_date&descending=true",
    ]
    for tmpl in queries:
        for page in range(1, 6):
            r = get(tmpl.format(p=page), headers=hdr, allow_browser=False)
            data = _safe_json(r)
            if not isinstance(data, dict):
                break
            js = data.get("jobs") or []
            for x in js:
                d = x.get("data") or x
                jid = d.get("req_id") or d.get("slug") or d.get("id")
                if not jid or jid in ids:
                    continue
                ids.add(jid)
                loc = d.get("full_location") or d.get("location_name") or ", ".join(v for v in (d.get("city"), d.get("state"), d.get("country")) if v)
                url = d.get("apply_url") or f"{origin}/jobs/{d.get('slug') or jid}"
                out.append({"id": jid, "title": d.get("title"), "location": loc, "url": url, "posted": (d.get("posted_date") or "")[:10] or None})
            if len(js) < 100:
                break
        if out:
            break
    return out


def a_phenom(c):
    """Phenom People: try /widgets JSON API filtered to India FIRST (fixes global-only page 1!)."""
    origin = c["origin"].rstrip("/")
    prefix = c.get("prefix") or ""
    out, ids = [], set()

    def _add(p):
        jid = p.get("jobId") or p.get("reqId")
        if not jid or jid in ids:
            return
        ids.add(jid)
        loc = p.get("location") or p.get("cityStateCountry") or p.get("country") or ""
        out.append({"id": jid, "title": p.get("title"), "location": loc,
                    "url": p.get("applyUrl") or f"{origin}{prefix}/job/{jid}", "posted": p.get("postedDate")})

    widget_hdr = {"Accept": "application/json", "Content-Type": "application/json", "Origin": origin, "Referer": f"{origin}{prefix}/search-results"}
    for term in TERMS[:6]:
        payload = {
            "lang": "en_global",
            "deviceType": "desktop",
            "country": "global",
            "pageName": "search-results",
            "ddoKey": "refineSearch",
            "sortBy": "",
            "subsearch": "",
            "from": 0,
            "jobs": True,
            "counts": True,
            "all_fields": ["country", "city", "category"],
            "size": 50,
            "clearAll": False,
            "jdsource": "facets",
            "isSliderEnable": False,
            "keywords": term,
            "global": True,
            "selected_fields": {"country": ["India"]},
        }
        rj = post(f"{origin}/widgets", json=payload, headers=widget_hdr)
        data = _safe_json(rj)
        if isinstance(data, dict):
            jobs = ((data.get("refineSearch") or {}).get("data") or {}).get("jobs") or []
            for p in jobs:
                _add(p)
        if not out and term == TERMS[0]:
            payload["selected_fields"] = {}
            payload["keywords"] = "finance India"
            data2 = _safe_json(post(f"{origin}/widgets", json=payload, headers=widget_hdr))
            if isinstance(data2, dict):
                for p in ((data2.get("refineSearch") or {}).get("data") or {}).get("jobs") or []:
                    _add(p)
            if not out:
                break

    if out:
        return out

    prefixes = [prefix] if prefix else [""]
    if "/global/en" not in prefixes:
        prefixes.append("/global/en")
    for pfx in prefixes:
        for term in TERMS[:5]:
            u = f"{origin}{pfx}/search-results?keywords={quote(term)}&location=India"
            r = get(u)
            if r is None or not r.ok:
                continue
            t = r.text
            jobs = []
            i = t.find('"eagerLoadRefineSearch"')
            if i >= 0:
                try:
                    obj, _ = json.JSONDecoder().raw_decode(t[t.index("{", i):])
                    jobs = (obj.get("data") or {}).get("jobs", []) or []
                except Exception:
                    jobs = []
            if not jobs:
                for blk in re.findall(r'\{[^{}]*"jobId"\s*:\s*"[^"]+"[^{}]*\}', t):
                    try:
                        jobs.append(json.loads(blk))
                    except Exception:
                        pass
            for p in jobs:
                _add(p)
        if out:
            break
    return out


def a_avature(c):
    out, ids = [], set()
    for term in TERMS[:6]:
        r = get(f"{c['base']}/SearchJobs?keyword={quote(term)}&jobRecordsPerPage=50")
        if r is None or not r.ok:
            continue
        t = r.text
        for href, text in re.findall(r'<a[^>]+href=["\']([^"\']*/JobDetail/[^"\']+)["\'][^>]*>(.*?)</a>', t, re.S | re.I):
            title = clean(text)
            if not title or href in ids:
                continue
            ids.add(href)
            i = t.find(href)
            near = clean(t[i:i + 1500])
            out.append({"id": href, "title": title, "location": near[:300], "url": urljoin(c["base"] + "/", href), "posted": None})
    return out


def a_successfactors(c):
    out, ids = [], set()
    for term in TERMS:
        for start in range(0, 100, 25):
            r = get(f"{c['origin']}/search/?q={quote(term)}&locationsearch=India&startrow={start}")
            if r is None or not r.ok:
                break
            t = r.text
            rows = re.findall(r'<tr class="data-row[^"]*">(.*?)</tr>', t, re.S)
            for row in rows:
                a = re.search(r'href="(/job/[^"]+)"[^>]*>(.*?)</a>', row, re.S)
                if not a or a.group(1) in ids:
                    continue
                ids.add(a.group(1))
                loc_vals = [clean(x) for x in re.findall(r'class="[^"]*(?:jobLocation|jobFacility)[^"]*"[^>]*>(.*?)</span>', row, re.S)]
                loc_str = next((x for x in loc_vals if x), "")
                if not loc_str:
                    m_url = re.search(r'/job/([^/]+)/', a.group(1))
                    loc_str = m_url.group(1).replace("-", " ") if m_url else "India"
                date = re.search(r'class="[^"]*jobDate[^"]*"[^>]*>(.*?)</span>', row, re.S)
                out.append({"id": a.group(1), "title": clean(a.group(2)), "location": loc_str,
                            "url": c["origin"] + a.group(1), "posted": clean(date.group(1)) if date else None})
            if not rows:
                for href, text in re.findall(r'href="(/job/[^"]+/\d{5,}/?)"[^>]*>(.*?)</a>', t, re.S):
                    title = clean(text)
                    if not title or href in ids:
                        continue
                    ids.add(href)
                    out.append({"id": href, "title": title, "location": "India", "url": c["origin"] + href, "posted": None})
            if len(rows) < 25:
                break
    if out:
        return out
    for term in TERMS:
        r = get(f"{c['origin']}/services/rss/job/?locale=en_US&keywords={quote(term)}", allow_browser=False)
        if r is None or r.status_code != 200 or "<item" not in r.text:
            continue
        for it in re.findall(r"<item>(.*?)</item>", r.text, re.S):
            title = clean((re.search(r"<title>(.*?)</title>", it, re.S) or [None, ""])[1])
            link = clean((re.search(r"<link>(.*?)</link>", it, re.S) or [None, ""])[1])
            if not link or link in ids:
                continue
            ids.add(link)
            m = re.match(r"(.*)\(([^()]*)\)\s*$", title)
            t, loc = (m.group(1).strip(), m.group(2)) if m else (title, "")
            loc = loc + (" India" if re.search(r",\s*IN\b", loc) else "")
            out.append({"id": link, "title": t, "location": loc, "url": link,
                        "posted": clean((re.search(r"<pubDate>(.*?)</pubDate>", it, re.S) or [None, ""])[1])})
    if not out:
        return a_sitemap(c)
    return out


def _jsonld_jobs_all(t):
    """Extract all Schema.org JobPosting objects embedded in HTML."""
    out, seen = [], set()
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', t or "", re.S | re.I):
        try:
            d = json.loads(m.group(1).strip())
        except Exception:
            continue
        items = d if isinstance(d, list) else d.get("@graph", [d]) if isinstance(d, dict) else []
        for x in items:
            if not isinstance(x, dict) or x.get("@type") != "JobPosting":
                continue
            title = x.get("title")
            url = x.get("url") or (x.get("identifier") if isinstance(x.get("identifier"), str) else "")
            if not title or url in seen:
                continue
            seen.add(url)
            loc_node = x.get("jobLocation") or {}
            if isinstance(loc_node, list):
                loc_node = loc_node[0] if loc_node else {}
            addr = loc_node.get("address") or {} if isinstance(loc_node, dict) else {}
            loc = ", ".join(filter(None, [
                str(addr.get("addressLocality") or ""),
                str(addr.get("addressRegion") or ""),
                str(addr.get("addressCountry") or ""),
            ])) if isinstance(addr, dict) else str(loc_node)
            out.append({"id": url or title, "title": title, "location": loc, "url": url, "posted": x.get("datePosted")})
    return out


def _read_xml_text(r):
    if r is None or r.status_code != 200:
        return ""
    if r.url.endswith(".gz") or (r.content and r.content[:2] == b"\x1f\x8b"):
        try:
            return gzip.decompress(r.content).decode("utf-8", errors="replace")
        except Exception:
            return ""
    return r.text or ""


def a_sitemap(c):
    """Expanded fallback: robots.txt sitemaps, sitemap indexes, .xml.gz, broader job URL regexes & JSON-LD."""
    origin = c["origin"].rstrip("/")
    sitemap_urls = [origin + "/sitemap.xml", origin + "/sitemap_index.xml", origin + "/jobs/sitemap.xml", origin + "/careers/sitemap.xml"]
    try:
        rob = get(origin + "/robots.txt", allow_browser=False)
        if rob and rob.ok:
            for sm in re.findall(r"(?im)^Sitemap:\s*(\S+)", rob.text):
                if sm.startswith("http") and sm not in sitemap_urls:
                    sitemap_urls.insert(0, sm.strip())
    except Exception:
        pass

    locs = []
    seen_sm = set()
    for sm_url in sitemap_urls[:5]:
        if sm_url in seen_sm:
            continue
        seen_sm.add(sm_url)
        try:
            r = get(sm_url, allow_browser=False)
            txt = _read_xml_text(r)
            if txt and "<loc>" in txt:
                found = re.findall(r"<loc>(.*?)</loc>", txt)
                locs += found
                subs = [l for l in found if (l.endswith((".xml", ".xml.gz")) or "sitemap" in l.lower())]
                subs.sort(key=lambda u: not re.search(r"job|career|position|opening", u, re.I))
                for s in subs[:6]:
                    if s not in seen_sm:
                        seen_sm.add(s)
                        try:
                            stxt = _read_xml_text(get(s, allow_browser=False))
                            if stxt:
                                locs += re.findall(r"<loc>(.*?)</loc>", stxt)
                        except Exception:
                            pass
                if len(locs) > 10:
                    break
        except Exception:
            continue

    out, ids = [], set()
    for u in locs:
        u = html.unescape(u.strip())
        if u in ids or u.endswith((".xml", ".xml.gz", ".pdf", ".jpg", ".png")):
            continue
        city, title = "", ""
        m = re.search(r"/job/([^/]+)/([^/]+)/(\d+)/(\d+)", u)
        if m:
            city, title = m.group(1), m.group(2)
        else:
            m = re.search(r"/job/([^/]+)/(\d{5,})/?", u)
            if m:
                title = m.group(1)
            else:
                m = re.search(r"/(?:jobs?|careers/job|position|opening|vacanc(?:y|ies))/(?:[a-z]{2}(?:-[a-z]{2})?/)?([a-z0-9-]{8,})/?(?:\?.*)?$", u, re.I)
                if m and not re.search(r"search|overview|culture|benefits|about|faq|login|apply-now|students|graduates|early-careers|diversity", m.group(1), re.I):
                    title = m.group(1)
                else:
                    continue
        ids.add(u)
        out.append({"id": u, "title": re.sub(r"\b\d{5,}\b", "", title.replace("-", " ").replace("%20", " ")).strip(),
                    "location": city.replace("-", " "), "url": u, "posted": None, "approx": True})
    if not out and c.get("careers"):
        try:
            rc = get(c["careers"])
            if rc and rc.ok:
                out = _jsonld_jobs_all(rc.text)
        except Exception:
            pass
    return out
  def a_adzuna(c):
    """Adzuna's official job search API (free key from developer.adzuna.com)."""
    aid, akey = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
    if not (aid and akey):
        return []
    if os.environ.get("FORCE_ADZUNA") != "1" and datetime.now(timezone.utc).hour not in (1, 7, 13):
        return []
    out, ids = [], set()
    for term in ["accountant", "accounts payable", "accounts receivable", "financial analyst", "fp&a", "chartered accountant",
                 "general ledger", "record to report", "taxation", "internal audit", "treasury", "payroll", "cost accountant", "finance manager"]:
        try:
            r = requests.get("https://api.adzuna.com/v1/api/jobs/in/search/1", timeout=T,
                             params={"app_id": aid, "app_key": akey, "what": term, "results_per_page": 50,
                                     "max_days_old": 3, "sort_by": "date", "content-type": "application/json"})
            if r.status_code != 200:
                print("adzuna:", term, r.status_code)
                continue
            for x in r.json().get("results", []):
                if x.get("id") in ids:
                    continue
                ids.add(x.get("id"))
                out.append({"id": x.get("id"), "title": re.sub(r"<[^>]+>", "", x.get("title") or ""),
                            "company": re.sub(r"<[^>]+>", "", (x.get("company") or {}).get("display_name") or "").strip() or None,
                            "location": (x.get("location") or {}).get("display_name") or "India",
                            "url": x.get("redirect_url"), "posted": (x.get("created") or "")[:10] or None})
        except Exception as ex:
            print("adzuna error:", term, ex)
        time.sleep(1)
    return out


def a_amazon(c):
    """amazon.jobs public search (JSON) for finance roles in India."""
    out, ids = [], set()
    for term in ["finance", "accounting", "accounts payable", "tax", "financial analyst"]:
        r = get(f"https://www.amazon.jobs/en/search.json?base_query={quote(term)}&country=IND&result_limit=100&sort=recent", allow_browser=False)
        data = _safe_json(r) or {}
        for x in data.get("jobs", []):
            jid = x.get("id_icims") or x.get("id")
            if not jid or jid in ids:
                continue
            ids.add(jid)
            out.append({"id": jid, "title": x.get("title"), "location": x.get("normalized_location") or x.get("location") or x.get("city"),
                        "url": "https://www.amazon.jobs" + (x.get("job_path") or f"/en/jobs/{jid}"), "posted": x.get("posted_date")})
    return out


ADAPTERS = {
    "workday": a_workday, "oracle": a_oracle, "smartrecruiters": a_smartrecruiters, "greenhouse": a_greenhouse,
    "lever": a_lever, "ashby": a_ashby, "workable": a_workable, "recruitee": a_recruitee,
    "bamboohr": a_bamboohr, "darwinbox": a_darwinbox, "zohorecruit": a_zohorecruit,
    "pyjamahr": a_pyjamahr, "peoplestrong": a_peoplestrong,
    "eightfold": a_eightfold, "phenom": a_phenom, "avature": a_avature,
    "successfactors": a_successfactors, "ripplehire": a_ripplehire, "keka": a_keka,
    "sitemap": a_sitemap, "adzuna": a_adzuna, "jibe": a_jibe, "amazon": a_amazon,
}


# ---------------- run ----------------
CACHE = {}
CACHE_DAYS = 7
CACHE_VERSION = 2


def _is_suspect_cfg(cfg):
    if not isinstance(cfg, dict):
        return True
    plat = cfg.get("platform")
    if plat == "sitemap":
        return True
    found = str(cfg.get("found_on") or "").lower()
    if any(bad in found for bad in ("health-card", "training-academy")):
        return True
    if plat == "eightfold" and any(bad in str(cfg.get("host") or "").lower() for bad in _BAD_EF_HOSTS):
        return True
    if plat == "greenhouse" and str(cfg.get("token") or "").lower() in _BAD_GH_TOKENS:
        return True
    return False


def cached_cfg(name):
    c = CACHE.get(name)
    if not c or c.get("v") != CACHE_VERSION or _is_suspect_cfg(c.get("cfg")):
        return None
    try:
        age = (datetime.now(timezone.utc) - datetime.strptime(c["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).days
    except Exception:
        return None
    return c["cfg"] if age < CACHE_DAYS else None


def run_company(co):
    name, url = co["name"], co["careers"]
    rep = {"company": name, "careers": url}
    _set_block_reason(None)
    try:
        cfg = co.get("ats") or cached_cfg(name)
        if not cfg:
            cfg = discover(name, url)[0]
            if not cfg.get("_blocked_discover") and cfg.get("platform") != "sitemap":
                CACHE[name] = {"cfg": cfg, "at": NOW, "v": CACHE_VERSION}
        host = urlparse(url).netloc.split(".")
        if len(host) >= 2:
            cfg.setdefault("company_domain", ".".join(host[-3:] if host[-2] in ("co", "com") and len(host[-1]) == 2 and len(host) >= 3 else host[-2:]))
        rep["platform"] = cfg["platform"]
        rep["config"] = {k: v for k, v in cfg.items() if k not in ("platform", "_blocked_discover", "careers")}
        if cfg.get("_blocked_discover"):
            rep["blocked_by"] = _get_block_reason() or "discover_blocked"
        raw = []
        wd_err = None
        run_cfg = dict(cfg)
        if run_cfg["platform"] == "sitemap":
            run_cfg["careers"] = url
        try:
            raw = ADAPTERS[run_cfg["platform"]](run_cfg)
        except Exception as ex:
            if run_cfg["platform"] == "workday":
                wd_err = f"{type(ex).__name__}: {str(ex)[:120]}"
                raw = []
            else:
                time.sleep(random.uniform(2.5, 4.5))
                raw = ADAPTERS[run_cfg["platform"]](run_cfg)
        if run_cfg["platform"] == "workday" and not raw:
            origins = {"{0.scheme}://{0.netloc}".format(urlparse(u)) for u in (url, cfg.get("found_on") or "") if u}
            for o in origins:
                if "myworkdayjobs.com" not in o:
                    raw += a_sitemap({"origin": o, "careers": url})
            rep["platform"] = "workday+site"
            if wd_err:
                rep["error"] = wd_err
        if run_cfg["platform"] == "phenom" and not raw:
            raw = a_sitemap({"origin": cfg["origin"], "careers": url})
            rep["platform"] = "phenom+sitemap"
    except Exception as e:
        blk = _get_block_reason()
        if blk:
            rep["blocked_by"] = blk
        rep.update(error=f"{type(e).__name__}: {str(e)[:160]}", raw=0, kept=0)
        return rep, []

    if not raw and _get_block_reason() and not rep.get("blocked_by"):
        rep["blocked_by"] = _get_block_reason()

    kept = []
    for j in raw:
        cat = category(j.get("title"))
        if not cat:
            continue
        india = in_india(j.get("location"), j.get("title"), default=co.get("india_default"))
        if not india:
            continue
        key = hashlib.sha1(f"{name}|{j.get('id')}".encode()).hexdigest()[:16]
        kept.append({"key": key, "company": j.get("company") or name, "title": tidy_title(j.get("title")), "category": cat,
                     "location": tidy_loc(j.get("location"))[:120], "url": j.get("url"),
                     "posted": j.get("posted"), "platform": rep["platform"], "approx": bool(j.get("approx"))})
    seen, uniq = set(), []
    for j in kept:
        k = (j["title"].lower(), j["location"].lower()[:40])
        if k not in seen:
            seen.add(k)
            uniq.append(j)
    rep.update(raw=len(raw), kept=len(uniq))
    return rep, uniq


BRAND = os.environ.get("BRAND_NAME") or "Finance Jobs India"
SITE_URL = (os.environ.get("SITE_URL") or "").rstrip("/")
SIM_URL = os.environ.get("SIMULATOR_URL") or (SITE_URL + "/app/" if SITE_URL else "")


def build_page(jobs):
    t = open(os.path.join(HERE, "page_template.html"), encoding="utf-8").read()
    ist = datetime.now(timezone.utc).timestamp() + 5.5 * 3600
    upd = datetime.fromtimestamp(ist, timezone.utc).strftime("%-I:%M %p, %-d %b") + " IST"
    practice = (f'<div class="practice"><p>Interview coming up? <a href="{html.escape(SIM_URL)}">Practise real ERP finance work</a> '
                f'in our simulator: postings, GR/IR, bank reconciliation, month-end close. Free demo, no sign-up.</p></div>') if SIM_URL else ""
    slim = [{k: j[k] for k in ("title", "company", "category", "location", "url", "first_seen")} for j in jobs]
    data = json.dumps(slim, ensure_ascii=False).replace("</", "<\\/")
    t = (t.replace("__JOBS__", data).replace("__UPDATED_ISO__", NOW).replace("__UPDATED__", upd)
          .replace("__PRACTICE__", practice + '<p class="browse"><a href="/jobs/browse/">Browse finance jobs by city, company or area</a></p>').replace("__BRAND__", html.escape(BRAND))
          .replace("__PRACTISE_MAP__", json.dumps({k: v for k, v in seo.PRACTISE.items() if v} if SIM_URL else {}))
          .replace("__SITENAV_HEAD__", sitenav.head()).replace("__SITEFOOT__", sitenav.footer()).replace("__SITENAV__", sitenav.html("jobs"))
          .replace("__SIM__", html.escape(SIM_URL.rstrip("/") + "/" if SIM_URL else "")))
    os.makedirs(os.path.join(OUT, "site"), exist_ok=True)
    open(os.path.join(OUT, "site", "index.html"), "w", encoding="utf-8").write(t)


TAGS = {"FP&A / Business Finance": "FPandA", "Accounts Payable / P2P": "AccountsPayable", "Accounts Receivable / O2C": "AccountsReceivable",
        "Record to Report / GL": "R2R", "Controllership / Reporting": "Controllership", "Tax": "Tax", "Audit / Assurance / SOX": "Audit",
        "Treasury": "Treasury", "Costing": "Costing", "Deals / Valuation / IB": "Valuation", "Risk / Credit": "CreditRisk",
        "Payroll": "Payroll", "Finance Transformation / Systems": "FinanceSystems", "Accounting / Finance (general)": "Accounting"}
CITY = [("Mumbai", r"mumbai|navi mumbai|thane"), ("Pune", r"pune"), ("Bengaluru", r"bengaluru|bangalore"), ("Hyderabad", r"hyderabad"),
        ("Chennai", r"chennai"), ("Gurugram", r"gurgaon|gurugram"), ("Noida", r"noida"), ("Delhi", r"delhi"), ("Kolkata", r"kolkata"),
        ("Ahmedabad", r"ahmedabad"), ("Vadodara", r"vadodara"), ("Jaipur", r"jaipur"), ("Kochi", r"kochi"), ("Coimbatore", r"coimbatore"),
        ("Chandigarh", r"chandigarh"), ("Indore", r"indore"), ("Nagpur", r"nagpur"), ("Lucknow", r"lucknow")]
CITY = [(n, re.compile(p, re.I)) for n, p in CITY]


def city_of(loc):
    hits = [n for n, rx in CITY if rx.search(loc or "")]
    if not hits:
        st = re.search(r"gujarat|maharashtra|karnataka|telangana|tamil nadu|haryana|kerala|rajasthan|west bengal|uttar pradesh", loc or "", re.I)
        return st.group(0).title() if st else "India"
    return hits[0] if len(hits) == 1 else f"{hits[0]} +{len(hits) - 1} more"


def nice_title(t):
    t = t.strip()
    if t and t == t.lower():
        small = {"and", "of", "the", "for", "in", "to", "a", "an", "&"}
        keep = {"r2r", "a2r", "p2p", "o2c", "gl", "ap", "ar", "fp&a", "sox", "gst", "tds", "ifrs", "hr", "it", "sap", "ca", "cma"}
        out = []
        for k, w in enumerate(t.split()):
            out.append(w.upper() if w in keep else (w if (w in small and k) else w.capitalize()))
        t = " ".join(out)
    return t


def channel_link():
    c = os.environ.get("TG_CHANNEL_ID") or ""
    return f"https://t.me/{c[1:]}" if c.startswith("@") else ""


def tg_send(tok, chat, text, button=None):
    data = {"chat_id": chat, "text": text[:4090], "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if button:
        rows = button if isinstance(button, list) else [button]
        data["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": t, "url": u}] for t, u in rows]})
    try:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=T, data=data)
        print("telegram:", r.status_code, r.text[:100])
        if r.status_code == 429:
            time.sleep(int((r.json().get("parameters") or {}).get("retry_after", 20)) + 1)
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=T, data=data)
        return r.ok
    except Exception as ex:
        print("telegram error:", ex)
        return False


def post_daily_quiz(state):
    tok, chat = os.environ.get("TG_CHANNEL_TOKEN"), os.environ.get("TG_CHANNEL_ID")
    if not (tok and chat):
        return
    now = time.time() + 19800
    day, hour = int(now // 86400), int(now % 86400 // 3600)
    key = time.strftime("%Y-%m-%d", time.gmtime(day * 86400))
    if hour < 8 or state.get("daily_posted") == key:
        return
    try:
        E = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "channel_quiz.json"), encoding="utf-8"))
    except Exception as ex:
        print("daily quiz: no question file", ex)
        return
    i = int(state.get("quiz_i", 0)) % len(E)
    q = E[i]
    data = {"chat_id": chat, "question": (f"Finance concept of the day ({q.get('t', 'Finance')}): " + q["q"])[:300], "options": json.dumps([o[:100] for o in q["o"]]),
            "type": "quiz", "correct_option_id": q["k"], "explanation": q["why"][:200], "is_anonymous": "true"}
    try:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendPoll", timeout=T, data=data)
        print("daily quiz:", r.status_code, r.text[:120])
        if r.ok:
            state["daily_posted"] = key
            state["quiz_i"] = i + 1
            if SIM_URL:
                tg_send(tok, chat, "3 more questions and your streak are waiting in today's Daily Close. Free, no sign-up.",
                        ("Open today's Daily Close", SIM_URL.rstrip("/") + "/#daily"))
    except Exception as ex:
        print("daily quiz error:", ex)


SKILLS = ["SAP", "SAP FICO", "S/4HANA", "Oracle", "Tally", "Excel", "Power BI", "SQL", "Python", "Alteryx", "Hyperion", "Blackline",
          "GST", "TDS", "Income Tax", "Transfer Pricing", "Ind AS", "IFRS", "US GAAP", "Consolidation", "Reconciliation",
          "Month-end close", "Budgeting", "Forecasting", "Variance analysis", "Financial modelling", "Valuation", "SOX",
          "Internal controls", "Statutory audit", "Accounts payable", "Accounts receivable", "Fixed assets", "Payroll",
          "Treasury", "Cash flow", "Costing", "MIS reporting", "Stakeholder management", "Credit analysis"]
SKILL_RX = [(k, re.compile(r"\b" + re.escape(k).replace(r"\ ", r"[\s-]") + r"\b", re.I)) for k in SKILLS]
QUALS = [("CA", r"\bCA\b|chartered accountant"), ("CMA", r"\bCMA\b|\bICWA\b|cost accountant"), ("ACCA", r"\bACCA\b"),
         ("CPA", r"\bCPA\b"), ("CFA", r"\bCFA\b"), ("MBA Finance", r"\bMBA\b|\bPGDM\b"), ("M.Com", r"\bM\.?\s?Com\b"),
         ("B.Com", r"\bB\.?\s?Com\b"), ("CS", r"company secretary")]
QUALS = [(n, re.compile(p, re.I)) for n, p in QUALS]


def _jsonld_job(t):
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', t, re.S | re.I):
        try:
            d = json.loads(m.group(1).strip())
        except Exception:
            continue
        for x in (d if isinstance(d, list) else d.get("@graph", [d]) if isinstance(d, dict) else []):
            if isinstance(x, dict) and x.get("@type") == "JobPosting":
                return x
    return None
  def fetch_detail(j):
    cfg = (CACHE.get(j["company"]) or {}).get("cfg") or {}
    plat, url, d = j.get("platform", ""), j.get("url") or "", {"text": ""}
    try:
        if plat == "ripplehire" and cfg.get("host"):
            m = re.search(r"token=(\w+).*#detail/job/(\w+)", url)
            if m:
                x = _safe_json(get(f"https://{cfg['host']}/candidate/candidatejobdetail",
                        params={"token": m.group(1), "jobSeq": m.group(2), "source": "CAREERSITE", "lang": "en"},
                        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}, allow_browser=False)) or {}
                d["text"] = clean(x.get("jobDesc") or x.get("jobDescription") or "")
                d["type"] = x.get("jobType")
        elif plat == "oracle" and cfg.get("host"):
            jid = url.rstrip("/").split("/")[-1]
            api = (f"https://{cfg['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
                   f'&finder=ById;Id="{jid}",siteNumber={cfg["site"]}')
            x = ((_safe_json(get(api, allow_browser=False)) or {}).get("items") or [{}])[0]
            d["text"] = " ".join(clean(x.get(k) or "") for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr"))
            d["type"] = x.get("JobSchedule") or x.get("JobType")
            d["mode"] = x.get("WorkplaceType")
        elif plat == "smartrecruiters" and cfg.get("company"):
            jid = url.rstrip("/").split("/")[-1]
            x = _safe_json(get(f"https://api.smartrecruiters.com/v1/companies/{cfg['company']}/postings/{jid}", allow_browser=False)) or {}
            sec = (x.get("jobAd") or {}).get("sections") or {}
            d["text"] = " ".join(clean((sec.get(k) or {}).get("text", "")) for k in ("jobDescription", "qualifications"))
            d["type"] = (x.get("typeOfEmployment") or {}).get("label")
            d["level"] = (x.get("experienceLevel") or {}).get("label")
        elif plat == "lever" and cfg.get("name"):
            jid = url.rstrip("/").split("/")[-1]
            x = _safe_json(get(f"https://api.lever.co/v0/postings/{cfg['name']}/{jid}", allow_browser=False)) or {}
            d["text"] = clean(x.get("descriptionPlain", "")) + " " + " ".join(clean(l.get("content", "")) for l in x.get("lists", []))
            d["type"] = (x.get("categories") or {}).get("commitment")
            d["mode"] = x.get("workplaceType")
        elif plat == "greenhouse" and cfg.get("token"):
            jid = re.findall(r"\d{5,}", url)[-1]
            x = _safe_json(get(f"https://boards-api.greenhouse.io/v1/boards/{cfg['token']}/jobs/{jid}", allow_browser=False)) or {}
            d["text"] = clean(html.unescape(x.get("content", "")))
        elif plat == "eightfold" and cfg.get("host"):
            jid = re.findall(r"\d{6,}", url)[-1]
            x = _safe_json(get(f"https://{cfg['host']}/api/apply/v2/jobs/{jid}?domain={cfg.get('domain') or cfg.get('company_domain', '')}", allow_browser=False)) or {}
            d["text"] = clean(x.get("job_description", ""))
            d["type"] = x.get("type")
            d["mode"] = x.get("work_location_option")
    except Exception as ex:
        print("detail api failed:", j["company"], str(ex)[:80])
    if len(d["text"]) < 200 and url:
        try:
            r = get(url)
            t = r.text if r else ""
            x = _jsonld_job(t)
            if x:
                d["text"] = clean(x.get("description", "")) + " " + clean(str(x.get("experienceRequirements", ""))) + " " + clean(str(x.get("educationRequirements", "")))
                d["type"] = d.get("type") or (x.get("employmentType") if isinstance(x.get("employmentType"), str) else None)
                bs = x.get("baseSalary") or {}
                v = (bs.get("value") or {}) if isinstance(bs, dict) else {}
                if v.get("minValue") or v.get("value"):
                    d["salary"] = f"{v.get('minValue') or v.get('value')}-{v.get('maxValue') or ''} {bs.get('currency', '')} {v.get('unitText', '')}".strip(" -")
            else:
                body = re.sub(r"(?is)<(script|style|nav|header|footer)[^>]*>.*?</\1>", " ", t)
                d["text"] = clean(body)[:6000]
        except Exception as ex:
            print("detail page failed:", j["company"], str(ex)[:80])
    return d


def facts(j, d):
    t = d.get("text") or ""
    f = {}
    m = re.search(r"(\d{1,2})\s*(?:\+|plus)?\s*(?:-|to|–)\s*(\d{1,2})\s*\+?\s*(?:years|yrs)", t, re.I) or \
        re.search(r"(?:minimum|min\.?|at least|over)\s*(?:of\s*)?(\d{1,2})\s*\+?\s*(?:years|yrs)", t, re.I) or \
        re.search(r"(\d{1,2})\s*\+\s*(?:years|yrs)", t, re.I) or re.search(r"(\d{1,2})\s*(?:years|yrs)\.?\s*(?:of\s*)?(?:relevant|work|professional|post|experience)", t, re.I)
    if m:
        g = [x for x in m.groups() if x]
        if all(int(x) <= 30 for x in g):
            f["exp"] = (f"{g[0]}-{g[1]} years" if len(g) == 2 else f"{g[0]}+ years")
    elif re.search(r"\bfresher|fresh graduate|0\s*-\s*1 year|newly qualified", t, re.I):
        f["exp"] = "Freshers can apply"
    elif d.get("level"):
        f["exp"] = d["level"]
    q = [n for n, rx in QUALS if rx.search(t)]
    if q:
        f["qual"] = " / ".join(q[:3])
    m = re.search(r"(?:rs\.?|inr|₹)\s?\d[\d,.]*\s*(?:-|to)\s*\d[\d,.]*\s*(?:lpa|lakhs?|l\b|per annum)?|\d{1,2}(?:\.\d)?\s*(?:-|to)\s*\d{1,2}(?:\.\d)?\s*lpa", t, re.I)
    f["salary"] = d.get("salary") or (clean(m.group(0)).replace("₹", "Rs. ") if m else "Not disclosed")
    typ = d.get("type") or ("Contract" if re.search(r"\bcontract(ual)?\b|temporary", t, re.I) else "Full-time")
    mode = d.get("mode") or ("Hybrid" if re.search(r"\bhybrid\b", t, re.I) else "Remote" if re.search(r"\bremote\b|work from home", t, re.I) else "")
    f["type"] = ", ".join(x for x in (str(typ).replace("_", " ").title(), str(mode).replace("_", " ").title()) if x)
    f["skills"] = [k for k, rx in SKILL_RX if rx.search(t) or rx.search(j["title"])][:7]
    sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+", t) if 40 <= len(x.strip()) <= 260 and not re.search(r"cookie|javascript|equal opportunity|privacy|©", x, re.I)]
    f["summary"] = sents[0][:220] if sents else ""
    return f


def job_card(j, f=None):
    e = html.escape
    f = f or {}
    tag = TAGS.get(j["category"], "Finance")
    city = city_of(j["location"])
    ctag = re.sub(r"[^A-Za-z]", "", city.split(" +")[0])
    L = [f"📢 <b>Hiring: {e(nice_title(j['title']))}</b>", "",
         f"🏢 <b>{e(j['company'])}</b> is hiring in <b>{e(city)}</b>", ""]
    if f.get("exp"):
        L.append(f"🔹 Experience: {e(f['exp'])}")
    if f.get("qual"):
        L.append(f"🔹 Qualification: {e(f['qual'])}")
    L.append(f"🔹 Salary: {e(f.get('salary') or 'Not disclosed')}")
    if f.get("type"):
        L.append(f"🔹 Job type: {e(f['type'])}")
    L.append(f"🔹 Area: {e(j['category'])}")
    if f.get("skills"):
        L += ["", f"<b>Key skills:</b> {e(', '.join(f['skills']))}"]
    if f.get("summary"):
        L += ["", f"📝 {e(f['summary'])}"]
    L += ["", f"#{tag} #{ctag} #FinanceJobs"]
    return "\n".join(L)


SINGLE_MAX = 6


def post_telegram(new):
    tok, chat = os.environ.get("TG_CHANNEL_TOKEN"), os.environ.get("TG_CHANNEL_ID")
    if not (tok and chat) or not new:
        print("telegram: skipped", "(no secrets)" if not tok else f"({len(new)} new)")
        return
    e = html.escape
    order, seen_co = [], {}
    for j in sorted(new, key=lambda x: x["company"]):
        seen_co[j["company"]] = seen_co.get(j["company"], 0) + 1
        order.append((seen_co[j["company"]], j))
    order = [j for _, j in sorted(order, key=lambda x: x[0])]
    singles, rest = order[:SINGLE_MAX], order[SINGLE_MAX:]
    for j in singles:
        try:
            f = facts(j, fetch_detail(j))
        except Exception as ex:
            print("facts failed:", j["company"], ex)
            f = {}
        btns = [("✅ Apply on company site", j["url"])]
        pl = seo.practise_link(SIM_URL, j.get("category"))
        if pl:
            btns.append(("🎯 Practise for this interview (free)", pl))
        tg_send(tok, chat, job_card(j, f), btns)
        time.sleep(3)
    if rest:
        items = [f'▫️ <a href="{e(j["url"])}">{e(nice_title(j["title"]))}</a>\n     {e(j["company"])}, {e(city_of(j["location"]))}'
                 for j in rest[:60]]
        foot = []
        if len(rest) > 60:
            foot.append(f"…and {len(rest) - 60} more" + (f" on {e(SITE_URL)}/jobs/" if SITE_URL else ""))
        if SIM_URL:
            foot.append(f"🎯 Interview soon? Practise real ERP finance work: {e(SIM_URL)}")
        if channel_link():
            foot.append(f"📢 Share with a friend who is job hunting: {channel_link()}")
        msgs, cur = [], f"➕ <b>{len(rest)} more new finance jobs</b>\n"
        for it in items:
            if len(cur) + len(it) + 2 > 3600:
                msgs.append(cur)
                cur = ""
            cur += "\n" + it
        tail = "\n\n" + "\n".join(foot) if foot else ""
        if len(cur) + len(tail) > 3900:
            msgs.append(cur)
            cur = tail.strip()
        else:
            cur += tail
        msgs.append(cur)
        for m in msgs:
            if m.strip():
                tg_send(tok, chat, m)
                time.sleep(3)


def sample_post(jobs):
    tok, chat = os.environ.get("TG_CHANNEL_TOKEN"), os.environ.get("TG_CHANNEL_ID")
    if not (tok and chat):
        print("telegram test: secrets missing")
        return
    pick, seen = [], set()
    for j in jobs:
        if j["company"] not in seen and not j.get("approx"):
            seen.add(j["company"])
            pick.append(j)
        if len(pick) == 3:
            break
    post_telegram(pick)
            def main():
    os.makedirs(OUT, exist_ok=True)
    print(f"HTTP stack: curl_cffi={HAS_CFFI} | browser={PW_FLAVOR if ENABLE_BROWSER else 'off'} (cap={BROWSER_MAX_PAGES}) | proxy={'on' if PROXY_URL else 'off'} | unlocker={UNLOCKER_PROVIDER or 'off'} | flaresolverr={'on' if FLARESOLVERR_URL else 'off'}", flush=True)
    companies = json.load(open(os.path.join(HERE, "companies.json")))
    only = sys.argv[1:]
    if only:
        companies = [c for c in companies if c["name"] in only]
    sp = os.path.join(OUT, "state.json")
    state = json.load(open(sp)) if os.path.exists(sp) else {"seen": {}}
    cp = os.path.join(OUT, "configs.json")
    if os.path.exists(cp):
        loaded = json.load(open(cp))
        CACHE.update({k: v for k, v in loaded.items() if isinstance(v, dict) and v.get("v") == CACHE_VERSION and not _is_suspect_cfg(v.get("cfg"))})
        print(f"Cache loaded: {len(CACHE)} valid v{CACHE_VERSION} entries (flushed {len(loaded) - len(CACHE)} stale/suspect entries)", flush=True)

    reports, jobs = [], []
    try:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for rep, js in ex.map(run_company, companies):
                btag = f" [BLOCKED:{rep['blocked_by']}]" if rep.get("blocked_by") else ""
                print(f"{rep['company']:<28} {rep.get('platform', '-'):<16} raw={rep.get('raw')} kept={rep.get('kept')}{btag} {rep.get('error', '')}", flush=True)
                reports.append(rep)
                jobs += js
    finally:
        _close_browser()

    # Global cross-company dedup for identical apply URL + title (prevents e.g. Godrej 3x duplicates)
    gseen, guniq = set(), []
    for j in jobs:
        u = (j.get("url") or "").split("?")[0].lower()
        gk = (u, (j.get("title") or "").lower())
        if u and gk in gseen:
            continue
        gseen.add(gk)
        guniq.append(j)
    jobs = guniq

    new = []
    last = state.setdefault("last", {})
    for j in jobs:
        last[j["key"]] = NOW
    jp = os.path.join(OUT, "jobs.json")
    prev = json.load(open(jp)) if os.path.exists(jp) and not only else []
    prev_n = {}
    for j in prev:
        prev_n[j["company"]] = prev_n.get(j["company"], 0) + 1
    have = {j["key"] for j in jobs}
    flaky = {r["company"] for r in reports if r.get("error") or r.get("blocked_by") or (r.get("kept") == 0 and prev_n.get(r["company"], 0) >= 5)}
    cut3 = datetime.now(timezone.utc).timestamp() - 3 * 86400
    carried = 0
    for j in prev:
        seen_at = last.get(j["key"])
        if j["company"] in flaky and j["key"] not in have and seen_at and \
                datetime.strptime(seen_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() >= cut3 \
                and not NOT_FIN.search(j["title"]):
            j.pop("first_seen", None)
            jobs.append(j)
            carried += 1
    if carried:
        print(f"kept {carried} jobs from the last run for companies whose site failed: {sorted(flaky)[:10]}")

    cutoff = (datetime.now(timezone.utc).timestamp() - 60 * 86400)
    for k in [k for k, t in state["seen"].items()
              if datetime.strptime(last.get(k, t), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() < cutoff]:
        state["seen"].pop(k, None)
        last.pop(k, None)
    for j in jobs:
        if j["key"] not in state["seen"]:
            state["seen"][j["key"]] = NOW
            j["first_seen"] = NOW
            new.append(j)
        else:
            j["first_seen"] = state["seen"][j["key"]]
    jobs.sort(key=lambda x: (x["first_seen"], x["company"]), reverse=True)
    json.dump(jobs, open(os.path.join(OUT, "jobs.json"), "w"), indent=1, ensure_ascii=False)
    json.dump(new, open(os.path.join(OUT, "new.json"), "w"), indent=1, ensure_ascii=False)
    json.dump(state, open(sp, "w"))
    json.dump(CACHE, open(cp, "w"), indent=1)
    build_page(jobs)
    try:
        n = seo.build(jobs, os.path.join(OUT, "seo"), SITE_URL or "https://finrehearse.pages.dev", city_of, channel_link(), SIM_URL)
        try:
            pick, cos = [], set()
            for j in sorted(jobs, key=lambda x: x.get("first_seen") or "", reverse=True):
                if j["company"] in cos or NOT_FIN.search(j["title"]):
                    continue
                cos.add(j["company"])
                pick.append({k: j.get(k) for k in ("title", "company", "category", "url", "first_seen")} | {"city": city_of(j.get("location"))})
                if len(pick) == 6:
                    break
            os.makedirs(os.path.join(OUT, "seo", "jobs"), exist_ok=True)
            json.dump({"updated": NOW, "total": len(jobs), "companies": len({j["company"] for j in jobs}), "jobs": pick},
                      open(os.path.join(OUT, "seo", "jobs", "latest.json"), "w"), ensure_ascii=False)
        except Exception as e:
            print("latest.json failed:", e)
        print(f"seo pages: {n}")
    except Exception as e:
        print("seo pages failed:", e)
    if os.environ.get("TG_TEST") == "true":
        sample_post(jobs)
    else:
        post_telegram(new)
        post_daily_quiz(state)
        json.dump(state, open(sp, "w"))
    json.dump(reports, open(os.path.join(OUT, "companies_report.json"), "w"), indent=1, ensure_ascii=False)

    working = [r for r in reports if r.get("kept")]
    by_plat, by_cat, by_blk = {}, {}, {}
    for r in reports:
        p = r.get("platform", "error")
        by_plat.setdefault(p, [0, 0])
        by_plat[p][0] += 1
        by_plat[p][1] += r.get("kept") or 0
        if r.get("blocked_by"):
            by_blk[r["blocked_by"]] = by_blk.get(r["blocked_by"], 0) + 1
    for j in jobs:
        by_cat[j["category"]] = by_cat.get(j["category"], 0) + 1
    L = [f"# Finance job engine v1 report", "", f"Run: {NOW}", "",
         f"- Stack: curl_cffi={HAS_CFFI}, browser={PW_FLAVOR if ENABLE_BROWSER else 'off'} (used {_BROWSER_STATE['count']}/{BROWSER_MAX_PAGES})",
         f"- Companies: {len(reports)}", f"- Companies with finance jobs in India: {len(working)}",
         f"- Finance jobs in India (after title filter, de-duplicated): {len(jobs)}", f"- New this run: {len(new)}", "",
         "## By hiring system", "", "| Platform | Companies | Finance jobs |", "|---|---|---|"]
    L += [f"| {k} | {v[0]} | {v[1]} |" for k, v in sorted(by_plat.items(), key=lambda x: -x[1][1])]
    if by_blk:
        L += ["", "## Blocked / CAPTCHA signals", "", "| Reason | Companies |", "|---|---|"]
        L += [f"| {k} | {v} |" for k, v in sorted(by_blk.items(), key=lambda x: -x[1])]
    L += ["", "## By finance area", "", "| Area | Jobs |", "|---|---|"]
    L += [f"| {k} | {v} |" for k, v in sorted(by_cat.items(), key=lambda x: -x[1])]
    L += ["", "## By company", "", "| Company | Platform | Raw jobs read | Finance India kept | Note |", "|---|---|---|---|---|"]
    for r in sorted(reports, key=lambda x: -(x.get("kept") or 0)):
        note = " ".join(filter(None, [f"BLOCKED:{r['blocked_by']}" if r.get("blocked_by") else "", r.get("error", "")]))
        L.append(f"| {r['company']} | {r.get('platform', '-')} | {r.get('raw', '')} | {r.get('kept', '')} | {note} |")
    L += ["", "## Sample of jobs", "", "| Company | Title | Area | Location |", "|---|---|---|---|"]
    for j in jobs[:60]:
        L.append(f"| {j['company']} | [{j['title'][:70]}]({j['url']}) | {j['category']} | {j['location'][:50]} |")
    open(os.path.join(OUT, "report.md"), "w").write("\n".join(L) + "\n")
    print(f"\nDONE: {len(jobs)} finance jobs in India from {len(working)} of {len(reports)} companies, {len(new)} new")


if __name__ == "__main__":
    main()
      
