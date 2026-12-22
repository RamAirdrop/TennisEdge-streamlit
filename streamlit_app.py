"""
TennisEdge on Streamlit Community Cloud - paper testing only.

The scanner (same engine as the PC version) runs in the background inside the Streamlit server.
It never places real bets. Results are saved to your GitHub repository's "data" branch.
"""
import datetime
import os
import threading
import time

import pandas as pd
import streamlit as st

import cloud_store
import tennis_edge as te

HERE = os.path.dirname(os.path.abspath(__file__))
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

st.set_page_config(page_title="TennisEdge", page_icon="🎾", layout="wide")


@st.cache_resource
def engine():
    """Starts the scanner once per server process (not once per browser tab)."""
    te.DB_PATH = os.path.join(HERE, "tennis_edge.db")
    te.LOG_PATH = os.path.join(HERE, "tennis_edge.log")
    te.CONFIG_PATH = os.path.join(HERE, "config.json")
    te.load_config()
    te.CFG["mode"] = "paper"                      # this deployment is paper testing only
    store = None
    try:
        store = cloud_store.Store.from_secrets(st.secrets)
    except Exception:
        store = None
    if store:
        try:
            te.log(store.restore(te.DB_PATH))
        except Exception as e:
            store.last_error = str(e)
            te.log(f"Could not load saved results from GitHub: {e}", "warn")
    else:
        te.log("GitHub storage is not set up (see SETUP.md): results will be lost when the app restarts.", "warn")
    te.db()
    for name, fn, key in (("markets", te.markets_job, "market_refresh_seconds"),
                          ("prices", te.poll_prices, "price_poll_seconds"),
                          ("settle", te.settle_open, "settle_check_seconds")):
        threading.Thread(target=te.loop, args=(name, fn, key), daemon=True).start()
    if store:
        threading.Thread(target=cloud_store.backup_loop,
                         args=(store, te.db, te.DB_LOCK, te.DB_PATH, te.log, int(te.CFG.get("backup_seconds", 600))),
                         daemon=True).start()
    te.log("TennisEdge engine started on Streamlit (PAPER mode, no real bets).")
    return {"store": store, "started": time.time()}


ENG = engine()
STORE = ENG["store"]


def t(ts):
    return datetime.datetime.fromtimestamp(ts, IST).strftime("%d %b %H:%M") if ts else "–"


def ago(ts):
    if not ts:
        return "never"
    s = int(time.time() - ts)
    return f"{s}s ago" if s < 120 else f"{s // 60} min ago"


def money(v):
    return "–" if v is None else (f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}")


def pct(v):
    return "–" if v is None else f"{v}%"


def cents(v):
    return "–" if v is None else f"{v * 100:.1f}¢"


st.title("🎾 TennisEdge")
st.caption("Paper testing on Polymarket tennis · simulated buys, no real money · times in IST")


@st.fragment(run_every="5s")
def live_view():
    s = te.state()
    stt = s["status"]

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Matches tracked", stt["markets_tracked"])
    c2.metric("Prices checked", ago(stt["last_price_poll"]))
    c3.metric("Results saved to GitHub", ago(STORE.last_backup) if STORE else "not set up")
    c4.metric("Network hiccups", stt["errors"])
    if STORE and STORE.last_error:
        st.warning(f"GitHub storage problem: {STORE.last_error}")
    if stt["last_error"] and time.time() - (stt["last_price_poll"] or 0) > 60:
        st.error(f"The scanner hasn't checked prices for a while. Last error: {stt['last_error']}")

    st.subheader("Strategy comparison")
    rows = []
    for S in s["strategies"]:
        b, r = S["bets"], S["risk"]
        rows.append({
            "Rule": S["name"],
            "Trigger / buy limit": (f"fav ≥{round(S['min_start_price'] * 100)}¢ falls to {round(S['crash_to'] * 100)}¢ (big markets)" if S.get("type") == "crash"
                                    else f"fav ≥{round(S['min_start_price'] * 100)}¢ loses set 1" if S.get("type") == "lost_set1"
                                    else f"{round(S['trigger_price'] * 100)}¢ / ≤{round(S['max_buy_price'] * 100)}¢"),
            "Bankroll": money(S["bankroll"]), "P&L": money(b["pnl"]), "Return": pct(b["roi_pct"]),
            "Win rate": pct(b["win_pct"]),
            "Break-even": (f"~{round((b['avg_price'] + 0.01) * 100)}%" if b.get("avg_price")
                           else f"~{round(((S['max_buy_price'] + S['trigger_price']) / 2 + 0.01) * 100)}%" if S.get("trigger_price") else "–"),
            "Settled / open": f"{b['settled']} / {b['open']}", "Today": money(b["today_pnl"]),
            "Next stake": money(S["next_stake"]),
            "Risk limits": ("PAUSED: " + "; ".join(r["reasons"])) if r["blocked"]
            else f"OK · {r['losses_today']}/{s['config']['daily_loss_stop']} losses today",
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    st.caption("Each rule has its own paper bankroll and loss limits. Judge them after ~100 settled bets each.")

    st.subheader("Paper bets")
    vm = {S["name"]: S["view_mode"] for S in s["strategies"]}
    bets = [x for x in s["signals"] if x["kind"] == "bet" and vm.get(x["strategy"]) == x["mode"]]
    if bets:
        st.dataframe(pd.DataFrame([{
            "Time": t(x["ts"]), "Rule": x["strategy"], "Match": x["title"], "Player": x["player"],
            "Score at buy": x["score"] or "–", "Start": cents(x["start_price"]), "Price": cents(x["ask"]),
            "Stake": money(x["stake"]),
            "Result": {"open": "in play", "won": "won", "lost": "lost"}.get(x["status"], x["status"]),
            "P&L": money(x["pnl"]),
        } for x in bets]), hide_index=True, use_container_width=True)
    else:
        st.info("No paper bets yet. They appear when a player in a small market rises from below the start "
                "limit to the trigger price during the match.")

    st.subheader("Live matches being watched")
    live = s["live"]
    if live:
        st.dataframe(pd.DataFrame([{
            "Match": m["title"], "Score": m["score"] or "–",
            "Start price": " / ".join(cents(x) for x in ([m["p0"], 1 - m["p0"]] if m["p0"] is not None else [None, None])),
            "Price now": " / ".join(cents(x) for x in m["last"]),
            "Best ask": " / ".join(cents(x) for x in m["ask"]),
            "Volume": f"${m['volume']:,.0f}" if m["volume"] else "–",
            "Eligible": "yes" if m["small"] else f"no – {m['why_not']}",
        } for m in live]), hide_index=True, use_container_width=True)
    else:
        st.caption("No tennis matches live right now.")

    if s.get("tracking"):
        st.subheader("Tracking-only rules (no money, not in any bankroll)")
        st.dataframe(pd.DataFrame([{
            "Rule": T["name"], "What it records": T.get("about", ""), "Signals": T["signals"],
            "Settled / open": f"{T['settled']} / {T['open']}", "Fav won": pct(T["win_pct"]),
            "Avg price": cents(T["avg_price"]), "Would-have P&L ($10 each)": money(T["pnl"]), "Return": pct(T["roi_pct"]),
        } for T in s["tracking"]]), hide_index=True, use_container_width=True)
        tr = [x for x in s["signals"] if x["kind"] == "track"][:20]
        if tr:
            st.dataframe(pd.DataFrame([{"Time": t(x["ts"]), "Rule": x["strategy"], "Match": x["title"], "Favourite": x["player"],
                                        "Before match": cents(x["start_price"]), "Price": cents(x["ask"]),
                                        "Result": {"open": "in play"}.get(x["status"], x["status"]), "Note": x["note"]}
                                       for x in tr]), hide_index=True, use_container_width=True)
        else:
            st.caption("Nothing tracked yet. Most signals will come from big tournaments (e.g. the Australian Open in January).")

    left, right = st.columns(2)
    with left:
        st.subheader("Skipped signals")
        for S in s["strategies"]:
            k = S["skips"]
            st.write(f"**{S['name']}**: " + (f"{k['signals']} skipped · settled {k['settled']} · "
                                             f"would-have-won {pct(k['win_pct'])} · would-have P&L {money(k['pnl'])}"
                                             if k["signals"] else "none yet"))
        skips = [x for x in s["signals"] if x["kind"] == "skip"][:30]
        if skips:
            st.dataframe(pd.DataFrame([{"Time": t(x["ts"]), "Rule": x["strategy"], "Match": x["title"],
                                        "Player": x["player"], "Result": x["status"], "Why skipped": x["note"]}
                                       for x in skips]), hide_index=True, use_container_width=True)
    with right:
        st.subheader("Activity log")
        st.code("\n".join(f"{t(e['ts'])}  {e['msg']}" for e in s["events"][:40]) or "–", language=None)


live_view()

with st.expander("The rules"):
    c = te.CFG
    st.markdown(
        f"- 70c / 65c: small markets only (under ${c['max_market_volume']:,} traded; no Grand Slams or big events). "
        f"All rules: no UTR, a real trade before the start\n"
        + "\n".join(f"- **{S['name']}**: " + (S["about"] if S.get("about") else
                    f"player under {round(S['max_start_price'] * 100)}¢ at the start rises to "
                    f"{round(S['trigger_price'] * 100)}¢ during the match → buy at {round(S['max_buy_price'] * 100)}¢ or less")
                    for S in c["strategies"])
        + f"\n- One bet per match per rule, hold to the end; stake {c['stake_pct']}% of that rule's bankroll "
          f"(started at ${c['starting_bankroll']:,}); pause after {c['daily_loss_stop']} losses in a day or a "
          f"{c['monthly_loss_stop_pct']}% monthly loss\n- **Paper only: no real bets are ever placed.**")
    if STORE and st.button("Save results to GitHub now"):
        try:
            saved = STORE.save(cloud_store.snapshot(te.db(), te.DB_LOCK, te.DB_PATH))
            st.success("Saved." if saved else "Nothing new to save.")
        except Exception as e:
            st.error(f"Save failed: {e}")
