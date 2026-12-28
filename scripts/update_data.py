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

# 주식분할 이력 (정확한 원배당 분할 보정용)
SPLITS = {
    "SCHD": [{"date": "2024-10-11", "ratio": 3}],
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

# ---- 나스닥 공식 배당 API (소수점 오차 없는 정밀 배당 수집) ----
def fetch_nasdaq_dividends(ticker, close_map):
    try:
        url = f"https://api.nasdaq.com/api/quote/{ticker}/dividends?assetclass=etf"
        h = {**HEADERS, "Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/"}
        r = requests.get(url, headers=h, timeout=15)
        r.raise_for_status()
        rows = (((r.json() or {}).get("data") or {}).get("dividends") or {}).get("rows") or []
        if not rows:
            return None
        splits = SPLITS.get(ticker, [])
        out = []
        for x in rows:
            ex_raw = x.get("exOrEffDate")
            amt_raw = str(x.get("amount", "")).replace("$", "").replace(",", "").strip()
            if not ex_raw or ex_raw == "N/A" or not amt_raw:
                continue
            dt = datetime.strptime(ex_raw, "%m/%d/%Y").strftime("%Y-%m-%d")
            amt = float(amt_raw)
            if amt <= 0:
                continue
            # 분할 이전 원배당을 정확히 분할 비율로 나눔
            for sp in splits:
                if dt < sp["date"]:
                    amt = amt / sp["ratio"]
            out.append([dt, round(amt, 6), close_map.get(dt)])
        out.sort(key=lambda z: z[0])
        # 동일 배당락일 중복 합산
        merged = {}
        for dt, amt, cl in out:
            if dt in merged:
                merged[dt][1] = round(merged[dt][1] + amt, 6)
            else:
                merged[dt] = [dt, amt, cl]
        res = list(merged.values())
        print(f"[{ticker}] Dividends source: Nasdaq 공식 API ({len(res)} rows)")
        return res
    except Exception as ex:
        print(f"[WARN] Nasdaq dividends failed for {ticker}: {ex}")
        return None

# ---- 5개 운용사 공식 홈페이지 전체 종목 수집기 ----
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
        print(f"[WARN] Official fetch failed for {ticker}: {ex}")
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

def fetch_etf(ticker, meta, prev_history, today):
    t = yf.Ticker(ticker)
    hist = t.history(period="max", auto_adjust=False)
    if hist.empty:
        return None
    hist.index = hist.index.tz_localize(None)

    sub = hist[["Close", "Adj Close"]].dropna()
    prices = [[d.strftime("%Y-%m-%d"), round(float(r["Close"]), 2), round(float(r["Adj Close"]), 4)] for d, r in sub.iterrows()]
    close_map = {r[0]: r[1] for r in prices}

    # 1순위: Nasdaq 공식 배당 API, 2순위: Yahoo Finance
    divs = fetch_nasdaq_dividends(ticker, close_map)
    if not divs:
        divs_s = hist["Dividends"][hist["Dividends"] > 0]
        divs = [[d.strftime("%Y-%m-%d"), round(float(v), 6), close_map.get(d.strftime("%Y-%m-%d"))] for d, v in divs_s.items()]

    last_price = round(float(hist["Close"].dropna().iloc[-1]), 2)
    one_yr_ago = (hist.index.max() - pd.DateOffset(days=366)).strftime("%Y-%m-%d")
    ttm_divs = [r for r in divs if r[0] > one_yr_ago]
    ttm = round(sum(r[1] for r in ttm_divs), 4)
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
        monthly_est[m_idx] = round(monthly_est[m_idx] + r[1], 4)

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
        res = fetch_etf(tk, meta, prev_hm, today)
        if res:
            adj_map[tk] = res.pop("_adj")
            items, secs, src = res.pop("_items"), res.pop("_sectors"), res.pop("_source")
            rebal_data[tk] = update_rebalance_log(rebal_data.get(tk, []), items, secs, today, src)
            out_etfs[tk] = res

    df_tr = pd.DataFrame(adj_map).dropna()
    tr_rows = [[d.strftime("%Y-%m-%d")] + [round(float(r[tk]), 4) for tk in ETFS.keys()] for d, r in df_tr.iterrows()]

    payload = {
        "updated": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "fx": fx, "withholding": 0.15, "tickers": list(ETFS.keys()), "etfs": out_etfs,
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
