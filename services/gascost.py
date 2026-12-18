"""What the gas of a fill costs its filler, and what that leaves to quote.

A filler pays for every transaction of a fill: on Bittensor (its lock with what goes before it, the reveal, the delivery),
and on the customer's chain (a buyer's signed lock and the claim, or for a sale the approval, its own lock and the claim
for the seller). On Tron the trade pays it a fixed network fee for that (hashlock.network_fee), so nothing is counted there.

What is counted is the gas that fills really used, not the limits that are set aside for them (filler.BT_GAS, EVM_GAS),
which are several times that:
- Bittensor: fills on the testnet, 2026-12-17, each with all its transactions (93 fills, 373 transactions).
- The other chains: whole trades with the real coins on forks of the four mainnets, 2026-12-17. The testnet's fills with
  its simpler coins used 6 to 30% less. Base's charge for L1 data, and Arbitrum's, are under 1% of it now.
- MARGIN_BPS more: what fails or is done twice. On the testnet 0.6% of the gas went into transactions that failed (a reveal or
  a delivery that a keeper had just made), and 0.4% into the filler's own keeper. The rest is for a claim sent again at a
  higher price, and for gas that rises between the quote and the fill.
Ethereum's Glamsterdam upgrade will make new storage dearer: a signed lock and its claim then take about 1,000,000. These
numbers must follow it on the day it comes, or an order on Ethereum is quoted too well.
"""

from __future__ import annotations

import contextlib
import threading
import time

from chain import MIN_GAS_GWEI, is_tron

# Gas used on Bittensor by a fill, by what it locks there (filler.lock_kind), or takes for a sale
BITTENSOR = {
    "tao": 232_000,  # lockTao 129,000 to 141,000, reveal 38,000, deliver 53,000
    "tao_to_gamma": 1_267_000,  # lockTao 170,000, reveal, and a delivery that mints: 1,059,000
    "alpha": 795_000,  # addStakeLimit 104,500, moveStake 113,000, approve 25,000, lockAlpha 363,000, reveal, deliver 127,000 to 156,000
    "alpha_to_gamma": 1_626_000,  # the same without the purchase, and the delivery that mints
    "sale_alpha": 165_000,  # reveal and deliver
    "sale_tao": 91_000,
}
# ... and on the customer's chain. A coin that buyers can sign for (chains.<chain>.signed_tokens): the filler sends the lock.
SIGNED_LOCK, CLAIM = 207_000, 75_000
SALE = 321_000  # approve 55,500, lock 173,000, and the claim for a seller who had none of the coin: 92,000
MARGIN_BPS = 500

# What a Gamma lock holds over the promised Gamma, so that it still mints that if the pool moves before it is there. The buyer
# gets all of it, so it comes off the promise, not out of the filler's spread. (The gateway asks for 15 of it: gamma_cushion_bps.)
RESERVE_BPS = 50

# How far a quote keeps from the gateway's limit under the pool (max_spread_bps). Validators measure that limit when the customer
# locks, not at the quote, and score a fill beyond it 0. Measured on 18 mainnet pools at 48 moments of the three days to
# 2026-12-17 (only three days, so not a promise): the price of an alpha in USD went against a quote by more than 0.5% in 1.3% of the
# cases after 5 minutes, 2.7% after 10 and 26% after 30. With half the room it would be 20% after 10 minutes. With twice the room
# 1.4%, but the smallest order that carries its gas would be half as large again.
ROOM_BPS = 50
# ... and for Gamma, whose buyer gets the reserve too: that is most of the room, and this is only for the price to move in the seconds
# between the gateway's look at the pool and ours. On the subnets that mint Gamma, a fill at this limit would have ended beyond
# the validators' in no case after 10 minutes from TAO, and in 0.5% from alpha; after 30 minutes in 6% and 10%.
GAMMA_ROOM_BPS = 10
LATE_S, ANSWER_S = 1.0, 6.0  # price_wei: a quote must be out within seconds


def on_bittensor(way: str) -> int:
    """The gas a fill is counted to use on Bittensor."""
    return BITTENSOR[way] * (10_000 + MARGIN_BPS) // 10_000


def outside(config: dict, chain: str, kind: str, token: str) -> int:
    """... and on the customer's chain; 0 on Tron."""
    if is_tron(chain):
        return 0
    gas = SALE if kind == "cash_out" else CLAIM + (SIGNED_LOCK if token in config["chains"][chain].get("signed_tokens", ()) else 0)
    return gas * (10_000 + MARGIN_BPS) // 10_000


def price_wei(ev, need: int) -> int:
    """What a transaction on an outside chain pays per gas now: the price it is signed for, as chain.Evm.next_tx picks it from
    all the nodes of the chain (the middle one), since nothing on the chain proves what one node says. At least `need` of them must
    answer; once they have, none is waited for past LATE_S. (Bittensor charges its blocks' base fee, whatever a transaction is
    signed for.)"""
    nodes, said, done = ev.each(), [], threading.Semaphore(0)

    def ask(node) -> None:
        with contextlib.suppress(Exception):  # a failed node is no answer
            said.append(node._price())
        done.release()
    for node in nodes:
        threading.Thread(target=ask, args=(node,), daemon=True).start()
    start = time.monotonic()
    for _ in nodes:
        if not done.acquire(timeout=max(0.0, start + (LATE_S if len(said) >= need else ANSWER_S) - time.monotonic())):
            break
    got = sorted(said)
    if len(got) < need:
        raise RuntimeError(f"{len(got)} of the chain's nodes gave a gas price, {need} must")
    return min(max(got[len(got) // 2], int(MIN_GAS_GWEI.get(ev.chain_id, 0) * 10**9)), ev.max_gas_price())


def _least_part(max_spread_bps: int, gamma: bool) -> int:
    """`least_of` an order worth 10,000^2."""
    return (10_000 - max_spread_bps + GAMMA_ROOM_BPS) * (10_000 + RESERVE_BPS) if gamma else (10_000 - max_spread_bps + ROOM_BPS) * 10_000


def least_of(worth: int, max_spread_bps: int, gamma: bool = False) -> int:
    """The least that we ever lock (or pay for a sale) for an order that is `worth` so much after the escrow's fee: so much as
    keeps the room over the gateway's limit, and for Gamma the reserve on top of it."""
    return -(-worth * _least_part(max_spread_bps, gamma) // 10_000**2)


def offer(worth: int, gas: int, spread_bps: int, least: int) -> int | None:
    """What to lock for an order `worth` so much, all in one unit: less the filler's spread, and less the gas. If that is under
    `least`, `least` itself: the spread gives way, as long as the gas is still paid. None if it isn't (or, with a spread
    under 0, if the filler would give more than it means to)."""
    want = worth * (10_000 - spread_bps) // 10_000 - gas
    if want >= least:
        return want
    return least if worth * (10_000 - min(spread_bps, 0)) // 10_000 - gas >= least else None


def smallest_order(config: dict, chain: str, kind: str, way: str, token: str, bt_usd: float, usd: float, spread_bps: int = 0) -> float:
    """The smallest order, in USD, that still gets a quote: one whose gas fits between the pool's price and the least that is
    offered (least_of). Gas costs `bt_usd` on Bittensor and `usd` on the order's chain, each for one gas. With `spread_bps`: the
    smallest that leaves the filler so much besides."""
    gas = on_bittensor(way) * bt_usd + outside(config, chain, kind, token) * usd
    part = 1 - spread_bps / 10_000 - _least_part(config["max_spread_bps"], way.endswith("_to_gamma")) / 10_000**2
    after_fee = 1 - config["escrow"]["fee_bps"] / 10_000
    network_fee = float((config["chains"][chain].get("network_fee_usd") or {}).get(kind) or 0)
    return gas / part / (after_fee if kind == "pay_in" else 1) + network_fee / after_fee
