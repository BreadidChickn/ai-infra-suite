"""Shared order-execution helpers used by BOTH the live executor (live_guard.LiveExecutor) and the paper
executor (paper.PaperExecutor). Stdlib only (unit-tested with a fake broker; no network).

What is shared, so the two paths cannot drift apart:
  * run_sequence(): every sell goes out first -> wait for those sells to fill -> only then buys, which the caller
    sizes from FILLED proceeds (never from unfilled or hoped-for ones).
  * await_fills(): poll the broker for submitted orders until they are all terminal, the deadline passes, or the
    kill switch trips; returns each order's last known state.
It contains no gating: the live gate (live_guard.live_refusals) and the paper gate (paper.paper_refusals) stay
with their own executors."""
import time as _time

TERMINAL = ("filled", "canceled", "expired", "rejected", "done_for_day")


def num(x, d=0.0):
    try: return float(x)
    except (TypeError, ValueError): return d


def await_fills(client, ids, wait_s, sleep=None, mono=None, stop=lambda: False, poll_s=1.0):
    """Poll client.get_order(id) for each id. Returns ({id: last order dict}, {id: terminal status}).
    Stops when every order is terminal, after wait_s seconds, or when stop() is true. Errors on one poll are
    ignored (that order is simply retried until the deadline)."""
    sleep, mono = sleep or _time.sleep, mono or _time.monotonic
    get = getattr(client, "get_order", None)
    if get is None or not ids: return {}, {}
    deadline = mono() + max(0.0, wait_s)
    last, done = {}, {}
    while True:
        for i in ids:
            if i in done: continue
            try: od = get(i) or {}
            except Exception: continue
            last[i] = od
            if od.get("status") in TERMINAL: done[i] = od.get("status")
        if len(done) == len(ids) or mono() >= deadline or stop(): break
        sleep(poll_s)
    return last, done


def run_sequence(orders, send, killed, on_kill, ack_id, after_sells):
    """Sells before buys, buys sized only after the sells' fills are known.
    send(order, ctx)  -> result dict  (ctx is None for sells, the after_sells() context for buys)
    killed()          -> True when the kill switch is on (checked before every order)
    on_kill(order)    -> result dict recorded for an order that was not sent
    ack_id(result)    -> broker order id of a submitted sell, else None
    after_sells(ids)  -> waits for the submitted sells and returns the context for the buys."""
    sells = [o for o in orders if o.get("side") == "sell"]
    rest = [o for o in orders if o.get("side") != "sell"]
    results, ids = [], []
    for o in sells:
        if killed():
            results.append(on_kill(o)); return results
        r = send(o, None); results.append(r)
        i = ack_id(r)
        if i: ids.append(i)
    ctx = after_sells(ids)
    for o in rest:
        if killed():
            results.append(on_kill(o)); break
        results.append(send(o, ctx))
    return results
