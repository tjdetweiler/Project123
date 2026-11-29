"""Daily penny-stock short squeeze scan. Writes docs/data.json for the phone page."""
import ftplib, io, json, os, time, datetime as dt
import yfinance as yf

MIN_FEE = 1.0          # IBKR borrow fee % needed to be considered
MAX_UNIVERSE = 800     # cap on symbols checked (highest borrow fee first)
MIN_PRICE, MAX_PRICE = 0.2, 5.0
MIN_AVG_VOL = 300_000
DOCS = "docs"
HIST = os.path.join(DOCS, "history.json")


def ib_fees():
    """Interactive Brokers public short-stock file: borrow fee % by symbol."""
    ftp = ftplib.FTP("ftp2.interactivebrokers.com", timeout=60)
    ftp.login("shortstock", "")
    buf = io.BytesIO()
    ftp.retrbinary("RETR usa.txt", buf.write)
    ftp.quit()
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
    base = prev[0]
    diff = fee - base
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


def main():
    today = dt.date.today().isoformat()
    fees = ib_fees()
    uni = sorted([s for s, f in fees.items() if f >= MIN_FEE], key=lambda s: -fees[s])[:MAX_UNIVERSE]
    print("universe", len(uni))

    hist = {}
    if os.path.exists(HIST):
        hist = json.load(open(HIST))
    hist[today] = {s: f for s, f in fees.items() if f >= MIN_FEE / 2}
    for d in sorted(hist)[:-30]:
        del hist[d]

    frames = bars(uni)
    cands = []
    for s, d in frames.items():
        p = float(d["Close"].iloc[-1])
        avg = float(d["Volume"].iloc[-21:-1].mean())
        if not (MIN_PRICE <= p <= MAX_PRICE) or avg < MIN_AVG_VOL:
            continue
        rv = float(d["Volume"].iloc[-1]) / avg if avg else None
        brk = bool(p > float(d["High"].iloc[-21:-1].max()))
        cands.append((s, p, rv, brk, d.index[-1].date().isoformat()))
    print("price/volume survivors", len(cands))

    stocks = []
    for s, p, rv, brk, bar_date in cands:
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
        stocks.append({
            "t": s, "p": round(p, 4), "sf": sf, "dtc": round(float(dtc), 1), "si": si,
            "bf": fees[s], "bft": fee_trend(hist, s, fees[s], today),
            "rv": round(rv, 2) if rv else None, "brk": brk,
            "src": f"Yahoo Finance (short data reported {rep}, price {bar_date}); IBKR borrow fee",
        })
        time.sleep(0.4)

    os.makedirs(DOCS, exist_ok=True)
    json.dump({"asof": dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "stocks": stocks},
              open(os.path.join(DOCS, "data.json"), "w"))
    json.dump(hist, open(HIST, "w"))
    print("found", len(stocks))


if __name__ == "__main__":
    main()
