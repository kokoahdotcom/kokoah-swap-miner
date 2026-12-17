"""Prices the parties and the validators agree on: each is read from a chain, at a block.

- TAO/USD: the Bittensor chain's own oracle, the price Gamma is minted at (SubtensorModule's
  TaoUsdPrice, read from storage). A price fed more than `bittensor.price_max_age_blocks` blocks
  before (300, Gamma's own limit) is refused.
- Any other coin: a Chainlink-style feed on the coin's own chain (`latestRoundData`), named in the
  deployment (`chains.<chain>.feeds.<coin>`), or else in the config. A price older than the coin's
  `feed_max_age_s` (else the chain's `price_max_age_s`) is refused. A stablecoin's feed that shows it
  more than `depeg_bps` (default 200) off 1 USD stops it. Only off mainnet may a stablecoin
  (`stablecoins`, default USDC, USDT and DAI) have no feed: it is then 1 USD; on a mainnet chain it is
  not traded without one. A coin that floats (ETH, BNB) with no feed has no price: never a fixed one.

A refused price stops quotes and orders in that coin, and the scorer leaves such trades unscored:
no price is better than a wrong one. Read at a block, every validator gets the same price. Tron can't
read a past block, so there a past trade in a stablecoin is valued at 1 USD; its live price still
comes from its feed.
"""

from __future__ import annotations

import struct
import time

from chainids import MAINNETS
from common import CONFIG

from chain import BT, CHAIN_CONFIG, OUTSIDE, is_tron, is_tron_address, tron_hex

# twox128("SubtensorModule") + twox128("TaoUsdPrice"): the storage key of the TAO/USD price, a
# struct of three little-endian u64s (accepted price, latest feed, block of the latest feed).
TAO_USD_KEY = "0x658faa385070e074c85bf6b568cf0555bea0656f32d46efc56c6d58db0c9a610"
STABLES = frozenset(CONFIG.get("stablecoins", ("USDC", "USDT", "DAI")))
DEPEG_BPS = CONFIG.get("depeg_bps", 200)
TAO_MAX_AGE_BLOCKS = CONFIG.get("bittensor", {}).get("price_max_age_blocks", 300)
MAX_AGE_S = CONFIG.get("price_max_age_s", 3600)
CACHE_S = 3.0
ROUND = ("uint80", "int256", "uint256", "uint256", "uint80")
_cache: dict = {}


class StalePrice(ValueError):
    """No price that can be trusted now: too old, never set, or not positive. Its text is ours, and an order refused
    for it shows the caller why."""
    public = True


def _cached(key, read):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_S:
        return hit[1]
    v = read()
    _cache[key] = (time.time(), v)
    return v


def _told(ev) -> bool:
    """Whether this thread reads the chain as several nodes gave it (chain.Evm.given): never a price kept from another read."""
    return getattr(ev, "told", False)


def tao_usd(block: int | None = None, fresh: bool = True) -> int:
    """USD per TAO, x 1e9 (Gamma's units), as the chain accepted it at `block` (default: now).
    fresh=False takes the last accepted price however old it is: for valuing an epoch's emission,
    where any price the chain agreed on beats none; never for pricing a trade."""
    def read() -> int:
        params = [TAO_USD_KEY]
        if block is not None:
            params.append(BT.rpc_result("chain_getBlockHash", [block]))
        raw = BT.rpc_result("state_getStorage", params)
        if not raw:
            raise StalePrice("TAO/USD was never fed")
        accepted, _feed, fed_at = struct.unpack("<QQQ", bytes.fromhex(raw[2:]))
        now = block if block is not None else BT.block_number()
        if not accepted or (fresh and now - fed_at > TAO_MAX_AGE_BLOCKS):
            raise StalePrice(f"TAO/USD was last fed {now - fed_at} blocks ago")
        return accepted
    return read() if block is not None or _told(BT) else _cached(("TAO", fresh), read)


def feed_of(dep: dict, chain: str, coin: str) -> str | None:
    """The coin's feed on `chain`: the deployment's, else the config's (`chains.<chain>.feeds`: Tron's deployment
    file names none, and a feed added to the config after a deployment counts too). A Tron feed may be its T… address."""
    f = (dep["chains"][chain].get("feeds") or {}).get(coin) or ((CHAIN_CONFIG.get(chain) or {}).get("feeds") or {}).get(coin)
    return tron_hex(f) if f and is_tron_address(f) else f


def max_age_s(chain: str, coin: str) -> int:
    """How old the coin's feed on `chain` may be: its own `feed_max_age_s` (a stablecoin's feed has a heartbeat of up
    to a day: it moves on a deviation, so an old price is still a price within that deviation), else the chain's
    `price_max_age_s`, else the config's."""
    c = CHAIN_CONFIG[chain]
    return int((c.get("feed_max_age_s") or {}).get(coin) or c.get("price_max_age_s", MAX_AGE_S))


def mainnet(chain: str) -> bool:
    return CHAIN_CONFIG.get(chain, {}).get("chain_id") in MAINNETS


def coin_usd6(dep: dict, chain: str, coin: str, block: int | None = None) -> int:
    """USD per whole coin, x 1e6, on `chain` at `block` (default: now). StalePrice if there is no
    price to trust (see the module's notes)."""
    if block is not None and coin in STABLES and is_tron(chain):
        # Tron's eth_call reads only the latest state, so a feed read "at a block" would give each validator the
        # price of the moment it reads: a stablecoin there is valued at 1 USD for a past trade. Live quotes and
        # orders (no block) read its feed, so a depeg still stops new trades.
        return 10**6
    feed = feed_of(dep, chain, coin)
    if not feed:
        if coin not in STABLES:
            raise StalePrice(f"no {coin} price feed on {chain}: a coin that floats is never priced at a fixed value")
        if mainnet(chain):  # a depeg must stop it: no feed, no trade
            raise StalePrice(f"no {coin} price feed on {chain}: on a mainnet a stablecoin trades only with its feed")
        return 10**6

    def read() -> int:
        ev = OUTSIDE[chain]
        dec = ev.call(feed, "decimals()", (), ("uint8",), block=block)
        r = ev.call(feed, "latestRoundData()", (), ROUND, block=block)
        if dec is None or r is None or r[1] <= 0:
            raise StalePrice(f"no {coin} price on {chain}")
        blk = ev.rpc_result("eth_getBlockByNumber", [hex(block) if block is not None else "latest", False])
        age = int(blk["timestamp"], 16) - r[3]
        if age > max_age_s(chain, coin):
            raise StalePrice(f"the {coin} price on {chain} is {age} s old")
        usd6 = r[1] * 10**6 // 10**dec
        if coin in STABLES and abs(usd6 - 10**6) * 10_000 > DEPEG_BPS * 10**6:
            raise StalePrice(f"{coin} on {chain} is off its peg: {usd6 / 10**6:.4f} USD")
        return usd6
    return read() if block is not None or _told(OUTSIDE[chain]) else _cached((chain, coin), read)
