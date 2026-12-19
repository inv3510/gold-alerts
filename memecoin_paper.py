import os
import json
import time
import random
import datetime as dt
import numpy as np
import requests

WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "")
STATE_FILE = "memecoin_state.json"
API = "https://api.geckoterminal.com/api/v2"
HEADERS = {"Accept": "application/json;version=20230302",
           "User-Agent": "MemecoinPaper/1.0"}
PAUSE = 2.3                      # seconds between requests (free API limit)

# ---- basic safety checks (you can change these) ----
MIN_AGE_MIN = 30                 # ignore tokens younger than 30 minutes
MAX_AGE_H = 48                   # only look at tokens up to 48 hours old
MIN_LIQ = 15000                  # dollars of liquidity in the pool
MIN_VOL_H1 = 5000                # dollars traded in the last hour
MIN_BUYERS_H1 = 30
MIN_SELL_BUY_RATIO = 0.3         # very few sells vs buys can mean you cannot sell
MAX_FDV_LIQ = 50                 # total value vs liquidity
PC1H_MIN, PC1H_MAX = -40, 200    # skip crashes and vertical pumps
MIN_HOLDERS = 100
MAX_TOP10 = 60                   # % held by the 10 biggest wallets

# ---- paper trading ----
MAX_INFO_CALLS = 15
MAX_UPDATE_CALLS = 60
MAX_PICKS_PER_RUN = 5
CONTROL_PER_RUN = 3
CONTROL_MIN_LIQ = 8000
CONTROL_CHANCE = 0.3
SLIP_MAIN, SLIP_STRESS = 0.05, 0.15
FEE = 0.01
DEAD_LIQ = 300
CHECKPOINTS = [("1h", 3600), ("6h", 21600), ("24h", 86400), ("7d", 604800)]
REPORT_HOUR_UTC = 7
POSITION_USD = 20
HOT_PC24 = 300                   # "already ran up" = up 300%+ in the 24h before the pick


def now():
    return int(time.time())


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
                              headers={"User-Agent": "MemecoinPaper/1.0"}, timeout=20)
            if r.status_code >= 300:
                print("Discord error:", r.status_code)
        except Exception as ex:
            print("Discord error:", type(ex).__name__)
        time.sleep(0.5)


def fetch(url, params=None):
    for _ in range(3):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=25)
        except Exception:
            time.sleep(3)
            continue
        if r.status_code == 429:
            time.sleep(20)
            continue
        if r.status_code == 200:
            try:
                return 200, r.json()
            except Exception:
                return 0, None
        return r.status_code, None
    return 0, None


def num(x, default=None):
    try:
        if x is None:
            return default
        return float(x)
    except Exception:
        return default


def parse_pool(p):
    try:
        a = p["attributes"]
        base = p["relationships"]["base_token"]["data"]["id"]
        mint = base.split("_", 1)[1]
        created = dt.datetime.fromisoformat(
            a["pool_created_at"].replace("Z", "+00:00")).timestamp()
        tx = (a.get("transactions") or {}).get("h1") or {}
        vol = (a.get("volume_usd") or {}).get("h1")
        pc = (a.get("price_change_percentage") or {}).get("h1")
        pc24 = (a.get("price_change_percentage") or {}).get("h24")
        return {
            "mint": mint, "pool": a["address"],
            "symbol": (a.get("name") or "?").split(" / ")[0][:20],
            "created": created,
            "liq": num(a.get("reserve_in_usd"), 0.0),
            "price": num(a.get("base_token_price_usd"), 0.0),
            "fdv": num(a.get("fdv_usd")), "mc": num(a.get("market_cap_usd")),
            "vol1h": num(vol, 0.0),
            "buys": int(num(tx.get("buys"), 0)), "sells": int(num(tx.get("sells"), 0)),
            "buyers": int(num(tx.get("buyers"), 0)), "pc1h": num(pc),
            "pc24": num(pc24),
        }
    except Exception:
        return None


def list_pools():
    pools = {}
    for kind, pages in (("trending_pools", (1, 2, 3)), ("new_pools", (1,))):
        for pg in pages:
            code, j = fetch(f"{API}/networks/solana/{kind}", {"page": pg})
            time.sleep(PAUSE)
            if code != 200 or not j:
                print(f"{kind} page {pg}: status {code}")
                continue
            for p in j.get("data", []):
                info = parse_pool(p)
                if info:
                    pools[info["mint"]] = info
    return pools


def pool_checks(p):
    f = []
    if p["liq"] < MIN_LIQ:
        f.append("low liquidity")
    if p["vol1h"] < MIN_VOL_H1:
        f.append("low volume")
    if p["buyers"] < MIN_BUYERS_H1:
        f.append("few buyers")
    if p["buys"] > 0 and p["sells"] < MIN_SELL_BUY_RATIO * p["buys"]:
        f.append("very few sells (cannot-sell risk)")
    value = p["fdv"] or p["mc"]
    if value and p["liq"] > 0 and value / p["liq"] > MAX_FDV_LIQ:
        f.append("thin liquidity vs value")
    if p["pc1h"] is not None and not (PC1H_MIN <= p["pc1h"] <= PC1H_MAX):
        f.append("extreme 1h move")
    return f


def auth_state(a, key):
    if key not in a:
        return "unknown"
    v = a.get(key)
    if v is None:
        return "renounced"
    s = str(v).strip().lower()
    if s in ("", "no", "none", "null", "false", "renounced", "revoked"):
        return "renounced"
    return "exists"


def token_checks(mint):
    out = {"reasons": [], "holders": None, "top10": None, "mint": "unknown", "freeze": "unknown"}
    code, j = fetch(f"{API}/networks/solana/tokens/{mint}/info")
    time.sleep(PAUSE)
    if code != 200 or not j:
        out["reasons"].append("no token info")
        return out
    a = (j.get("data") or {}).get("attributes") or {}
    h = a.get("holders") or {}
    holders = num(h.get("count"))
    top10 = num((h.get("distribution_percentage") or {}).get("top_10"))
    out["holders"], out["top10"] = holders, top10
    if holders is None:
        out["reasons"].append("no holder data")
    elif holders < MIN_HOLDERS:
        out["reasons"].append("few holders")
    if top10 is None:
        out["reasons"].append("no concentration data")
    elif top10 > MAX_TOP10:
        out["reasons"].append("concentrated holders")
    out["mint"] = auth_state(a, "mint_authority")
    out["freeze"] = auth_state(a, "freeze_authority")
    if out["mint"] == "exists":
        out["reasons"].append("creator can mint more")
    elif out["mint"] == "unknown":
        out["reasons"].append("mint permission unverified")
    if out["freeze"] == "exists":
        out["reasons"].append("creator can freeze selling")
    elif out["freeze"] == "unknown":
        out["reasons"].append("freeze permission unverified")
    if str(a.get("is_honeypot")).strip().lower() in ("yes", "true"):
        out["reasons"].append("flagged as honeypot")
    return out


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("records", [])
    s.setdefault("seen", {})
    s.setdefault("last_report", "")
    return s


def save_state(s):
    t = now()
    s["seen"] = {k: v for k, v in s["seen"].items() if t - v < 4 * 86400}
    recs = [r for r in s["records"] if t - r["t0"] < 45 * 86400]
    s["records"] = recs[-900:]
    with open(STATE_FILE, "w") as f:
        json.dump(s, f)


def net_return(p0, pt, slip):
    if pt is None or pt <= 0 or p0 <= 0:
        return -1.0
    entry = p0 * (1 + slip)
    return max(pt * (1 - slip) * (1 - FEE) / (entry * (1 + FEE)) - 1, -1.0)


def update_records(state):
    t = now()
    calls = 0
    for r in state["records"]:
        if r.get("done"):
            continue
        age = t - r["t0"]
        due = [n for n, s in CHECKPOINTS if age >= s and n not in r["cps"]]
        if not due:
            continue
        if calls >= MAX_UPDATE_CALLS:
            break
        code, j = fetch(f"{API}/networks/solana/pools/{r['pool']}")
        time.sleep(PAUSE)
        calls += 1
        if code == 404:
            price, liq = 0.0, 0.0
        elif code == 200 and j:
            try:
                a = j["data"]["attributes"]
                price = num(a.get("base_token_price_usd"), 0.0)
                liq = num(a.get("reserve_in_usd"), 0.0)
            except Exception:
                continue
        else:
            continue
        dead = price <= 0 or liq < DEAD_LIQ
        for n in due:
            r["cps"][n] = {"price": 0.0 if dead else price, "age": age, "dead": dead}
        if dead:
            for n, s in CHECKPOINTS:
                r["cps"].setdefault(n, {"price": 0.0, "age": s, "dead": True})
            r["done"] = True
        elif "7d" in r["cps"]:
            r["done"] = True


def group_returns(records, grp, cp, slip, pred=None):
    span = dict(CHECKPOINTS)[cp]
    out = []
    for r in records:
        if r["grp"] != grp:
            continue
        if pred is not None and not pred(r):
            continue
        c = r["cps"].get(cp)
        if not c:
            continue
        if now() - r["t0"] < span:
            continue                              # not old enough yet (avoids early-death bias)
        if c["age"] > span * 1.6 and not c.get("dead"):
            continue                          # recorded too late to count
        out.append(net_return(r["p0"], c["price"], slip))
    return np.array(out)


def fmt(label, r):
    if len(r) == 0:
        return f"  {label}: no results yet"
    return (f"  {label}: n={len(r)} | avg {r.mean() * 100:+.0f}% | median {np.median(r) * 100:+.0f}% | "
            f"2x or better {(r >= 1).mean() * 100:.0f}% | lost half or more {(r <= -0.5).mean() * 100:.0f}%")


def build_report(state):
    recs = state["records"]
    picks = [r for r in recs if r["grp"] == "pick"]
    ctrl = [r for r in recs if r["grp"] == "control"]
    lines = ["📈 Memecoin paper-trading report",
             f"Picks tracked: {len(picks)} | random control tokens: {len(ctrl)}",
             f"(Fake ${POSITION_USD} per trade, fees {int(FEE * 100)}%, slippage {int(SLIP_MAIN * 100)}% each way)", ""]
    for cp in ("24h", "7d"):
        lines.append(f"After holding {cp}:")
        lines.append(fmt("Screener picks", group_returns(recs, "pick", cp, SLIP_MAIN)))
        lines.append(fmt("Random control ", group_returns(recs, "control", cp, SLIP_MAIN)))
        lines.append(fmt("Picks, 15% slip", group_returns(recs, "pick", cp, SLIP_STRESS)))
        lines.append("")
    lines.append(f"Picks split by how much they had risen in the 24h before the pick (hot = up {HOT_PC24}%+):")
    for cp in ("24h", "7d"):
        hot = group_returns(recs, "pick", cp, SLIP_MAIN,
                            lambda x: x.get("pc24") is not None and x["pc24"] >= HOT_PC24)
        calm = group_returns(recs, "pick", cp, SLIP_MAIN,
                             lambda x: x.get("pc24") is not None and x["pc24"] < HOT_PC24)
        lines.append(fmt(f"Hot picks, {cp}", hot))
        lines.append(fmt(f"Calmer picks, {cp}", calm))
    lines.append("")
    r = group_returns(recs, "pick", "24h", SLIP_MAIN)
    if len(r) < 40:
        lines.append(f"Too early to judge: only {len(r)} finished picks. Wait for 40 or more.")
    else:
        rng = np.random.default_rng(1)
        boot = rng.choice(r, (2000, len(r)), replace=True).mean(axis=1)
        lo, hi = np.percentile(boot, [2.5, 97.5])
        lines.append(f"Picks 24h average range: {lo * 100:+.0f}% to {hi * 100:+.0f}%")
        if hi <= 0:
            lines.append("VERDICT so far: the picks lost money.")
        elif lo <= 0:
            lines.append("VERDICT so far: no proof of profit.")
        else:
            lines.append("VERDICT so far: positive. Keep testing before trusting it.")
    lines.append("Passing checks never means safe. Paper results only. Not financial advice.")
    return "\n".join(lines)


def money(x):
    if x is None:
        return "n/a"
    if x >= 1e6:
        return f"${x / 1e6:.1f}M"
    if x >= 1e3:
        return f"${x / 1e3:.0f}K"
    return f"${x:.0f}"


def pick_alert(p, info, age_min):
    pc24 = p.get("pc24")
    pc1h = p.get("pc1h")
    moves = (f"Price change: 1h {pc1h:+.0f}% | 24h {pc24:+.0f}%"
             if pc1h is not None and pc24 is not None else "Price change: n/a")
    return "\n".join([
        "🔎 PASSED BASIC CHECKS (not a recommendation)",
        f"{p['symbol']} | age {age_min / 60:.1f}h",
        f"Contract: {p['mint']}",
        f"Liquidity {money(p['liq'])} | Value {money(p['fdv'] or p['mc'])} | Volume 1h {money(p['vol1h'])}",
        f"Holders {info['holders']:.0f} | top 10 own {info['top10']:.0f}% | "
        f"mint {info['mint']} | freeze {info['freeze']}",
        f"Buys/sells 1h: {p['buys']}/{p['sells']}",
        moves,
        f"Chart: https://dexscreener.com/solana/{p['pool']}",
        f"Paper trade of ${POSITION_USD} opened. Do not buy because of this message.",
    ])


def new_record(p, grp):
    return {"mint": p["mint"], "pool": p["pool"], "symbol": p["symbol"], "t0": now(),
            "p0": p["price"], "liq0": p["liq"], "pc24": p.get("pc24"), "grp": grp, "cps": {}, "done": False}


def main():
    state = load_state()
    t = now()
    pools = list_pools()
    stats = {"pools": len(pools), "too_new": 0, "too_old": 0, "already": 0,
             "checked": 0, "passed": 0, "waiting": 0}
    reasons_count = {}
    candidates = []
    for mint, p in pools.items():
        age_min = (t - p["created"]) / 60
        if p["price"] <= 0:
            continue
        if age_min < MIN_AGE_MIN:
            stats["too_new"] += 1
        elif age_min > MAX_AGE_H * 60:
            stats["too_old"] += 1
        elif mint in state["seen"]:
            stats["already"] += 1
        else:
            candidates.append((p["vol1h"], p, age_min))
    candidates.sort(key=lambda x: -x[0])

    info_calls, picks_new, controls_new = 0, 0, 0
    for _, p, age_min in candidates:
        reasons = pool_checks(p)
        info = None
        if not reasons:
            if info_calls >= MAX_INFO_CALLS or picks_new >= MAX_PICKS_PER_RUN:
                stats["waiting"] += 1
                continue                       # check it next run
            info = token_checks(p["mint"])
            info_calls += 1
            reasons = info["reasons"]
        stats["checked"] += 1
        state["seen"][p["mint"]] = t
        if reasons:
            for rs in reasons:
                reasons_count[rs] = reasons_count.get(rs, 0) + 1
            if (p["liq"] >= CONTROL_MIN_LIQ and controls_new < CONTROL_PER_RUN
                    and random.random() < CONTROL_CHANCE):
                state["records"].append(new_record(p, "control"))
                controls_new += 1
        else:
            stats["passed"] += 1
            picks_new += 1
            state["records"].append(new_record(p, "pick"))
            send(pick_alert(p, info, age_min))

    update_records(state)

    clock = dt.datetime.fromtimestamp(now(), dt.timezone.utc)
    today = clock.strftime("%Y-%m-%d")
    have_results = any(r["grp"] == "pick" and "24h" in r["cps"] for r in state["records"])
    if clock.hour >= REPORT_HOUR_UTC and state["last_report"] != today and have_results:
        send(build_report(state))
        state["last_report"] = today

    summary = (f"Scan: {stats['pools']} pools seen | too new {stats['too_new']} | too old {stats['too_old']} | "
               f"already checked {stats['already']} | checked now {stats['checked']} | passed {stats['passed']} "
               f"| waiting {stats['waiting']}")
    print(summary)
    top = sorted(reasons_count.items(), key=lambda x: -x[1])[:6]
    print("Top reasons for failing:", top)
    if os.environ.get("TEST") == "1":
        send("🧪 Memecoin scanner test run\n" + summary + "\nTop reasons for failing: "
             + ", ".join(f"{k} ({v})" for k, v in top))
    save_state(state)


if __name__ == "__main__":
    main()
