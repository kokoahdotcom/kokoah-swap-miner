"""What the swap miner's engine (services/filler.py) takes from here: access to Bittensor, and its key.

The key is the one miner.py unlocked in this process (services/minerkey.py). There is no other way to a key here: none
is read from a plain file, and none is ever made."""

from __future__ import annotations

from chain import (ALPHA, BT, OUTSIDE, STAKING, WEI_PER_RAO, eth_call, mapped_account, sim_mint_gamma,  # noqa: F401
                   sim_mint_gamma_with_stake, sim_sell_alpha, stake_of)

_key = None


def use_key(account) -> None:
    """Sets the unlocked key (miner.py)."""
    global _key
    _key = account


def evm_key(name: str):
    if _key is None:
        raise SystemExit("no key is unlocked: start the swap miner with miner.py run")
    return _key
