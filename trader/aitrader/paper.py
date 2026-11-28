"""Alpaca PAPER order path (never real money). Stdlib only, so it is unit-tested with a fake broker.

Runs only when ALL hold (paper_refusals() lists what is missing):
  TRADING_MODE=paper (the default), DRY_RUN=false, ALLOW_ORDERS=1, paper keys set, no kill switch
  (TRADING_HALT=1 or state/KILL), and the client's base URL is exactly https://paper-api.alpaca.markets.
Anything else = plan only (dry run), exactly as before. The live path (live_guard) is separate and unchanged.

Sequencing is the shared executor.run_sequence: every sell goes out first, we wait for the sells to FILL, and
only then buys, sized from filled proceeds. Sizing rails (the paper account has ~$100k and margin; the sleeves must not):
  * every sleeve trades only its own book (state/sleeves.json, rebuilt from broker fills by reconcile): total buys of a
    sleeve <= that sleeve's book cash + its FILLED sell proceeds (no margin), and sleeve holdings <= CAPITAL ($100);
  * the account's own cash is an extra ceiling; long-only (no shorts; SH is a long inverse ETF);
  * a sell can never exceed the sleeve's book shares nor the broker's position (shared names such as AAPL in A, B, E);
  * assets that are not tradable, or not fractionable for a notional order, are skipped with the reason recorded.
Idempotent per day: an order whose client_order_id already exists at the broker is not sent twice (still working or
filled -> skipped; cancelled/expired/rejected without fill -> resent with an '-rN' suffix, which reconcile still attributes)."""
import json, os, datetime as dt
from urllib.parse import urlparse
from . import executor
from .executor import await_fills, run_sequence, num
from . import live_guard, reconcile as rc

PAPER_HOST = "paper-api.alpaca.markets"
WORKING = ("new", "accepted", "pending_new", "partially_filled", "held", "accepted_for_bidding",
           "pending_replace", "pending_cancel", "calculated", "stopped", "suspended")


class PaperRefused(RuntimeError):
    pass


def execute_requested(env=None):
    """True when the environment asks for paper orders (mode paper, DRY_RUN=false, ALLOW_ORDERS=1)."""
    env = os.environ if env is None else env
    return (env.get("TRADING_MODE", "paper").strip().lower() == "paper"
            and env.get("DRY_RUN", "true").strip().lower() in ("false", "0", "no")
            and env.get("ALLOW_ORDERS") == "1")


def paper_refusals(env=None, state_dir=None):
    """Reasons paper orders are refused ([] = go). Never includes key values."""
    env = os.environ if env is None else env
    r = []
    mode = env.get("TRADING_MODE", "paper").strip().lower()
    if mode != "paper": r.append(f"TRADING_MODE is {mode!r}, not 'paper'")
    if env.get("DRY_RUN", "true").strip().lower() not in ("false", "0", "no"): r.append("DRY_RUN is not false")
    if env.get("ALLOW_ORDERS") != "1": r.append("ALLOW_ORDERS is not 1")
    if not env.get("ALPACA_API_KEY_ID") or not env.get("ALPACA_API_SECRET_KEY"): r.append("ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY not set")
    if state_dir is not None and live_guard.kill_switch(state_dir, env): r.append("kill switch active (state/KILL or TRADING_HALT=1)")
    return r


def assert_paper_client(client):
    base = getattr(client, "base", None)
    try: u = urlparse(str(base))
    except ValueError: u = None
    if not u or u.scheme != "https" or u.hostname != PAPER_HOST or u.port not in (None, 443):
        raise PaperRefused(f"refusing: client endpoint is not https://{PAPER_HOST}")
    if getattr(client, "mode", "paper") != "paper": raise PaperRefused("refusing: client is not in paper mode")


def _iso(s):
    t = rc.parse_ts(s)
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if t else None


class PaperExecutor:
    def __init__(self, client, state_dir, books, prices=None, env=None, capital=100.0, now=None, sleep=None, monotonic=None, day=None):
        self.env = os.environ if env is None else env
        refusals = paper_refusals(self.env, state_dir)
        if refusals: raise PaperRefused("; ".join(refusals))
        assert_paper_client(client)
        self.c, self.dir, self.books, self.prices = client, state_dir, books, prices or {}
        self.capital = float(capital)
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.sleep, self.mono = sleep, monotonic
        self.day = day or dt.date.today()
        try: self.fill_wait = float(self.env.get("PAPER_FILL_WAIT_S", self.env.get("LIVE_FILL_WAIT_S", 30)))
        except ValueError: self.fill_wait = 30.0
        os.makedirs(state_dir, exist_ok=True)
        self.results, self.held, self.existing = [], {}, {}

    # -- helpers
    def _log(self, rec):
        rec = {"ts": self.now().isoformat(timespec="seconds"), "mode": "paper", **rec}
        with open(os.path.join(self.dir, "paper_orders.jsonl"), "a") as f: f.write(json.dumps(rec, default=str) + "\n")
        return rec

    def _killed(self): return live_guard.kill_switch(self.dir, self.env)

    def _res(self, o, event, reason="", sent=None, resp=None):
        r = {"sleeve": o.get("sleeve"), "symbol": o.get("symbol"), "side": o.get("side"),
             "planned_client_order_id": o.get("client_order_id"), "event": event, "reason": reason}
        if sent: r["sent"] = sent; r["client_order_id"] = sent.get("client_order_id")
        if resp: self._fold(r, resp)
        self.results.append(r)
        self._log(r)
        return r

    @staticmethod
    def _fold(r, od):
        r.update({"order_id": od.get("id"), "status": od.get("status"), "filled_qty": num(od.get("filled_qty")),
                  "filled_avg_price": num(od.get("filled_avg_price"), None) if od.get("filled_avg_price") else None,
                  "submitted_at": _iso(od.get("submitted_at") or od.get("created_at")), "filled_at": _iso(od.get("filled_at"))})

    def _asset_ok(self, o):
        """(tradable, fractionable) from the plan's annotation, else a read-only asset lookup."""
        if "alpaca_tradable" in o and "fractionable" in o: return bool(o["alpaca_tradable"]), bool(o["fractionable"])
        a = self.c.asset(o["symbol"]) or {}
        return bool(a.get("tradable")), bool(a.get("fractionable"))

    def _dedup(self, o):
        """(skip_reason|None, coid to send). Same client_order_id already at the broker -> never send twice."""
        base = o["client_order_id"]
        ex = self.existing.get(base)
        if not ex: return None, base
        st = ex.get("status")
        if st in WORKING: return f"already working at broker today (order {ex.get('id')}, {st})", None
        if num(ex.get("filled_qty")) > 0 or st == "filled": return f"already filled today (order {ex.get('id')}); book reconciled from it", None
        n = 2
        while f"{base[:44]}-r{n}" in self.existing: n += 1
        return None, f"{base[:44]}-r{n}"

    # -- rails
    def preflight(self):
        clk = self.c.clock()
        if not clk.get("is_open"): raise PaperRefused("market closed (clock.is_open is false); no orders sent")
        ac = self.c.account()
        if str(ac.get("status", "")).upper() != "ACTIVE": raise PaperRefused(f"paper account status is {ac.get('status')!r}, not ACTIVE")
        if ac.get("trading_blocked") or ac.get("account_blocked"): raise PaperRefused("paper account is blocked from trading")
        self.held = {p["symbol"]: num(p.get("qty")) for p in self.c.positions()}
        after = (self.day - dt.timedelta(days=1)).isoformat() + "T00:00:00Z"
        self.existing = {o.get("client_order_id"): o for o in rc.fetch_orders(self.c, after=after) if o.get("client_order_id")}
        return ac

    def _send(self, o, send, note=""):
        try:
            resp = self.c.submit_order(send, dry_run=False) or {}
        except Exception as e:
            return self._res(o, "error", (o.get("why", "") + " " + str(e)[:200]).strip(), sent=send, resp={"status": "rejected"})
        return self._res(o, "submitted", (o.get("why", "") + note).strip(), sent=send, resp=resp)

    def _one(self, o, ctx):
        s, sym, side = o.get("sleeve"), o.get("symbol"), o.get("side")
        book = self.books.get(s)
        if book is None: return self._res(o, "refused", f"unknown sleeve {s!r}")
        if side not in ("buy", "sell"): return self._res(o, "refused", "long-only: shorts/covers not allowed")
        tradable, frac = self._asset_ok(o)
        if not tradable: return self._res(o, "skipped", f"{sym} is not tradable at Alpaca")
        skip, coid = self._dedup(o)
        if skip: return self._res(o, "skipped", skip)
        send = {"symbol": sym, "side": side, "type": "market", "time_in_force": "day", "client_order_id": coid[:48]}
        px = self.prices.get(sym)
        px = px if isinstance(px, (int, float)) and px == px and px > 0 else None
        if side == "sell":
            book_q, brk_q = num(book["shares"].get(sym)), self.held.get(sym, 0.0)
            if book_q <= 1e-9 or brk_q <= 1e-9:
                return self._res(o, "refused", "long-only: cannot sell, the sleeve book or the broker holds none (no shorts)")
            if o.get("qty") is not None:
                q = num(o["qty"])
                if q > book_q + 1e-6: return self._res(o, "refused", f"cannot sell {q:g} {sym}: sleeve {s} book holds {book_q:g}")
                q = min(q, book_q, brk_q)
                if q <= 1e-9: return self._res(o, "refused", "nothing to sell after caps")
                send["qty"] = str(round(q, 9)); est = q
            else:
                if not frac: return self._res(o, "skipped", f"{sym} is not fractionable: notional trim not possible (needs whole shares)")
                n = num(o["notional"])
                if px and n > book_q * px + 0.01: n = round(book_q * px, 2)
                if n < 1.0: return self._res(o, "refused", "sell notional < $1")
                send["notional"] = f"{n:.2f}"; est = n / px if px else 0.0
            self.held[sym] = max(0.0, brk_q - est)
            return self._send(o, send)
        # buy: notional only, sized from the sleeve's own cash (+ filled sell proceeds), no margin
        if o.get("notional") is None: return self._res(o, "refused", "buys must be notional")
        if not frac: return self._res(o, "skipped", f"{sym} is not fractionable: notional buy not possible (skipped)")
        n = num(o["notional"])
        cap = min(n, ctx["cash"].get(s, 0.0), ctx["acct_cash"], ctx["room"].get(s, 0.0))
        if cap < 1.0:
            why = (f"no-margin cap: sleeve {s} has ${ctx['cash'].get(s, 0.0):.2f} book cash, ${ctx['room'].get(s, 0.0):.2f} room under "
                   f"${self.capital:.0f}, account cash ${ctx['acct_cash']:.2f}; buy ${n:.2f} not sent")
            return self._res(o, "refused", why)
        note = f" [clipped from ${n:.2f} to ${cap:.2f} by sleeve cash/capital caps]" if cap < n - 0.005 else ""
        cap = round(cap, 2)
        ctx["cash"][s] -= cap; ctx["room"][s] -= cap; ctx["acct_cash"] -= cap
        ctx["bought"][s] = ctx["bought"].get(s, 0.0) + cap
        send["notional"] = f"{cap:.2f}"
        return self._send(o, send, note)

    def _after_sells(self, sell_ids, ac):
        last, done = await_fills(self.c, sell_ids, self.fill_wait, self.sleep, self.mono, self._killed)
        by_id = {r.get("order_id"): r for r in self.results if r.get("order_id")}
        proceeds, sold = {}, {}
        for i, od in last.items():
            r = by_id.get(i)
            if r is not None: self._fold(r, od)
            q, p = num(od.get("filled_qty")), num(od.get("filled_avg_price"))
            if r is not None and q > 0 and p > 0:
                proceeds[r["sleeve"]] = proceeds.get(r["sleeve"], 0.0) + q * p
                sold[(r["sleeve"], r["symbol"])] = sold.get((r["sleeve"], r["symbol"]), 0.0) + q
        self._log({"event": "sell_fills", "proceeds": {k: round(v, 2) for k, v in proceeds.items()}, "orders": len(sell_ids),
                   "unfilled": [i for i in sell_ids if done.get(i) != "filled"]})
        acct_cash = max(0.0, num(ac.get("cash")) + sum(proceeds.values()))
        try:  # the broker's own cash is the hard ceiling: never buy with money the account does not show
            fresh = num(self.c.account().get("cash"), None)
            if fresh is not None: acct_cash = min(acct_cash, max(0.0, fresh))
        except Exception: pass
        cash, room = {}, {}
        for s, b in self.books.items():
            cash[s] = max(0.0, num(b.get("cash"))) + proceeds.get(s, 0.0)
            held_val = sum(max(0.0, num(q) - sold.get((s, sym), 0.0)) * (self.prices.get(sym) or 0.0) for sym, q in b["shares"].items())
            room[s] = max(0.0, self.capital - held_val)
        return {"cash": cash, "room": room, "acct_cash": acct_cash, "bought": {}, "start_cash": dict(cash)}

    def execute(self, orders):
        """orders: planner dicts. Returns one result per order (never raises on a single order's failure)."""
        ac = self.preflight()
        ctx_box = {}
        def after(ids):
            ctx_box["ctx"] = self._after_sells(ids, ac); return ctx_box["ctx"]
        run_sequence(orders, self._one, self._killed,
                     lambda o: self._res(o, "refused", "kill switch"),
                     lambda r: r.get("order_id") if r["event"] == "submitted" else None, after)
        by_id = {r["order_id"]: r for r in self.results if r.get("order_id")}
        if by_id:  # final state of every order: ONE list call (stays well inside Alpaca's request rate limit), then poll only stragglers
            try:
                for od in rc.fetch_orders(self.c, after=(self.day - dt.timedelta(days=1)).isoformat() + "T00:00:00Z"):
                    if od.get("id") in by_id: self._fold(by_id[od["id"]], od)
            except Exception as e: self._log({"event": "list_orders_failed", "error": str(e)[:150]})
            open_ids = [i for i, r in by_id.items() if r.get("status") not in executor.TERMINAL]
            last, _ = await_fills(self.c, open_ids, self.fill_wait, self.sleep, self.mono, self._killed)
            for i, od in last.items(): self._fold(by_id[i], od)
        ctx = ctx_box.get("ctx")
        if ctx:  # no-margin audit: what we sent per sleeve never exceeds its book cash + filled sell proceeds
            for s, spent in ctx["bought"].items():
                if spent > ctx["start_cash"].get(s, 0.0) + 0.01: self._log({"event": "NO_MARGIN_VIOLATION", "sleeve": s, "bought": spent})
        for r in self.results: self._log({"event": "final", **{k: v for k, v in r.items() if k != "sent"}})
        return self.results


def apply_results(plan_orders, results):
    """Fold executor results into the plan's order dicts (state/plan_YYYYMMDD.json)."""
    by_plan = {(r["sleeve"], r["planned_client_order_id"]): r for r in results}
    for o in plan_orders:
        r = by_plan.get((o["sleeve"], o["client_order_id"]))
        o["dry_run"] = False
        if r is None:
            o.update({"event": "not_processed", "skip_reason": "paper executor did not reach this order"}); continue
        o.update({"event": r["event"], "order_id": r.get("order_id"), "status": r.get("status"),
                  "filled_qty": r.get("filled_qty"), "filled_avg_price": r.get("filled_avg_price"),
                  "submitted_at": r.get("submitted_at"), "filled_at": r.get("filled_at"),
                  "sent_client_order_id": r.get("client_order_id")})
        if r.get("sent"): o["sent"] = {k: v for k, v in r["sent"].items()}
        if r["event"] != "submitted": o["skip_reason"] = r.get("reason")
        if r["event"] == "error": o["status"] = "rejected"; o["error"] = r.get("reason")
        o["result"] = {"dry_run": False, "id": r.get("order_id"), "status": o.get("status")}


def summarize(plan_orders):
    """Per-sleeve counts: placed / filled / partially filled / open / rejected / skipped."""
    out = {}
    for o in plan_orders:
        c = out.setdefault(o["sleeve"], {"placed": 0, "filled": 0, "partial": 0, "open": 0, "rejected": 0, "skipped": 0})
        ev, st = o.get("event"), o.get("status")
        if ev in ("skipped", "refused", "not_processed"): c["skipped"] += 1; continue
        c["placed"] += 1
        if ev == "error" or st in ("rejected", "suspended"): c["rejected"] += 1
        elif st == "filled": c["filled"] += 1
        elif num(o.get("filled_qty")) > 0: c["partial"] += 1  # partially filled (possibly then cancelled)
        elif st in ("canceled", "expired", "done_for_day"): c["rejected"] += 1
        else: c["open"] += 1
    return out
