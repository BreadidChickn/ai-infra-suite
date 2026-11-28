"""Paper order path tests. No network: the broker is a FakePaper; nothing reaches any Alpaca endpoint."""
import io, json, os, tempfile, unittest, datetime as dt
from unittest import mock
import pandas as pd

from aitrader import paper, publisher, live, live_guard as lg, reconcile as rc, paper_cycle

PAPER = "https://paper-api.alpaca.markets"
DAY = dt.date(2026, 11, 30)


def penv(**over):
    e = {"TRADING_MODE": "paper", "DRY_RUN": "false", "ALLOW_ORDERS": "1", "ALPACA_API_KEY_ID": "fake-id",
         "ALPACA_API_SECRET_KEY": "fake-secret", "PAPER_FILL_WAIT_S": "0"}
    e.update(over); return {k: v for k, v in e.items() if v is not None}


def order(sleeve, sym, side, notional=None, qty=None, **kw):
    o = {"sleeve": sleeve, "symbol": sym, "side": side, "type": "market", "time_in_force": "day",
         "client_order_id": f"{sleeve}-{DAY:%Y%m%d}-{sym}-{side}", "est_usd": 0, "why": "test", "alpaca_tradable": True, "fractionable": True}
    if qty is not None: o["qty"] = str(qty)
    if notional is not None: o["notional"] = f"{notional:.2f}"
    o.update(kw); return o


class FakePaper:
    """Alpaca-like paper client. Market orders fill at once at prices[sym] unless fill_mode says otherwise."""
    mode = "paper"
    def __init__(self, base=PAPER, cash=100000.0, positions=None, orders=(), is_open=True, prices=None, fill_mode="fill", reject=()):
        self.base, self.cash, self.is_open = base, cash, is_open
        self.pos = dict(positions or {}); self._orders = list(orders); self.submitted = []; self.dry_calls = []
        self.prices = prices or {"AAPL": 100.0, "MSFT": 200.0, "SPY": 500.0, "SH": 40.0, "NVDA": 150.0}
        self.fill_mode, self.reject, self.asset_over = fill_mode, set(reject), {}
    def clock(self): return {"is_open": self.is_open, "timestamp": "2026-11-30T09:45:00-05:00", "next_open": "2026-12-01T09:30:00-05:00"}
    def account(self): return {"status": "ACTIVE", "cash": str(self.cash), "equity": str(self.cash), "buying_power": str(self.cash * 4)}
    def positions(self):
        return [{"symbol": s, "qty": str(q), "current_price": str(self.prices[s]), "lastday_price": str(self.prices[s]),
                 "market_value": str(q * self.prices[s])} for s, q in self.pos.items() if q > 1e-12]
    def asset(self, sym): return self.asset_over.get(sym, {"tradable": True, "fractionable": True})
    def orders(self, status="all", limit=200, direction="desc", after=None, **kw):
        os_ = sorted(self._orders, key=lambda o: o["submitted_at"])
        if after: os_ = [o for o in os_ if o["submitted_at"] > after]
        return os_[:limit]
    def get_order(self, oid): return next(o for o in self._orders if o["id"] == oid)
    def submit_order(self, o, dry_run=True):
        if dry_run: self.dry_calls.append(o); return {"dry_run": True, **o}
        if o["symbol"] in self.reject: raise RuntimeError("order rejected 403: insufficient buying power")
        if any(x["client_order_id"] == o["client_order_id"] for x in self._orders): raise RuntimeError("order rejected 422: client_order_id must be unique")
        self.submitted.append(dict(o))
        px = self.prices[o["symbol"]]
        q = float(o["qty"]) if "qty" in o else float(o["notional"]) / px
        rec = {"id": f"id{len(self._orders) + 1}", "client_order_id": o["client_order_id"], "symbol": o["symbol"], "side": o["side"],
               "status": "accepted", "filled_qty": "0", "filled_avg_price": None, "submitted_at": f"2026-11-30T14:{31 + len(self._orders) // 60:02d}:{len(self._orders) % 60:02d}.5Z", "filled_at": None}
        if self.fill_mode == "fill":
            rec.update({"status": "filled", "filled_qty": str(q), "filled_avg_price": str(px), "filled_at": rec["submitted_at"]})
            sign = 1 if o["side"] == "buy" else -1
            self.pos[o["symbol"]] = self.pos.get(o["symbol"], 0.0) + sign * q; self.cash -= sign * q * px
        self._orders.append(rec); return dict(rec)


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(); self.dir = self._td.name; self.addCleanup(self._td.cleanup)

    def books(self, **cash_shares):
        b = {s: {"cash": 100.0, "shares": {}} for s in rc.SLEEVES}
        for s, (cash, shares) in cash_shares.items(): b[s] = {"cash": cash, "shares": dict(shares)}
        return b

    def execute(self, orders, client=None, books=None, env=None, prices=None):
        c = client or FakePaper()
        ex = paper.PaperExecutor(c, self.dir, books or self.books(), prices or c.prices, env=env or penv(), capital=100.0,
                                 sleep=lambda s: None, day=DAY)
        return c, ex, ex.execute(orders)


class TestGate(Base):
    def test_refuses_non_paper_endpoints(self):
        for base in ("https://api.alpaca.markets", "https://paper-api.alpaca.markets.evil.example", "http://paper-api.alpaca.markets",
                     "https://evil.example/paper-api.alpaca.markets", ""):
            with self.subTest(base=base):
                c = FakePaper(base=base)
                with self.assertRaises(paper.PaperRefused): self.execute([order("A", "AAPL", "buy", 50)], client=c)
                self.assertEqual(c.submitted, [])

    def test_real_alpaca_client_refuses_lookalike_paper_host(self):
        from aitrader.alpaca import Alpaca
        with self.assertRaises(RuntimeError): Alpaca(base="https://paper-api.alpaca.markets.evil.example", env=penv())
        self.assertEqual(Alpaca(env=penv()).base, PAPER)

    def test_real_client_posts_only_to_paper_endpoint_with_flags(self):
        from aitrader.alpaca import Alpaca
        class S:
            headers, calls = {}, []
            def post(self, url, **kw):
                self.calls.append(url); r = mock.Mock(); r.status_code = 200; r.json.return_value = {"id": "x"}; return r
        s = S(); a = Alpaca(env=penv(), session=s); paper.assert_paper_client(a)
        a.submit_order({"symbol": "AAPL", "side": "buy", "notional": "5.00"}, dry_run=False)
        self.assertEqual(s.calls, [PAPER + "/v2/orders"])
        s2 = S(); s2.calls = []
        Alpaca(env=penv(DRY_RUN="true"), session=s2).submit_order({"symbol": "AAPL"}, dry_run=False)
        self.assertEqual(s2.calls, [])   # DRY_RUN not false -> nothing posted
        with self.assertRaises(lg.LiveRefused): Alpaca.for_mode(env=penv(TRADING_MODE="live"), session=s2)   # live needs its own full gate

    def test_refuses_unless_every_flag_set(self):
        for k, v in {"DRY_RUN": "true", "ALLOW_ORDERS": "0", "TRADING_MODE": "live", "ALPACA_API_KEY_ID": None, "ALPACA_API_SECRET_KEY": None}.items():
            with self.subTest(k=k):
                c = FakePaper()
                with self.assertRaises(paper.PaperRefused): self.execute([order("A", "AAPL", "buy", 50)], client=c, env=penv(**{k: v}))
                self.assertEqual(c.submitted, [])
        self.assertEqual(paper.paper_refusals(penv()), [])
        self.assertEqual(len(paper.paper_refusals({})), 3)  # DRY_RUN, ALLOW_ORDERS, keys (mode defaults to paper)
        self.assertFalse(paper.execute_requested({})); self.assertTrue(paper.execute_requested(penv()))

    def test_market_closed_places_nothing(self):
        c = FakePaper(is_open=False)
        with self.assertRaises(paper.PaperRefused): self.execute([order("A", "AAPL", "buy", 50)], client=c)
        self.assertEqual(c.submitted, [])

    def test_kill_switch(self):
        c = FakePaper()
        with self.assertRaises(paper.PaperRefused): self.execute([order("A", "AAPL", "buy", 50)], client=c, env=penv(TRADING_HALT="1"))
        open(os.path.join(self.dir, "KILL"), "w").close()
        with self.assertRaises(paper.PaperRefused): self.execute([order("A", "AAPL", "buy", 50)], client=c)
        self.assertEqual(c.submitted, [])

    def test_live_gating_untouched(self):
        self.assertEqual(lg.current_mode(penv(), self.dir), "paper")  # paper flags never turn live on
        self.assertTrue(lg.live_refusals(penv(), self.dir))


class TestSequencing(Base):
    def test_sells_before_buys_and_buys_funded_by_filled_proceeds(self):
        c = FakePaper(positions={"AAPL": 0.5})
        books = self.books(A=(0.0, {"AAPL": 0.5}))   # worth $50, no cash
        orders = [order("A", "MSFT", "buy", 50), order("A", "AAPL", "sell", qty=0.5)]
        _, ex, res = self.execute(orders, client=c, books=books)
        self.assertEqual([o["side"] for o in c.submitted], ["sell", "buy"])
        self.assertAlmostEqual(float(c.submitted[1]["notional"]), 50.0)   # funded by the filled $50 sale
        self.assertTrue(all(r["status"] == "filled" and r["order_id"] for r in res))

    def test_unfilled_sell_proceeds_are_not_spent(self):
        c = FakePaper(positions={"AAPL": 0.5}, fill_mode="none")
        books = self.books(A=(0.0, {"AAPL": 0.5}))
        _, _, res = self.execute([order("A", "AAPL", "sell", qty=0.5), order("A", "MSFT", "buy", 50)], client=c, books=books)
        self.assertEqual([o["side"] for o in c.submitted], ["sell"])
        self.assertEqual(res[1]["event"], "refused"); self.assertIn("no-margin", res[1]["reason"])

    def test_orders_tagged_and_ids_recorded(self):
        c, _, res = self.execute([order("B", "AAPL", "buy", 40)])
        self.assertEqual(c.submitted[0]["client_order_id"], "B-20261130-AAPL-buy")
        self.assertEqual(rc.sleeve_of(c.submitted[0]["client_order_id"]), "B")
        self.assertEqual((res[0]["order_id"], res[0]["status"], res[0]["filled_qty"], res[0]["filled_avg_price"]), ("id1", "filled", 0.4, 100.0))
        with open(os.path.join(self.dir, "paper_orders.jsonl")) as fh: raw = fh.read()
        lines = [json.loads(l) for l in raw.splitlines()]
        self.assertTrue(lines and all(l["mode"] == "paper" for l in lines))
        self.assertNotIn("fake-secret", raw)


class TestSizing(Base):
    def test_no_margin_buys_never_exceed_sleeve_cash(self):
        c = FakePaper()  # $100k account, lots of buying power; the sleeve has $30
        books = self.books(A=(30.0, {}))
        orders = [order("A", "AAPL", "buy", 25), order("A", "MSFT", "buy", 25), order("A", "NVDA", "buy", 25)]
        c, _, res = self.execute(orders, client=c, books=books)
        self.assertLessEqual(sum(float(o["notional"]) for o in c.submitted), 30.0 + 1e-9)
        self.assertEqual([r["event"] for r in res], ["submitted", "submitted", "refused"])
        self.assertAlmostEqual(float(c.submitted[1]["notional"]), 5.0); self.assertIn("clipped", res[1]["reason"])

    def test_each_sleeve_sizes_from_its_own_book(self):
        books = self.books(A=(10.0, {}), B=(100.0, {}))
        c, _, res = self.execute([order("A", "AAPL", "buy", 60), order("B", "AAPL", "buy", 60)], books=books)
        spent = {rc.sleeve_of(o["client_order_id"]): float(o["notional"]) for o in c.submitted}
        self.assertEqual(spent, {"A": 10.0, "B": 60.0})

    def test_sleeve_capped_at_capital_even_with_big_cash(self):
        books = self.books(A=(500.0, {"MSFT": 0.4}))  # holds $80, so only $20 of room under $100
        c, _, _ = self.execute([order("A", "AAPL", "buy", 90)], client=FakePaper(positions={"MSFT": 0.4}), books=books)
        self.assertAlmostEqual(float(c.submitted[0]["notional"]), 20.0)

    def test_account_cash_is_extra_ceiling(self):
        c, _, _ = self.execute([order("A", "AAPL", "buy", 50)], client=FakePaper(cash=12.0))
        self.assertAlmostEqual(float(c.submitted[0]["notional"]), 12.0)

    def test_long_only_and_sell_caps(self):
        c = FakePaper(positions={"AAPL": 1.0})   # shared name: A holds 0.4, B holds 0.6
        books = self.books(A=(0.0, {"AAPL": 0.4}), B=(0.0, {"AAPL": 0.6}))
        orders = [order("A", "AAPL", "sell", qty=0.9), order("C", "AAPL", "sell", qty=0.1), order("A", "MSFT", "buy", qty=1),
                  order("EM", "SH", "sell", notional=10)]
        _, _, res = self.execute(orders, client=c, books=books)
        self.assertEqual([r["event"] for r in res[:3]], ["refused", "refused", "refused"])   # > book shares, no shares, buy by qty
        self.assertEqual(c.submitted, [])
        _, _, res = self.execute([order("A", "AAPL", "sell", qty=0.4), order("B", "AAPL", "sell", qty=0.6)], client=c, books=books)
        self.assertEqual([r["status"] for r in res], ["filled", "filled"]); self.assertAlmostEqual(c.pos["AAPL"], 0.0)

    def test_non_fractionable_notional_skipped_with_reason(self):
        c = FakePaper(); c.asset_over["NVDA"] = {"tradable": True, "fractionable": False}
        c.asset_over["MSFT"] = {"tradable": False, "fractionable": False}
        orders = [order("A", "NVDA", "buy", 20, fractionable=False), order("A", "MSFT", "buy", 20, alpaca_tradable=False, fractionable=False)]
        _, _, res = self.execute(orders, client=c)
        self.assertEqual([r["event"] for r in res], ["skipped", "skipped"]); self.assertEqual(c.submitted, [])
        self.assertIn("not fractionable", res[0]["reason"]); self.assertIn("not tradable", res[1]["reason"])

    def test_broker_rejection_is_recorded_not_raised(self):
        c = FakePaper(reject=("AAPL",))
        _, _, res = self.execute([order("A", "AAPL", "buy", 20), order("A", "MSFT", "buy", 20)], client=c)
        self.assertEqual([r["event"] for r in res], ["error", "submitted"]); self.assertEqual(res[0]["status"], "rejected")
        self.assertIn("insufficient", res[0]["reason"])


class TestIdempotence(Base):
    def test_same_order_not_sent_twice_and_cancelled_is_resent(self):
        c = FakePaper(fill_mode="none")
        self.execute([order("A", "AAPL", "buy", 20)], client=c)
        _, _, res = self.execute([order("A", "AAPL", "buy", 20)], client=c)   # still working at broker
        self.assertEqual(len(c.submitted), 1); self.assertEqual(res[0]["event"], "skipped"); self.assertIn("already working", res[0]["reason"])
        c._orders[0]["status"] = "canceled"
        _, _, res = self.execute([order("A", "AAPL", "buy", 20)], client=c)   # cancelled, nothing filled -> resend with suffix
        self.assertEqual(len(c.submitted), 2); self.assertTrue(c.submitted[1]["client_order_id"].endswith("-r2"))
        self.assertEqual(rc.sleeve_of(c.submitted[1]["client_order_id"]), "A")


# ---- run() integration: planner patched, broker faked
def fake_signals():
    idx = ["AAPL", "MSFT"]
    sig = pd.DataFrame({"price": [100.0, 200.0], "news_sent": [0.1, 0.2], "momentum": [0.3, 0.2], "vol": [0.2, 0.2], "trend_ok": [True, True]}, index=idx)
    meta = {"asof": "2026-11-27", "headlines": 0, "news_failures": 0, "signal_source": "test", "market_news_sent": 0.0,
            "snapshot_meta": None, "spy": 500.0, "sh": 40.0, "prices": {"SPY": 500.0, "SH": 40.0}, "ceo_raw": []}
    return sig, pd.Series({"AAPL": "g", "MSFT": "g"}), meta, [], pd.DataFrame(), pd.Series(dtype=float)


def fake_targets(sig, groups, meta, seed, px=None, spy=None):
    out = {s: pd.Series(dtype=float) for s in rc.SLEEVES}
    out["A"] = pd.Series({"AAPL": 0.5, "MSFT": 0.5}); out["D_SPY"] = pd.Series({"SPY": 1.0})
    return out


class RunBase(Base):
    def run_live(self, client, env, dry_run=None):
        """live.run() with the signal/target builders faked, state in a temp dir, today = 2026-11-30, and a clean env."""
        today = dt.date(2026, 11, 30)
        class D(dt.date):
            @classmethod
            def today(cls): return today
        clean = {k: v for k, v in os.environ.items() if k not in ("DRY_RUN", "ALLOW_ORDERS", "TRADING_HALT", "TRADING_MODE")}
        clean.update(env)
        with mock.patch.object(live, "STATE", self.dir), mock.patch.object(live, "REPORTS", self.dir), \
                mock.patch.object(live, "compute_signals", lambda: fake_signals()), mock.patch.object(live, "targets", fake_targets), \
                mock.patch.object(live.dt, "date", D), mock.patch.dict(os.environ, clean, clear=True):
            return live.run(dry_run=dry_run, client=client)


class TestRun(RunBase):
    def test_dry_run_default_unchanged(self):
        c = FakePaper(); snap, f = self.run_live(c, {"ALPACA_API_KEY_ID": "k", "ALPACA_API_SECRET_KEY": "s"})
        self.assertEqual(c.submitted, []); self.assertTrue(snap["dry_run"]); self.assertNotIn("paper", snap)
        self.assertTrue(snap["orders"] and all(o["result"]["dry_run"] is True and "dry_run" not in o for o in snap["orders"]))
        self.assertTrue(c.dry_calls)
        with open(f) as fh: trades = publisher.trades_from_plan(json.load(fh), {"mode": "paper"})
        self.assertTrue(trades and {t["status"] for t in trades} == {"dry_run"})
        self.assertTrue(all("DRY RUN" in t["reason"]["text"] for t in trades))

    def test_flags_set_but_dry_run_param_true_still_dry(self):
        c = FakePaper(); snap, _ = self.run_live(c, penv(), dry_run=True)
        self.assertEqual(c.submitted, []); self.assertTrue(snap["dry_run"])

    def test_paper_run_places_orders_for_all_sleeves_and_records_real_ids(self):
        c = FakePaper(); snap, f = self.run_live(c, penv())
        self.assertFalse(snap["dry_run"]); self.assertTrue(snap["paper"]["executed"])
        self.assertEqual({rc.sleeve_of(o["client_order_id"]) for o in c.submitted}, {"A", "D_SPY"})
        with open(f) as fh: saved = json.load(fh)
        for o in saved["orders"]:
            self.assertIs(o["dry_run"], False); self.assertTrue(o["order_id"].startswith("id")); self.assertEqual(o["status"], "filled")
            self.assertTrue(o["filled_qty"] > 0 and o["filled_avg_price"] > 0)
        self.assertLessEqual(sum(float(o["notional"]) for o in c.submitted if rc.sleeve_of(o["client_order_id"]) == "A"), 100.0 + 1e-9)
        self.assertEqual(snap["paper"]["summary"]["A"]["filled"], 2)
        # the books rebuilt from those fills match the broker
        r = rc.reconcile(c, self.dir, prices={"AAPL": 100.0}, capital=100.0)
        self.assertTrue(r["ok"], r["mismatches"])

    def test_reconcile_mismatch_blocks_all_orders(self):
        prior = {"id": "x1", "client_order_id": "A-20261120-AAPL-buy", "symbol": "AAPL", "side": "buy", "status": "filled",
                 "filled_qty": "1", "filled_avg_price": "100", "submitted_at": "2026-11-20T15:00:00Z", "filled_at": "2026-11-20T15:00:01Z"}
        c = FakePaper(orders=[prior], positions={})   # book says A holds 1 AAPL, broker holds none
        snap, f = self.run_live(c, penv())
        self.assertEqual(c.submitted, []); self.assertTrue(snap["dry_run"])
        self.assertFalse(snap["paper"]["executed"]); self.assertIn("not reconciled", snap["paper"]["refused"][0])
        self.assertFalse(snap["reconcile"]["ok"])
        # and no live halt file is written by a paper mismatch
        self.assertFalse(os.path.exists(os.path.join(self.dir, "LIVE_HALTED.json")))

    def test_market_closed_blocks_orders_in_run(self):
        c = FakePaper(is_open=False); snap, _ = self.run_live(c, penv())
        self.assertEqual(c.submitted, []); self.assertFalse(snap["paper"]["executed"]); self.assertIn("market closed", snap["paper"]["refused"][0])

    def test_second_run_same_day_does_not_duplicate(self):
        c = FakePaper(); self.run_live(c, penv()); n = len(c.submitted)
        snap, _ = self.run_live(c, penv())
        self.assertEqual(len(c.submitted), n)


class TestPublisher(Base):
    def plan(self, **o):
        base = {"sleeve": "A", "symbol": "AAPL", "side": "buy", "client_order_id": "A-20261130-AAPL-buy", "notional": "50.00", "why": "w", "dry_run": False, "event": "submitted"}
        base.update(o)
        return {"meta": {"asof": "2026-11-27", "prices": {"AAPL": 100.0}}, "signals": {"AAPL": {"price": 100.0}}, "orders": [base]}

    def test_status_mapping_matches_contract_enum(self):
        enum = {"filled", "partially_filled", "submitted", "canceled", "rejected", "dry_run"}
        want = {"filled": "filled", "partially_filled": "partially_filled", "accepted": "submitted", "new": "submitted", "pending_new": "submitted",
                "rejected": "rejected", "canceled": "canceled", "expired": "canceled", "suspended": "rejected"}
        for st, exp in want.items():
            with self.subTest(st=st):
                fq = 0.2 if st == "partially_filled" else 0.0
                t = publisher.trades_from_plan(self.plan(status=st, order_id="oid1", filled_qty=fq, filled_avg_price=100.0 if fq else None))[0]
                self.assertEqual(t["status"], exp); self.assertIn(t["status"], enum)
        self.assertEqual(publisher.trade_status("canceled", 0.1), "partially_filled")

    def test_filled_trade_carries_real_order_id_and_fills(self):
        t = publisher.trades_from_plan(self.plan(status="filled", order_id="abc-123", filled_qty=0.5, filled_avg_price=101.25,
                                                 filled_at="2026-11-30T14:31:02Z", sent_client_order_id="A-20261130-AAPL-buy"))[0]
        self.assertEqual((t["order_id"], t["id"], t["status"], t["qty"], t["price"], t["ts"]),
                         ("abc-123", "A-20261130-AAPL-buy", "filled", 0.5, 101.25, "2026-11-30T14:31:02Z"))
        self.assertAlmostEqual(t["notional"], 50.62, places=2)
        self.assertIn("abc-123", t["reason"]["text"]); self.assertNotIn("DRY RUN", t["reason"]["text"])

    def test_broker_error_is_rejected_and_skipped_orders_not_published(self):
        t = publisher.trades_from_plan(self.plan(event="error", status="rejected", skip_reason="boom"))
        self.assertEqual(t[0]["status"], "rejected"); self.assertIn("boom", t[0]["reason"]["text"])
        self.assertEqual(publisher.trades_from_plan(self.plan(event="skipped", skip_reason="not fractionable")), [])


class TestCycle(Base):
    def test_report_is_read_only_and_never_posts(self):
        c = FakePaper(); self.execute([order("A", "AAPL", "buy", 40), order("D_SPY", "SPY", "buy", 100)], client=c)
        out = []
        with mock.patch.object(live, "STATE", self.dir), mock.patch.object(paper_cycle, "STATE", self.dir), mock.patch("requests.post") as post:
            rep = paper_cycle.report(day="20261130", client=c, out=out.append)
        post.assert_not_called(); self.assertEqual(len(c.submitted), 2)
        self.assertTrue(rep["reconcile"]["ok"]); self.assertEqual(rep["sleeves"]["D_SPY"]["return_pct"], 0.0)
        self.assertEqual(rep["sleeves"]["A"]["positions"][0]["ticker"], "AAPL"); self.assertEqual(len(rep["fills_on_date"]), 2)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "sleeves.json")))
        self.assertNotIn("fake-secret", "\n".join(out))

    def test_cycle_exits_cleanly_when_market_closed_and_when_not_configured(self):
        c = FakePaper(is_open=False); out = []
        with mock.patch.dict(os.environ, penv(), clear=False), mock.patch.object(paper_cycle, "STATE", self.dir):
            self.assertEqual(paper_cycle.cycle(client=c, out=out.append), 0)
        self.assertIn("market closed", out[0]); self.assertEqual(c.submitted, [])
        out = []
        with mock.patch.dict(os.environ, penv(DRY_RUN="true"), clear=False), mock.patch.object(paper_cycle, "STATE", self.dir):
            self.assertEqual(paper_cycle.cycle(client=FakePaper(), out=out.append), 2)
        self.assertIn("DRY_RUN is not false", out[0])


if __name__ == "__main__":
    unittest.main()
