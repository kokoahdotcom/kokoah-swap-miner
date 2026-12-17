"""Chain ids, in one place: Bittensor's EVM ids, the mainnets' ids, and where a config names Bittensor's chain id. The
network guard (scripts/lib/netguard.py), the chain access (chain.py) and the finality rules (hashlock.py) all read
them here, so they can't disagree.
"""

from __future__ import annotations

BITTENSOR = {"local": 42, "testnet": 945, "mainnet": 964}  # the Bittensor chain's EVM (the local Subtensor's: 42)
# Local configs reach only this machine (netguard), so 945 there is never the testnet.
BITTENSOR_LOCAL = frozenset({BITTENSOR["local"], BITTENSOR["testnet"]})
OUTSIDE_MAINNETS = {1: "Ethereum", 8453: "Base", 42161: "Arbitrum One", 56: "BNB Chain", 10: "OP Mainnet",
                    137: "Polygon", 43114: "Avalanche C-Chain", 728126428: "Tron"}  # Tron: its eth_chainId, the TVM's CHAINID
TRON_NILE = 3448148188  # Tron's Nile testnet (eth_chainId 0xcd8690dc)
MAINNETS = {**OUTSIDE_MAINNETS, BITTENSOR["mainnet"]: "Bittensor"}  # every chain id that is a mainnet

BITTENSOR_CHAIN_ID = "bittensor_chain_id"  # the config's key (top level): no other place names it


def bittensor_chain_id(config: dict) -> int | None:
    """Bittensor's EVM chain id as `config` names it, or None if it names none."""
    v = config.get(BITTENSOR_CHAIN_ID)
    return None if v is None else int(v)
