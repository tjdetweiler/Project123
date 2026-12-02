"""Daily penny-stock short squeeze scan. Writes docs/data.json for the phone page.
Universe and relative volume: TradingView screener (falls back to Yahoo if it fails).
Short float, days to cover, short interest change: Yahoo Finance.
Borrow fee and its trend: Interactive Brokers public file + saved history."""
import ftplib, io, json, os, time, datetime as dt
import yfinance as yf
import requests

MIN_FEE = 1.0            # IBKR borrow fee % used to shortlist candidates
MAX_CHECK = 600          # max symbols sent to the slower Yahoo short-data step
MIN_PRICE, MAX_PRICE = 0.2, 5.0
MIN_AVG_VOL = 300_000
DOCS = "docs"
HIST = os.path.join(DOCS, "history.json")


def ib_fees():
    try:
        ftp = ftplib.FTP("ftp2.interactivebrokers.com", timeout=60)
        ftp.login("shortstock", "")
        buf = io.BytesIO()
        ftp.retrbinary("RETR usa.txt", buf.write)
        ftp.quit()
    except Exception as e:
        print("IBKR fee file failed:", e)
        return {}
    out = {}
    for line in buf.getvalue().decode("utf-8", "ignore").splitlines():
        p = line.split("|")
        if len(p) < 8 or p[0].startswith("#") or p[0] == "SYM" or not p[0].isalpha():
            continue
        try:
            out[p[0]] = float(p[6])
        except ValueError:
            pass
    return out


def fee_trend(hist, sym, fee, today):
    prev = [hist[d][sym] for d in sorted(hist) if d != today and sym in hist[d]][-5:]
    if not prev:
        return None
    base, diff = prev[0], fee - prev[0]
    if diff > max(0.5, 0.1 * base):
        return "up"
    if diff < -max(0.5, 0.1 * base):
        return "down"
    return "flat"


def bars(syms):
    frames = {}
    for i in range(0, len(syms), 200):
        chunk = syms[i:i + 200]
        try:
            df = yf.download(chunk, period="3mo", interval="1d", group_by="ticker",
                             threads=True, progress=False, auto_adjust=False)
        except Exception as e:
            print("download failed", e)
            continue
        for s in chunk:
            try:
                d = (df[s] if len(chunk) > 1 else df).dropna()
                if len(d) >= 21:
                    frames[s] = d
            except Exception:
                pass
    return frames


def metrics(d):
    p = float(d["Close"].iloc[-1])
    avg = float(d["Volume"].iloc[-21:-1].mean())
    rv = float(d["Volume"].iloc[-1]) / avg if avg else None
    brk = bool(p > float(d["High"].iloc[-21:-1].max()))
    return p, avg, rv, brk, d.index[-1].date().isoformat()


def tv_universe():
    """US stocks in the price range with decent volume, straight from TradingView's scanner (no extra package needed)."""
    body = {"markets": ["america"], "symbols": {"query": {"types": []}, "tickers": []}, "options": {"lang": "en"},
            "columns": ["name", "close", "relative_volume_10d_calc", "average_volume_30d_calc"],
            "filter": [{"left": "close", "operation": "in_range", "right": [MIN_PRICE, MAX_PRICE]},
                       {"left": "average_volume_30d_calc", "operation": "greater", "right": MIN_AVG_VOL},
                       {"left": "exchange", "operation": "in_range", "right": ["NASDAQ", "NYSE", "AMEX"]}],
            "sort": {"sortBy": "average_volume_30d_calc", "sortOrder": "desc"}, "range": [0, 3000]}
    r = requests.post("https://scanner.tradingview.com/america/scan", json=body, timeout=60,
                      headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"})
    r.raise_for_status()
    uni = {}
    for row in r.json().get("data", []):
        d = row["d"]
        s = str(d[0])
        if s.isalpha():
            uni[s] = {"p": float(d[1]), "rv": float(d[2]) if d[2] is not None else None}
    print("TradingView universe", len(uni))
    if not uni:
        raise RuntimeError("empty TradingView result")
    return uni


def yahoo_universe(fees):
    """Fallback: shortable symbols from the IBKR file, prices and volume from Yahoo."""
    syms = sorted([s for s, f in fees.items() if f >= MIN_FEE], key=lambda s: -fees[s])[:800]
    uni = {}
    for s, d in bars(syms).items():
        p, avg, rv, brk, _ = metrics(d)
        if MIN_PRICE <= p <= MAX_PRICE and avg >= MIN_AVG_VOL:
            uni[s] = {"p": p, "rv": rv}
    print("Yahoo fallback universe", len(uni))
    return uni


def main():
    today = dt.date.today().isoformat()
    fees = ib_fees()
    hist = json.load(open(HIST)) if os.path.exists(HIST) else {}
    if fees:
        hist[today] = {s: f for s, f in fees.items() if f >= MIN_FEE / 2}
        for d in sorted(hist)[:-30]:
            del hist[d]

    try:
        uni, price_src = tv_universe(), "TradingView"
    except Exception as e:
        print("TradingView failed, using Yahoo fallback:", e)
        uni, price_src = yahoo_universe(fees), "Yahoo Finance"

    # shortlist for the slower short-data step: elevated borrow fee first, then relative volume
    with_fee = sorted([s for s in uni if fees.get(s, 0) >= MIN_FEE], key=lambda s: -fees[s])
    rest = sorted([s for s in uni if s not in with_fee], key=lambda s: -(uni[s]["rv"] or 0))
    check = (with_fee + rest)[:MAX_CHECK]
    print("checking short data for", len(check))

    hits = []
    for s in check:
        try:
            info = yf.Ticker(s).info
        except Exception:
            continue
        sf, dtc = info.get("shortPercentOfFloat"), info.get("shortRatio")
        if sf is None or dtc is None:
            continue
        sf = round(sf * 100, 1)
        if not (sf > 20 and dtc > 3):
            continue
        ss, ssp = info.get("sharesShort"), info.get("sharesShortPriorMonth")
        si = None if not ss or not ssp else ("up" if ss > ssp else "down" if ss < ssp else "flat")
        rep = info.get("dateShortInterest")
        rep = dt.datetime.utcfromtimestamp(rep).date().isoformat() if rep else "?"
        hits.append((s, sf, round(float(dtc), 1), si, rep))
        time.sleep(0.3)

    frames = bars([h[0] for h in hits]) if hits else {}
    stocks = []
    for s, sf, dtc, si, rep in hits:
        p, rv, brk, bar_date = uni[s]["p"], uni[s]["rv"], None, "?"
        if s in frames:
            p2, _, rv2, brk, bar_date = metrics(frames[s])
            p = p2
            rv = rv if rv is not None else rv2
        fee = fees.get(s)
        stocks.append({
            "t": s, "p": round(p, 4), "sf": sf, "dtc": dtc, "si": si,
            "bf": fee, "bft": fee_trend(hist, s, fee, today) if fee is not None else None,
            "rv": round(rv, 2) if rv else None, "brk": brk,
            "src": f"{price_src} price/volume; Yahoo short data reported {rep}; IBKR borrow fee",
        })

    os.makedirs(DOCS, exist_ok=True)
    json.dump({"asof": dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "stocks": stocks},
              open(os.path.join(DOCS, "data.json"), "w"))
    if fees:
        json.dump(hist, open(HIST, "w"))
    print("found", len(stocks))


if __name__ == "__main__":
    main()
