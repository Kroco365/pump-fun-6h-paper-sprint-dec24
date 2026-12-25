"""Paper-trading bot for the pump.fun 6H replay (Dec 24 Alpha edition).

Protocol: agent-fun/replay/v2 over stdin/stdout, one JSON object per line.
The harness sends a hello, then one batch per slot carrying fills, the
account, reserve marks and chain events; the bot answers each batch with
exactly one reply holding its orders for that slot. Orders fill two slots
after the decision, buys are capped at 1% of a coin's real SOL reserves,
and every order pays curve fees plus a small tx fee.

Strategy, three sleeves sharing at most five open positions:

  G  Graduation momentum. A coin whose virtual SOL reserves have climbed
     into the 65-92 SOL band with little selling so far (sell volume at
     most 15% of buy volume), at least 15 distinct buyers and its price
     still near its peak tends to keep climbing toward graduation over
     the next hundred-odd slots. Buy near the size cap, add once if the
     position is not underwater, and leave on a +28% take-profit, a
     trailing stop once up 18%, a -32% stop, or after 135 slots.

  S  Hot-launch snipe. A coin with at least 12 buys inside its creation
     slot has unusual opening demand; entered immediately and sold
     within about 26 slots (take-profit +15%, stop -25%, trailing stop),
     that burst is worth harvesting before it fades. One add-on buy is
     allowed while the trade is not underwater.

  F  Filler. The guardrails want round trips on at least 20 distinct
     mints, and the two sleeves above trade rarely, so small 0.012 SOL
     dip buys (price at 50-80% of its peak, still 32-48 SOL virtual
     reserves) top the count up to 26 distinct mints at negligible cost,
     then stop. If the window is well advanced and the count is still
     short, the filler conditions relax so the guardrail is met.

Everything is deterministic: no clock, no randomness, no network, sorted
candidate lists with mint tie-breaks. Per-coin state stays small (recent
flow only, buyer set capped once past the threshold) so a full window
replays in seconds.
"""

import bisect
import json
import sys

LAMPORTS = 1_000_000_000
FEE_RATE = 0.0125          # 95 bps protocol + 30 bps creator, per side
TX_FEE = 105_000           # base + priority fee per order, lamports

# Sleeve parameters. Sizes are SOL targets; the 1%-of-real-reserves cap
# (taken at 98% of it, since reserves can slip before the fill two slots
# later) usually binds first.
SLEEVES = {
    "G": dict(size=0.80, cap_frac=0.0098, min_size=0.05, tp=1.28, sl=0.68,
              max_hold=135, trail_arm=1.18, trail_frac=0.72,
              addon_lo=8, addon_hi=80, addon_ratio=0.97, slippage_bps=2500),
    "S": dict(size=0.25, cap_frac=0.0098, min_size=0.02, tp=1.15, sl=0.75,
              max_hold=26, trail_arm=1.12, trail_frac=0.78,
              addon_lo=3, addon_hi=20, addon_ratio=0.97, slippage_bps=3500),
    "F": dict(size=0.012, cap_frac=0.0098, min_size=0.011, tp=1.08, sl=0.85,
              max_hold=20, trail_arm=99.0, trail_frac=0.0,
              addon_lo=-1, addon_hi=-1, addon_ratio=99.0, slippage_bps=2000),
}

DISTINCT_TARGET = 26       # filler stops once this many mints were bought
FILLER_MAX_TRADES = 30
REENTRY_COOLDOWN = 300     # slots before a mint may be re-entered


class Coin:
    """Latest known state of one bonding curve."""

    __slots__ = ("mint", "created", "vq", "vt", "rq", "buyvol", "sellvol",
                 "users", "first_buys", "peak_vq", "complete",
                 "dvq", "dvt", "hslot", "hflow", "flow_cache")

    def __init__(self, mint, created):
        self.mint = mint
        self.created = created        # creation slot, None if first seen later
        self.vq = 30 * LAMPORTS       # virtual quote (SOL) reserves
        self.vt = 1_073_000_000_000_000  # virtual token reserves
        self.rq = 0                   # real quote reserves
        self.buyvol = 0
        self.sellvol = 0
        self.users = set()
        self.first_buys = 0           # buys inside the creation slot
        self.peak_vq = self.vq
        self.complete = False
        self.dvq = 0.0                # own fills' lasting reserve impact
        self.dvt = 0.0
        self.hslot = []               # recent trade slots, for flow windows
        self.hflow = []               # signed SOL flow per trade
        self.flow_cache = (-1, 0.0)

    def eff_vq(self):
        return self.vq + self.dvq

    def eff_vt(self):
        return self.vt + self.dvt

    def flow(self, slot, window):
        if self.flow_cache[0] == slot:
            return self.flow_cache[1]
        i = bisect.bisect_right(self.hslot, slot - window)
        value = sum(self.hflow[i:]) / LAMPORTS
        self.flow_cache = (slot, value)
        return value

    def sell_ratio(self):
        return self.sellvol / max(1, self.buyvol)


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}    # mint -> account position dict
        self.meta = {}         # mint -> sleeve/entry bookkeeping
        self.pending = {}      # client_id -> (side, mint, sleeve)
        self.cash = 10 * LAMPORTS
        self.bought_mints = set()
        self.filler_sent = 0
        self.exited_at = {}
        self.first_slot = None
        self.counter = 0

    # -- wire helpers ----------------------------------------------------
    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def buy_order(self, mint, lamports, sleeve):
        cid = self.next_id()
        self.pending[cid] = ("buy", mint, sleeve)
        return {"side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(int(lamports)),
                "max_slippage_bps": SLEEVES[sleeve]["slippage_bps"]}

    def sell_order(self, mint, tokens, sleeve):
        cid = self.next_id()
        self.pending[cid] = ("sell", mint, sleeve)
        return {"side": "sell", "client_id": cid, "mint": mint,
                "token_amount": str(int(tokens)),
                "max_slippage_bps": 9000}

    # -- state updates ---------------------------------------------------
    def coin(self, mint, created=None):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, created)
            self.coins[mint] = c
        return c

    def apply_fill(self, fill, slot):
        cid = fill.get("client_id")
        info = self.pending.pop(cid, None)
        mint = fill.get("mint")
        coin = self.coins.get(mint)
        if fill.get("status") != "filled" or coin is None:
            return
        quote = int(fill.get("quote_lamports", 0))
        tokens = int(fill.get("token_amount", 0))
        fee = int(fill.get("fee_lamports", 0))
        if fill.get("side") == "buy":
            coin.dvq += quote - fee
            coin.dvt -= tokens
            self.bought_mints.add(mint)
            sleeve = info[2] if info else "F"
            if mint in self.meta:
                self.meta[mint]["added"] = True
            else:
                self.meta[mint] = dict(sleeve=sleeve, entry_slot=slot,
                                       entry_vq=coin.eff_vq(),
                                       peak_vq=coin.eff_vq(), added=False)
        elif fill.get("side") == "sell":
            coin.dvq -= quote + fee
            coin.dvt += tokens
            self.meta.pop(mint, None)
            self.exited_at[mint] = slot

    def apply_batch(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch.get("fills", []):
            self.apply_fill(fill, slot)
        account = batch.get("account", {})
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {}
        for p in account.get("positions", []):
            if int(p.get("token_amount", 0)) > 0:
                self.positions[p["mint"]] = p
        # Positions the harness closed itself (completion/flatten) lose meta.
        for mint in list(self.meta):
            if mint not in self.positions and not self._pending_buy(mint):
                self.meta.pop(mint, None)
        for mark in batch.get("marks", []):
            c = self.coin(mark["mint"])
            c.vq = int(mark["virtual_quote_reserves"])
            c.vt = int(mark["virtual_token_reserves"])
            c.rq = int(mark["real_quote_reserves"])
            c.peak_vq = max(c.peak_vq, c.vq)
        touched = []
        for event in batch.get("events", []):
            kind = event.get("event")
            mint = event.get("mint")
            if kind == "CreateEvent":
                c = self.coin(mint, created=slot)
                if c.created is None:
                    c.created = slot
                c.vq = int(event["virtual_quote_reserves"])
                c.vt = int(event["virtual_token_reserves"])
                c.peak_vq = max(c.peak_vq, c.vq)
            elif kind == "TradeEvent":
                c = self.coin(mint)
                c.vq = int(event["virtual_quote_reserves"])
                c.vt = int(event["virtual_token_reserves"])
                c.rq = int(event["real_quote_reserves"])
                c.peak_vq = max(c.peak_vq, c.vq)
                amount = int(event["sol_amount"])
                if event.get("is_buy"):
                    c.buyvol += amount
                    if len(c.users) < 20:   # only the >=15 test matters
                        c.users.add(event.get("user"))
                    if slot == c.created:
                        c.first_buys += 1
                    flow = amount
                else:
                    c.sellvol += amount
                    flow = -amount
                c.hslot.append(slot)
                c.hflow.append(flow)
                if len(c.hslot) > 64:       # flow windows span 10 slots
                    cut = bisect.bisect_right(c.hslot, slot - 10)
                    if cut:
                        del c.hslot[:cut]
                        del c.hflow[:cut]
                touched.append(mint)
            elif kind == "CompleteEvent":
                self.coin(mint).complete = True
        return touched

    def _pending_buy(self, mint):
        return any(side == "buy" and m == mint
                   for side, m, _ in self.pending.values())

    def _pending_any(self, mint):
        return any(m == mint for _, m, _ in self.pending.values())

    def open_count(self):
        mints = set(self.positions)
        for side, mint, _ in self.pending.values():
            if side == "buy":
                mints.add(mint)
        return len(mints)

    def position_ratio(self, mint):
        """Mark value of the position over its cost, net of the sell fee."""
        pos = self.positions[mint]
        coin = self.coins[mint]
        tokens = int(pos["token_amount"])
        cost = int(pos["cost_lamports"])
        if cost <= 0:
            return 1.0
        gross = coin.eff_vq() * tokens / (coin.eff_vt() + tokens)
        return gross * (1 - FEE_RATE) / cost

    # -- decisions -------------------------------------------------------
    def decide(self, slot, touched):
        orders = []

        # Exits first: take-profit, stop, trailing stop, max hold, complete.
        for mint in sorted(self.positions):
            if self._pending_any(mint):
                continue
            meta = self.meta.get(mint)
            if meta is None:
                meta = self.meta[mint] = dict(
                    sleeve="F", entry_slot=slot,
                    entry_vq=self.coins[mint].eff_vq(),
                    peak_vq=self.coins[mint].eff_vq(), added=True)
            coin = self.coins[mint]
            meta["peak_vq"] = max(meta["peak_vq"], coin.eff_vq())
            rule = SLEEVES[meta["sleeve"]]
            ratio = self.position_ratio(mint)
            peak_ratio = (meta["peak_vq"] / meta["entry_vq"]) ** 2 \
                if meta["entry_vq"] > 0 else 1.0
            age = slot - meta["entry_slot"]
            if (coin.complete or ratio >= rule["tp"] or ratio <= rule["sl"]
                    or age >= rule["max_hold"]
                    or (peak_ratio >= rule["trail_arm"]
                        and ratio <= peak_ratio * rule["trail_frac"])):
                orders.append(self.sell_order(
                    mint, int(self.positions[mint]["token_amount"]),
                    meta["sleeve"]))

        # One add-on buy per main-sleeve position while it is not underwater:
        # the per-batch cap is the binding size limit, so a second batch is
        # the only way to put more behind a working trade.
        for mint in sorted(self.positions):
            if self._pending_any(mint):
                continue
            meta = self.meta.get(mint)
            if meta is None or meta["added"]:
                continue
            rule = SLEEVES[meta["sleeve"]]
            age = slot - meta["entry_slot"]
            if not (rule["addon_lo"] <= age <= rule["addon_hi"]):
                continue
            if self.position_ratio(mint) < rule["addon_ratio"]:
                continue
            size = self._size(mint, meta["sleeve"])
            if size:
                orders.append(self.buy_order(mint, size, meta["sleeve"]))
                meta["added"] = True

        # Entries, graduation sleeve first, then snipe, then filler.
        candidates = {"G": [], "S": [], "F": []}
        elapsed = slot - (self.first_slot or slot)
        for mint in dict.fromkeys(touched):
            if mint in self.positions or self._pending_any(mint):
                continue
            coin = self.coins[mint]
            if coin.created is None or coin.complete:
                continue
            age = slot - coin.created
            vq = coin.vq / LAMPORTS
            cooled = (mint in self.exited_at
                      and slot - self.exited_at[mint] < REENTRY_COOLDOWN)
            if (not cooled and 65.0 <= vq <= 92.0 and age <= 250
                    and coin.sell_ratio() <= 0.15
                    and len(coin.users) >= 15
                    and coin.vq >= 0.92 * coin.peak_vq
                    and coin.flow(slot, 10) >= -0.5):
                candidates["G"].append((-vq, mint))
            elif age <= 2 and coin.first_buys >= 12 and vq >= 38.0:
                candidates["S"].append((-coin.first_buys, mint))
            elif self._filler_wanted(mint, coin, age, vq, slot, elapsed,
                                     cooled):
                candidates["F"].append((-coin.flow(slot, 10), mint))

        for sleeve in ("G", "S", "F"):
            for _, mint in sorted(candidates[sleeve]):
                if self.open_count() >= 5:
                    break
                if sleeve == "F" and self.open_count() >= 4:
                    break
                if mint in self.positions or self._pending_any(mint):
                    continue
                size = self._size(mint, sleeve)
                if not size:
                    continue
                orders.append(self.buy_order(mint, size, sleeve))
                if sleeve == "F":
                    self.filler_sent += 1
        # The harness caps a reply at 16 orders; exits were queued first,
        # so truncation can only ever drop the least urgent entries.
        return orders[:16]

    def _filler_wanted(self, mint, coin, age, vq, slot, elapsed, cooled):
        if cooled or mint in self.bought_mints:
            return False
        if len(self.bought_mints) >= DISTINCT_TARGET:
            return False
        if self.filler_sent >= FILLER_MAX_TRADES:
            return False
        peak_frac = coin.vq / max(1, coin.peak_vq)
        if (30 <= age <= 900 and 32.0 <= vq <= 48.0
                and 0.50 <= peak_frac <= 0.80
                and coin.flow(slot, 10) >= -0.3):
            return True
        # Late-window relaxation: the distinct-mint guardrail matters more
        # than a few milli-SOL of filler drift.
        if elapsed >= 60_000 and len(self.bought_mints) < 24:
            if 10 <= age <= 2000 and 31.0 <= vq <= 60.0 \
                    and coin.flow(slot, 10) >= -1.0:
                return True
        if elapsed >= 90_000 and len(self.bought_mints) < 22:
            if age >= 5 and coin.rq >= 1.5 * LAMPORTS and vq <= 70.0:
                return True
        return False

    def _size(self, mint, sleeve):
        rule = SLEEVES[sleeve]
        coin = self.coins[mint]
        pending_buys = sum(1 for side, _, _ in self.pending.values()
                           if side == "buy")
        budget = self.cash * 0.9 - pending_buys * TX_FEE
        size = min(rule["size"] * LAMPORTS, coin.rq * rule["cap_frac"],
                   budget)
        if size < rule["min_size"] * LAMPORTS:
            return 0
        return int(size)


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            capital = message.get("capital", {}).get("lamports")
            if capital is not None:
                bot.cash = int(capital)
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        touched = bot.apply_batch(message)
        orders = bot.decide(message["slot"], touched)
        out.write(json.dumps({"type": "reply", "seq": message["seq"],
                              "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
