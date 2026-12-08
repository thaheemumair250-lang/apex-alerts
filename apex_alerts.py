#!/usr/bin/env python3
"""
ApexScalp alerts - runs in the background (Termux), no browser needed.
Same rules as ApexScalp Pro: EMA9/21 cross + EMA50 trend + RSI filter,
higher-timeframe filter (15m, 1h, 1d), SL = 1.5 x ATR, TP1 = 1.5R, TP2 = 3R.
Sends a push notification through ntfy.sh. Python standard library only.

Usage:
  python apex_alerts.py                                live alerts
  python apex_alerts.py once                           single check (used by GitHub Actions)
  python apex_alerts.py test                           send a test notification
  python apex_alerts.py backtest BTCUSDT 5 90 [cost]   check the rules on past data
        (symbol, timeframe in minutes, days, optional cost per trade in price units)
"""
import json, os, sys, time, bisect, urllib.request, urllib.parse
from datetime import datetime

# ------------------------- SETTINGS (edit these) -------------------------
CONFIG = {
    "ntfy_topic": "CHANGE-ME-use-a-long-random-name",  # same name in the ntfy app
    "ntfy_email": "",                 # optional: also email the alert
    "symbols": ["BTCUSDT"],           # BTCUSDT, ETHUSDT, or forex like "XAU/USD", "EUR/USD"
    "tf": 5,                          # signal timeframe in minutes: 5 or 15 (1 also works)
    "htf_need": 2,                    # higher-timeframe filter: 0 = off, 2 = 2 of 3 agree, 3 = all agree
    "twelvedata_key": "",             # needed only for forex symbols
}
# -------------------------------------------------------------------------

# Cloud (GitHub Actions) settings come from environment variables when present
if os.environ.get("NTFY_TOPIC"):
    CONFIG["ntfy_topic"] = os.environ["NTFY_TOPIC"]
if os.environ.get("SYMBOLS"):
    CONFIG["symbols"] = [x.strip() for x in os.environ["SYMBOLS"].split(",") if x.strip()]
if os.environ.get("TF"):
    CONFIG["tf"] = int(os.environ["TF"])
if os.environ.get("HTF_NEED"):
    CONFIG["htf_need"] = int(os.environ["HTF_NEED"])
if os.environ.get("TD_KEY"):
    CONFIG["twelvedata_key"] = os.environ["TD_KEY"]

BIN_IV = {1: "1m", 5: "5m", 15: "15m", 60: "1h", 1440: "1d"}
TD_IV = {1: "1min", 5: "5min", 15: "15min", 60: "1h", 1440: "1day"}
HTF = [15, 60, 1440]


def log(m):
    print(datetime.now().strftime("%d %b %H:%M:%S"), m, flush=True)


def http_json(urls, timeout=20):
    err = None
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "apex-alerts/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            err = e
    raise err


def is_forex(sym):
    return "/" in sym


def klines_binance(sym, minutes, n):
    iv, out, end, guard = BIN_IV[minutes], [], int(time.time() * 1000), 0
    while len(out) < n and guard < 60:
        guard += 1
        q = "/api/v3/klines?symbol=%s&interval=%s&limit=1000&endTime=%d" % (sym, iv, end)
        d = http_json(["https://api.binance.com" + q, "https://data-api.binance.vision" + q])
        if not d:
            break
        part = [{"t": k[0], "h": float(k[2]), "l": float(k[3]), "c": float(k[4])} for k in d]
        out = part + out
        end = part[0]["t"] - 1
        if len(d) < 1000:
            break
    return out[-n:]


def klines_td(sym, minutes, n):
    key = CONFIG["twelvedata_key"].strip()
    if not key:
        raise Exception("forex needs twelvedata_key in settings")
    u = "https://api.twelvedata.com/time_series?symbol=%s&interval=%s&outputsize=%d&apikey=%s" % (
        urllib.parse.quote(sym), TD_IV[minutes], min(n, 5000), key)
    d = http_json([u])
    if d.get("status") == "error":
        raise Exception(d.get("message", "Twelve Data error"))
    out = []
    for v in reversed(d["values"]):
        s = v["datetime"]
        s = s + " 00:00:00" if len(s) <= 10 else s
        t = int((datetime.strptime(s, "%Y-%m-%d %H:%M:%S") - datetime(1970, 1, 1)).total_seconds() * 1000)
        out.append({"t": t, "h": float(v["high"]), "l": float(v["low"]), "c": float(v["close"])})
    return out


def get_klines(sym, minutes, n):
    cs = klines_td(sym, minutes, n) if is_forex(sym) else klines_binance(sym, minutes, n)
    if cs and cs[-1]["t"] + minutes * 60000 > time.time() * 1000:
        cs.pop()  # drop the candle that is still forming
    return cs


# ------------------------- indicators (same as the board) -------------------------
def ema(a, p):
    k = 2.0 / (p + 1)
    e, out = a[0], []
    for i, v in enumerate(a):
        e = v * k + e * (1 - k) if i else v
        out.append(e)
    return out


def rsi(c, p=14):
    g = l = 0.0
    out = [50.0] * len(c)
    for i in range(1, len(c)):
        d = c[i] - c[i - 1]
        u, dn = max(d, 0.0), max(-d, 0.0)
        if i <= p:
            g += u / p
            l += dn / p
        else:
            g = (g * (p - 1) + u) / p
            l = (l * (p - 1) + dn) / p
        out[i] = 50.0 if i < p else 100 - 100 / (1 + g / (l or 1e-9))
    return out


def atr_series(cs, p=14):
    out, a = [0.0] * len(cs), 0.0
    for i in range(1, len(cs)):
        tr = max(cs[i]["h"] - cs[i]["l"], abs(cs[i]["h"] - cs[i - 1]["c"]), abs(cs[i]["l"] - cs[i - 1]["c"]))
        a = a + tr / p if i <= p else (a * (p - 1) + tr) / p
        out[i] = a
    return out


def indicators(cs):
    cl = [c["c"] for c in cs]
    return {"cl": cl, "e9": ema(cl, 9), "e21": ema(cl, 21), "e50": ema(cl, 50), "R": rsi(cl), "A": atr_series(cs)}


def base_signal(ind, i):
    cl, e9, e21, e50, R = ind["cl"], ind["e9"], ind["e21"], ind["e50"], ind["R"]
    up = e9[i - 1] <= e21[i - 1] and e9[i] > e21[i]
    dn = e9[i - 1] >= e21[i - 1] and e9[i] < e21[i]
    if up and cl[i] > e50[i] and 50 < R[i] < 72:
        return "BUY"
    if dn and cl[i] < e50[i] and 28 < R[i] < 50:
        return "SELL"
    return None


def levels(ind, i, sig):
    en, r = ind["cl"][i], 1.5 * ind["A"][i]
    b = sig == "BUY"
    return {"en": en, "sl": en - r if b else en + r,
            "t1": en + r * 1.5 if b else en - r * 1.5,
            "t2": en + r * 3 if b else en - r * 3}


# ------------------------- higher-timeframe filter -------------------------
def load_htf(sym, n_each):
    out = []
    for m in HTF:
        cs = get_klines(sym, m, n_each)
        if len(cs) < 5:
            raise Exception("higher timeframe data missing (%dm)" % m)
        e = ema([c["c"] for c in cs], 50)
        out.append({"ms": m * 60000, "ct": [c["t"] + m * 60000 for c in cs], "cl": [c["c"] for c in cs], "e": e})
    return out


def trend_at(h, t):
    k = bisect.bisect_right(h["ct"], t) - 1
    if k < 0:
        return 0
    return 1 if h["cl"][k] > h["e"][k] else -1


def htf_ok(H, sig, t, need):
    if not need:
        return True
    d = 1 if sig == "BUY" else -1
    return sum(1 for h in H if trend_at(h, t) == d) >= need


# ------------------------- alerts -------------------------
def ntfy(title, msg, prio="high"):
    topic = urllib.parse.quote(CONFIG["ntfy_topic"], safe="")
    headers = {"Title": title, "Priority": prio}
    if CONFIG["ntfy_email"].strip():
        headers["Email"] = CONFIG["ntfy_email"].strip()
    req = urllib.request.Request("https://ntfy.sh/" + topic, data=msg.encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status == 200


def fmt(x):
    return "%.2f" % x if x >= 100 else "%.5f" % x


def alert(sym, tf, sig, lv):
    msg = "%s %s (%dm)\nEntry %s\nStop %s\nTP1 %s\nTP2 %s" % (
        sig, sym, tf, fmt(lv["en"]), fmt(lv["sl"]), fmt(lv["t1"]), fmt(lv["t2"]))
    log(msg.replace("\n", " | "))
    try:
        ntfy("ApexScalp %s %s" % (sig, sym), msg)
    except Exception as e:
        log("ntfy send failed: %s" % e)


# ------------------------- live loop -------------------------
def check(sym, st):
    tf = CONFIG["tf"]
    cs = get_klines(sym, tf, 300)
    if len(cs) < 80:
        raise Exception("not enough candles")
    t = cs[-1]["t"]
    # when to look again
    st["next"] = time.time() + 30 if not is_forex(sym) else (t + 2 * tf * 60000) / 1000 + 3
    if st["last"] == 0:
        st["last"] = t
        log("%s started, watching %dm candles (price %s)" % (sym, tf, fmt(cs[-1]["c"])))
        return
    if t == st["last"]:
        return
    st["last"] = t
    ind = indicators(cs)
    i = len(cs) - 1
    sig = base_signal(ind, i)
    if not sig:
        log("%s %s close %s RSI %.0f - no signal" % (sym, datetime.fromtimestamp(t / 1000).strftime("%H:%M"), fmt(ind["cl"][i]), ind["R"][i]))
        return
    need = CONFIG["htf_need"]
    if need:
        H = load_htf(sym, 300)
        if not htf_ok(H, sig, t + tf * 60000, need):
            log("%s %s signal blocked: higher timeframes disagree" % (sym, sig))
            return
    alert(sym, tf, sig, levels(ind, i, sig))


def run():
    syms = CONFIG["symbols"]
    state = {s: {"last": 0, "next": 0} for s in syms}
    log("ApexScalp alerts running: %s, %dm, htf_need=%s" % (", ".join(syms), CONFIG["tf"], CONFIG["htf_need"]))
    while True:
        for s in syms:
            if time.time() < state[s]["next"]:
                continue
            try:
                check(s, state[s])
            except Exception as e:
                log("%s check failed: %s" % (s, e))
                state[s]["next"] = time.time() + 60
        time.sleep(5)


# ------------------------- one-shot check (for GitHub Actions) -------------------------
def once():
    path = "state.json"
    try:
        state = json.load(open(path))
    except Exception:
        state = {}
    tf, need = CONFIG["tf"], CONFIG["htf_need"]
    for sym in CONFIG["symbols"]:
        key = "%s|%d" % (sym, tf)
        try:
            cs = get_klines(sym, tf, 300)
            if len(cs) < 80:
                raise Exception("not enough candles")
            latest = cs[-1]["t"]
            if key not in state:
                state[key] = latest
                log("%s first run, remembering the latest candle" % sym)
                continue
            ind, H = indicators(cs), None
            for i in range(len(cs) - 3, len(cs)):
                if cs[i]["t"] <= state[key]:
                    continue
                sig = base_signal(ind, i)
                if not sig:
                    continue
                if need:
                    if H is None:
                        H = load_htf(sym, 300)
                    if not htf_ok(H, sig, cs[i]["t"] + tf * 60000, need):
                        log("%s %s blocked: higher timeframes disagree" % (sym, sig))
                        continue
                alert(sym, tf, sig, levels(ind, i, sig))
            state[key] = latest
            log("%s checked, no new alert" % sym)
        except Exception as e:
            log("%s check failed: %s" % (sym, e))
    json.dump(state, open(path, "w"))


# ------------------------- backtest -------------------------
def backtest(sym, tf, days, cost=0.0):
    n = int(days * 1440 / tf) + 60
    log("Loading %dm candles for %s (about %d days)..." % (tf, sym, days))
    cs = get_klines(sym, tf, n)
    if len(cs) < 120:
        raise Exception("not enough data")
    ind = indicators(cs)
    H = load_htf(sym, int(days * 96) + 80)
    span = (cs[-1]["t"] - cs[0]["t"]) / 864e5
    print("\nTested %d candles = %.1f days (%dm). TP = 1.5R, SL = 1.5 x ATR, one trade at a time." % (len(cs), span, tf))
    print("Break-even win rate before costs = 40%%.  Cost per trade = %s price units.\n" % cost)
    print("%-22s %7s %8s %9s %9s %9s" % ("Higher-tf filter", "Trades", "WinRate", "Net R", "Avg R", "MaxDD R"))
    for need, name in [(0, "Off"), (2, "2 of 3 agree"), (3, "all 3 agree")]:
        tr, i = [], 60
        while i < len(cs) - 1:
            sig = base_signal(ind, i)
            if not sig or not htf_ok(H, sig, cs[i]["t"] + tf * 60000, need):
                i += 1
                continue
            lv, b = levels(ind, i, sig), sig == "BUY"
            res, j = None, i + 1
            while j < len(cs):
                c = cs[j]
                hs = c["l"] <= lv["sl"] if b else c["h"] >= lv["sl"]
                ht = c["h"] >= lv["t1"] if b else c["l"] <= lv["t1"]
                if hs:
                    res = -1.0
                    break
                if ht:
                    res = 1.5
                    break
                j += 1
            if res is None:
                break
            r = abs(lv["en"] - lv["sl"])
            tr.append(res - cost / r)
            i = j + 1
        N = len(tr)
        wins = sum(1 for x in tr if x > 0)
        eq = pk = dd = 0.0
        for x in tr:
            eq += x
            pk = max(pk, eq)
            dd = max(dd, pk - eq)
        print("%-22s %7d %7d%% %+8.1f %+9.2f %9.1f" % (
            name, N, round(100 * wins / N) if N else 0, sum(tr), (sum(tr) / N) if N else 0, dd))
    print("\nNet R > 0 means profit in the test. Past results do not guarantee future results.")


if __name__ == "__main__":
    a = sys.argv[1:]
    try:
        if a and a[0] == "test":
            print("sent" if ntfy("ApexScalp test", "Test alert OK") else "failed")
        elif a and a[0] == "once":
            once()
        elif a and a[0] == "backtest":
            backtest(a[1] if len(a) > 1 else "BTCUSDT", int(a[2]) if len(a) > 2 else 5,
                     int(a[3]) if len(a) > 3 else 90, float(a[4]) if len(a) > 4 else 0.0)
        else:
            run()
    except KeyboardInterrupt:
        print("stopped")
