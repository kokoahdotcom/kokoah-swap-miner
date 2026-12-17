"""The network guard: which chains a config may sign on. The swap miner's engine runs it before anything else.

A config says its network in `network`:
  mainnet  what this program runs on: only with KOKOAH_SWAP_NETWORK=mainnet in the environment (miner.py sets it), and
           only with the mainnets' chain ids
  testnet  the public testnets: only their chain ids, and only the Bittensor testnet's node
  local    chains on this machine, as the tests use: every endpoint on 127.0.0.1, and only local dev chains' ids
Any other config is refused. Every chain id is required, so services/chain.py then checks that every
endpoint serves its configured id before its first use, and signs with that id, never the node's.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from chainids import BITTENSOR, BITTENSOR_LOCAL, OUTSIDE_MAINNETS as MAINNETS, TRON_NILE, bittensor_chain_id  # one place

TESTNETS = {11155111: "Ethereum Sepolia", 84532: "Base Sepolia", 421614: "Arbitrum Sepolia", 97: "BSC Testnet",
            TRON_NILE: "Tron Nile"}
LOCAL = {31337, 31338, 31339, 31340, 28545, 28546, 28547, 28548}
TESTNET_NODES = {"test.chain.opentensor.ai"}
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _stop(msg: str):
    raise SystemExit(f"network guard: {msg}")


def check(config: dict, args: list[str], source: str = "the config", service: bool = False) -> list[str]:
    """Refuse a config this run may not sign with; return the arguments without --mainnet. A service
    (`service`) takes no flag: KOKOAH_SWAP_NETWORK=mainnet alone lets it run on mainnet."""
    net, mainnet_flag = config.get("network"), "--mainnet" in args or service
    rest = [a for a in args if a != "--mainnet"]
    chains = config.get("chains", {})
    ids = {name: c.get("chain_id") for name, c in chains.items()}
    pacer = config.get("rpc_pacer") or {}
    bt_rpc, bt_ws, bt_id = config.get("bittensor_rpc", ""), config.get("bittensor_ws") or "", bittensor_chain_id(config)
    outside = [u for c in chains.values() for u in (c.get("rpc", ""), *c.get("rpc_fallbacks", ()), *c.get("log_rpcs", ()))]
    if net not in ("local", "testnet", "mainnet"):
        _stop(f"{source} must say its network (`network`: local, testnet or mainnet), not {net!r}")
    if "--mainnet" in args and net != "mainnet":
        _stop(f"--mainnet with a {net} config ({source})")
    if net == "local":
        hosts = {_host(u) for u in [bt_rpc, *outside, *([bt_ws] if bt_ws else []), *([pacer["upstream"]] if pacer else [])]}
        if not hosts <= LOOPBACK:
            _stop(f"a local config reaches past this machine: {sorted(hosts - LOOPBACK)}")
        wrong = {n: i for n, i in ids.items() if i not in LOCAL}
        if wrong or bt_id not in BITTENSOR_LOCAL:
            _stop(f"a local config may name only the local dev chains' ids ({sorted(LOCAL)}, and bittensor_chain_id "
                  f"{sorted(BITTENSOR_LOCAL)}): {wrong}, bittensor {bt_id}")
    elif net == "testnet":
        wrong = {n: i for n, i in ids.items() if i not in TESTNETS}
        if wrong:
            _stop(f"a testnet config names chain ids that are not the known testnets {sorted(TESTNETS)}: {wrong}")
        if bt_id != BITTENSOR["testnet"]:
            _stop(f"a testnet config needs bittensor_chain_id {BITTENSOR['testnet']} (the Bittensor testnet's EVM), not {bt_id}")
        via_pacer = bool(pacer) and bt_rpc.rstrip("/") == f"http://{pacer.get('listen')}" and \
            _host(pacer.get("upstream", "")) in TESTNET_NODES
        if not (via_pacer or _host(bt_rpc) in TESTNET_NODES):
            _stop(f"bittensor_rpc {bt_rpc} is neither the Bittensor testnet's node nor the pacer in front of it")
        if bt_ws and _host(bt_ws) not in TESTNET_NODES:
            _stop(f"bittensor_ws {bt_ws} is not the Bittensor testnet's node")
    else:
        if not mainnet_flag or os.environ.get("KOKOAH_SWAP_NETWORK") != "mainnet":
            _stop(f"{source} is a mainnet config: it runs only with --mainnet and KOKOAH_SWAP_NETWORK=mainnet"
                  + (" (a service: KOKOAH_SWAP_NETWORK=mainnet)" if service else ""))
        wrong = {n: i for n, i in ids.items() if i not in MAINNETS}
        if wrong or bt_id != BITTENSOR["mainnet"]:
            _stop(f"a mainnet config names chain ids that are not mainnets: {wrong}, bittensor {bt_id}")
    return rest
