"""Which miner UID a filler has: a filler is a miner of the subnet, registered from its EVM key.

The UID has the EVM key's mapped account as its coldkey, so anyone can check on chain, with no signature and no list to
trust, that an EVM address quoting or locking belongs to a registered miner, and which UID.
"""

from __future__ import annotations

import time

from common import CONFIG

from chain import BT, eth_call, first_answer, mapped_account

METAGRAPH = "0x0000000000000000000000000000000000000802"
IDENTITY = CONFIG.get("identity", {})


NETUID = int(IDENTITY["netuid"])  # the subnet whose miners fill
REQUIRED = bool(IDENTITY.get("required", False))
_ok: dict[tuple[str, int], float] = {}  # (address, uid) -> when it was last checked good
TTL_S = 60


def coldkey_of_uid(uid: int, netuid: int = NETUID) -> bytes | None:
    return eth_call(METAGRAPH, "getColdkey(uint16,uint16)", (netuid, uid), ("bytes32",))


def miners(netuid: int = NETUID, ev=None) -> dict[bytes, int]:
    """Every UID's coldkey on the subnet -> its lowest UID, in one batch of reads. A read that fails
    raises (RuntimeError): an empty or partial list would drop miners. `ev`: the one node to ask, in batches of at most
    50 calls, as some nodes take no more."""
    n = (ev.call if ev else eth_call)(METAGRAPH, "getUidCount(uint16)", (netuid,), ("uint16",))
    if n is None:
        raise RuntimeError(f"could not read subnet {netuid}'s UID count")
    cks = (ev or BT).call_many([(METAGRAPH, "getColdkey(uint16,uint16)", (netuid, uid), ("bytes32",)) for uid in range(n)],
                               chunk=50 if ev else 100)
    if len(cks) != n or any(ck is None for ck in cks):
        raise RuntimeError(f"could not read every UID's coldkey on subnet {netuid}")
    out: dict[bytes, int] = {}
    for uid, ck in enumerate(cks):
        out.setdefault(ck, uid)
    return out


def uid_of(addr: str, netuid: int = NETUID) -> int | None:
    """The UID on the subnet whose coldkey is `addr`'s mapped account, or None."""
    return miners(netuid).get(mapped_account(addr))


def quick_uid(addr: str, known: int | None = None, netuid: int = NETUID) -> int | None:
    """uid_of as the first Bittensor node that answers has it; none of them is waited for long. `known`: the UID it had last.
    Then only that one is read, and None means that it is another's now. Raises if no node answers."""
    me = mapped_account(addr)

    def read(ev) -> int | None:
        ck = None if known is None else ev.call(METAGRAPH, "getColdkey(uint16,uint16)", (netuid, known), ("bytes32",))
        if ck is None:  # nothing known, or no such UID any more
            return miners(netuid, ev).get(me)
        return known if ck == me else None
    return first_answer("bittensor", read)


def check(addr: str, uid, netuid: int = NETUID) -> str | None:
    """Why `uid` is not a miner UID of `addr` on the subnet, or None. Closed: a read that fails is a
    "no" (and asked again next time); only a pass is kept, for a minute."""
    if uid is None:
        return f"no miner UID on subnet {netuid} given"
    key = (addr.lower(), int(uid))
    if time.time() - _ok.get(key, 0) < TTL_S:
        return None
    ck = coldkey_of_uid(int(uid), netuid)
    if ck is None:
        return f"could not read UID {uid} on subnet {netuid} now: try again"
    if ck != mapped_account(addr):
        return f"UID {uid} on subnet {netuid} is not this EVM key's miner"
    _ok[key] = time.time()
    return None
