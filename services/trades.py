"""The swaps a swap miner settled on one UTC day, in the form of Kokoah Swap's daily list, as a JSON list on stdout.
`miner.py trades` runs it. It reads the chains only, so it also works on another machine than the swap miner's.

A row: id (the trade's hash), filler (the swap miner's address), chain, lock_tx and claim_tx (the lock and the claim on
the outside chain), bittensor_lock_tx and bittensor_deliver_tx; on a chain with a network fee (Tron) also network_fee,
in the coin's base units: the config's fee at the coin's price now.

A swap belongs to the day of its outside lock, by that block's own time. It is listed if the swap miner was its filler
(a buy's outside lock pays it, a sale's is its own; on Bittensor the other way round), and if the claim and the delivery
came at most two hours after the day: validators take no later one.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import hashlock as H
import prices
from common import CONFIG, b32, http

from chain import CHAIN_CONFIG, _peer, chain_config, endpoints, mapped_account

SETTLE_S = 7200  # after the day's end: the last moment for a trade's claim and delivery
BEFORE_S = 6 * 3600  # a sale's Bittensor lock comes before its outside lock: looked for from this long before the day
FIRST_RETRY_S, RETRY_S = (1, 4), (1, 5, 20, 40)  # a node that fails is asked again after so long; longer once it has
# given some: then it is only at its limit


def note(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def first_block_at(dep: dict, chain: str, ts: int) -> int:
    """The chain's first block stamped at `ts` or later, from the contract's first block on; the one after its newest
    if there is none yet."""
    ev = H.evm(chain)
    lo, hi = H.start_block(dep, chain), ev.block_number() + 1
    while lo < hi:
        mid = (lo + hi) // 2
        if int(ev.rpc_result("eth_getBlockByNumber", [hex(mid), False])["timestamp"], 16) >= ts:
            hi = mid
        else:
            lo = mid + 1
    return lo


def logs(dep: dict, chain: str, topics: list, lo: int, hi: int) -> list[dict]:
    """The contract's logs in blocks lo..hi, as all the chain's nodes together have them, oldest first. Some public nodes no
    longer have the logs of a day or two ago, and say that there were none: so each is asked, and at least one must have
    answered for every block."""
    urls = endpoints(chain)
    if chain == "bittensor":  # its main node keeps an hour only: the archive nodes, if there are any
        urls = urls[1:] or urls
    else:
        urls = list(dict.fromkeys([*urls, *CHAIN_CONFIG[chain].get("log_rpcs", ())]))
    n = int(chain_config(chain).get("log_chunk", H.LOG_CHUNK))

    def read(url: str) -> tuple[list[dict], bool]:
        out: list[dict] = []
        for at in range(lo, hi + 1, n):
            q = {"address": H.contract(dep, chain), "fromBlock": hex(at), "toBlock": hex(min(hi, at + n - 1)), "topics": topics}
            for pause in (*(RETRY_S if at > lo else FIRST_RETRY_S), None):
                try:
                    r = _peer(chain, url).rpc("eth_getLogs", [q])
                    if not isinstance(r.get("result"), list):
                        raise RuntimeError(str(r.get("error"))[:120])
                    out += r["result"]
                    break
                except (OSError, RuntimeError, ValueError) as e:
                    if pause is None:
                        note(f"{chain}: {urlsplit(url).hostname} does not give these logs ({type(e).__name__}: {str(e)[:120]})")
                        return out, False
                    time.sleep(pause)
        return out, True

    with ThreadPoolExecutor(len(urls)) as pool:
        got = list(pool.map(read, urls))
    if not any(whole for _, whole in got):
        raise SystemExit(f"{chain}: no node gave the logs of these blocks: try again later, or with other nodes (README.md, \"Nodes\")")
    found = {(lg["transactionHash"].lower(), int(lg.get("logIndex") or "0x0", 16)): lg for out, _ in got for lg in out}
    return sorted(found.values(), key=lambda lg: (int(lg["blockNumber"], 16), int(lg.get("logIndex") or "0x0", 16)))


def words(lg: dict) -> list[str]:
    data = lg["data"][2:].lower()
    return [data[i:i + 64] for i in range(0, len(data), 64)]


def party(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def outside_trades(dep: dict, chain: str, me: str, start: int, end: int) -> dict[str, dict]:
    """Its claimed outside locks made in the day, by hashlock."""
    lo, hi, last = (first_block_at(dep, chain, t) for t in (start, end, end + SETTLE_S))
    note(f"{chain}: reading blocks {lo:,} to {max(lo, last - 1):,}")
    locks, out = {}, {}
    for lg in logs(dep, chain, [[H.LOCKED_BASE, H.CLAIMED]], lo, last - 1) if lo < last else ():
        topic, lid = lg["topics"][0].lower(), lg["topics"][1].lower()
        if topic == H.LOCKED_BASE and int(lg["blockNumber"], 16) < hi:
            payer, payee, w = party(lg["topics"][2]), party(lg["topics"][3]), words(lg)
            if me in (payer, payee):
                locks[lid] = {"id": "0x" + w[3], "chain": chain, "lock_tx": lg["transactionHash"].lower(), "token": "0x" + w[0][-40:],
                              "kind": "pay_in" if payee == me else "cash_out"}
        elif topic == H.CLAIMED and lid in locks:
            out[locks[lid]["id"]] = {**locks[lid], "claim_tx": lg["transactionHash"].lower()}
    return out


def network_fee(dep: dict, t: dict) -> int:
    """What the trade paid its filler for the chain's energy, in the coin's base units; 0 on a chain without such a fee."""
    coin = H.symbol_of(dep, t["token"], t["chain"])
    try:
        return H.network_fee(t["chain"], coin, t["kind"])
    except prices.StalePrice as e:  # a stablecoin: as 1 USD
        note(f"{e}: its network fee is taken at 1 USD")
        return H.network_fee_usd6(t["chain"], t["kind"]) * 10 ** H.decimals(t["chain"], coin) // 10**6


def settled(dep: dict, me: str, trades: dict[str, dict], start: int, end: int) -> list[dict]:
    """The rows of those whose Bittensor lock was delivered, in the order of their outside locks."""
    lo, last = first_block_at(dep, "bittensor", start - BEFORE_S), first_block_at(dep, "bittensor", end + SETTLE_S)
    note(f"bittensor: reading blocks {lo:,} to {last - 1:,}")
    locks, delivered, coldkey = {}, {}, mapped_account(me)
    for lg in logs(dep, "bittensor", [[H.LOCKED_BT, H.DELIVERED_BT]], lo, last - 1):
        lid = lg["topics"][1].lower()
        if lg["topics"][0].lower() == H.DELIVERED_BT:
            delivered[lid] = lg["transactionHash"].lower()
        elif "0x" + words(lg)[2] in trades:
            locks.setdefault("0x" + words(lg)[2], []).append((lid, party(lg["topics"][2]), lg["transactionHash"].lower()))
    rows = []
    for h, t in trades.items():
        for lid, locker, tx in locks.get(h, ()):
            # in a buy its own lock; in a sale the seller's, which must pay the swap miner's account
            mine = locker == me if t["kind"] == "pay_in" else b32(H.bt_lock(dep, b32(lid))["coldkey"]) == coldkey
            if not mine or lid not in delivered:
                continue
            row = {"id": h, "filler": me, "chain": t["chain"], "lock_tx": t["lock_tx"], "claim_tx": t["claim_tx"],
                   "bittensor_lock_tx": tx, "bittensor_deliver_tx": delivered[lid]}
            fee = network_fee(dep, t)
            rows.append({**row, **({"network_fee": str(fee)} if fee else {})})
            break
    return rows


def listed(day: str) -> set[str] | None:
    """The trades in Kokoah Swap's published list of the day; None if it is not out."""
    st, doc = http("GET", CONFIG["days_url"].format(day=day))
    return {str(t["id"]).lower() for t in doc["trades"]} if st == 200 else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--address", required=True)
    ap.add_argument("--day", required=True)
    ap.add_argument("--chain", action="append")
    ap.add_argument("--missing", action="store_true")
    a = ap.parse_args()
    me = a.address.lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", me):
        raise SystemExit(f"not an EVM address (0x and 40 hex digits): {a.address}")
    start = int(datetime.datetime.fromisoformat(a.day).replace(tzinfo=datetime.timezone.utc).timestamp())
    end = start + 86_400
    if time.time() < end + SETTLE_S:
        note("this day's swaps can still settle until two hours after it ends: the list below may grow")
    with contextlib.redirect_stdout(sys.stderr):  # what the chain access says goes there: stdout is the JSON only
        dep = H.deployment()
        chains = a.chain or list(dep["chains"])
        if unknown := set(chains) - set(dep["chains"]):
            raise SystemExit(f"no chain {', '.join(sorted(unknown))}: {', '.join(dep['chains'])}")
        trades = {h: t for c in chains for h, t in outside_trades(dep, c, me, start, end).items()}
        rows = settled(dep, me, trades, start, end) if trades else []
        if a.missing:
            have = listed(a.day)
            if have is None:
                raise SystemExit(f"Kokoah Swap's list of {a.day} is not out yet: it comes about two hours after the day ends")
            rows = [r for r in rows if r["id"] not in have]
    print(json.dumps(rows, indent=2))
    note(f"{len(rows)} swaps")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError) as e:
        sys.exit(f"the chains could not be read just now ({type(e).__name__}: {str(e)[:200]}): try again")
