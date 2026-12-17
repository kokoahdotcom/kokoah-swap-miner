"""Shared pieces of the swap miner's engine: its config and state, files written whole, and signed requests."""

from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path

import nodekeys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

CONFIG_FILE = Path(os.environ.get("KOKOAH_SWAP_CONFIG") or ROOT / "config" / "mainnet.json")  # miner.py names it
CONFIG = json.loads(CONFIG_FILE.read_text())
if _bad := nodekeys.problems(CONFIG):
    raise SystemExit("; ".join(_bad))
NODE_KEYS = CONFIG.get("rpc_keys") or {}
# A node that can only be asked with a key is no endpoint while there is none.
CONFIG, _unkeyed = nodekeys.without(CONFIG, lambda u: nodekeys.PLACE in u and not nodekeys.read(nodekeys.entry(NODE_KEYS, u)["file"]))
for _u in _unkeyed:
    print(f"[rpc] no key for {_u}: going on without this node", file=sys.stderr, flush=True)
# The program's own state: the secrets of its trades, what it has promised, how far its keeper has read
STATE_DIR = RECORD_DIR = Path(os.environ.get("KOKOAH_SWAP_UNIT_STATE") or "~/.kokoah-swap-miner").expanduser()  # miner.py names it


def private_dir(path: Path) -> Path:
    """`path` as a folder only its owner can open (mode 700): made if missing, and set again at every
    start, so a folder made earlier with a wider mode is closed too."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def create_private(path: Path, data: bytes) -> bool:
    """Writes `data` to a new file only its owner can read (mode 600), all of it or nothing: a new
    temporary file is made exclusively with mode 600 (never readable by others, whatever the umask),
    written and synced, then linked into place. False if `path` exists already: it is left as it is,
    so two processes making the same key end with one."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        tmp.unlink(missing_ok=True)


class StateError(RuntimeError):
    """A state file that exists but can't be read, nor its last good copy: the service stops rather
    than start empty and then overwrite what it could not read."""


class NodeError(RuntimeError):
    """A chain read that no endpoint answered: the nodes' own trouble, which says nothing about the chain. Read it
    again later; a service asked for something then says so (a 502 or 503), never a fault of the caller's."""


def _fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def node_request(url: str, data: bytes) -> urllib.request.Request:
    """The POST to a node, as every service makes it: the usual headers, the pacer's token, the node's key."""
    return nodekeys.request(url, data, request_headers(url), NODE_KEYS)


MAIN_PATH = "/main"  # the pacer's answers from its first node only (services/rpc_pacer.py)


def main_node(config: dict) -> str:
    """Bittensor's main endpoint where nodes that agree are counted: one node, always the same. A pacer with spares may
    answer from one that is asked as a fallback too, so it is asked for its first node alone."""
    rpc, pacer = config["bittensor_rpc"], config.get("rpc_pacer") or {}
    return f"{rpc.rstrip('/')}{MAIN_PATH}" if pacer.get("spares") and rpc.rstrip("/") == f"http://{pacer.get('listen')}" else rpc


def request_headers(url: str) -> dict:
    """The request headers for `url`: to the deployment's own rpc pacer, with its token."""
    pacer = CONFIG.get("rpc_pacer") or {}
    if url.rstrip("/").removesuffix(MAIN_PATH) != f"http://{pacer.get('listen', '127.0.0.1:38945')}" or not pacer:
        return HEADERS
    import rpc_pacer
    return {**HEADERS, "Authorization": f"Bearer {rpc_pacer.token()}"}


def save_json(path: Path, obj, indent: int | None = None, mode: int = 0o600) -> None:
    """Writes `obj` as JSON to `path`, all of it or nothing, and on disk when this returns: a new file is written and
    synced, the file it replaces stays as `<path>.bak`, then the new one is moved into place and the folder synced. A
    crash leaves the old file or the new one."""
    save_bytes(path, json.dumps(obj, indent=indent).encode(), mode)


def save_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """save_json for text already made."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        bak = path.with_name(path.name + ".bak")
        if path.exists():  # the last good copy: a second name for the file being replaced
            bak.unlink(missing_ok=True)
            os.link(path, bak)
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def load_json(path: Path, default):
    """What save_json wrote to `path`, or `default` if there is no such file. A file that can't be
    read (cut off, not JSON) is replaced by its last good copy (`<path>.bak`); if there is none
    either, StateError: never `default`, which the next save would write over every entry."""
    bad = []
    for f in (path, path.with_name(path.name + ".bak")):
        try:
            v = json.loads(f.read_bytes())
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            bad.append(f"{f.name}: {type(e).__name__}")
            continue
        if bad:
            log("state", f"{path} could not be read ({bad[0]}): using its last good copy {f.name}")
        return v
    if bad:
        raise StateError(f"{path} can't be read ({'; '.join(bad)}): fix or move it away by hand; not starting "
                         "empty over it")
    return default


_held: list[int] = []


def single_instance(path: Path) -> None:
    """Holds an exclusive lock on `path` while the process lives: a second process of the same
    service (which would write the same state files) stops at once."""
    import fcntl
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise SystemExit(f"already running: another process holds {path}") from None
    _held.append(fd)


class Secrets:
    """A service's own secrets by their hashes (a filler's: one per quote), in a private file kept
    through a restart (save_json). A secret is dropped `keep_s` after it was made: every lock it
    could open has ended by then (a trade's locks last hours at most). A file that can't be read
    raises StateError, never reads as empty."""

    def __init__(self, path: Path, keep_s: float = 2 * 86400):
        self.path, self.keep_s, self.mu = path, keep_s, threading.Lock()

    def _load(self) -> dict[str, dict]:
        now = time.time()  # entries from before secrets had a time are kept from now on
        return {h: v if isinstance(v, dict) else {"s": v, "t": now} for h, v in load_json(self.path, {}).items()}

    def add(self, h: str, s: str) -> None:
        with self.mu:
            now = time.time()
            kept = {k: v for k, v in self._load().items() if now - v["t"] < self.keep_s}
            kept[h.lower()] = {"s": s, "t": now}
            save_json(self.path, kept)

    def get(self, h: str) -> str | None:
        with self.mu:
            v = self._load().get(h.lower())
        return v["s"] if v else None


def systemd_state_dir(path: Path) -> bool:
    """Whether `path` is the service's own StateDirectory (systemd names it in STATE_DIRECTORY, and sets its owner and
    mode at every start)."""
    dirs = [d for d in os.environ.get("STATE_DIRECTORY", "").split(":") if d]
    return any(Path(d).resolve() == path.resolve() for d in dirs)


# Only its owner can open the state folder, set again at every start. Under systemd, systemd sees to that.
if not systemd_state_dir(STATE_DIR):
    private_dir(STATE_DIR)

USDC = 10**6  # base units per dollar
RAO = 10**9

CONFIG.setdefault("max_spread_bps", 200)  # no quote more than this under the pool after the fee


def log(name: str, msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} [{name}] {msg}", flush=True)


def b32(x: str | bytes) -> bytes:
    if isinstance(x, bytes):
        return x
    return bytes.fromhex(x.removeprefix("0x"))


def hx(b: bytes) -> str:
    return "0x" + b.hex()


# ---------- tiny JSON HTTP ----------


# Sent with every call. Public RPCs and CDNs refuse Python's default User-Agent (Base and Arbitrum Sepolia answer 403).
HEADERS = {"Content-Type": "application/json", "User-Agent": "json-client/1.0"}


def http(method: str, url: str, body: dict | None = None, timeout: float = 60,
         headers: dict | None = None) -> tuple[int, dict]:
    """A service's answer: (status, JSON). A body that isn't JSON is not the service's own (a proxy's HTML page while
    the service behind it restarts): an error keeps its status, anything else counts as a 502. No answer at all, or one
    cut short, raises an OSError."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {**HEADERS, **(headers or {})}, method=method)
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                st, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            st, raw = e.code, e.read()
    except HTTPException as e:  # not an OSError: a connection closed in the middle of the answer
        raise ConnectionError(f"{type(e).__name__} from {url}") from None
    try:
        out = json.loads(raw or b"{}")
    except ValueError:
        st = st if st >= 400 else 502
        out = {"error": f"an answer that is not JSON (HTTP {st})"}
    return st, out if st < 400 or isinstance(out, dict) else {"error": str(out)[:200]}


def gateway_url(path: str) -> str:
    """The order gateway's URL for `path`: KOKOAH_SWAP_GATEWAY_URL, else the config's."""
    g = CONFIG["gateway"]
    url = os.environ.get("KOKOAH_SWAP_GATEWAY_URL") or g.get("url") or f"http://{g['host']}:{g['port']}"
    return url.rstrip("/") + path


# ---------- signed requests ----------
# Every request that changes something at the gateway is signed by the EVM key it speaks for (EIP-191),
# over the request's path and its body, so a signature is good for that one request only. A Tron payer
# in a browser signs the same text with TronLink's signMessageV2 (TIP-191: "\x19TRON Signed Message:\n",
# the text's length, the text, keccak256): the 20 bytes it recovers to are its T… address's. Agents
# always sign EIP-191: their key's Tron address is the same 20 bytes.


def _signed_text(path: str, body: dict) -> str:
    return path + "\n" + json.dumps(body, sort_keys=True, separators=(",", ":"))


def signed(acct, path: str, body: dict) -> dict:
    """The body with "sig": `acct`'s signature of the path and the body."""
    from eth_account.messages import encode_defunct
    return {**body, "sig": acct.sign_message(encode_defunct(text=_signed_text(path, body))).signature.hex()}


def signer(path: str, body: dict) -> str | None:
    """The address that signed a request body for `path` (lowercase), or None."""
    from eth_account import Account
    from eth_account.messages import encode_defunct
    if not isinstance(body.get("sig"), str):
        return None
    rest = {k: v for k, v in body.items() if k != "sig"}
    try:
        return Account.recover_message(encode_defunct(text=_signed_text(path, rest)), signature=body["sig"]).lower()
    except Exception:
        return None


def post_signed(acct, path: str, body: dict) -> tuple[int, dict]:
    return http("POST", gateway_url(path), signed(acct, path, body))
