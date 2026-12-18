"""Chain access: the Bittensor chain's EVM, its precompiles, the outside chains from the config (EVM chains, and Tron
through the same interface), ss58 and Tron addresses.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import tronaddr
from chainids import bittensor_chain_id
from common import CONFIG, NODE_KEYS, NodeError, main_node, node_request
from nodekeys import entry, quiet, read, scrub
from eth_abi import decode, encode
from eth_abi.exceptions import DecodingError
from eth_account import Account
from eth_utils import keccak, to_checksum_address

RAO = 10**9  # rao per TAO, and gamma units per gamma
WEI_PER_RAO = 10**9

# Precompiles of the Bittensor chain's EVM.
SUBNET = "0x0000000000000000000000000000000000000803"
NEURON = "0x0000000000000000000000000000000000000804"
STAKING = "0x0000000000000000000000000000000000000805"
ALPHA = "0x0000000000000000000000000000000000000808"
ADDRESS_MAPPING = "0x000000000000000000000000000000000000080C"
GAMMA = "0x0000000000000000000000000000000000000814"


# ---------- ss58 addresses ----------

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
SS58_FORMAT = 42


def _b58encode(b: bytes) -> str:
    n, s = int.from_bytes(b, "big"), ""
    while n:
        n, r = divmod(n, 58)
        s = _B58[r] + s
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + s


def _b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        if ch not in _B58:
            raise ValueError(f"not base58: {s!r}")
        n = n * 58 + _B58.index(ch)
    return b"\0" * (len(s) - len(s.lstrip("1"))) + n.to_bytes((n.bit_length() + 7) // 8, "big")


def _ss58_sum(data: bytes) -> bytes:
    return hashlib.blake2b(b"SS58PRE" + data, digest_size=64).digest()[:2]


def ss58_encode(key: bytes, ss58_format: int = SS58_FORMAT) -> str:
    """The ss58 address of a 32-byte public key."""
    if len(key) != 32 or not 0 <= ss58_format < 64:
        raise ValueError("ss58_encode takes a 32-byte key and a format below 64")
    data = bytes([ss58_format]) + key
    return _b58encode(data + _ss58_sum(data))


def ss58_decode(address: str) -> bytes:
    """The 32-byte public key of an ss58 address of any format; ValueError if its checksum fails."""
    raw = _b58decode(address)
    head = 2 if raw[:1] and raw[0] & 0x40 else 1
    if len(raw) != head + 34 or raw[0] & 0x80:
        raise ValueError(f"not an ss58 address of a 32-byte key: {address!r}")
    if _ss58_sum(raw[:-2]) != raw[-2:]:
        raise ValueError(f"bad ss58 checksum: {address!r}")
    return raw[head:-2]


def pub(ss58: str) -> bytes:
    return ss58_decode(ss58)


def mapped_account(address: str) -> bytes:
    """The Bittensor account (32 bytes) that mirrors an EVM address: blake2_256("evm:" + address), as
    the chain's address mapping (HashedAddressMapping, and its precompile) works it out. Worked out
    here, not read: no node's answer, or failure, can change whose account it is."""
    try:
        a = bytes.fromhex(address[2:] if address[:2] in ("0x", "0X") else address)
    except (TypeError, ValueError):
        a = b""
    if len(a) != 20:
        raise ValueError(f"not an EVM address: {address!r}")
    return hashlib.blake2b(b"evm:" + a, digest_size=32).digest()


def h160_to_ss58(address: str) -> str:
    """The Bittensor account that mirrors an EVM address, as an ss58 address."""
    return ss58_encode(mapped_account(address))


# ---------- EVM chains ----------

def selector(sig: str) -> bytes:
    return keccak(text=sig)[:4]


def calldata(sig: str, args: tuple = ()) -> bytes:
    types = sig[sig.index("(") + 1:-1]
    types_list = [t for t in types.split(",") if t] if types else []
    return selector(sig) + encode(types_list, list(args))


def event_topic(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


def logs_of(rc: dict, sig: str, data_types: list[str]) -> list[tuple]:
    t = event_topic(sig)
    return [decode(data_types, bytes.fromhex(x["data"][2:])) for x in rc["logs"] if x["topics"][0] == t]


# Nodes that answer calls on each other's heels with 429 (a chain's `single_calls`), by host: without a key, calls to one
# start at least CALL_GAP_S apart, whatever asks.
CALL_GAP_S = 1.0
SINGLY = {urlsplit(u).hostname for c in CONFIG["chains"].values() for u in c.get("single_calls", ())
          if not (e := entry(NODE_KEYS, u)) or not read(e["file"])}
_turns: dict[str, float] = {}
_turn = threading.Lock()


def _wait_turn(url: str) -> None:
    host = urlsplit(url).hostname
    if host in SINGLY:
        with _turn:
            at = _turns[host] = max(time.monotonic(), _turns.get(host, 0.0) + CALL_GAP_S)
        time.sleep(max(0.0, at - time.monotonic()))


def post_json(url: str, body, tries: int = 8, timeout: float = 30):
    """POST a JSON-RPC body and read the answer. A public node answers 429 (or 500, 502-504) when it
    is busy or a client asks too often: wait, as long as it says if it says, and try again. Resending
    is safe: reads change nothing, and a signed transaction sent twice is the same one ("known")."""
    data = json.dumps(body).encode()
    for i in range(tries):
        _wait_turn(url)
        try:
            with quiet(), urllib.request.urlopen(node_request(url, data), timeout=timeout) as r:
                return json.loads(scrub(r.read()))
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or i == tries - 1:
                with contextlib.suppress(OSError, ValueError):
                    e.answer = json.loads(scrub(e.read(1 << 20)))  # some nodes send their JSON-RPC errors so (_error_of)
                raise
            wait = e.headers.get("Retry-After", "")
            time.sleep(min(float(wait), 30) if wait.replace(".", "", 1).isdigit() else min(2 ** i, 20))
        except (urllib.error.URLError, ConnectionError, TimeoutError):  # a node (or the local pacer) restarting, or slow
            if i >= 3 or i == tries - 1:
                raise
            time.sleep(1 + i)


# What a public node answers when a client asks too often: an error object, often with HTTP 200.
RATE_LIMITED = ("rate limit", "too many requests", "limit exceeded", "request limit", "usage limit", "exceeded the quota")


class WrongChain(ValueError):
    """An endpoint that serves another chain than the config's."""


def failed_answer(body, out) -> str | None:
    """Why a JSON-RPC answer can't be used as one, if it can't: a batch answered with anything but a
    list (a node that takes no batches, or a rate-limit object), or an error object that says the
    node is rate-limiting. Other errors (a revert, a bad nonce) are answers."""
    if isinstance(body, list) and not isinstance(out, list):
        return f"a batch of {len(body)} answered with {str(out)[:120]}"
    if not isinstance(body, list) and not isinstance(out, dict):
        return f"answered with {str(out)[:120]}"
    for x in out if isinstance(out, list) else [out]:
        e = x.get("error") if isinstance(x, dict) else None
        if e:
            msg = str(e.get("message", e) if isinstance(e, dict) else e).lower()
            if (isinstance(e, dict) and e.get("code") in (-32005, -32029, 429)) or any(r in msg for r in RATE_LIMITED):
                return f"rate-limited: {msg[:120]}"
    return None


def reverted(e) -> bool:
    """Whether a JSON-RPC error of an eth_call says that the call itself fails (it reverts, or a precompile refuses
    it), which every node says alike. Anything else ("header not found", a timeout, a full queue) is the node's own
    trouble and says nothing about the call."""
    e = e if isinstance(e, dict) else {"message": e}
    data = e.get("data") or ""
    data = str(data.get("data") or "" if isinstance(data, dict) else data)
    msg = str(e.get("message") or "").lower()
    return (len(data) > 2 and data.startswith("0x")) or e.get("code") == 3 or \
        any(w in msg for w in ("revert", "invalid opcode", "evm error"))  # Bittensor: evm error: Other("GammaDisabled")


OUT_OF_GAS = ("out of gas", "outofgas", "gas required exceeds")  # also the call's own failure, whatever the node
PLAIN_READS = ("eth_call", "eth_blockNumber", "eth_getBalance", "eth_getBlockByNumber", "eth_getTransactionReceipt", "eth_getLogs")


def call_fails(e) -> bool:
    """reverted, or out of gas: an answer about the call, not the node's trouble."""
    msg = str(e.get("message") or "" if isinstance(e, dict) else e).lower()
    return reverted(e) or any(w in msg for w in OUT_OF_GAS)


def _error_of(body, e: OSError):
    """The JSON-RPC error a node sent with an HTTP 4xx in answer to plain reads, as the answer it is: publicnode says 403
    ("Archive requests require a personal token") for the receipt of a transaction it doesn't know, others 400 for a log
    range too big. None for anything else: the request failed."""
    got = getattr(e, "answer", None)
    asked = body if isinstance(body, list) else [body]
    if not 400 <= getattr(e, "code", 0) < 500 or e.code in (401, 429) or not all(q.get("method") in PLAIN_READS for q in asked):
        return None
    if isinstance(got, dict) and got.get("error") and "result" not in got:
        return [{"id": q.get("id"), "error": got["error"]} for q in asked] if isinstance(body, list) else got
    return None


def _not_kept(q: dict, answer: dict) -> bool:
    """Whether a node's answer to a read at a past block (the block itself, or the state there) says that it doesn't
    have that block: none for the block, an error for the state."""
    p = q.get("params") or []
    at = {"eth_getBlockByNumber": 0, "eth_call": 1, "eth_getBalance": 1, "state_getStorage": 1}.get(q.get("method"))
    if at is None or len(p) <= at or not str(p[at]).startswith("0x"):
        return False
    if answer.get("error"):
        return not call_fails(answer["error"])
    return at == 0 and answer.get("result") is None


def _never_null(q: dict) -> bool:
    """Whether a read always has an answer: only a receipt, or a block by its number, may be "not there"."""
    p = q.get("params") or [""]
    return q["method"] != "eth_getTransactionReceipt" and not (q["method"] == "eth_getBlockByNumber" and str(p[0]).startswith("0x"))


def node_trouble(body, out) -> str | None:
    """Why an answer that came says nothing about the chain, if it doesn't: a plain read (PLAIN_READS) with no answer
    in it, or with an error that isn't the call's own. Another endpoint may have the answer."""
    asked, got = (body, out) if isinstance(body, list) else ([body], [out])
    by_id = {x.get("id"): x for x in got if isinstance(x, dict)} if isinstance(body, list) else None
    for q in asked:
        if not isinstance(q, dict) or q.get("method") not in PLAIN_READS:
            continue
        x = got[0] if by_id is None else by_id.get(q.get("id"))
        e = x.get("error") if x else "no answer"
        if not e and x.get("result") is None and _never_null(q):
            e = "null"
        if e and not (q["method"] == "eth_call" and call_fails(e)):
            return f"{q['method']}: {str(e.get('message') or e if isinstance(e, dict) else e)[:120]}"
    return None


QUICK = {"tries": 1, "timeout": 6}  # a peer endpoint inside `agreed`: no backoff, a short wait
SPARED = {"tries": 3, "timeout": 10}  # an endpoint with others behind it: one that hangs holds a read up for half a minute, once


def decoded(sig: str, out: tuple | list, result: str):
    """An eth_call's result as `out`'s types. One too short for them ("0x": a node that does not have the contract, or
    the block) is no answer."""
    try:
        v = decode(list(out), bytes.fromhex(result[2:]))
    except DecodingError as e:
        raise NodeError(f"{sig.split('(')[0]} was answered with {len(result) // 2 - 1} bytes: {type(e).__name__}") from e
    return v[0] if len(out) == 1 else v


class NoReceipt(RuntimeError):
    """A transaction that was sent but has no receipt yet: it may still land. `info` is what send() signed
    ({"tx", "nonce", "gas_price"}), to look it up or replace it."""

    def __init__(self, msg: str, info: dict):
        super().__init__(msg)
        self.info = info


class Replaced(RuntimeError):
    """The transaction a replacement was for got mined first: look up its receipt (`info`)."""

    def __init__(self, msg: str, info: dict):
        super().__init__(msg)
        self.info = info


class GasCapped(RuntimeError):
    """A transaction that would need more gas (Tron: energy, or a fee_limit) than its sender's cap: not sent."""


GAS_MARGIN = 1.3  # a transaction's gas limit: the node's estimate, and this much more
# ... and on an outside chain at least this much more. Under Ethereum's Glamsterdam upgrade (EIP-8037: Sepolia since October
# 2026, mainnet later) a storage slot that was empty costs 97,920. The estimate misses one that another transaction empties
# before ours is mined (the payee moves its last coins, anyone sends the fees), and a claim that runs out of gas has shown
# both secrets for nothing. Gas that isn't used costs nothing.
SLOT_GAS = 100_000


# The most a transaction may pay for its gas, in gwei, by chain id: far over any price it has had for long. Over it a node
# is wrong, or the price comes back.
MAX_GAS_GWEI = {1: 100, 8453: 50, 42161: 50, 56: 50, 964: 50}
# And the least: under it no block takes it, so a node that says less is wrong.
MIN_GAS_GWEI = {1: 0.1, 8453: 0.005, 42161: 0.02, 56: 0.05, 964: 5}
LATELY_S = 60  # how long a nonce we used counts as used though two nodes don't count it yet


class AtCap(RuntimeError):
    """A replacement that would have to pay more than its cap (`max_bump` times the chain's price now): not sent.
    The transaction it was for still waits in the pool at its price; `info` is that transaction's."""

    def __init__(self, msg: str, info: dict):
        super().__init__(msg)
        self.info = info


def ask(to: str, sig: str, args: tuple = (), block: int | None = None) -> tuple[str, list]:
    """A contract call now (or at `block`), as Evm.ahead takes it (and as Evm.call makes it)."""
    return "eth_call", [{"to": to, "data": "0x" + calldata(sig, args).hex()}, "latest" if block is None else hex(block)]


def _ask_key(q: dict) -> str:
    return json.dumps([q.get("method"), q.get("params")], sort_keys=True)


class Evm:
    """JSON-RPC access to one EVM chain: the Bittensor chain's EVM, or an outside chain. With
    `chain_id`, every endpoint is checked to serve that chain before its first use, and transactions
    are signed with it; an endpoint that serves another chain is never used. With `fallbacks`, other
    public endpoints of the same chain: when the one in use stops answering, or answers that it is
    rate-limiting, the next one takes over. With `past`, archive nodes of the chain: a read at a past
    block the endpoint no longer keeps is asked of them (never a read of now). `log_max`: the most blocks of logs an
    endpoint takes in one request, by its address (0: it gives none); it is never asked for more."""

    RECEIPT_WAIT_S = 120  # send() waits this long for a receipt

    def __init__(self, url: str, base_fee_only: bool = False, fallbacks: list[str] | tuple = (),
                 chain_id: int | None = None, quick: bool = False, past: list[str] | tuple = (), log_max: dict | None = None):
        self.log_max = log_max or {}
        self.quick = quick  # one try and a short timeout per request: for one round of `agreed`
        self.past = Evm(past[0], base_fee_only, past[1:], chain_id, quick=True) if past else None
        self.urls = [url, *fallbacks]
        if len(self.urls) > 1 and chain_id is None:
            raise ValueError(f"fallback endpoints for {url} need the chain's chain_id")
        self.at = 0  # the endpoint in use
        self.chain_id = chain_id
        self.checked: set[str] = set()  # the endpoints seen to serve chain_id
        # Subtensor charges gas at the block's base fee; the receipt's effectiveGasPrice
        # shows the signed price, which is higher than what the sender pays.
        self.base_fee_only = base_fee_only
        self.sent: dict[str, dict[int, float]] = {}  # the nonces this process sent, and when, by address
        self.checked_chain_id: int | None = None  # set once hashlock.check_chains has checked this node
        self._tl = threading.local()  # .ahead: this thread's answers read ahead, by _ask_key
        self._alone: list[Evm] | None = None  # every endpoint on its own (each)
        self.again = False  # whether it may answer from another of them (each)

    @property
    def url(self) -> str:
        return self.urls[self.at]

    def log_range(self) -> int | None:
        """The most blocks of logs that one request may ask for here: None for any, 0 if no endpoint gives logs."""
        most = [self.log_max.get(u) for u in self.urls]
        return None if None in most else max(most)

    def log_small(self) -> bool:
        """Whether the endpoint in use has a limit of its own: those without one failed not long ago."""
        return self.log_max.get(self.url) is not None

    def log_least(self) -> int:
        """The smallest limit among the endpoints that have one and give logs: a range that each of these takes. 0: none has."""
        return min((n for u in self.urls if (n := self.log_max.get(u))), default=0)

    def _takes(self, url: str, body) -> bool:
        """Whether the endpoint takes the log ranges asked for in `body`."""
        most = self.log_max.get(url)
        return most is None or all(int(q["params"][0]["toBlock"], 16) - int(q["params"][0]["fromBlock"], 16) < most
                                   for q in (body if isinstance(body, list) else [body]) if q.get("method") == "eth_getLogs")

    def _check(self, url: str) -> None:
        if self.chain_id is None or url in self.checked:
            return
        got = post_json(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []},
                        **QUICK if self.quick else {"tries": 3})
        served = got.get("result") if isinstance(got, dict) else None
        if not isinstance(served, str) or int(served, 16) != self.chain_id:
            raise WrongChain(f"{url} serves chain {served}, not the config's {self.chain_id}")
        self.checked.add(url)

    def post(self, body):
        """POST to the endpoint in use (checked to serve the config's chain); if it fails, to the next
        ones in turn. A batch always comes back as a list. An endpoint that answers a plain read with an
        error of its own (node_trouble) stays in use, but the next one is asked for that read; if all of
        them answer so, the last error is the answer."""
        out = self._read_ahead(body)
        if out is not None:
            return out
        failed, start = False, self.at  # whether the endpoint in use failed: the one that answers takes over
        able = [at for n in range(len(self.urls)) if self._takes(self.urls[at := (start + n) % len(self.urls)], body)]
        if not able:
            raise NodeError("no endpoint takes so many blocks of logs")
        for n, at in enumerate(able):
            url, last = self.urls[at], n == len(able) - 1
            try:
                self._check(url)
                try:
                    out = post_json(url, body, **QUICK if self.quick else SPARED if len(self.urls) > 1 else {})
                except urllib.error.HTTPError as e:
                    out = _error_of(body, e)
                    if out is None:
                        raise
                why = failed_answer(body, out)
                if why and (not last or isinstance(body, list) and not isinstance(out, list)):
                    raise ValueError(why)
            except (OSError, ValueError, json.JSONDecodeError) as e:  # urllib's errors are OSErrors
                if last and (isinstance(e, (OSError, WrongChain))):
                    raise
                if last:  # an answer that can't be used: the node's trouble, never the caller's mistake
                    raise NodeError(f"the node's answer can't be used ({type(e).__name__}: {str(e)[:120]})") from e
                print(f"{time.strftime('%H:%M:%S')} [rpc] {url} failed ({type(e).__name__}: {e}); trying the next endpoint",
                      flush=True)
                failed = failed or at == start
                continue
            odd = None if why or last else node_trouble(body, out)
            if odd:
                print(f"{time.strftime('%H:%M:%S')} [rpc] {url} could not answer ({odd}); asking the next endpoint", flush=True)
                continue
            if failed:
                self.at = at
            return self._from_past(body, out) if self.past else out

    @contextlib.contextmanager
    def ahead(self, asks: list[tuple[str, list]]):
        """Within it, this thread's reads of `asks` ((method, params); `ask` for a contract call) are answered from one
        request made now, so a decision that needs a dozen reads waits for a slow or limited node once, not a dozen
        times. Their numbers are as old as the block is long: keep it short. What that request doesn't answer is read
        on its own, as ever."""
        got, before = {}, getattr(self._tl, "ahead", None) or {}
        body = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(asks)]
        body = list({k: q for q in body if (k := _ask_key(q)) not in before}.values())
        if body and (self.chain_id is None or self.url in self.checked):  # else the first read checks it
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                out = post_json(self.url, body, tries=1, timeout=10)
                by_id = {x.get("id"): x for x in out if isinstance(x, dict)} if isinstance(out, list) else {}
                got = {_ask_key(q): by_id[q["id"]] for q in body if q["id"] in by_id and not node_trouble(q, by_id[q["id"]])
                       and ("result" in by_id[q["id"]] or q["method"] == "eth_call")}
        self._tl.ahead = {**before, **got}
        try:
            yield
        finally:
            self._tl.ahead = before

    def answers(self, asks: list[tuple[str, list]]) -> list:
        """The raw answers to `asks`, in one request: each a result, or None for a contract call that fails. NodeError if any was
        not answered. Two nodes that give a list alike agree on every number in it."""
        body = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(asks)]
        got = self.post(body) if len(body) > 1 else [{**self.post(body[0]), "id": 0}]  # TronGrid refuses every batch without a key
        by_id, out = {x.get("id"): x for x in got if isinstance(x, dict)}, []
        for q in body:
            x = by_id.get(q["id"]) or {}
            if x.get("result") is not None:
                out.append(x["result"])
            elif q["method"] == "eth_call" and x.get("error") and call_fails(x["error"]):
                out.append(None)
            else:
                raise NodeError(f"{q['method']} was not answered: {str(x.get('error') or 'null')[:120]}")
        return out

    @contextlib.contextmanager
    def given(self, said: list[tuple[tuple[str, list], object]]):
        """Within it, this thread's reads are answered with `said` ((ask, its raw answer, as `answers` gives it)): what several
        nodes agree on. Nothing else is then asked for these numbers, and no price kept from elsewhere is used (prices)."""
        before, told = getattr(self._tl, "ahead", None) or {}, self.told
        fails = {"error": {"code": 3, "message": "execution reverted"}}
        self._tl.ahead = {**before, **{_ask_key({"method": m, "params": p}): {"result": a} if a is not None else fails for (m, p), a in said}}
        self._tl.told = True
        try:
            yield
        finally:
            self._tl.ahead, self._tl.told = before, told

    @property
    def told(self) -> bool:
        return getattr(self._tl, "told", False)

    def _read_ahead(self, body):
        """The answer to `body` from what `ahead` read; None if any of it is not there."""
        have = getattr(self._tl, "ahead", None)
        if not have:
            return None
        items = body if isinstance(body, list) else [body]
        got = [have.get(_ask_key(q)) for q in items]
        if None in got:
            return None
        out = [{**a, "id": q.get("id")} for q, a in zip(items, got)]
        return out if isinstance(body, list) else out[0]

    def _from_past(self, body, out):
        """`out` with the reads at a past block that this endpoint doesn't keep (no such block, or an error where the
        state was) as the archive nodes answer them; as it is if they don't answer."""
        asked, got = (body, out) if isinstance(body, list) else ([body], [out])
        by_id = {x.get("id"): i for i, x in enumerate(got) if isinstance(x, dict)} if isinstance(body, list) else None
        places = [(q, 0 if by_id is None else by_id.get(q.get("id"))) for q in asked]
        old = [(q, i) for q, i in places if i is not None and _not_kept(q, got[i])]
        if not old:
            return out
        try:
            more = self.past.post([q for q, _ in old] if isinstance(body, list) else old[0][0])
        except (OSError, RuntimeError, ValueError) as e:
            print(f"{time.strftime('%H:%M:%S')} [rpc] the archive nodes did not answer ({type(e).__name__}: {str(e)[:120]})", flush=True)
            return out
        if not isinstance(body, list):
            return more
        new = {x.get("id"): x for x in more if isinstance(x, dict)}
        out = list(out)
        for q, i in old:
            out[i] = new.get(q.get("id"), out[i])
        return out

    def signing_chain_id(self) -> int:
        """The chain id to sign with: the config's, once the node in use says it serves it (refused
        otherwise); without one in the config, the node's."""
        got = int(self.rpc_result("eth_chainId", []), 16)
        if self.chain_id is not None and got != self.chain_id:
            raise WrongChain(f"{self.url} serves chain {got}, not the config's {self.chain_id}: refusing to sign")
        return self.chain_id if self.chain_id is not None else got

    def rpc(self, method: str, params: list) -> dict:
        return self.post({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def rpc_result(self, method: str, params: list):
        r = self.rpc(method, params)
        if "error" in r:
            raise NodeError(f"{method}: {r['error']}")
        if r.get("result") is None and method in PLAIN_READS and _never_null({"method": method, "params": params}):
            raise NodeError(f"{method}: the node answered null")
        return r.get("result")

    def block_number(self) -> int:
        return int(self.rpc_result("eth_blockNumber", []), 16)

    def nonce(self, addr: str, tag: str = "latest") -> int:
        """How many transactions of `addr` the chain has (latest), or has and holds (pending)."""
        return int(self.rpc_result("eth_getTransactionCount", [addr, tag]), 16)

    def call(self, to: str, sig: str, args: tuple = (), out: tuple = (), sender: str | None = None,
             block: int | None = None):
        """eth_call; None if it reverts. NodeError if no endpoint answered it: that is no revert."""
        tx = {"to": to, "data": "0x" + calldata(sig, args).hex()}
        if sender:
            tx["from"] = sender
        r = self.rpc("eth_call", [tx, hex(block) if block is not None else "latest"])
        if "error" in r:
            if call_fails(r["error"]):
                return None
            raise NodeError(f"{sig.split('(')[0]} was not answered: {str(r['error'])[:120]}")
        if r.get("result") is None:
            raise NodeError(f"{sig.split('(')[0]} was answered with null")
        return decoded(sig, out, r["result"])

    def call_many(self, calls: list[tuple], chunk: int = 100) -> list:
        """Many eth_calls in few batch requests. Each call is (to, sig, args, out); None for a revert, NodeError if any
        was not answered."""
        got = {}
        for start in range(0, len(calls), chunk):
            body = [{"jsonrpc": "2.0", "id": start + i, "method": "eth_call",
                     "params": [{"to": to, "data": "0x" + calldata(sig, args).hex()}, "latest"]}
                    for i, (to, sig, args, _) in enumerate(calls[start:start + chunk])]
            got.update({x["id"]: x for x in self.post(body)})
        res = []
        for i, (_, sig, _, out) in enumerate(calls):
            r = got.get(i, {})
            if r.get("result") is None:
                if not r.get("error") or not call_fails(r["error"]):
                    raise NodeError(f"{sig.split('(')[0]} was not answered: {str(r.get('error') or 'no answer')[:120]}")
                res.append(None)
                continue
            res.append(decoded(sig, out, r["result"]))
        return res

    def balance_wei(self, addr: str) -> int:
        return int(self.rpc_result("eth_getBalance", [addr, "latest"]), 16)

    def tip_wei(self) -> int:
        """The chain's suggested priority fee, at most 1 gwei; 1 gwei if it has none to give."""
        r = self.rpc("eth_maxPriorityFeePerGas", [])
        return min(int(r["result"], 16), 10**9) if r.get("result") else 10**9

    def _receipt_yet(self, txh: str) -> dict | None:
        """The receipt of a transaction just sent, or None: also if it can't be read now. It is sent, so a node's trouble
        is no reason to stop looking."""
        try:
            return self.receipt(txh)
        except (NodeError, OSError, ValueError):
            return None

    def receipt(self, txh: str, old: bool = False) -> dict | None:
        """The transaction's receipt, or None. `old`: it may have been mined long ago, so the archive nodes are asked too
        (None then means it never was; NodeError or an OSError if they don't answer)."""
        rc = self.rpc_result("eth_getTransactionReceipt", [txh])
        if not rc and old and self.past:
            return self.past.receipt(txh)
        if rc:
            rc["transactionHash"] = txh  # the one asked for, whatever the node calls it: others are asked about it by this
            rc["status_ok"] = int(rc["status"], 16) == 1
            rc["gas"] = int(rc["gasUsed"], 16)
            rc["block"] = int(rc["blockNumber"], 16)
            price = int(rc.get("effectiveGasPrice", "0x0"), 16)
            if self.base_fee_only:
                blk = self.rpc_result("eth_getBlockByNumber", [rc["blockNumber"], False])
                price = int(blk.get("baseFeePerGas", "0x0"), 16)
            rc["fee_wei"] = rc["gas"] * price
        return rc

    def _one(self, i: int, url: str):
        return Evm(url, self.base_fee_only, chain_id=self.chain_id, quick=True, log_max=self.log_max)

    def each(self) -> list:
        """This access, then each of the chain's other endpoints on its own, with one short try a request: for what must get
        through even if one endpoint lies or keeps a transaction to itself. They share the nonces handed out."""
        if self._alone is None:
            urls = dict.fromkeys([*self.urls, *(self.past.urls if self.past else ())])
            alone = [self._one(i, u) for i, u in enumerate(urls)]
            for ev in alone:
                ev._alone, ev.sent = alone, self.sent
                ev.again = bool(self.past) and ev.url == self.url
            self._alone = alone
        for ev in self._alone:
            ev.checked_chain_id = self.checked_chain_id
        return [self, *(ev for ev in self._alone if ev.url != self.url)]

    def others(self, read, timeout: float = 5.0):
        """Asks the chain's other endpoints for `read(ev)` at once. Returns a call that waits for them and gives what they
        said; one that doesn't answer is left out."""
        out: list = []

        def one(ev) -> None:
            with contextlib.suppress(Exception):  # whatever a node sends that can't be read is no answer
                out.append((ev.again, read(ev)))
        ts, end = [threading.Thread(target=one, args=(ev,), daemon=True) for ev in self.each()[1:]], time.monotonic() + timeout
        for t in ts:
            t.start()

        def said() -> list:
            for t in ts:
                t.join(max(0.0, end - time.monotonic()))
            return list(out)
        return said

    def everyone(self, read) -> list:
        """`read(ev)` as each of the chain's endpoints answers it, this one's first: for a number nothing on the chain proves.
        One that may be a pacer, which answers from one of the others while its own node is out, is left out if two of them
        answer: no node counts twice."""
        said = self.others(read)
        try:
            mine = [(self.again or bool(self.past), read(self))]
        except Exception:
            if not said():
                raise
            mine = []
        got = mine + said()
        sure = [x for again, x in got if not again]
        return sure if len(sure) > 1 else [x for _, x in got]

    def _price(self) -> int:
        """What this endpoint says a transaction should pay now per gas. anvil suggests the last price paid, so doubling
        its suggestion compounds with every transaction; pay twice the base fee plus the chain's suggested tip (at most
        1 gwei) instead. A fixed 1 gwei tip costs a hundred times the going price on Base or Arbitrum."""
        if self.base_fee_only:
            return int(self.rpc_result("eth_gasPrice", []), 16) * 2
        return int(self.rpc_result("eth_getBlockByNumber", ["latest", False]).get("baseFeePerGas", "0x0"), 16) * 2 + self.tip_wei()

    def next_tx(self, address: str) -> tuple[int, int]:
        """The nonce and the gas price of a transaction sent now. Nothing on the chain proves what a node says of them, and
        one wrong node could have us sign a price that takes all our gas, or a nonce that is never mined. So all endpoints
        are asked: the nonce is the highest that two of them reach, the price the middle one (of two the higher: one that is
        too low is never mined), within the chain's least and most."""
        nonces, prices = (sorted(x) for x in zip(*self.everyone(lambda ev: (ev.nonce(address, "pending"), ev._price()))))
        least = int(MIN_GAS_GWEI.get(self.chain_id, 0) * 10**9)
        return nonces[-2:][0], min(max(prices[len(prices) // 2], least), self.max_gas_price())

    def mined(self, address: str) -> int:
        """How many transactions of `address` are in blocks, as two endpoints say."""
        return sorted(self.everyone(lambda ev: ev.nonce(address, "latest")))[-2:][0]

    def sure_block(self) -> int:
        """The newest block that two endpoints have: no one node can name one that isn't there, or an old one."""
        return sorted(self.everyone(lambda ev: ev.block_number()))[-2:][0]

    def _unused(self, address: str, nonce: int) -> int:
        """The first nonce from `nonce` on that this process has not used lately. A public RPC spreads calls over several
        nodes, and they may not have seen our last transaction yet. Never one beyond a gap: that would never be mined."""
        mine = self.sent.get(address) or {}
        while time.time() - mine.get(nonce, 0) < LATELY_S:
            nonce += 1
        return nonce

    def max_gas_price(self) -> int:
        return MAX_GAS_GWEI.get(self.chain_id, 10**9) * 10**9

    def gas_limit(self, estimate: int) -> int:
        """What a transaction the node estimated so is sent with."""
        return max(int(estimate * GAS_MARGIN), estimate + (0 if self.base_fee_only else SLOT_GAS))

    def send(self, acct, to: str | None, data: bytes = b"", value_wei: int = 0, gas: int | None = None,
             on_send=None, wait: bool = True, max_gas: int | None = None, fee_bump: float = 1.0,
             replace: dict | None = None, wait_s: float | None = None, max_bump: float | None = None) -> dict:
        """Sign and send a transaction; wait for its receipt. `gas` skips estimation (needed
        for calls expected to revert: subtensor's eth_estimateGas rejects any revert).
        Once the endpoint in use took it, every other one gets it too: one alone could keep it to itself.
        `on_send(info)` hears of each signed transaction before it is broadcast ({"tx", "nonce",
        "gas_price"}), and again with "rejected" if the node refused it, so that a caller can
        journal what may still land if no receipt comes.
        `wait` False: returns {"transactionHash", "nonce", "gas_price"} once the node took it, with no receipt.
        `max_gas`: a transaction that needs more gas than this (the estimate with its margin) is not sent
        (GasCapped). `fee_bump`: the gas price times this. `replace`: the info of a transaction of ours with
        no receipt yet ({"nonce", "gas_price"}), sent again in its place at the same nonce for a higher price.
        `max_bump`: the price is at most this many times the chain's price now; a replacement that would have to
        pay more (a node takes one only for 9/8 of the last price) is not sent (AtCap). As the chain's price
        rises the cap rises with it, so a replacement can go on for as long as it is needed.
        No receipt in `wait_s` (default RECEIPT_WAIT_S): NoReceipt, with that info."""
        chain_id = self.signing_chain_id()
        if self.checked_chain_id is not None and chain_id != self.checked_chain_id:
            raise RuntimeError(f"{self.url} is now chain {chain_id}, not chain {self.checked_chain_id} as checked: "
                               "not signing for it")
        nonce, gas_price = self.next_tx(acct.address)
        if replace and replace.get("nonce") is not None and self.mined(acct.address) <= replace["nonce"] <= nonce:
            nonce = replace["nonce"]  # still not mined: the new one takes its place
        else:  # mined, or beyond a gap, where it could wait for ever: the next one that is free
            nonce = self._unused(acct.address, nonce)
        cap = self.max_gas_price()
        if max_bump is not None:
            cap = min(cap, int(gas_price * max_bump))
        gas_price = min(int(gas_price * max(1.0, fee_bump)), cap)
        if replace and nonce == replace.get("nonce"):  # a node takes a replacement only for a higher price
            gas_price = max(gas_price, int(replace.get("gas_price") or 0) * 9 // 8 + 1)
            if gas_price > cap:
                raise AtCap(f"a replacement at nonce {nonce} would pay {gas_price:,} wei a gas, over the {cap:,} that the "
                            "chain's price now allows: the one sent waits", replace)
        tx = {"from": acct.address, "data": "0x" + data.hex(), "value": hex(value_wei)}
        if to:
            tx["to"] = to
        if gas is None:
            est = self.rpc("eth_estimateGas", [tx])
            if "error" in est:
                raise RuntimeError(f"eth_estimateGas: {est['error']}")
            try:
                gas = self.gas_limit(int(est["result"], 16))
            except (KeyError, TypeError, ValueError):
                raise NodeError(f"eth_estimateGas was answered with {str(est)[:120]}") from None
        if max_gas is not None and gas > max_gas:
            raise GasCapped(f"the transaction needs {gas:,} gas, over the cap of {max_gas:,}: not sending it")
        for _ in range(4):
            unsigned = {"chainId": chain_id, "nonce": nonce, "gas": gas, "gasPrice": gas_price,
                        "value": value_wei, "data": data}
            if to:
                unsigned["to"] = to_checksum_address(to)
            signed = Account.sign_transaction(unsigned, acct.key)
            raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
            info = {"tx": "0x" + keccak(bytes(raw)).hex(), "nonce": nonce, "gas_price": gas_price}
            if on_send:
                on_send(info)
            r = self.rpc("eth_sendRawTransaction", ["0x" + raw.hex()])
            err = str(r.get("error", "")).lower()
            if "nonce too low" in err:  # the node that gave the nonce was behind: take the next one
                # unless this very transaction took it: a resent request whose first try got through
                if self.rpc("eth_getTransactionByHash", ["0x" + keccak(bytes(raw)).hex()]).get("result"):
                    break
                if on_send:  # not ours: the node refused it, it never left
                    on_send({**info, "rejected": err[:200]})
                if replace and nonce == replace.get("nonce"):  # the one it was to replace was mined meanwhile
                    if self.mined(acct.address) <= nonce:
                        raise RuntimeError(f"one node says that nonce {nonce} is mined, and no second one does")
                    raise Replaced(f"the transaction at nonce {nonce} was mined before its replacement", replace)
                nonce += 1  # never the one that a node's text names: far off, it would wait there for ever
                continue
            if err and "known" not in err and on_send:  # the node refused it: it never left
                on_send({**info, "rejected": err[:200]})
            if err and "known" not in err:  # known: a retried send that got there
                raise RuntimeError(f"eth_sendRawTransaction: {r['error']}")
            break
        else:
            raise RuntimeError(f"eth_sendRawTransaction: {r['error']}")
        txh = info["tx"]
        self.sent.setdefault(acct.address, {})[nonce] = time.time()
        self.others(lambda ev: ev.rpc("eth_sendRawTransaction", ["0x" + raw.hex()]))
        if not wait:
            return {"transactionHash": txh, "nonce": nonce, "gas_price": gas_price}
        end, pause = time.time() + (self.RECEIPT_WAIT_S if wait_s is None else wait_s), 0.25
        while time.time() < end:
            rc = self._receipt_yet(txh)
            if rc:
                return rc
            time.sleep(pause)
            pause = min(pause * 1.5, 2)  # a public node rate-limits a client that asks too often
        self.sent.pop(acct.address, None)  # it may have been dropped: let the node say the nonce again
        raise NoReceipt(f"no receipt for {txh}", {"tx": txh, "nonce": nonce, "gas_price": gas_price})

    def tx(self, acct, to: str, sig: str, args: tuple = (), value_wei: int = 0, gas: int | None = None,
           on_send=None, **kw) -> dict:
        """send() of a contract call; `kw`: send()'s wait, max_gas, fee_bump, max_bump, replace and wait_s."""
        return self.send(acct, to, calldata(sig, args), value_wei=value_wei, gas=gas, on_send=on_send, **kw)


# ---------- Tron ----------
# Inside the services a Tron address is 0x hex of its 20 bytes; people and agents see T… (tronaddr.py).

TRON_PREFIX = 0x41
TRON_ZERO = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"  # the zero address


def _sha256(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()


def tron_b58(address: str | bytes) -> str:
    """The T… address of 20 bytes (0x hex or bytes)."""
    return tronaddr.to_t(address)


def tron_hex(text: str) -> str:
    """The 0x address (checksummed) of a Tron address: a T… address with a good checksum and the 0x41
    byte, or the 41-prefixed hex the HTTP API gives. ValueError for anything else, a 0x address too."""
    return to_checksum_address(tronaddr.to_hex(text))


def is_tron_address(text) -> bool:
    """Whether `text` is a T… address with a good checksum."""
    return tronaddr.is_t(text)


def is_tron(chain: str) -> bool:
    """Whether the config's outside chain `chain` is a Tron chain (`"kind": "tron"`)."""
    return chain != "bittensor" and CHAIN_CONFIG.get(chain, {}).get("kind") == "tron"


def shown(chain: str, address: str | None) -> str | None:
    """An address as a person or an agent sees it on `chain`: T… on Tron, as it is elsewhere."""
    if not address or not is_tron(chain):
        return address
    try:
        return tron_b58(address)
    except ValueError:
        return address


def address_on(chain: str, text, what: str = "address") -> str:
    """An address someone gave for `chain`, as the services use it (0x, checksummed); a plain refusal
    (ValueError) for an address of another network: on Tron only T…, on an EVM chain only 0x."""
    t = text.strip() if isinstance(text, str) else ""
    if is_tron(chain):
        if t.startswith("T"):
            return tron_hex(t)  # its own error says what is wrong
        kind = "an EVM (0x) address" if t[:2] in ("0x", "0X") else "a Bittensor (ss58) address" if t[:1] == "5" else \
            "not a Tron address"
        raise ValueError(f"{what} on {chain} must be a Tron address (T…): {t[:48]!r} is {kind}")
    if is_tron_address(t):
        raise ValueError(f"{what} on {chain} must be an EVM address (0x and 40 hex digits): {t[:48]!r} is a Tron address")
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", t):
        raise ValueError(f"{what} on {chain} must be an EVM address (0x and 40 hex digits)")
    return to_checksum_address(t)


# Protocol buffers: just what a Tron transaction needs, encoded and decoded here (no protobuf package).

def pb_varint(n: int) -> bytes:
    if n < 0:
        n += 1 << 64  # int64 as protobuf writes it
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def pb_int(field: int, n: int) -> bytes:
    """A varint field; 0 is left out, as protobuf leaves out a default."""
    return pb_varint(field << 3) + pb_varint(n) if n else b""


def pb_bytes(field: int, b: bytes | str) -> bytes:
    """A length-delimited field (bytes, a string, or an embedded message); empty is left out."""
    b = b.encode() if isinstance(b, str) else b
    return pb_varint(field << 3 | 2) + pb_varint(len(b)) + b if b else b""


def pb_fields(b: bytes) -> list[tuple[int, int | bytes]]:
    """A message's fields in order: (field number, int or bytes). ValueError for a malformed one or a
    wire type a Tron transaction does not use."""
    out, i = [], 0

    def varint() -> int:
        nonlocal i
        r = s = 0
        while True:
            if i >= len(b) or s > 63:
                raise ValueError("a truncated varint")
            x = b[i]
            i += 1
            r |= (x & 0x7F) << s
            s += 7
            if x < 0x80:
                return r
    while i < len(b):
        key = varint()
        field, wire = key >> 3, key & 7
        if wire == 0:
            out.append((field, varint()))
        elif wire == 2:
            n = varint()
            if i + n > len(b):
                raise ValueError("a truncated field")
            out.append((field, b[i:i + n]))
            i += n
        else:
            raise ValueError(f"wire type {wire} in a Tron transaction")
    return out


TRIGGER, CREATE, TRANSFER, PERMISSION_UPDATE = 31, 30, 1, 46  # Transaction.Contract.ContractType
_TYPE_NAMES = {TRIGGER: "TriggerSmartContract", CREATE: "CreateSmartContract", TRANSFER: "TransferContract",
               PERMISSION_UPDATE: "AccountPermissionUpdateContract"}


def tron_addr(address: str) -> bytes:
    """The 21 bytes (0x41 and the 20) of a 0x address, as a transaction holds it."""
    raw = bytes.fromhex(address[2:])
    if len(raw) != 20:
        raise ValueError(f"not a 20-byte address: {address!r}")
    return bytes([TRON_PREFIX]) + raw


def tron_contract(kind: int, value: bytes, permission_id: int = 0) -> bytes:
    """Transaction.Contract: its type and its parameter (google.protobuf.Any)."""
    url = "type.googleapis.com/protocol." + _TYPE_NAMES[kind]
    return pb_int(1, kind) + pb_bytes(2, pb_bytes(1, url) + pb_bytes(2, value)) + pb_int(5, permission_id)


def trigger_value(owner: str, contract: str, data: bytes, call_value: int = 0) -> bytes:
    """TriggerSmartContract: owner_address, contract_address, call_value, data."""
    return pb_bytes(1, tron_addr(owner)) + pb_bytes(2, tron_addr(contract)) + pb_int(3, call_value) + pb_bytes(4, data)


_ABI_TYPES = {"constructor": 1, "function": 2, "event": 3, "fallback": 4, "receive": 5, "error": 6}  # Entry.EntryType
_ABI_MUTABILITY = {"pure": 1, "view": 2, "nonpayable": 3, "payable": 4}  # Entry.StateMutabilityType


def abi_value(abi: list[dict]) -> bytes:
    """SmartContract.ABI from a solc ABI, as java-tron's deploycontract builds it: each entry's anonymous,
    name, inputs, outputs, type and stateMutability (each parameter's indexed, name, type); solc's
    internalType is not kept. ValueError for a tuple parameter (the ABI has no place for its parts) or
    an unknown entry type."""
    def param(p: dict) -> bytes:
        if p["type"].startswith("tuple"):
            raise ValueError(f"a tuple parameter ({p.get('name')!r}) has no place in a Tron ABI")
        return pb_int(1, bool(p.get("indexed"))) + pb_bytes(2, p.get("name", "")) + pb_bytes(3, p["type"])

    def entry(e: dict) -> bytes:
        if e["type"] not in _ABI_TYPES:
            raise ValueError(f"an ABI entry of type {e['type']!r}")
        return (pb_int(1, bool(e.get("anonymous"))) + pb_int(2, bool(e.get("constant"))) + pb_bytes(3, e.get("name", ""))
                + b"".join(pb_bytes(4, param(p)) for p in e.get("inputs", []))
                + b"".join(pb_bytes(5, param(p)) for p in e.get("outputs", []))
                + pb_int(6, _ABI_TYPES[e["type"]]) + pb_int(7, bool(e.get("payable")))
                + pb_int(8, _ABI_MUTABILITY.get(e.get("stateMutability", ""), 0)))
    return b"".join(pb_bytes(1, entry(e)) for e in abi)


def create_value(owner: str, bytecode: bytes, name: str, energy_limit: int = 10_000_000,
                 abi: list[dict] | None = None) -> bytes:
    """CreateSmartContract: owner_address and new_contract (SmartContract: origin_address, abi, bytecode,
    consume_user_resource_percent 100: each caller pays its own energy, name, origin_energy_limit). With
    `abi` (a solc ABI) the chain keeps it with the contract, for explorers and wallets; without, an
    empty abi (field 3) is written out, as java-tron's own builder does."""
    sc = (pb_bytes(1, tron_addr(owner)) + (pb_bytes(3, abi_value(abi)) if abi else b"\x1a\x00") + pb_bytes(4, bytecode)
          + pb_int(6, 100) + pb_bytes(7, name) + pb_int(8, energy_limit))
    return pb_bytes(1, tron_addr(owner)) + pb_bytes(2, sc)


def transfer_value(owner: str, to: str, sun: int) -> bytes:
    """TransferContract: TRX (sun) from owner to `to`."""
    return pb_bytes(1, tron_addr(owner)) + pb_bytes(2, tron_addr(to)) + pb_int(3, sun)


def tron_raw(contract: bytes, ref_block_bytes: bytes, ref_block_hash: bytes, expiration_ms: int, timestamp_ms: int,
             fee_limit: int = 0) -> bytes:
    """Transaction.raw: ref_block_bytes, ref_block_hash, expiration, one contract, timestamp, fee_limit."""
    return (pb_bytes(1, ref_block_bytes) + pb_bytes(4, ref_block_hash) + pb_int(8, expiration_ms)
            + pb_bytes(11, contract) + pb_int(14, timestamp_ms) + pb_int(18, fee_limit))


def tron_raw_fields(raw: bytes) -> dict:
    """A Transaction.raw read back: its fields, and its one contract's type and parameter value.
    ValueError if it holds anything else (a memo, a second contract, ...)."""
    out: dict = {}
    for f, v in pb_fields(raw):
        name = {1: "ref_block_bytes", 4: "ref_block_hash", 8: "expiration", 11: "contract", 14: "timestamp",
                18: "fee_limit"}.get(f)
        if name is None or name in out:
            raise ValueError(f"a transaction with field {f}{' twice' if name else ''}")
        out[name] = v
    c = dict(pb_fields(out.pop("contract", b"")))
    anyv = dict(pb_fields(c.get(2, b"")))
    out.update(type=c.get(1), type_url=anyv.get(1, b"").decode(), value=anyv.get(2, b""), permission_id=c.get(5, 0))
    return out


def tron_tx_bytes(raw: bytes, signatures: list[bytes]) -> bytes:
    """Transaction: raw_data and its signatures."""
    return pb_bytes(1, raw) + b"".join(pb_bytes(2, s) for s in signatures)


def tron_sign(key, txid: bytes) -> bytes:
    """65 bytes r ‖ s ‖ v (v 27 or 28, as java-tron and TronWeb take it) over a transaction's id, the
    sha256 of its raw bytes. The key signs the hash itself: nothing a node built."""
    s = Account.unsafe_sign_hash(txid, key)
    return s.r.to_bytes(32, "big") + s.s.to_bytes(32, "big") + bytes([s.v])


def tron_signer(txid: bytes, sig: bytes) -> str:
    """The 0x address that made a transaction's signature (v 0, 1, 27 or 28)."""
    v = sig[64] if sig[64] >= 27 else sig[64] + 27
    return Account._recover_hash(txid, vrs=(v, int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:64], "big")))


def http_json(url: str, body: dict, tries: int = 4, timeout: float = 30):
    """POST a JSON body to a Tron node's HTTP API (as post_json: 429 and 5xx answers are waited out)."""
    return post_json(url, body, tries=tries, timeout=timeout)


class TronRefused(RuntimeError):
    """A node refused a transaction before it left (bandwidth, a bad signature, a failed validation)."""


class Tron(Evm):
    """Tron (USDT TRC-20 only) behind the same interface the services use on an EVM chain. Reads go over
    Tron's JSON-RPC (the chain's `rpc` and `rpc_fallbacks`): eth_call ("latest" only), eth_getLogs (at most
    5,000 blocks a call, and the caller caps the range at the final block itself), eth_getBlockByNumber
    ("finalized" is the solidified block, about 19 blocks or 57 s behind), receipts, batches. Sending uses
    its HTTP API (`http`): every transaction is built and signed here (protocol buffers, sha256 txID,
    secp256k1), never one a node built; chain parameters and fee estimates come from there too. Every
    endpoint, JSON-RPC and HTTP, is checked to serve the configured chain before its first use.

    No nonces: a transaction names a recent block (TaPoS) and lapses at its expiration. Energy is paid
    in TRX (sun, 6 decimals): each transaction carries a fee_limit, the most it may burn, estimated from a
    simulation (triggerconstantcontract) at the chain's energy price and capped by `fee_limit_trx`."""

    EXPIRATION_S = 60  # a transaction lapses this long after the block it was built on
    SIMULATE_PAUSE_S = 1.5  # between the tries of a simulation that reverted
    FEE_MARGIN = 1.3  # fee_limit: the simulated energy, and this much more
    BYTES_EXTRA = 70  # a transaction's bandwidth: its bytes, its signature and the node's own overhead

    def __init__(self, url: str, fallbacks: list[str] | tuple = (), chain_id: int | None = None, quick: bool = False,
                 http: list[str] | tuple = (), fee_limit_trx: float | None = None, log_max: dict | None = None):
        super().__init__(url, fallbacks=fallbacks, chain_id=chain_id, quick=quick, log_max=log_max)
        self.http_urls = [u.rstrip("/") for u in http] or [re.sub(r"/jsonrpc/?$", "", url).rstrip("/")]
        self.http_at = 0
        self.http_checked: set[str] = set()
        self.fee_limit_trx = fee_limit_trx
        self._params: tuple[float, dict] | None = None

    def _one(self, i: int, url: str):
        at = i % len(self.http_urls)
        return Tron(url, chain_id=self.chain_id, quick=True, http=self.http_urls[at:] + self.http_urls[:at], fee_limit_trx=self.fee_limit_trx,
                    log_max=self.log_max)

    # ---------- the HTTP API ----------

    def _http_check(self, url: str) -> None:
        """An HTTP endpoint is used once its genesis block shows the configured chain: Tron's chain id is
        the last 4 bytes of the genesis block's id (as eth_chainId and the TVM's CHAINID give it)."""
        if self.chain_id is None or url in self.http_checked:
            return
        g = http_json(url + "/wallet/getblockbynum", {"num": 0}, tries=2, timeout=15)
        got = int(str(g.get("blockID", ""))[-8:] or "0", 16) if isinstance(g, dict) else 0
        if got != self.chain_id:
            raise WrongChain(f"{url} serves chain {got}, not the config's {self.chain_id}")
        self.http_checked.add(url)

    def api(self, path: str, body: dict | None = None, check=None) -> dict:
        """POST to the HTTP API in use (checked to serve the configured chain); if it fails, to the next
        ones in turn. An answer that is not an object, or a rate limit, counts as a failure, and so does one
        `check(answer)` finds wrong (its text)."""
        for n in range(len(self.http_urls)):
            at = (self.http_at + n) % len(self.http_urls)
            url, last = self.http_urls[at], n == len(self.http_urls) - 1
            try:
                self._http_check(url)
                out = http_json(url + path, body or {}, tries=2 if len(self.http_urls) > 1 else 4)
                if not isinstance(out, dict) or any(r in str(out.get("Error", "")).lower() for r in RATE_LIMITED):
                    raise ValueError(f"answered with {str(out)[:120]}")
                wrong = check(out) if check else None
                if wrong:
                    raise ValueError(wrong)
            except (OSError, ValueError, json.JSONDecodeError) as e:
                if last:
                    raise
                print(f"{time.strftime('%H:%M:%S')} [tron] {url} failed ({type(e).__name__}: {e}); trying the next "
                      "endpoint", flush=True)
                continue
            self.http_at = at
            return out
        raise RuntimeError("no HTTP endpoint")  # not reached: the last one raises

    def params(self) -> dict:
        """The chain's parameters (getEnergyFee: sun per energy; getTransactionFee: sun per byte of
        bandwidth; getMaxFeeLimit), read again every 10 minutes."""
        if not self._params or time.time() - self._params[0] > 600:
            got = self.api("/wallet/getchainparameters")
            self._params = (time.time(), {p["key"]: int(p.get("value", 0)) for p in got.get("chainParameter", [])})
        return self._params[1]

    # ---------- reads ----------

    def call(self, to: str, sig: str, args: tuple = (), out: tuple = (), sender: str | None = None,
             block: int | None = None):
        """eth_call; None if it reverts. Tron's eth_call takes only "latest". With `block`, the latest
        state, read only if the endpoint's head (eth_blockNumber, asked first) has reached that block, else
        None (no answer). The two are separate requests, and a load-balanced endpoint may answer the call
        from a backend a block or two behind the one that gave its head: the state is then a little older
        than `block`, and an agreed read (chain.agreed) sees endpoints disagree and reads again. Every
        caller that pins a block on an outside chain is fine with that: an escrow
        lock (hashlock.base_lock) never changes its terms once made, and only `settled`, `claimed_at` and
        `owed` move forward, so a newer state can only show it further along (a lock that endpoints see
        at different stages gives no agreement, and is read again); a stablecoin's feed on Tron is read
        only live, never at a block (prices.coin_usd6 values a past Tron trade at 1 USD)."""
        if block is not None and self.block_number() < block:
            return None
        return super().call(to, sig, args, out, sender)

    def call_many(self, calls: list[tuple], chunk: int = 100) -> list:
        return super().call_many(calls, chunk)  # Tron's JSON-RPC takes batches (trongrid, publicnode, drpc)

    def latest_time(self) -> int:
        """The latest block's time, in seconds (Tron's JSON-RPC has no "pending" block)."""
        return int(self.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)

    def info(self, txh: str) -> dict:
        """The HTTP API's transaction info: fee (sun), energy, result ("SUCCESS", "REVERT",
        "OUT_OF_ENERGY", ...), contract_address of a deployment; {} until it is in a block."""
        return self.api("/wallet/gettransactioninfobyid", {"value": txh.removeprefix("0x")})

    def receipt(self, txh: str, old: bool = False) -> dict | None:
        """The JSON-RPC receipt (status, logs, block, energy as gasUsed), with the TRX the transaction
        burned in `fee_wei` (sun: Tron's coin has 6 decimals), `result` (SUCCESS, REVERT, OUT_OF_ENERGY,
        ...) and a deployment's `contractAddress` (0x), from the HTTP API."""
        rc = self.rpc_result("eth_getTransactionReceipt", [txh])
        if not rc:
            return None
        rc["status_ok"] = int(rc.get("status") or "0x0", 16) == 1
        rc["gas"] = int(rc.get("gasUsed") or "0x0", 16)
        rc["block"] = int(rc["blockNumber"], 16)
        rc["transactionHash"] = txh  # as in Evm.receipt
        try:
            inf = self.info(txh)
        except (OSError, ValueError, RuntimeError):
            inf = {}
        rc["fee_wei"] = int(inf.get("fee", 0))
        rc["info_seen"] = bool(inf)  # the HTTP API's node has the transaction's block too
        rc["result"] = (inf.get("receipt") or {}).get("result", "SUCCESS" if rc["status_ok"] else "FAILED")
        if inf.get("contract_address") and not rc.get("contractAddress"):
            rc["contractAddress"] = tron_hex(inf["contract_address"])
        return rc

    # ---------- sending ----------

    def simulate(self, sender: str, to: str | None, data: bytes) -> int:
        """The energy a call (or, with `to` None, a deployment) uses, as a node simulates it now
        (triggerconstantcontract; its energy_used counts the dynamic energy penalty of a busy contract,
        like mainnet USDT's, which it also shows apart as energy_penalty). RuntimeError with the revert
        data if it would revert."""
        body = {"owner_address": tron_addr(sender).hex(), "data": data.hex()}
        if to:
            body.update(contract_address=tron_addr(to).hex(), call_value=0)
        def estimated(g: dict) -> str | None:  # a simulation that passed must say what it used
            r = g.get("result") or {}
            if r.get("result") and not r.get("message") and int(g.get("energy_used") or 0) <= 0:
                return "a simulation with no energy_used"
            return None
        for i in range(3):  # a node a block behind the one that had our last transaction: asked again, twice
            got = self.api("/wallet/triggerconstantcontract", body, check=estimated)
            res = got.get("result") or {}
            msg = str(res.get("message") or "")
            try:
                msg = bytes.fromhex(msg).decode(errors="replace")
            except ValueError:
                pass
            if res.get("result") and not msg:
                return int(got.get("energy_used") or 0)
            if i < 2 and self.SIMULATE_PAUSE_S:
                time.sleep(self.SIMULATE_PAUSE_S)
        out = (got.get("constant_result") or [""])[0]
        raise RuntimeError(f"triggerconstantcontract: {msg or 'refused'} 0x{out}")

    DEPLOY_CAP_TRX = 2_000  # a deployment's fee_limit cap: a contract's creation takes far more energy than a call
    # A payout (claim, refund, pay) moves USDT to its recipient: 64,285 energy to a holder of USDT, 130,285 to an
    # address that holds none (mainnet, USDT's energy factor included). A recipient that empties its balance between
    # the simulation and the block would push the call past a fee_limit of the simulated energy and FEE_MARGIN, and
    # the whole fee_limit would burn: so a payout's fee_limit has this much energy more (the 66,000 between the two,
    # and a little).
    PAYOUT_HEADROOM_ENERGY = 70_000
    PAYOUTS = frozenset(selector(s) for s in ("claim(bytes32,bytes32,bytes32)", "refund(bytes32)", "pay(bytes32,address)"))

    def fee_limit(self, energy: int, cap_trx: float | None = None, headroom: int = 0) -> int:
        """The fee_limit (sun) for a transaction that uses `energy`: at the chain's energy price, FEE_MARGIN
        more, and `headroom` energy more (a payout's: PAYOUT_HEADROOM_ENERGY); refused over `cap_trx`, by default
        the chain's `fee_limit_trx` (and always over the chain's own maximum)."""
        p = self.params()
        limit = int((energy * self.FEE_MARGIN + headroom) * p.get("getEnergyFee", 100)) + 1
        cap = min(int((cap_trx or self.fee_limit_trx or 15_000) * 10**6), p.get("getMaxFeeLimit", 15_000 * 10**6))
        if limit > cap:
            raise GasCapped(f"the transaction needs a fee_limit of {limit / 1e6:,.2f} TRX ({energy:,} energy), over "
                            f"the cap of {cap / 1e6:,.2f} TRX: not sending it")
        return limit

    def headroom(self, data: bytes) -> int:
        """The extra energy a call's fee_limit allows: a payout's PAYOUT_HEADROOM_ENERGY, else none."""
        return self.PAYOUT_HEADROOM_ENERGY if data[:4] in self.PAYOUTS else 0

    CLOCK_SKEW_S = 30  # a node whose head is further than this from our clock is not built on
    MAX_VALID_S = 120  # no transaction is signed valid for longer than this from now

    def _ref_block(self) -> tuple[bytes, bytes, int]:
        """(ref_block_bytes, ref_block_hash, the block's time in ms) of the latest block: TaPoS ties a
        transaction to the chain it was built on. From an endpoint whose head is within CLOCK_SKEW_S of this
        machine's clock (Tron makes a block every 3 s): a stale node would give transactions that lapse at
        once, a lying one could stretch how long a signed transaction stays valid; the next endpoint is
        asked then."""
        def skew(b: dict) -> str | None:
            try:
                t = int(b["block_header"]["raw_data"]["timestamp"]) / 1000
                if len(bytes.fromhex(b["blockID"])) != 32:
                    raise ValueError("a block id that is not 32 bytes")
            except (KeyError, TypeError, ValueError) as e:  # no usable head: the next endpoint
                return f"no usable head block ({type(e).__name__}: {e})"
            return f"its head is {t - time.time():+.0f} s from our clock" if abs(t - time.time()) > self.CLOCK_SKEW_S else None
        b = self.api("/wallet/getnowblock", check=skew)
        bid = bytes.fromhex(b["blockID"])
        return bid[6:8], bid[8:16], int(b["block_header"]["raw_data"]["timestamp"])

    def build(self, sender: str, kind: int, value: bytes, fee_limit: int = 0,
              permission_id: int = 0) -> tuple[bytes, bytes]:
        """A transaction's raw bytes and id, built here on the latest block; valid EXPIRATION_S after that
        block's time, and never past MAX_VALID_S from now by this machine's clock."""
        rb, rh, t_ms = self._ref_block()
        expiration = t_ms + self.EXPIRATION_S * 1000
        if expiration > (time.time() + self.MAX_VALID_S) * 1000:
            raise RuntimeError(f"a transaction built now would stay valid until {expiration // 1000}: over "
                               f"{self.MAX_VALID_S} s from now; not signing it")
        raw = tron_raw(tron_contract(kind, value, permission_id), rb, rh, expiration, t_ms, fee_limit)
        return raw, _sha256(raw)

    def known(self, txid: str, urls: list[str] | None = None) -> bool:
        """Whether any HTTP endpoint (of `urls`) has the transaction, in a block or waiting to be."""
        for url in urls or self.http_urls:
            for path in ("/wallet/gettransactionbyid", "/wallet/gettransactionfrompending"):
                try:
                    self._http_check(url)
                    if (http_json(url + path, {"value": txid.removeprefix("0x")}, tries=1, timeout=10) or {}).get("txID"):
                        return True
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
        return False

    def _broadcast(self, tx: bytes) -> dict:
        """Broadcasts to the endpoints in turn. One that fails without an answer (a timeout, a dropped connection)
        may have taken it: from then on the transaction is looked up on the endpoints before another refusal
        counts, so it is never taken for refused (and built again) while it may land. Raises if no endpoint
        answered and none has it: the outcome is then unknown, and the journal keeps it as sent."""
        txid = _sha256(dict(pb_fields(tx))[1]).hex()
        unknown: Exception | None = None
        for n in range(len(self.http_urls)):
            at = (self.http_at + n) % len(self.http_urls)
            url = self.http_urls[at]
            try:
                self._http_check(url)
                if unknown and self.known(txid, [url]):
                    return {"ok": True, "code": "DUP_TRANSACTION_ERROR", "message": "taken by an endpoint that timed out"}
                r = http_json(url + "/wallet/broadcasthex", {"transaction": tx.hex()}, tries=1)
                if not isinstance(r, dict):
                    raise ValueError(f"answered with {str(r)[:120]}")
            except (OSError, ValueError, json.JSONDecodeError) as e:
                unknown = e
                continue
            self.http_at = at
            break
        else:
            if self.known(txid):
                return {"ok": True, "code": "DUP_TRANSACTION_ERROR", "message": "taken by an endpoint that timed out"}
            raise RuntimeError(f"broadcast: no endpoint answered ({type(unknown).__name__}: {unknown})")
        if unknown and not r.get("result") and str(r.get("code")) != "DUP_TRANSACTION_ERROR" and self.known(txid):
            return {"ok": True, "code": "DUP_TRANSACTION_ERROR", "message": "taken by an endpoint that timed out"}
        msg = str(r.get("message") or "")
        try:
            msg = bytes.fromhex(msg).decode(errors="replace")
        except ValueError:
            pass
        if r.get("result"):  # every other endpoint gets it too: one alone could keep it to itself
            for other in (u for u in self.http_urls if u != url):
                threading.Thread(target=self._hand, args=(other, tx), daemon=True).start()
        return {"ok": bool(r.get("result")), "code": str(r.get("code") or ""), "message": msg[:300]}

    def _hand(self, url: str, tx: bytes) -> None:
        with contextlib.suppress(RuntimeError, OSError, ValueError):
            self._http_check(url)
            http_json(url + "/wallet/broadcasthex", {"transaction": tx.hex()}, tries=1)

    def send_contract(self, acct, kind: int, value: bytes, fee_limit: int = 0, on_send=None,
                      wait: bool = True, signers: list | None = None, permission_id: int = 0,
                      owner: str | None = None, extra_sun: int = 0) -> dict:
        """Builds, signs and broadcasts a transaction of one contract (`kind`, its encoded `value`) from
        `acct`, then waits for its receipt (`wait`). A multi-signature account's transaction names its
        `owner` (the account), the permission it uses (`permission_id`: 2, the first active one) and is
        signed by each of `signers` (accounts with keys), in place of `acct`. Before signing: the node must
        serve the chain this process checked, and the account must hold `fee_limit`, the bandwidth and
        `extra_sun` (a multi-signature fee) in TRX. `on_send(info)` hears of each signed transaction before
        it is broadcast ({"tx", "nonce": None, "gas_price", "expiration"}), and again with "rejected" if the
        node refused it. A transaction a node already has (sent twice) is fine; one that lapsed or named a
        block the node does not know is built again."""
        signers = signers or [acct]
        payer = owner or acct.address
        chain_id = self.signing_chain_id()
        if self.checked_chain_id is not None and chain_id != self.checked_chain_id:
            raise RuntimeError(f"{self.url} is now chain {chain_id}, not chain {self.checked_chain_id} as checked: "
                               "not signing for it")
        p = self.params()
        last = ""
        for _ in range(3):
            raw, txid = self.build(payer, kind, value, fee_limit, permission_id)
            tx = tron_tx_bytes(raw, [tron_sign(k.key, txid) for k in signers])
            need = fee_limit + extra_sun + (len(tx) + self.BYTES_EXTRA) * p.get("getTransactionFee", 1000)
            have = self.balance_wei(payer)
            if have < need:
                raise RuntimeError(f"{tron_b58(payer)} holds {have / 1e6:,.6f} TRX: this transaction may burn up "
                                   f"to {need / 1e6:,.6f} TRX for energy and bandwidth; send it TRX first")
            info = {"tx": "0x" + txid.hex(), "nonce": None, "gas_price": p.get("getEnergyFee", 100),
                    "expiration": tron_raw_fields(raw)["expiration"] // 1000}
            if on_send:
                on_send(info)
            r = self._broadcast(tx)
            if r["ok"] or r["code"] == "DUP_TRANSACTION_ERROR":  # sent, or sent before (a retried request)
                break
            last = f"{r['code']}: {r['message']}"
            if on_send:  # refused: it never left
                on_send({**info, "rejected": last[:200]})
            if r["code"] in ("TRANSACTION_EXPIRATION_ERROR", "TAPOS_ERROR", "SERVER_BUSY", "NO_CONNECTION",
                             "NOT_ENOUGH_EFFECTIVE_CONNECTION"):
                time.sleep(1)
                continue  # built again on a newer block
            if r["code"] == "BANDWITH_ERROR":
                raise TronRefused(f"{tron_b58(payer)} has too little TRX for the bandwidth of the transaction "
                                  f"({last})")
            raise TronRefused(f"broadcast refused: {last}")
        else:
            raise TronRefused(f"broadcast refused: {last}")
        txh = info["tx"]
        if not wait:
            return {"transactionHash": txh, "nonce": None, "gas_price": info["gas_price"],
                    "expiration": info["expiration"]}
        end, pause = min(time.time() + self.RECEIPT_WAIT_S, info["expiration"] + 30), 1.0
        while time.time() < end:
            rc = self._receipt_yet(txh)
            if rc and rc["info_seen"]:  # both APIs know it: the next transaction's simulation sees its effect
                return rc
            time.sleep(pause)
            pause = min(pause * 1.5, 3)
        rc = self._receipt_yet(txh)
        if rc:
            return rc
        raise NoReceipt(f"no receipt for {txh}", {"tx": txh, "nonce": None, "expiration": info["expiration"]})

    def send(self, acct, to: str | None, data: bytes = b"", value_wei: int = 0, gas: int | None = None,
             on_send=None, wait: bool = True, max_gas: int | None = None, fee_bump: float = 1.0,
             replace: dict | None = None, wait_s: float | None = None, cap_trx: float | None = None,
             max_bump: float | None = None) -> dict:
        """A contract call (TriggerSmartContract), or with `to` None a deployment (CreateSmartContract),
        signed here; waits for its receipt (`wait`). Nothing here sends TRX with a call (`value_wei` refused):
        the escrow takes none. `gas`: the energy to allow, for a call expected to revert (a simulation of it
        fails); else it is simulated first, and a call that would revert is not sent. A payout's fee_limit has
        PAYOUT_HEADROOM_ENERGY more. `max_gas`: a call simulated to use more energy than this is not sent
        (GasCapped), nor one whose fee_limit is over `cap_trx` (default the chain's fee_limit_trx). Tron has no
        fee market and no nonces: `fee_bump`, `max_bump` and `replace` change nothing (a transaction lapses a minute after
        it was built, and is built again); `wait_s` is not used (it waits until the transaction lapses)."""
        if value_wei:
            raise ValueError("no TRX goes with a contract call on Tron (the escrow takes USDT only)")
        energy = gas if gas is not None else self.simulate(acct.address, to, data)
        if max_gas is not None and energy > max_gas:
            raise GasCapped(f"the call needs {energy:,} energy, over the cap of {max_gas:,}: not sending it")
        if to is None:
            fee = self.fee_limit(energy, max(self.fee_limit_trx or 0, self.DEPLOY_CAP_TRX))
            return self.send_contract(acct, CREATE, create_value(acct.address, data, "TronEscrow"), fee, on_send)
        fee = self.fee_limit(energy, cap_trx, self.headroom(data))
        return self.send_contract(acct, TRIGGER, trigger_value(acct.address, to, data), fee, on_send, wait=wait)

    STEP_ENERGY = 300_000  # a page step's energy when its call can't be simulated yet (a lock before its approve lands)

    def step(self, name: str, chain_id: int, to: str, sig: str, args: tuple, sender: str | None = None) -> dict:
        """A transaction for a page's TronWeb: transactionBuilder.triggerSmartContract(to, function, {feeLimit,
        callValue: 0, rawParameter: parameter}, [], owner). The contract as T…, the function's signature, its
        ABI-encoded arguments without the selector, and the fee_limit in sun: the call simulated from
        `sender` where it can be (else STEP_ENERGY), with FEE_MARGIN, capped by fee_limit_trx."""
        data = calldata(sig, args)
        try:
            energy = self.simulate(sender, to, data) if sender else self.STEP_ENERGY
        except (RuntimeError, OSError, ValueError):
            energy = self.STEP_ENERGY
        return {"chain": name, "kind": "tron", "chainId": hex(chain_id), "to": tron_b58(to), "function": sig,
                "parameter": data[4:].hex(), "data": "0x" + data.hex(),
                "fee_limit": self.fee_limit(max(energy, 1), headroom=self.headroom(data)),
                "value": "0x0", "what": sig.split("(")[0]}

    def send_trx(self, acct, to: str, sun: int, on_send=None) -> dict:
        """TRX (in sun) from `acct` to `to`: a TransferContract (bandwidth only, and 1 TRX more to a new
        account)."""
        return self.send_contract(acct, TRANSFER, transfer_value(acct.address, to, sun), 0, on_send)


def log_limits(c: dict) -> dict[str, int]:
    """The most blocks of logs each of a chain's endpoints takes at once, by its address, for those that have such a limit
    (the chain's config `c`: `log_max`); 0 for those that give none (`no_logs`)."""
    return {**dict.fromkeys(c.get("no_logs", ()), 0), **c.get("log_max", {})}


def _outside(c: dict, url: str | None = None, quick: bool = False):
    """The access to an outside chain of the config `c`: Tron (kind tron) or an EVM chain. With `url`,
    that one endpoint alone (a peer of `agreed`)."""
    if c.get("kind") == "tron":
        return Tron(url or c["rpc"], fallbacks=() if url else c.get("rpc_fallbacks", ()), chain_id=c.get("chain_id"),
                    quick=quick, http=c.get("http", ()), fee_limit_trx=c.get("fee_limit_trx"), log_max=log_limits(c))
    if url:
        return Evm(url, quick=quick, log_max=log_limits(c))
    return Evm(c["rpc"], fallbacks=c.get("rpc_fallbacks", ()), chain_id=c.get("chain_id"), log_max=log_limits(c))


# The Bittensor chain's EVM. Its main public node keeps only the last 256 blocks or so (their state, receipts and logs
# too): what is older is read from `bittensor.rpc_fallbacks`, the archive nodes.
BT = Evm(CONFIG["bittensor_rpc"], base_fee_only=True, chain_id=bittensor_chain_id(CONFIG),
         past=CONFIG.get("bittensor", {}).get("rpc_fallbacks", ()) if bittensor_chain_id(CONFIG) else ())
# The same node over websocket, for the Bittensor SDK (validators, the metagraph).
WS = CONFIG.get("bittensor_ws") or re.sub(r"^http", "ws", CONFIG["bittensor_rpc"])
CHAIN_CONFIG = CONFIG["chains"]  # the outside chains: Base, Arbitrum, BSC, ..., and Tron (kind tron)
# each with its free public fallback endpoints, if the config lists any (rpc_fallbacks)
OUTSIDE = {name: _outside(c) for name, c in CHAIN_CONFIG.items()}


def eth_call(to: str, sig: str, args: tuple = (), out: tuple = (), sender: str | None = None,
             block: int | None = None):
    return BT.call(to, sig, args, out, sender, block)


# ---------- facts that move money, confirmed by several endpoints ----------
# A party locks its funds, or hands over its secret, only on what `agree` (default 2) independent
# endpoints of the chain give alike: the chain's `rpc` and its `rpc_fallbacks` (for Bittensor,
# `bittensor_rpc` and `bittensor.rpc_fallbacks`). One lying, broken or lagging endpoint can then make
# it wait, never act. With one endpoint configured (local chains), its answer stands, as before.
# Independent means another node each: Bittensor's main endpoint, the pacer, is asked for its first node
# only, never for a spare that is one of the fallbacks too (common.main_node).

class Disagreement(RuntimeError):
    """Too few of a chain's endpoints gave the same answer."""


def chain_config(chain: str) -> dict:
    """The config of `chain`: "bittensor", or an outside chain's name."""
    return CONFIG.get("bittensor", {}) if chain == "bittensor" else CHAIN_CONFIG[chain]


def evm_of(chain: str) -> Evm:
    return BT if chain == "bittensor" else OUTSIDE[chain]


def endpoints(chain: str) -> list[str]:
    """Every endpoint of `chain` the config names, the main one first."""
    first = main_node(CONFIG) if chain == "bittensor" else CHAIN_CONFIG[chain]["rpc"]
    return list(dict.fromkeys([first, *chain_config(chain).get("rpc_fallbacks", ())]))


def quorum(chain: str) -> int:
    """How many of `chain`'s endpoints must give the same answer: `agree` (default 2), at most as
    many as there are."""
    return max(1, min(int(chain_config(chain).get("agree", 2)), len(endpoints(chain))))


_peers: dict[tuple[str, str], Evm] = {}
_chain_ids: dict[tuple[str, str], int] = {}


def _peer(chain: str, url: str) -> Evm:
    """One endpoint of `chain` on its own, once it has shown it serves that chain (an endpoint of
    another chain would agree with nothing true)."""
    if (chain, url) not in _chain_ids:
        want = CHAIN_CONFIG[chain].get("chain_id") if chain != "bittensor" else bittensor_chain_id(CONFIG)
        if want is None:  # a config that names none: the chain the main endpoint serves
            main = endpoints(chain)[0]
            want = _chain_ids.get((chain, main)) or int(Evm(main, quick=True).rpc_result("eth_chainId", []), 16)
            _chain_ids[(chain, main)] = want
        got = int(Evm(url, quick=True).rpc_result("eth_chainId", []), 16)
        if got != want:
            raise Disagreement(f"{url} serves chain {got}, not {want}")
        _chain_ids[(chain, url)] = got
    if (chain, url) not in _peers:
        _peers[(chain, url)] = Evm(url, base_fee_only=True, quick=True) if chain == "bittensor" else \
            _outside(CHAIN_CONFIG[chain], url, quick=True)
    return _peers[(chain, url)]


def agreed(chain: str, read, tries: int = 3, pause: float = 2.0, budget: float = 20.0):
    """`read(evm)` as `quorum(chain)` of the chain's endpoints answer it alike (None, or a failed
    read, is no answer). Asked again up to `tries` rounds `pause` seconds apart (one endpoint may be
    a block behind); then Disagreement. Each endpoint gets one short try (see QUICK), and no new
    read starts once `budget` seconds have passed, so a round ends about `budget` plus one short try
    after it began. With a quorum of one, the main endpoint's answer, as is."""
    need = quorum(chain)
    if need <= 1:
        return read(evm_of(chain))
    why = "no answer"
    stop = time.time() + budget
    for i in range(tries):
        got: list = []
        for url in endpoints(chain):
            if time.time() > stop:
                why = "out of time"
                break
            try:
                v = read(_peer(chain, url))
            except Exception as e:  # noqa: BLE001 - a failed endpoint is no answer
                why = f"{url}: {type(e).__name__}: {str(e)[:120]}"
                continue
            if v is None:
                why = f"{url}: no answer"
                continue
            got.append(v)
            if got.count(v) >= need:
                return v
        if len(got) > 1:
            why = f"{len(got)} answers, {max(got.count(v) for v in got)} alike"
        if i < tries - 1 and time.time() + pause < stop:
            time.sleep(pause)
        elif time.time() > stop:
            break
    raise Disagreement(f"{chain}: {need} endpoints did not give the same answer ({why})")


def first_answer(chain: str, read):
    """`read(evm)` as the first of the chain's endpoints that answers has it, each asked with one short try (QUICK); if none
    does, as evm_of has it, which waits longer. It is one node's word: only for what need not be `agreed`."""
    for url in endpoints(chain):
        with contextlib.suppress(Exception):  # a failed endpoint is no answer
            return read(_peer(chain, url))
    return read(evm_of(chain))


# ---------- precompile views ----------

def gamma_deposit(netuid: int, hotkey: bytes) -> dict:
    r = eth_call(GAMMA, "getGammaDeposit(uint16,bytes32)", (netuid, hotkey),
                 ("bool", "bytes32", "uint64", "bool", "uint64", "uint64"))
    exists, coldkey, balance, has_cap, cap, spendable = r
    return {"exists": exists, "coldkey": coldkey, "balance": balance, "has_cap": has_cap,
            "cap": cap, "spendable": spendable}


def gamma_spent(netuid: int, service: bytes, hotkey: bytes) -> int:
    return eth_call(GAMMA, "getGammaSpent(uint16,bytes32,bytes32)", (netuid, service, hotkey), ("uint64",))


def sim_mint_gamma(netuid: int, rao: int):
    return eth_call(GAMMA, "simMintGamma(uint16,uint64)", (netuid, rao), ("uint64", "uint64", "uint64"))


def sim_mint_gamma_with_stake(netuid: int, alpha: int):
    return eth_call(GAMMA, "simMintGammaWithStake(uint16,uint64)", (netuid, alpha), ("uint64", "uint64", "uint64"))


def sim_sell_alpha(netuid: int, alpha: int) -> int:
    """TAO (rao) the pool would pay for `alpha` now."""
    return eth_call(ALPHA, "simSwapAlphaForTao(uint16,uint64)", (netuid, alpha), ("uint256",))


def subnet_gamma_on(netuid: int) -> bool:
    return bool(eth_call(GAMMA, "getGammaEnabled()", (), ("bool",))) and bool(
        eth_call(SUBNET, "getSubnetGammaEnabled(uint16)", (netuid,), ("bool",)))


def hotkey_owner(hotkey: bytes):
    return eth_call(STAKING, "getHotkeyOwner(bytes32)", (hotkey,), ("bool", "bytes32"))


def stake_of(hotkey: bytes, coldkey: bytes, netuid: int, block: int | None = None) -> int:
    return eth_call(STAKING, "getStake(bytes32,bytes32,uint256)", (hotkey, coldkey, netuid), ("uint256",),
                    block=block)


def pool_at(netuid: int, block: int) -> dict:
    """The subnet pool's reserves and volume at a block."""
    return {"tao_in": eth_call(ALPHA, "getTaoInPool(uint16)", (netuid,), ("uint64",), block=block),
            "alpha_in": eth_call(ALPHA, "getAlphaInPool(uint16)", (netuid,), ("uint64",), block=block),
            "volume": eth_call(ALPHA, "getSubnetVolume(uint16)", (netuid,), ("uint256",), block=block)}


# ---------- Subtensor storage, read over the same JSON-RPC ----------

_M = 2**64 - 1
_P1, _P2, _P3, _P4, _P5 = (11400714785074694791, 14029467366897019727, 1609587929392839161, 9650029242287828579,
                           2870177450012600261)


def _rotl(x: int, r: int) -> int:
    return ((x << r) | (x >> (64 - r))) & _M


def _round(acc: int, lane: int) -> int:
    return (_rotl((acc + lane * _P2) & _M, 31) * _P1) & _M


def _xxh64(data: bytes, seed: int) -> int:
    n, i = len(data), 0
    if n >= 32:
        v = [(seed + _P1 + _P2) & _M, (seed + _P2) & _M, seed, (seed - _P1) & _M]
        while i + 32 <= n:
            for j in range(4):
                v[j] = _round(v[j], int.from_bytes(data[i + 8 * j:i + 8 * j + 8], "little"))
            i += 32
        h = (_rotl(v[0], 1) + _rotl(v[1], 7) + _rotl(v[2], 12) + _rotl(v[3], 18)) & _M
        for x in v:
            h = (((h ^ _round(0, x)) * _P1) + _P4) & _M
    else:
        h = (seed + _P5) & _M
    h = (h + n) & _M
    while i + 8 <= n:
        h = ((_rotl(h ^ _round(0, int.from_bytes(data[i:i + 8], "little")), 27) * _P1) + _P4) & _M
        i += 8
    if i + 4 <= n:
        h = ((_rotl(h ^ (int.from_bytes(data[i:i + 4], "little") * _P1 & _M), 23) * _P2) + _P3) & _M
        i += 4
    while i < n:
        h = (_rotl(h ^ (data[i] * _P5 & _M), 11) * _P1) & _M
        i += 1
    h = ((h ^ (h >> 33)) * _P2) & _M
    h = ((h ^ (h >> 29)) * _P3) & _M
    return h ^ (h >> 32)


def twox128(data: bytes) -> bytes:
    return _xxh64(data, 0).to_bytes(8, "little") + _xxh64(data, 1).to_bytes(8, "little")


def storage(pallet: str, item: str, key: bytes = b"", block: int | None = None) -> bytes | None:
    """A storage value of the Bittensor chain, SCALE-encoded; `key` is a map's hashed key. At
    `block` if given, else now."""
    k = twox128(pallet.encode()) + twox128(item.encode()) + key
    params = ["0x" + k.hex()] + ([BT.rpc_result("chain_getBlockHash", [block])] if block is not None else [])
    r = BT.rpc_result("state_getStorage", params)
    return None if r is None else bytes.fromhex(r[2:])


def _compact(b: bytes) -> tuple[int, int]:
    """A SCALE compact integer at the start of `b`: (value, bytes it took)."""
    mode = b[0] & 3
    if mode < 3:
        size = (1, 2, 4)[mode]
        return int.from_bytes(b[:size], "little") >> 2, size
    size = (b[0] >> 2) + 4
    return int.from_bytes(b[1:1 + size], "little"), 1 + size


def _blake2_128_concat(account: bytes) -> bytes:
    return hashlib.blake2b(account, digest_size=16).digest() + account


# The reads below take `ev`: the one node to ask, for what several must say alike (`agreed`); by default the main access.

def block_hash(block: int, ev=None) -> str:
    """The hash of a Bittensor block, for the reads below that take `at` (a past block's state)."""
    return (ev or BT).rpc_result("chain_getBlockHash", [block])


def staking_hotkeys(coldkey: bytes, item: str = "StakingHotkeys", at: str | None = None, ev=None) -> list[bytes]:
    """The hotkeys a coldkey has stake on (SubtensorModule.StakingHotkeys), or with `item` "OwnedHotkeys"
    the hotkeys it owns: both a Blake2_128Concat map of coldkey to a list of accounts. At the block `at`
    (its hash) if given."""
    k = twox128(b"SubtensorModule") + twox128(item.encode()) + _blake2_128_concat(coldkey)
    r = (ev or BT).rpc_result("state_getStorage", ["0x" + k.hex(), *([at] if at else [])])
    raw = bytes.fromhex(r[2:]) if r else b""
    if not raw:
        return []
    n, off = _compact(raw)
    return [raw[off + 32 * i:off + 32 * (i + 1)] for i in range(n)]


def storage_keys(prefix: bytes, at: str | None = None, ev=None) -> list[bytes]:
    """Every storage key under `prefix` (each without the prefix), at the block `at` if given."""
    p = "0x" + prefix.hex()
    out, start = [], None
    while True:
        keys = (ev or BT).rpc_result("state_getKeysPaged", [p, 1000, start, *([at] if at else [])]) or []
        out += [bytes.fromhex(k[len(p):]) for k in keys]
        if len(keys) < 1000:
            return out
        start = keys[-1]


def netuids(at: str | None = None, ev=None) -> list[int]:
    """Every subnet's netuid (the keys of SubtensorModule.NetworksAdded, an Identity-hashed map)."""
    keys = storage_keys(twox128(b"SubtensorModule") + twox128(b"NetworksAdded"), at, ev)
    return sorted(int.from_bytes(k, "little") for k in keys)


def account_flags(coldkey: bytes, at: str | None = None, ev=None) -> int:
    """A coldkey's SubtensorModule.AccountFlags (u128): 1 accepts locked alpha, 2 rejects staking-list
    growth by others (ACCOUNT_FLAGS_*); 0 when none is set."""
    k = twox128(b"SubtensorModule") + twox128(b"AccountFlags") + _blake2_128_concat(coldkey)
    r = (ev or BT).rpc_result("state_getStorage", ["0x" + k.hex(), *([at] if at else [])])
    return int.from_bytes(bytes.fromhex(r[2:]), "little") if r else 0


def conviction_locks(coldkey: bytes, at: str | None = None, ev=None) -> int:
    """How many conviction locks a coldkey holds (SubtensorModule.Lock rows, keyed coldkey, subnet,
    hotkey) and decaying-lock marks (DecayingLock, keyed coldkey, subnet)."""
    pre = twox128(b"SubtensorModule")
    return sum(len(storage_keys(pre + twox128(item) + _blake2_128_concat(coldkey), at, ev))
               for item in (b"Lock", b"DecayingLock"))


def storage_many(pallet: str, item: str, keys: list[bytes], at: str | None = None, ev=None) -> list[bytes | None]:
    """Many values of one storage item at once, in the order of `keys`: state_getStorage calls in
    JSON-RPC batches (a public node fails state_queryStorageAt now and then, and counts a batch as
    one request). At the block `at` (its hash) if given. One node alone (`ev`) is asked slowly, at most 10 a second, as
    public nodes without a key take no more."""
    prefix = twox128(pallet.encode()) + twox128(item.encode())
    full = ["0x" + (prefix + k).hex() for k in keys]
    out: list[bytes | None] = []
    size = 10 if ev else 100
    for i in range(0, len(full), size):
        if ev and i:
            time.sleep(1.0)
        body = [{"jsonrpc": "2.0", "id": n, "method": "state_getStorage", "params": [k, *([at] if at else [])]}
                for n, k in enumerate(full[i:i + size])]
        got = {x.get("id"): x for x in (ev or BT).post(body)}
        for n in range(len(body)):
            r = got.get(n) or {"error": "no answer"}
            if "error" in r:
                raise RuntimeError(f"state_getStorage: {r['error']}")
            out.append(bytes.fromhex(r["result"][2:]) if r.get("result") else None)
    return out


# Others may open a Gamma deposit for a coldkey only while it holds fewer than this, on all subnets
# together (the runtime's MAX_THIRD_PARTY_GAMMA_DEPOSITS). A pay-in to a new hotkey opens one.
MAX_THIRD_PARTY_GAMMA_DEPOSITS = 32


def gamma_deposits_by_subnet(coldkey: bytes, at: str | None = None, ev=None) -> dict[int, int]:
    """How many Gamma deposits a coldkey holds on each subnet where it holds any
    (SubtensorModule.ColdkeyGammaHotkeys), at the block `at` if given."""
    tail, nets = _blake2_128_concat(coldkey), netuids(at, ev)
    vals = storage_many("SubtensorModule", "ColdkeyGammaHotkeys", [n.to_bytes(2, "little") + tail for n in nets], at, ev)
    return {n: _compact(v)[0] for n, v in zip(nets, vals) if v and _compact(v)[0]}


def gamma_deposit_count(coldkey: bytes) -> int:
    """How many Gamma deposits a coldkey holds, on every subnet (SubtensorModule.ColdkeyGammaHotkeys)."""
    return sum(gamma_deposits_by_subnet(coldkey).values())


def total_networks() -> int:
    raw = storage("SubtensorModule", "TotalNetworks")
    return int.from_bytes(raw, "little") if raw else 0
