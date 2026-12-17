"""Checks that the contracts this program uses are the ones whose sources are here.

  cd contracts && forge build --ast && cd ..        Foundry (https://getfoundry.sh): builds them with foundry.toml's settings
  uv run contracts/verify.py

For each chain in config/mainnet.json it reads the code at the contract's address and compares it, byte for byte, with
the code built here. Only the values a contract was given at its deployment may differ (its immutables): those are
printed, for you to read. Reads only. Exit 1 if any contract differs or can't be read.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE.parent / "config" / "mainnet.json"


def built(name: str) -> tuple[bytes, dict[str, list[dict]], dict[str, str]]:
    """The contract's built code (its immutables zero), where its immutables go in it, and their names."""
    f = HERE / "out" / f"{name}.sol" / f"{name}.json"
    if not f.exists():
        raise SystemExit(f"{f} is not there: run `forge build --ast` in contracts/ first")
    d = json.loads(f.read_text())
    names = {str(n["id"]): n["name"] for c in d["ast"]["nodes"] if c.get("name") == name for n in c["nodes"]
             if n.get("mutability") == "immutable"} if d.get("ast") else {}
    code = d["deployedBytecode"]
    return bytes.fromhex(code["object"].removeprefix("0x")), code.get("immutableReferences") or {}, names


def compare(code: bytes, want: bytes, places: dict[str, list[dict]], names: dict[str, str]) -> tuple[bool, dict[str, str]]:
    """Whether `code` is `want` but for its immutables, and these, as hex."""
    values, rest = {}, bytearray(code)
    if len(code) != len(want):
        return False, {}
    for ident, refs in places.items():
        seen = {code[r["start"]:r["start"] + r["length"]] for r in refs}
        if len(seen) != 1:  # one value, at each place it is used
            return False, {}
        values[names.get(ident, ident)] = "0x" + seen.pop().hex()
        for r in refs:
            rest[r["start"]:r["start"] + r["length"]] = bytes(r["length"])
    return bytes(rest) == want, values


def code_at(url: str, address: str) -> bytes:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_getCode", "params": [address, "latest"]}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json", "User-Agent": "json-client/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return bytes.fromhex(json.loads(r.read())["result"].removeprefix("0x"))


def main(cfg: dict) -> int:
    dep = cfg.get("deployment")
    if not dep:
        print("no contract addresses yet: they come with an update of this program, before Kokoah Swap opens")
        return 0
    jobs = [("bittensor", "HashPayIn", dep["hashpayin"], [cfg["rpc_pacer"]["upstream"], *cfg["bittensor"].get("rpc_fallbacks", ())])]
    for chain, c in dep["chains"].items():
        own = cfg["chains"][chain]
        jobs.append((chain, "TronEscrow" if own.get("kind") == "tron" else "HashEscrow", c["escrow"], [own["rpc"], *own.get("rpc_fallbacks", ())]))
    bad = 0
    for chain, name, address, urls in jobs:
        want, places, names = built(name)
        code, error = None, ""
        for url in urls:
            try:
                code = code_at(url, address)
                break
            except (OSError, ValueError, KeyError, AttributeError) as e:
                error = type(e).__name__
        same, values = compare(code, want, places, names) if code else (False, {})
        bad += not same
        print(f"{chain}: {name} {address}: " + ("the same code; " + ", ".join(f"{k} {v}" for k, v in values.items()) if same else
              "DIFFERENT CODE" if code else f"could not be read ({error or 'no code there'})"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(json.loads(CONFIG.read_text())))
