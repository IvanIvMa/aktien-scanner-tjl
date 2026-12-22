#!/usr/bin/env python3
"""
backtest_history.py — TJL-Backtest über Jahre auf Alpaca-1-Min-Kerzen (SIP).
Nutzt die Live-Regeln aus tjl_rules.py.

Aufruf:  python3 backtest_history.py                      (2 Jahre, rekonstruierte Gapper)
         python3 backtest_history.py --from 2023-01-01 --to 2025-12-31
         python3 backtest_history.py --universe files     (echte premarket_gappers_*.json)

.env:    ALPACA_API_KEY, ALPACA_SECRET_KEY   (kostenloser Paper-Account reicht)
         ALPACA_TRADING_URL                  (nur bei Live-Keys: https://api.alpaca.markets)

Rekonstruktion: Eröffnungsgap > MIN_GAP, Kurs > MIN_PRICE, Ø-Dollarvolumen >= --min-adv,
davon die TOP_N größten Gaps je Tag. Nähert Scanner A an, ist aber nicht identisch.
Einstieg: Eröffnung der nächsten Kerze nach dem Signal. Trifft eine Kerze Stop UND Ziel,
zählt der Stop; öffnet sie unter dem Stop, gilt die Eröffnung. Kosten je Seite: --cost-bps.
"""
import argparse, bisect, gzip, hashlib, json, os, random, re, ssl, sys, time
import urllib.error, urllib.parse, urllib.request
from copy import deepcopy
from datetime import date, datetime, timedelta, time as dtime

import certifi
import pandas as pd

import params_store
import tjl_rules as R
from backtest_exits import EXIT_VARIANTS

ET = R.ET
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "backtest_cache")
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
DATA_URL = "https://data.alpaca.markets"
FIRST_CHECK, LAST_CHECK = dtime(10, 0), dtime(15, 30)
HOLDOUT = 0.30
MIN_TRADES = 100

NOT_A_STOCK = re.compile(
    r"\b(ETF|ETN|ETFs|Fund|Funds|ProShares|Direxion|GraniteShares|T-Rex|Tradr|Leverage Shares|"
    r"YieldMax|iShares|SPDR|Invesco|WisdomTree|MicroSectors|Warrants?|Rights?|Units?|"
    r"Preferred|Notes|Debentures|\d(\.\d+)?X)\b", re.I)


# ---------------------------------------------------------------------------
# Alpaca
# ---------------------------------------------------------------------------
def load_keys():
    env = dict(os.environ)
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                env.setdefault(k.strip(), v.strip().strip("'\""))
    if not env.get("ALPACA_API_KEY") or not env.get("ALPACA_SECRET_KEY"):
        sys.exit("ALPACA_API_KEY und ALPACA_SECRET_KEY fehlen in .env "
                 "(kostenloser Paper-Account auf alpaca.markets).")
    return env


class Alpaca:
    def __init__(self, env):
        self.trading = env.get("ALPACA_TRADING_URL", "https://paper-api.alpaca.markets").rstrip("/")
        self.headers = {"APCA-API-KEY-ID": env["ALPACA_API_KEY"],
                        "APCA-API-SECRET-KEY": env["ALPACA_SECRET_KEY"]}

    def _fetch(self, url):
        for attempt in range(8):
            try:
                req = urllib.request.Request(url, headers=self.headers)
                with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code != 429 and e.code < 500:
                    sys.exit(f"Alpaca HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                pass
            time.sleep(min(60, 3 * 2 ** attempt))
        sys.exit("Alpaca antwortet nicht. Erneut starten: fertige Abfragen liegen im Cache.")

    def get(self, base, path, params):
        """Alle Seiten laden, Ergebnis komprimiert cachen."""
        url = f"{base}{path}?{urllib.parse.urlencode(params)}"
        cache = os.path.join(CACHE, hashlib.sha256(url.encode()).hexdigest()[:24] + ".json.gz")
        if os.path.exists(cache):
            with gzip.open(cache, "rt") as f:
                return json.load(f)
        data = self._fetch(url)
        if isinstance(data, dict) and "bars" in data:
            bars, token = data["bars"] or {}, data.get("next_page_token")
            while token:
                page = self._fetch(f"{url}&page_token={urllib.parse.quote(token)}")
                for s, b in (page["bars"] or {}).items():
                    bars.setdefault(s, []).extend(b)
                token = page.get("next_page_token")
            data = bars
        os.makedirs(CACHE, exist_ok=True)
        with gzip.open(cache + ".tmp", "wt") as f:
            json.dump(data, f)
        os.replace(cache + ".tmp", cache)
        return data

    def bars(self, symbols, timeframe, start, end, adjustment="split"):
        return self.get(DATA_URL, "/v2/stocks/bars", {
            "symbols": ",".join(sorted(symbols)), "timeframe": timeframe, "start": start,
            "end": end, "adjustment": adjustment, "feed": "sip", "limit": 10000})


def et_iso(day, t):
    return datetime.combine(day, t, ET).isoformat()


# ---------------------------------------------------------------------------
# Universum
# ---------------------------------------------------------------------------
def daily_frame(bars):
    if not bars:
        return pd.DataFrame()
    df = pd.DataFrame(bars).rename(columns={"o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"})
    df.index = pd.to_datetime(df["t"], utc=True).dt.tz_convert(ET)
    return df


def all_symbols(api):
    out = set()
    for status in ("active", "inactive"):  # inactive gegen Survivorship-Bias
        for a in api.get(api.trading, "/v2/assets", {"status": status, "asset_class": "us_equity"}):
            if (a["exchange"] in ("NYSE", "NASDAQ", "AMEX") and re.fullmatch(r"[A-Z]{1,5}", a["symbol"])
                    and not NOT_A_STOCK.search(a.get("name") or "")):
                out.add(a["symbol"])
    return sorted(out)


def reconstruct(api, first, last, cfg, min_adv):
    """Je Tag die TOP_N Gapper. Kursfilter auf unbereinigten Kursen (Splits danach = Look-ahead)."""
    symbols = all_symbols(api)
    print(f"{len(symbols)} Aktien, lade Tageskerzen …", flush=True)
    start, end = str(first - timedelta(days=400)), str(last)
    by_day = {}
    for n in range(0, len(symbols), 100):
        chunk = symbols[n:n + 100]
        adj = api.bars(chunk, "1Day", start, end)
        raw = api.bars(chunk, "1Day", start, end, "raw")
        for sym, bars in adj.items():
            df = daily_frame(bars)
            raw_open = {b["t"]: b["o"] for b in raw.get(sym, [])}
            prev_close = df["Close"].shift(1)
            gap = (df["Open"] / prev_close - 1) * 100
            adv = (df["Close"] * df["Volume"]).rolling(20).mean().shift(1)
            hit = df[(gap > cfg["MIN_GAP"]) & (adv >= min_adv)
                     & (df["t"].map(raw_open).fillna(0) > cfg["MIN_PRICE"])]
            for ts in hit.index:
                day = ts.date()
                if first <= day <= last:
                    i = df.index.get_loc(ts)
                    ctx = R.daily_context(df.iloc[max(0, i - 260):i], day)
                    if ctx:
                        by_day.setdefault(day, []).append((float(gap[ts]), sym, ctx))
        print(f"  {min(n + 100, len(symbols))}/{len(symbols)}", end="\r", flush=True)
    print()
    return {d: {s: c for _, s, c in sorted(rows, key=lambda r: r[0], reverse=True)[:cfg["TOP_N"]]}
            for d, rows in sorted(by_day.items())}


def from_files(api, first, last):
    lists = {}
    for name in sorted(os.listdir(HERE)):
        m = re.fullmatch(r"premarket_gappers_(\d{4}-\d\d-\d\d)\.json", name)
        if m and first <= date.fromisoformat(m[1]) <= last:
            try:
                syms = [g["symbol"] for g in json.load(open(os.path.join(HERE, name))).get("gappers", [])]
            except (ValueError, KeyError):
                print(f"  ! {name} unlesbar, übersprungen")
                continue
            if syms:
                lists[date.fromisoformat(m[1])] = syms
    if not lists:
        sys.exit("Keine premarket_gappers_*.json im Zeitraum gefunden.")
    symbols = sorted({s for v in lists.values() for s in v})
    frames = {}
    for n in range(0, len(symbols), 100):
        got = api.bars(symbols[n:n + 100], "1Day", str(min(lists) - timedelta(days=400)), str(last))
        frames.update({s: daily_frame(b) for s, b in got.items()})
    out = {}
    for d, syms in lists.items():
        ctx = {s: R.daily_context(frames[s], d) for s in syms if s in frames}
        out[d] = {s: c for s, c in ctx.items() if c}
    return out


def regimes(api, first, last):
    """Tailwind = SPY und QQQ am Vortag über SMA200."""
    data = api.bars(["SPY", "QQQ"], "1Day", str(first - timedelta(days=400)), str(last))
    flags = {}
    for sym in ("SPY", "QQQ"):
        df = daily_frame(data[sym])
        above = (df["Close"] > df["Close"].rolling(200).mean()).shift(1)
        for ts, v in above.items():
            flags.setdefault(ts.date(), []).append(bool(v))
    return {d: all(v) for d, v in flags.items()}


# ---------------------------------------------------------------------------
# Einstieg / Ausstieg
# ---------------------------------------------------------------------------
def to_bars(raw):
    return [{"t": datetime.fromisoformat(b["t"].replace("Z", "+00:00")).timestamp(),
             "open": b["o"], "high": b["h"], "low": b["l"], "close": b["c"], "volume": b["v"]} for b in raw]


def signals(day, close, dctx, bars):
    """Alle Basis-PASS an 5-Min-Prüfpunkten."""
    ts = [b["t"] for b in bars]
    open_ts = datetime.combine(day, R.RTH_OPEN, ET).timestamp()
    close_ts = datetime.combine(day, close, ET).timestamp()
    peak, before = [], 0.0  # peak[i] = Tageshoch vor Kerze i
    for b in bars:
        peak.append(before)
        before = max(before, b["high"])
    now = datetime.combine(day, FIRST_CHECK, ET).timestamp()
    last = min(datetime.combine(day, LAST_CHECK, ET).timestamp(), close_ts - 1800)
    out = []
    while now <= last:
        i = bisect.bisect_right(ts, now - 60) - 1
        nxt = bisect.bisect_left(ts, now)
        # Vorprüfung nur zur Beschleunigung, entschieden wird in tjl_rules.
        if (i > 0 and nxt < len(bars) and ts[i] >= open_ts
                and bars[i]["close"] > max(dctx["prev_high"], peak[i])):
            ev = R.evaluate_entry(dctx, R.intraday_context(bars, now), {**R.PARAMS, "FILTER_MODE": "observe"})
            if ev["result"] == "PASS":
                out.append({"ts": now, "fill_ts": ts[nxt], "entry": bars[nxt]["open"],
                            "minute": int((now - open_ts) / 60), "filters": ev["filters"],
                            "run_atr": (ev["curr_price"] - dctx["prev_high"]) / dctx["atr"]})
        now += 300
    return out


def simulate(cand, sig, params, cost_bps):
    eod = (datetime.combine(cand["day"], cand["close"]) - timedelta(minutes=15)).time()
    p = {**params, "EOD_ET": min(params["EOD_ET"], eod.strftime("%H:%M"))}
    rth = cand["rth"]
    tr = R.replay_exits(sig["entry"], cand["dctx"]["atr"], rth, sig["fill_ts"], p)
    if not tr.closed:
        tr.close_eod(rth[-1]["close"], rth[-1]["t"])
    elif tr.exit_reason.endswith("_stop"):
        bar = next(b for b in rth if b["t"] == tr.exit_ts)
        tr.exit_price = min(tr.exit_price, bar["open"])
    net = tr.pnl_pct() - 2 * cost_bps / 100
    risk = params["INIT_STOP_ATR"] * cand["dctx"]["atr"] / sig["entry"] * 100
    return {"day": str(cand["day"]), "sym": cand["sym"], "tailwind": cand["tailwind"],
            "time": datetime.fromtimestamp(sig["ts"], ET).strftime("%H:%M"),
            "entry": round(sig["entry"], 4), "exit": round(tr.exit_price, 4), "reason": tr.exit_reason,
            "net_pct": round(net, 3), "r": round(net / risk, 3), "filters": sig["filters"],
            "run_atr": round(sig["run_atr"], 2)}


ENTRY_VARIANTS = {
    # Name: (Prüfintervall in Minuten, Bedingung) — vorab festgelegt
    "Aktuell: alle 30 Min":           (30, lambda s: True),
    "Alle 5 Min":                     (5, lambda s: True),
    "30 Min + RVOL":                  (30, lambda s: s["filters"]["rvol_ok"]),
    "30 Min + VWAP-Abstand":          (30, lambda s: s["filters"]["ext_ok"]),
    "30 Min + alle 3 Filter":         (30, lambda s: s["filters"]["all_ok"]),
    "5 Min + alle 3 Filter":          (5, lambda s: s["filters"]["all_ok"]),
    "30 Min + max 1 ATR ü. Vortag":   (30, lambda s: s["run_atr"] <= 1),
    "5 Min + max 1 ATR ü. Vortag":    (5, lambda s: s["run_atr"] <= 1),
    "30 Min, nur bis 11:30":          (30, lambda s: s["minute"] <= 120),
}


def run(cands, entry, params, cost_bps):
    step, ok = ENTRY_VARIANTS[entry]
    out = []
    for c in cands:
        sig = next((s for s in c["signals"] if s["minute"] % step == 0 and ok(s)), None)
        if sig:
            out.append(simulate(c, sig, params, cost_bps))
    return out


# ---------------------------------------------------------------------------
# Statistik
# ---------------------------------------------------------------------------
def stats(trades):
    n = len(trades)
    if not n:
        return {"n": 0}
    net = [t["net_pct"] for t in trades]
    win, loss = sum(x for x in net if x > 0), -sum(x for x in net if x < 0)
    days = {}
    for t in trades:
        days.setdefault(t["day"], []).append(t["r"])
    groups, rng = [(sum(v), len(v)) for v in days.values()], random.Random(1)
    means = []
    for _ in range(2000):  # ganze Tage ziehen: Trades eines Tages hängen zusammen
        pick = rng.choices(groups, k=len(groups))
        means.append(sum(s for s, _ in pick) / sum(k for _, k in pick))
    means.sort()
    return {"n": n, "win_pct": round(sum(x > 0 for x in net) / n * 100, 1),
            "avg_pct": round(sum(net) / n, 3), "pf": round(win / loss, 2) if loss else None,
            "avg_r": round(sum(t["r"] for t in trades) / n, 3),
            "r_ci95": [round(means[49], 3), round(means[1949], 3)]}


def show(label, st):
    if not st["n"]:
        return print(f"  {label:38s} keine Trades")
    print(f"  {label:38s} n={st['n']:<5d} Treffer {st['win_pct']:5.1f}%  Ø {st['avg_pct']:+.2f}%  "
          f"PF {st['pf'] if st['pf'] is not None else '–':<5}  Ø {st['avg_r']:+.3f}R  "
          f"95% [{st['r_ci95'][0]:+.2f}, {st['r_ci95'][1]:+.2f}]")


def main():
    yesterday = datetime.now(ET).date() - timedelta(days=1)
    ap = argparse.ArgumentParser(description="TJL-Backtest auf Alpaca-1-Min-Daten")
    ap.add_argument("--from", dest="first", type=date.fromisoformat, default=yesterday - timedelta(days=730))
    ap.add_argument("--to", dest="last", type=date.fromisoformat, default=yesterday)
    ap.add_argument("--universe", choices=["gaps", "files"], default="gaps")
    ap.add_argument("--min-adv", type=float, default=20e6, help="Ø-Dollarvolumen 20 Tage")
    ap.add_argument("--cost-bps", type=float, default=5, help="Kosten + Slippage je Seite")
    a = ap.parse_args()
    a.last = min(a.last, yesterday)
    api, cfg = Alpaca(load_keys()), params_store.load()

    calendar = {date.fromisoformat(c["date"]): dtime.fromisoformat(c["close"])
                for c in api.get(api.trading, "/v2/calendar", {"start": str(a.first), "end": str(a.last)})}
    universe = (from_files(api, a.first, a.last) if a.universe == "files"
                else reconstruct(api, a.first, a.last, cfg, a.min_adv))
    tailwind = regimes(api, a.first, a.last)

    cands, missing, checked = [], 0, 0
    days = [d for d in universe if d in calendar and universe[d]]
    for n, day in enumerate(days, 1):
        close = calendar[day]
        got = api.bars(universe[day], "1Min", et_iso(day, dtime(4)), et_iso(day, dtime(15, 59)))
        for sym, dctx in universe[day].items():
            checked += 1
            bars = [b for b in to_bars(got.get(sym, []))
                    if datetime.fromtimestamp(b["t"], ET).time() < close]
            rth = [b for b in bars if datetime.fromtimestamp(b["t"], ET).time() >= R.RTH_OPEN]
            if not rth:
                missing += 1
                continue
            sig = signals(day, close, dctx, bars)
            if sig:
                cands.append({"day": day, "close": close, "sym": sym, "dctx": dctx, "rth": rth,
                              "signals": sig, "tailwind": tailwind.get(day, False)})
        print(f"  Minutenkerzen: Tag {n}/{len(days)}", end="\r", flush=True)
    print(f"\n{checked} Gapper an {len(days)} Tagen, {len(cands)} mit Signal, {missing} ohne Minutendaten")
    if not cands:
        sys.exit("Keine Signale im Zeitraum.")

    split = days[min(len(days) - 1, int(len(days) * (1 - HOLDOUT)))]
    base = {**deepcopy(R.PARAMS), "VWAP_EXIT_MODE": "observe"}
    parts = {f"Suchphase (bis {split - timedelta(days=1)})": [c for c in cands if c["day"] < split],
             f"Prüfphase (ab {split})": [c for c in cands if c["day"] >= split]}
    current = next(iter(ENTRY_VARIANTS))
    table = []

    def report(part, kind, label, trades):
        st = stats(trades)
        table.append({"part": part, "kind": kind, "variant": label, **st})
        show(label, st)

    for part, sel in parts.items():
        print(f"\n===== {part} — netto, {a.cost_bps:g} bps je Seite =====\nEinstiege (Ausstieg wie live):")
        for e in ENTRY_VARIANTS:
            report(part, "entry", e, run(sel, e, base, a.cost_bps))
        print("Ausstiege (Einstieg wie live):")
        for x, p in list(EXIT_VARIANTS.items())[1:]:
            report(part, "exit", x, run(sel, current, p, a.cost_bps))
        print("Aktuelle Regeln nach Marktphase:")
        trades = run(sel, current, base, a.cost_bps)
        report(part, "regime", "Tailwind", [t for t in trades if t["tailwind"]])
        report(part, "regime", "Kein Tailwind", [t for t in trades if not t["tailwind"]])

    trades = run(cands, current, base, a.cost_bps)
    total, holdout = stats(trades), next(r for r in table if r["part"].startswith("Prüf"))
    print("\n===== Aktuelle Regeln, gesamter Zeitraum =====")
    show("Netto", total)
    show("Netto, doppelte Kosten", stats(run(cands, current, base, 2 * a.cost_bps)))
    if total["n"] < MIN_TRADES or holdout["n"] < 30:
        verdict = "Zu wenige Trades für ein Urteil."
    elif total["r_ci95"][0] > 0 and holdout["avg_r"] > 0:
        verdict = "Vorteil statistisch erkennbar, auch die Prüfphase ist positiv."
    elif total["r_ci95"][1] < 0:
        verdict = "Regeln verlieren statistisch erkennbar Geld."
    else:
        verdict = "Kein belegbarer Vorteil: Ergebnis mit Zufall vereinbar."
    print(f"Urteil: {verdict}")

    out = os.path.join(HERE, "backtest_history_results.json")
    with open(out, "w") as f:
        json.dump({"generated": datetime.now(ET).isoformat(), "from": str(a.first), "to": str(a.last),
                   "universe": a.universe, "min_adv": a.min_adv, "cost_bps": a.cost_bps,
                   "params": base, "holdout_from": str(split), "verdict": verdict, "total": total,
                   "table": table, "trades": trades}, f, indent=1)
    print(f"-> {out}")


if __name__ == "__main__":
    main()
