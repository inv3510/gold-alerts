import os
import json
import time
import numpy as np
import pandas as pd
import requests

WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "")
ACCOUNT_USD = float(os.environ.get("ACCOUNT_USD") or 0)   # optional: for lot size hints
TEST = os.environ.get("TEST") == "1"

# name: (Yahoo ticker, usual name on MT5 brokers)
MARKETS = {
    "EURUSD": ("EURUSD=X", "EURUSD"),
    "GBPUSD": ("GBPUSD=X", "GBPUSD"),
    "USDJPY": ("JPY=X", "USDJPY"),
    "AUDUSD": ("AUDUSD=X", "AUDUSD"),
    "USDCAD": ("CAD=X", "USDCAD"),
    "NZDUSD": ("NZDUSD=X", "NZDUSD"),
    "USDCHF": ("CHF=X", "USDCHF"),
    "GOLD": ("GC=F", "XAUUSD"),
    "SILVER": ("SI=F", "XAGUSD"),
    "PLATINUM": ("PL=F", "XPTUSD"),
    "CRUDE": ("CL=F", "USOIL"),
    "SP500": ("ES=F", "US500"),
    "NASDAQ": ("NQ=F", "US100 / NAS100"),
    "BITCOIN": ("BTC-USD", "BTCUSD"),
    "ETHEREUM": ("ETH-USD", "ETHUSD"),
}
FX = {"EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "NZDUSD", "USDCHF"}

FAST, SLOW = 20, 50        # EMA cross
K, RR = 1.5, 3             # stop = 1.5 ATR, target = 3 x the stop
MAX_HOLD = 20              # days
RISK_PCT = 0.5             # % of account risked per trade
STATE_FILE = "trend_state.json"


def send(text):
    if not WEBHOOK:
        print(text)
        return
    chunks, cur = [], ""
    for ln in text.split("\n"):
        if len(cur) + len(ln) + 1 > 1800:
            chunks.append(cur)
            cur = ""
        cur += ln + "\n"
    if cur.strip():
        chunks.append(cur)
    for ch in chunks:
        try:
            r = requests.post(WEBHOOK, json={"content": ch},
                              headers={"User-Agent": "TrendDaily/1.0"}, timeout=20)
            if r.status_code >= 300:
                print("Discord error:", r.status_code)
        except Exception as ex:
            print("Discord error:", type(ex).__name__)
        time.sleep(0.5)


def load(ticker):
    import yfinance as yf
    df = yf.download(ticker, period="2y", interval="1d",
                     auto_adjust=True, progress=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df[["Open", "High", "Low", "Close"]].dropna()


def prep(df):
    d = df.copy()
    idx = pd.DatetimeIndex(d.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    d.index = idx
    today = pd.Timestamp.now(tz="UTC").tz_localize(None).normalize()
    d = d[d.index.normalize() < today]          # only finished daily candles
    c = d["Close"]
    d["f"] = c.ewm(span=FAST, adjust=False).mean()
    d["s"] = c.ewm(span=SLOW, adjust=False).mean()
    pc = c.shift(1)
    tr = pd.concat([d["High"] - d["Low"], (d["High"] - pc).abs(),
                    (d["Low"] - pc).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    return d.dropna()


def cross_signals(d):
    change = (d["f"] > d["s"]).astype(int).diff()
    return (change == 1).values, (change == -1).values


def analyze(d):
    o, h, l, c = (d[x].values for x in ("Open", "High", "Low", "Close"))
    atr = d["atr"].values
    L, S = cross_signals(d)
    n = len(d)
    res = {"date": d.index[-1], "close": float(c[-1]), "atr": float(atr[-1]),
           "new": None, "open": []}
    if L[-1]:
        res["new"] = 1
    elif S[-1]:
        res["new"] = -1
    cand = np.flatnonzero(L | S)
    cand = cand[(cand >= max(0, n - 90)) & (cand <= n - 2)]
    last = -1
    for i in cand:
        if i < last:
            continue
        direction = 1 if L[i] else -1
        entry = float(o[i + 1])
        risk = float(K * atr[i])
        if risk <= 0:
            continue
        stop = entry - direction * risk
        tp = entry + direction * RR * risk
        end = min(n - 1, i + 1 + MAX_HOLD)
        hit = False
        j = i + 1
        for j in range(i + 1, end + 1):
            if direction == 1:
                hs, ht = l[j] <= stop, h[j] >= tp
            else:
                hs, ht = h[j] >= stop, l[j] <= tp
            if hs or ht:
                hit = True
                break
        if hit or (i + 1 + MAX_HOLD) < n - 1:
            last = j
            continue
        res["open"].append({
            "dir": direction, "entry": entry, "stop": stop, "tp": tp, "risk": risk,
            "day": n - 1 - i,
            "r_now": direction * (float(c[-1]) - entry) / risk,
            "close_now": (i + 1 + MAX_HOLD) <= n - 1,
        })
        break
    return res


def pip_size(name):
    return 0.01 if name.endswith("JPY") else 0.0001


def fmt_price(name, x):
    if name in FX:
        return f"{x:.3f}" if name.endswith("JPY") else f"{x:.5f}"
    return f"{x:,.2f}"


def fmt_dist(name, dist, price):
    if name in FX:
        return f"{dist / pip_size(name):.0f} pips"
    return f"{dist:,.2f} points ({dist / price * 100:.1f}%)"


def lots_for(name, price, dist):
    if ACCOUNT_USD <= 0 or name not in FX:
        return None
    if name == "USDJPY":
        pv = 1000 / price
    elif name in ("USDCAD", "USDCHF"):
        pv = 10 / price
    else:
        pv = 10.0
    pips = dist / pip_size(name)
    lots = (ACCOUNT_USD * RISK_PCT / 100) / (pips * pv)
    return float(np.floor(lots * 100) / 100)


def build_report(results, failed):
    asof = max(r["date"] for r in results.values()).strftime("%a %d %b")
    lines = [f"📊 Daily trend report (data up to {asof})", ""]
    new_n = open_n = 0

    lines.append("NEW SIGNALS (enter at today's open):")
    for name, r in results.items():
        if not r["new"]:
            continue
        new_n += 1
        side = "BUY" if r["new"] == 1 else "SELL"
        icon = "🟢" if r["new"] == 1 else "🔴"
        risk = K * r["atr"]
        word_s, word_t = ("below", "above") if r["new"] == 1 else ("above", "below")
        lines.append(f"{icon} {side} {name} ({MARKETS[name][1]})")
        lines.append(f"  Stop: {fmt_dist(name, risk, r['close'])} {word_s} your entry")
        lines.append(f"  Target: {fmt_dist(name, RR * risk, r['close'])} {word_t} your entry")
        lines.append(f"  Reference price {fmt_price(name, r['close'])} (use distances from YOUR fill)")
        lots = lots_for(name, r["close"], risk)
        if lots is not None:
            if lots < 0.01:
                lines.append("  Lot size: below 0.01, too big a stop for your account, skip")
            else:
                lines.append(f"  Lot for {RISK_PCT}% of ${ACCOUNT_USD:,.0f}: about {lots:.2f}")
        lines.append("")
    if new_n == 0:
        lines.append("None today.")
        lines.append("")

    lines.append("OPEN TRADES (if you took every signal):")
    for name, r in results.items():
        for t in r["open"]:
            open_n += 1
            side = "BUY" if t["dir"] == 1 else "SELL"
            tag = "  <- CLOSE NOW (time limit)" if t["close_now"] else ""
            lines.append(
                f"• {side} {name}: day {t['day']} of {MAX_HOLD + 1} | entry {fmt_price(name, t['entry'])}"
                f" | stop {fmt_price(name, t['stop'])} | target {fmt_price(name, t['tp'])}"
                f" | now {t['r_now']:+.1f}R{tag}")
    if open_n == 0:
        lines.append("None.")
    lines.append("")
    total = open_n + new_n
    lines.append(f"If you took everything: {total} trades x {RISK_PCT}% = {total * RISK_PCT:.1f}% of your account at risk.")
    if total * RISK_PCT > 3:
        lines.append("That is a lot. Take fewer signals or lower the risk per trade.")
    lines.append("Exits: stop, target, or day 21 at the close, whichever comes first.")
    if failed:
        lines.append("Could not load: " + ", ".join(failed))
    lines.append("Forward test on demo first. Not financial advice.")
    return "\n".join(lines)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def main():
    results, failed = {}, []
    for name, (ticker, _) in MARKETS.items():
        try:
            d = prep(load(ticker))
            if len(d) < 80:
                failed.append(name)
                continue
            results[name] = analyze(d)
        except Exception as ex:
            print(name, "error:", type(ex).__name__)
            failed.append(name)
        time.sleep(0.3)
    if not results:
        print("No data at all")
        return
    state = load_state()
    key = str(max(r["date"] for r in results.values()).date())
    if not TEST and state.get("last") == key:
        print("Already sent for", key)
        return
    send(build_report(results, failed))
    if not TEST:
        state["last"] = key
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)


if __name__ == "__main__":
    main()
