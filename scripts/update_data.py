import io, json, os, re
from datetime import datetime, timezone, timedelta, date
import requests
import pandas as pd
import yfinance as yf
from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# 주식분할 이력 (브라우저 JS에서 isRaw=1 인 항목에만 amt / split 계산)
SPLITS = {
    "SCHD": [{"date": "2024-10-11", "ratio": 3}],
}

# 확인된 운용사 공식 배당표 URL (미등록 종목은 바로 Nasdaq 공식 API 우선 시도)
OFFICIAL_DIV_URLS = {
    "SCHD": ("https://www.schwabassetmanagement.com/products/schd", "Schwab 공식 홈페이지"),
    "SPYI": ("https://neosfunds.com/spyi/", "NEOS 공식 홈페이지"),
}

ETFS = {
    "SCHD": {"name": "Schwab U.S. Dividend Equity", "freq": 4, "rebal": "매년 3·6·9·12월 셋째 금요일 장 마감 후 (다음 월요일 적용)", "kr": {"ticker": "458730.KS", "name": "TIGER 미국배당다우존스", "fee": 0.01}},
    "SPYI": {"name": "NEOS S&P 500 High Income", "freq": 12, "rebal": "S&P 500 구성 및 월간 콜옵션 롤오버 (액티브 운용)", "kr": None},
    "SPYM": {"name": "SPDR Portfolio S&P 500 (구 SPLG)", "freq": 4, "rebal": "매년 3·6·9·12월 셋째 금요일 장 마감 후 (S&P 500 정기 리밸런싱)", "kr": {"ticker": "360750.KS", "name": "TIGER 미국S&P500", "fee": 0.0068}},
    "DIVO": {"name": "Amplify CWP Enhanced Dividend", "freq": 12, "rebal": "배당성장 20~30종목 선별 및 전술적 커버드콜 (액티브 운용)", "kr": {"ticker": "441640.KS", "name": "KODEX 미국배당커버드콜액티브", "fee": 0.39}},
    "QQQM": {"name": "Invesco NASDAQ 100 ETF", "freq": 4, "rebal": "매년 12월 정기 종목 교체 및 3·6·9·12월 분기 비중 재조정", "kr": {"ticker": "133690.KS", "name": "TIGER 미국나스닥100", "fee": 0.0068}},
}

SECTOR_KO = {
    "technology": "정보기술", "information technology": "정보기술",
    "financial_services": "금융", "financials": "금융",
    "healthcare": "헬스케어", "health care": "헬스케어",
    "consumer_defensive": "필수소비재", "consumer staples": "필수소비재",
    "consumer_cyclical": "임의소비재", "consumer discretionary": "임의소비재",
    "industrials": "산업재", "energy": "에너지",
    "communication_services": "커뮤니케이션", "communication services": "커뮤니케이션",
    "utilities": "유틸리티", "basic_materials": "소재", "materials": "소재",
    "realestate": "부동산", "real estate": "부동산"
}

def split_factor(ticker, ex_str):
    f = 1
    for sp in SPLITS.get(ticker, []):
        if ex_str < sp["date"]:
            f *= sp["ratio"]
    return f

def adj_div(ticker, ex_str, amt, is_raw):
    return (amt / split_factor(ticker, ex_str)) if is_raw == 1 else amt

def _parse_date(s):
    if not s:
        return None
    txt = re.sub(r"\s+", " ", str(s).strip())
    if not txt or txt.upper() in ("N/A", "NA", "-", "--", "TBD", "NONE"):
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d, %Y", "%B %d, %Y", "%Y.%m.%d"):
        try:
            return datetime.strptime(txt, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None

def _parse_dollar(s):
    if s is None:
        return None
    txt = str(s).strip()
    if not txt or "%" in txt or txt.upper() in ("N/A", "NA", "-", "--", "NONE"):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", txt.replace(",", ""))
    if not m:
        return None
    val = float(m.group(1))
    return round(val, 6) if 0 < val < 100 else None

def _nearest_close(dt_str, close_map, sorted_dates):
    if dt_str in close_map:
        return close_map[dt_str]
    for d in reversed(sorted_dates):
        if d <= dt_str:
            return close_map[d]
    return None

def _merge_div_layer(base_rows, override_rows):
    """우선순위가 높은 override_rows를 base_rows 위에 병합 (배당락일 ±4일 시차 자동 교체)."""
    if not override_rows:
        return base_rows
    off_dates = []
    for r in override_rows:
        try:
            off_dates.append(datetime.strptime(r[0], "%Y-%m-%d").date())
        except Exception:
            continue
    kept = []
    for br in base_rows:
        try:
            bd = datetime.strptime(br[0], "%Y-%m-%d").date()
        except Exception:
            kept.append(br)
            continue
        if any(abs((bd - od).days) <= 4 for od in off_dates):
            continue
        kept.append(br)
    merged = kept + list(override_rows)
    merged.sort(key=lambda z: z[0])
    return merged

def _parse_div_table_html(html, source_name, close_map, sorted_dates, is_raw=1):
    soup = BeautifulSoup(html, "html.parser")
    best_rows = {}
    for table in soup.find_all("table"):
        trs = table.find_all("tr")
        if len(trs) < 2:
            continue
        headers = [c.get_text(" ", strip=True).lower() for c in trs[0].find_all(["th", "td"])]
        ex_col = next((i for i, h in enumerate(headers) if ("ex" in h and "date" in h) or "ex-date" in h or "ex/eff" in h or "ex div" in h), None)
        pay_col = next((i for i, h in enumerate(headers) if "pay" in h), None)
        amt_col = next((i for i, h in enumerate(headers) if i != ex_col and any(k in h for k in ["amount", "cash", "distribution", "dividend", "per share"]) and not any(bad in h for bad in ["rate", "yield", "%", "type", "date", "freq"])), None)
        if ex_col is None or amt_col is None:
            continue
        found = {}
        for tr in trs[1:]:
            tds = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
            if max(ex_col, amt_col) >= len(tds):
                continue
            ex = _parse_date(tds[ex_col])
            amt = _parse_dollar(tds[amt_col])
            pay = _parse_date(tds[pay_col]) if (pay_col is not None and pay_col < len(tds)) else ""
            if not ex or amt is None:
                continue
            if ex in found:
                found[ex][1] = round(found[ex][1] + amt, 6)
                if not found[ex][4] and pay:
                    found[ex][4] = pay
            else:
                found[ex] = [ex, amt, _nearest_close(ex, close_map, sorted_dates), is_raw, pay or "", source_name]
        if len(found) > len(best_rows):
            best_rows = found
    return sorted(best_rows.values(), key=lambda z: z[0])

# ---- 배당 수집 1순위: 운용사 공식 홈페이지 ----
def fetch_official_dividends(ticker, close_map, sorted_dates):
    if ticker not in OFFICIAL_DIV_URLS:
        print(f"[{ticker}] 공식 배당표 URL 미등록 -> Nasdaq 공식 API로 이동")
        return []
    url, label = OFFICIAL_DIV_URLS[ticker]
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        print(f"[{ticker}] Official dividend GET {url} -> HTTP {r.status_code}")
        r.raise_for_status()
        rows = _parse_div_table_html(r.text, label, close_map, sorted_dates, is_raw=1)
        print(f"[{ticker}] Official dividend parsed: {len(rows)} rows")
        return rows
    except Exception as ex:
        print(f"[WARN] Official dividend fetch failed for {ticker}: {ex}")
        return []

# ---- 배당 수집 2순위: Nasdaq 공식 배당 API ----
def fetch_nasdaq_dividends(ticker, close_map, sorted_dates):
    url = f"https://api.nasdaq.com/api/quote/{ticker}/dividends?assetclass=etf"
    h = {
        **HEADERS,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/",
    }
    try:
        r = requests.get(url, headers=h, timeout=15)
        print(f"[{ticker}] Nasdaq dividend GET -> HTTP {r.status_code}")
        r.raise_for_status()
        rows = (((r.json() or {}).get("data") or {}).get("dividends") or {}).get("rows") or []
        if not rows:
            print(f"[WARN] Nasdaq dividends returned 0 rows for {ticker}")
            return []
        merged = {}
        for x in rows:
            ex = _parse_date(x.get("exOrEffDate"))
            amt = _parse_dollar(x.get("amount"))
            pay = _parse_date(x.get("paymentDate")) or ""
            if not ex or amt is None:
                continue
            if ex in merged:
                merged[ex][1] = round(merged[ex][1] + amt, 6)
                if not merged[ex][4] and pay:
                    merged[ex][4] = pay
            else:
                merged[ex] = [ex, amt, _nearest_close(ex, close_map, sorted_dates), 1, pay, "Nasdaq 공식 API"]
        res = sorted(merged.values(), key=lambda z: z[0])
        print(f"[{ticker}] Nasdaq dividend parsed: {len(res)} rows")
        return res
    except Exception as ex:
        print(f"[WARN] Nasdaq dividend fetch failed for {ticker}: {ex}")
        return []

# ---- 배당 수집 0순위: data/dividends_raw.json (수동 공식 원배당 우선 덮어쓰기) ----
def normalize_raw_json(rows, close_map, sorted_dates):
    out = []
    for row in (rows or []):
        ex = _parse_date(row.get("ex", ""))
        pay = _parse_date(row.get("pay", "")) or ""
        amt = _parse_dollar(row.get("amount", ""))
        if not ex or amt is None:
            continue
        out.append([ex, amt, _nearest_close(ex, close_map, sorted_dates), 1, pay, str(row.get("source") or "공식 원배당(수동)")])
    out.sort(key=lambda r: r[0])
    return out

def _clean_weight(val):
    s = str(val).replace("%", "").replace(",", "").strip()
    try:
        return round(float(s), 2)
    except Exception:
        return 0.0

def _map_sector(s):
    if not s or str(s).lower() in ("nan", "none", "-", ""):
        return ""
    k = str(s).strip().lower()
    return SECTOR_KO.get(k, str(s).strip())

def _parse_holdings_df(df):
    cols = {str(c).strip().lower(): c for c in df.columns}
    sym_col = next((v for k, v in cols.items() if any(x in k for x in ["ticker", "symbol", "stockticker"])), None)
    name_col = next((v for k, v in cols.items() if any(x in k for x in ["name", "security", "description", "holding"])), None)
    wt_col = next((v for k, v in cols.items() if any(x in k for x in ["weight", "% of", "percent", "net assets"])), None)
    sec_col = next((v for k, v in cols.items() if "sector" in k), None)
    if not sym_col or not wt_col:
        return []
    items = []
    for _, row in df.iterrows():
        sym = str(row.get(sym_col, "")).strip()
        if not sym or sym.lower() in ("nan", "none", "-", "cash", "other", "total"):
            continue
        w = _clean_weight(row.get(wt_col, 0))
        if w <= 0:
            continue
        nm = str(row.get(name_col, sym)).strip() if name_col else sym
        if not nm or nm.lower() == "nan":
            nm = sym
        sec = _map_sector(row.get(sec_col, "")) if sec_col else ""
        items.append([sym, nm, w, sec])
    if items and sum(x[2] for x in items[:10]) <= 1.5:
        items = [[s, n, round(w * 100, 2), sec] for s, n, w, sec in items]
    items.sort(key=lambda x: x[2], reverse=True)
    return items

# ---- 5개 운용사 공식 홈페이지 전체 종목 수집기 (실패 시에만 Yahoo 백업) ----
def fetch_official_schd():
    r = requests.get("https://www.schwabassetmanagement.com/allholdings/SCHD", headers=HEADERS, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    items = []
    for tr in soup.select("table tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) >= 4:
            wt = next((_clean_weight(x) for x in tds if "%" in x), 0.0)
            sym = next((x for x in tds if re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", x)), None)
            if sym and wt > 0:
                nm = next((x for x in tds if x != sym and "%" not in x and len(x) > 3 and not re.fullmatch(r"[\d,.$BMK]+", x)), sym)
                items.append([sym, nm, wt, ""])
    if not items:
        for df in pd.read_html(io.StringIO(r.text)):
            items = _parse_holdings_df(df)
            if items:
                break
    items.sort(key=lambda x: x[2], reverse=True)
    return items

def fetch_official_spym():
    for tk in ("spym", "splg"):
        url = f"https://www.ssga.com/library-content/products/fund-data/etfs/us/holdings-daily-us-en-{tk}.xlsx"
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code == 200:
            raw = pd.read_excel(io.BytesIO(r.content), header=None)
            hdr_idx = next((i for i, row in raw.iterrows() if any("ticker" in str(v).lower() for v in row.values)), 4)
            df = pd.read_excel(io.BytesIO(r.content), skiprows=hdr_idx)
            items = _parse_holdings_df(df)
            if items:
                return items
    return []

def fetch_official_qqqm():
    url = "https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/46138G649/holdings/fund?idType=cusip&productType=ETF"
    invesco_headers = {**HEADERS, "Accept": "application/json, text/plain, */*", "Referer": "https://www.invesco.com/", "Origin": "https://www.invesco.com"}
    r = requests.get(url, headers=invesco_headers, timeout=20)
    r.raise_for_status()
    data = r.json()
    rows = data.get("holdings", data if isinstance(data, list) else [])
    items = []
    for x in rows:
        sym = str(x.get("ticker") or x.get("holdingTicker") or "").strip()
        nm = str(x.get("holdingName") or x.get("name") or sym).strip()
        w = _clean_weight(x.get("percentageOfTotalNetAssets") or x.get("weight") or 0)
        sec = _map_sector(x.get("sector") or "")
        if sym and w > 0:
            items.append([sym, nm, w, sec])
    items.sort(key=lambda x: x[2], reverse=True)
    return items

def fetch_csv_from_page(page_url, keyword=""):
    r = requests.get(page_url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    csv_url = None
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if ".csv" in href.lower() and (not keyword or keyword.lower() in href.lower()):
            csv_url = requests.compat.urljoin(page_url, href)
            break
    if not csv_url:
        return []
    cr = requests.get(csv_url, headers=HEADERS, timeout=20)
    cr.raise_for_status()
    lines = cr.text.splitlines()
    skip = next((i for i, l in enumerate(lines[:10]) if any(k in l.lower() for k in ["ticker", "symbol", "weight"])), 0)
    df = pd.read_csv(io.StringIO("\n".join(lines[skip:])))
    return _parse_holdings_df(df)

def fetch_official_holdings(ticker):
    try:
        if ticker == "SCHD": return fetch_official_schd(), "Schwab 공식 홈페이지"
        if ticker == "SPYM": return fetch_official_spym(), "State Street 공식 홈페이지"
        if ticker == "QQQM": return fetch_official_qqqm(), "Invesco 공식 API"
        if ticker == "DIVO": return fetch_csv_from_page("https://amplifyetfs.com/divo-holdings/"), "Amplify 공식 홈페이지"
        if ticker == "SPYI": return fetch_csv_from_page("https://neosfunds.com/spyi/", "spyi"), "NEOS 공식 홈페이지"
    except Exception as ex:
        print(f"[WARN] Official holdings fetch failed for {ticker}: {ex}")
    return [], None

def get_fx():
    fx = yf.Ticker("USDKRW=X").history(period="5d")["Close"].dropna()
    return round(float(fx.iloc[-1]), 2) if len(fx) else 1400.0

def get_holdings(ticker, t):
    items, source = fetch_official_holdings(ticker)
    sectors = []
    sec_counts = {}
    for x in items:
        if len(x) >= 4 and x[3]:
            sec_counts[x[3]] = sec_counts.get(x[3], 0) + 1
    try:
        fd = t.funds_data
        if fd is not None:
            if not items:
                th = getattr(fd, "top_holdings", None)
                if th is not None and not th.empty:
                    for sym, row in th.iterrows():
                        w = float(row.get("Holding Percent", 0)) * 100
                        items.append([str(sym), str(row.get("Name", sym)), round(w, 2), ""])
                    source = "Yahoo Finance (백업)"
            sw = getattr(fd, "sector_weightings", None)
            if isinstance(sw, dict):
                for k, v in sw.items():
                    if v and float(v) > 0:
                        sk = SECTOR_KO.get(k, k)
                        sectors.append([sk, round(float(v) * 100, 2), sec_counts.get(sk, 0)])
                sectors.sort(key=lambda x: x[1], reverse=True)
    except Exception:
        pass
    print(f"[{ticker}] Holdings source: {source} ({len(items)} items)")
    return items, sectors, (source or "Yahoo Finance")

def update_rebalance_log(rebal_list, items, sectors, today, source):
    if not items:
        return rebal_list
    top = items[:10]
    rebal_list = list(rebal_list or [])
    if not rebal_list:
        rebal_list.append({
            "date": today, "kind": f"초기 기준 기록 ({source})",
            "note": f"자동 추적 시작 · 출처: {source}",
            "in": [], "out": [], "sec_in": [], "sec_out": [],
            "top": top, "sectors": sectors
        })
        return rebal_list

    last = rebal_list[-1]
    if last.get("date") == today:
        return rebal_list

    prev_top = last.get("top", [])
    prev_map = {x[0]: x[2] for x in prev_top}
    cur_map = {x[0]: x[2] for x in top}

    in_list = [f"{x[1]} ({x[0]})" for x in top if x[0] not in prev_map]
    out_list = [f"{x[1]} ({x[0]})" for x in prev_top if x[0] not in cur_map]
    max_diff = max([abs(cur_map[k] - prev_map[k]) for k in cur_map if k in prev_map], default=0.0)

    prev_secs = {x[0] for x in last.get("sectors", [])}
    cur_secs = {x[0] for x in sectors}
    sec_in = sorted(list(cur_secs - prev_secs)) if prev_secs else []
    sec_out = sorted(list(prev_secs - cur_secs)) if prev_secs else []

    if in_list or out_list or max_diff >= 0.5 or sec_in or sec_out:
        kind = "종목 변동 감지" if (in_list or out_list) else "비중 변동 감지"
        rebal_list.append({
            "date": today, "kind": f"{kind} ({source})",
            "note": f"직전 기록({last.get('date')}) 대비 자동 감지 · 출처: {source}",
            "in": in_list, "out": out_list, "sec_in": sec_in, "sec_out": sec_out,
            "top": top, "sectors": sectors
        })
    return rebal_list

def estimate_next_div(last_ex_str, freq):
    try:
        dt = datetime.strptime(last_ex_str, "%Y-%m-%d").date()
        add_m = 1 if freq == 12 else 3
        y = dt.year + (dt.month - 1 + add_m) // 12
        m = (dt.month - 1 + add_m) % 12 + 1
        d = min(dt.day, 28)
        ex = date(y, m, d)
        pay = ex + timedelta(days=5)
        return {"ex": ex.strftime("%Y-%m-%d"), "pay": pay.strftime("%Y-%m-%d"), "q": f"{y}년 {(m-1)//3+1}분기" if freq == 4 else f"{y}년 {m}월"}
    except Exception:
        return None

def fetch_etf(ticker, meta, prev_history, official_rows, today):
    t = yf.Ticker(ticker)
    hist = t.history(period="max", auto_adjust=False)
    if hist.empty:
        return None
    hist.index = hist.index.tz_localize(None)

    sub = hist[["Close", "Adj Close"]].dropna()
    prices = [[d.strftime("%Y-%m-%d"), round(float(r["Close"]), 2), round(float(r["Adj Close"]), 4)] for d, r in sub.iterrows()]
    close_map = {r[0]: r[1] for r in prices}
    sorted_dates = [r[0] for r in prices]

    # 배당 병합 우선순위: Yahoo(3순위 백업) < Nasdaq 공식 API(2순위) < 운용사 공식 페이지(1순위) < dividends_raw.json(0순위)
    divs_s = hist["Dividends"][hist["Dividends"] > 0]
    yahoo_divs = [[d.strftime("%Y-%m-%d"), round(float(v), 6), close_map.get(d.strftime("%Y-%m-%d")), 0, "", "Yahoo Finance (백업)"] for d, v in divs_s.items()]
    nasdaq_divs = fetch_nasdaq_dividends(ticker, close_map, sorted_dates)
    official_divs = fetch_official_dividends(ticker, close_map, sorted_dates)
    manual_divs = normalize_raw_json(official_rows, close_map, sorted_dates)

    divs = list(yahoo_divs)
    if nasdaq_divs:
        divs = _merge_div_layer(divs, nasdaq_divs)
    if official_divs:
        divs = _merge_div_layer(divs, official_divs)
    if manual_divs:
        divs = _merge_div_layer(divs, manual_divs)

    src_counts = {}
    for r in divs:
        src_counts[r[5]] = src_counts.get(r[5], 0) + 1
    print(f"[{ticker}] Final dividend sources: {src_counts}")

    if ticker == "SCHD":
        for r in divs:
            if r[0] >= "2024-01-01":
                print(f"  [SCHD ROW] ex={r[0]} raw={r[1]} isRaw={r[3]} adj={adj_div(ticker, r[0], r[1], r[3]):.6f} pay={r[4] or '-'} src={r[5]}")
        y24 = [adj_div(ticker, r[0], r[1], r[3]) for r in divs if r[0].startswith("2024-")]
        y25 = [adj_div(ticker, r[0], r[1], r[3]) for r in divs if r[0].startswith("2025-")]
        if y24 and y25:
            s24, s25 = sum(y24), sum(y25)
            print(f"[SCHD VERIFY] 2024({len(y24)}회)={s24:.6f}, 2025({len(y25)}회)={s25:.6f}, YoY={(s25/s24-1)*100:.2f}%")

    last_price = round(float(hist["Close"].dropna().iloc[-1]), 2)
    one_yr_ago = (hist.index.max() - pd.DateOffset(days=366)).strftime("%Y-%m-%d")
    ttm_divs = [r for r in divs if r[0] > one_yr_ago]
    ttm = round(sum(adj_div(ticker, r[0], r[1], r[3]) for r in ttm_divs), 4)
    yld = round(ttm / last_price * 100, 2) if last_price else 0.0

    sec_yield = None
    try:
        info = t.info or {}
        sy = info.get("yield") or info.get("trailingAnnualDividendYield")
        if sy:
            sec_yield = round(float(sy) * 100, 2)
    except Exception:
        pass

    monthly_est = [0.0] * 12
    for r in ttm_divs:
        m_idx = int(r[0][5:7]) - 1
        monthly_est[m_idx] = round(monthly_est[m_idx] + adj_div(ticker, r[0], r[1], r[3]), 4)

    items, sectors, source = get_holdings(ticker, t)
    ym = today[:7]
    hm = list(prev_history or [])
    if items:
        snap = {"month": ym, "asOf": today, "source": source, "top": items[:10], "sectors": sectors}
        idx = next((i for i, x in enumerate(hm) if x.get("month") == ym), None)
        if idx is not None: hm[idx] = snap
        else: hm.append(snap)

    kr_data = None
    if meta["kr"]:
        kt = yf.Ticker(meta["kr"]["ticker"])
        kh = kt.history(period="2y", auto_adjust=False)
        if not kh.empty:
            kh.index = kh.index.tz_localize(None)
            k_price = round(float(kh["Close"].dropna().iloc[-1]), 0)
            k_divs = kh["Dividends"][kh["Dividends"] > 0]
            k_ttm_s = k_divs[k_divs.index > (kh.index.max() - pd.DateOffset(days=366))]
            k_ttm = round(float(k_ttm_s.sum()), 0)
            k_yld = round(k_ttm / k_price * 100, 2) if k_price else 0.0
            k_1y = kh[kh.index >= (kh.index.max() - pd.DateOffset(years=1))]["Adj Close"].dropna()
            k_tr1y = round((float(k_1y.iloc[-1]) / float(k_1y.iloc[0]) - 1) * 100, 2) if len(k_1y) > 1 else None
            kr_data = {
                "ticker": meta["kr"]["ticker"].replace(".KS", ""), "name": meta["kr"]["name"],
                "fee": meta["kr"]["fee"], "price": k_price, "ttm": k_ttm,
                "count": int(len(k_ttm_s)), "yield": k_yld, "tr1y": k_tr1y,
            }

    next_div = estimate_next_div(divs[-1][0], meta["freq"]) if divs else None

    return {
        "ticker": ticker, "name": meta["name"], "freq": meta["freq"], "rebal_desc": meta["rebal"],
        "price": last_price, "ttm": ttm, "yield": yld, "sec_yield": sec_yield,
        "next_div": next_div, "monthly_est": monthly_est, "prices": prices, "dividends": divs,
        "holdings": {"asOf": today, "source": source, "items": items, "sectors": sectors},
        "holdings_monthly": hm, "kr": kr_data,
        "_adj": hist["Adj Close"].dropna(), "_items": items, "_sectors": sectors, "_source": source,
    }

def main():
    today = datetime.now(KST).strftime("%Y-%m-%d")
    prev_data = {}
    if os.path.exists("data/dashboard.json"):
        try:
            with open("data/dashboard.json", "r", encoding="utf-8") as f:
                prev_data = json.load(f).get("etfs", {})
        except Exception:
            pass

    raw_div_data = {}
    if os.path.exists("data/dividends_raw.json"):
        try:
            with open("data/dividends_raw.json", "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    raw_div_data = loaded
        except Exception as ex:
            print(f"[WARN] Failed to load data/dividends_raw.json: {ex}")

    rebal_data = {tk: [] for tk in ETFS.keys()}
    if os.path.exists("data/rebalance.json"):
        try:
            with open("data/rebalance.json", "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    rebal_data.update(loaded)
        except Exception:
            pass

    fx = get_fx()
    out_etfs, adj_map = {}, {}
    for tk, meta in ETFS.items():
        prev_hm = prev_data.get(tk, {}).get("holdings_monthly", [])
        official_rows = raw_div_data.get(tk, [])
        res = fetch_etf(tk, meta, prev_hm, official_rows, today)
        if res:
            adj_map[tk] = res.pop("_adj")
            items, secs, src = res.pop("_items"), res.pop("_sectors"), res.pop("_source")
            rebal_data[tk] = update_rebalance_log(rebal_data.get(tk, []), items, secs, today, src)
            out_etfs[tk] = res

    df_tr = pd.DataFrame(adj_map).dropna()
    tr_rows = [[d.strftime("%Y-%m-%d")] + [round(float(r[tk]), 4) for tk in ETFS.keys()] for d, r in df_tr.iterrows()]

    payload = {
        "updated": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "fx": fx, "withholding": 0.15, "splits": SPLITS,
        "tickers": list(ETFS.keys()), "etfs": out_etfs,
        "tr_compare": {"start": tr_rows[0][0] if tr_rows else "", "asOf": tr_rows[-1][0] if tr_rows else "", "rows": tr_rows},
    }

    os.makedirs("data", exist_ok=True)
    with open("data/dashboard.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    with open("data/rebalance.json", "w", encoding="utf-8") as f:
        json.dump(rebal_data, f, ensure_ascii=False, indent=2)
    print("Updated data/dashboard.json and data/rebalance.json successfully.")

if __name__ == "__main__":
    main()
