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
import os, re, io, json, types, time, math, html, difflib, datetime as dt, email.utils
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
    STATUS['watch'] = 'loaded' if (stocks or mfs) else 'empty'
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


VOL = {}
DIVS = {}
BM_DIV = {}


def download_prices(tickers):
    out = {}
    for i in range(0, len(tickers), 80):
        chunk = tickers[i:i + 80]
        try:
            df = yf.download(chunk, period='5y', interval='1d', group_by='ticker',
                             auto_adjust=True, actions=True, threads=True, progress=False)
        except Exception as e:
            log('price download failed for a chunk:', e)
            continue
        for t in chunk:
            try:
                sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
                c = sub['Close'].dropna()
                if len(c) > 60:
                    out[t] = c
                    try:
                        VOL[t] = sub['Volume'].reindex(c.index)
                    except Exception:
                        pass
                    try:
                        dv = sub['Dividends'].dropna()
                        dv = dv[dv > 0]
                        if len(dv):
                            DIVS[t] = dv
                    except Exception:
                        pass
            except Exception:
                pass
    STATUS['prices'] = f'{len(out)} of {len(tickers)}'
    return out


def mom_features(c, vol=None):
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
        'r12': ret(252, 21), 'r6': ret(126), 'r3m': ret(63), 'r1y': ret(252), 'r3y': r3y, 'r1w': ret(5), 'r1m': ret(21),
        'd200': (last / sma200 - 1) if sma200 else None, 'hi': last / hi - 1,
        'vol': float(lr.std() * math.sqrt(252)) if len(lr) > 30 else None,
        'px': float(last), 'chg': float(p[-1] / p[-2] - 1) if n > 1 else None,
        'sr': sr_calc(p, vol.values if vol is not None and len(vol) == len(p) else None),
    }


# ---------------------------------------------------------------- support / resistance and verdict
def sr_calc(p, vol=None):
    """Support / resistance v2: weekly turning points count double, daily ones once, and a turning point on
    heavy volume (1.5x normal or more) counts once more. Levels within 2% are merged."""
    raw = [float(x) for x in p]
    keep = [i for i, x in enumerate(raw) if x == x]
    p = [raw[i] for i in keep][-260:]
    v = None
    if vol is not None and len(vol) == len(raw):
        v = [float(vol[i]) if vol[i] == vol[i] else 0.0 for i in keep][-260:]
    n = len(p)
    if n < 60:
        return None
    px = p[-1]
    med = sorted(x for x in v if x > 0)[len([x for x in v if x > 0]) // 2] if v and any(x > 0 for x in v) else None
    piv = []  # (price, index, weight, heavy volume)
    k = 5
    for i in range(k, n - k):
        w = p[i - k:i + k + 1]
        if p[i] == max(w) or p[i] == min(w):
            hv = bool(med and sum(v[max(0, i - 2):i + 3]) / len(v[max(0, i - 2):i + 3]) >= 1.5 * med)
            piv.append((p[i], i, 1 + hv, hv))
    wk = list(range(n - 1, -1, -5))[::-1]  # weekly closes
    pw = [p[i] for i in wk]
    for j in range(2, len(pw) - 2):
        w = pw[j - 2:j + 3]
        if pw[j] == max(w) or pw[j] == min(w):
            piv.append((pw[j], wk[j], 2, False))
    hi52, lo52 = max(p[-250:]), min(p[-250:])
    piv += [(hi52, n - 1 - p[::-1].index(hi52), 2, False), (lo52, n - 1 - p[::-1].index(lo52), 2, False)]
    piv.sort()
    groups = []
    for q in piv:
        if groups and abs(q[0] / (sum(x[0] for x in groups[-1]) / len(groups[-1])) - 1) <= 0.02:
            groups[-1].append(q)
        else:
            groups.append([q])
    lv = []
    for g in groups:
        m = sum(x[0] for x in g) / len(g)
        st = sum(x[2] for x in g)
        last = max(x[1] for x in g)
        ext = any(abs(x[0] - hi52) < 1e-9 or abs(x[0] - lo52) < 1e-9 for x in g)
        if st >= 3 or n - 1 - last <= 120 or ext:
            lv.append((m, st, any(x[3] for x in g)))
    ch = [abs(p[i] / p[i - 1] - 1) * 100 for i in range(n - 20, n)]
    band = max(2.0, 2 * sum(ch) / len(ch))
    sup = sorted([x for x in lv if x[0] < px * 0.997], key=lambda x: -x[0])
    res = sorted([x for x in lv if x[0] > px * 1.003], key=lambda x: x[0])
    d50 = sum(p[-50:]) / 50
    d200 = sum(p[-200:]) / 200 if n >= 200 else None
    g = l = 0.0
    for i in range(n - 14, n):
        d = p[i] - p[i - 1]
        g, l = (g + d, l) if d > 0 else (g, l - d)
    rsi = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return {'px': px, 's1': sup[0][0] if sup else None, 's2': sup[1][0] if len(sup) > 1 else None,
            'r1': res[0][0] if res else None, 'r2': res[1][0] if len(res) > 1 else None,
            's1s': sup[0][1] if sup else 0, 'r1s': res[0][1] if res else 0, 's1hv': bool(sup and sup[0][2]), 'r1hv': bool(res and res[0][2]),
            'band': band, 'hi52': hi52, 'lo52': lo52, 'd50': d50, 'd200': d200, 'rsi': rsi, 'n': n}


AN_PTS = {'Strong buy': 25, 'Buy': 15, 'Hold': 0, 'Underperform': -15, 'Sell': -25}


def verdict_lite(sr, f, m, an, eg=None, sec=0):
    """Same rules as the app: quality 45%, trend 40%, analysts/valuation 15%, then where the price sits."""
    if not sr:
        return None
    have = sum(x is not None for x in (f, m, an))
    a = 50.0
    if an:
        a += AN_PTS.get(an.get('rk'), 0) + max(-20, min(30, an.get('up') or 0)) * 0.5
    a = max(0, min(100, a))
    tr = m if m is not None else 50
    if sr['d200']:
        tr += 8 if sr['px'] > sr['d200'] else -12
    tr += 5 if sec > 3 else -5 if sec < -3 else 0  # sector beating / lagging the Nifty over 6 months
    q = f if f is not None else 50
    if eg is not None:  # earnings momentum: profit growth vs last year
        q += 5 if eg >= 25 else -5 if eg < 0 else 0
    sc = round(0.45 * max(0, min(100, q)) + 0.40 * max(0, min(100, tr)) + 0.15 * a)
    px, b = sr['px'], sr['band']
    at_top = (sr['r1'] is None and px >= sr['hi52'] * (1 - b / 100)) or (sr['r1'] is not None and (sr['r1'] / px - 1) * 100 <= b)
    at_sup = sr['s1'] is not None and (px / sr['s1'] - 1) * 100 <= b
    if at_top and at_sup and sr['r1'] is not None:  # squeezed between the two: the nearer level decides
        if (px / sr['s1'] - 1) <= (sr['r1'] / px - 1):
            at_top = False
        else:
            at_sup = False
    over = sr['rsi'] > 72 or (px / sr['d50'] - 1) > 0.12
    broke = sr['d200'] is not None and px < sr['d200'] * 0.97
    if sc < 35:  # backtest: 'price below 200-day' alone did not predict further falls
        v = 'Sell'
    elif sc >= 65:
        v = 'Buy on dip' if at_top or over else 'Buy' if at_sup else 'Accumulate'
    elif sc >= 50:
        v = 'Accumulate' if at_sup and not over else 'Hold'
    else:
        v = 'Reduce' if at_top else 'Hold'
    if eg is not None and eg < -20 and v in ('Buy', 'Accumulate', 'Buy in parts'):
        v = 'Hold'
    conf = 'H' if have == 3 and sr['n'] >= 200 else 'M' if have >= 2 else 'L'
    return {'v': v, 'sc': sc, 'c': conf, 's1': rnd(sr['s1'], 2), 's2': rnd(sr['s2'], 2), 'r1': rnd(sr['r1'], 2), 'r2': rnd(sr['r2'], 2),
            'b': rnd(b, 1), 'top': at_top, 'sup': at_sup, 's1s': sr.get('s1s', 0), 'r1s': sr.get('r1s', 0), 's1hv': sr.get('s1hv', False)}


def backtest(P, tickers, nifty, stocks, U=None):
    """5-year replay of the verdict rules, every 3 weeks: what would the verdict have been, and how did the stock
    do against the Nifty over the next 3 months. Uses only prices and volume known on each date (no business
    scores or analyst views, so no hindsight), and splits results by the market mood on that date."""
    if nifty is None or len(nifty) < 340:
        return None
    idx = nifty.index
    cols = {s: P[t].reindex(idx).ffill() for s, t in tickers.items() if t in P and s in stocks}
    if not cols:
        return None
    C = pd.DataFrame(cols)
    VV = pd.DataFrame({s: VOL[tickers[s]].reindex(idx) for s in C.columns if tickers[s] in VOL})
    N = nifty.values.astype(float)
    n = len(idx)
    H = 63
    res = {}
    def add(key, ex):
        r = res.setdefault(key, [0, 0.0, 0])
        r[0] += 1
        r[1] += ex
        r[2] += ex > 0
    dates = list(range(260, n - H, 15))
    used = 0
    for t in dates:
        if not time_ok(0.7):
            break
        feats = {}
        for s in C.columns:
            p = C[s].values[:t + 1]
            ok = ~np.isnan(p)
            p = p[ok]
            if len(p) < 254:
                continue
            vv = VV[s].values[:t + 1][ok] if s in VV else None
            feats[s] = (p, vv, p[-22] / p[-253] - 1, p[-1] / p[-127] - 1, p[-1] / p[-252:].max() - 1, p[-1] / p[-200:].mean() - 1)
        if len(feats) < 50:
            continue
        used += 1
        ranks = []
        for k in range(2, 6):
            order = sorted(feats, key=lambda s: feats[s][k])
            ranks.append({s: i / (len(order) - 1) * 100 for i, s in enumerate(order)})
        _r = sorted(f[3] for f in feats.values())
        nr6 = _r[len(_r) // 2]
        secs = {}
        if U:
            for s, f in feats.items():
                secs.setdefault(U.get(s, {}).get('sec'), []).append(f[3])
        secv = {k: (sorted(L)[len(L) // 2] - nr6) * 100 for k, L in secs.items() if k and len(L) >= 4}
        br = sum(f[5] > 0 for f in feats.values()) / len(feats) * 100
        nd50, nd200 = N[t - 49:t + 1].mean(), N[t - 199:t + 1].mean()
        reg = 'Strong' if N[t] > nd200 and N[t] > nd50 and br >= 55 else 'Weak' if N[t] < nd200 and br < 40 else 'Mixed'
        nf = N[t + H] / N[t] - 1
        for s, f in feats.items():
            m = sum(r[s] for r in ranks) / 4
            sr = sr_calc(list(f[0]), list(f[1]) if f[1] is not None else None)
            v = verdict_lite(sr, None, m, None, None, secv.get(U.get(s, {}).get('sec')) or 0 if U else 0)
            if not v:
                continue
            if reg == 'Weak' and v['v'] == 'Buy':
                v['v'] = 'Buy in parts'
            a, b = C[s].values[t], C[s].values[t + H]
            if not (a > 0 and b > 0):
                continue
            ex = (b / a - 1) - nf
            grp = 'Buy-type' if v['v'] in BUYISH else 'Sell / Reduce' if v['v'] in ('Sell', 'Reduce') else 'Hold'
            sb = 'sc<35' if v['sc'] < 35 else 'sc35-50' if v['sc'] < 50 else 'sc50-65' if v['sc'] < 65 else 'sc65+'
            loc = 'top' if v['top'] else 'sup' if v['sup'] else 'mid'
            for key in (v['v'], 'grp:' + grp, 'reg:' + reg + '|' + grp, 'reg:' + reg + '|all', sb, 'loc:' + loc, sb + '|' + loc):
                add(key, ex)
    if not res:
        return None
    S_ = {v: {'n': r[0], 'ex': rnd(r[1] / r[0] * 100), 'hit': rnd(r[2] / r[0] * 100, 0)} for v, r in res.items()}
    by = {k: x for k, x in S_.items() if not k.startswith(('sc', 'loc:', 'grp:', 'reg:'))}
    grp = {k[4:]: x for k, x in S_.items() if k.startswith('grp:')}
    regs = {}
    for k, x in S_.items():
        if k.startswith('reg:'):
            r, g = k[4:].split('|')
            regs.setdefault(r, {})[g] = x
    STATUS['backtest'] = f"{used} dates over {round((n - 260) / 250, 1)} yrs · " + ', '.join(f"{g} {d['ex']:+.1f}%" for g, d in grp.items())
    return {'from': str(idx[260].date()), 'to': str(idx[min(n - 1, dates[-1] + H)].date()), 'h': '3 months', 'dates': used,
            'by': by, 'grp': grp, 'reg': regs, 'diag': {k: x for k, x in S_.items() if k.startswith(('sc', 'loc:'))},
            'note': 'Prices and volume only, as known on each date (no business scores or analyst views), every 3 weeks. Only today\'s Nifty 500 companies are included, which flatters all results a little.'}


def market_mood(nifty, feats):
    """Nifty trend plus breadth (share of Nifty 500 stocks above their 200-day average)."""
    if nifty is None or len(nifty) < 200:
        return None
    p = [float(x) for x in nifty.values if x == x]
    px, d50, d200 = p[-1], sum(p[-50:]) / 50, sum(p[-200:]) / 200
    above = [f['sr']['px'] > f['sr']['d200'] for f in feats.values() if f.get('sr') and f['sr'].get('d200')]
    br = sum(above) / len(above) * 100 if above else 50
    up = px > d200
    if up and px > d50 and br >= 55:
        lvl, txt = 'Strong', 'Nifty above its 50- and 200-day averages and most stocks rising.'
    elif not up and br < 40:
        lvl, txt = 'Weak', 'Nifty below its 200-day average and most stocks falling: buy in parts, keep stop losses tight.'
    else:
        lvl, txt = 'Mixed', 'Market direction is unclear: be selective.'
    return {'lvl': lvl, 'px': rnd(px, 1), 'd50': rnd(d50, 1), 'd200': rnd(d200, 1), 'br': rnd(br, 0), 'txt': txt}


BUYISH = ('Buy', 'Buy in parts', 'Accumulate', 'Buy on dip')


def journal(stocks, P, tickers, nifty):
    """Live record of the app's own calls: logs each new verdict with date and price, then scores it after
    1, 3 and 6 months against the Nifty using real prices. Nothing is back-filled."""
    J = jload(CACHE / 'journal.json', {'since': str(TODAY), 'last': {}, 'calls': []})
    today = str(TODAY)
    n_now = float(nifty.iloc[-1]) if nifty is not None and len(nifty) else None
    if n_now is None:
        return None
    for s, r in stocks.items():
        v = (r.get('sr') or {}).get('v')
        if not v or J['last'].get(s) == v:
            continue
        J['last'][s] = v
        J['calls'].append({'s': s, 'v': v, 'd': today, 'px': r['px'], 'nx': rnd(n_now, 2)})
    cut = str(TODAY - dt.timedelta(days=400))
    J['calls'] = [c for c in J['calls'] if c['d'] >= cut]
    nidx = nifty.index

    def price_at(ser, d, days):
        try:
            i = ser.index.searchsorted(pd.Timestamp(d)) + days
            return float(ser.iloc[i]) if i < len(ser) else None
        except Exception:
            return None
    agg = {}
    for c in J['calls']:
        ser = P.get(tickers.get(c['s'], ''))
        if ser is None:
            continue
        grp = 'Buy-type' if c['v'] in BUYISH else 'Sell / Reduce' if c['v'] in ('Sell', 'Reduce') else 'Hold'
        for lab, nd in (('1m', 21), ('3m', 63), ('6m', 126)):
            a, b = price_at(ser, c['d'], 0), price_at(ser, c['d'], nd)
            na, nb = price_at(nifty, c['d'], 0), price_at(nifty, c['d'], nd)
            if None in (a, b, na, nb) or a <= 0 or na <= 0:
                continue
            ex = (b / a - 1) - (nb / na - 1)
            for key in (c['v'], grp):
                r = agg.setdefault(key, {}).setdefault(lab, [0, 0.0, 0])
                r[0] += 1
                r[1] += ex
                r[2] += ex > 0
    by = {k: {lab: {'n': r[0], 'ex': rnd(r[1] / r[0] * 100), 'hit': rnd(r[2] / r[0] * 100, 0)} for lab, r in d.items()} for k, d in agg.items()}
    recent = []
    for c in reversed(J['calls']):
        if c['v'] not in BUYISH + ('Sell',) or c['d'] == J['since'] or c['d'] >= today:
            continue
        r = stocks.get(c['s'])
        if not r:
            continue
        ex = (r['px'] / c['px'] - 1 - (n_now / c['nx'] - 1)) * 100 if c.get('nx') else None
        recent.append({'s': c['s'], 'n': r['n'], 'v': c['v'], 'd': c['d'], 'px': c['px'], 'now': r['px'], 'ex': rnd(ex)})
        if len(recent) >= 40:
            break
    jsave(CACHE / 'journal.json', J)
    STATUS['journal'] = f"{len(J['calls'])} calls since {J['since']}"
    n_today = sum(1 for c in J['calls'] if c['d'] == today and c['v'] in BUYISH + ('Sell',))
    return {'since': J['since'], 'by': by, 'recent': recent, 'calls': len(J['calls']), 'today': n_today}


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
         'tg': 'targetMeanPrice', 'name': 'longName', 'ysec': 'sector',
         'pr': 'payoutRatio', 'exd': 'exDividendDate', 'dr': 'dividendRate'}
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



# ---------------------------------------------------------------- fund universe (for rebalancing ideas)
AMFI_NAV = ['https://portal.amfiindia.com/spages/NAVAll.txt', 'https://www.amfiindia.com/spages/NAVAll.txt']
CATS = [(r'Large & Mid Cap', 'Large & Mid Cap'), (r'Large Cap Fund', 'Large Cap'), (r'Mid Cap Fund', 'Mid Cap'),
        (r'Small Cap Fund', 'Small Cap'), (r'Flexi Cap', 'Flexi Cap'), (r'Multi Cap', 'Multi Cap'),
        (r'Focused Fund', 'Focused'), (r'Value Fund|Contra Fund', 'Value / Contra'), (r'ELSS', 'ELSS (Tax Saver)'),
        (r'Dynamic Asset Allocation|Balanced Advantage', 'Hybrid - Balanced Advantage'),
        (r'Aggressive Hybrid', 'Hybrid - Aggressive'), (r'Multi Asset', 'Hybrid - Multi Asset'),
        (r'Arbitrage', 'Arbitrage'), (r'Liquid Fund', 'Debt - Liquid'), (r'Money Market', 'Debt - Money Market'),
        (r'Short Duration', 'Debt - Short Duration'), (r'Corporate Bond', 'Debt - Corporate Bond'),
        (r'Banking and PSU', 'Debt - Banking & PSU'), (r'Gilt Fund', 'Debt - Gilt'),
        (r'Index Funds', 'Index Fund'), (r'FoF Domestic', 'Gold / Silver FoF')]
INDEX_OK = re.compile(r'nifty 50 index|nifty50 index|nifty 100 index|nifty next 50|nifty 500 index|midcap 150|smallcap 250|sensex index|bse sensex', re.I)
DEBTISH = re.compile(r'^(Debt|Arbitrage)')


def amfi_universe():
    best = None
    for url in AMFI_NAV:
        try:
            txt = get(url, timeout=90).text
        except Exception:
            continue
        dates = [pdate(x) for x in re.findall(r';(\d{2}-[A-Za-z]{3}-\d{4})\s*$', txt, re.M)[:4000]]
        newest = max([d for d in dates if d] or [dt.date(2000, 1, 1)])
        if best is None or newest > best[1]:
            best = (txt, newest)
        if (TODAY - newest).days <= 7:
            break
    if not best:
        raise RuntimeError('AMFI NAV file not reachable')
    text, newest = best
    if (TODAY - newest).days > 14:
        raise RuntimeError(f'AMFI NAV file is old ({newest})')
    r = types.SimpleNamespace(text=text)
    cat = amc = None
    out = {}
    for line in r.text.splitlines():
        line = line.strip()
        if not line:
            continue
        if ';' not in line:
            m = re.search(r'\((.*)\)', line)
            if m and 'Scheme' in line:
                raw = m.group(1)
                cat = next((c for rx, c in CATS if re.search(rx, raw, re.I)), None)
            else:
                amc = line
            continue
        f = line.split(';')
        if len(f) < 6 or not cat or not f[0].strip().isdigit():
            continue
        if len(f) >= 8:   # new AMFI format: Code;ISIN;ISIN;Name;Plan;Option;NAV;Date
            name = f'{f[3].strip()} - {f[4].strip()} - {f[5].strip()}'
            f = f[:4] + [f[6], f[7]]
        else:             # old format: Code;ISIN;ISIN;Name;NAV;Date
            name = f[3].strip()
        if not re.search(r'direct', name, re.I) or not re.search(r'growth', name, re.I):
            continue
        if re.search(r'idcw|dividend|bonus|segregat|unclaimed|institutional|fixed term|interval', name, re.I):
            continue
        if cat == 'Index Fund' and not INDEX_OK.search(name):
            continue
        if cat == 'Gold / Silver FoF' and not re.search(r'gold|silver', name, re.I):
            continue
        d = pdate(f[5])
        if not d or (newest - d).days > 10:
            continue
        out[f[0].strip()] = {'n': re.sub(r'\s+', ' ', name), 'cat': cat, 'amc': (amc or '').replace(' Mutual Fund', ''),
                             'isin': f[1].strip() if f[1].strip().startswith('IN') else ''}
    return out


def fund_metrics(s):
    s = s[~s.index.duplicated()].sort_index()
    last = s.index[-1]
    age = (last - s.index[0]).days / 365.25

    def ret(days):
        a = s[s.index <= last - pd.Timedelta(days=days)]
        if not len(a) or s.index[0] > last - pd.Timedelta(days=days - 7):
            return None
        r = float(s.iloc[-1]) / float(a.iloc[-1]) - 1
        return (1 + r) ** (365 / days) - 1 if days > 365 else r

    y3 = s[s.index >= last - pd.Timedelta(days=1095)]
    lr = np.diff(np.log(y3.values)) if len(y3) > 60 else []
    me = s.resample('ME').last().dropna()
    roll = (me / me.shift(12) - 1).dropna().iloc[-36:]
    return {'age': round(age, 1), 'r1': ret(365), 'r3': ret(1095), 'r5': ret(1826),
            'vol': float(np.std(lr) * math.sqrt(252)) if len(lr) else None,
            'mdd': float((y3 / y3.cummax() - 1).min()) if len(y3) > 60 else None,
            'roll': {k.strftime('%Y-%m'): round(float(v), 4) for k, v in roll.items()}}


EXTRA_FUNDS, FUND_META = set(), {}


def kuvera_meta(k):
    fm = k.get('fund_manager')
    if isinstance(fm, list):
        fm = ', '.join(str(x.get('name', x)) if isinstance(x, dict) else str(x) for x in fm)
    return {'t': NOW.timestamp(), 'er': fnum(k.get('expense_ratio')), 'aum': fnum(k.get('aum')),
            'fm': (str(fm)[:80] if fm else ''), 'el': str(k.get('exit_load') or '')[:120], 'bench': str(k.get('benchmark') or '')[:80],
            'risk': str(k.get('crisil_rating') or k.get('risk') or k.get('volatility') or '')[:30], 'start': str(k.get('start_date') or '')[:10]}


def fund_universe(U, name_idx, namemap):
    cache = jload(CACHE / 'fund_universe.json', {})
    try:
        uni = amfi_universe()
        STATUS['fund universe'] = f'{len(uni)} funds'
    except Exception as e:
        STATUS['fund universe'] = f'AMFI list failed ({type(e).__name__})'
        return {}, {}, {}
    stale = [c for c in uni if c not in cache or NOW.timestamp() - cache[c].get('t', 0) > 6 * 86400]
    log(f'fund universe: {len(uni)} funds, {len(stale)} to refresh')

    def one(code):
        try:
            _, s = mf_series(code)
            if len(s) < 60:
                return code, None
            return code, fund_metrics(s)
        except Exception:
            return code, None

    with ThreadPoolExecutor(8) as ex:
        for code, m in ex.map(one, stale):
            if m:
                cache[code] = {'t': NOW.timestamp(), 'm': m}
            if not time_ok(0.8):
                break
    jsave(CACHE / 'fund_universe.json', {k: v for k, v in cache.items() if k in uni})

    by = {}
    for code, u in uni.items():
        if code in cache:
            by.setdefault(u['cat'], []).append(code)
    fu, fr = {}, {}
    for cat, codes in by.items():
        M = {c: cache[c]['m'] for c in codes}
        months = sorted({k for m in M.values() for k in m['roll']})
        med = {k: float(np.median([m['roll'][k] for m in M.values() if k in m['roll']])) for k in months}
        cons = {}
        for c, m in M.items():
            ks = [k for k in m['roll'] if k in med]
            if len(ks) >= 12:
                cons[c] = sum(m['roll'][k] >= med[k] for k in ks) / len(ks) * 100
        ok = [c for c in codes if M[c]['age'] >= 3]
        P = {k: prank({c: M[c].get(k) for c in ok}, higher) for k, higher in
             (('r1', True), ('r3', True), ('r5', True), ('vol', False), ('mdd', True))}
        W = ({'r1': .35, 'r3': .35, 'vol': .15, 'cons': .15} if DEBTISH.match(cat) or cat == 'Index Fund'
             else {'r3': .25, 'r5': .15, 'r1': .10, 'cons': .25, 'mdd': .15, 'vol': .10})
        scored = []
        for c in ok:
            parts = {k: P[k].get(c) for k in ('r1', 'r3', 'r5', 'vol', 'mdd')}
            parts['cons'] = cons.get(c)
            sc = wavg(parts, W)
            if sc is not None:
                scored.append((round(sc), c))
        scored.sort(reverse=True)
        n = len(scored)
        for rank, (sc, c) in enumerate(scored, 1):
            fr[c] = [cat, sc, rank, n]
        top = []
        for sc, c in scored[:6]:
            m, u = M[c], uni[c]
            row = {'c': c, 'n': u['n'], 'amc': u['amc'], 'sc': sc, 'age': m['age'],
                   'r1': rnd(m['r1'] * 100 if m['r1'] is not None else None),
                   'r3': rnd(m['r3'] * 100 if m['r3'] is not None else None),
                   'r5': rnd(m['r5'] * 100 if m['r5'] is not None else None),
                   'mdd': rnd(m['mdd'] * 100 if m['mdd'] is not None else None),
                   'vol': rnd(m['vol'] * 100 if m['vol'] is not None else None), 'cons': rnd(cons.get(c), 0)}
            top.append(row)
        fu[cat] = {'n': n, 'medR1': rnd(np.median([M[c]['r1'] for c in ok if M[c]['r1'] is not None]) * 100) if ok else None,
                   'medR3': rnd(np.median([M[c]['r3'] for c in ok if M[c]['r3'] is not None]) * 100) if ok else None,
                   'top': top,
                   # every fund in the category, for "best performers" lists in the app: code, name, amc, r1, r3, r5, age, score
                   'all': [[c, re.sub(r'\s*-\s*(direct|growth).*$', '', uni[c]['n'], flags=re.I), uni[c]['amc'],
                            rnd(M[c]['r1'] * 100 if M[c]['r1'] is not None else None), rnd(M[c]['r3'] * 100 if M[c]['r3'] is not None else None),
                            rnd(M[c]['r5'] * 100 if M[c]['r5'] is not None else None), rnd(M[c]['age']), fr.get(c, [None, None])[1]]
                           for c in codes]}

    # expense ratio, AUM and holdings for the shortlisted funds (cached for a month)
    meta = jload(CACHE / 'fund_meta.json', {})
    for c in sorted(EXTRA_FUNDS):  # the funds in the watch list too: cost, manager, exit load
        if c not in uni or not uni[c].get('isin'):
            continue
        mt = meta.get(c)
        if (not mt or 'fm' not in mt or NOW.timestamp() - mt.get('t', 0) > 30 * 86400) and time_ok(0.9):
            try:
                k = get('https://mf.captnemo.in/kuvera/' + uni[c]['isin'], tries=2).json()
                meta[c] = kuvera_meta(k[0] if isinstance(k, list) else k)
            except Exception:
                pass
        if meta.get(c):
            FUND_META[c] = meta[c]
    hcache = jload(CACHE / 'mf_holdings.json', {})
    for cat, blk in fu.items():
        for i, row in enumerate(blk['top']):
            c = row['c']
            mt = meta.get(c)
            if (not mt or NOW.timestamp() - mt.get('t', 0) > 30 * 86400) and uni[c]['isin'] and time_ok(0.9):
                try:
                    k = get('https://mf.captnemo.in/kuvera/' + uni[c]['isin'], tries=2).json()
                    k = k[0] if isinstance(k, list) else k
                    mt = kuvera_meta(k)
                    meta[c] = mt
                except Exception:
                    pass
            if mt:
                row['er'], row['aum'] = mt.get('er'), mt.get('aum')
            if i < 4 and not DEBTISH.match(cat) and cat != 'Gold / Silver FoF':
                hc = hcache.get(c)
                if (not hc or NOW.timestamp() - hc.get('t', 0) > 30 * 86400) and time_ok(0.9):
                    items = groww_holdings(row['n'])
                    if items:
                        hc = {'t': NOW.timestamp(), 'src': 'Groww', 'items': items}
                        hcache[c] = hc
                if hc:
                    row['h'] = [[i_[1] or i_[0], i_[4]] for i_ in map_holdings(hc['items'], U, name_idx, namemap)
                                if i_[3] != 'Debt/Cash'][:30]
    jsave(CACHE / 'fund_meta.json', meta)
    jsave(CACHE / 'mf_holdings.json', hcache)
    return fu, fr, {c: u['n'] for c, u in uni.items()}


def peer_code(name, fr_codes, uni_names):
    """Direct-growth twin of a fund the user holds (which may be a regular or IDCW plan)."""
    base = re.split(r'\s*-\s*(?=direct|regular|idcw|dividend|growth|payout)', name, flags=re.I)[0]
    base = re.sub(r'\b(direct|regular|plan|growth|option|idcw)\b', ' ', base.lower())
    base = ' '.join(re.sub(r'[^a-z0-9]+', ' ', base).split())
    for c, n in uni_names.items():
        b = re.split(r'\s*-\s*(?=direct|regular|idcw|dividend|growth|payout)', n, flags=re.I)[0]
        b = ' '.join(re.sub(r'[^a-z0-9]+', ' ', re.sub(r'\b(direct|regular|plan|growth|option|idcw)\b', ' ', b.lower())).split())
        if b == base and c in fr_codes:
            return c
    return None


# ---------------------------------------------------------------- FD rates
def fd_rates():
    seed = jload(ROOT / 'engine' / 'fd_rates.json', {})
    cur = jload(CACHE / 'fd_rates.json', {}) or seed
    if cur is not seed and seed.get('asof', '') > cur.get('asof', ''):
        cur = seed
    key = os.environ.get('ANTHROPIC_API_KEY')
    age = (TODAY - (pdate(cur.get('asof')) or dt.date(2000, 1, 1))).days
    if key and age > 25 and time_ok(0.9):
        prompt = ('Find the current fixed deposit interest rates in India (deposits below Rs 3 crore, general public) for: '
                  'SBI, Bank of Baroda, Canara Bank, Punjab National Bank, HDFC Bank, ICICI Bank, Axis Bank, Kotak Mahindra Bank, '
                  'Federal Bank, IDFC First Bank, IndusInd Bank, Yes Bank, AU Small Finance Bank, Equitas Small Finance Bank, '
                  'Ujjivan Small Finance Bank, Suryoday Small Finance Bank, Unity Small Finance Bank, and India Post time deposit. '
                  'Use each bank\'s own website where possible. Reply with ONLY JSON: {"asof":"YYYY-MM-DD","banks":[{"n":"bank",'
                  '"type":"Public|Private|Small finance|Post office","y1":rate,"y2":rate,"y3":rate,"y5":rate,'
                  '"best":rate,"bestTenor":"e.g. 444 days","sr":extra_for_senior_citizens,"nre1":nre_rate_1_year_or_null,'
                  '"src":"website checked"}]}. Rates in % per year; null when unknown.')
        body = {'model': os.environ.get('AI_MODEL', 'claude-sonnet-5-5'), 'max_tokens': 6000,
                'messages': [{'role': 'user', 'content': prompt}],
                'tools': [{'type': 'web_search_20250305', 'name': 'web_search', 'max_uses': 12}]}
        try:
            r = requests.post('https://api.anthropic.com/v1/messages', json=body, timeout=300,
                              headers={'x-api-key': key, 'anthropic-version': '2023-06-01', 'content-type': 'application/json'})
            txt = ''.join(b.get('text', '') for b in r.json().get('content', []) if b.get('type') == 'text')
            d = json.loads(re.search(r'\{.*\}', txt, re.S).group(0))
            if len(d.get('banks', [])) >= 6:
                d['src'] = 'AI web search'
                cur = d
                jsave(CACHE / 'fd_rates.json', d)
        except Exception as e:
            log('FD rate refresh failed:', type(e).__name__)
    STATUS['fd rates'] = f"{len(cur.get('banks', []))} banks · {cur.get('asof', 'none')}"
    return cur

# ---------------------------------------------------------------- main

# ---------------------------------------------------------------- NFO (new fund offers)
NFO_SRC = [('anandrathi', 'https://anandrathi.com/nfo'), ('anandrathi', 'https://anandrathi.com/nfo?page=2'),
           ('anandrathi', 'https://anandrathi.com/nfo?page=3'),
           ('hdfcsec', 'https://www.hdfcsec.com/market/mutual-fund/new-fund-offer-nfo'),
           ('choice', 'https://choiceindia.com/nfo')]
AMCS = ['Aditya Birla Sun Life', 'Axis', 'Bajaj Finserv', 'Bandhan', 'Bank of India', 'Baroda BNP Paribas', 'Canara Robeco',
        'DSP', 'Edelweiss', 'Franklin', 'Groww', 'HDFC', 'HSBC', 'Helios', 'ICICI Prudential', 'Invesco', 'ITI', 'JM',
        'JioBlackRock', 'Kotak', 'LIC', 'Mahindra Manulife', 'Mirae Asset', 'Motilal Oswal', 'Navi', 'Nippon India',
        'NJ', 'Old Bridge', 'PGIM India', 'PPFAS', 'Parag Parikh', 'Quant', 'Quantum', 'Samco', 'SBI', 'Shriram',
        'Sundaram', 'Tata', 'Taurus', 'TRUSTMF', 'Trust', 'Union', 'UTI', 'WhiteOak', 'Zerodha', 'Unifi', 'Abakkus',
        'Capitalmind', 'Choice', 'Angel One', 'The Wealth Company', 'AlphaGrep', 'Altiva', 'Numa', '360 ONE', 'Wealth Company']
MONS = {m: i + 1 for i, m in enumerate(['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'])}
NFO_NAME = re.compile(r'\b(fund|etf|fof|plan|series|scheme|long[- ]short)\b', re.I)
NFO_BAD = re.compile(r'^(?:asset|category|plan|type|scheme type|risk)\s*:|open date|close date|fund name|nfos?\b|invest now|min\.? invest|scheme information|what is|how to|mutual funds?$', re.I)


def nfo_date(s):
    m = re.search(r'\b(\d{1,2})[\s\-/]+([A-Za-z]{3,9})[,\s\-/]+(\d{4})\b', s)
    if m:
        d, mo, y = int(m.group(1)), MONS.get(m.group(2)[:3].lower()), int(m.group(3))
    else:
        m = re.search(r'\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b', s)
        if not m:
            return None
        mo, d, y = MONS.get(m.group(1)[:3].lower()), int(m.group(2)), int(m.group(3))
    try:
        return dt.date(y, mo, d) if mo else None
    except Exception:
        return None


def nfo_base(n):
    n = html.unescape(n).replace('–', '-').strip()
    n = re.sub(r'\(\s*\.\.\.?\s*$|\.\.\.$', '', n)
    n = re.sub(r'\s*-\s*(regular|reg|direct|dir)\b.*$', '', n, flags=re.I)
    n = re.sub(r'\((?:g|growth|idcw[^)]*|dividend[^)]*|payout[^)]*|reinvest[^)]*)\)', '', n, flags=re.I)
    n = re.sub(r'\b(regular|direct)\s+plan\b.*$', '', n, flags=re.I)
    n = re.sub(r'[\s\-]+(idcw|growth|dividend|payout)\b.*$', '', n, flags=re.I)
    n = re.sub(r'\bBirla SL\b', 'Birla Sun Life', n, flags=re.I)
    n = re.sub(r'\bFMP\b', 'Fixed Maturity Plan', n)
    for _ in range(2):
        n = re.sub(r'\s*-\s*(r|g|regul\w*|reg|dir\w*|growth)\.?\s*$', '', n, flags=re.I)
    n = re.sub(r'\s+(growth|idcw|regular|direct|reg|ri|option|plan)\s*$', '', n, flags=re.I)
    n = re.sub(r'\s+(growth|idcw|regular|direct|reg|ri|option)\s*$', '', n, flags=re.I)
    return re.sub(r'\s{2,}', ' ', n).strip(' -(')


def nfo_junk(n):
    return bool(re.match(r'^(new fund offers?|fund of funds?|nfos?|mutual funds?|other open nfos?)$', n.strip(), re.I)) or len(n.split()) < 3


def nfo_kind(n, asset=''):
    if asset:
        k = nfo_kind(n)
        if k != 'Other':
            return k
    s = (n + ' ' + asset).lower()
    rules = [(r'long[- ]short|\bsif\b', 'SIF'), (r'fixed maturity|\bfmp\b|interval|crisil-ibx|target maturity|\bsdl\b', 'Debt - fixed term'),
             (r'fund of fund|\bfof\b', 'Fund of funds'), (r'\betf\b', 'ETF'), (r'arbitrage', 'Arbitrage'),
             (r'liquid|overnight|money market|duration|bond|gilt|debt|credit|floater|banking and psu|banking & psu', 'Debt'),
             (r'balanced advantage|dynamic asset|asset allocat|multi asset|hybrid|equity savings|life cycle|retirement', 'Hybrid'),
             (r'index fund|\bindex\b|nifty|sensex|bse ', 'Index fund'),
             (r'defen[cs]e|consumption|pharma|health|bank|financial services|infra|manufactur|energy|realty|auto|it\b|technology|digital|business cycle|thematic|psu|mnc|esg|innovation|transport|logistics|tourism|commodit|chemical|metal|capital market', 'Thematic'),
             (r'elss|tax saver', 'ELSS'), (r'large|mid|small|flexi|multi cap|focused|value|contra|dividend yield|equity', 'Equity')]
    for rx, k in rules:
        if re.search(rx, s):
            return k
    return 'Other'


def nfo_amc(n):
    nl = n.lower()
    best = ''
    for a in AMCS:
        if nl.startswith(a.lower()) and len(a) > len(best):
            best = a
    return best or n.split(' ')[0]


def nfo_cells(txt):
    txt = re.sub(r'(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>', ' ', txt)
    txt = re.sub(r'<[^>]+>', '|', txt)
    return [c for c in (re.sub(r'\s+', ' ', html.unescape(x)).strip() for x in txt.split('|')) if c]


def nfo_from_cells(cells, src, url):
    out = []
    i, n = 0, len(cells)
    while i < n:
        c = cells[i]
        if 8 <= len(c) <= 150 and NFO_NAME.search(c) and not NFO_BAD.search(c) and not nfo_date(c):
            ds, mn, asset, risk = [], None, '', ''
            j = i + 1
            while j < min(n, i + 14):
                x = cells[j]
                if NFO_NAME.search(x) and not NFO_BAD.search(x) and len(x) >= 8 and not nfo_date(x) and len(ds) >= 2:
                    break
                d = nfo_date(x)
                if d and len(ds) < 2:
                    ds.append(d)
                m = re.search(r'(?:₹|\brs\.?|\binr)\s*(\d[\d,]*(?:\.\d+)?)\s*(lakh|lac|cr)?', x, re.I)
                if m and mn is None:
                    v = float(m.group(1).replace(',', ''))
                    v = v * (1e5 if (m.group(2) or '').lower() in ('lakh', 'lac') else 1e7 if (m.group(2) or '').lower() == 'cr' else 1)
                    if v >= 100:  # ignore the ₹10 offer price
                        mn = v
                ma = re.match(r'^(?:asset|category|plan|type)\s*:?\s*(.*)$', x, re.I)
                if ma:
                    asset = ma.group(1) or (cells[j + 1] if j + 1 < n else '')
                if 'risk' in x.lower() and len(x) < 40:
                    risk = x
                j += 1
            if len(ds) == 2 and ds[1] >= ds[0] and (ds[1] - ds[0]).days <= 60:
                out.append({'raw': c, 'open': ds[0], 'close': ds[1], 'min': mn, 'asset': asset[:40], 'risk': risk, 'src': src, 'u': url})
                i = j
                continue
        i += 1
    return out


def nfo_from_json(obj, src, url, out):
    if isinstance(obj, dict):
        keys = {k.lower(): k for k in obj}
        nk = next((keys[k] for k in keys if k in ('schemename', 'scheme_name', 'fundname', 'fund_name', 'name', 'nfoname', 'title')), None)
        ok = next((keys[k] for k in keys if ('open' in k or 'start' in k) and 'date' in k), None)
        ck = next((keys[k] for k in keys if ('close' in k or re.search(r'(?<!p)end', k)) and 'date' in k), None)
        if nk and ok and ck and isinstance(obj[nk], str):
            o, c = nfo_date(str(obj[ok])) or pdate(str(obj[ok])), nfo_date(str(obj[ck])) or pdate(str(obj[ck]))
            if o and c:
                mk = next((keys[k] for k in keys if 'min' in k and ('inv' in k or 'amt' in k or 'amount' in k)), None)
                out.append({'raw': obj[nk], 'open': o, 'close': c, 'min': fnum(obj.get(mk)) if mk else None,
                            'asset': str(obj.get(next((keys[k] for k in keys if k in ('category', 'assetclass', 'asset_class', 'subcategory')), ''), '') or '')[:40],
                            'risk': str(obj.get(keys.get('risk', ''), '') or obj.get(keys.get('riskometer', ''), '') or '')[:30], 'src': src, 'u': url})
        for v in obj.values():
            nfo_from_json(v, src, url, out)
    elif isinstance(obj, list):
        for v in obj:
            nfo_from_json(v, src, url, out)


def nfos():
    prev = jload(CACHE / 'nfo.json', {'items': []})
    rows, used = [], {}
    for src, url in NFO_SRC:
        try:
            r = get(url, tries=2, timeout=25)
            t = r.text
            got = []
            for m in re.finditer(r'<script[^>]*(?:__NEXT_DATA__|application/(?:ld\+)?json)[^>]*>(.*?)</script>', t, re.S):
                try:
                    nfo_from_json(json.loads(m.group(1)), src, url, got)
                except Exception:
                    pass
            try:
                got += nfo_from_cells(nfo_cells(t), src, url)
            except Exception as e:
                log('nfo parse', url, type(e).__name__, e)
            used[url] = len(got)
            rows += got
        except Exception as e:
            used[url] = type(e).__name__
    log('nfo sources:', used)
    items = {}
    for it in prev.get('items', []):
        it['n'] = nfo_base(it['n'])
        if nfo_junk(it['n']):
            continue
        it['kind'] = nfo_kind(it['n'], it.get('asset') or '')
        it['k'] = re.sub(r'[^a-z0-9]', '', it['n'].lower())
        if it.get('min') is not None and it['min'] < 100:
            it['min'] = None
        if it['k'] in items:
            o = items[it['k']]
            o['open'], o['close'] = min(o['open'], it['open']), max(o['close'], it['close'])
        else:
            items[it['k']] = it
    for r in rows:
        b = nfo_base(r['raw'])
        if len(b) < 6 or nfo_junk(b):
            continue
        k = re.sub(r'[^a-z0-9]', '', b.lower())
        o, c = str(r['open']), str(r['close'])
        e = items.get(k)
        if e is None:
            e = items[k] = {'k': k, 'n': b, 'amc': nfo_amc(b), 'open': o, 'close': c, 'min': r['min'], 'kind': nfo_kind(b, r['asset']),
                            'asset': r['asset'], 'risk': r['risk'], 'src': r['src'], 'u': r['u'], 'first': str(TODAY)}
        else:
            if len(b) > len(e['n']) and not b.endswith('...'):
                e['n'] = b
            if e.get('seen') == str(TODAY):
                e['open'], e['close'] = min(e['open'], o), max(e['close'], c)
            else:
                e['open'], e['close'] = o, c
            if r['min'] and (not e.get('min') or r['min'] < e['min']):
                e['min'] = r['min']
            e['asset'] = e.get('asset') or r['asset']
            e['risk'] = e.get('risk') or r['risk']
            if e['kind'] == 'Other':
                e['kind'] = nfo_kind(b, r['asset'])
        e['seen'] = str(TODAY)
    keep = [v for v in items.values() if v['close'] >= str(TODAY - dt.timedelta(days=21)) and v['open'] <= str(TODAY + dt.timedelta(days=60))]
    keep.sort(key=lambda v: (v['close'], v['n']))
    news = []
    try:
        news = google_news('NFO mutual fund new fund offer opens', keep_days=10, limit=10)
    except Exception:
        pass
    jsave(CACHE / 'nfo.json', {'items': keep})
    STATUS['nfo'] = len([v for v in keep if v['close'] >= str(TODAY)])
    return {'at': NOW.isoformat(), 'items': [{x: v.get(x) for x in ('n', 'amc', 'open', 'close', 'min', 'kind', 'asset', 'risk', 'src', 'u', 'first')} for v in keep],
            'news': news, 'src': {k: v for k, v in used.items()}}


PSU = set('COALINDIA ONGC NTPC POWERGRID SBIN BANKBARODA PNB CANBK UNIONBANK INDIANB BANKINDIA IOB UCOBANK CENTRALBK MAHABANK IOC BPCL HINDPETRO GAIL RECLTD PFC NMDC OIL NHPC SJVN IRFC BEL HAL BHEL LICI CONCOR IRCTC HUDCO NLCINDIA SAIL MAZDOCK COCHINSHIP RVNL IRCON NBCC HINDCOPPER MOIL GICRE NIACL BEML NATIONALUM GSPL GUJGASLTD MRPL ENGINERSIN RAILTEL IREDA KIOCL HINDZINC'.split())


def nse_bulk_dividends(nse):
    """Upcoming dividend ex-dates for all NSE stocks (next 45 days); empty if NSE blocks us."""
    out = {}
    try:
        a, b = TODAY.strftime('%d-%m-%Y'), (TODAY + dt.timedelta(days=45)).strftime('%d-%m-%Y')
        j = nse.j(f'corporates-corporateActions?index=equities&from_date={a}&to_date={b}')
        log('NSE bulk answer:', [(m.get('symbol'), m.get('exDate'), (m.get('subject') or '')[:40]) for m in (j if isinstance(j, list) else [])][:40])
        for m in (j if isinstance(j, list) else []):
            sub = (m.get('subject') or '')
            if 'divid' not in sub.lower():
                continue
            d = dt.datetime.strptime(m.get('exDate'), '%d-%b-%Y').date() if m.get('exDate') else None
            if not d or d < TODAY:
                continue
            am = re.search(r'(?:Rs\.?|Re\.?|INR|₹)\s*([\d.]+)', sub)
            out.setdefault(m.get('symbol'), []).append([str(d), float(am.group(1)) if am else None, sub[:80]])
    except Exception as e:
        log('NSE bulk dividends failed:', e)
    # board meetings that will consider a dividend (the ex-date follows a few days to weeks later)
    try:
        a, b = TODAY.strftime('%d-%m-%Y'), (TODAY + dt.timedelta(days=45)).strftime('%d-%m-%Y')
        j = nse.j(f'corporate-board-meetings?index=equities&from_date={a}&to_date={b}')
        L = j if isinstance(j, list) else []
        log('NSE board meetings:', len(L), [(m.get('bm_symbol') or m.get('symbol'), m.get('bm_date'), (m.get('bm_purpose') or '')[:30]) for m in L][:15])
        for m in L:
            pur = (m.get('bm_purpose') or '') + ' ' + (m.get('bm_desc') or '')
            sym = m.get('bm_symbol') or m.get('symbol')
            if 'divid' not in pur.lower() or not sym:
                continue
            try:
                d = dt.datetime.strptime(m.get('bm_date'), '%d-%b-%Y').date()
            except Exception:
                continue
            if d >= TODAY:
                BM_DIV[sym] = str(d)
    except Exception as e:
        log('NSE board meetings failed:', e)
    log('NSE bulk dividends:', len(out), 'board meetings on dividend:', len(BM_DIV))
    return out


def bse_bulk_dividends(stocks):
    """Announced dividend ex-dates for the next 60 days from BSE's corporate actions list."""
    out = {}
    names = {}
    for s, r in stocks.items():
        names.setdefault(nname(r.get('n') or s), s)
    try:
        a, b = TODAY.strftime('%Y%m%d'), (TODAY + dt.timedelta(days=60)).strftime('%Y%m%d')
        r = requests.get('https://api.bseindia.com/BseIndiaAPI/api/DefaultData/w',
                         params={'Fdate': a, 'TDate': b, 'Purposecode': '', 'ddlcategorys': 'E', 'ddlindustrys': '',
                                 'scripcode': '', 'segment': '0', 'strSearch': 'S'},
                         headers={**UA, 'Accept': 'application/json', 'Referer': 'https://www.bseindia.com/', 'Origin': 'https://www.bseindia.com'},
                         timeout=25)
        log('BSE corporate actions:', r.status_code, len(r.text), r.text[:160].replace('\n', ' '))
        rows = r.json() if r.ok else []
        if isinstance(rows, dict):
            rows = rows.get('Table') or rows.get('data') or []
        for m in rows:
            pur = str(m.get('Purpose') or m.get('PURPOSE') or '')
            if 'divid' not in pur.lower():
                continue
            ex = m.get('Ex_date') or m.get('EX_DATE') or m.get('exdate') or ''
            d = None
            for fmt in ('%d %b %Y', '%d-%b-%Y', '%Y-%m-%dT%H:%M:%S', '%d/%m/%Y', '%Y-%m-%d'):
                try:
                    d = dt.datetime.strptime(str(ex).strip()[:19], fmt).date()
                    break
                except Exception:
                    pass
            if not d or d < TODAY:
                continue
            sn = str(m.get('short_name') or m.get('SHORT_NAME') or '').upper().strip()
            s = sn if sn in stocks else names.get(nname(m.get('long_name') or m.get('LONG_NAME') or ''))
            if not s:
                continue
            am = re.search(r'(?:Rs\.?|Re\.?|INR)\s*-?\s*([\d.]+)', pur)
            out.setdefault(s, []).append([str(d), round(float(am.group(1)), 2) if am else None, pur[:80]])
    except Exception as e:
        log('BSE bulk dividends failed:', e)
    log('BSE bulk dividends:', len(out))
    return out


def yahoo_exdates(syms, tickers):
    """Announced ex-dividend dates from each company's Yahoo calendar."""
    out = {}

    def one(s):
        try:
            c = yf.Ticker(tickers[s]).calendar or {}
            xd = c.get('Ex-Dividend Date')
            if hasattr(xd, 'year') and xd >= TODAY:
                return s, str(xd)
        except Exception:
            pass
        return s, None

    with ThreadPoolExecutor(8) as ex:
        for s, d in ex.map(one, [s for s in syms if s in tickers]):
            if d:
                out[s] = [[d, None, 'Yahoo calendar']]
    log('Yahoo ex-dates:', len(out))
    return out


def build_divs(stocks, tickers, F, ev, bulk):
    """Dividend facts per stock from 5 years of Yahoo dividend history."""
    out, yr0 = {}, TODAY.year - 5
    for s, row in stocks.items():
        t = tickers.get(s)
        dv = DIVS.get(t)
        px = row.get('px')
        if dv is None or not px:
            continue
        pts = [(ix.date(), float(v)) for ix, v in dv.items()]
        ttm = sum(v for d, v in pts if d > TODAY - dt.timedelta(days=365))
        y = ttm / px * 100
        if y < 0.3 or y > 25:
            continue
        years = list(range(yr0, TODAY.year))
        tot = {yy: 0.0 for yy in years}
        for d, v in pts:
            if d.year in tot:
                tot[d.year] += v
        dps = [[yy, round(tot[yy], 2)] for yy in years]
        paid = sum(1 for yy in years if tot[yy] > 0)
        nz = [tot[yy] for yy in years if tot[yy] > 0]
        g = ((nz[-1] / nz[0]) ** (1 / max(1, len(nz) - 1)) - 1) * 100 if len(nz) >= 2 and nz[0] > 0 else None
        cut = any(tot[years[i]] < 0.85 * tot[years[i - 1]] for i in range(1, len(years)) if tot[years[i - 1]] > 0)
        d = F.get(s) or {}
        pr = d.get('pr')
        de = d.get('de')
        de = de / 100 if de is not None else None
        nxt = None
        for e in ev.get(s, []):
            if e[1] == 'Dividend' and e[0] >= str(TODAY):
                nxt = [e[0], None]
                break
        for e in bulk.get(s, []):
            if not nxt or e[0] < nxt[0]:
                nxt = [e[0], e[1]]
        if not nxt and d.get('exd'):
            try:
                xd = dt.datetime.utcfromtimestamp(d['exd']).date()
                if xd >= TODAY:
                    nxt = [str(xd), None]
            except Exception:
                pass
        exp = None
        if not nxt:   # expected: same time as last year, if that falls in the next 60 days
            for d0, v0 in pts:
                e = d0 + dt.timedelta(days=364)
                if TODAY <= e <= TODAY + dt.timedelta(days=60):
                    exp = [str(e), round(v0, 2)]
                    break
        sc = 40 * paid / 5 + (5 if cut else 25)
        sc += 10 if pr is None else 20 if pr < 0.75 else 12 if pr < 1 else 0
        sc += 8 if de is None else 15 if de < 0.5 else 8 if de < 1.5 else 0
        last = pts[-1]
        out[s] = {'y': round(y, 2), 'ttm': round(ttm, 2), 'dps': dps, 'paid': paid, 'g': rnd(g, 1), 'cut': cut,
                  'pr': rnd(pr * 100 if pr is not None else None, 0), 'de': rnd(de, 2), 'sc': round(min(100, sc)),
                  'last': [str(last[0]), round(last[1], 2)], 'next': nxt, 'exp': exp, 'bm': BM_DIV.get(s), 'psu': s in PSU, 'n': len(pts),
                  'mo': [[d.month, round(v, 2)] for d, v in pts if d > TODAY - dt.timedelta(days=365)]}
    STATUS['dividends'] = f'{len(out)} dividend payers'
    return out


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
    feats = {s: mom_features(P[t], VOL.get(t)) for s, t in tickers.items() if t in P}
    MS = momentum_scores(feats)

    # fundamentals (watch list first, then oldest)
    fcache = jload(CACHE / 'fund.json', {})
    order = list(watch_st) + sorted([s for s in U if s not in watch_st],
                                    key=lambda s: fcache.get(s, {}).get('t', 0))
    F = {s: d for s, d in refresh_fundamentals(order, tickers).items() if s in U}
    FS = fundamental_scores(F, U)

    # sector strength: median 6-month return of each sector's stocks vs the Nifty
    secstr = {}
    try:
        allr6 = sorted(f['r6'] for f in feats.values() if f.get('r6') is not None)
        nr6 = allr6[len(allr6) // 2] if allr6 else 0.0  # the median Nifty 500 stock
        by = {}
        for s, f in feats.items():
            if f.get('r6') is not None and s in U:
                by.setdefault(U[s]['sec'], []).append(f['r6'])
        for sec, L in by.items():
            if len(L) >= 4:
                L = sorted(L)
                secstr[sec] = {'r6': rnd(L[len(L) // 2] * 100), 'vsN': rnd((L[len(L) // 2] - nr6) * 100), 'n': len(L)}
    except Exception as e:
        log('sector strength failed', type(e).__name__)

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
                         'hi': rnd(f['hi'] * 100 if f.get('hi') is not None else None),
                         **{k: rnd(f[k] * 100 if f.get(k) is not None else None) for k in ('r1w', 'r1m', 'r3m', 'r6')}}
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
        try:
            vd = verdict_lite(f.get('sr'), row.get('f'), row.get('m'), row.get('an'), (row.get('fd') or {}).get('eg'),
                              (secstr.get(u['sec']) or {}).get('vsN') or 0)
            if vd:
                row['sr'] = vd
        except Exception as e:
            log('verdict failed', s, type(e).__name__)
        stocks[s] = row
    mood = market_mood(nifty, feats)
    if mood and mood['lvl'] == 'Weak':
        for r in stocks.values():
            if r.get('sr') and r['sr']['v'] == 'Buy':
                r['sr']['v'] = 'Buy in parts'
    opp = sorted([{'s': s, 'n': r['n'], 'sc': r['sr']['sc'], 's1': r['sr']['s1'], 'px': r['px']}
                  for s, r in stocks.items() if r.get('sr') and r['sr']['v'] in ('Buy', 'Buy in parts') and r['sr']['sc'] >= 65 and r['sr']['c'] != 'L'],
                 key=lambda x: -x['sc'])[:15]
    STATUS['verdicts'] = f"{sum(1 for r in stocks.values() if r.get('sr'))} stocks · {len(opp)} at support"


    # events + news for the watch list
    ev, news = {}, {}
    nse = NSE()
    # privacy: the public data file should not reveal which stocks are yours, so the same news and events
    # are collected for the 40 largest companies and today's opportunities as well, in alphabetical order
    prev = jload(DATA / 'engine.json', {})
    big = sorted([s for s in stocks if (stocks[s].get('fd') or {}).get('mc')], key=lambda s: -stocks[s]['fd']['mc'])[:40]
    crowd = big + [o['s'] for o in opp]
    focus = sorted(set(list(watch_st) + [s for s in crowd if s in tickers]))
    log('events and news for', len(focus), 'stocks')
    NEWS_FAILS = 0
    for s in focus:
        if not time_ok(0.85):
            STATUS['events'] = 'stopped early (time limit)'
            break
        try:
            ev[s] = stock_events(s, tickers[s], nse)
        except Exception as e:
            log('  events failed', s, type(e).__name__)
        try:
            if NEWS_FAILS >= 3:
                raise RuntimeError('news source unavailable, skipped')
            nm = short_name(stocks.get(s, {}).get('n') or s)
            news[s] = google_news(f'"{nm}" share OR stock OR results')
            NEWS_FAILS = 0
            red = [n for n in news[s] if n['red']]
            if red:
                stocks[s].setdefault('flags', []).append('Red-flag news: ' + red[0]['t'][:90])
        except Exception as e:
            NEWS_FAILS += 1
            if NEWS_FAILS <= 3:
                log('  news failed', s, type(e).__name__)
        time.sleep(0.4)
    STATUS.setdefault('events', f'{sum(len(v) for v in ev.values())} events · NSE ' +
                      ('ok' if nse.ok and nse.fails < 3 else 'unavailable'))
    STATUS['news'] = f'{sum(len(v) for v in news.values())} headlines'
    # results guard: no Buy in the 5 days before results; flag ex-dividend dates
    soon = str(TODAY + dt.timedelta(days=5))
    for s, L in ev.items():
        sr = (stocks.get(s) or {}).get('sr')
        if not sr:
            continue
        for d, typ, *_x in L:
            if str(TODAY) <= d <= soon:
                if typ == 'Results':
                    sr['res'] = d
                    if sr['v'] in ('Buy', 'Accumulate'):
                        sr['v'] = 'Wait for results'
                elif typ == 'Dividend':
                    sr['exd'] = d
    opp = [o for o in opp if stocks[o['s']]['sr']['v'] in ('Buy', 'Buy in parts')]
    try:
        bulk = nse_bulk_dividends(nse)
        for s2, L2 in bse_bulk_dividends(stocks).items():
            bulk.setdefault(s2, []).extend(L2)
        payers = [s2 for s2 in stocks if tickers.get(s2) in DIVS and DIVS[tickers[s2]].index[-1].date() > TODAY - dt.timedelta(days=400)]
        for s2, L2 in yahoo_exdates(payers, tickers).items():
            if s2 not in bulk:
                bulk[s2] = L2
        divs = build_divs(stocks, tickers, F, ev, bulk)
    except Exception as e:
        log('dividends failed:', e)
        divs = {}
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
    crowd_mf = [str(f['c']) for b in (prev.get('fu') or {}).values() for f in (b.get('top') or [])[:3]]
    mine = set(watch_mf)
    for code in sorted(set(watch_mf) | set(crowd_mf)):
        if code not in mine and not time_ok(0.75):
            continue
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
                # a fund of funds (e.g. Bharat 22 FOF) only holds one ETF: look through to that ETF's shares
                if (not items or len(items) <= 2) and re.search(r'\bFOF\b|fund of funds?', name, re.I):
                    base = re.split(r'\s*-\s*(?=direct|regular|idcw|dividend|growth|cumulative)', name, flags=re.I)[0]
                    und = re.sub(r'\s*\b(FOF|fund of funds?)\b', ' ETF', base, flags=re.I).strip()
                    und_items = groww_holdings(und)
                    if not und_items or len(und_items) <= 2:  # Groww often lists ETFs without the fund house name
                        amc = re.sub(r'\s*mutual fund\s*$', '', meta.get('fund_house', ''), flags=re.I).strip()
                        if amc and und.lower().startswith(amc.lower()):
                            und_items = groww_holdings(und[len(amc):].strip())
                    if und_items and len(und_items) > 2:
                        items, src = und_items, 'Groww, via ' + und
                if not items and code in mine and (not hc or NOW.timestamp() - hc.get('t', 0) > 25 * 86400):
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
    STATUS['funds'] = f"{len(mfs)} funds · holdings for {sum('hold' in v for v in mfs.values())}"

    fu, fr = {}, {}
    try:
        EXTRA_FUNDS.update(mfs.keys())
        fu, fr, allnames = fund_universe(U, name_idx, namemap)
        jsave(CACHE / 'namemap.json', namemap)
        for cat, blk in fu.items():  # typical cost of the category
            ers = sorted(r['er'] for r in blk['top'] if r.get('er'))
            if ers:
                blk['medEr'] = ers[len(ers) // 2]
        for code, row in mfs.items():
            mt = FUND_META.get(code)
            if mt:
                row['meta'] = {k: v for k, v in mt.items() if k != 't' and v not in (None, '')}
            pc = code if code in fr else peer_code(row['n'], fr, allnames)
            if pc:
                cat, sc, rank, n = fr[pc]
                row['peer'] = {'c': pc, 'cat': cat, 'sc': sc, 'rank': rank, 'n': n}
    except Exception as e:
        log('fund universe failed:', type(e).__name__, e)
    fd = {}
    try:
        fd = fd_rates()
    except Exception as e:
        log('fd rates failed:', type(e).__name__)
    nfo = {}
    try:
        nfo = nfos()
    except Exception as e:
        log('nfo failed:', type(e).__name__, e)

    jr = None
    try:
        jr = journal(stocks, P, tickers, nifty)
    except Exception as e:
        log('journal failed', type(e).__name__, e)
    bt = None
    try:
        bt = backtest(P, tickers, nifty, stocks, U)
    except Exception as e:
        log('backtest failed', type(e).__name__, e)
    ix = {}
    if nifty is not None:
        f = mom_features(nifty)
        ix['nifty'] = {'px': rnd(f['px'], 1), 'r1y': rnd(f['r1y'] * 100 if f['r1y'] is not None else None),
                       'd200': rnd(f['d200'] * 100 if f['d200'] is not None else None),
                       'hi': rnd(f['hi'] * 100, 1)}

    out = {'v': 1, 'at': NOW.isoformat(), 'day': str(TODAY), 'secs': round(time.time() - START),
           'status': STATUS, 'ix': ix, 'mkt': mkt, 'stocks': stocks, 'ev': ev, 'news': news, 'mfs': mfs, 'fu': fu, 'fd': fd, 'nfo': nfo, 'opp': opp, 'bt': bt, 'jr': jr, 'mood': mood, 'secstr': secstr, 'div': divs}
    jsave(DATA / 'engine.json', out)
    log('done:', json.dumps(STATUS))


if __name__ == '__main__':
    main()
