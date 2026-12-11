import os, json, urllib.request, urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
BALANCE = 1000      # your account balance in $
RISK_PCT = 1.0      # max risk per trade (%)
KEY = os.environ.get("TWELVE_DATA_KEY", "")
TOPIC = os.environ.get("NTFY_TOPIC", "")
MODE = os.environ.get("MODE") or "live"
# name: (round-trip cost, units per 1 lot)
SYMBOLS = {"XAU/USD": (0.0002, 100), "BTCUSDT": (0.0005, 1)}

def get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.read().decode()

def candles(sym, tf, n):
    """Closed candles only, oldest first: (open_time_utc, o, h, l, c)"""
    if sym == "BTCUSDT":
        iv = {"15m": "15m", "1d": "1d"}[tf]
        out, end = [], ""
        while len(out) < n:
            d = json.loads(get(f"https://data-api.binance.vision/api/v3/klines?symbol={sym}&interval={iv}&limit=1000{end}"))
            if not d: break
            out = [(datetime.fromtimestamp(k[0]/1000, timezone.utc), *map(float, k[1:5])) for k in d] + out
            end = f"&endTime={d[0][0]-1}"
    else:
        iv = {"15m": "15min", "1d": "1day"}[tf]
        q = urllib.parse.urlencode(dict(symbol=sym, interval=iv, outputsize=min(n, 5000), timezone="UTC", apikey=KEY))
        d = json.loads(get("https://api.twelvedata.com/time_series?" + q))
        if "values" not in d: raise RuntimeError(d.get("message", "No data"))
        out = [(datetime.fromisoformat(v["datetime"]).replace(tzinfo=timezone.utc),
                *(float(v[k]) for k in ("open", "high", "low", "close"))) for v in reversed(d["values"])]
    length = timedelta(minutes=15) if tf == "15m" else timedelta(days=1)
    now = datetime.now(timezone.utc)
    return [c for c in out if c[0] + length <= now]

def bias(daily, day):
    d = [c for c in daily if c[0].date() < day and c[0].weekday() < 5]
    if len(d) < 2: return 0, None, None
    p, l = d[-2], d[-1]
    b = 0
    if l[4] > p[2]: b = 1
    elif l[4] < p[3]: b = -1
    elif l[3] < p[3] and l[2] <= p[2]: b = 1
    elif l[2] > p[2] and l[3] >= p[3]: b = -1
    return b, l[2], l[3]

def kill_zone(t):
    x = (t + timedelta(minutes=15)).astimezone(NY)
    if x.weekday() > 4: return None
    if 2 <= x.hour < 5: return "London"
    if 7 <= x.hour < 10: return "New York"
    return None

def setup(c, i, daily):
    """Daily bias + kill zone + liquidity sweep + MSS + FVG at candle i"""
    zone = kill_zone(c[i][0])
    if not zone or i < 40: return None
    b, pdh, pdl = bias(daily, c[i][0].date())
    if not b: return None
    hi = lambda k: c[k][2] if b == 1 else -c[k][3]   # mirrored for sells
    lo = lambda k: c[k][3] if b == 1 else -c[k][2]
    close = lambda k: b * c[k][4]
    for s in range(i - 1, i - 13, -1):
        if lo(s) >= min(lo(k) for k in range(s - 20, s)): continue      # sweep
        if min(lo(k) for k in range(s + 1, i + 1)) < lo(s): continue
        level = max(hi(k) for k in range(s - 5, s))
        if not (close(i) > level and all(close(k) <= level for k in range(s, i))): continue  # first MSS
        for g in range(i, s + 1, -1):
            if lo(g) > hi(g - 2):                                       # FVG
                entry, sl = lo(g), lo(s) - abs(c[i][4]) * 0.0002
                risk = entry - sl
                if risk <= 0: return None
                liq = pdh if b == 1 else -pdl
                tp = liq if 1.5 <= (liq - entry) / risk <= 5 else entry + 2 * risk
                return dict(side=b, entry=b*entry, sl=b*sl, tp=b*tp, rr=(tp-entry)/risk, zone=zone, i=i)
    return None

def result(c, s, cost):
    b, filled = s["side"], False
    for k in range(s["i"] + 1, len(c)):
        high, low = c[k][2], c[k][3]
        if not filled:
            if k > s["i"] + 12: return None, k
            if (low <= s["entry"]) if b == 1 else (high >= s["entry"]): filled = True
            elif (high >= s["tp"]) if b == 1 else (low <= s["tp"]): return None, k
            else: continue
            first = True
        else: first = False
        fee = s["entry"] * cost / abs(s["entry"] - s["sl"])
        if (low <= s["sl"]) if b == 1 else (high >= s["sl"]): return -1 - fee, k
        if not first and ((high >= s["tp"]) if b == 1 else (low <= s["tp"])): return s["rr"] - fee, k
    return None, len(c)

def notify(title, msg):
    print(title, msg, sep="\n")
    req = urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=msg.encode(),
                                 headers={"Title": title, "Priority": "high"})
    urllib.request.urlopen(req, timeout=30)

def backtest(sym, cost):
    c, daily = candles(sym, "15m", 5000), candles(sym, "1d", 120)
    trades, i = [], 40
    while i < len(c):
        s = setup(c, i, daily)
        if s:
            r, end = result(c, s, cost)
            if r is not None: trades.append(r)
            i = max(end, i + 1)
        else: i += 1
    bal = BALANCE
    for r in trades: bal *= 1 + r * RISK_PCT / 100
    wins = sum(r > 0 for r in trades)
    days = (c[-1][0] - c[0][0]).days
    notify(f"Backtest {sym}", f"{days} days, {len(trades)} trades\nWin rate: {100*wins/max(len(trades),1):.1f}%\n"
           f"Net: {sum(trades):+.1f}R\n${BALANCE} -> ${bal:.0f}")

def live(sym, units_per_lot):
    c, daily = candles(sym, "15m", 200), candles(sym, "1d", 20)
    now = datetime.now(timezone.utc)
    for i in range(len(c) - 2, len(c)):
        if now - (c[i][0] + timedelta(minutes=15)) > timedelta(minutes=30): continue
        s = setup(c, i, daily)
        if not s: continue
        tag = f"ID {sym} {c[i][0]:%d%b %H:%M}"
        if tag in get(f"https://ntfy.sh/{TOPIC}/json?poll=1&since=12h"): continue
        money = BALANCE * RISK_PCT / 100
        lots = money / abs(s["entry"] - s["sl"]) / units_per_lot
        size = f"{int(lots*100)/100:.2f} lot" if lots >= 0.01 else "SKIP (0.01 lot is above your risk)"
        side = "BUY LIMIT" if s["side"] == 1 else "SELL LIMIT"
        notify(f"{side} {sym} ({s['zone']})",
               f"Entry: {s['entry']:.2f}\nSL: {s['sl']:.2f}\nTP: {s['tp']:.2f} (1:{s['rr']:.1f})\n"
               f"Risk: {RISK_PCT}% = ${money:.0f}\nSize: {size}\n"
               f"Cancel if not filled in 3 hours or TP is hit first.\n{tag}")

if __name__ == "__main__":
    if MODE == "test":
        notify("ICT bot test", "Your bot is connected.")
    else:
        for sym, (cost, lot) in SYMBOLS.items():
            try:
                backtest(sym, cost) if MODE == "backtest" else live(sym, lot)
            except Exception as e:
                print(sym, "error:", e)
                if MODE == "backtest": notify(f"Error {sym}", str(e))
