"""Checks a swap miner's set-up and says what is missing: its miner UID, its funds on each chain, its nodes and the
gateway. It only reads, and knows the key's address only. `miner.py check` runs it.

Each line is marked ok, to do (the swap miner can't work without it) or note. Exit 1 if anything is to do.
"""

from __future__ import annotations

import argparse
import sys
from decimal import Decimal

from common import CONFIG, gateway_url, http

import identity
from chain import BT, CHAIN_CONFIG, OUTSIDE, _peer, endpoints, h160_to_ss58, is_tron, quorum, tron_b58, tron_hex

found = {"ok": 0, "to do": 0, "note": 0}


def say(mark: str, text: str) -> None:
    found[mark] += 1
    print(f"  {mark:5}  {text}", flush=True)


def why(e: BaseException) -> str:
    return f"{type(e).__name__}: {str(e)[:120]}"


def amount(units: int, decimals: int) -> str:
    return f"{Decimal(units).scaleb(-decimals):,.6f}".rstrip("0").rstrip(".")


def answering(chain: str) -> tuple[int, int]:
    """(how many of the chain's nodes answer and serve it, how many there are)."""
    urls, good = endpoints(chain), 0
    for url in urls:
        try:
            _peer(chain, url)  # asks it which chain it serves
            good += 1
        except (OSError, RuntimeError, ValueError):
            pass
    return good, len(urls)


def uid(address: str) -> None:
    try:
        n = identity.uid_of(address)
    except (OSError, RuntimeError, ValueError) as e:
        say("to do", f"subnet {identity.NETUID}'s UIDs could not be read ({why(e)}): run the check again")
        return
    if n is None:
        say("to do", f"no miner UID on subnet {identity.NETUID} belongs to this key: register one from it (README.md, \"Register\")")
    else:
        say("ok", f"miner UID {n} on subnet {identity.NETUID}")


def nodes(chain: str) -> None:
    good, of = answering(chain)
    need = quorum(chain)
    say("ok" if good >= need else "to do", f"{chain}: {good} of {of} nodes answer (at least {need} must)")


def bittensor(address: str) -> bool:
    """Whether it holds TAO."""
    nodes("bittensor")
    try:
        wei = BT.balance_wei(address)
    except (OSError, RuntimeError, ValueError) as e:
        say("to do", f"bittensor: the balance could not be read ({why(e)})")
        return False
    say("ok" if wei else "to do", f"bittensor: {amount(wei, 18)} TAO" + ("" if wei else ": it pays for what buyers get, and for gas"))
    return bool(wei)


def outside(chain: str, address: str) -> bool:
    """Whether it can pay for transactions there."""
    nodes(chain)
    c, ev = CHAIN_CONFIG[chain], OUTSIDE[chain]
    tokens = {"USDT": tron_hex(c["usdt"])} if is_tron(chain) else c.get("token_addresses", {})
    try:
        gas = ev.balance_wei(address)
        held = ev.call_many([(t, "balanceOf(address)", (address,), ("uint256",)) for t in tokens.values()])
    except (OSError, RuntimeError, ValueError) as e:
        say("to do", f"{chain}: the balances could not be read ({why(e)})")
        return False
    coins = ", ".join(f"{amount(n or 0, c['tokens'][t])} {t}" for t, n in zip(tokens, held))
    text = f"{chain}: {amount(gas, c.get('native_decimals', 18))} {c['native']} for gas, {coins}"
    fill = c.get("fill_trx")  # Tron: what it must hold for the energy of one trade
    if fill:
        short = [f"{ {'pay_in': 'buys', 'cash_out': 'sales'}[k] } need {n} {c['native']}" for k, n in fill.items() if gas < n * 10**6]
        say("note" if short else "ok", text + (f". No quotes yet: {', '.join(short)}" if short else ""))
        return len(short) < len(fill)
    if not gas:
        say("note", f"{text}. No quotes there until it holds {c['native']}")
    elif not any(held):
        say("ok", f"{text}. It can fill buys there; a sale needs the coin it is paid in")
    else:
        say("ok", text)
    return bool(gas)


def gateway() -> None:
    try:
        st, _ = http("GET", gateway_url("/orders"), timeout=20)
    except (OSError, ValueError) as e:
        say("to do", f"the gateway {gateway_url('')} can't be reached ({why(e)}): does your firewall let this machine out?")
        return
    if st == 200 and not CONFIG.get("deployment"):
        say("to do", "Kokoah Swap is open, but this version has no contract addresses: update the program (README.md, \"Update\")")
    elif st == 200:
        say("ok", f"the gateway {gateway_url('')} answers")
    else:
        say("note", f"the gateway {gateway_url('')} isn't open yet (HTTP {st})")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--address", required=True)
    address = ap.parse_args().address
    tron = "".join(f", on Tron {tron_b58(address)}" for c in CHAIN_CONFIG if is_tron(c))
    say("ok", f"key: {address}{tron}; its Bittensor account: {h160_to_ss58(address)}")
    uid(address)
    bittensor(address)
    if not any([outside(c, address) for c in OUTSIDE]):  # each is checked
        say("to do", "no outside chain has gas yet: fund at least one")
    gateway()
    return 1 if found["to do"] else 0


if __name__ == "__main__":
    sys.exit(main())
