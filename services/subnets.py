"""Whether a subnet's alpha is safe to lock now. Read-only: it sends no transactions.

Locked alpha leaves HashPayIn with a stake transfer to another coldkey: to the buyer or the filler
when the trade completes, or back to the locker on a refund. Two things outside the service can
stop that:
- the subnet's owner, or root, turns stake transfers off. The alpha then waits in the contract
  until they are on again;
- the subnet is dissolved, by root, or pruned when someone registers a new subnet while the chain
  is at its subnet limit (the subnet with the lowest moving price that is past its immunity goes).
  The contract's alpha then turns into TAO that no lock can reach.

So the gateway takes no alpha order, and no party locks alpha, on a subnet that has transfers off,
is being dissolved, or is among the next few subnets a registration could prune. TAO trades and
Gamma bought with TAO are not affected.
"""

from __future__ import annotations

import time

from common import CONFIG
from chain import ALPHA, BT, SUBNET, ask

CFG = CONFIG.get("subnets", {})
REGISTRATIONS = CFG.get("watch_registrations", 1)  # watch when this many registrations reach the limit
LOWEST = CFG.get("watch_lowest", 3)  # how many of the cheapest subnets past immunity to keep off
CACHE_S = CFG.get("cache_s", 12)
LIMITS = ("uint16", "uint16", "uint64", "uint64", "uint16", "uint16", "uint64", "uint64", "uint64", "uint64",
          "uint64", "uint16")
CAPACITY = ("uint16",) * 8 + ("bool", "bool", "uint16", "uint8")
_watch = {"t": 0.0, "set": frozenset()}


def prune_order(rows: list[tuple], now: int, immunity: int) -> list[int]:
    """The order in which registrations would prune: subnets past immunity, cheapest moving price
    first, the earliest registered first on a tie (as subtensor's get_network_to_prune).
    rows: (netuid, mechanism, registered_at, moving_price)."""
    live = [(price, reg, n) for n, mech, reg, price in rows if mech and now >= reg + immunity]
    return [n for _, _, n in sorted(live)]


def prune_watch(age: float = CACHE_S) -> frozenset[int]:
    """Subnets the next registrations could dissolve: empty unless the chain is within
    REGISTRATIONS of its subnet limit (then it takes three reads of every subnet). Kept, and read again
    once older than `age`."""
    if time.time() - _watch["t"] < age:
        return _watch["set"]
    lim = BT.call(SUBNET, "getGlobalNetworkLimits()", (), LIMITS)
    limit, total, immunity = lim[4], lim[5], lim[6]
    watch: frozenset[int] = frozenset()
    if total - 1 + REGISTRATIONS >= limit:  # `total` counts the root network
        ids = list(range(1, limit + 32))
        got = BT.call_many([(ALPHA, "getSubnetMechanism(uint16)", (n,), ("uint16",)) for n in ids]
                           + [(SUBNET, "getNetworkRegistrationBlock(uint16)", (n,), ("uint64",)) for n in ids]
                           + [(ALPHA, "getMovingAlphaPrice(uint16)", (n,), ("uint256",)) for n in ids])
        k = len(ids)
        rows = [(n, got[i] or 0, got[k + i] or 0, got[2 * k + i] or 0) for i, n in enumerate(ids)]
        watch = frozenset(prune_order(rows, BT.block_number(), immunity)[:LOWEST])
    _watch.update(t=time.time(), set=watch)
    return watch


def alpha_risk(netuid: int, age: float = CACHE_S) -> str | None:
    """Why alpha of the subnet should not be locked now, or None. `age`: prune_watch's."""
    mech, dissolving, cap = BT.call_many([
        (ALPHA, "getSubnetMechanism(uint16)", (netuid,), ("uint16",)),
        (SUBNET, "isSubnetDissolving(uint16)", (netuid,), ("bool",)),
        (SUBNET, "getSubnetCapacityConfig(uint16)", (netuid,), CAPACITY)])
    if not mech:
        return f"subnet {netuid} has no alpha pool"
    if dissolving:
        return f"subnet {netuid} is being dissolved"
    if cap is None or not cap[9]:
        return f"subnet {netuid} has stake transfers off: alpha could not leave the contract"
    if netuid in prune_watch(age):
        return f"subnet {netuid} could be dissolved by the next subnet registration"
    return None


def risk_asks(netuid: int) -> list[tuple[str, list]]:
    """What alpha_risk reads of the subnet, for chain.Evm.ahead."""
    return [ask(ALPHA, "getSubnetMechanism(uint16)", (netuid,)), ask(SUBNET, "isSubnetDissolving(uint16)", (netuid,)),
            ask(SUBNET, "getSubnetCapacityConfig(uint16)", (netuid,)), ask(SUBNET, "getGlobalNetworkLimits()")]


def alpha_risks(netuids: list[int]) -> dict[int, str | None]:
    """alpha_risk for many subnets, in a few batched requests."""
    if not netuids:
        return {}
    got = BT.call_many([c for n in netuids for c in (
        (ALPHA, "getSubnetMechanism(uint16)", (n,), ("uint16",)),
        (SUBNET, "isSubnetDissolving(uint16)", (n,), ("bool",)),
        (SUBNET, "getSubnetCapacityConfig(uint16)", (n,), CAPACITY))])
    watch, out = prune_watch(), {}
    for i, n in enumerate(netuids):
        mech, dissolving, cap = got[3 * i:3 * i + 3]
        out[n] = (f"subnet {n} has no alpha pool" if not mech else
                  f"subnet {n} is being dissolved" if dissolving else
                  f"subnet {n} has stake transfers off: alpha could not leave the contract" if cap is None or not cap[9] else
                  f"subnet {n} could be dissolved by the next subnet registration" if n in watch else None)
    return out


def uses_alpha(o: dict) -> bool:
    """Whether an order locks alpha: a cash-out of alpha, or a pay-in of alpha or of Gamma made
    from alpha (a filler's inventory, or a matched seller)."""
    if o["kind"] == "cash_out":
        return o.get("asset", "alpha") == "alpha"
    a = o.get("award")
    return a["lock_kind"] in ("alpha", "alpha_to_gamma") if a else o.get("want") == "alpha"


def order_risk(o: dict, age: float = CACHE_S) -> str | None:
    return alpha_risk(o["netuid"], age) if uses_alpha(o) else None
