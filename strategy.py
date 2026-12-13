"""Steady momentum strategy for the pump.fun paper sprint.

Paper money only: orders go to the make.fun replay harness, never to a real
market.  The idea is deliberately plain and cost-aware:

* Enter only coins already moving up with broad buy pressure (several
  distinct buyers, buys dominating recent flow, no single wallet doing most
  of the buying), enough real SOL reserve that a meaningful order fits
  under the harness size cap, a CreateEvent seen for the mint (the harness
  rejects buys on mints outside the universe), and no sign the move is
  already over (deep drawdown from the peak, creator-dominated buying, or
  a vertical blow-off we would be chasing).
* Size each buy as a fraction of the harness cap (1% of real reserve,
  checked against decision-time reserves, so 95% of the cap is safe),
  scaled by signal strength and capped in absolute SOL, per-buy cash share
  and total book exposure, so no single coin can sink the book.  At most
  five positions, as the caps require.  Cash already committed to pending
  buys is not spent twice.
* Exit on a fixed stop, a take-profit, a trailing stop once a trade has
  worked, a momentum-reversal signal, or a time stop.  Curve fees are
  about 1.25% a side (protocol + creator, from the hello fallbacks) plus a
  tx fee per order, so thresholds sit well clear of the roughly 2.5%
  round-trip drag and we do not churn: a cooldown after every exit, a cap
  on entries per coin and a cap on buys per time window keep turnover
  honest.  A sell whose estimated proceeds would exceed the curve's real
  reserve (which the harness rejects outright) is split into slices.
* Guardrail pacing: the run must finish with round trips of at least
  0.01 SOL on at least twenty distinct coins.  If filled distinct buys lag
  the pace a six-hour window needs, small probe entries with relaxed (but
  still sane) filters top the count up; probes exit quickly unless they
  are working.  Probes keep running even when the loss brake has paused
  normal entries, because missing the guardrail ranks below every entry
  that meets it.
* A global drawdown brake halves size after losses and pauses normal
  entries if the book is down materially, protecting the 50% max-drawdown
  guardrail.  Realised PnL is booked net of tx fees, including failed
  orders (a seeded ~2% of orders fail and pay only the tx fee; rejected
  orders pay nothing, which is why buy slippage can stay tight).

Everything is deterministic: candidates are scored, then ordered by score
and mint, and identical replays produce byte-identical order logs.
"""

from market import LAMPORTS_PER_SOL

# -- entry filters ---------------------------------------------------------
MIN_TRADES = 10                 # let a coin prove it trades at all
MIN_BUYERS = 6                  # broad interest, not one wallet painting
MIN_AGE_SLOTS = 60              # fresh curves are mostly bundled launches
MIN_REAL_SOL = 2.5              # reserve needed for a meaningful round trip
MAX_REAL_SOL = 72.0             # near completion (~85 SOL) the curve is done
MIN_MOMENTUM = 0.06             # +7% over the lookback, else no trend
MAX_MOMENTUM = 0.80             # beyond +80% we would be chasing a blow-off
MOMENTUM_TRADES = 12            # samples back for the momentum lookback
MIN_BUY_SHARE = 0.60            # buys must dominate recent SOL flow
FLOW_TRADES = 16
MAX_PEAK_DRAWDOWN = -0.14       # already dumped from its peak: stand aside
MAX_CREATOR_SHARE = 0.45        # creator doing most of the buying: suspect
MAX_BUYER_SHARE = 0.55          # one wallet doing most recent buying: suspect
MAX_VOLATILITY = 0.15           # mean |move| per sample; wilder is a coin flip
STALE_SLOTS = 60                # no trade this recently: nobody is there

# -- probe entries (guardrail pacing only) -----------------------------------
PROBE_MIN_TRADES = 8
PROBE_MIN_BUYERS = 4
PROBE_MIN_REAL_SOL = 2.0
PROBE_MIN_MOMENTUM = 0.015
PROBE_MIN_BUY_SHARE = 0.52
PROBE_MAX_PEAK_DRAWDOWN = -0.20
PROBE_MAX_VOLATILITY = 0.18
PROBE_STAKE_SOL = 0.05          # five times the 0.01 SOL round-trip floor
PROBE_EXIT_SLOTS = 300          # probes that are not working close quickly
PROBE_EXIT_MIN_RETURN = 0.10
# Six hours at ~0.4s slots.  Pace against 26 distinct coins so the 20-coin
# guardrail is met with margin even if a few probes never fill or close.
WINDOW_SLOTS = 54_000
PACE_TARGET_MINTS = 26
PACE_MIN_ELAPSED = 3_000

# -- sizing ------------------------------------------------------------------
BASE_STAKE_SOL = 0.38
MAX_STAKE_SOL = 0.60
MIN_STAKE_SOL = 0.02            # comfortably above the 0.01 SOL guardrail
CAP_FRACTION = 0.95             # cap is checked on decision-time reserves
CASH_FRACTION = 0.20            # never commit more than a fifth of free cash
MAX_EXPOSURE_SOL = 3.2          # total cost of open + pending buys, of 10 SOL

# -- exits ---------------------------------------------------------------------
STOP_LOSS = -0.12
TAKE_PROFIT = 0.35
TRAIL_ARM = 0.15                # trailing stop arms after +15%
TRAIL_GIVEBACK = 0.10           # ...and exits 10% below the best mark
REVERSAL_SELL_SHARE = 0.68      # sellers dominating recent flow
REVERSAL_MIN_RETURN = -0.04     # only bail on reversal if not well in profit
TIME_STOP_SLOTS = 1250          # ~7 minutes at 0.4s slots
TIME_STOP_MIN_RETURN = 0.05     # a trade that has not worked by then is dead
MAX_HOLD_SLOTS = 3000           # absolute cap, frees slots for fresh coins
SELL_RESERVE_FRACTION = 0.92    # slice sells that would drain the real reserve

# -- turnover / risk brakes ------------------------------------------------------
COOLDOWN_SLOTS = 250            # ~2.3 minutes before re-entering the same mint
REJECT_COOLDOWN_SLOTS = 180
SLIPPAGE_COOLDOWN_SLOTS = 60    # price ran away from us; retry sooner
MAX_ENTRIES_PER_MINT = 2
MAX_BUYS_PER_WINDOW = 16        # overtrading guard...
BUY_WINDOW_SLOTS = 2000         # ...per ~13 minutes
PENDING_EXPIRY_SLOTS = 120      # forget an unfilled order after this long
BRAKE_HALVE_SOL = -0.45         # book down this much: halve stakes
BRAKE_STOP_SOL = -1.10          # book down this much: no normal entries
BUY_SLIPPAGE_BPS = 1000         # rejections are free; do not chase fills
SELL_SLIPPAGE_BPS = 2000
URGENT_SELL_SLIPPAGE_BPS = 3500  # stops/reversals: getting out matters more


def _int(value, default):
    """Parse an int / u64 string, keeping a genuine 0 instead of defaulting."""
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _dict(value):
    return value if isinstance(value, dict) else {}


class Position:
    """Our view of one open position, reconciled with harness fills."""

    __slots__ = ("mint", "entry_slot", "entry_price", "peak_return", "probe")

    def __init__(self, mint, entry_slot, entry_price, probe=False):
        self.mint = mint
        self.entry_slot = entry_slot
        self.entry_price = entry_price
        self.peak_return = 0.0
        self.probe = probe


class Strategy:
    """Momentum entries, mechanical exits, pacing probes, loss brakes."""

    def __init__(self, hello):
        hello = _dict(hello)
        caps = _dict(hello.get("caps"))
        # Respect a genuine 0 cap (no orders / no size) instead of treating
        # it as missing; clamp nonsense negatives to 0 as well.
        self.max_positions = max(0, _int(caps.get("max_open_positions"), 5))
        self.max_orders = max(0, _int(caps.get("max_orders_per_batch"), 16))
        self.order_cap_bps = min(
            10_000, max(0, _int(caps.get("max_order_bps_of_real_reserve"), 100)))
        fees = _dict(hello.get("fees"))
        self.tx_fee = max(0, _int(fees.get("base_fee_lamports"), 5000)) + max(
            0, _int(fees.get("priority_fee_lamports"), 100000))
        # Curve fee a side, for net-of-fee marks; fallbacks per the hello.
        self.fee_bps = (
            max(0, _int(fees.get("protocol_bps_fallback"), 95))
            + max(0, _int(fees.get("creator_bps_fallback"), 30))
        )
        self.capital = max(0, _int(_dict(hello.get("capital")).get("lamports"), 0))
        self.positions = {}       # mint -> Position (our entry bookkeeping)
        self.pending = {}         # mint -> (side, decided_slot, lamports, probe)
        self.cooldown_until = {}  # mint -> slot
        self.entries = {}         # mint -> count of buys sent
        self.realised = 0         # lamports, net of tx fees
        self.buy_cost = {}        # mint -> lamports spent on the open trade
        self.distinct_bought = set()  # mints with a filled buy >= guardrail floor
        self.probe_mints = set()
        self.buy_slots = []       # slots of recent buy decisions (turnover cap)
        self.first_slot = None
        self.counter = 0

    # -- fill / account reconciliation --------------------------------------

    def apply_fills(self, fills, market):
        """Book fills: realised PnL net of tx fees, cooldowns, pacing count."""
        for fill in fills or []:
            if not isinstance(fill, dict):
                continue
            mint = fill.get("mint")
            if not mint:
                continue
            side = fill.get("side")
            pending = self.pending.get(mint)
            if pending and pending[0] == side:
                del self.pending[mint]
            tx_fee = max(0, _int(fill.get("tx_fee_lamports"), 0))
            if fill.get("status") == "failed":
                self.realised -= tx_fee  # failed orders pay tx fees only
                if side == "buy":
                    self.cooldown_until[mint] = market.slot + REJECT_COOLDOWN_SLOTS
                continue
            if fill.get("status") != "filled":
                # Rejected orders pay nothing.  A slippage rejection means
                # the price ran; retry sooner than for other refusals.
                if side == "buy":
                    wait = (SLIPPAGE_COOLDOWN_SLOTS
                            if fill.get("reason") == "max_slippage"
                            else REJECT_COOLDOWN_SLOTS)
                    self.cooldown_until[mint] = market.slot + wait
                continue
            quote = max(0, _int(fill.get("quote_lamports"), 0))
            if side == "buy":
                self.buy_cost[mint] = self.buy_cost.get(mint, 0) + quote
                self.realised -= tx_fee
                if quote >= 10_000_000:  # 0.01 SOL guardrail floor
                    self.distinct_bought.add(mint)
            elif side == "sell":
                sold = max(0, _int(fill.get("token_amount"), 0))
                remaining = market.positions.get(mint, {}).get("token_amount", 0)
                cost = self.buy_cost.get(mint, 0)
                if remaining > 0 and sold > 0:
                    # Partial (sliced) sell: remove cost pro-rata by tokens.
                    removed = cost * sold // (sold + remaining)
                    self.buy_cost[mint] = cost - removed
                else:
                    removed = self.buy_cost.pop(mint, 0)
                    self.probe_mints.discard(mint)
                    self.cooldown_until[mint] = market.slot + COOLDOWN_SLOTS
                self.realised += quote - removed - tx_fee

    def reconcile(self, market):
        """Sync our position book with the authoritative account snapshot."""
        if self.first_slot is None:
            self.first_slot = market.slot
        held = set(market.positions)
        for mint in held:
            pending = self.pending.get(mint)
            if pending and pending[0] == "buy":
                del self.pending[mint]  # the position proves the buy filled
        for mint in list(self.positions):
            if mint not in held and mint not in self.pending:
                # Closed by completion, flattening, or a fill we already saw.
                del self.positions[mint]
                self.buy_cost.pop(mint, None)
                self.probe_mints.discard(mint)
                self.cooldown_until.setdefault(
                    mint, market.slot + COOLDOWN_SLOTS
                )
        for mint, pos in market.positions.items():
            if mint not in self.positions:
                tokens = pos["token_amount"]
                entry_price = pos["cost_lamports"] / tokens if tokens else 0.0
                self.positions[mint] = Position(
                    mint, market.slot, entry_price,
                    probe=mint in self.probe_mints)
        # Expire stale pending orders so a lost fill cannot wedge a mint.
        for mint, pending in list(self.pending.items()):
            if market.slot - pending[1] > PENDING_EXPIRY_SLOTS:
                del self.pending[mint]

    # -- scoring --------------------------------------------------------------

    def score(self, coin, slot, probe=False):
        """Return (score, momentum) if the coin passes the entry filters.

        Normal entries need a real trend with broad, dominant buy flow.
        Probe entries (guardrail pacing) relax the trend/flow bars but keep
        the safety bars: seen CreateEvent, real reserve, no peak dump, no
        creator- or single-wallet-dominated buying, sane volatility.
        """
        if coin.complete or not getattr(coin, "seen_create", True):
            return None  # buys on unseen mints are rejected not_in_universe
        if coin.trades < (PROBE_MIN_TRADES if probe else MIN_TRADES):
            return None
        if len(coin.buyers) < (PROBE_MIN_BUYERS if probe else MIN_BUYERS):
            return None
        created = coin.created_slot if coin.created_slot is not None else coin.first_slot
        if slot - created < MIN_AGE_SLOTS:
            return None
        real_sol = coin.real_sol / LAMPORTS_PER_SOL
        min_real = PROBE_MIN_REAL_SOL if probe else MIN_REAL_SOL
        if real_sol < min_real or real_sol > MAX_REAL_SOL:
            return None
        if coin.last_slot < slot - STALE_SLOTS:
            return None  # stale: nobody is trading it right now
        momentum = coin.return_over(MOMENTUM_TRADES)
        min_momentum = PROBE_MIN_MOMENTUM if probe else MIN_MOMENTUM
        if momentum is None or momentum < min_momentum or momentum > MAX_MOMENTUM:
            return None
        short = coin.return_over(4)
        if short is not None and short < -0.05:
            return None  # rolling over right now, whatever the trend says
        max_dd = PROBE_MAX_PEAK_DRAWDOWN if probe else MAX_PEAK_DRAWDOWN
        if coin.drawdown_from_peak() < max_dd:
            return None
        if coin.creator_buy_share() > MAX_CREATOR_SHARE:
            return None
        if coin.max_recent_buyer_share(FLOW_TRADES) > MAX_BUYER_SHARE:
            return None
        volatility = coin.volatility()
        max_vol = PROBE_MAX_VOLATILITY if probe else MAX_VOLATILITY
        if volatility is not None and volatility > max_vol:
            return None
        buy_flow, sell_flow, flow_buyers = coin.recent_flow(FLOW_TRADES)
        total_flow = buy_flow + sell_flow
        if total_flow <= 0 or flow_buyers < 3:
            return None
        buy_share = buy_flow / total_flow
        if buy_share < (PROBE_MIN_BUY_SHARE if probe else MIN_BUY_SHARE):
            return None
        # Prefer strong-but-not-vertical momentum, dominant buy flow, and
        # enough reserve that the order cap lets us take a real position.
        score = (
            min(momentum, 0.45) * 2.0
            + (buy_share - 0.5) * 1.2
            + min(real_sol, 40.0) / 40.0 * 0.35
            + min(len(coin.buyers), 40) / 40.0 * 0.25
        )
        return score, momentum

    def stake_lamports(self, coin, score, cash, brake, probe=False):
        """Buy size: signal-scaled, under the reserve cap and cash share."""
        cap = coin.real_sol * self.order_cap_bps // 10_000
        if probe:
            wanted = int(PROBE_STAKE_SOL * LAMPORTS_PER_SOL)
        else:
            strength = 0.7 + min(score, 1.2) * 0.45
            wanted = int(BASE_STAKE_SOL * strength * LAMPORTS_PER_SOL)
            wanted = min(wanted, int(MAX_STAKE_SOL * LAMPORTS_PER_SOL))
            if brake:
                wanted //= 2
        return min(wanted, int(cap * CAP_FRACTION), int(cash * CASH_FRACTION))

    def _pacing_lagging(self, slot):
        """True when distinct filled buys lag the 20-coin guardrail pace."""
        if self.first_slot is None:
            return False
        elapsed = slot - self.first_slot
        if elapsed < PACE_MIN_ELAPSED:
            return False
        expected = PACE_TARGET_MINTS * min(elapsed, WINDOW_SLOTS) / WINDOW_SLOTS
        in_flight = sum(1 for p in self.pending.values() if p[0] == "buy")
        return len(self.distinct_bought) + in_flight < expected - 1

    # -- exits ------------------------------------------------------------------

    def exit_reason(self, coin, position, account_pos, slot):
        """Mechanical exit check; returns a reason string or None.

        Marks are gross of the sell-side curve fee, so thresholds are set
        knowing roughly another fee_bps comes off the proceeds.
        """
        tokens = account_pos["token_amount"]
        if tokens <= 0:
            return None
        cost = account_pos["cost_lamports"]
        entry_price = cost / tokens if cost > 0 else position.entry_price
        if entry_price <= 0 or coin.last_price <= 0:
            return None
        mark_return = coin.last_price / entry_price - 1.0
        position.peak_return = max(position.peak_return, mark_return)
        held = slot - position.entry_slot
        if coin.complete:
            return None  # the harness closes completed curves itself
        if mark_return <= STOP_LOSS:
            return "stop"
        if mark_return >= TAKE_PROFIT:
            return "take_profit"
        if (
            position.peak_return >= TRAIL_ARM
            and mark_return <= position.peak_return - TRAIL_GIVEBACK
        ):
            return "trailing"
        if position.probe and held >= PROBE_EXIT_SLOTS \
                and mark_return < PROBE_EXIT_MIN_RETURN:
            return "probe_done"
        if held >= MAX_HOLD_SLOTS:
            return "max_hold"
        if held >= TIME_STOP_SLOTS and mark_return < TIME_STOP_MIN_RETURN:
            return "time_stop"
        if mark_return < REVERSAL_MIN_RETURN or held > 250:
            buy_flow, sell_flow, _ = coin.recent_flow(10)
            total = buy_flow + sell_flow
            if total > 0 and sell_flow / total >= REVERSAL_SELL_SHARE:
                if mark_return < 0.10:
                    return "reversal"
        return None

    def _sell_tokens(self, coin, tokens):
        """Slice a sell whose proceeds would exceed the real reserve.

        The harness rejects a sell paying out more than the curve's real
        quote reserves; selling a fraction that fits, then repeating next
        batch, still gets us out of a drained curve.
        """
        if coin.real_sol <= 0 or coin.last_price <= 0:
            return tokens
        est_proceeds = tokens * coin.last_price * (1 - self.fee_bps / 10_000)
        limit = coin.real_sol * SELL_RESERVE_FRACTION
        if est_proceeds <= limit:
            return tokens
        sliced = int(tokens * limit / est_proceeds)
        return max(1, min(tokens, sliced))

    # -- main decision ------------------------------------------------------------

    def decide(self, market):
        """Orders for this batch: exits first, then entries within caps."""
        slot = market.slot
        orders = []
        if self.max_orders <= 0:
            return orders
        # Cash not already committed to pending buys (and their tx fees).
        cash = market.cash_lamports - sum(
            p[2] + self.tx_fee for p in self.pending.values() if p[0] == "buy")

        # 1) Exits first: freeing a slot matters more than a new entry.
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            if mint in self.pending or mint not in market.positions:
                continue
            coin = market.coins.get(mint)
            if coin is None:
                continue
            reason = self.exit_reason(
                coin, self.positions[mint], market.positions[mint], slot
            )
            if reason is None:
                continue
            tokens = self._sell_tokens(
                coin, market.positions[mint]["token_amount"])
            urgent = reason in ("stop", "reversal")
            orders.append({
                "side": "sell",
                "client_id": self._client_id("s"),
                "mint": mint,
                "token_amount": str(tokens),
                "max_slippage_bps": (URGENT_SELL_SLIPPAGE_BPS if urgent
                                     else SELL_SLIPPAGE_BPS),
            })
            self.pending[mint] = ("sell", slot, 0, False)

        # 2) Entries, best score first, within every cap the harness sets.
        book_pnl = self._book_pnl(market)
        brake_stop = book_pnl <= int(BRAKE_STOP_SOL * LAMPORTS_PER_SOL)
        brake = book_pnl <= int(BRAKE_HALVE_SOL * LAMPORTS_PER_SOL)
        probe_mode = self._pacing_lagging(slot)
        if brake_stop and not probe_mode:
            return orders
        committed = len(market.positions) + sum(
            1 for p in self.pending.values() if p[0] == "buy"
        )
        free_slots = self.max_positions - committed
        if free_slots <= 0:
            return orders
        exposure = sum(p["cost_lamports"] for p in market.positions.values()) + sum(
            p[2] for p in self.pending.values() if p[0] == "buy")
        exposure_cap = int(MAX_EXPOSURE_SOL * LAMPORTS_PER_SOL)
        # Overtrading guard: cap buy decisions in a rolling slot window.
        self.buy_slots = [s for s in self.buy_slots if slot - s < BUY_WINDOW_SLOTS]
        buys_left = MAX_BUYS_PER_WINDOW - len(self.buy_slots)
        if buys_left <= 0:
            return orders

        candidates = []
        for mint, coin in market.coins.items():
            if mint in market.positions or mint in self.pending:
                continue
            if self.entries.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
                continue
            if slot < self.cooldown_until.get(mint, 0):
                continue
            scored = self.score(coin, slot, probe=False)
            is_probe = False
            if scored is None and probe_mode and mint not in self.distinct_bought:
                scored = self.score(coin, slot, probe=True)
                is_probe = scored is not None
            if scored is not None:
                # Normal signals always outrank probes; then score, then mint.
                candidates.append((is_probe, -scored[0], mint))
        candidates.sort()

        for is_probe, neg_score, mint in candidates:
            if free_slots <= 0 or len(orders) >= self.max_orders or buys_left <= 0:
                break
            if brake_stop and not is_probe:
                continue  # probes only while the loss brake is fully on
            coin = market.coins[mint]
            stake = self.stake_lamports(coin, -neg_score, cash, brake, is_probe)
            if stake < int(MIN_STAKE_SOL * LAMPORTS_PER_SOL):
                continue
            if cash < stake + self.tx_fee:
                continue
            if exposure + stake > exposure_cap and not is_probe:
                continue
            orders.append({
                "side": "buy",
                "client_id": self._client_id("b"),
                "mint": mint,
                "quote_lamports": str(stake),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending[mint] = ("buy", slot, stake, is_probe)
            if is_probe:
                self.probe_mints.add(mint)
            self.entries[mint] = self.entries.get(mint, 0) + 1
            self.buy_slots.append(slot)
            cash -= stake + self.tx_fee
            exposure += stake
            free_slots -= 1
            buys_left -= 1
        return orders

    def _book_pnl(self, market):
        """Realised PnL plus a net-of-sell-fee mark of open positions."""
        pnl = self.realised
        for mint, pos in market.positions.items():
            coin = market.coins.get(mint)
            if coin is not None and coin.last_price > 0:
                gross = coin.last_price * pos["token_amount"]
                net = gross * (1 - self.fee_bps / 10_000) - self.tx_fee
                pnl += int(net) - pos["cost_lamports"]
        return pnl

    def _client_id(self, prefix):
        self.counter += 1
        return "%s-%d" % (prefix, self.counter)
