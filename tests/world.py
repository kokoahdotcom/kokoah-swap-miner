"""A whole small world for the program's tests, on this machine only: a node for each chain with the mainnets' ids, a
gateway with orders, a copy of the program that uses them, and an encrypted key as btcli writes it."""

from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import support
from eth_abi import encode
from eth_account import Account
from fakenode import FakeNode

import chain as C
import tronaddr

ROOT = support.ROOT
PASSWORD = "a-test-password"
ESCROW, PAYIN, TREASURY = "0x" + "44" * 20, "0x" + "22" * 20, "0x" + "33" * 20
UID, HOTKEY = 3, b"\x44" * 32


def sel(sig: str) -> str:
    return "0x" + C.selector(sig).hex()


class Node(FakeNode):
    """A chain where everything is in order: `returns` answers a call by its selector (else 1), `wei` is every address's
    balance. Block n is stamped epoch + n x block_s."""

    def __init__(self, chain_id: int, head: int = 5_000):
        super().__init__(chain_id)
        self.head, self.final, self.wei, self.sent = head, head - 5, 10**26, []
        self.epoch = int(time.time()) - head
        self.returns: dict = {}
        self.no_logs = False  # it refuses to read logs, as some plans do
        self.httpd.handle_error = lambda *_: None  # a program stopped in the middle of an answer

    def answer(self, r: dict) -> dict:
        m, p, base = r["method"], r.get("params", []), {"jsonrpc": "2.0", "id": r.get("id")}
        if m == "eth_gasPrice":
            return {**base, "result": hex(10**10)}
        if m == "eth_maxPriorityFeePerGas":
            return {**base, "result": hex(10**9)}
        if m == "eth_getBalance":
            return {**base, "result": hex(self.wei)}
        if m == "state_getStorage":  # the TAO price: 250 USD, fed just now
            return {**base, "result": "0x" + struct.pack("<QQQ", 250 * 10**9, 250 * 10**9, self.head - 1).hex()}
        if m == "eth_getLogs" and self.no_logs:
            return {**base, "error": {"code": -32701, "message": "log reads need a paid plan"}}
        if m == "eth_sendRawTransaction":
            self.sent.append(p[0])
        if m == "eth_call":
            got = self.returns.get(p[0]["data"][:10], "0x" + f"{1:064x}")
            return {**base, "result": got(p[0]["data"]) if callable(got) else got}
        out = super().answer(r)
        if m == "eth_getBlockByNumber" and out.get("result"):
            at = int(self.epoch + int(out["result"]["number"], 16) * self.block_s)
            out["result"].update(baseFeePerGas="0x1", timestamp=hex(at))
        return out


class Gateway:
    """GET /orders answers `orders` (or `status`); the quotes posted are kept in `quotes`: (order id, body)."""

    def __init__(self):
        self.orders: list[dict] = []
        self.quotes: list[tuple[str, dict]] = []
        self.days: dict[str, dict] = {}
        self.status = 200
        gw = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _answer(self, status: int, out: dict) -> None:
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                if self.path.startswith("/days/"):
                    day = gw.days.get(self.path.split("/")[-1].removesuffix(".json"))
                    self._answer(200 if day else 404, day or {"error": "not found"})
                else:
                    self._answer(gw.status, {"orders": gw.orders} if gw.status == 200 else {"error": "not found"})

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                gw.quotes.append((self.path, body))
                self._answer(200, {"ok": True})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def word(x: int) -> str:
    return f"{x:064x}"


class World:
    """`deployed`: whether the contracts' addresses are in the program's config from the start (else open())."""

    def __init__(self, deployed: bool = True, head: int = 5_000):
        self.dir = Path(tempfile.mkdtemp(prefix="kokoah-swap-miner-world-"))
        self.program = self.dir / "program"
        shutil.copytree(ROOT, self.program, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", "out", "cache"))
        f = self.program / "miner.py"  # looks for the opening every half second, not every half minute
        f.write_text(f.read_text().replace("LOOK_S = 30 ", "LOOK_S = 0.5 "))
        self.cfg = json.loads((ROOT / "config" / "mainnet.json").read_text())
        self.gateway = Gateway()
        self.nodes = {"bittensor": Node(964, head), **{c: Node(v["chain_id"], head) for c, v in self.cfg["chains"].items()}}
        self.key = Account.create()
        self._answers()
        two = lambda c: [self.nodes[c].url, self.nodes[c].url.replace("127.0.0.1", "localhost")]  # noqa: E731
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            listen = f"127.0.0.1:{s.getsockname()[1]}"
        self.cfg["rpc_pacer"] = {"listen": listen, "upstream": two("bittensor")[0], "per_minute": 60_000}
        self.cfg["bittensor_rpc"] = f"http://{listen}"
        self.cfg["bittensor"]["rpc_fallbacks"] = two("bittensor")
        for c, v in self.cfg["chains"].items():
            v.update(rpc=two(c)[0], rpc_fallbacks=two(c)[1:])
            v.pop("log_rpcs", None)
            if "http" in v:
                v["http"] = two(c)[:1]
        self.cfg["gateway"]["url"] = self.gateway.url
        self.cfg["days_url"] = self.gateway.url + "/days/{day}.json"
        self.deployment = {
            "hashpayin": PAYIN, "treasury": TREASURY, "netuid": 39, "escrow": ESCROW, "from_block": 1,
            "chains": {c: {"escrow": ESCROW, "from_block": 1, "feeds": {},
                           "tokens": {"USDT": tronaddr.to_hex(v["usdt"])} if v.get("kind") == "tron" else
                           {**v["token_addresses"], v["native"]: "0x" + "00" * 20}} for c, v in self.cfg["chains"].items()}}
        self.cfg["deployment"] = None
        self.open() if deployed else self._write()
        self.wallets = self.dir / "wallets"
        self.key_file = self.wallets / "my-wallet" / "evmkeys" / "swap"
        self.key_file.parent.mkdir(parents=True)
        self.key_file.write_text(json.dumps(Account.encrypt(self.key.key, PASSWORD, iterations=2)))
        self.procs: list[subprocess.Popen] = []

    def _answers(self) -> None:
        now = int(time.time())
        mine = C.mapped_account(self.key.address).hex()
        coldkey = lambda data: "0x" + (mine if int(data[-64:], 16) == UID else word(9))  # noqa: E731
        feed = "0x" + encode(["uint80", "int256", "uint256", "uint256", "uint80"], [1, 10**8, now, now + 3_000, 1]).hex()
        zero = "0x" + word(0)
        for n in self.nodes.values():
            n.returns = {
                sel("getUidCount(uint16)"): "0x" + word(5), sel("getColdkey(uint16,uint16)"): coldkey,
                sel("getGlobalNetworkLimits()"): "0x" + "".join(map(word, [0, 0, 0, 0, 160, 140, 1, 0, 0, 0, 0, 0])),
                sel("isSubnetDissolving(uint16)"): zero, sel("getSubnetCapacityConfig(uint16)"): "0x" + word(1) * 16,
                sel("getAlphaPrice(uint16)"): "0x" + word(10**16), sel("getStake(bytes32,bytes32,uint256)"): "0x" + word(10**15),
                sel("simSwapTaoForAlpha(uint16,uint64)"): "0x" + word(78 * 10**9), sel("getMovingAlphaPrice(uint16)"): "0x" + word(10**16),
                sel("simSwapAlphaForTao(uint16,uint64)"): "0x" + word(10**9),
                sel("simMintGamma(uint16,uint64)"): "0x" + word(1) * 2 + word(10**10),
                sel("simMintGammaWithStake(uint16,uint64)"): "0x" + word(1) * 2 + word(10**10),
                sel("balanceOf(address)"): "0x" + word(10**30), sel("decimals()"): "0x" + word(8), sel("latestRoundData()"): feed,
                sel("isBlacklisted(address)"): zero, sel("isBlackListed(address)"): zero, sel("paused()"): zero,
                sel("basisPointsRate()"): zero, sel("locks(bytes32)"): "0x" + word(0) * 14}  # no such lock

    def _write(self) -> None:
        f = self.program / "config" / "mainnet.json"
        tmp = f.with_suffix(".new")
        tmp.write_text(json.dumps(self.cfg))
        os.replace(tmp, f)

    def open(self) -> None:
        """The update that brings the contracts' addresses."""
        self.cfg["deployment"] = self.deployment
        self._write()

    def env(self, **more: str) -> dict:
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("KOKOAH_", "BT_", "STATE_", "CREDENTIALS_"))}
        return {**keep, "HOME": str(self.dir), "BT_WALLET_PATH": str(self.wallets), "PYTHONDONTWRITEBYTECODE": "1", **more}

    def call(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.program / "miner.py"), *args], env=self.env(**env), capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=120)

    def start(self, *args: str, **env: str) -> "Running":
        p = Running([sys.executable, str(self.program / "miner.py"), *args], self.env(**env), self.dir / f"log{len(self.procs)}")
        self.procs.append(p)
        return p

    def close(self) -> None:
        for p in self.procs:
            p.stop()
        for n in (*self.nodes.values(), self.gateway):
            n.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class Running:
    def __init__(self, cmd: list[str], env: dict, log: Path):
        self.log = log
        with log.open("w") as f:
            self.p = subprocess.Popen(cmd, env={**env, "PYTHONUNBUFFERED": "1"}, stdin=subprocess.DEVNULL, stdout=f, stderr=f)

    def output(self) -> str:
        return self.log.read_text()

    def wait_for(self, what, timeout: float = 40) -> bool:
        """Until `what` is in the output (or, a function, is true); False if it ends or takes too long."""
        end = time.time() + timeout
        while time.time() < end:
            if what() if callable(what) else what in self.output():
                return True
            if self.p.poll() is not None:
                return False
            time.sleep(0.1)
        return False

    def stop(self) -> None:
        if self.p.poll() is None:
            self.p.terminate()
            self.p.wait(20)
