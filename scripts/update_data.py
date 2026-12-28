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

def get_fx():
    fx = yf.Ticker("USDKRW=X").history(period="5d")["Close"].dropna()
    return round(float(fx.iloc[-1]), 2) if len(fx) else 1400.0

def fetch_etf(ticker, meta):
    t = yf.Ticker(ticker)
    hist = t.history(period="max", auto_adjust=False)
    if hist.empty:
        return None
    hist.index = hist.index.tz_localize(None)

    # 최근 10년 일별 종가 & 수정주가(TR)
    cutoff = hist.index.max() - pd.DateOffset(years=10)
    sub = hist[hist.index >= cutoff][["Close", "Adj Close"]].dropna()
    prices = [[d.strftime("%Y-%m-%d"), round(float(r["Close"]), 2), round(float(r["Adj Close"]), 4)] for d, r in sub.iterrows()]

    # 배당 이력 및 월별 평균 배당금(최근 1년 기준)
    divs_s = hist["Dividends"][hist["Dividends"] > 0]
    divs = [[d.strftime("%Y-%m-%d"), round(float(v), 4)] for d, v in divs_s.items()]

    last_price = round(float(hist["Close"].dropna().iloc[-1]), 2)
    one_yr_ago = hist.index.max() - pd.DateOffset(days=366)
    ttm_divs = divs_s[divs_s.index > one_yr_ago]
    ttm = round(float(ttm_divs.sum()), 4)
    yld = round(ttm / last_price * 100, 2) if last_price else 0.0

    # 1~12월 월별 예상 배당금 (최근 1년 실제 지급월 패턴 반영)
    monthly_est = [0.0] * 12
    for d, v in ttm_divs.items():
        monthly_est[d.month - 1] = round(monthly_est[d.month - 1] + float(v), 4)

    # 국내상장 ETF 비교 데이터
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
        "kr": kr_data,
        "_adj": hist["Adj Close"].dropna(),
    }

def main():
    fx = get_fx()
    out_etfs = {}
    adj_map = {}

    for tk, meta in ETFS.items():
        res = fetch_etf(tk, meta)
        if res:
            adj_map[tk] = res.pop("_adj")
            out_etfs[tk] = res

    # 5종 공통 거래일 기준 TR 비교 테이블 생성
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
    print("Updated data/dashboard.json successfully.")

if __name__ == "__main__":
    main()
