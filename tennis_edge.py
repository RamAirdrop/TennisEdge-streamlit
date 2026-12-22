#!/usr/bin/env python3
"""
TennisEdge - live Polymarket tennis scanner for the "player takes control" rule.

Rule (from the June-December 2026 backtest on 3,056 Polymarket tennis matches):
  * Small markets only (Challenger / ITF / lower-tier events, not Grand Slams or big tour events)
  * A player who was BELOW 65c when the match was scheduled to start
  * rises to 70c during the match  ->  buy that player at 72c or less, hold to the end
  * one bet per match, fixed stake (1% of bankroll), daily and monthly loss stops

Modes (set in config.json or with the switch on the dashboard):
  paper : the app "buys" automatically (simulated, no real money) and settles results itself
  live  : the app only ALERTS you (sound + Windows notification + dashboard). It never places real bets.

Uses only the Python standard library and Polymarket's free public APIs.
Run:  python tennis_edge.py     then open http://127.0.0.1:8765
"""
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
DB_PATH = os.path.join(HERE, "tennis_edge.db")
LOG_PATH = os.path.join(HERE, "tennis_edge.log")

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
DATA = "https://data-api.polymarket.com"

DEFAULT_CONFIG = {
    "mode": "paper",
    "starting_bankroll": 1000,
    "stake_pct": 1.0,
    "fixed_stake": 0,
    "strategies": [
        {"name": "70c", "type": "rise", "markets": "small", "trigger_price": 0.70, "max_buy_price": 0.72,
         "max_start_price": 0.65, "live_alerts": True},
        {"name": "65c", "type": "rise", "markets": "small", "trigger_price": 0.65, "max_buy_price": 0.67,
         "max_start_price": 0.60, "live_alerts": False},
        {"name": "crashfav-big", "type": "crash", "markets": "big", "min_start_price": 0.60, "crash_to": 0.35,
         "max_buy_price": 0.40, "live_alerts": False,
         "about": "Big markets / Slams: a 60c+ pre-match favourite falls to 35c or less -> buy the favourite (max 40c)"},
        {"name": "fav80-set1", "type": "lost_set1", "markets": "all", "min_start_price": 0.80,
         "max_buy_price": 0.95, "live_alerts": False,
         "about": "Any market (not UTR): an 80c+ pre-match favourite loses set 1 -> buy the favourite at that moment"}
    ],
    "max_market_volume": 200000,
    "exclude_keywords": [
        "Roland Garros", "French Open", "Wimbledon", "US Open", "Australian Open",
        "ATP Finals", "WTA Finals", "World Tour Finals", "Next Gen", "United Cup",
        "Davis Cup", "Billie Jean King", "Laver Cup", "Olympic"
    ],
    "tracking_rules": [],
    "tracking_stake": 10,
    "not_in_backtest_prefixes": ["UTR"],
    "require_traded_start_price": True,
    "fee_pct": 1.0,
    "daily_loss_stop": 5,
    "monthly_loss_stop_pct": 10,
    "max_open_bets": 10,
    "price_poll_seconds": 3,
    "market_refresh_seconds": 30,
    "settle_check_seconds": 120,
    "max_match_hours": 6,
    "dashboard_port": 8765,
    "alert_sound": True,
    "alert_windows_notification": True,
    "alert_in_paper_mode": False,
    "open_browser_on_start": True
}

CFG = {}
DB_LOCK = threading.RLock()
CONN = None
LIVE = {}          # cid -> live price snapshot for the dashboard
EVENTS = []        # recent log lines for the dashboard
STATUS = {"started": time.time(), "last_market_refresh": None, "last_price_poll": None,
          "last_settle": None, "markets_tracked": 0, "errors": 0, "last_error": ""}
PRE_MID = {}       # cid -> (ts, mid of outcome 0) observed before scheduled start (fallback start price)
BET_HOOKS = []     # functions called after every paper BET (used by the optional real-money trader)
TRADER = None      # live_trader module when the real-money add-on is present


# ----------------------------------------------------------------------------- basics
def log(msg, level="info"):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    EVENTS.append({"ts": time.time(), "level": level, "msg": msg})
    del EVENTS[:-300]
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:  # keep running with defaults rather than crash
            log(f"config.json could not be read ({e}); using defaults", "warn")
    else:
        save_config(cfg)
    CFG.clear()
    CFG.update(cfg)


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


try:
    import requests as _requests       # the same library your other Polymarket app uses successfully
    _SESSION = _requests.Session()
except ImportError:                    # fall back to Python's built-in web tool
    _requests = None
    _SESSION = None


def http_json(url, data=None, timeout=20):
    if _SESSION is not None:
        if data is None:
            r = _SESSION.get(url, timeout=timeout)
        else:
            r = _SESSION.post(url, json=data, timeout=timeout)
        if r.status_code != 200:
            host = urllib.parse.urlparse(url).netloc
            raise RuntimeError(f"{host} answered HTTP {r.status_code}: {r.text[:120]}")
        return r.json() if r.content else None
    import gzip
    headers = {"Accept": "*/*", "Accept-Encoding": "gzip, deflate", "User-Agent": "python-requests/2.32.3"}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode() or "null")


def parse_ts(s):
    if not s:
        return None
    s = s.strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    elif s.endswith("+00"):
        s += ":00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def db():
    global CONN
    if CONN is None:
        CONN = sqlite3.connect(DB_PATH, check_same_thread=False)
        CONN.row_factory = sqlite3.Row
        CONN.executescript("""
        CREATE TABLE IF NOT EXISTS markets(
            cid TEXT PRIMARY KEY, title TEXT, slug TEXT, start REAL, tokens TEXT, outcomes TEXT,
            volume REAL, p0 REAL, p0_source TEXT, status TEXT DEFAULT 'watching',
            score TEXT, period TEXT, updated REAL);
        CREATE TABLE IF NOT EXISTS signals(
            id INTEGER PRIMARY KEY AUTOINCREMENT, cid TEXT, ts REAL, mode TEXT, kind TEXT,
            side INTEGER, player TEXT, title TEXT, slug TEXT, score TEXT,
            start_price REAL, trigger_last REAL, ask REAL, stake REAL, shares REAL, fee REAL,
            status TEXT, pnl REAL, settled_ts REAL, volume_at_trigger REAL, final_volume REAL, note TEXT);
        CREATE TABLE IF NOT EXISTS done(cid TEXT, strategy TEXT, reason TEXT, ts REAL, PRIMARY KEY(cid, strategy));
        """)
        CONN.execute("UPDATE signals SET kind='bet', mode='paper' WHERE kind='track'")
        cols = [r[1] for r in CONN.execute("PRAGMA table_info(signals)")]
        if "strategy" not in cols:
            # upgrade from the single-strategy version: everything so far was the 70c rule
            CONN.execute("ALTER TABLE signals ADD COLUMN strategy TEXT")
            CONN.execute("UPDATE signals SET strategy='70c' WHERE strategy IS NULL")
            CONN.execute("INSERT OR IGNORE INTO done(cid,strategy,reason,ts) "
                         "SELECT cid,'70c',status,? FROM markets WHERE status IN ('signalled','missed')", (time.time(),))
            CONN.execute("INSERT OR IGNORE INTO done(cid,strategy,reason,ts) "
                         "SELECT DISTINCT cid,'70c','signalled',? FROM signals", (time.time(),))
            CONN.execute("UPDATE markets SET status='watching' WHERE status IN ('signalled','missed')")
        CONN.commit()
    return CONN


def q(sql, args=(), one=False):
    with DB_LOCK:
        cur = db().execute(sql, args)
        rows = cur.fetchall()
        db().commit()
    return (rows[0] if rows else None) if one else rows


def exec_(sql, args=()):
    with DB_LOCK:
        cur = db().execute(sql, args)
        db().commit()
        return cur.lastrowid


def strategies():
    return CFG["strategies"]


def is_done(cid, name):
    return q("SELECT 1 FROM done WHERE cid=? AND strategy=?", (cid, name), one=True) is not None


def mark_done(cid, name, reason):
    exec_("INSERT OR IGNORE INTO done(cid,strategy,reason,ts) VALUES(?,?,?,?)", (cid, name, reason, time.time()))


# ----------------------------------------------------------------------------- markets
def eligible_for(S, small, why):
    """Is this market one the strategy trades? 'small' = small markets only (default), 'big' = big markets and big
    events only, 'all' = any market. UTR is never eligible (not part of any backtest)."""
    scope = S.get("markets", "small")
    if (why or "").startswith("UTR"):
        return False, why
    if scope == "small":
        return small, why
    if scope == "big":
        return (not small), ("small market (this rule is for big markets only)" if small else "")
    return True, ""


def is_small(title, volume):
    t = (title or "").lower()
    for pre in CFG.get("not_in_backtest_prefixes", []):
        if t.startswith(pre.lower()):
            return False, f"{pre} event (not part of the backtest)"
    if any(k.lower() in t for k in CFG["exclude_keywords"]):
        return False, "big event"
    if volume and volume > CFG["max_market_volume"]:
        return False, f"volume ${volume:,.0f} above ${CFG['max_market_volume']:,.0f}"
    return True, ""


def refresh_markets():
    events, off = [], 0
    while off < 5000:
        batch = http_json(f"{GAMMA}/events?tag_slug=tennis&active=true&closed=false&limit=100&offset={off}")
        if not isinstance(batch, list):
            break
        events += batch
        if len(batch) < 100:
            break
        off += 100
    now, n = time.time(), 0
    for e in events:
        for m in e.get("markets") or []:
            if m.get("sportsMarketType") != "moneyline" or not m.get("gameStartTime"):
                continue
            start = parse_ts(m["gameStartTime"])
            if start is None or start < now - CFG["max_match_hours"] * 3600 or start > now + 24 * 3600:
                continue
            try:
                tokens = json.loads(m.get("clobTokenIds") or "[]")
                outcomes = json.loads(m.get("outcomes") or "[]")
            except ValueError:
                continue
            if len(tokens) != 2 or len(outcomes) != 2:
                continue
            cid = m.get("conditionId")
            vol = float(m.get("volume") or 0)
            title = e.get("title") or m.get("question") or ""
            ended = bool(e.get("ended") or e.get("closed") or m.get("closed") or e.get("period") == "FT")
            row = q("SELECT status FROM markets WHERE cid=?", (cid,), one=True)
            if row is None:
                exec_("INSERT INTO markets(cid,title,slug,start,tokens,outcomes,volume,status,score,period,updated) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (cid, title, e.get("slug") or m.get("slug"), start, json.dumps(tokens), json.dumps(outcomes),
                       vol, "ended" if ended else "watching", e.get("score"), e.get("period"), now))
            else:
                status = row["status"]
                if ended and status == "watching":
                    status = "ended"
                exec_("UPDATE markets SET volume=?, score=?, period=?, start=?, status=?, updated=? WHERE cid=?",
                      (vol, e.get("score"), e.get("period"), start, status, now, cid))
            n += 1
    STATUS["markets_tracked"] = n
    STATUS["last_market_refresh"] = time.time()


def start_price_from_trades(cid, start, outcome0):
    """Price of outcome 0 from the last trade at or before the scheduled start (same as the backtest)."""
    trades, cursor = [], None
    for _ in range(15):
        url = f"{DATA}/v2/trades?condition={cid}&filter_type=CASH&filter_amount=5&limit=1000"
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor)
        j = http_json(url)
        data = (j or {}).get("data") or []
        trades += data
        cursor = ((j or {}).get("pagination") or {}).get("next_cursor")
        if not cursor or not data:
            break
        newest_first = data[0]["timestamp"] >= data[-1]["timestamp"]
        if newest_first and min(t["timestamp"] for t in data) < start:
            break
    # highest price each player has traded at since the start (to spot triggers we were not watching for)
    maxes = [0.0, 0.0]
    for t in trades:
        if t.get("timestamp", 0) <= start or t.get("price") is None:
            continue
        p = float(t["price"])
        p_out0 = p if t.get("outcome") == outcome0 else 1 - p
        maxes[0] = max(maxes[0], p_out0)
        maxes[1] = max(maxes[1], 1 - p_out0)
    pre = [t for t in trades if t.get("timestamp", 0) <= start and t.get("price") is not None]
    if not pre:
        return None, maxes
    t = max(pre, key=lambda x: x["timestamp"])
    p = float(t["price"])
    p0 = p if t.get("outcome") == outcome0 else 1 - p
    return p0, maxes


def mark_missed(m, p0, maxes):
    """A strategy only takes the FIRST crossing. If it already happened while we weren't watching, skip the match."""
    for S in strategies():
        if is_done(m["cid"], S["name"]):
            continue
        typ = S.get("type", "rise")
        missed = False
        if typ == "rise":
            for side in (0, 1):
                sp = p0 if side == 0 else 1 - p0
                if sp < S["max_start_price"] and maxes[side] >= S["trigger_price"]:
                    missed = True
        elif typ == "crash":
            fav = 0 if p0 >= 0.5 else 1
            fav_low = 1 - maxes[1 - fav] if maxes[1 - fav] else 1.0
            if max(p0, 1 - p0) >= S["min_start_price"] and fav_low <= S["crash_to"]:
                missed = True
        if missed:
            mark_done(m["cid"], S["name"], "missed")
            log(f"[{S['name']}] Missed (trigger happened before the app was watching): {m['title']}", "skip")


RECHECKED = set()


def recheck_running_matches():
    """After a (re)start, check matches already in play for triggers that happened while the app was off."""
    now = time.time()
    rows = q("SELECT * FROM markets WHERE status='watching' AND p0 IS NOT NULL AND start<=? AND start>=?",
             (now, now - CFG["max_match_hours"] * 3600))
    for m in rows:
        if m["cid"] in RECHECKED:
            continue
        try:
            _, maxes = start_price_from_trades(m["cid"], m["start"], json.loads(m["outcomes"])[0])
            mark_missed(m, m["p0"], maxes)
            RECHECKED.add(m["cid"])
        except Exception as e:
            log(f"recheck failed for {m['title']}: {e}", "warn")


def ensure_start_prices():
    now = time.time()
    rows = q("SELECT * FROM markets WHERE status='watching' AND p0 IS NULL AND start<=?", (now,))
    for m in rows:
        outcomes = json.loads(m["outcomes"])
        p0, src, maxes = None, "", [0.0, 0.0]
        try:
            p0, maxes = start_price_from_trades(m["cid"], m["start"], outcomes[0])
            src = "last trade before start"
        except Exception as e:
            log(f"start price lookup failed for {m['title']}: {e}", "warn")
        if p0 is not None:
            mark_missed(m, p0, maxes)
            RECHECKED.add(m["cid"])
        if p0 is None and m["cid"] in PRE_MID and PRE_MID[m["cid"]][0] <= m["start"] + 60:
            p0, src = PRE_MID[m["cid"]][1], "order-book midpoint before start"
        if p0 is None:
            if now - m["start"] > 1800:   # no usable start price; the backtest skipped these too
                exec_("UPDATE markets SET status='no_start_price' WHERE cid=?", (m["cid"],))
            continue
        exec_("UPDATE markets SET p0=?, p0_source=? WHERE cid=?", (p0, src, m["cid"]))


# ----------------------------------------------------------------------------- prices + trigger
def fetch_books(tokens):
    books = {}
    for i in range(0, len(tokens), 40):
        chunk = tokens[i:i + 40]
        try:
            res = http_json(f"{CLOB}/books", [{"token_id": t} for t in chunk])
            for b in res or []:
                books[b.get("asset_id")] = b
        except Exception:
            res = None
        for t in chunk:                       # fall back to single requests for anything missing
            if t not in books:
                try:
                    books[t] = http_json(f"{CLOB}/book?token_id={t}")
                except Exception:
                    pass
    return books


def book_view(b):
    if not b:
        return None
    asks = sorted((float(a["price"]), float(a["size"])) for a in b.get("asks") or [])
    bids = sorted(((float(x["price"]), float(x["size"])) for x in b.get("bids") or []), reverse=True)
    last = b.get("last_trade_price")
    last = float(last) if last not in (None, "") else None
    ask = asks[0][0] if asks else None
    bid = bids[0][0] if bids else None
    # This player's own price. Polymarket reports one trade on BOTH players' books, so "last trade" alone can
    # show the other player's price. Use the midpoint of this player's own best bid and ask; use the last trade
    # only when it sits inside this player's own bid/ask (i.e. it really was this player's price).
    price = None
    if ask is not None and bid is not None and ask - bid <= 0.06:
        price = (ask + bid) / 2
    # a real trade at this player's own price (inside this player's own bid/ask)
    last_ok = last if (last is not None and bid is not None and ask is not None
                       and bid - 0.01 <= last <= ask + 0.01) else None
    if price is None:
        price = last_ok
    # Trigger signal: the backtest fired on the FIRST TRADE at 70c+, so a genuine own-side trade at 70c+
    # counts immediately, even if the midpoint is still 69c.
    signal = max(x for x in (price, last_ok, -1) if x is not None)
    return {"asks": asks, "bids": bids, "ask": ask, "bid": bid, "last": last, "price": price,
            "signal": signal if signal >= 0 else None}


def poll_prices():
    now = time.time()
    rows = q("SELECT * FROM markets WHERE status='watching' AND start<=? AND start>=?",
             (now + 900, now - CFG["max_match_hours"] * 3600))
    tokens = []
    for m in rows:
        tokens += json.loads(m["tokens"])
    books = fetch_books(tokens) if tokens else {}
    seen = set()
    for m in rows:
        cid = m["cid"]
        seen.add(cid)
        toks, outs = json.loads(m["tokens"]), json.loads(m["outcomes"])
        views = [book_view(books.get(t)) for t in toks]
        if views[0] and views[0]["ask"] is not None and views[0]["bid"] is not None and now < m["start"]:
            PRE_MID[cid] = (now, (views[0]["ask"] + views[0]["bid"]) / 2)
        small, why = is_small(m["title"], m["volume"])
        LIVE[cid] = {"title": m["title"], "slug": m["slug"], "players": outs, "score": m["score"],
                     "period": m["period"], "start": m["start"], "p0": m["p0"], "volume": m["volume"],
                     "small": small, "why_not": why,
                     "last": [v["price"] if v else None for v in views],
                     "ask": [v["ask"] if v else None for v in views], "updated": now}
        if now < m["start"] or m["p0"] is None:
            continue
        try:
            check_tracking(m, views, small, why)
        except Exception as e:
            log(f"tracking error: {e}", "warn")
        if first_set_result(m["score"]) is None:
            SET1_OPEN.add(cid)          # we saw set 1 still in progress, so a later "lost set 1" is a fresh event
        for S in strategies():
            if is_done(cid, S["name"]):
                continue
            hit = evaluate(S, m, views)
            if hit:
                side, why_note = hit
                handle_trigger(m, side, outs[side], views[side], S, why_note)
    for cid in list(LIVE):
        if cid not in seen:
            LIVE.pop(cid, None)
    STATUS["last_price_poll"] = time.time()


def first_set_result(score):
    """From Polymarket's score text (first number = first-listed player), e.g. '4-6, 3-1' or '6-7(2-7), 5-5'.
    Returns 0 if the first-listed player won set 1, 1 if the second did, None if set 1 isn't finished."""
    if not score:
        return None
    sets = [x.strip() for x in str(score).split(",") if x.strip()]
    first = sets[0].split("(")[0]
    try:
        a, b = (int(x) for x in first.split("-")[:2])
    except ValueError:
        return None
    finished = len(sets) >= 2 or (max(a, b) >= 6 and abs(a - b) >= 2) or max(a, b) == 7
    if not finished or a == b:
        return None
    return 0 if a > b else 1


SET1_OPEN = set()


def evaluate(S, m, views):
    """Returns (side, note) when strategy S triggers on market m now, else None."""
    typ = S.get("type", "rise")
    p0 = m["p0"]
    if typ == "rise":
        for side in (0, 1):
            v = views[side]
            if not v or v["signal"] is None:
                continue
            if (p0 if side == 0 else 1 - p0) >= S["max_start_price"]:
                continue
            if S["trigger_price"] <= v["signal"] < 0.995:
                return side, ""
        return None
    fav = 0 if p0 >= 0.5 else 1
    fav_start = max(p0, 1 - p0)
    if fav_start < S["min_start_price"]:
        mark_done(m["cid"], S["name"], "favourite below start price")
        return None
    v = views[fav]
    if typ == "crash":
        if v and v["price"] is not None and v["price"] <= S["crash_to"]:
            return fav, f"favourite fell from {fav_start*100:.0f}c to {v['price']*100:.0f}c"
        return None
    if typ == "lost_set1":
        s1 = first_set_result(m["score"])
        if s1 is None:
            return None
        if m["cid"] not in SET1_OPEN:          # set 1 was already over when we first saw this match
            mark_done(m["cid"], S["name"], "missed")
            return None
        if s1 == fav:
            mark_done(m["cid"], S["name"], "favourite won set 1")
            return None
        return fav, f"favourite ({fav_start*100:.0f}c before) lost set 1: {m['score']}"
    return None


def check_tracking(m, views, small, why):
    """Tracking-only rules: record what they WOULD buy (no money, no bankroll), settled like paper bets."""
    if m["p0"] is None or (m["p0_source"] or "") != "last trade before start" or (why or "").startswith("UTR"):
        return
    outs = json.loads(m["outcomes"])
    fav = 0 if m["p0"] >= 0.5 else 1
    fav_start = max(m["p0"], 1 - m["p0"])
    v = views[fav]
    for R in CFG.get("tracking_rules", []):
        name = R["name"]
        if is_done(m["cid"], name) or fav_start < R["min_start_price"]:
            continue
        if R.get("markets") == "big" and small:
            continue
        hit, note = False, ""
        if R["type"] == "crash" and v and v["signal"] is not None and v["price"] is not None and v["price"] <= R["crash_to"]:
            hit, note = True, f"favourite fell from {fav_start*100:.0f}c to {v['price']*100:.0f}c"
        elif R["type"] == "lost_set1":
            s1 = first_set_result(m["score"])
            if s1 is not None:
                if s1 == fav:                          # favourite won set 1: this match can never trigger
                    mark_done(m["cid"], name, "fav won set 1")
                    continue
                hit, note = True, f"favourite ({fav_start*100:.0f}c before) lost set 1: {m['score']}"
        if not hit:
            continue
        mark_done(m["cid"], name, "tracked")
        ref = v["ask"] if v and v["ask"] is not None else (v["price"] if v else None)
        if ref is None or ref <= 0 or ref >= 1:
            continue
        stake = float(CFG.get("tracking_stake", 10))
        exec_("""INSERT INTO signals(cid,ts,mode,kind,side,player,title,slug,score,start_price,trigger_last,ask,
                 stake,shares,fee,status,volume_at_trigger,note,strategy) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (m["cid"], time.time(), "paper", "track", fav, outs[fav], m["title"], m["slug"], m["score"], fav_start,
               v["price"] if v else None, ref, stake, stake / ref, round(stake * CFG["fee_pct"] / 100, 4), "open",
               m["volume"], note, name))
        log(f"[track {name}] would buy {outs[fav]} at {ref:.2f} | {m['title']} | {note}", "skip")


def tracking_summary(name):
    rows = q("SELECT * FROM signals WHERE kind='track' AND strategy=?", (name,))
    settled = [r for r in rows if r["status"] in ("won", "lost", "void")]
    won = sum(1 for r in settled if r["status"] == "won")
    pnl = sum(r["pnl"] for r in settled)
    staked = sum(r["stake"] for r in settled)
    avg_price = sum(r["ask"] for r in settled) / len(settled) if settled else None
    return {"signals": len(rows), "open": sum(1 for r in rows if r["status"] == "open"), "settled": len(settled),
            "won": won, "win_pct": round(won / len(settled) * 100, 1) if settled else None,
            "avg_price": round(avg_price, 3) if avg_price else None,
            "pnl": round(pnl, 2), "roi_pct": round(pnl / staked * 100, 1) if staked else None}


# ----------------------------------------------------------------------------- money + risk
def mode_for(S):
    """Rules that don't send live alerts keep paper-trading while the app is in live mode."""
    return CFG["mode"] if (CFG["mode"] == "paper" or S.get("live_alerts")) else "paper"


def strat(name):
    return next(S for S in strategies() if S["name"] == name)


def bankroll(name):
    r = q("SELECT COALESCE(SUM(pnl),0) s FROM signals WHERE kind='bet' AND mode=? AND strategy=? AND status IN ('won','lost','void')",
          (mode_for(strat(name)), name), one=True)
    return CFG["starting_bankroll"] + r["s"]


def next_stake(name):
    if CFG.get("fixed_stake"):
        return float(CFG["fixed_stake"])
    return max(5.0, round(bankroll(name) * CFG["stake_pct"] / 100, 2))


def day_bounds():
    now = datetime.datetime.now()
    d0 = datetime.datetime(now.year, now.month, now.day).timestamp()
    m0 = datetime.datetime(now.year, now.month, 1).timestamp()
    return d0, m0


def risk_state(name):
    d0, m0 = day_bounds()
    mode = mode_for(strat(name))
    losses_today = q("SELECT COUNT(*) c FROM signals WHERE kind='bet' AND mode=? AND strategy=? AND status='lost' AND settled_ts>=?",
                     (mode, name, d0), one=True)["c"]
    month_pnl = q("SELECT COALESCE(SUM(pnl),0) s FROM signals WHERE kind='bet' AND mode=? AND strategy=? AND status IN ('won','lost','void') AND settled_ts>=?",
                  (mode, name, m0), one=True)["s"]
    before_month = q("SELECT COALESCE(SUM(pnl),0) s FROM signals WHERE kind='bet' AND mode=? AND strategy=? AND status IN ('won','lost','void') AND settled_ts<?",
                     (mode, name, m0), one=True)["s"]
    month_start_bank = CFG["starting_bankroll"] + before_month
    open_bets = q("SELECT COUNT(*) c FROM signals WHERE kind='bet' AND mode=? AND strategy=? AND status='open'", (mode, name), one=True)["c"]
    month_limit = -month_start_bank * CFG["monthly_loss_stop_pct"] / 100
    reasons = []
    if losses_today >= CFG["daily_loss_stop"]:
        reasons.append(f"daily stop: {losses_today} losses today")
    if month_pnl <= month_limit:
        reasons.append(f"monthly stop: month P&L ${month_pnl:,.2f} (limit ${month_limit:,.2f})")
    if open_bets >= CFG["max_open_bets"]:
        reasons.append(f"{open_bets} bets already open (max {CFG['max_open_bets']})")
    return {"losses_today": losses_today, "month_pnl": month_pnl, "month_limit": month_limit,
            "open_bets": open_bets, "blocked": bool(reasons), "reasons": reasons}


def fill_from_asks(asks, stake, max_price):
    """Walk the order book up to max_price. Returns (cost, shares, avg_price)."""
    cost = shares = 0.0
    for price, size in asks:
        if price > max_price or cost >= stake - 1e-9:
            break
        take_cost = min(stake - cost, price * size)
        cost += take_cost
        shares += take_cost / price
    return cost, shares, (cost / shares if shares else None)


def handle_trigger(m, side, player, v, S, trigger_note=""):
    cid, name = m["cid"], S["name"]
    mark_done(cid, name, "signalled")   # one signal per match per strategy
    base = dict(cid=cid, ts=time.time(), mode=CFG["mode"], side=side, player=player, title=m["title"],
                slug=m["slug"], score=m["score"], start_price=(m["p0"] if side == 0 else 1 - m["p0"]),
                trigger_last=v["signal"], ask=v["ask"], volume_at_trigger=m["volume"])
    small, why = is_small(m["title"], m["volume"])
    note, kind = "", "bet"
    stake = next_stake(name)
    max_buy = S["max_buy_price"]
    cost = shares = avg = None
    ok, why_not = eligible_for(S, small, why)
    if not ok:
        kind, note = "skip", f"not eligible: {why_not}"
    elif CFG.get("require_traded_start_price", True) and (m["p0_source"] or "") != "last trade before start":
        kind, note = "skip", "no real pre-match trade, so the start price is uncertain (the backtest skipped these)"
    elif v["ask"] is None or v["ask"] > max_buy:
        kind, note = "skip", f"price ran past {max_buy:.2f} (best ask {v['ask']})"
    else:
        risk = risk_state(name)
        if risk["blocked"]:
            kind, note = "skip", "blocked: " + "; ".join(risk["reasons"])
        else:
            cost, shares, avg = fill_from_asks(v["asks"], stake, max_buy)
            if cost < stake * 0.5:
                kind, note = "skip", f"not enough shares for sale at {max_buy:.2f} or less (only ${cost:,.2f})"
    if kind == "bet" and trigger_note:
        note = trigger_note
    if kind == "skip":
        # track what the bet WOULD have done, so the filters can be checked later
        ref = v["ask"] if v["ask"] is not None else v["price"]
        cost, shares, avg = stake, stake / ref, ref
    fee = round(cost * CFG["fee_pct"] / 100, 4) if kind == "bet" else 0.0
    live_alert = CFG["mode"] == "live" and S.get("live_alerts", False)
    row_mode = mode_for(S)
    exec_("""INSERT INTO signals(cid,ts,mode,kind,side,player,title,slug,score,start_price,trigger_last,ask,
             stake,shares,fee,status,volume_at_trigger,note,strategy) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          (base["cid"], base["ts"], row_mode, kind, side, player, base["title"], base["slug"], base["score"],
           base["start_price"], base["trigger_last"], avg, round(cost, 2), shares, fee, "open",
           base["volume_at_trigger"], note, name))
    if kind == "bet":
        hook_info = {"strategy": name, "cid": cid, "side": side, "player": player, "title": m["title"],
                     "token_id": json.loads(m["tokens"])[side], "ask": v["ask"], "paper_price": avg}
        for hook in BET_HOOKS:
            try:
                hook(hook_info)
            except Exception as e:
                log(f"bet hook error: {e}", "warn")
        verb = "ALERT - consider buying" if live_alert else "PAPER BUY"
        msg = f"[{name}] {verb}: {player} at {avg:.2f} for ${cost:,.2f}  |  {m['title']}  |  score {m['score'] or '-'}"
        log(msg, "signal")
        if live_alert or (CFG["mode"] == "paper" and CFG.get("alert_in_paper_mode")):
            alert(f"[{name}] {player} at {avg:.2f}  stake ${cost:,.0f}", m["title"])
    else:
        log(f"[{name}] Signal skipped: {player} ({m['title']}) - {note}", "skip")


def alert(title, body):
    if CFG.get("alert_sound") and sys.platform == "win32":
        try:
            import winsound
            for _ in range(3):
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                time.sleep(0.25)
        except Exception:
            pass
    if CFG.get("alert_windows_notification") and sys.platform == "win32":
        t = title.replace("'", "''").replace('"', "")
        b = body.replace("'", "''").replace('"', "")
        ps = ("[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
              "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
              f"$n=$x.GetElementsByTagName('text');$n.Item(0).AppendChild($x.CreateTextNode('TennisEdge: {t}'))>$null;"
              f"$n.Item(1).AppendChild($x.CreateTextNode('{b}'))>$null;"
              "$id='{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
              "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($x))")
        try:
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass


# ----------------------------------------------------------------------------- settlement
def settle_open():
    rows = q("SELECT * FROM signals WHERE status='open'")
    cids = sorted({r["cid"] for r in rows})
    info = {}
    for i in range(0, len(cids), 20):
        qs = "&".join("condition_ids=" + c for c in cids[i:i + 20])
        try:
            res = http_json(f"{GAMMA}/markets?{qs}&closed=true&limit=50")
        except Exception as e:
            log(f"settlement lookup failed: {e}", "warn")
            continue
        for mk in res or []:
            info[mk.get("conditionId")] = mk
    for r in rows:
        mk = info.get(r["cid"])
        if not mk or not mk.get("closed"):
            continue
        try:
            prices = [float(x) for x in json.loads(mk.get("outcomePrices") or "[]")]
        except ValueError:
            continue
        if len(prices) != 2 or not (prices[0] in (0, 1, 0.5) and abs(sum(prices) - 1) < 1e-6):
            continue
        payout = prices[r["side"]]
        pnl = r["shares"] * payout - r["stake"] - (r["fee"] or 0)
        status = "won" if payout == 1 else "lost" if payout == 0 else "void"
        exec_("UPDATE signals SET status=?, pnl=?, settled_ts=?, final_volume=? WHERE id=?",
              (status, round(pnl, 2), time.time(), float(mk.get("volume") or 0), r["id"]))
        exec_("UPDATE markets SET status='settled' WHERE cid=?", (r["cid"],))
        if r["kind"] == "bet":
            log(f"[{r['strategy']}] Settled: {r['player']} {status.upper()}  P&L ${pnl:,.2f}  |  {r['title']}", "settle")
    STATUS["last_settle"] = time.time()


# ----------------------------------------------------------------------------- loops
def loop(name, fn, every_key):
    while True:
        try:
            fn()
        except Exception as e:
            STATUS["errors"] += 1
            STATUS["last_error"] = f"{name}: {e}"
            log(f"{name} error: {e}", "warn")
            if os.environ.get("TENNISEDGE_DEBUG"):
                traceback.print_exc()
        time.sleep(max(1, float(CFG[every_key])))


def markets_job():
    refresh_markets()
    ensure_start_prices()
    recheck_running_matches()


# ----------------------------------------------------------------------------- dashboard
def summary(kind, name):
    rows = q("SELECT * FROM signals WHERE kind=? AND mode=? AND strategy=?", (kind, mode_for(strat(name)), name))
    settled = [r for r in rows if r["status"] in ("won", "lost", "void")]
    won = sum(1 for r in settled if r["status"] == "won")
    pnl = sum(r["pnl"] for r in settled)
    staked = sum(r["stake"] for r in settled)
    d0, _ = day_bounds()
    paid = [r["ask"] for r in rows if r["ask"]]
    return {"signals": len(rows), "open": sum(1 for r in rows if r["status"] == "open"), "settled": len(settled),
            "avg_price": round(sum(paid) / len(paid), 3) if paid else None,
            "won": won, "lost": sum(1 for r in settled if r["status"] == "lost"),
            "win_pct": round(won / len(settled) * 100, 1) if settled else None,
            "pnl": round(pnl, 2), "staked": round(staked, 2),
            "roi_pct": round(pnl / staked * 100, 1) if staked else None,
            "today_pnl": round(sum(r["pnl"] for r in settled if r["settled_ts"] >= d0), 2)}


def state():
    now = time.time()
    sigs = [dict(r) for r in q("SELECT * FROM signals ORDER BY id DESC LIMIT 150")]
    live = sorted(LIVE.values(), key=lambda x: x["start"])
    strats = []
    for S in strategies():
        n = S["name"]
        strats.append({**S, "view_mode": mode_for(S), "bankroll": round(bankroll(n), 2), "next_stake": next_stake(n),
                       "bets": summary("bet", n), "skips": summary("skip", n), "risk": risk_state(n)})
    real = None
    if TRADER is not None:
        try:
            real = TRADER.state()
        except Exception as e:
            real = {"setup": "error", "error": str(e)}
    tracking = [{**R, **tracking_summary(R["name"])} for R in CFG.get("tracking_rules", [])]
    return {"now": now, "mode": CFG["mode"], "config": CFG, "strategies": strats, "real": real, "tracking": tracking,
            "live": [x for x in live if x["start"] <= now], "upcoming": [x for x in live if x["start"] > now][:30],
            "signals": sigs, "events": EVENTS[-60:][::-1], "status": STATUS}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/api/state"):
            self._send(200, json.dumps(state(), default=str), "application/json")
        elif self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "dashboard.html"), encoding="utf-8") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        if self.path == "/api/mode":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                mode = json.loads(self.rfile.read(n) or b"{}").get("mode")
            except ValueError:
                mode = None
            if mode in ("paper", "live"):
                CFG["mode"] = mode
                cfg = dict(DEFAULT_CONFIG)
                if os.path.exists(CONFIG_PATH):
                    with open(CONFIG_PATH, encoding="utf-8") as f:
                        cfg.update(json.load(f))
                cfg["mode"] = mode
                save_config(cfg)
                log(f"Mode switched to {mode.upper()}", "info")
                self._send(200, json.dumps({"ok": True, "mode": mode}), "application/json")
                return
        self._send(400, json.dumps({"ok": False}), "application/json")


def main():
    load_config()
    db()
    port = int(CFG["dashboard_port"])
    log(f"TennisEdge starting in {CFG['mode'].upper()} mode. Dashboard: http://127.0.0.1:{port}")
    log("Using the 'requests' library for Polymarket data." if _SESSION is not None else
        "Note: 'requests' not found; using Python's built-in web tool (run: py -m pip install requests).")
    if CFG["mode"] == "live":
        log("LIVE mode = alerts only. The app never places real bets.")
    global TRADER
    if os.path.exists(os.path.join(HERE, "live_trader.py")):
        import live_trader
        TRADER = live_trader
        live_trader.attach(sys.modules[__name__])
    for name, fn, key in (("markets", markets_job, "market_refresh_seconds"),
                          ("prices", poll_prices, "price_poll_seconds"),
                          ("settle", settle_open, "settle_check_seconds")):
        threading.Thread(target=loop, args=(name, fn, key), daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    if CFG.get("open_browser_on_start"):
        threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("TennisEdge stopped.")


if __name__ == "__main__":
    main()
