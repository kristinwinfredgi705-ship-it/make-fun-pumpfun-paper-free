"""Entrypoint for the pump.fun paper-sprint bot (agent-fun/replay/v2).

Protocol, as the kit's protocol.schema.json defines it: the harness writes
newline-delimited JSON on stdin -- one hello, then batch messages, then a
done -- and the bot answers every batch with exactly one reply line on
stdout echoing the batch seq and carrying its orders (possibly none).
Buy orders name quote_lamports, sell orders name token_amount, both carry
a client_id and max_slippage_bps.  Paper money only: nothing here signs,
sends, or settles anything on a real chain, and there is no network use.

Robustness rules: a malformed line never kills the bot (a dead bot scores
the cash it started with and fails the activity guardrails), unknown
message types are ignored, and every batch still gets its reply so the
harness never waits on us.  Orders are sanitised against the bot-message
schema before they go out -- mint and client_id shape, positive u64
amounts as decimal strings, slippage within 0..10000, no duplicate
client_id or same-mint same-side pair, reply within the 64 KiB line cap --
so a strategy bug degrades to fewer orders, never a protocol violation.
Output is deterministic for a given replay: no clock, no randomness, no
environment reads, and candidate ordering never depends on hash order.
"""

import json
import os
import re
import sys

# The grader runs `python3 -P -s main.py`, which keeps the script directory
# off sys.path, so add it explicitly before importing sibling modules.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from market import Market  # noqa: E402
from strategy import Strategy  # noqa: E402

_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_CLIENT_RE = re.compile(r"^[A-Za-z0-9-][A-Za-z0-9_-]{0,63}$")
_U64_MAX = 2**64 - 1
_MAX_REPLY_BYTES = 65_536


def _amount(value):
    """A positive u64 amount as a decimal string, or None if unusable."""
    if isinstance(value, bool):
        return None
    try:
        amount = int(value)
    except (TypeError, ValueError):
        return None
    if amount <= 0 or amount > _U64_MAX:
        return None
    return str(amount)


def sanitise(orders):
    """Filter orders down to exactly what the bot-message schema allows."""
    clean = []
    seen_ids = set()
    seen_sides = set()
    for order in orders or []:
        if not isinstance(order, dict):
            continue
        side = order.get("side")
        mint = order.get("mint")
        client_id = order.get("client_id")
        if side not in ("buy", "sell"):
            continue
        if not isinstance(mint, str) or not _MINT_RE.match(mint):
            continue
        if not isinstance(client_id, str) or not _CLIENT_RE.match(client_id):
            continue
        if client_id in seen_ids or (mint, side) in seen_sides:
            continue
        try:
            slippage = int(order.get("max_slippage_bps"))
        except (TypeError, ValueError):
            continue
        if isinstance(order.get("max_slippage_bps"), bool):
            continue
        slippage = min(10_000, max(0, slippage))
        if side == "buy":
            amount = _amount(order.get("quote_lamports"))
            if amount is None:
                continue
            clean.append({
                "side": "buy", "client_id": client_id, "mint": mint,
                "quote_lamports": amount, "max_slippage_bps": slippage,
            })
        else:
            amount = _amount(order.get("token_amount"))
            if amount is None:
                continue
            clean.append({
                "side": "sell", "client_id": client_id, "mint": mint,
                "token_amount": amount, "max_slippage_bps": slippage,
            })
        seen_ids.add(client_id)
        seen_sides.add((mint, side))
    return clean


def _reply_line(seq, orders):
    """One reply line within the 64 KiB cap, trimming orders if needed."""
    while True:
        line = json.dumps(
            {"type": "reply", "seq": seq, "orders": orders},
            separators=(",", ":")) + "\n"
        if len(line.encode("utf-8")) <= _MAX_REPLY_BYTES or not orders:
            return line
        orders = orders[:-1]


def run(stdin=None, stdout=None):
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    market = Market()
    strategy = None

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        kind = message.get("type")

        if kind == "hello":
            try:
                strategy = Strategy(message)
                capital = (message.get("capital") or {}).get("lamports")
                market.cash_lamports = max(0, int(capital))
            except (TypeError, ValueError, AttributeError):
                strategy = Strategy({})
            continue

        if kind == "done":
            break

        if kind != "batch":
            continue

        seq = message.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            seq = 0  # harness guarantees a valid seq; never echo garbage
        orders = []
        try:
            fills = market.apply_batch(message)
            if strategy is None:
                # A batch before hello should not happen; build a default
                # strategy rather than dropping the reply on the floor.
                strategy = Strategy({})
            strategy.apply_fills(fills, market)
            strategy.reconcile(market)
            orders = sanitise(strategy.decide(market))
            keep = set(market.positions) | set(strategy.pending)
            market.prune(keep)
        except Exception:
            # Never let one odd batch end the run: reply with no orders and
            # keep trading the rest of the window.
            orders = []
        stdout.write(_reply_line(seq, orders))
        stdout.flush()


if __name__ == "__main__":
    run()
