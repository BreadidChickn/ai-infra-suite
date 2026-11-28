"""One-command entrypoint for the Alpaca PAPER cycle (for a routine / cron). Never real money, never the live endpoint.

  python -m aitrader.paper_cycle              # one cycle: market must be open; plan -> paper orders -> publish -> summary
  python -m aitrader.paper_cycle --report     # read-only daily report (no orders, no state writes, no publishing)
  python -m aitrader.paper_cycle --report --json [--date YYYYMMDD]
  python -m aitrader.paper_cycle --no-publish # cycle without posting to the terminal (payloads still go to outbox/)

A cycle needs TRADING_MODE=paper (default), DRY_RUN=false, ALLOW_ORDERS=1 and the paper keys in the environment;
otherwise it prints what is missing and exits 2 without touching anything. Exit codes: 0 ok (also "market closed"),
1 cycle refused/failed (no orders, or something to look at), 2 not configured for paper orders, 3 orders placed but
publishing to the terminal failed. Output never contains key values."""
import argparse, json, os, sys, datetime as dt
from .config import CFG, STATE
from . import paper, reconcile as rc


def _client():
    from .alpaca import Alpaca
    c = Alpaca(mode="paper")  # explicit paper: never Alpaca.for_mode(), never the live endpoint
    paper.assert_paper_client(c)
    return c


def _prices_from_plan(plan):
    p = {k: v.get("price") for k, v in plan["signals"].items() if v.get("price")}
    p.update(plan["meta"]["prices"])
    return p


def _fmt(sleeves_eq):
    return ", ".join(f"{s} ${e:.2f}" for s, e in sleeves_eq.items())


def cycle(publish=True, out=print, client=None):
    refusals = paper.paper_refusals(os.environ, STATE)
    if refusals:
        out("paper cycle NOT run — not configured for paper orders: " + "; ".join(refusals)); return 2
    client = client or _client()
    clk = client.clock()
    if not clk.get("is_open"):
        out(f"market closed (next open {clk.get('next_open')}); no cycle run, no orders, nothing published"); return 0
    from . import live
    from .publisher import Publisher, trades_from_plan, equity_from_state, status_payload, mode_info
    snap, f = live.run(client=client)
    p = snap.get("paper") or {}
    if not p.get("executed"):
        out("paper cycle REFUSED — no orders placed: " + "; ".join(p.get("refused") or ["paper orders were not requested"]))
        out(f"plan: {f}"); return 1
    prices = _prices_from_plan(snap)
    after = rc.reconcile(client, STATE, prices=prices, prev_state=live.load_state(), capital=CFG.CAPITAL)  # post-trade books from broker fills
    eq = {s: rc.book_equity(b, prices) for s, b in after["state"]["sleeves"].items()}
    rcode = 0
    if publish:
        try:
            pub = Publisher(); posted = {}
            trades = trades_from_plan(snap, mode_info())
            posted["trades"] = pub.post("/api/bot/trades", {"trades": trades})
            posted["equity"] = pub.post("/api/bot/equity", {"equity": equity_from_state(after["state"], prices)})
            posted["status"] = pub.post("/api/bot/status", status_payload())
            posted = {k: v.get("status") for k, v in posted.items()}
        except Exception as e:
            posted, rcode = {"error": f"{type(e).__name__}: {str(e)[:150]}"}, 3
        if any(isinstance(v, int) and v >= 400 for v in posted.values()): rcode = 3
    else: posted = "skipped (--no-publish)"
    out(f"paper cycle done — plan {f}")
    for s, c in (p.get("summary") or {}).items():
        out(f"  {s:6s} placed {c['placed']} (filled {c['filled']}, partial {c['partial']}, open {c['open']}, rejected {c['rejected']}), skipped {c['skipped']}")
    skipped = [o for o in snap["orders"] if o.get("event") in ("skipped", "refused", "not_processed")]
    for o in skipped: out(f"  skipped {o['sleeve']} {o['side']} {o['symbol']}: {str(o.get('skip_reason'))[:140]}")
    out("sleeve equity: " + _fmt(eq))
    out(f"reconcile after orders: {'OK' if after['ok'] else 'MISMATCH ' + json.dumps(after['mismatches'] or after['problems'], default=str)[:300]}")
    if p.get("error"): out("EXECUTOR ERROR (some orders may be unprocessed): " + p["error"]); rcode = rcode or 1
    out(f"published to terminal {CFG.BOT_API}: {posted}")
    return rcode


def _oday(o):
    m = rc._TAG.match(o.get("client_order_id") or "")
    return o["client_order_id"][m.end() - 9:m.end() - 1] if m else None  # the YYYYMMDD part of '<sleeve>-<YYYYMMDD>-'


def report(day=None, client=None, as_json=False, out=print):
    """Read-only: account, per-sleeve equity / return vs SPY sleeve and vs D_EW sleeve, positions, fills."""
    client = client or _client()
    from . import live
    prev = live.load_state()
    day = day or dt.date.today().strftime("%Y%m%d")
    clk, ac = client.clock(), client.account()
    start = prev.get("start"); after = None
    if start:
        try: after = (dt.date.fromisoformat(str(start)[:10]) - dt.timedelta(days=1)).isoformat() + "T00:00:00Z"
        except ValueError: pass
    orders = rc.fetch_orders(client, after=after); positions = client.positions() or []
    cash0 = {s: float(CFG.CAPITAL) for s in rc.SLEEVES}; halts = rc.halt_times(STATE)
    books, fills, problems, last_px = rc.rebuild_books(orders, cash0, halts)
    old, _, _, _ = rc.rebuild_books([o for o in orders if _oday(o) != day], cash0, halts)
    px, lastday = dict(last_px), {}
    for p in positions:
        q = rc._f(p.get("qty")); cp = rc._f(p.get("current_price")) or (rc._f(p.get("market_value")) / q if q else 0.0)
        if cp > 0: px[p["symbol"]] = cp
        lastday[p["symbol"]] = rc._f(p.get("lastday_price")) or cp
    mism = rc.compare(books, positions, {f["symbol"] for f in fills}, float(os.environ.get("RECON_TOL_USD", 0.50)), px)
    rows = {}
    for s, b in books.items():
        eq = rc.book_equity(b, px)
        eq_old = rc.book_equity(old[s], {k: lastday.get(k, px.get(k, 0.0)) for k in set(old[s]["shares"]) | set(b["shares"])})
        rows[s] = {"equity": round(eq, 4), "cash": round(b["cash"], 4), "return_pct": round((eq / CFG.CAPITAL - 1) * 100, 3),
                   "day_pct": round((eq / eq_old - 1) * 100, 3) if eq_old > 0 else None,
                   "positions": [{"ticker": k, "qty": q, "price": px.get(k), "value": round(q * px.get(k, 0.0), 4)} for k, q in sorted(b["shares"].items())]}
    for s, r in rows.items():
        for ref, key in (("D_SPY", "vs_spy_pp"), ("D_EW", "vs_ew_pp")):
            r[key] = round(r["return_pct"] - rows[ref]["return_pct"], 3)
    todays = [f for f in fills if (f.get("client_order_id") or "") and _oday(f) == day]
    rep = {"asof": dt.datetime.now().isoformat(timespec="seconds"), "date": day, "market_open": bool(clk.get("is_open")),
           "account": {"status": ac.get("status"), "equity": ac.get("equity"), "cash": ac.get("cash")},
           "broker_positions": [{"ticker": p["symbol"], "qty": p.get("qty"), "market_value": p.get("market_value"), "unrealized_pl": p.get("unrealized_pl")} for p in positions],
           "sleeves": rows, "fills_on_date": todays, "orders_total": len(orders),
           "reconcile": {"ok": not mism and not problems, "mismatches": mism, "problems": problems},
           "note": "return_pct = sleeve book equity vs its $100 start; vs_spy_pp / vs_ew_pp = percentage points above the D_SPY / D_EW sleeves (same fills, same account). day_pct valued at prior close."}
    if as_json: out(json.dumps(rep, indent=1, default=str)); return rep
    out(f"PAPER REPORT {day} — market {'open' if rep['market_open'] else 'closed'} — account {ac.get('status')} equity ${rc._f(ac.get('equity')):,.2f} cash ${rc._f(ac.get('cash')):,.2f} — {len(orders)} orders on record")
    out(f"{'sleeve':7s}{'equity':>9s}{'ret %':>8s}{'vs SPY':>8s}{'vs EW':>8s}{'day %':>8s}  positions")
    for s, r in rows.items():
        pos = ", ".join(f"{p['ticker']} {p['qty']:.4g}=${p['value']:.2f}" for p in r["positions"]) or "(cash)"
        dp = "n/a" if r["day_pct"] is None else f"{r['day_pct']:+.2f}"
        out(f"{s:7s}{r['equity']:>9.2f}{r['return_pct']:>+8.2f}{r['vs_spy_pp']:>+8.2f}{r['vs_ew_pp']:>+8.2f}{dp:>8s}  {pos}")
    out(f"fills on {day}: " + (("; ".join(f"{f['sleeve']} {f['side']} {f['qty']:.4g} {f['symbol']} @ {f['price']:.2f}" for f in todays)) or "none"))
    out("broker positions: " + (", ".join(f"{p['symbol']} {rc._f(p.get('qty')):.4g} (${rc._f(p.get('market_value')):.2f})" for p in positions) or "none"))
    out("reconcile: " + ("OK" if rep["reconcile"]["ok"] else "MISMATCH " + json.dumps(mism or problems, default=str)[:300]))
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m aitrader.paper_cycle", description=__doc__.split("\n")[0])
    ap.add_argument("--report", action="store_true", help="read-only daily report")
    ap.add_argument("--json", action="store_true", help="with --report: JSON output")
    ap.add_argument("--date", help="with --report: fills of this order date (YYYYMMDD), default today")
    ap.add_argument("--no-publish", action="store_true", help="cycle: do not POST to the terminal")
    a = ap.parse_args(argv)
    try:
        if a.report: report(day=a.date, as_json=a.json); return 0
        return cycle(publish=not a.no_publish)
    except paper.PaperRefused as e:
        print(f"REFUSED: {e}"); return 1
    except RuntimeError as e:
        print(f"ERROR: {str(e)[:300]}"); return 1


if __name__ == "__main__":
    sys.exit(main())
