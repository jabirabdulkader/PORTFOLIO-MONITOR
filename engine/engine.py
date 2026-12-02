#!/usr/bin/env python3
"""
My Portfolio - research engine
Runs on GitHub Actions (free, no server). Collects market data from public
sources, scores every Nifty 500 stock and your funds, and writes one file,
data/engine.json, that the Android app downloads.

Sources (each one is optional; if one fails the rest still run):
  - niftyindices.com    Nifty 500 / 100 / Midcap 150 lists (sector, large/mid/small)
  - Yahoo Finance       prices, fundamentals, analyst consensus, results dates, dividends
  - NSE                 board meetings and corporate actions (often blocks cloud IPs)
  - Google News RSS     recent headlines for the stocks you hold or watch
  - mfapi.in            fund NAV history
  - Groww public pages  fund portfolio holdings (monthly)
  - engine/mf_holdings/<AMFI code>.csv   your own holdings file for a fund (optional)
  - Claude API          only if ANTHROPIC_API_KEY is set and no other source had a
                        fund's holdings; at most once a month per fund
"""
import os, re, io, json, time, math, html, difflib, datetime as dt, email.utils
import xml.etree.ElementTree as ET
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import requests
import numpy as np
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'data'
CACHE = DATA / 'cache'
DATA.mkdir(exist_ok=True)
CACHE.mkdir(exist_ok=True)

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NOW = dt.datetime.now(dt.timezone.utc)
TODAY = NOW.astimezone(IST).date()
START = time.time()
STATUS = {}
UA = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/126.0 Safari/537.36',
    'Accept-Language': 'en-IN,en;q=0.9',
}
FUND_BUDGET = int(os.environ.get('FUND_BUDGET') or 160)      # fundamentals refreshed per run
TIME_LIMIT_MIN = float(os.environ.get('TIME_LIMIT_MIN') or 30)  # stop optional work after this


# ---------------------------------------------------------------- helpers
def log(*a):
    print(f'[{time.time() - START:6.1f}s]', *a, flush=True)


def time_ok(share=1.0):
    return time.time() - START < TIME_LIMIT_MIN * 60 * share


def jload(p, default):
    try:
        return json.loads(Path(p).read_text(encoding='utf-8'))
    except Exception:
        return default


def jsave(p, obj):
    Path(p).write_text(json.dumps(obj, separators=(',', ':'), ensure_ascii=False, default=str), encoding='utf-8')


def get(url, tries=3, headers=None, timeout=25, session=None):
    h = dict(UA)
    h.update(headers or {})
    last = None
    for i in range(tries):
        try:
            r = (session or requests).get(url, headers=h, timeout=timeout)
            if r.status_code == 200:
                return r
            last = RuntimeError(f'HTTP {r.status_code}')
            if r.status_code in (401, 403, 404):
                break
        except Exception as e:
            last = e
        time.sleep(1.5 * (i + 1))
    raise last or RuntimeError('request failed')


def fnum(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def rnd(x, d=1):
    return None if x is None else round(float(x), d)


def clip(x, a=0.0, b=100.0):
    return None if x is None else max(a, min(b, x))


def wavg(parts, weights):
    s = w = 0.0
    for k, v in parts.items():
        if v is not None and k in weights:
            s += v * weights[k]
            w += weights[k]
    return (s / w) if w else None


def prank(values, higher=True):
    """Percentile rank 0-100 of each key's value within the dict."""
    s = pd.Series({k: v for k, v in values.items() if v is not None and math.isfinite(v)}, dtype=float)
    if len(s) < 5:
        return {}
    r = s.rank(pct=True, ascending=higher)
    return {k: round(float(v) * 100, 1) for k, v in r.items()}


def nname(s):
    s = str(s).lower().replace('&', ' and ')
    s = re.sub(r'\b(ltd|limited|the|co|company|corporation|corp|inc|plc)\b', ' ', s)
    s = re.sub(r'[^a-z0-9]+', ' ', s)
    return ' '.join(s.split())


# ---------------------------------------------------------------- watch list
def load_watch():
    raw = os.environ.get('WATCH_JSON') or ''
    if not raw.strip():
        p = ROOT / 'engine' / 'watch.json'
        raw = p.read_text(encoding='utf-8') if p.exists() else '{}'
    try:
        w = json.loads(raw)
    except Exception:
        log('WATCH_JSON is not valid JSON; continuing without a watch list')
        w = {}
    stocks = {}
    for s in w.get('stocks', []):
        s = str(s).strip().upper()
        ex = 'NSE'
        if ':' in s:
            ex, s = s.split(':', 1)
        if s:
            stocks[s] = ex
    mfs = [str(c).strip() for c in w.get('mfs', []) if str(c).strip()]
    STATUS['watch'] = f'{len(stocks)} stocks, {len(mfs)} funds'
    return stocks, mfs


# ---------------------------------------------------------------- universe
IDX = {'n500': 'ind_nifty500list.csv', 'n100': 'ind_nifty100list.csv', 'm150': 'ind_niftymidcap150list.csv'}


def load_universe():
    cache = jload(CACHE / 'universe.json', {})
    try:
        lists = {}
        for k, f in IDX.items():
            r = get('https://www.niftyindices.com/IndexConstituent/' + f, headers={'Referer': 'https://www.niftyindices.com/'})
            df = pd.read_csv(io.StringIO(r.text))
            df.columns = [c.strip() for c in df.columns]
            lists[k] = df
        large = set(lists['n100']['Symbol'].str.strip())
        mid = set(lists['m150']['Symbol'].str.strip())
        out = {}
        for _, row in lists['n500'].iterrows():
            s = str(row['Symbol']).strip()
            out[s] = {'n': str(row['Company Name']).strip(), 'sec': str(row['Industry']).strip(),
                      'cap': 'Large' if s in large else 'Mid' if s in mid else 'Small'}
        if len(out) < 400:
            raise ValueError(f'only {len(out)} rows')
        jsave(CACHE / 'universe.json', {'at': NOW.isoformat(), 'u': out})
        STATUS['universe'] = f'ok · {len(out)} stocks'
        return out
    except Exception as e:
        out = cache.get('u', {})
        STATUS['universe'] = f'used saved list ({len(out)}) · {type(e).__name__}'
        return out


# ---------------------------------------------------------------- prices & momentum
def yticker(sym, ex):
    return sym + ('.BO' if ex == 'BSE' else '.NS')


def download_prices(tickers):
    out = {}
    for i in range(0, len(tickers), 80):
        chunk = tickers[i:i + 80]
        try:
            df = yf.download(chunk, period='2y', interval='1d', group_by='ticker',
                             auto_adjust=True, threads=True, progress=False)
        except Exception as e:
            log('price download failed for a chunk:', e)
            continue
        for t in chunk:
            try:
                sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
                c = sub['Close'].dropna()
                if len(c) > 60:
                    out[t] = c
            except Exception:
                pass
    STATUS['prices'] = f'{len(out)} of {len(tickers)}'
    return out


def mom_features(c):
    p = c.values.astype(float)
    n = len(p)
    last = p[-1]

    def ret(k, skip=0):
        return (p[n - 1 - skip] / p[n - 1 - k] - 1) if n > k else None

    sma200 = p[-200:].mean() if n >= 200 else None
    hi = p[-252:].max()
    lr = np.diff(np.log(p[-253:]))
    r3y = (p[-1] / p[-757]) ** (1 / 3) - 1 if n > 757 else None
    return {
        'r12': ret(252, 21), 'r6': ret(126), 'r3m': ret(63), 'r1y': ret(252), 'r3y': r3y,
        'd200': (last / sma200 - 1) if sma200 else None, 'hi': last / hi - 1,
        'vol': float(lr.std() * math.sqrt(252)) if len(lr) > 30 else None,
        'px': float(last), 'chg': float(p[-1] / p[-2] - 1) if n > 1 else None,
    }


MOM_W = {'r12': .35, 'r6': .25, 'tr': .25, 'hi': .15}


def momentum_scores(feats):
    pr = {k: prank({s: f.get(src) for s, f in feats.items()}) for k, src in
          (('r12', 'r12'), ('r6', 'r6'), ('tr', 'd200'), ('hi', 'hi'))}
    out = {}
    for s in feats:
        parts = {k: pr[k].get(s) for k in MOM_W}
        sc = wavg(parts, MOM_W)
        if sc is not None:
            out[s] = (round(sc), {k: rnd(v, 0) for k, v in parts.items() if v is not None})
    return out


# ---------------------------------------------------------------- fundamentals
FKEYS = {'pe': 'trailingPE', 'pb': 'priceToBook', 'roe': 'returnOnEquity', 'roa': 'returnOnAssets',
         'pm': 'profitMargins', 'rg': 'revenueGrowth', 'eg': 'earningsGrowth', 'de': 'debtToEquity',
         'cr': 'currentRatio', 'dy': 'dividendYield', 'mc': 'marketCap', 'beta': 'beta',
         'ins': 'heldPercentInsiders', 'rm': 'recommendationMean', 'na': 'numberOfAnalystOpinions',
         'tg': 'targetMeanPrice', 'name': 'longName', 'ysec': 'sector'}
TEXT_KEYS = {'name', 'ysec'}


def fetch_info(ticker):
    for i in range(2):
        try:
            inf = yf.Ticker(ticker).info or {}
            if inf.get('marketCap') or inf.get('trailingPE') or inf.get('longName'):
                d = {k: (inf.get(v) if k in TEXT_KEYS else fnum(inf.get(v))) for k, v in FKEYS.items()}
                if d.get('dy') is not None and d['dy'] < 0.1:   # older yfinance gives a fraction
                    d['dy'] = d['dy'] * 100
                return d
        except Exception:
            time.sleep(2 + 3 * i)
    return None


def refresh_fundamentals(order, tickers):
    cache = jload(CACHE / 'fund.json', {})
    stale = lambda s: s not in cache or (NOW.timestamp() - cache[s].get('t', 0)) > 6 * 86400
    todo = [s for s in order if stale(s)][:FUND_BUDGET]
    log(f'fundamentals: {len(todo)} to refresh, {len(cache)} cached')
    done = 0

    def one(s):
        return s, fetch_info(tickers[s])

    with ThreadPoolExecutor(4) as ex:
        for s, d in ex.map(one, todo):
            if d:
                cache[s] = {'t': NOW.timestamp(), 'd': d}
                done += 1
            if not time_ok(0.6):
                break
    jsave(CACHE / 'fund.json', cache)
    STATUS['fundamentals'] = f'refreshed {done}, total {len(cache)}'
    return {s: v['d'] for s, v in cache.items()}


F_W = {'q': .35, 'g': .25, 's': .20, 'v': .20}


def fundamental_scores(F, U):
    groups = {}
    for s in F:
        groups.setdefault((U.get(s) or {}).get('sec') or F[s].get('ysec') or 'Other', []).append(s)

    def ranked(field, higher=True, ok=lambda v: v is not None):
        res = {}
        allv = {s: (F[s].get(field) if ok(F[s].get(field)) else None) for s in F}
        whole = prank(allv, higher)
        for g, syms in groups.items():
            if len(syms) >= 8:
                r = prank({s: allv[s] for s in syms}, higher)
            else:
                r = whole
            for s in syms:
                if s in r:
                    res[s] = r[s]
        return res

    pos = lambda v: v is not None and v > 0
    R = {'roe': ranked('roe'), 'roa': ranked('roa'), 'pm': ranked('pm'), 'rg': ranked('rg'),
         'eg': ranked('eg'), 'de': ranked('de', False), 'cr': ranked('cr'),
         'pe': ranked('pe', False, pos), 'pb': ranked('pb', False, pos)}
    mean = lambda xs: (sum(x for x in xs if x is not None) / len([x for x in xs if x is not None])) if any(
        x is not None for x in xs) else None
    out = {}
    for s, d in F.items():
        g = lambda k: R[k].get(s)
        parts = {'q': mean([g('roe'), g('pm'), g('roa')]), 'g': mean([g('rg'), g('eg')]),
                 's': mean([g('de'), g('cr')]), 'v': mean([g('pe'), g('pb')])}
        if d.get('pe') is not None and d['pe'] <= 0:
            parts['v'] = 10.0  # loss-making
        if sum(v is not None for v in parts.values()) >= 2:
            out[s] = (round(wavg(parts, F_W)), {k: rnd(v, 0) for k, v in parts.items() if v is not None})
    return out


def analyst_view(d, px):
    rm = d.get('rm')
    if rm is None:
        return None
    na = int(d.get('na') or 0)
    label = 'Strong buy' if rm <= 1.8 else 'Buy' if rm <= 2.4 else 'Hold' if rm <= 3.0 else 'Underperform' if rm <= 3.6 else 'Sell'
    up = (d['tg'] / px - 1) * 100 if d.get('tg') and px else None
    return {'rm': rnd(rm, 2), 'rk': label, 'na': na, 'tg': rnd(d.get('tg'), 1), 'up': rnd(up, 1)}


def fund_flags(d, sec):
    f = []
    fin = bool(re.search(r'financ|bank', sec or '', re.I))
    if d.get('pe') is not None and d['pe'] <= 0:
        f.append('Loss-making in the last 12 months')
    if not fin and d.get('de') is not None and d['de'] > 200:
        f.append(f"High debt: debt/equity {d['de'] / 100:.1f}x")
    if d.get('eg') is not None and d['eg'] < -0.3:
        f.append(f"Profit down {abs(d['eg']) * 100:.0f}% year on year")
    if d.get('rg') is not None and d['rg'] < -0.15:
        f.append(f"Sales down {abs(d['rg']) * 100:.0f}% year on year")
    return f


def cap_from_mc(mc):
    if not mc:
        return 'Unknown'
    cr = mc / 1e7
    return 'Large' if cr >= 100000 else 'Mid' if cr >= 33000 else 'Small'


# ---------------------------------------------------------------- events
class NSE:
    def __init__(self):
        self.s = requests.Session()
        self.ok = None
        self.fails = 0

    def j(self, path):
        if self.ok is None:
            try:
                self.s.get('https://www.nseindia.com/', headers=UA, timeout=15)
                self.ok = True
            except Exception:
                self.ok = False
        if not self.ok or self.fails >= 3:
            return None
        try:
            r = self.s.get('https://www.nseindia.com/api/' + path, timeout=15,
                           headers={**UA, 'Accept': 'application/json', 'Referer': 'https://www.nseindia.com/'})
            if r.status_code != 200:
                raise RuntimeError(r.status_code)
            self.fails = 0
            return r.json()
        except Exception:
            self.fails += 1
            return None


def pdate(s):
    for f in ('%d-%b-%Y', '%d-%m-%Y', '%Y-%m-%d', '%d %b %Y'):
        try:
            return dt.datetime.strptime(str(s).strip()[:11], f).date()
        except Exception:
            pass
    try:
        return pd.Timestamp(s).date()
    except Exception:
        return None


def classify(text):
    t = (text or '').lower()
    for k, v in (('bonus', 'Bonus'), ('split', 'Split'), ('sub-division', 'Split'), ('buy back', 'Buyback'),
                 ('buyback', 'Buyback'), ('rights', 'Rights'), ('dividend', 'Dividend'),
                 ('annual general', 'AGM'), ('agm', 'AGM'), ('financial result', 'Results'), ('results', 'Results')):
        if k in t:
            return v
    return 'Board meeting'


def stock_events(sym, ticker, nse):
    ev = []
    lo, hi = TODAY - dt.timedelta(days=60), TODAY + dt.timedelta(days=150)
    tk = yf.Ticker(ticker)
    try:
        cal = tk.calendar
        if isinstance(cal, dict):
            ed = cal.get('Earnings Date')
            for d in (ed if isinstance(ed, (list, tuple)) else [ed] if ed else []):
                d = pdate(d)
                if d:
                    ev.append((d, 'Results', 'Quarterly results (expected)', 'Yahoo'))
            if cal.get('Ex-Dividend Date'):
                d = pdate(cal['Ex-Dividend Date'])
                if d:
                    ev.append((d, 'Dividend', 'Ex-dividend date', 'Yahoo'))
    except Exception:
        pass
    try:
        a = tk.actions
        if a is not None and len(a):
            for idx, row in a.iterrows():
                d = idx.date()
                if d < lo:
                    continue
                if row.get('Dividends', 0):
                    ev.append((d, 'Dividend', f"Dividend ₹{row['Dividends']:.2f}/share (ex-date)", 'Yahoo'))
                if row.get('Stock Splits', 0):
                    ev.append((d, 'Split', f"Split/bonus ratio {row['Stock Splits']:g} : 1", 'Yahoo'))
    except Exception:
        pass
    j = nse.j(f'corporate-board-meetings?index=equities&symbol={requests.utils.quote(sym)}')
    for m in (j if isinstance(j, list) else []):
        d = pdate(m.get('bm_date'))
        if d:
            txt = (m.get('bm_purpose') or m.get('bm_desc') or 'Board meeting').strip()
            ev.append((d, classify(txt) if 'result' in txt.lower() else 'Board meeting', txt[:140], 'NSE'))
    j = nse.j(f'corporates-corporateActions?index=equities&symbol={requests.utils.quote(sym)}')
    for m in (j if isinstance(j, list) else []):
        d = pdate(m.get('exDate'))
        if d:
            txt = (m.get('subject') or '').strip()
            ev.append((d, classify(txt), txt[:140] + ' (ex-date)', 'NSE'))
    seen, out = set(), []
    for d, t, x, src in sorted(ev, key=lambda e: (e[0], e[3] != 'NSE')):
        if not (lo <= d <= hi):
            continue
        key = (d, t)
        if key in seen:
            continue
        seen.add(key)
        out.append([str(d), t, x, src])
    return out


# ---------------------------------------------------------------- news
POS = ['order win', 'wins order', 'bags order', 'bags ', 'record high', 'record profit', 'profit rises', 'profit jumps',
       'profit up', 'upgrade', 'buyback', 'bonus', 'beats', 'expansion', 'acquires', 'approval', 'raises target',
       'strong growth', 'surges', 'rallies', 'top gainer', 'hits 52-week high', 'target price raised']
NEG = ['fraud', 'raid', 'downgrade', 'loss widens', 'net loss', 'profit falls', 'profit drops', 'profit declines',
       'misses', 'resign', 'penalty', 'fined', 'sebi order', 'probe', 'investigation', 'default', 'pledge', 'plunge',
       'crash', 'slump', 'lawsuit', 'ban', 'recall', 'tax demand', 'gst notice', 'show cause', 'cut target',
       'top loser', 'insolvency', '52-week low', 'target price cut', 'downgraded']
RED = ['fraud', 'raid', 'sebi order', 'probe', 'investigation', 'default', 'auditor resign', 'insolvency',
       'forensic', 'pledge', 'show cause', 'tax demand']


def google_news(query, keep_days=21, limit=8):
    url = ('https://news.google.com/rss/search?q=' + requests.utils.quote(query) +
           '&hl=en-IN&gl=IN&ceid=IN:en')
    r = get(url, tries=2)
    root = ET.fromstring(r.content)
    items = []
    for it in root.iter('item'):
        title = html.unescape(it.findtext('title') or '').strip()
        link = it.findtext('link') or ''
        src_el = it.find('source')
        src = src_el.text if src_el is not None else ''
        try:
            d = email.utils.parsedate_to_datetime(it.findtext('pubDate')).astimezone(IST).date()
        except Exception:
            continue
        if (TODAY - d).days > keep_days:
            continue
        if src and title.endswith(' - ' + src):
            title = title[: -len(src) - 3]
        tl = title.lower()
        s = (1 if any(k in tl for k in POS) else 0) - (1 if any(k in tl for k in NEG) else 0)
        items.append({'t': title[:170], 'd': str(d), 'u': link, 'src': src, 's': s,
                      'red': [k for k in RED if k in tl]})
    items.sort(key=lambda x: x['d'], reverse=True)
    out, seen = [], set()
    for i in items:
        k = nname(i['t'])[:60]
        if k not in seen:
            seen.add(k)
            out.append(i)
    return out[:limit]


def short_name(n):
    n = re.sub(r'\b(Limited|Ltd\.?|Corporation|Company)\b', '', n or '', flags=re.I)
    return re.sub(r'\s+', ' ', n).strip(' .,&')


# ---------------------------------------------------------------- mutual funds
def mf_series(code):
    r = get(f'https://api.mfapi.in/mf/{code}').json()
    meta = r.get('meta') or {}
    pts = {}
    for x in r.get('data') or []:
        try:
            v = float(x['nav'])
            if v > 0:
                pts[pd.Timestamp(dt.datetime.strptime(x['date'], '%d-%m-%Y'))] = v
        except Exception:
            pass
    return meta, pd.Series(pts).sort_index()


def mf_metrics(s, nifty):
    s = s[~s.index.duplicated()]
    last = s.index[-1]

    def at(series, d):
        x = series[series.index <= d]
        return float(x.iloc[-1]) if len(x) else None

    def ret(days, series=s):
        a = at(series, last - pd.Timedelta(days=days))
        if a is None or series.index[0] > last - pd.Timedelta(days=days - 7):
            return None
        r = float(series.iloc[-1]) / a - 1
        return (1 + r) ** (365 / days) - 1 if days > 365 else r

    r1, r6, r3, r5 = ret(365), ret(182), ret(1095), ret(1826)
    n1 = ret(365, nifty) if nifty is not None and len(nifty) else None
    y3 = s[s.index >= last - pd.Timedelta(days=1095)]
    mdd = float((y3 / y3.cummax() - 1).min()) if len(y3) > 20 else None
    sma200 = s.iloc[-200:].mean() if len(s) >= 200 else None
    d200 = float(s.iloc[-1] / sma200 - 1) if sma200 else None
    y1 = s[s.index >= last - pd.Timedelta(days=365)]
    hi = float(s.iloc[-1] / y1.max() - 1) if len(y1) else None
    cons = None
    if nifty is not None and len(nifty) > 300:
        wins = tot = 0
        for k in range(0, 36):
            end = last - pd.DateOffset(months=k)
            st = end - pd.Timedelta(days=365)
            a, b, na_, nb = at(s, st), at(s, end), at(nifty, st), at(nifty, end)
            if None in (a, b, na_, nb) or s.index[0] > st:
                continue
            tot += 1
            wins += (b / a) > (nb / na_)
        cons = wins / tot * 100 if tot >= 6 else None
    parts = {
        'vsN': clip(50 + ((r1 or 0) - (n1 or 0)) * 250) if r1 is not None else None,
        'r6': clip(50 + r6 * 300) if r6 is not None else None,
        'tr': clip((70 if d200 > 0 else 30) + d200 * 200) if d200 is not None else None,
        'hi': clip(100 + hi * 300) if hi is not None else None,
    }
    m = wavg(parts, {'vsN': .3, 'r6': .25, 'tr': .25, 'hi': .2})
    mx = {'r1': rnd(r1 * 100 if r1 is not None else None), 'r3': rnd(r3 * 100 if r3 is not None else None),
          'r5': rnd(r5 * 100 if r5 is not None else None), 'mdd': rnd(mdd * 100 if mdd is not None else None),
          'cons': rnd(cons, 0), 'n1': rnd(n1 * 100 if n1 is not None else None)}
    return (round(m) if m is not None else None), {k: rnd(v, 0) for k, v in parts.items() if v is not None}, mx, cons, mdd


def find_holdings_list(obj):
    best = [None]
    wkeys = ('corpus_per', 'corpusPer', 'holding_percentage', 'holdingPercentage', 'weight', 'allocation', 'percentage')
    nkeys = ('company_name', 'companyName', 'stock_name', 'instrument_name', 'holding_name', 'name')

    def walk(x):
        if isinstance(x, list) and len(x) >= 3 and all(isinstance(i, dict) for i in x[:3]):
            keys = set(x[0].keys())
            if keys & set(wkeys) and keys & set(nkeys):
                if best[0] is None or len(x) > len(best[0]):
                    best[0] = x
        if isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(obj)
    if not best[0]:
        return None
    out = []
    for d in best[0]:
        name = next((d[k] for k in nkeys if d.get(k)), None)
        w = next((fnum(d[k]) for k in wkeys if d.get(k) is not None), None)
        sec = next((d[k] for k in ('sector_name', 'sectorName', 'sector') if d.get(k)), '')
        nat = next((d[k] for k in ('nature_name', 'natureName', 'instrument_type', 'asset_type') if d.get(k)), '')
        if name and w and w > 0:
            out.append({'n': str(name).strip(), 'w': w, 'sec': str(sec), 'nat': str(nat)})
    return out or None


def groww_holdings(scheme_name):
    q = re.sub(r'\b(direct|regular|plan|growth|option|idcw|dividend|payout|reinvestment)\b', ' ', scheme_name, flags=re.I)
    q = re.sub(r'[^A-Za-z0-9& ]+', ' ', q)
    q = re.sub(r'\s+', ' ', q).strip()
    sid = None
    try:
        j = get('https://groww.in/v1/api/search/v1/entity?app=false&entity_type=scheme&page=0&size=10&q=' +
                requests.utils.quote(q), headers={'Accept': 'application/json'}, tries=2).json()
        cands = j.get('content') or (j.get('data') or {}).get('content') or []
        cands = [c for c in cands if c.get('search_id')]

        def sc(c):
            sidc = c['search_id'].lower()
            return ('direct' in sidc) * 2 + ('growth' in sidc) + difflib.SequenceMatcher(
                None, nname(q), nname(c.get('title') or sidc.replace('-', ' '))).ratio() * 3

        if cands:
            sid = max(cands, key=sc)['search_id']
    except Exception as e:
        log('  groww search failed:', type(e).__name__)
    if not sid:
        return None
    for url in (f'https://groww.in/v1/api/data/mf/web/v4/scheme/search/{sid}',
                f'https://groww.in/v1/api/data/mf/web/v3/scheme/search/{sid}',
                f'https://groww.in/v1/api/data/mf/web/v2/scheme/search/{sid}',
                f'https://groww.in/mutual-funds/{sid}'):
        try:
            r = get(url, tries=1)
            if '/mutual-funds/' in url:
                m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
                if not m:
                    continue
                data = json.loads(m.group(1))
            else:
                data = r.json()
            items = find_holdings_list(data)
            if items and len(items) >= 3:
                return items
        except Exception:
            continue
    return None


def manual_holdings(code):
    p = ROOT / 'engine' / 'mf_holdings' / f'{code}.csv'
    if not p.exists():
        return None
    df = pd.read_csv(p)
    cols = {c.lower().strip(): c for c in df.columns}
    n, w = cols.get('name'), cols.get('weight')
    if not n or not w:
        return None
    sec = cols.get('sector')
    return [{'n': str(r[n]), 'w': float(r[w]), 'sec': str(r[sec]) if sec else '', 'nat': ''}
            for _, r in df.iterrows() if fnum(r[w])]


def ai_holdings(scheme_name):
    key = os.environ.get('ANTHROPIC_API_KEY')
    if not key:
        return None
    prompt = (f'Find the latest monthly portfolio disclosure of the Indian mutual fund "{scheme_name}". '
              'Reply with ONLY this JSON and nothing else: {"asof":"YYYY-MM-DD","holdings":[{"name":"company",'
              '"weight":percent_of_net_assets,"sector":"sector"}]} listing the top 40 holdings '
              '(all of them if fewer), including cash/debt lines if they are in the top 40.')
    body = {'model': os.environ.get('AI_MODEL', 'claude-sonnet-5-5'), 'max_tokens': 4000,
            'messages': [{'role': 'user', 'content': prompt}],
            'tools': [{'type': 'web_search_20250305', 'name': 'web_search', 'max_uses': 4}]}
    try:
        r = requests.post('https://api.anthropic.com/v1/messages', json=body, timeout=240,
                          headers={'x-api-key': key, 'anthropic-version': '2023-06-01',
                                   'content-type': 'application/json'})
        txt = ''.join(b.get('text', '') for b in r.json().get('content', []) if b.get('type') == 'text')
        m = re.search(r'\{.*\}', txt, re.S)
        d = json.loads(m.group(0))
        items = [{'n': h['name'], 'w': float(h['weight']), 'sec': h.get('sector', ''), 'nat': ''}
                 for h in d.get('holdings', []) if h.get('name') and fnum(h.get('weight'))]
        return items if len(items) >= 3 else None
    except Exception as e:
        log('  AI holdings failed:', type(e).__name__)
        return None


NON_EQ = re.compile(r'treps|t-?bill|cblo|reverse repo|repo\b|net current|cash|margin|government of india|'
                    r'gsec|g-sec|sdl\b|state development|debenture|ncd\b|bond|certificate of deposit|commercial paper|'
                    r'treasury|deposit|futures|mutual fund|etf\b|units of', re.I)


def map_holdings(items, U, name_idx, namemap):
    out = []
    for it in sorted(items, key=lambda i: -i['w'])[:80]:
        n = it['n']
        key = nname(n)
        sym = namemap.get(key)
        if sym is None and key not in namemap:
            sym = name_idx.get(key)
            if not sym:
                m = difflib.get_close_matches(key, list(name_idx.keys()), n=1, cutoff=0.88)
                sym = name_idx[m[0]] if m else None
            namemap[key] = sym
        nat = (it.get('nat') or '').lower()
        if sym and sym in U:
            out.append([n, sym, U[sym]['sec'], U[sym]['cap'], round(it['w'], 2)])
        elif NON_EQ.search(n) or any(k in nat for k in ('debt', 'cash', 'gold', 'silver', 'others', 'reit')):
            out.append([n, None, 'Debt, cash & other', 'Debt/Cash', round(it['w'], 2)])
        else:
            out.append([n, None, it.get('sec') or 'Other', 'Unknown', round(it['w'], 2)])
    return out


# ---------------------------------------------------------------- main
def main():
    watch_st, watch_mf = load_watch()
    U = load_universe()
    for s, ex in watch_st.items():
        U.setdefault(s, {'n': s, 'sec': 'Other', 'cap': 'Unknown', 'extra': True})
    exch = {s: watch_st.get(s, 'NSE') for s in U}
    tickers = {s: yticker(s, exch[s]) for s in U}

    # prices + momentum
    log('downloading prices for', len(tickers), 'stocks')
    P = download_prices(list(tickers.values()) + ['^NSEI'])
    nifty = P.get('^NSEI')
    feats = {s: mom_features(P[t]) for s, t in tickers.items() if t in P}
    MS = momentum_scores(feats)

    # fundamentals (watch list first, then oldest)
    fcache = jload(CACHE / 'fund.json', {})
    order = list(watch_st) + sorted([s for s in U if s not in watch_st],
                                    key=lambda s: fcache.get(s, {}).get('t', 0))
    F = {s: d for s, d in refresh_fundamentals(order, tickers).items() if s in U}
    FS = fundamental_scores(F, U)

    # stocks block
    stocks = {}
    for s, u in U.items():
        f = feats.get(s, {})
        d = F.get(s, {})
        cap = u['cap'] if u['cap'] != 'Unknown' else cap_from_mc(d.get('mc'))
        if u.get('extra') and d.get('name'):
            u['n'] = d['name']
        if u.get('extra') and d.get('ysec'):
            u['sec'] = d['ysec']
        row = {'n': short_name(u['n']), 'sec': u['sec'], 'cap': cap,
               'px': rnd(f.get('px'), 2), 'chg': rnd(f['chg'] * 100 if f.get('chg') is not None else None, 2)}
        if s in MS:
            row['m'], row['mp'] = MS[s]
        if f:
            row['mx'] = {'r1y': rnd(f['r1y'] * 100 if f.get('r1y') is not None else None),
                         'r3y': rnd(f['r3y'] * 100 if f.get('r3y') is not None else None),
                         'vol': rnd(f['vol'] * 100 if f.get('vol') is not None else None),
                         'hi': rnd(f['hi'] * 100 if f.get('hi') is not None else None)}
        if s in FS:
            row['f'], row['fp'] = FS[s]
        if d:
            row['fd'] = {'pe': rnd(d.get('pe')), 'pb': rnd(d.get('pb')),
                         'roe': rnd(d['roe'] * 100 if d.get('roe') is not None else None),
                         'pm': rnd(d['pm'] * 100 if d.get('pm') is not None else None),
                         'rg': rnd(d['rg'] * 100 if d.get('rg') is not None else None),
                         'eg': rnd(d['eg'] * 100 if d.get('eg') is not None else None),
                         'de': rnd(d['de'] / 100 if d.get('de') is not None else None, 2),
                         'dy': rnd(d.get('dy'), 2), 'mc': rnd(d['mc'] / 1e7 if d.get('mc') else None, 0),
                         'ins': rnd(d['ins'] * 100 if d.get('ins') is not None else None)}
            av = analyst_view(d, f.get('px'))
            if av:
                row['an'] = av
            fl = fund_flags(d, u['sec'])
            if fl:
                row['flags'] = fl
        stocks[s] = row

    # events + news for the watch list
    ev, news = {}, {}
    nse = NSE()
    focus = list(watch_st)
    log('events and news for', len(focus), 'stocks')
    for s in focus:
        if not time_ok(0.85):
            STATUS['events'] = 'stopped early (time limit)'
            break
        try:
            ev[s] = stock_events(s, tickers[s], nse)
        except Exception as e:
            log('  events failed', s, type(e).__name__)
        try:
            nm = short_name(stocks.get(s, {}).get('n') or s)
            news[s] = google_news(f'"{nm}" share OR stock OR results')
            red = [n for n in news[s] if n['red']]
            if red:
                stocks[s].setdefault('flags', []).append('Red-flag news: ' + red[0]['t'][:90])
        except Exception as e:
            log('  news failed', s, type(e).__name__)
        time.sleep(0.4)
    STATUS.setdefault('events', f'{sum(len(v) for v in ev.values())} events · NSE ' +
                      ('ok' if nse.ok and nse.fails < 3 else 'unavailable'))
    STATUS['news'] = f'{sum(len(v) for v in news.values())} headlines'
    mkt = {}
    try:
        mkt['news'] = google_news('Sensex Nifty stock market today', keep_days=3, limit=8)
    except Exception:
        pass

    # mutual funds
    mfs = {}
    hcache = jload(CACHE / 'mf_holdings.json', {})
    namemap = jload(CACHE / 'namemap.json', {})
    name_idx = {nname(u['n']): s for s, u in U.items()}
    nifty_s = None
    if nifty is not None:
        nifty_s = nifty.copy()
        nifty_s.index = pd.to_datetime(nifty_s.index)
        if nifty_s.index.tz is not None:
            nifty_s.index = nifty_s.index.tz_convert(None)
    for code in watch_mf:
        try:
            meta, s = mf_series(code)
            if len(s) < 30:
                continue
            name = meta.get('scheme_name') or code
            row = {'n': name, 'cat': meta.get('scheme_category', ''), 'amc': meta.get('fund_house', '')}
            m, mp, mx, cons, mdd = mf_metrics(s, nifty_s)
            if m is not None:
                row['m'], row['mp'] = m, mp
            row['mx'] = mx
            hc = hcache.get(code)
            fresh = hc and (NOW.timestamp() - hc.get('t', 0)) < 20 * 86400
            if not fresh and time_ok(0.9):
                items, src = manual_holdings(code), 'your file'
                if not items:
                    items, src = groww_holdings(name), 'Groww'
                if not items and (not hc or NOW.timestamp() - hc.get('t', 0) > 25 * 86400):
                    items, src = ai_holdings(name), 'AI search'
                if items:
                    hc = {'t': NOW.timestamp(), 'src': src, 'items': items}
                    hcache[code] = hc
                log(f'  fund {code}: holdings {"from " + src if items else "not found"}')
            if hc:
                mapped = map_holdings(hc['items'], U, name_idx, namemap)
                row['hold'] = {'asof': dt.datetime.fromtimestamp(hc['t'], IST).date().isoformat(),
                               'src': hc['src'], 'items': mapped}
                eqw = [(i[4], stocks.get(i[1], {}).get('f')) for i in mapped if i[1]]
                eqw = [(w, f) for w, f in eqw if f is not None]
                lt = sum(w * f for w, f in eqw) / sum(w for w, _ in eqw) if eqw else None
                fp = {'hold': rnd(lt, 0), 'cons': rnd(cons, 0),
                      'dd': rnd(clip(100 + mdd * 200), 0) if mdd is not None else None}
                fp = {k: v for k, v in fp.items() if v is not None}
                fsc = wavg(fp, {'hold': .55, 'cons': .3, 'dd': .15})
                if fsc is not None and 'hold' in fp:
                    row['f'], row['fp'] = round(fsc), fp
            mfs[code] = row
        except Exception as e:
            log('  fund failed', code, type(e).__name__, e)
    jsave(CACHE / 'mf_holdings.json', hcache)
    jsave(CACHE / 'namemap.json', namemap)
    STATUS['funds'] = f"{len(mfs)} of {len(watch_mf)} · holdings for {sum('hold' in v for v in mfs.values())}"

    ix = {}
    if nifty is not None:
        f = mom_features(nifty)
        ix['nifty'] = {'px': rnd(f['px'], 1), 'r1y': rnd(f['r1y'] * 100 if f['r1y'] is not None else None),
                       'd200': rnd(f['d200'] * 100 if f['d200'] is not None else None),
                       'hi': rnd(f['hi'] * 100, 1)}

    out = {'v': 1, 'at': NOW.isoformat(), 'day': str(TODAY), 'secs': round(time.time() - START),
           'status': STATUS, 'ix': ix, 'mkt': mkt, 'stocks': stocks, 'ev': ev, 'news': news, 'mfs': mfs}
    jsave(DATA / 'engine.json', out)
    log('done:', json.dumps(STATUS))


if __name__ == '__main__':
    main()
