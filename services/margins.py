"""Halt margins: how long, at least, a filler's lock must outlive the customer's on each chain.

Once the filler takes the customer's lock (publishing both secrets), anyone has the margin to
complete the filler's lock on the other chain for the customer, through a halt of that chain or
blocks stuffed to keep the call out. A failed trade's lock waits this long; a normal trade settles
in minutes. A chain is judged by the id its node reports (eth_chainId), never by its name in the
config, and the check fails closed: every chain that is not a known local or test chain needs a
mainnet margin, the largest for a chain not in the table.

No network and no third-party imports here: hashlock reads the nodes and calls these.
"""

from __future__ import annotations

from chainids import BITTENSOR, BITTENSOR_LOCAL, TRON_NILE

# The least margin, by chain id, with the reason for it.
HALT_MARGIN_S = {
    964: 24 * 3600,  # Bittensor: past upgrade stalls lasted hours; stuffing 24 h is 7,200 full blocks
    8453: 12 * 3600,  # Base: outages of 30-45 min; after 12 h a transaction is forced in through Ethereum
    42161: 24 * 3600,  # Arbitrum: worst outage about 7 h (2022); force inclusion through Ethereum takes 24 h
    56: 12 * 3600,  # BNB Chain: its validators halted it for about 8 h in 2022 (a bridge exploit)
    # Tron: delegated proof of stake like BNB Chain, 27 elected block producers; a halt or a censoring
    # majority of them is ended by them, not forced through another chain, so the same 12 h
    728126428: 12 * 3600,
    # Ethereum: no halt since the merge, and stuffing blocks for an hour costs more than any trade. But a fault in its
    # most used client, or an upgrade gone wrong, could stop it for hours, and Base is given 12 h though it leans on it
    1: 12 * 3600,
}
UNKNOWN_MARGIN_S = max(HALT_MARGIN_S.values())  # any other chain that is not a local or test chain

# Local and test chains, where the config's own margin stands. For Bittensor only: the local
# Subtensor chain (42, also LUKSO's mainnet id) and Bittensor testnet (945). For the outside chains
# only: the anvils of the local configs, and Base Sepolia, Arbitrum Sepolia, BSC testnet, Sepolia, Tron Nile.
BITTENSOR_TEST_IDS = BITTENSOR_LOCAL | {BITTENSOR["testnet"]}  # chainids.py
OUTSIDE_TEST_IDS = frozenset({31337, 31338, 31339, 31340, 28545, 28546, 28547, 28548, 84532, 421614, 97, 11155111,
                              TRON_NILE})

MAX_LIFE_S = 7 * 86_400  # MAX_LIFE of HashPayIn, HashEscrow and TronEscrow: no lock on any chain may last longer
CLOCK_SLACK_S = 3600  # kept free under MAX_LIFE: an outside chain's clock and Bittensor's may differ


def least_margin(chain_id: int, bittensor: bool) -> int:
    """The least margin_s for the chain whose node reports `chain_id`: as Bittensor, or as an
    outside chain."""
    test = BITTENSOR_TEST_IDS if bittensor else OUTSIDE_TEST_IDS
    return 0 if chain_id in test else HALT_MARGIN_S.get(chain_id, UNKNOWN_MARGIN_S)


def name_problems(outside_names) -> list[str]:
    """Outside chains the config may not name: "bittensor" would hide the Bittensor chain's own checks."""
    return ["chains: an outside chain may not be named bittensor"] if "bittensor" in outside_names else []


def chain_problems(bittensor: tuple[int | None, int, int], outside: dict[str, tuple[int | None, int, int]]) -> list[str]:
    """What stops trading on these chains. Each chain is (the config's chain_id, the id its node
    reports, its margin_s); Bittensor's chain_id may be left out of the config, an outside chain's
    may not. A node that is not the chain the config names, or a margin under the least for the
    chain the node is, stops it."""
    out = name_problems(outside)
    for name, (want, node, margin) in (("bittensor", bittensor), *outside.items()):
        if want is None and name != "bittensor":
            out.append(f"{name}: the config gives no chain_id (its node is chain {node})")
        elif want is not None and want != node:
            out.append(f"{name}: the config says chain {want}, its node is chain {node}")
        least = least_margin(node, name == "bittensor")
        if margin < least:
            out.append(f"{name}: margin_s {margin} is under {least} s, the least on chain {node} (margins.HALT_MARGIN_S)")
    return out


def life_problems(longest: dict[str, int]) -> list[str]:
    """Locks on any chain (by what they are for) that could be asked to last over MAX_LIFE less the
    clock slack: the contract would refuse them."""
    most = MAX_LIFE_S - CLOCK_SLACK_S
    return [f"{what}: may have to last {s} s, over {most} s (the contracts' MAX_LIFE less an hour)"
            for what, s in longest.items() if s > most]
