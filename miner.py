"""The swap miner program of Kokoah Swap (Bittensor subnet 39). README.md is the guide.

  uv run miner.py check  --evm-key my-wallet/swap                     is everything ready? Reads only, asks no password
  uv run miner.py run    --evm-key my-wallet/swap --spread-bps 50     quotes orders and fills those it wins
  uv run miner.py trades --evm-key my-wallet/swap --day 2026-12-21    the swaps it settled on a UTC day, as JSON rows

--evm-key names the key as btcli does (WALLET/NAME: ~/.bittensor/wallets/WALLET/evmkeys/NAME); --keystore FILE names its
file instead. `run` asks for the key's password, and keeps the unlocked key in memory only.

Until Kokoah Swap's contract addresses are in config/mainnet.json, `run` checks the set-up, says that Kokoah Swap isn't
open yet, and waits: it starts to quote by itself once an update brings the addresses.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "services"), str(ROOT / "scripts" / "lib")]
from minerkey import PASSWORD_ENV, KeyProblem, address_of, key_file, unlock  # noqa: E402

CONFIG = ROOT / "config" / "mainnet.json"
NODES = Path("/etc/kokoah-swap-miner/nodes.json")  # your own nodes, if you have any (README.md, "Nodes")
NAME = "swap-miner"
MAX_SPREAD_BPS = 200  # the gateway takes no worse quote
MIN_SPREAD_BPS = -200  # 2% more than the pool gives: below it is a slip of the hand, not a price
LOOK_S = 30  # while it waits for the opening: how often the config is read again
CHECK_S = 3600  # ... and the set-up checked again
NODE_FIELDS = {"rpc", "rpc_fallbacks", "log_rpcs", "http", "log_chunk", "log_max", "no_logs"}
BITTENSOR_FIELDS = {"rpc", "per_minute", "rpc_fallbacks", "log_chunk", "keeps_blocks"}


class Problem(Exception):
    """Something the miner has to put right; its text says what."""


def say(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} [{NAME}] {msg}", flush=True)


# ---------- the config, with the miner's own nodes ----------

def _right(chain: str, field: str, value) -> None:
    """Whether a field of the nodes file holds what it must: one address, a list of them, or a number."""
    if field in ("log_chunk", "keeps_blocks", "per_minute"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 1 or field != "per_minute" and value != int(value):
            raise Problem(f"your nodes file: {chain}.{field} takes a number from 1 on")
        return
    if field == "log_max":
        if not isinstance(value, dict) or any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in value.values()):
            raise Problem(f"your nodes file: {chain}.log_max takes the most blocks of logs a node gives at once: {{\"https://…\": 100}}")
        value = list(value)
    if isinstance(value, list) == (field == "rpc") or not value:
        raise Problem(f"your nodes file: {chain}.{field} takes " + ("one address" if field == "rpc" else "a list of addresses: [\"https://…\"]"))
    for u in value if isinstance(value, list) else [value]:
        p = urlsplit(u) if isinstance(u, str) else None
        if not p or not p.hostname or p.scheme != "https" and p.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise Problem(f"your nodes file: {chain}.{field} takes https:// addresses (or this machine's own)")


def with_nodes(cfg: dict, nodes: dict) -> dict:
    """The config with the miner's own nodes in the place of the public ones. Nothing else can be changed this way:
    not a contract, a coin or a limit."""
    cfg = json.loads(json.dumps(cfg))
    for chain, own in nodes.items():
        fields = BITTENSOR_FIELDS if chain == "bittensor" else NODE_FIELDS
        if chain == "rpc_keys":  # which node takes which key file (services/nodekeys.py)
            if not isinstance(own, dict):
                raise Problem("your nodes file: rpc_keys names each node's address and the file its key is in (README.md, \"Nodes\")")
            cfg["rpc_keys"] = {**cfg.get("rpc_keys", {}), **own}
            continue
        if chain != "bittensor" and chain not in cfg["chains"]:
            raise Problem(f"your nodes file: no chain {chain!r} (bittensor, {', '.join(cfg['chains'])})")
        if not isinstance(own, dict) or set(own) - fields:
            raise Problem(f"your nodes file: {chain} takes {', '.join(sorted(fields))}")
        for k, v in own.items():
            _right(chain, k, v)
        if chain != "bittensor":
            c = cfg["chains"][chain]
            limits = {"log_max": {**c.get("log_max", {}), **own.get("log_max", {})}, "no_logs": [*c.get("no_logs", ()), *own.get("no_logs", ())]}
            c.update({**own, **limits})  # what is known of the public ones still holds
            continue
        own = dict(own)
        if "rpc" in own:  # the pacer in front of Bittensor's node asks this one
            cfg["rpc_pacer"]["upstream"] = own.pop("rpc")
        if "per_minute" in own:
            cfg["rpc_pacer"]["per_minute"] = own.pop("per_minute")
        cfg["bittensor"].update(own)
    return cfg


def load(nodes: Path | None) -> dict:
    cfg = json.loads(CONFIG.read_text())
    f = nodes or (NODES if NODES.exists() else None)
    if not f:
        return cfg
    try:
        own = json.loads(f.read_text())
    except (OSError, ValueError) as e:
        raise Problem(f"your nodes file {f} can't be read ({type(e).__name__})") from None
    if not isinstance(own, dict):
        raise Problem(f"your nodes file {f} must be a JSON object")
    return with_nodes(cfg, own)


# ---------- the parts that run as processes of their own ----------

def environment(state: Path, cfg_file: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k != PASSWORD_ENV}
    return {**env, "KOKOAH_SWAP_NETWORK": "mainnet", "KOKOAH_SWAP_CONFIG": str(cfg_file), "KOKOAH_SWAP_UNIT_STATE": str(state),
            "PYTHONUNBUFFERED": "1"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_pacer(cfg: dict, env: dict, quiet: bool = False) -> subprocess.Popen:
    """The pacer: the one door to Bittensor's node, which keeps to what the node allows. It ends when this process does."""
    host, port = cfg["rpc_pacer"]["listen"].rsplit(":", 1)
    with contextlib.suppress(OSError), socket.create_connection((host, int(port)), timeout=1):
        raise Problem(f"another program is on {cfg['rpc_pacer']['listen']}, the pacer's address: is another swap miner running here?")
    p = subprocess.Popen([sys.executable, str(ROOT / "services" / "rpc_pacer.py"), "--exit-with-parent"], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL if quiet else None)
    for _ in range(150):
        if p.poll() is not None:
            break
        with contextlib.suppress(OSError), socket.create_connection((host, int(port)), timeout=1):
            return p
        time.sleep(0.1)
    p.kill()
    raise Problem(f"the pacer could not start on {cfg['rpc_pacer']['listen']}")


def helper(cfg: dict, script: str, *args: str, timeout: float = 900) -> int:
    """Runs one of services/ with a pacer and a state folder of its own, so it works beside a running swap miner."""
    with tempfile.TemporaryDirectory(prefix="kokoah-swap-miner-") as t:
        listen = f"127.0.0.1:{free_port()}"
        cfg = {**cfg, "bittensor_rpc": f"http://{listen}", "rpc_pacer": {**cfg["rpc_pacer"], "listen": listen}}
        f = Path(t) / "config.json"
        f.write_text(json.dumps(cfg))
        env = environment(Path(t) / "state", f)
        pacer = start_pacer(cfg, env, quiet=True)
        try:
            return subprocess.run([sys.executable, str(ROOT / "services" / script), *args], env=env, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            raise Problem("the nodes answered too slowly: try again later, or with other nodes (README.md, \"Nodes\")") from None
        finally:
            pacer.kill()
            pacer.wait()


# ---------- the commands ----------

def check(a) -> int:
    return helper(load(a.nodes), "setup_check.py", "--address", address_of(key_file(a.evm_key, a.keystore, a.wallet_path)))


def trades(a) -> int:
    cfg = load(a.nodes)
    if not cfg.get("deployment"):
        raise Problem("Kokoah Swap isn't open yet: there are no swaps to list")
    address = a.address or address_of(key_file(a.evm_key, a.keystore, a.wallet_path))
    return helper(cfg, "trades.py", "--address", address, "--day", a.day, *(x for c in a.chain or () for x in ("--chain", c)),
                  *(["--missing"] if a.missing else []), timeout=3600)


def state_dir() -> Path:
    """Where the swap miner keeps its state (its trades' secrets among it): the service's StateDirectory, or your home."""
    d = Path(os.environ.get("STATE_DIRECTORY", "").split(":")[0] or "~/.kokoah-swap-miner").expanduser()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def wait_until_open(a, address: str) -> dict:
    """The config, once it has the contracts' addresses. Until then: the set-up's check now and every hour."""
    checked = None
    while True:
        try:
            cfg = load(a.nodes)
        except (OSError, ValueError):  # an update is just being written
            time.sleep(LOOK_S)
            continue
        if cfg.get("deployment"):
            return cfg
        if checked is None or time.monotonic() - checked > CHECK_S:
            say("Kokoah Swap isn't open yet: this version has no contract addresses. Checking your set-up meanwhile")
            try:
                ready = helper(cfg, "setup_check.py", "--address", address) == 0
                say("your set-up is ready" if ready else "your set-up needs the lines marked \"to do\"")
            except Problem as e:
                say(str(e))
            checked = time.monotonic()
            say("waiting for the opening. The addresses come with an update of this program (README.md, \"Update\"), "
                "and it then starts by itself")
        time.sleep(LOOK_S)


def run(a) -> int:
    for what, bps in (("--spread-bps", a.spread_bps), ("--liquid-spread-bps", a.liquid_spread_bps)):
        if bps is not None and not MIN_SPREAD_BPS <= bps <= MAX_SPREAD_BPS:
            raise Problem(f"{what} is in hundredths of a percent, from {MIN_SPREAD_BPS} (2% more than the pool gives) to {MAX_SPREAD_BPS} "
                          f"(2% less), not {bps}")
    if not 0 <= a.min_order_usd <= 1_000:
        raise Problem(f"--min-order-usd is in USD, from 0 to 1,000, not {a.min_order_usd:g}")
    load(a.nodes)  # a nodes file that can't be used is said before the password is asked
    key = unlock(key_file(a.evm_key, a.keystore, a.wallet_path))
    say(f"the key {key.address} is unlocked")
    cfg = wait_until_open(a, key.address)
    state = state_dir()
    cfg_file = state / "config.json"
    cfg_file.write_text(json.dumps(cfg, indent=2))
    env = environment(state, cfg_file)
    pacer = start_pacer(cfg, env)

    def watch() -> None:
        pacer.wait()
        say("the pacer stopped, so the swap miner stops too")
        os._exit(1)
    threading.Thread(target=watch, daemon=True).start()
    os.environ.update(env)
    sys.argv = ["miner.py run", "--name", NAME, "--spread-bps", str(a.spread_bps),
                *(["--liquid-spread-bps", str(a.liquid_spread_bps)] if a.liquid_spread_bps is not None else []),
                *(["--min-order-usd", str(a.min_order_usd)] if a.min_order_usd else []),
                *(["--no-inventory"] if a.no_inventory else [])]
    import swap
    swap.use_key(key)
    import filler
    try:
        st, _ = filler.http("GET", filler.gateway_url("/orders"), timeout=20)
        if st != 200:
            say(f"the gateway isn't open yet (HTTP {st}): it quotes as soon as it opens")
    except (OSError, ValueError) as e:
        say(f"the gateway can't be reached now ({type(e).__name__}): it is asked again and again")
    filler.main()
    return 0


def day(text: str) -> str:
    try:
        if datetime.date.fromisoformat(text).isoformat() == text:
            return text
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("a day is YYYY-MM-DD, in UTC")


def main() -> int:
    ap = argparse.ArgumentParser(prog="miner.py", description="The swap miner program of Kokoah Swap. README.md is the guide.")
    sub = ap.add_subparsers(dest="command", required=True)
    for name, what in (("check", "check the key, its miner UID, its funds and the nodes; sends nothing and asks no password"),
                       ("run", "quote orders, and fill those it wins"),
                       ("trades", "print the swaps settled on a day, in the daily list's form")):
        p = sub.add_parser(name, help=what, description=what)
        p.add_argument("--evm-key", metavar="WALLET/NAME", help="the EVM key as btcli names it, as in my-wallet/swap")
        p.add_argument("--keystore", metavar="FILE", help="the encrypted key's file instead")
        p.add_argument("--wallet-path", metavar="DIR", help="where the wallets are (default: BT_WALLET_PATH, or ~/.bittensor/wallets)")
        p.add_argument("--nodes", type=Path, metavar="FILE", help=f"your own nodes (default: {NODES}, if it is there)")
        if name == "run":
            p.add_argument("--spread-bps", type=int, required=True,
                           help="your margin on Gamma buys against the pool's price after the fee, in hundredths of a percent: "
                                f"50 is 0.5%%; below 0 gives more than the pool; from {MIN_SPREAD_BPS} to {MAX_SPREAD_BPS}. The gas of the swap, "
                                "and what a Gamma lock holds in reserve, come off the quote besides; on a small order they come "
                                "first, and your margin shrinks. The best quote wins the order")
            p.add_argument("--liquid-spread-bps", type=int, help="the same on alpha and TAO buys, and on sales (default: --spread-bps)")
            p.add_argument("--min-order-usd", type=float, default=0, metavar="USD",
                           help="quote no order worth less (default: every order that can carry its gas)")
            p.add_argument("--no-inventory", action="store_true", help="deliver Gamma from TAO only, never from alpha you hold")
        if name == "trades":
            p.add_argument("--day", type=day, required=True, help="the UTC day of the swaps' outside locks, YYYY-MM-DD")
            p.add_argument("--address", help="the swap miner's EVM address, instead of its key")
            p.add_argument("--chain", action="append", help="only this chain (base, arbitrum, bsc, ethereum or tron); may be repeated")
            p.add_argument("--missing", action="store_true", help="only the swaps that Kokoah Swap's published list of that day lacks")
    a = ap.parse_args()
    try:
        return {"check": check, "run": run, "trades": trades}[a.command](a)
    except (Problem, KeyProblem) as e:
        print(f"swap miner: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
