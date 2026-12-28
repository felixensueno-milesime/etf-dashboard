import json, os
from datetime import datetime, timezone, timedelta
import yfinance as yf
import pandas as pd

KST = timezone(timedelta(hours=9))

ETFS = {
    "SCHD": {"name": "Schwab U.S. Dividend Equity", "freq": 4, "kr": {"ticker": "458730.KS", "name": "TIGER 미국배당다우존스", "fee": 0.01}},
    "SPYI": {"name": "NEOS S&P 500 High Income", "freq": 12, "kr": None},
    "SPYM": {"name": "SPDR Portfolio S&P 500 (구 SPLG)", "freq": 4, "kr": {"ticker": "360750.KS", "name": "TIGER 미국S&P500", "fee": 0.0068}},
    "DIVO": {"name": "Amplify CWP Enhanced Dividend", "freq": 12, "kr": {"ticker": "441640.KS", "name": "KODEX 미국배당커버드콜액티브", "fee": 0.39}},
    "QQQ":  {"name": "Invesco QQQ Trust", "freq": 4, "kr": {"ticker": "133690.KS", "name": "TIGER 미국나스닥100", "fee": 0.0068}},
}

SECTOR_KO = {
    "technology": "정보기술", "financial_services": "금융", "healthcare": "헬스케어",
    "consumer_defensive": "필수소비재", "consumer_cyclical": "임의소비재", "industrials": "산업재",
    "energy": "에너지", "communication_services": "커뮤니케이션", "utilities": "유틸리티",
    "basic_materials": "소재", "realestate": "부동산"
}

def get_fx():
    fx = yf.Ticker("USDKRW=X").history(period="5d")["Close"].dropna()
    return round(float(fx.iloc[-1]), 2) if len(fx) else 1400.0

def get_holdings(t):
    top, sectors = [], []
    try:
        fd = t.funds_data
        if fd is not None:
            th = getattr(fd, "top_holdings", None)
            if th is not None and not th.empty:
                for sym, row in th.head(10).iterrows():
                    w = float(row.get("Holding Percent", 0)) * 100
                    top.append([str(sym), str(row.get("Name", sym)), round(w, 2)])
            sw = getattr(fd, "sector_weightings", None)
            if isinstance(sw, dict):
                for k, v in sw.items():
                    if v and float(v) > 0:
                        sectors.append([SECTOR_KO.get(k, k), round(float(v) * 100, 2)])
                sectors.sort(key=lambda x: x[1], reverse=True)
    except Exception:
        pass
    return top, sectors

def update_rebalance_log(rebal_list, top, today):
    if not top:
        return rebal_list
    rebal_list = list(rebal_list or [])
    if not rebal_list:
        rebal_list.append({
            "date": today,
            "kind": "초기 기준 기록 (자동)",
            "note": "자동 추적 시작일 기준 TOP 10",
            "in": [],
            "out": [],
            "top": top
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

    # TOP 10 종목 교체가 있거나 비중이 0.5%p 이상 변했을 때만 자동 기록
    if in_list or out_list or max_diff >= 0.5:
        kind = "종목 변동 감지 (자동)" if (in_list or out_list) else "비중 변동 감지 (자동)"
        rebal_list.append({
            "date": today,
            "kind": kind,
            "note": f"직전 기록({last.get('date')}) 대비 자동 감지",
            "in": in_list,
            "out": out_list,
            "top": top
        })
    return rebal_list

def fetch_etf(ticker, meta, prev_history, today):
    t = yf.Ticker(ticker)
    hist = t.history(period="max", auto_adjust=False)
    if hist.empty:
        return None
    hist.index = hist.index.tz_localize(None)

    sub = hist[["Close", "Adj Close"]].dropna()
    prices = [[d.strftime("%Y-%m-%d"), round(float(r["Close"]), 2), round(float(r["Adj Close"]), 4)] for d, r in sub.iterrows()]

    divs_s = hist["Dividends"][hist["Dividends"] > 0]
    divs = [[d.strftime("%Y-%m-%d"), round(float(v), 4)] for d, v in divs_s.items()]

    last_price = round(float(hist["Close"].dropna().iloc[-1]), 2)
    one_yr_ago = hist.index.max() - pd.DateOffset(days=366)
    ttm_divs = divs_s[divs_s.index > one_yr_ago]
    ttm = round(float(ttm_divs.sum()), 4)
    yld = round(ttm / last_price * 100, 2) if last_price else 0.0

    monthly_est = [0.0] * 12
    for d, v in ttm_divs.items():
        monthly_est[d.month - 1] = round(monthly_est[d.month - 1] + float(v), 4)

    top, sectors = get_holdings(t)
    ym = today[:7]
    hm = list(prev_history or [])
    if top:
        snap = {"month": ym, "asOf": today, "top": top, "sectors": sectors}
        idx = next((i for i, x in enumerate(hm) if x.get("month") == ym), None)
        if idx is not None:
            hm[idx] = snap
        else:
            hm.append(snap)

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
                "ticker": meta["kr"]["ticker"].replace(".KS", ""),
                "name": meta["kr"]["name"],
                "fee": meta["kr"]["fee"],
                "price": k_price,
                "ttm": k_ttm,
                "count": int(len(k_ttm_s)),
                "yield": k_yld,
                "tr1y": k_tr1y,
            }

    return {
        "ticker": ticker,
        "name": meta["name"],
        "freq": meta["freq"],
        "price": last_price,
        "ttm": ttm,
        "yield": yld,
        "monthly_est": monthly_est,
        "prices": prices,
        "dividends": divs,
        "holdings": {"asOf": today, "top": top, "sectors": sectors},
        "holdings_monthly": hm,
        "kr": kr_data,
        "_adj": hist["Adj Close"].dropna(),
        "_top": top,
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
            top = res.pop("_top")
            rebal_data[tk] = update_rebalance_log(rebal_data.get(tk, []), top, today)
            out_etfs[tk] = res

    df_tr = pd.DataFrame(adj_map).dropna()
    tr_rows = [[d.strftime("%Y-%m-%d")] + [round(float(r[tk]), 4) for tk in ETFS.keys()] for d, r in df_tr.iterrows()]

    payload = {
        "updated": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "fx": fx,
        "withholding": 0.15,
        "tickers": list(ETFS.keys()),
        "etfs": out_etfs,
        "tr_compare": {
            "start": tr_rows[0][0] if tr_rows else "",
            "asOf": tr_rows[-1][0] if tr_rows else "",
            "rows": tr_rows,
        },
    }

    os.makedirs("data", exist_ok=True)
    with open("data/dashboard.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    with open("data/rebalance.json", "w", encoding="utf-8") as f:
        json.dump(rebal_data, f, ensure_ascii=False, indent=2)
    print("Updated data/dashboard.json and data/rebalance.json successfully.")

if __name__ == "__main__":
    main()
