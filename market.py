"""Market state tracking for the pump.fun paper-trading replay.

The harness streams hello / batch / done messages (agent-fun/replay/v2).
Each batch carries chain events (CreateEvent, TradeEvent, CompleteEvent),
marks, fills for our earlier orders, and the authoritative account state.
This module folds those messages into per-coin statistics the strategy can
score: price history from the bonding-curve reserves, recent buy/sell flow,
distinct traders, and curve completion.  It never trades and never touches
the network; it is pure deterministic bookkeeping over the replay.
"""

from collections import deque

LAMPORTS_PER_SOL = 1_000_000_000

# How many recent trades per coin we keep for momentum / flow features.
# Pump.fun coins can trade hundreds of times in minutes; a bounded window
# keeps memory flat over a six-hour replay with thousands of mints.
TRADE_WINDOW = 48
PRICE_WINDOW = 64


def _int(value, default=0):
    """Parse a u64 decimal string (or int) defensively, clamped at zero.

    Reserves and amounts are u64 on the wire; a negative or unparsable
    value is corrupt input, and clamping keeps prices and stakes sane
    instead of letting a negative reserve poison every feature.
    """
    if isinstance(value, bool):
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _reserve(event, quote_key, sol_key, default=0):
    """Read a reserve preferring the *_quote_* field, falling back to *_sol_*.

    The protocol carries both twins; the SDK tracks the quote fields, so
    we do the same and only use the sol fields when quote is absent.
    """
    if quote_key in event:
        return _int(event.get(quote_key), default)
    return _int(event.get(sol_key), default)


class Coin:
    """Rolling statistics for one mint seen in the replay."""

    __slots__ = (
        "mint", "creator", "created_slot", "first_slot", "last_slot",
        "complete", "trades", "buys", "sells", "buyers", "sellers",
        "virtual_sol", "virtual_token", "real_sol", "real_token",
        "prices", "recent", "peak_price", "last_price",
        "creator_buy_lamports", "total_buy_lamports",
        "seen_create", "reserves_slot",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.created_slot = None
        self.first_slot = slot
        self.last_slot = slot
        self.complete = False
        self.trades = 0
        self.buys = 0
        self.sells = 0
        self.buyers = set()
        self.sellers = set()
        self.virtual_sol = 0
        self.virtual_token = 0
        self.real_sol = 0
        self.real_token = 0
        # (slot, price) samples, oldest first; price = lamports per token unit.
        self.prices = deque(maxlen=PRICE_WINDOW)
        # (slot, is_buy, sol_lamports, user) for recent-flow features.
        self.recent = deque(maxlen=TRADE_WINDOW)
        self.peak_price = 0.0
        self.last_price = 0.0
        self.creator_buy_lamports = 0
        self.total_buy_lamports = 0
        self.seen_create = False   # buys need a delivered CreateEvent
        self.reserves_slot = -1    # slot the current reserves belong to

    @property
    def price(self):
        if self.virtual_sol > 0 and self.virtual_token > 0:
            return self.virtual_sol / self.virtual_token
        return self.last_price

    def apply_create(self, event, slot):
        self.creator = event.get("creator") or event.get("user")
        self.created_slot = slot
        self.seen_create = True
        self.virtual_sol = _reserve(
            event, "virtual_quote_reserves", "virtual_sol_reserves")
        self.virtual_token = _int(event.get("virtual_token_reserves"))
        self.real_sol = 0  # a fresh curve has taken in no real SOL yet
        self.real_token = _int(event.get("real_token_reserves"))
        self.reserves_slot = slot
        self.last_slot = slot
        self._sample(slot)

    def apply_trade(self, event, slot):
        if slot >= self.reserves_slot:
            # Events arrive in slot order; the guard only stops a stray
            # out-of-order record from regressing the reserves we price on.
            self.virtual_sol = _reserve(
                event, "virtual_quote_reserves", "virtual_sol_reserves",
                self.virtual_sol)
            self.virtual_token = _int(
                event.get("virtual_token_reserves"), self.virtual_token)
            self.real_sol = _reserve(
                event, "real_quote_reserves", "real_sol_reserves",
                self.real_sol)
            self.real_token = _int(
                event.get("real_token_reserves"), self.real_token)
            self.reserves_slot = slot
        if self.creator is None:
            self.creator = event.get("creator")
        sol = _int(event.get("sol_amount"))
        is_buy = bool(event.get("is_buy"))
        user = event.get("user") or ""
        self.trades += 1
        if is_buy:
            self.buys += 1
            if user:
                self.buyers.add(user)
            self.total_buy_lamports += sol
            if user and user == self.creator:
                self.creator_buy_lamports += sol
        else:
            self.sells += 1
            if user:
                self.sellers.add(user)
        self.recent.append((slot, is_buy, sol, user))
        self.last_slot = max(self.last_slot, slot)
        self._sample(slot)

    def apply_complete(self, slot):
        self.complete = True
        self.last_slot = slot

    def apply_mark(self, mark):
        """Marks refresh reserves for coins we hold between their trades.

        A mark older than the reserves we already have is stale (the SDK
        drops those too); applying it would rewind the price.
        """
        slot = _int(mark.get("slot"), self.last_slot)
        if slot < self.reserves_slot:
            return
        self.virtual_sol = _reserve(
            mark, "virtual_quote_reserves", "virtual_sol_reserves",
            self.virtual_sol)
        self.virtual_token = _int(
            mark.get("virtual_token_reserves"), self.virtual_token)
        self.real_sol = _reserve(
            mark, "real_quote_reserves", "real_sol_reserves", self.real_sol)
        self.real_token = _int(mark.get("real_token_reserves"), self.real_token)
        self.reserves_slot = slot
        self._sample(slot)

    def _sample(self, slot):
        price = self.price
        if price > 0:
            self.last_price = price
            if price > self.peak_price:
                self.peak_price = price
            if not self.prices or self.prices[-1][0] != slot:
                self.prices.append((slot, price))
            else:
                self.prices[-1] = (slot, price)

    # -- features ---------------------------------------------------------

    def return_over(self, trades_back):
        """Price return versus the sample `trades_back` samples ago."""
        if len(self.prices) <= trades_back:
            return None
        old = self.prices[-1 - trades_back][1]
        if old <= 0:
            return None
        return self.last_price / old - 1.0

    def return_since_slot(self, slot):
        """Price return versus the last sample at or before `slot`."""
        base = None
        for sample_slot, price in self.prices:
            if sample_slot <= slot:
                base = price
            else:
                break
        if not base:
            return None
        return self.last_price / base - 1.0

    def drawdown_from_peak(self):
        if self.peak_price <= 0:
            return 0.0
        return self.last_price / self.peak_price - 1.0

    def recent_flow(self, count):
        """(buy_lamports, sell_lamports, distinct_buyers) over recent trades."""
        buy = sell = 0
        buyers = set()
        for _slot, is_buy, sol, user in list(self.recent)[-count:]:
            if is_buy:
                buy += sol
                if user:
                    buyers.add(user)
            else:
                sell += sol
        return buy, sell, len(buyers)

    def max_recent_buyer_share(self, count):
        """Largest single wallet's share of recent buy SOL (0 if none).

        Broad flow with one wallet supplying most of it is one actor
        painting the tape, however many dust buyers ride along.
        """
        per_user = {}
        total = 0
        for _slot, is_buy, sol, user in list(self.recent)[-count:]:
            if is_buy and user:
                per_user[user] = per_user.get(user, 0) + sol
                total += sol
        if total <= 0 or not per_user:
            return 0.0
        return max(per_user.values()) / total

    def volatility(self, count=16):
        """Mean absolute per-sample return over the recent price samples."""
        samples = [price for _slot, price in list(self.prices)[-count:]]
        if len(samples) < 4:
            return None
        moves = []
        for prev, cur in zip(samples, samples[1:]):
            if prev > 0:
                moves.append(abs(cur / prev - 1.0))
        if not moves:
            return None
        return sum(moves) / len(moves)

    def creator_buy_share(self):
        if self.total_buy_lamports <= 0:
            return 0.0
        return self.creator_buy_lamports / self.total_buy_lamports


class Market:
    """All coins plus the authoritative account snapshot from the harness."""

    def __init__(self):
        self.coins = {}
        self.cash_lamports = 0
        self.positions = {}  # mint -> {"token_amount": int, "cost_lamports": int}
        self.slot = 0
        self.seq = -1
        # Mints whose CreateEvent we have seen; survives pruning so a
        # reappearing coin is not mistaken for an out-of-universe mint.
        self.seen_create = set()

    def coin(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot)
            coin.seen_create = mint in self.seen_create
            self.coins[mint] = coin
        return coin

    def apply_batch(self, batch):
        """Fold one batch in; empty or malformed pieces are skipped."""
        if not isinstance(batch, dict):
            return []
        self.seq = _int(batch.get("seq"), self.seq)
        self.slot = _int(batch.get("slot"), self.slot)
        for event in batch.get("events") or []:
            if not isinstance(event, dict):
                continue
            mint = event.get("mint")
            if not mint:
                continue
            slot = _int(event.get("slot"), self.slot)
            kind = event.get("event")
            coin = self.coin(mint, slot)
            if kind == "CreateEvent":
                coin.apply_create(event, slot)
                self.seen_create.add(mint)
            elif kind == "TradeEvent":
                coin.apply_trade(event, slot)
            elif kind == "CompleteEvent":
                coin.apply_complete(slot)
        for mark in batch.get("marks") or []:
            if not isinstance(mark, dict):
                continue
            mint = mark.get("mint")
            if mint:
                self.coin(mint, self.slot).apply_mark(mark)
        account = batch.get("account")
        if not isinstance(account, dict):
            account = {}
        if "cash_lamports" in account:
            self.cash_lamports = _int(account.get("cash_lamports"))
        positions = {}
        for pos in account.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            mint = pos.get("mint")
            if mint:
                # Sum duplicates rather than letting a later row hide tokens.
                held = positions.setdefault(
                    mint, {"token_amount": 0, "cost_lamports": 0})
                held["token_amount"] += _int(pos.get("token_amount"))
                held["cost_lamports"] += _int(pos.get("cost_lamports"))
        self.positions = {
            mint: pos for mint, pos in positions.items()
            if pos["token_amount"] > 0
        }
        fills = batch.get("fills")
        return fills if isinstance(fills, list) else []

    def prune(self, keep_mints, max_idle_slots=20000):
        """Drop long-dead coins we neither hold nor watch, bounding memory."""
        if len(self.coins) < 4000:
            return
        stale = [
            mint for mint, coin in self.coins.items()
            if mint not in keep_mints
            and self.slot - coin.last_slot > max_idle_slots
        ]
        for mint in stale:
            del self.coins[mint]
