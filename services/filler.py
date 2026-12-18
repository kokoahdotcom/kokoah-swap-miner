"""Filler bot for hash-lock settlement: quotes every open order and fills the ones it wins with
its own money, on any subnet. One EVM key, the same address on both chains; nobody else's key
is involved and no attester exists.

Each quote carries the hash of a new secret of its own (`filler_hash`); the trade's locks are made
under the hash of that secret and the customer's (hashlock.py).

pay_in   quote what it will lock on Bittensor for the buyer's coin (USDC, USDT, DAI, ETH, ... at its
         USD price, minus the fee and its spread):
           gamma  TAO minted into the buyer's Gamma, or, if it holds alpha on the subnet (bought in
                  cash-outs), that alpha burned into the buyer's Gamma (no pool trade)
           alpha  alpha staked on the buyer's hotkey (from what it holds, or staked just before)
           tao    TAO
         once it wins, it sends the buyer's signed authorization (paying the gas) or waits for the
         buyer's own lock; once that lock is final and right, it locks on Bittensor for longer;
         when the buyer hands over its secret, it claims the coin with both secrets, and reveals
         and delivers its own lock for the buyer (as anyone could).
cash_out quote what the pool would pay for the alpha (or the TAO's USD value), in the coin the seller
         wants, minus its spread; once the seller's alpha or TAO is locked for its coldkey (final
         and right), it locks the coin for longer; when the seller hands over its secret, it takes
         the alpha or TAO with both secrets, and claims its own lock for the seller (as anyone
         could). It keeps the alpha to fill later Gamma pay-ins.
Either way, if the other side stops, its own lock comes back after its deadline (it refunds). It
checks the customer's lock is in a final block, and that the coin is not paused and no party is
blacklisted. No bonds; the gateway's strikes and its miner UID stand behind its promises.

On Tron (USDT only) the same key is its Tron account (the T… form of the same 20 bytes): it pays the
energy of its transactions there in TRX, and each trade pays it the chain's network fee for that
(hashlock.network_fee: a pay-in is priced net of it, a sale's payout is the value less it). It quotes a
Tron order only while it holds the chain's `fill_trx` for that kind of trade, and says once when not.

It never promises more than it holds (stock.py): a quote sets aside what its fill would need, gas included,
on top of what its other open quotes and won orders need, also after a restart, and an order it has not
enough left for gets no quote.

A filler is a miner of our subnet: its EVM key's mapped account is the coldkey of a UID there
(identity.py), and validators weight that UID by its fills. Without one it does not quote, since the gateway would
refuse it. It never registers one itself.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import threading
import time
import traceback

import chainids
import gascost
import hashlock as H
import identity
import netguard
import prices
import subnets
from common import CONFIG, RAO, STATE_DIR, USDC, Secrets, b32, gateway_url, http, hx, log, post_signed, single_instance
from keeper import DEFAULTS as KEEPER_DEFAULTS
from keeper import Keeper, caps, settings_of
from stock import Stock

from chain import GAMMA, GasCapped, agreed, ask, is_tron, quorum, tron_b58
from swap import (ALPHA, BT, OUTSIDE, STAKING, WEI_PER_RAO, eth_call, evm_key, mapped_account, sim_mint_gamma,
                  sim_mint_gamma_with_stake, sim_sell_alpha, stake_of)

FEE_BPS = CONFIG["escrow"]["fee_bps"]
CUSHION_BPS = gascost.RESERVE_BPS  # extra TAO or alpha locked so the promised minimum holds if the price moves
LEAST_CUSHION_BPS = int(CONFIG.get("gateway", {}).get("gamma_cushion_bps", 15))  # the gateway's, at its check of our lock
MIN_STAKE_RAO = 2_100_000  # the chain refuses a stake under 0.002 TAO (AmountTooLow); with room for its fee

ap = argparse.ArgumentParser()
ap.add_argument("--name", required=True)
ap.add_argument("--spread-bps", type=int, required=True,
                help="on Gamma buys, what is left to you against the pool after the fee: the gas of the fill, and what a "
                     "Gamma lock holds over the promise, come off the quote besides. Below 0 the buyer gets more than the "
                     "pool gives; at most max_spread_bps (200: 2%%). No quote goes near the gateway's limit, 2%% under the "
                     "pool, so there is 1.5%% for your spread and the gas together (1.4%% on Gamma), and the gas comes first. "
                     "Any price within it scores the same; the best quote wins the order")
ap.add_argument("--liquid-spread-bps", type=int,
                help="on alpha and TAO buys and on sales, the same way (default: --spread-bps)")
ap.add_argument("--min-order-usd", type=float, default=0, help="quote no order worth less (default: every one that carries its gas)")
ap.add_argument("--no-inventory", action="store_true", help="always deliver Gamma from TAO")
opt = ap.parse_args()
NAME, SPREAD = opt.name, opt.spread_bps
LIQUID_SPREAD = SPREAD if opt.liquid_spread_bps is None else opt.liquid_spread_bps
if max(SPREAD, LIQUID_SPREAD) > CONFIG["max_spread_bps"]:
    ap.error(f"a spread may be at most max_spread_bps ({CONFIG['max_spread_bps']}): the gateway takes no "
             "worse quote, and validators score none")
if min(SPREAD, LIQUID_SPREAD) < -1_000:
    ap.error(f"a spread of {min(SPREAD, LIQUID_SPREAD)} gives away {-min(SPREAD, LIQUID_SPREAD) / 100:g}% of every trade, and the "
             "gateway takes no quote more than 10% above the pool: at least -1000")

netguard.check(CONFIG, [], service=True)  # which chains it may sign on
key = evm_key(NAME)
dep = H.deployment()
mirror = mapped_account(key.address)  # this key's coldkey on the Bittensor chain
UID: int | None = None  # its miner UID on our subnet (the gateway checks it), once a node has said it (watch_uid)
UID_CHECK_S, UID_OLD_S = 60, 1_800  # read so often; when no node has answered for UID_OLD_S, it quotes no more
QUOTE_WINDOW_S = float(CONFIG.get("gateway", {}).get("quote_window_s", 15))  # the gateway's
SLOW_QUOTE_S = QUOTE_WINDOW_S / 3
AWARD_S = QUOTE_WINDOW_S + 75  # an award later than this after our quote is refused: the gateway awards at most a minute
# after its window. A quote that could be taken up at any time would be, once the price has moved against it.
send_lock = {name: threading.Lock() for name in ("bt", *OUTSIDE)}
# One approve and its lock at a time for each coin: a second fill's approve in between would replace the first's
# allowance, and USDT refuses to approve over one that is not zero.
coin_lock = {(c, t): threading.Lock() for c in OUTSIDE for t in CONFIG["chains"][c]["tokens"]}
# The same for a subnet's alpha: topping it up, moving it to the pool hotkey, approving and locking it.
alpha_lock: dict[int, threading.Lock] = collections.defaultdict(threading.Lock)
# By subnet, our orders whose Gamma is being locked or not delivered yet, and those about to buy alpha. A purchase raises
# the pool's price, and a Gamma lock has room for 0.35 % only (CUSHION_BPS less the gateway's gamma_cushion_bps): so
# they wait for each other (pool_turn), for at most POOL_WAIT_S and half of the time they have left to lock.
minting: dict[int, set[str]] = collections.defaultdict(set)
buying: dict[int, set[str]] = collections.defaultdict(set)
pool_turns = threading.Condition()
POOL_WAIT_S = 180
# Why a lock on a chain could not be shown to be final now (H.finality_trouble), by chain, as watch_finality has it. No order
# with a lock there is quoted: if it is the customer's, the fill would stop before our lock, which is a strike; if it is ours,
# the customer would keep its secret, and our funds would be held until our lock's deadline.
unshown: dict[str, str] = {c: "its nodes have not been looked at yet" for c in ("bittensor", *OUTSIDE)}
stuck: dict[str, tuple[bytes, float]] = {}  # chain -> a lock there that a fill could not show to be final, and when
SHOWN_CHECK_S, STUCK_S = 60, 7_200  # looked at so often; a lock that stays unshown counts for STUCK_S
quoted: set[str] = set()
unquoted: set[str] = set()  # open orders seen while it could quote none like it, each said once
handled: set[str] = set()
inventory: dict[int, set[bytes]] = {}  # netuid -> hotkeys it may hold alpha on
SECRETS_FILE = STATE_DIR / f"{NAME}-secrets.json"  # its secrets by hash, kept through a restart
SECRETS = Secrets(SECRETS_FILE)  # each dropped two days after its quote, when no lock can need it
DONE = ("settled", "unfilled", "expired", "no_counter_lock", "bad_lock", "bad_counter_lock", "refunded", "cancelled",
        "filled")


def new_hash() -> str:
    """The hash of a new secret of its own, for one quote; the secret is saved first."""
    s, h = H.new_secret()
    SECRETS.add(hx(h), hx(s))
    return hx(h)


def my_secret(h: str) -> bytes:
    s = SECRETS.get(h)
    if not s:
        raise RuntimeError(f"no secret of ours for {h[:12]}")
    return b32(s)


def usdc_to_rao(usdc: int) -> int:
    """At the chain's TAO/USD price, the one Gamma is minted at (prices.py)."""
    return usdc * RAO * RAO // (USDC * prices.tao_usd())


def rao_to_usdc(rao: int) -> int:
    return rao * prices.tao_usd() * USDC // (RAO * RAO)


def bt_tx(to: str, sig: str, args: tuple, value_wei: int = 0, **kw) -> dict:
    with send_lock["bt"]:
        rc = BT.tx(key, to, sig, args, value_wei=value_wei, **kw)
    if not rc["status_ok"]:
        raise RuntimeError(f"{sig.split('(')[0]} failed on Bittensor: {rc['transactionHash']}")
    return rc


def base_tx(chain: str, to: str, sig: str, args: tuple, value_wei: int = 0) -> dict:
    """A transaction on an outside chain (Base, Arbitrum, BSC, ...), from the same key as on Bittensor."""
    with send_lock[chain]:
        rc = OUTSIDE[chain].tx(key, to, sig, args, value_wei=value_wei)
    if not rc["status_ok"]:
        raise RuntimeError(f"{sig.split('(')[0]} failed on {chain}: {rc['transactionHash']}")
    return rc


def try_tx(chain: str, to: str, sig: str, args: tuple, **kw) -> dict | None:
    """Sends a call anyone may make (claim, reveal, deliver, refund, lockWithAuthorization) if it would
    succeed now, else None: our own keeper, or anyone's, may have made it first. Checked and sent
    under the chain's send lock, which our keeper takes too."""
    return H.try_send(key, chain, to, sig, args, send_lock["bt" if chain == "bittensor" else chain], **kw)


def held(netuid: int, hotkey: bytes) -> int:
    return stake_of(hotkey, mirror, netuid)


# ---------- what it holds and has promised (stock.py) ----------

TAO = "bittensor TAO"  # in rao
# The gas limits of one trade's transactions together, as the real ones were sent: on Bittensor by what it locks there,
# or for a sale; on an EVM chain by the kind of trade. Tron has its own measure, the chain's `fill_trx`.
BT_GAS = {"tao": 400_000, "tao_to_gamma": 2_000_000, "alpha": 1_500_000, "alpha_to_gamma": 3_000_000, "sale": 400_000}
# An EVM chain's are for Glamsterdam's prices (EIP-8037, on Ethereum's Sepolia since October 2026; mainnet later): up to
# 1,661,000 for a buyer's signed lock and our claim, 1,882,000 for approve, lock and claim. Today's take a quarter of it.
EVM_GAS = {"pay_in": 2_000_000, "cash_out": 2_000_000}
GAS_PRICE_S = 30
_gas_price: dict[str, tuple[float, int]] = {}


def alpha_key(netuid: int, hotkey: bytes) -> str:
    return f"alpha {netuid} {hx(hotkey)}"


def holds(what: str) -> int:
    """What this key holds now of a stock key, in base units."""
    if what == TAO:
        return BT.balance_wei(key.address) // WEI_PER_RAO
    kind, a, *rest = what.split()
    return held(int(a), b32(rest[0])) or 0 if kind == "alpha" else H.balance(dep, a, key.address, kind)


stock = Stock(STATE_DIR / f"{NAME}-stock.json", holds)


def gas_price(chain: str) -> int:
    """What a transaction there is signed for per gas (chain.Evm.send): the node wants the balance for it."""
    t, p = _gas_price.get(chain, (0.0, 0))
    if not 0 <= time.time() - t < GAS_PRICE_S:
        ev = H.evm(chain)
        p = 2 * int(ev.rpc_result("eth_gasPrice", []), 16) if chain == "bittensor" else \
            2 * int(ev.rpc_result("eth_getBlockByNumber", ["latest", False]).get("baseFeePerGas", "0x0"), 16) + ev.tip_wei()
        _gas_price[chain] = (time.time(), p)
    return p


def gas_of(o: dict, way: str) -> dict[str, int]:
    """The gas of a trade's transactions, by stock key. `way`: BT_GAS's."""
    chain, cfg = o["chain"], CONFIG["chains"][o["chain"]]
    coin = int((cfg.get("fill_trx") or {}).get(o["kind"], 0) * 10**6) if is_tron(chain) else \
        EVM_GAS[o["kind"]] * gas_price(chain)
    return {TAO: BT_GAS[way] * gas_price("bittensor") // WEI_PER_RAO + 1, f"{chain} {cfg['native']}": coin}


def stake_cost(rao: int) -> int:
    """The TAO to stake for alpha the pool sells for `rao`: a little more, for the price to move."""
    return max(rao * (10_000 + 4 * CUSHION_BPS) // 10_000 + 1_000, MIN_STAKE_RAO)


ADD_STAKE = "addStakeLimit(bytes32,uint256,uint256,bool,uint256)"  # hotkey, rao, the most rao an alpha, part of it?, netuid
DEAR_WAIT_S, DEAR_LOOK_S = 300, 12  # a pool that asks more than the quote allows is looked at again for this long, so often


def most_for(most: int, part: int, whole: int) -> int:
    """The most rao a fill may stake for `part` of the `whole` alpha it needs, when `most` is the most for all of it."""
    return max(most * part // whole + 1, MIN_STAKE_RAO)


def dearest(most: int, alpha: int, spot: int) -> int:
    """The highest price (rao an alpha) that the pool may have after our purchase of `alpha` for at most `most` rao, by its
    price `spot` when we quoted, which two nodes gave: a purchase ends as far above its average price as it began under it."""
    paid = most * RAO // alpha
    return paid * paid // spot + 1


def enough(sim, out: int, bps: int) -> bool:
    """Whether what a lock would mint (sim_mint_gamma) is the promised `out` with `bps` to spare."""
    return bool(sim) and sim[2] * 10_000 >= out * (10_000 + bps)


def to_mint(sim_of, first: int, up_to: int, out: int, look_s: float, what: str) -> int:
    """How much to lock so that it mints the promised Gamma `out` with a cushion, by `sim_of`: from `first` (what we committed
    to) up to `up_to` (all that the buyer pays). Looked at again for `look_s` while that is too little, then RuntimeError."""
    end = time.time() + look_s
    while True:
        n = first
        while not enough(sim := sim_of(n), out, CUSHION_BPS) and n < up_to:
            n = min(up_to, n * (10_000 + CUSHION_BPS) // 10_000 + 1)
        if enough(sim, out, LEAST_CUSHION_BPS):
            return n
        if time.time() + DEAR_LOOK_S >= end:
            raise RuntimeError(f"not locking for {what}: the pool moved, and the promised Gamma would take more than the buyer pays")
        log(NAME, f"{what}: the pool moved, and the promised Gamma would take more than the buyer pays; looking again")
        time.sleep(DEAR_LOOK_S)


def purchase(netuid: int, alpha: int, most: int, top: int) -> tuple[int, int] | None:
    """(The TAO to stake for at least `alpha`, the highest price it may be bought at), for at most `most` rao; None if the
    pool asks more now. The price is the pool's after our own purchase, in rao an alpha, and as much higher as what we get
    over `alpha` allows: if anyone moves the pool further before ours, the chain refuses the whole stake. And never over
    `top` (dearest), since all of this is one node's word."""
    for rao in (min(most, stake_cost(eth_call(ALPHA, "simSwapAlphaForTao(uint16,uint64)", (netuid, alpha), ("uint256",)))), most):
        got = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (netuid, rao), ("uint256",))
        if got * 999 >= alpha * 1_000:  # else the limit below is under where our own purchase takes the price
            spot = max(1, eth_call(ALPHA, "getAlphaPrice(uint16)", (netuid,), ("uint256",)) // RAO)
            paid = max(spot, rao * RAO // got)  # on average; the pool's price ends as far above it as it began under it
            return rao, min(top, paid * paid * got // (spot * alpha) * 999 // 1000 + 1)
    return None


# Anyone can move a small pool for a few blocks around orders of its own, and have us pay for its alpha at that moment's
# price, or give ours away at it. So a price counts only as it was for a while: 5, 20 and 45 minutes ago (the main node keeps
# about 50), and near the chain's moving price, which follows the pool's with a half-life of about 8 hours. A local chain has
# no such past, and a test network's moving price may be far from its pool's for ever.
PRICE_BLOCKS, MOVING_BPS, POOL_BPS = (25, 100, 225), 500, 200
SPOT, MOVING = "getAlphaPrice(uint16)", "getMovingAlphaPrice(uint16)"


def price_reads(netuid: int, head: int) -> list[tuple]:
    """What `lately` compares an alpha's pool price with, as BT.call takes it; `head`: the newest block."""
    local = BT.chain_id in (None, chainids.BITTENSOR["local"])
    return [(SPOT, None), *([(MOVING, None)] if BT.chain_id == chainids.BITTENSOR["mainnet"] else []),
            *((SPOT, head - b) for b in PRICE_BLOCKS if head > b and not local)]


def price_asks(netuid: int, head: int) -> list:
    """What `lately` reads: numbers that two nodes must give alike too, the past ones among them (pool_numbers)."""
    return [ask(ALPHA, sig, (netuid,), block) for sig, block in price_reads(netuid, head)]


def lately(netuid: int) -> tuple[int, int, int]:
    """(now, low, high): an alpha's pool price now, and the lowest and the highest it was lately, the moving price give or take
    MOVING_BPS among them."""
    got = [(sig, BT.call(ALPHA, sig, (netuid,), ("uint256",), block=block)) for sig, block in price_reads(netuid, BT.block_number())]
    if not got[0][1]:
        raise ValueError(f"the pool of subnet {netuid} has no price")
    was = [p for sig, p in got if sig == SPOT and p]  # none where the subnet is younger
    moving = [p or 0 for sig, p in got if sig == MOVING]
    return was[0], min(*was, was[0], *(p * (10_000 + MOVING_BPS) // 10_000 for p in moving)), \
        max(*was, was[0], *(p * (10_000 - MOVING_BPS) // 10_000 for p in moving))


def alpha_worth(netuid: int, rao: int) -> int:
    """Alpha worth `rao` of TAO at the pool's spot price."""
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (netuid,), ("uint256",)) // RAO
    return rao * RAO // spot


# ---------- quotes ----------

WATCH_OLD_S, WATCH_S = 600, 120  # a quote takes the subnets that may be dissolved (subnets.prune_watch) as they were
# read in the background, every WATCH_S, at most so long ago: near the chain's subnet limit that is 500 reads. A fill
# reads them again before it locks.
MOST_HOTKEYS = 12


def reads_of(o: dict) -> tuple[list, list]:
    """What a quote for an order reads of one node: of Bittensor, and of the order's chain. Each is asked for in one request
    (chain.Evm.ahead): one after the other, a node that takes a request a second would not answer them all before the
    gateway's quote window ends. Its prices are not among them: two nodes must give those (numbers)."""
    netuid, chain, pay_in = o["netuid"], o["chain"], o["kind"] == "pay_in"
    bt = [("chain_getHeader", []), ("eth_getBalance", [key.address, "latest"])]
    hotkeys = [] if not pay_in or o["want"] == "tao" else [b32(o["hotkey"])] if o["want"] == "alpha" else \
        [] if opt.no_inventory else list(inventory.get(netuid, ()))[:MOST_HOTKEYS]
    if hotkeys or not pay_in and o.get("asset") != "tao":
        bt += subnets.risk_asks(netuid)
    bt += [ask(STAKING, "getStake(bytes32,bytes32,uint256)", (hk, mirror, netuid)) for hk in hotkeys]
    out = [("eth_getBlockByNumber", ["latest", False]), ("eth_getBalance", [key.address, "latest"])]
    if not is_tron(chain):
        out.append(("eth_maxPriorityFeePerGas", []))
    token = dep["chains"][chain]["tokens"].get(o["token"], H.NATIVE)
    if token != H.NATIVE:
        customer = o.get("buyer") if pay_in else o.get("payout")
        out += [ask(token, "paused()"), *(ask(token, f"{f}(address)", (who,)) for who in (H.escrow(dep, chain), key.address, customer)
                                          for f in ("isBlacklisted", "isBlackListed") if who)]
        out += [] if pay_in else [ask(token, "balanceOf(address)", (key.address,))]
        out += [ask(token, "basisPointsRate()")] if is_tron(chain) else []
    return bt, out


def gas_rao(o: dict, way: str) -> int:
    """What the gas of an order's whole fill costs, on both chains, at the prices of now (pool_numbers, coin_numbers), in rao.
    `way`: gascost.BITTENSOR's. 0 on a test network, where coins are worth nothing and test orders are of a few USD, unless its
    config says `gas_in_quote`."""
    if not CONFIG.get("gas_in_quote", BT.chain_id not in chainids.BITTENSOR_LOCAL):
        return 0
    chain, cfg = o["chain"], CONFIG["chains"][o["chain"]]
    rao = gascost.on_bittensor(way) * int(BT.rpc_result("eth_gasPrice", []), 16) // WEI_PER_RAO
    gas = gascost.outside(CONFIG, chain, o["kind"], o["token"])
    if not gas or not prices.feed_of(dep, chain, cfg["native"]) and not prices.mainnet(chain):  # a test network without the feed
        return rao + 1
    return rao + 1 + usdc_to_rao(H.usd6(cfg["native"], gas * int(OUTSIDE[chain].rpc_result("eth_gasPrice", []), 16), chain))


class TooSmall(Exception):
    """An order that can't carry the gas of its fill, so many rao."""

    def __init__(self, o: dict, rao: int):
        what = {"gamma": "Gamma", "tao": "TAO"}.get(o["want"] if o["kind"] == "pay_in" else o.get("asset"), "alpha")
        super().__init__(f"{H.order_usd(o) / 1e6:,.2f} USD of {what} can't carry about {rao_to_usdc(rao) / 1e6:,.2f} USD of gas")


def quote_pay_in(o: dict):
    """The quotes it could make for a pay-in, best first: (quote, what its lock would take by stock key, BT_GAS's way).
    The first it has the stock for is made."""
    netuid, want = o["netuid"], o["want"]
    spread = SPREAD if want == "gamma" else LIQUID_SPREAD
    reserve = 10_000 + CUSHION_BPS if want == "gamma" else 10_000  # a Gamma lock holds so much more, and its buyer gets all of it
    priced = H.priced_amount(o["chain"], o["token"], o["amount"])  # less the network fee, where the chain has one
    if not priced:
        return
    paid = H.usd6(o["token"], priced, o["chain"])
    worth = usdc_to_rao(paid * (10_000 - FEE_BPS) // 10_000)
    least = gascost.least_of(worth, CONFIG["max_spread_bps"], want == "gamma")

    def promised(way: str) -> int:
        """The TAO that the buyer is promised the worth of: what is left for our lock after our spread and the gas, less the
        reserve in it. 0 if the order can't carry its gas."""
        return (gascost.offer(worth, gas_rao(o, way), spread, least) or 0) * 10_000 // reserve

    rao = promised({"gamma": "tao_to_gamma"}.get(want, want))
    # The most a fill may spend, should the pool ask more by then: what the buyer pays in all, the escrow's fee included. So no
    # one gains by pushing the pool up for our purchase: it gets back at most what it paid. (Or a cushion over a better price.)
    most = max(usdc_to_rao(paid), rao * (10_000 + CUSHION_BPS) // 10_000 + 1_000)
    body = {"uid": UID, "payee": key.address, "locker": key.address}
    if not rao and want != "gamma":
        raise TooSmall(o, gas_rao(o, want))
    if want == "tao":
        yield {**body, "out": rao}, {TAO: rao}, "tao"
        return
    if want == "alpha":
        if subnets.alpha_risk(netuid, WATCH_OLD_S):  # no alpha lock where alpha could get stuck
            return
        out = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (netuid, rao), ("uint256",))
        now, _, high = lately(netuid)
        if out < H.min_alpha(netuid):  # the lock would be refused
            return
        spot = eth_call(ALPHA, SPOT, (netuid,), ("uint256",)) // RAO
        if out * spot * 10_000 > rao * RAO * (10_000 + POOL_BPS):  # two nodes gave the price, one this
            raise ValueError(f"the node says the pool gives {out} alpha for {rao} rao, more than its own price allows")
        k = alpha_key(netuid, b32(o["hotkey"]))
        have = min(out, stock.free(k)) if high * 10_000 <= now * (10_000 + POOL_BPS) else 0  # ours isn't sold at a price of just now
        body["_costs"] = [most, out, dearest(most, out, spot)]
        if have:  # what it holds there, and TAO to stake for the rest
            yield {**body, "out": out}, {k: have, **({TAO: most_for(most, out - have, out)} if have < out else {})}, "alpha"
        yield {**body, "out": out}, {TAO: most_for(most, out, out)}, "alpha"
        return
    # Gamma: it commits to lock at least `lock_amount` (with a cushion).
    mine = [] if opt.no_inventory else list(inventory.get(netuid, ()))
    if mine and subnets.alpha_risk(netuid, WATCH_OLD_S):  # ... from TAO it still works
        mine = []
    of_alpha = promised("alpha_to_gamma") if mine else 0  # its fill takes more gas
    if not rao and not of_alpha:
        raise TooSmall(o, gas_rao(o, "tao_to_gamma"))
    alpha = alpha_worth(netuid, of_alpha) if of_alpha else 0
    with BT.ahead([*([ask(GAMMA, "simMintGamma(uint16,uint64)", (netuid, rao))] if rao else []),
                   *([ask(GAMMA, "simMintGammaWithStake(uint16,uint64)", (netuid, alpha))] if alpha else [])]):
        from_tao = sim_mint_gamma(netuid, rao) if rao else None
        from_alpha = sim_mint_gamma_with_stake(netuid, alpha) if alpha else None
    now, _, high = lately(netuid) if alpha else (1, 1, 1)
    if high * 10_000 > now * (10_000 + POOL_BPS):  # as for alpha: it goes from TAO then
        mine = []
    lock = alpha * (10_000 + CUSHION_BPS) // 10_000 + 1
    up_to = max(lock, alpha * most // max(1, of_alpha))  # the most its fill may lock
    for hk in mine if from_alpha and lock >= H.min_alpha(netuid) else ():  # under it, Gamma from TAO
        if stock.free(alpha_key(netuid, hk)) >= up_to:
            yield {**body, "_costs": [most, up_to, dearest(most, lock, of_alpha * RAO // alpha)], "out": from_alpha[2], "via": "alpha_to_gamma", "stake_hotkey": hx(hk), "lock_amount": lock}, \
                {alpha_key(netuid, hk): up_to}, "alpha_to_gamma"
    if from_tao:
        lock = rao * (10_000 + CUSHION_BPS) // 10_000 + 1
        yield {**body, "_costs": [most, most, 0], "out": from_tao[2], "lock_amount": lock}, {TAO: most}, "tao_to_gamma"


TERMS = ("kind", "netuid", "chain", "token", "amount", "want", "coldkey", "hotkey", "asset", "alpha", "tao",
         "stake_hotkey", "customer_hash", "buyer", "seller", "payout")


def lock_kind(t: dict, q: dict) -> str:
    """What our quote `q` for the order `t` locks."""
    return t["asset"] if t["kind"] == "cash_out" else "alpha_to_gamma" if q.get("via") == "alpha_to_gamma" else \
        {"gamma": "tao_to_gamma", "alpha": "alpha", "tao": "tao"}[t["want"]]


def award_of(t: dict, q: dict) -> dict:
    """The award that our quote `q` for the order `t` makes, worked out here."""
    a = {"filler_hash": q["filler_hash"], "lock_kind": lock_kind(t, q)}
    if t["kind"] == "pay_in":
        return {**a, "payee": key.address, "locker": key.address, "payer": t.get("buyer"), "amount": t["amount"], "out": q["out"],
                "lock_amount": q.get("lock_amount") or 0, "costs": q.get("_costs"), **({"stake_hotkey": q["stake_hotkey"]} if q.get("stake_hotkey") else {})}
    return {**a, "payer": key.address, "payee": t.get("payout"), "locker": t.get("seller"), "amount": q["amount_out"],
            "deliver_to": hx(mirror)}


def _same(got, want) -> bool:
    """Whether a field of an award says what ours does: a number exactly and as a whole number, text whatever its case."""
    if isinstance(want, str):
        return isinstance(got, str) and got.lower() == want.lower()
    return type(got) is type(want) and got == want


def award_is_ours(o: dict) -> str | None:
    """Why the gateway's award is not exactly what this filler quoted, or None. Anyone could post a quote under our name,
    and the gateway could say anything: the order must be the one we quoted for, and every field of the award ours."""
    q, a = stock.quote(o["id"]), o.get("award")
    if not q:
        return "we have no quote for this order"
    t = q["_order"]
    if any(k in t and o.get(k) != t[k] for k in TERMS):
        return "the order changed since we quoted"
    if not isinstance(a, dict) or not _same(a.get("filler_hash"), q["filler_hash"]) or \
            not _same(o.get("hashlock"), hx(H.lock_hash(b32(q["filler_hash"]), b32(t["customer_hash"])))):
        return "the award is not under our secret's hash"
    want = award_of({**{k: o.get(k) for k in TERMS}, **t}, q)
    for k, v in want.items():
        if k == "costs":  # our own note
            continue
        got = a.get(k) if k != "lock_amount" else a.get(k) or 0  # a quote with none to say has 0, or nothing
        if v is not None and not _same(got, v):
            return f"the award's {k} is {str(got)[:80]}, our quote's {v}"
    return None


def as_quoted(o: dict) -> dict:
    """The order as a fill uses it: ours, by our quote for it, with nothing of the gateway's but its id, its status and how
    long to wait for the customer's lock (at most four steps, the longest window a gateway may have). RuntimeError if the
    gateway's award is another, or came so late that our prices are old."""
    err = award_is_ours(o)
    if not err and not stock.took(o["id"], AWARD_S):
        err = f"its award came over {AWARD_S:.0f} s after our quote, at prices of then"
    if err:
        raise RuntimeError(f"not filling {o['id']}: {err}")
    q, now = stock.quote(o["id"]), time.time()
    t = {**{k: o.get(k) for k in TERMS}, **q["_order"]}
    end = o["award"].get("lock_by")
    most = now + 4 * H.plan(t)["step"]
    end = min(float(end), most) if isinstance(end, (int, float)) and not isinstance(end, bool) and end == end else now
    return {"id": o["id"], "status": o.get("status"), **t, "award": {**award_of(t, q), "lock_by": end},
            "hashlock": hx(H.lock_hash(b32(q["filler_hash"]), b32(t["customer_hash"])))}


_short_trx: set[tuple[str, str]] = set()  # (chain, kind) it said once it holds too little TRX for


def energy_short(chain: str, kind: str) -> str | None:
    """On Tron: why this key can't pay the energy of a `kind` trade's transactions now (it holds less TRX than
    the chain's `fill_trx` for it: their fee_limits and bandwidth), or None. Said in the log once, until it can."""
    if not is_tron(chain):
        return None
    short = H.energy_short(chain, kind, OUTSIDE[chain].balance_wei(key.address))
    if not short:
        _short_trx.discard((chain, kind))
        return None
    why = f"not quoting {kind} orders on {chain}: {tron_b58(key.address)}: {short} (fill_trx)"
    if (chain, kind) not in _short_trx:
        _short_trx.add((chain, kind))
        log(NAME, why)
    return why


_blocked: dict[tuple, tuple[float, str | None]] = {}  # (chain, token) -> (when read, why it can't trade now)
BLOCKED_CHECK_S = 60


def token_blocked_now(chain: str, token: str) -> str | None:
    """Why we can't trade `token` on `chain` now (paused, the escrow or our key frozen by it, Tron's fee on: a fill
    would stop at its start, and the gateway would see a walk-away), read at most once a minute; logged once."""
    t, why = _blocked.get((chain, token), (0.0, None))
    if time.time() - t > BLOCKED_CHECK_S:
        try:
            now_why = H.token_blocked(dep, chain, token, [key.address])
        except Exception as e:  # can't tell: no quote until it can
            now_why = f"{token} on {chain} could not be checked ({type(e).__name__})"
        if now_why and now_why != why:
            log(NAME, f"not quoting {token} orders on {chain}: {now_why}")
        why = now_why
        _blocked[(chain, token)] = (time.time(), why)
    return why


def customer_frozen(o: dict) -> str | None:
    """Why the order's customer could never lock or be paid in its coin: the coin froze its buyer (or payout); a check
    that fails counts as frozen (no quote on a guess). The gateway takes no such order, but one can be frozen later."""
    who = o.get("buyer") if o["kind"] == "pay_in" else o.get("payout")
    try:
        return H.address_frozen(dep, o["chain"], o["token"], who)
    except Exception as e:
        return f"{o['token']} on {o['chain']} could not be checked for the customer ({type(e).__name__})"


NUMBERS_S = 8.0  # two nodes have this long to give a quote's numbers alike
GAS_WAIT_S, GAS_OLD_S = 1.5, 600  # paid_gas
PIN_OLD = 5  # the block whose numbers a quote takes may be so many behind the newest that a node has


def number_asks(o: dict, block: int) -> list[tuple]:
    """The pool's numbers that a quote for an order rests on, as at `block`, the newest one it knows of."""
    n, out = o["netuid"], []
    if o["kind"] == "cash_out" and o.get("asset") != "tao":
        out.append(ask(ALPHA, "simSwapAlphaForTao(uint16,uint64)", (n, o["alpha"])))
    elif o["kind"] == "cash_out" or o["want"] == "tao" or o["want"] == "gamma" and (opt.no_inventory or not inventory.get(n)):
        return out
    return out + price_asks(n, block)


def pool_numbers(o: dict) -> list[tuple]:
    """The price of TAO and the pool's numbers for a quote, as two nodes give them for one and the same block: (ask, answer) as
    the quote asks for them (Evm.given). Every honest node gives the same for a block, so they must be alike to the last
    digit. The block is the one before the newest that our node names, so that the others have it too; a node answers only if
    that block is as recent by its own count, and has the hash we were told. The gas price is that block's base fee: what a
    transaction of ours is charged there."""
    head = BT.rpc_result("chain_getHeader", [])
    block, at = int(head["number"], 16) - 1, head["parentHash"]
    asks = number_asks(o, block)
    then = [(m, [p[0], hex(block)] if p[1] == "latest" else p) for m, p in asks]

    def read(ev) -> list:
        newest, its_hash, its_block, *said = ev.answers([("eth_blockNumber", []), ("chain_getBlockHash", [block]), ("eth_getBlockByNumber", [hex(block), False]),
                                                         ("state_getStorage", [prices.TAO_USD_KEY, at]), *then])
        if not block <= int(newest, 16) <= block + PIN_OLD or its_hash != at:
            raise RuntimeError(f"block {block} is not {at} there, or not a recent one")
        return [hex(int(its_block["baseFeePerGas"], 16)), *said]
    return [(("eth_blockNumber", []), hex(block)),
            *zip([("eth_gasPrice", []), ("state_getStorage", [prices.TAO_USD_KEY]), *asks], agreed("bittensor", read, tries=2, pause=1.0, budget=NUMBERS_S))]


_decimals: dict[tuple[str, str], str] = {}  # (chain, feed) -> its decimals, as two nodes gave them once: they never change
_paid_gas: dict[str, tuple[float, int]] = {}  # chain -> (when read, what a transaction pays per gas: gascost.price_wei)


def coin_numbers(o: dict) -> list[tuple]:
    """The price feeds of the order's coin and of the coin its chain's gas is paid in, as two nodes of the chain give their latest
    rounds alike, and the gas price there (eth_gasPrice, as all its nodes say); as pool_numbers."""
    chain, native = o["chain"], CONFIG["chains"][o["chain"]]["native"]
    coins = [o["token"], *([native] if not is_tron(chain) else [])]
    gas = threading.Thread(target=lambda: is_tron(chain) or _tried(paid_gas, chain), daemon=True)  # at the same time as the feeds
    gas.start()
    feeds = list(dict.fromkeys(f for f in (prices.feed_of(dep, chain, c) for c in coins) if f))
    new = [f for f in feeds if (chain, f) not in _decimals]
    if new:
        said = agreed(chain, lambda ev: ev.answers([ask(f, "decimals()") for f in new]), pause=1.0, budget=NUMBERS_S)
        _decimals.update({(chain, f): d for f, d in zip(new, said)})
    rounds = [ask(f, "latestRoundData()") for f in feeds]
    out = [(ask(f, "decimals()"), _decimals[(chain, f)]) for f in feeds]
    if rounds:
        out += zip(rounds, agreed(chain, lambda ev: ev.answers(rounds), pause=1.0, budget=NUMBERS_S))
    if not is_tron(chain):
        gas.join(NUMBERS_S)
        out.append((("eth_gasPrice", []), hex(paid_gas(chain))))
    return out


def paid_gas(chain: str) -> int:
    """What a transaction on an outside chain pays per gas now (gascost.price_wei), asked every GAS_PRICE_S at most. A node that
    hangs doesn't hold a quote up: after GAS_WAIT_S the last price serves, as long as it isn't older than GAS_OLD_S."""
    at, wei = _paid_gas.get(chain, (0.0, 0))
    age, got = time.time() - at, []
    if 0 <= age < GAS_PRICE_S:
        return wei

    def read() -> None:
        got.append(_tried(gascost.price_wei, OUTSIDE[chain], quorum(chain)))
        if not isinstance(got[0], Exception):
            _paid_gas[chain] = time.time(), got[0]
    old_enough = 0 <= age < GAS_OLD_S
    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(GAS_WAIT_S if old_enough else NUMBERS_S)
    if got and not isinstance(got[0], Exception):
        return got[0]
    if old_enough:
        return wei
    raise got[0] if got else RuntimeError(f"the nodes of {chain} took too long to give a gas price")


def numbers(o: dict) -> tuple[list, list]:
    """pool_numbers and coin_numbers, read at once. One wrong node could have us pay any price: TAO at 1 USD, or alpha at a
    thousand times its worth. RuntimeError if no two nodes agree."""
    coin: list = []
    t = threading.Thread(target=lambda: coin.append(_tried(coin_numbers, o)), daemon=True)
    t.start()
    said = pool_numbers(o)
    t.join(2 * NUMBERS_S)
    if not coin or isinstance(coin[0], Exception):
        raise coin[0] if coin else RuntimeError(f"the nodes of {o['chain']} took too long")
    return said, coin[0]


def _tried(f, *args):
    try:
        return f(*args)
    except Exception as e:
        return e


def quote(o: dict) -> str | None:
    """Makes and posts our quote for an order; why there is none, or None. Every number it pays by is one that two nodes
    gave, and the quote is worked out from those very answers (Evm.given)."""
    bt, out = reads_of(o)
    with BT.ahead(bt), OUTSIDE[o["chain"]].ahead(out):
        try:
            pool, coin = numbers(o)
        except H.Disagreement as e:
            return f"no two nodes give the same numbers for it: {e}"
        with BT.given(pool), OUTSIDE[o["chain"]].given(coin):
            return _quote(o)


def _quote(o: dict) -> str | None:
    if H.order_usd(o) > H.MAX_USD * 10**6:
        return f"it is over {H.MAX_USD:,} USD"
    if H.order_usd(o) < opt.min_order_usd * 10**6:
        return f"it is under {opt.min_order_usd:,g} USD (--min-order-usd)"
    risk = subnets.order_risk(o, WATCH_OLD_S)
    if risk:
        return risk
    if shunned.get(str(o.get("buyer") or o.get("payout")).lower(), 0.0) > time.time():
        return "the code of its customer's address made a transaction of ours fail today"
    if energy_short(o["chain"], o["kind"]):
        return f"too little {CONFIG['chains'][o['chain']]['native']} for the energy of its transactions"
    why = token_blocked_now(o["chain"], o["token"]) or customer_frozen(o)
    if why:
        return why
    if o["kind"] == "pay_in":
        options = quote_pay_in(o)
    else:
        sold = o.get("asset") if o.get("asset") == "tao" else "alpha"
        tao, (now, low, _) = (o["tao"], (1, 1, 1)) if sold == "tao" else (sim_sell_alpha(o["netuid"], o["alpha"]), lately(o["netuid"]))
        coin = lambda rao: H.from_usd6(o["token"], rao_to_usdc(rao), o["chain"])  # noqa: E731
        # What it is worth in the coin, less the network fee where the chain has one: to the gateway at the pool's price of now,
        # to us at the lowest it was lately
        pool, worth = (H.sale_net(o["chain"], o["token"], coin(x)) if x else 0 for x in (tao, tao * low // now))
        gas, least = gas_rao(o, f"sale_{sold}"), gascost.least_of(pool, CONFIG["max_spread_bps"])
        out = gascost.offer(worth, coin(gas), LIQUID_SPREAD, least) if pool else 0
        if out is None and gascost.offer(worth, 0, LIQUID_SPREAD, least) is None:
            return (f"its pool's price is {100 - low * 100 / now:.1f}% higher than it was within the hour, or than the chain's moving price "
                    "allows: not paying that yet")
        if out is None:
            raise TooSmall(o, gas)
        options = [({"uid": UID, "amount_out": out, "payer": key.address, "deliver_to": hx(mirror)},
                    {f"{o['chain']} {o['token']}": out}, "sale")] if out else []
    short = "the pool gives nothing for it, or too little to lock"
    for body, needs, way in options:
        lacks = stock.promise(o["id"], needs, gas_of(o, way))
        if not lacks:
            break
        short = f"too little {lacks} that is not promised to its other orders"
    else:
        return short
    body["filler_hash"] = new_hash()
    body["_order"] = {k: o.get(k) for k in TERMS}
    if not stock.keep(o["id"], body):
        return "the order ended before the quote was ready"
    st, r = post_signed(key, f"/orders/{o['id']}/quote", {k: v for k, v in body.items() if k[0] != "_"})
    if 400 <= st < 500:  # refused: nothing is promised (any other failure may still have reached the gateway)
        stock.drop(o["id"])
    if st != 200:
        return f"the gateway answered {st}: {str((r or {}).get('error'))[:200]}"
    log(NAME, f"quoted {o['kind']} {o['id']}: {body.get('out') or body.get('amount_out')} {body.get('via', '')}")
    return None


def quote_logged(o: dict) -> None:
    """quote, with a line in the log either way: the quote's, or why there is none; and how long it took (the gateway's
    quote window is short: a quote that comes after it is none)."""
    t0 = time.monotonic()
    try:
        why = quote(o)
    except TooSmall as e:
        why = str(e)
    except Exception as e:
        why = f"{type(e).__name__}: {e}"
        if not stock.quote(o["id"]):  # it never went out
            stock.drop(o["id"])
    took = time.monotonic() - t0
    if why:
        log(NAME, f"not quoting {o['kind']} {o['id']}: {why} (after {took:.1f} s)")
    elif took > SLOW_QUOTE_S:
        log(NAME, f"the quote for {o['id']} took {took:.1f} s: the gateway waits {QUOTE_WINDOW_S:g} s for quotes")


def watch_subnets() -> None:
    """Keeps subnets.prune_watch fresh enough for the quotes."""
    while True:
        try:
            subnets.prune_watch(WATCH_S / 2)
        except Exception as e:  # the quotes read it themselves once it is too old
            log(NAME, f"reading which subnets may be dissolved failed: {type(e).__name__}")
        time.sleep(WATCH_S)


def not_shown(o: dict) -> str | None:
    """Why one of the two locks of a trade for this order could not be shown to be final now, or None (unshown)."""
    c = next((c for c in (o.get("chain"), "bittensor") if c in unshown), None)
    return c and f"a lock on {c} could not be shown to be final: {unshown.get(c)}"


def look_at_finality(chain: str) -> str | None:
    """Why a lock on `chain` could not be shown to be final now, or None: by a lock that a fill could not show (`stuck`), and
    by what any fill asks of the nodes."""
    if chain in stuck:
        lid, t = stuck[chain]
        try:
            shown = H.final_now(dep, chain, lid)
        except (RuntimeError, OSError, ValueError):
            shown = False
        if not shown and time.time() - t < STUCK_S:
            return "a lock there could not be shown to be final, and still can't"
        stuck.pop(chain, None)
    p = H.plan({"kind": "pay_in", "chain": next(iter(OUTSIDE))})
    return H.finality_trouble(dep, chain, p["lock_by"] - p["step"])  # what a fill has for it (H.lock_by_time), on any chain


def watch_finality(chain: str) -> None:
    """Keeps `unshown` for a chain, in a thread of its own, as watch_uid does."""
    while True:
        try:
            why = look_at_finality(chain)
        except Exception as e:
            why = f"{type(e).__name__}: {str(e)[:200]}"
        before = unshown.get(chain)
        if why and not (before or "").startswith(why[:20]):
            log(NAME, f"not quoting orders with a lock on {chain}: {why}")
        elif before and not why:
            log(NAME, f"two nodes show locks on {chain} and their finality: quoting orders there")
        if why:
            unshown[chain] = why
        elif chain not in stuck:  # not since a fill that stopped while this looked
            unshown.pop(chain, None)
        time.sleep(SHOWN_CHECK_S / 3 if why else SHOWN_CHECK_S)


def not_final(o: dict, err: str, lid: bytes) -> str:
    """`err`, why a fill stopped before its lock. If the customer's lock `lid` could not be shown to be final, no more quotes
    for orders with a lock on that chain until that very lock can be (look_at_finality)."""
    if isinstance(err, H.NotFinal):
        chain = o["chain"] if o["kind"] == "pay_in" else "bittensor"
        stuck[chain] = (lid, time.time())
        unshown[chain] = "a lock there could not be shown to be final in time"
        log(NAME, f"not quoting orders with a lock on {chain}: {unshown[chain]}")
    return err


# ---------- filling ----------

def order_now(oid: str) -> dict | None:
    st, o = http("GET", gateway_url(f"/orders/{oid}"))
    return o if st == 200 else None


def gateway_took_lock(oid: str, wait_s: float) -> str | None:
    """Waits until the gateway shows the order `locked` (it has taken the customer's lock, with its own
    time rule): we never lock against an order it has ended (bad_lock) or not yet taken. Waits `wait_s`
    (the caller's: as long as the customer's lock still leaves our fill_left), through `awarded` and
    through reads that fail (any error: a busy gateway, an error page). Decides on the status seen
    inside the wait. None when it has taken it, else why not."""
    def seen() -> dict | None:
        try:
            cur = order_now(oid)
        except Exception:  # an error page is not JSON: not yet, ask again
            return None
        return cur if cur and cur["status"] != "awarded" else None

    cur = H.wait(seen, wait_s, 1.0)
    if not cur:
        return "the gateway has not taken the customer's lock (no answer, or the order is still awarded)"
    if cur["status"] in DONE:
        return f"the gateway has not taken the customer's lock (the order is {cur['status']})"
    return None


def customer_secret(o: dict, deadline: int, chain: str) -> bytes | None:
    """Waits for the customer's secret, which the gateway shows once our lock is right and final;
    None if it does not come while there is still time to use it (before the customer's lock ends,
    with time to claim), or the order ended."""
    want = b32(o["customer_hash"])
    while True:
        try:
            if not in_time(chain, deadline) and H.sure_now(chain) >= deadline - late_s(chain):
                return None
            cur = order_now(o["id"]) or {}
            sc = cur.get("customer_secret")
            if sc and H.hash_of(b32(sc)) == want:
                return b32(sc)
            if cur.get("status") in DONE:
                return None
        except Exception as e:  # a node or the gateway is away, or answers nonsense: our lock is made, so we go on looking
            if H.clock() >= deadline:
                log(NAME, f"{o['id']}: no secret from the customer before its lock ended ({type(e).__name__})")
                return None
        time.sleep(1)


def deliver(bt_id: bytes) -> dict | None:
    """Delivers a revealed Bittensor lock (anyone may), the plain coin if Gamma can't be minted now."""
    hp = dep["hashpayin"]
    return try_tx("bittensor", hp, "deliver(bytes32)", (bt_id,))


def late_s(chain: str) -> int:
    """How long before a customer's lock ends we stop claiming or revealing it: a call mined after
    the deadline reverts, but its calldata still shows both secrets, and the customer could then
    refund its own lock and take ours with them. Several blocks and the time to send."""
    return H.timing(chain)["safe_s"]


def in_time(chain: str, deadline: int) -> bool:
    """Whether a claim or reveal of a customer's lock ending at `deadline` on `chain` may be sent now."""
    return H.chain_now(chain) < deadline - late_s(chain)


def take(chain: str, to: str, sig: str, args: tuple, done, deadline: int, what: str) -> bool:
    """hashlock.take from our key, under the chain's send lock (which our keeper takes too): sent again in its
    place at a rising fee until it lands, the lock is taken by anyone, or its deadline is too near (late_s)."""
    return H.take(key, chain, to, sig, args, done, deadline, what, send_lock["bt" if chain == "bittensor" else chain], NAME)


def claim_confirmed(chain: str, base_id: bytes, sf: bytes, sc: bytes, deadline: int) -> bool:
    """Takes the customer's coin with both secrets (take: sent again at a higher fee until it lands), until the
    claim lands or the lock's `deadline` is too near (late_s). Only then is our own lock completed: never give
    before taking."""
    return take(chain, H.escrow(dep, chain), H.CLAIM, (base_id, sf, sc),
                lambda: H.base_lock(dep, base_id, chain, agree=True)["claimed_at"], deadline, f"the claim of {base_id.hex()[:10]}")


def reveal_confirmed(bt_id: bytes, sf: bytes, sc: bytes, deadline: int) -> bool:
    """Takes the seller's alpha or TAO with both secrets (its reveal on Bittensor), as claim_confirmed does."""
    return take("bittensor", dep["hashpayin"], H.REVEAL, (bt_id, sf, sc),
                lambda: H.bt_lock(dep, bt_id, agree=True)["state"] in ("revealed", "delivered"), deadline,
                f"the reveal of {bt_id.hex()[:10]}")


START_RETRY_S = 5  # a fill's first checks, when a node fails, are tried again this far apart


def locked_now(oid: str) -> bool:
    """Whether the gateway has the customer's lock; False too if it can't be asked."""
    try:
        return (order_now(oid) or {}).get("status") == "locked"
    except (RuntimeError, OSError, ValueError):
        return False


def blocked_at_start(o: dict, customer: str) -> str | None:
    """Why not to fill the order now (its coin paused, or the escrow, the customer or us frozen by it; a risk of its
    subnet), or None. A node that fails is asked again for as long as the fill waits for the customer's lock
    (lock_wait_s: the lock window and the gateway's grace), or with that lock made, for our time to lock: an order
    dropped here is never tried again. Nothing of ours is locked meanwhile, and our lock is made only while the
    customer's still has the time for it (fill_left)."""
    end = time.time() + (H.plan(o)["lock_by"] if o.get("status") == "locked" else H.lock_wait_s(o))
    said = None
    while True:
        try:
            return H.token_blocked(dep, o["chain"], o["token"], [customer, key.address]) or subnets.order_risk(o)
        except (RuntimeError, OSError, ValueError) as e:
            if time.time() >= end:
                if o.get("status") == "locked" or not locked_now(o["id"]):
                    raise
                o = {**o, "status": "locked"}  # the customer locked meanwhile: our time to lock has begun
                end = time.time() + H.plan(o)["lock_by"]
            if said != type(e).__name__:  # once for each kind of failure, not every few seconds
                said = type(e).__name__
                log(NAME, f"{o['id']}: can't check {o['token']} on {o['chain']} yet ({said}): asking again")
            time.sleep(START_RETRY_S)


def pool_turn(o: dict, p: dict, mints: bool, buys: bool) -> bool:
    """Before an order's Gamma is priced and locked, or alpha bought for it: waits for the orders of ours in the same
    pool that this would spoil, or that would spoil it. True if it waited: the checks before a lock are due again then.
    pool_done ends its turn."""
    n, oid = o["netuid"], o["id"]
    mine = [orders[n] for on, orders in ((mints, minting), (buys, buying)) if on]
    others = [orders[n] for on, orders in ((buys, minting), (mints, buying)) if on]

    def enter(wait_s: float, anyway: bool) -> bool:
        with pool_turns:
            if not pool_turns.wait_for(lambda: not any(others), wait_s) and not anyway:
                return False
            for orders in mine:
                orders.add(oid)
            return True

    if enter(0, False):
        return False
    try:
        by = H.lock_by_time(order_now(oid), p) or 0
    except (RuntimeError, OSError, ValueError):  # the gateway can't be asked: no time to give away
        by = 0
    wait_s = max(0.0, min(POOL_WAIT_S, (by - time.time()) / 2))
    if wait_s:
        log(NAME, f"{oid}: another order of ours is in subnet {n}'s pool: waiting up to {wait_s:.0f} s for it")
    enter(wait_s, True)
    return wait_s > 0


def pool_done(o: dict, *of: dict) -> None:
    with pool_turns:
        for orders in of or (minting, buying):
            orders[o["netuid"]].discard(o["id"])
        pool_turns.notify_all()


def short_of(o: dict, hotkey: bytes, need: int, bought: int = 0) -> tuple[int, int]:
    """(how much alpha of the order's subnet there is too little on `hotkey` for its fill of `need`, all that is there that it
    may take): what is there and not promised to another order counts, if the quote was made on alpha we hold. One made on a
    purchase may take only what was `bought` for it: the price of its moment may have been pushed down (quote_pay_in)."""
    k = alpha_key(o["netuid"], hotkey)
    if not stock.set_aside(o["id"], k):
        return need - bought, bought
    have = held(o["netuid"], hotkey) or 0
    return need - max(0, have - stock.promised(but=o["id"])[k]), have


BEHIND_S = 36  # three blocks: the other nodes have this long to show a purchase that ours shows already


def not_bought(e: Exception, end: float) -> bool:
    """Whether a purchase that our node says was mined and failed did fail, as the other nodes say too. Without one to ask, it
    did. They may have its block a little later, so they are asked again for BEHIND_S, but not past `end`: until two have
    answered (a pacer may have our own answer from one of them), or with one answer at the end. If none has answered by then,
    or one says that it went through, it counts as paid for: alpha is never bought twice."""
    others = len(BT.each()) - 1
    if not others:
        return True
    tx, end = str(e).split()[-1], min(end, time.time() + BEHIND_S)
    while True:
        said = [rc["status_ok"] for _, rc in BT.others(lambda ev: ev.receipt(tx))() if rc]
        if any(said) or len(said) >= min(2, others) or time.time() >= end:
            return bool(said) and not any(said)
        time.sleep(2)


def stake_for(o: dict, hotkey: bytes, need: int, look_s: float = 0.0) -> None:
    """Under alpha_lock: so that `need` alpha of the order's subnet is on `hotkey` for its fill: TAO is staked for what
    there is too little (a pool trade), if that is not promised to another order, and all purchases together for no more than
    its buyer pays for that much, the fee included (quote_pay_in). A pool that asks more is looked at again for `look_s`:
    someone may have pushed it up just for us. Then RuntimeError: a trade not filled costs less than one filled at any
    price, or one locked with too little."""
    netuid, end, failed = o["netuid"], time.time() + look_s, 0
    before, spent, most, costs = held(netuid, hotkey) or 0, 0, None, o["award"].get("costs")

    def short() -> tuple[int, int]:
        return short_of(o, hotkey, need, max(0, (held(netuid, hotkey) or 0) - before) if spent else 0)
    while True:
        lacks, have = short()
        if lacks <= 0:
            return
        if most is None:  # none in a quote of an older version: nothing may be staked for it
            most = most_for(costs[0], lacks, need) if costs else 0
        left = most - spent
        buy = purchase(netuid, lacks, left, costs[2]) if left > 0 else None
        if buy and stock.free(TAO, but=o["id"]) < buy[0]:
            if have >= need:  # this fill is due now: the other order's stakes for itself when it comes
                return
            raise RuntimeError(f"not locking for {o['id']}: holds too little alpha now, and too little TAO that is not "
                               "promised to stake for the rest")
        why = f"the pool asks more than the {left / RAO:.6f} TAO that our quote allows for {lacks / RAO:.6f} alpha"
        if buy:
            try:
                bt_tx(STAKING, ADD_STAKE, (hotkey, *buy, False, netuid))
                spent += buy[0]
            except RuntimeError as e:
                mined = "failed on Bittensor" in str(e)  # the pool moved between the estimate and the block: gas paid for
                failed += mined
                if not mined and not any(w in str(e) for w in ("PriceLimitExceeded", "SlippageTooHigh")) or failed > 2:
                    raise
                if mined and not not_bought(e, end):
                    spent += buy[0]
                why = "the pool moved past our price limit before our purchase"
            if spent:
                inventory.setdefault(netuid, set()).add(hotkey)
                if H.wait(lambda: short()[0] <= 0, 15, 1.0):
                    return
                why = f"a purchase of {lacks / RAO:.6f} alpha brought too little of it"
        if have >= need:
            return
        if time.time() + DEAR_LOOK_S >= end:
            raise RuntimeError(f"not locking for {o['id']}: {why}")
        log(NAME, f"{o['id']}: {why}; looking again")
        time.sleep(DEAR_LOOK_S)


CLEAR_S = 30  # the checks before a lock hold this long


def fill_pay_in(o: dict) -> None:
    try:
        _fill_pay_in(o)
    finally:
        pool_done(o)


def _fill_pay_in(o: dict) -> None:
    o = as_quoted(o)
    a, h, netuid, chain = o["award"], b32(o["hashlock"]), o["netuid"], o["chain"]
    p, legs = H.plan(o), H.legs(dep, o)
    sf = my_secret(a["filler_hash"])
    blocked = blocked_at_start(o, o["buyer"])
    if blocked:
        raise RuntimeError(f"not filling {o['id']}: {blocked}")
    # 1. The buyer's coin lock: from its signed authorization, which we send (paying the gas), or its
    #    own transaction. Checked on its chain, and final.
    base_id = legs["customer"]["id"]

    signed = H.SignedLock(dep, o, key.address, NAME)

    def locked() -> bool:
        if H.base_lock(dep, base_id, chain)["exists"]:
            return True
        auth = (order_now(o["id"]) or {}).get("authorization")
        if auth and time.time() <= H.lock_window_end(o):  # never once the window has closed: the order ends then
            rc = signed.send(auth, lambda to, sig, args, **kw: try_tx(chain, to, sig, args, **kw))
            if rc and rc["status_ok"]:
                log(NAME, f"sent the buyer's signed lock for {o['id']} on {chain}: {rc['transactionHash']}")
            if signed.stopped:
                shun(o["buyer"])
        return False

    if not H.wait(locked, H.lock_wait_s(o), 1.0):
        log(NAME, f"the buyer never locked for {o['id']}")
        return
    def check() -> str | None:  # time for our lock to be final, the buyer's release window and our claim
        return H.check_base_lock(dep, base_id, key.address, o["token"], o["amount"], h, p["fill_left"],
                                 chain=chain, max_left_s=p["max_customer_left"])

    def clear_to_lock() -> None:
        err = H.checked_in_time(check, dep, chain, base_id, p, lambda: order_now(o["id"]), "the buyer's lock",
                                lambda w: gateway_took_lock(o["id"], w),
                                lambda: H.final_wait_s(p, chain, H.base_lock(dep, base_id, chain))) or subnets.order_risk(o)
        if err:
            raise RuntimeError(f"not locking for {o['id']}: {not_final(o, err, base_id)}")
        cleared[:] = [time.time()]

    cleared: list[float] = []

    def still_clear() -> None:
        """After a wait, for another fill or for the pool: is there still the time to lock?"""
        if time.time() - cleared[0] > CLEAR_S:
            clear_to_lock()

    clear_to_lock()
    not_locked_yet(o)
    customer_deadline = H.base_lock(dep, base_id, chain, agree=True)["deadline"]
    # 2. Lock on Bittensor, for longer than the buyer's lock: once we take the coin (publishing both
    #    secrets), anyone has the margin to complete ours for the buyer.
    deadline = H.counter_deadline(o, customer_deadline)
    hp, kind, out = dep["hashpayin"], a["lock_kind"], a["out"]
    min_gamma = out
    coldkey, hotkey = b32(o["coldkey"]), b32(o["hotkey"]) if o["hotkey"] else H.ZERO32
    mints = kind in ("tao_to_gamma", "alpha_to_gamma")
    buys = kind in ("alpha", "alpha_to_gamma") and short_of(
        o, b32(a["stake_hotkey"]) if mints else hotkey, a["lock_amount"] if mints else out)[0] > 0
    if (mints or buys) and pool_turn(o, p, mints, buys):
        clear_to_lock()
    look_s = 0.0  # how long a pool that asks too much may be looked at again: at most half of our time left to lock
    if mints or buys:
        with contextlib.suppress(RuntimeError, OSError, ValueError, TypeError):  # the gateway can't say: no time to give away
            look_s = min(DEAR_WAIT_S, ((H.lock_by_time(order_now(o["id"]), p) or 0) - time.time()) / 2)
    up_to = max(a["lock_amount"], (a["costs"] or (0, 0, 0))[1]) if mints else 0  # the most it may lock for the promised Gamma
    if kind == "tao_to_gamma":
        rao = to_mint(lambda n: sim_mint_gamma(netuid, n), a["lock_amount"], up_to, out, look_s, o["id"])
        still_clear()
        rc = bt_tx(hp, H.LOCK_TAO, (h, netuid, coldkey, hotkey, min_gamma, deadline), value_wei=rao * WEI_PER_RAO)
        what = f"{rao / RAO:.6f} TAO for {out / RAO:.6f} Gamma"
    elif kind == "alpha_to_gamma":
        shk = b32(a["stake_hotkey"])
        alpha = to_mint(lambda n: sim_mint_gamma_with_stake(netuid, n), a["lock_amount"], up_to, out, look_s, o["id"])
        with alpha_lock[netuid]:
            still_clear()
            free = stock.free(alpha_key(netuid, shk), but=o["id"])
            sim = sim_mint_gamma_with_stake(netuid, free) if 0 < free < alpha else None
            if sim and sim[2] >= out:  # enough without all of the cushion
                alpha = free
            stake_for(o, shk, alpha, look_s)
            pool_done(o, buying)
            alpha = min(alpha, held(netuid, shk))
            sim = sim_mint_gamma_with_stake(netuid, alpha)
            if not sim or sim[2] < out:
                raise RuntimeError(f"not locking for {o['id']}: holds too little alpha now")
            still_clear()
            alpha = H.to_pool(bt_tx, dep, key.address, netuid, shk, alpha)  # a lock takes it from the pool hotkey
            bt_tx(STAKING, "approve(address,uint256,uint256)", (hp, netuid, alpha))
            rc = bt_tx(hp, H.LOCK_ALPHA, (h, netuid, coldkey, hotkey, shk, alpha, min_gamma, deadline))
        what = f"{alpha / RAO:.6f} alpha it holds, for {out / RAO:.6f} Gamma"
    elif kind == "alpha":
        with alpha_lock[netuid]:
            still_clear()
            stake_for(o, hotkey, out, look_s)
            pool_done(o, buying)
            still_clear()
            alpha = H.to_pool(bt_tx, dep, key.address, netuid, hotkey, out)  # a lock takes it from the pool hotkey
            bt_tx(STAKING, "approve(address,uint256,uint256)", (hp, netuid, alpha))
            rc = bt_tx(hp, H.LOCK_ALPHA, (h, netuid, coldkey, H.ZERO32, hotkey, alpha, 0, deadline))
        what = f"{out / RAO:.6f} alpha"
    else:
        rc = bt_tx(hp, H.LOCK_TAO, (h, 0, coldkey, H.ZERO32, 0, deadline), value_wei=out * WEI_PER_RAO)
        what = f"{out / RAO:.6f} TAO"
    stock.locked(o["id"])
    bt_id = legs["counter"]["id"]
    log(NAME, f"locked {what} for pay_in {o['id']} on subnet {netuid}: {rc['transactionHash']}")

    # 3. The buyer's secret, once our lock is right and final: take the coin with both secrets.
    sc = customer_secret(o, customer_deadline, chain)
    if sc is None:
        log(NAME, f"no secret from the buyer for {o['id']}: every lock goes back after its deadline")
        return
    if not claim_confirmed(chain, base_id, sf, sc, customer_deadline):
        log(NAME, f"could not claim the coin for {o['id']}: our lock is not completed, and goes back after its "
                  "deadline")
        return
    log(NAME, f"claimed {o['amount']} {o['token']} (base units) for {o['id']}")
    # 4. Complete our lock for the buyer: reveal and deliver, as anyone may.
    try_tx("bittensor", hp, H.REVEAL, (bt_id, sf, sc))
    if not deliver(bt_id) and H.bt_lock(dep, bt_id)["state"] == "revealed":
        log(NAME, f"deliver for {o['id']} not possible now; our keeper goes on trying (plain after the delay)")


SHUN_S = 86_400
shunned: dict[str, float] = {}  # a customer's address whose own code made a transaction of ours fail, or too dear -> until when


def shun(who: str) -> None:
    """No quote for this customer's address for a day: each order of its would cost us that again."""
    shunned[who.lower()] = time.time() + SHUN_S


def pay_seller(o: dict, base_id: bytes, sf: bytes, sc: bytes) -> dict | None:
    """Claims our lock for the seller with the published secrets, as anyone may; the receipt, or None if it was claimed
    already or is left to the seller. For no more gas than a keeper spends: a payout in the chain's own coin runs the
    code of an address the seller chose, which could burn all a claim is given. Over the cap the seller's own claim
    (or anyone's) pays it until the lock's deadline: both secrets are public. The gateway takes no order with such a
    payout, so only one changed since the order gets here."""
    chain = o["chain"]
    try:
        to_code = H.runs_code(chain, H.token_address(dep, chain, o["token"]), o["payout"])
        rc = try_tx(chain, H.escrow(dep, chain), H.CLAIM, (base_id, sf, sc),
                    **caps({**KEEPER_DEFAULTS, **settings_of(CONFIG, NAME)}, chain, H.CLAIM, to_code))
        if rc and not rc["status_ok"] and to_code:
            shun(o["payout"])
        return rc
    except GasCapped as e:
        shun(o["payout"])
        log(NAME, f"not claiming for the seller of {o['id']}: {e}. Its payout {o['payout']} takes that much to receive "
                  f"the coin: the seller can claim it itself with the published secrets")
        return None


def fill_cash_out(o: dict) -> None:
    o = as_quoted(o)
    a, h, netuid, chain = o["award"], b32(o["hashlock"]), o["netuid"], o["chain"]
    p, legs = H.plan(o), H.legs(dep, o)
    sf = my_secret(a["filler_hash"])
    blocked = blocked_at_start(o, o["payout"])
    if blocked:
        raise RuntimeError(f"not filling {o['id']}: {blocked}")
    # 1. The seller's lock on Bittensor, checked and final.
    bt_id = legs["customer"]["id"]
    if not H.wait(lambda: H.bt_lock(dep, bt_id)["state"] != "none", H.lock_wait_s(o), 1.0):
        log(NAME, f"the seller never locked for {o['id']}")
        return
    def check() -> str | None:  # time for our lock to be final, the seller's release window and our claim
        return H.check_bt_lock(dep, bt_id, H.want_bt(o), p["fill_left"], max_left_s=p["max_customer_left"])

    err = H.checked_in_time(check, dep, "bittensor", bt_id, p, lambda: order_now(o["id"]), "the seller's lock",
                            lambda w: gateway_took_lock(o["id"], w), lambda: H.final_wait_s(p, "bittensor", H.bt_lock(dep, bt_id))) \
        or subnets.order_risk(o)
    if err:
        raise RuntimeError(f"not locking for {o['id']}: {not_final(o, err, bt_id)}")
    not_locked_yet(o)
    customer_deadline = H.bt_lock(dep, bt_id, agree=True)["deadline"]
    # 2. Lock the coin for the seller, for longer than the seller's lock.
    deadline = H.counter_deadline(o, customer_deadline)
    with coin_lock.get((chain, o["token"]), contextlib.nullcontext()):  # none for the chain's own coin: no approve
        for to, sig, args, value in H.base_lock_calls(dep, o["token"], h, o["payout"], a["amount"], deadline, chain,
                                                      owner=key.address):
            rc = base_tx(chain, to, sig, args, value)
    stock.locked(o["id"])
    base_id = legs["counter"]["id"]
    log(NAME, f"locked {a['amount']} {o['token']} (base units) for cash_out {o['id']}: {rc['transactionHash']}")
    # 3. The seller's secret: take the alpha or TAO with both secrets, then pay the seller with them.
    sc = customer_secret(o, customer_deadline, "bittensor")
    if sc is None:
        log(NAME, f"no secret from the seller for {o['id']}: every lock goes back after its deadline")
        return
    if not reveal_confirmed(bt_id, sf, sc, customer_deadline):  # a keeper may have been first
        log(NAME, f"the seller's lock for {o['id']} ends too soon to reveal it: every lock goes back after its deadline")
        return
    deliver(bt_id)
    if not H.wait(lambda: H.bt_lock(dep, bt_id)["state"] == "delivered", 30, 1.0):
        log(NAME, f"the seller's lock for {o['id']} is not delivered yet; our keeper goes on trying")
    rc = pay_seller(o, base_id, sf, sc)
    if rc and rc["status_ok"]:
        log(NAME, f"paid the seller {a['amount']} {o['token']} (base units) for {o['id']}: {rc['transactionHash']}")
    if o.get("asset") == "tao":
        log(NAME, f"took the TAO for {o['id']}")
        return
    inventory.setdefault(netuid, set()).add(b32(o["stake_hotkey"]))
    log(NAME, f"took the alpha for {o['id']} (holds {held(netuid, b32(o['stake_hotkey'])) / RAO:.6f} alpha on that "
              "hotkey)")


def customer_deadline_of(o: dict, lid: bytes) -> int:
    """The deadline of the customer's lock `lid`, read again on its chain, as two nodes say, before our secret leaves: the lock
    must pay us what we quoted for, under the order's hash, in a final block, with time left to take it. RuntimeError if
    not, whatever the gateway says. One taken already is fine: both secrets are public then."""
    pay_in, on = o["kind"] == "pay_in", o["chain"] if o["kind"] == "pay_in" else "bittensor"

    def check() -> str | None:
        if pay_in:
            return H.check_base_lock(dep, lid, key.address, o["token"], o["amount"], b32(o["hashlock"]), late_s(on), chain=on)
        return H.check_bt_lock(dep, lid, H.want_bt(o), late_s(on))
    end = time.time() + H.plan(o)["max_customer_left"]
    while True:
        try:
            lk = H.base_lock(dep, lid, on, agree=True) if pay_in else H.bt_lock(dep, lid, agree=True)
            if lk["claimed_at"] if pay_in else lk["state"] in ("revealed", "delivered"):
                return lk["deadline"]
            err = check()
            if not err and H.wait_final(dep, on, lid, 60):
                err = check()  # once more: a reorg could have changed it meanwhile
                if not err:
                    return (H.base_lock(dep, lid, on, agree=True) if pay_in else H.bt_lock(dep, lid, agree=True))["deadline"]
            err = err or H.NotYet("the customer's lock is not final")
        except (RuntimeError, OSError, ValueError) as e:
            err = H.NotYet(f"the customer's lock can't be read: {e}")
        if not isinstance(err, H.NotYet) or time.time() >= end:
            raise RuntimeError(f"keeping our secret for {o['id']}: {err}")
        time.sleep(3 * START_RETRY_S)


def finish(o: dict) -> None:
    """Completes a trade of ours the customer has handed its secret for: after a restart, the fill's
    own thread is gone, but our secret is saved. Takes the customer's lock with both secrets, then
    completes ours for the customer (as anyone may). What the order says is checked as at a fill: the gateway could call
    any order released, and our secret for a lock that pays us nothing would open our own lock."""
    sc = b32(o["customer_secret"])
    o = as_quoted(o)
    if H.hash_of(sc) != b32(o["customer_hash"]):
        raise RuntimeError(f"keeping our secret for {o['id']}: the gateway's is not the customer's")
    a, chain, lg = o["award"], o["chain"], H.legs(dep, o)
    deadline = customer_deadline_of(o, lg["customer"]["id"])
    sf = my_secret(a["filler_hash"])
    if o["kind"] == "pay_in":
        base_id = lg["customer"]["id"]
        if not claim_confirmed(chain, base_id, sf, sc, deadline):
            log(NAME, f"could not claim the coin for {o['id']}; our lock goes back after its deadline")
            return
        try_tx("bittensor", dep["hashpayin"], H.REVEAL, (lg["counter"]["id"], sf, sc))
        deliver(lg["counter"]["id"])
    else:
        if not reveal_confirmed(lg["customer"]["id"], sf, sc, deadline):
            log(NAME, f"the seller's lock for {o['id']} ends too soon to reveal it; our lock goes back after its "
                      "deadline")
            return
        deliver(lg["customer"]["id"])
        pay_seller(o, lg["counter"]["id"], sf, sc)
    log(NAME, f"finished {o['kind']} {o['id']} with the customer's secret")


def set_uid(uid: int | None) -> None:
    global UID
    if uid != UID:
        log(NAME, f"miner UID {UID} -> {uid}" + ("" if uid is not None else ": not quoting until it has one"))
    UID = uid


def ensure_uid() -> int | None:
    """Its miner UID now. None: it must not quote."""
    uid = identity.quick_uid(key.address, UID)
    if uid is None:  # no quote from here on; whether it has another one, or none, is not decided in a hurry
        set_uid(None)
        uid = identity.uid_of(key.address)
    set_uid(uid)
    return uid


def watch_uid(looked) -> None:
    """Keeps UID as Bittensor has it, in a thread of its own: while a node is down a look takes up to a minute, and no order may
    wait for it. An answer that the UID is another's ends the quotes at once, no answer at all only after UID_OLD_S.
    `looked()` is called after the first look."""
    said = time.monotonic()
    while True:
        try:
            ensure_uid()
            said = time.monotonic()
        except (Exception, SystemExit) as e:
            log(NAME, f"UID check failed: {e}")
            if time.monotonic() - said > UID_OLD_S:
                set_uid(None)
        if looked:
            looked()
            looked = None
        time.sleep(UID_CHECK_S)


def ours(o: dict) -> bool:
    """Whether this filler's key won the order (the key that locks a pay-in, or pays a cash-out)."""
    a = o.get("award") or {}
    who = a.get("locker") if o["kind"] == "pay_in" else a.get("payer")
    return bool(who) and who.lower() == key.address.lower() and not str(a.get("by", "")).startswith("match:")


AGAIN_S = 60
broken: dict[str, float] = {}  # orders whose fill or finish ended in an error -> when one the customer released is finished anew


def run(job, o: dict) -> None:
    try:
        job(o)
    except Exception as e:
        log(NAME, f"{job.__name__} {o['id']} failed: {e}\n{traceback.format_exc()}")
        broken[o["id"]] = time.time() + AGAIN_S


def main() -> None:
    single_instance(STATE_DIR / f"{NAME}.lock")  # one process per filler key and secrets file
    SECRETS.get("0x")  # a secrets file that can't be read stops it here, not at its first quote
    stock.load()
    quoted.update(stock.rows)  # quoted before a restart: a second quote would promise its stock again
    tron = "".join(f", {c} {tron_b58(key.address)}" for c in OUTSIDE if is_tron(c))

    def looked() -> None:
        log(NAME, f"EVM {key.address}{tron}, mirror coldkey {hx(mirror)}, miner UID {UID} on subnet {identity.NETUID}, "
                  f"spread {SPREAD} bps on Gamma, {LIQUID_SPREAD} bps on alpha, TAO and sales, hash locks")
    # Its own keeper, for its own trades: completes locks with public secrets, refunds, even after a
    # restart and with no one else's keeper running. It sends with the same locks as the fills.
    own = Keeper(f"{NAME}-keeper", key, dep, only={key.address, hx(mirror)},
                 send_locks={"bittensor": send_lock["bt"], **{c: send_lock[c] for c in OUTSIDE}},
                 settings={k: v for k, v in (CONFIG.get("keeper") or {}).items() if k == "round_s"})
    threading.Thread(target=own.run, daemon=True).start()
    threading.Thread(target=watch_subnets, daemon=True).start()
    threading.Thread(target=watch_uid, args=(looked,), daemon=True).start()
    for c in list(unshown):
        threading.Thread(target=watch_finality, args=(c,), daemon=True).start()
    while True:
        time.sleep(0.3)
        try:
            serve_orders()
        except Exception as e:  # a failed gateway read (refused, timeout, an error page) must not end the loop
            log(NAME, f"reading the gateway's orders failed: {e}")


def made_ours(o: dict) -> bool:
    """Whether the gateway shows an order of ours past our own lock: what it took has left the balance."""
    return o["status"] not in ("open", "awarded", "locked")


def counter_lock_exists(o: dict) -> bool:
    """Whether our own lock for this order is already on its chain."""
    cid = H.legs(dep, o)["counter"]["id"]
    if o["kind"] == "pay_in":
        return H.bt_lock(dep, cid)["state"] != "none"
    return bool(H.base_lock(dep, cid, o["chain"])["exists"])


def not_locked_yet(o: dict) -> None:
    """Before a fill's first lock transaction: RuntimeError if our lock is there already. The gateway may show an order as
    awarded again, after a restart of ours say: a second fill would buy its alpha once more before its lock is refused."""
    if counter_lock_exists(o):
        stock.locked(o["id"])
        raise RuntimeError(f"not locking for {o['id']} again: our lock is there already")


def serve_orders() -> None:
    st, r = http("GET", gateway_url("/orders"))
    if st != 200:
        return
    stock.sweep({o["id"]: made_ours(o) for o in r["orders"] if o["status"] == "open" or ours(o) and o["status"] not in DONE})
    stock.lapse(AWARD_S)
    for o in r["orders"]:
        why = not_shown(o) if o["status"] == "open" and o["id"] not in quoted else None
        if why:
            if o["id"] not in unquoted:  # it is quoted after all if that ends within the gateway's quote window
                unquoted.add(o["id"])
                log(NAME, f"not quoting {o['kind']} {o['id']}: {why}")
        elif o["status"] == "open" and o["id"] not in quoted and UID is not None:
            quoted.add(o["id"])
            # each in its own thread: a quote reads the chain a few times, and on a public node
            # one slow quote must not hold the others past the quote window
            threading.Thread(target=quote_logged, args=(o,), daemon=True).start()
        elif o["status"] == "open" and o["id"] not in quoted | unquoted:
            unquoted.add(o["id"])
            log(NAME, f"not quoting {o['kind']} {o['id']}: no miner UID on subnet {identity.NETUID} so far")
        a = o.get("award")
        if not a or not ours(o):
            continue
        if o["id"] in handled and not (o["status"] == "released" and time.time() >= broken.get(o["id"], float("inf"))):
            continue
        fills = {"pay_in": fill_pay_in, "cash_out": fill_cash_out}
        job = fills.get(o["kind"]) if o["status"] == "awarded" else None
        if not job and o["status"] == "released":
            job = finish  # a trade whose fill thread is gone (a restart): our secret is saved
        if not job and o["status"] == "locked" and o["kind"] in fills:
            if counter_lock_exists(o):
                stock.locked(o["id"])
            else:
                job = fills[o["kind"]]  # the gateway took the customer's lock while we were away: lock now
        if job:
            handled.add(o["id"])
            broken.pop(o["id"], None)
            threading.Thread(target=run, args=(job, o), daemon=True).start()


if __name__ == "__main__":
    main()
