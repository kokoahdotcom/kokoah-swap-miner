"""A local JSON-RPC pacer in front of a rate-limited public node.

The Bittensor testnet's public node lets one address make about 100 HTTP requests a minute, and
counts a JSON-RPC batch as one request. Every service of a deployment points its `bittensor_rpc`
here; the pacer gathers the calls that arrive while it waits for its next slot and sends them
upstream as one batch, never more than `per_minute` batches a minute. What was asked in a small
request goes first: a quote or a trade's check never waits behind a list of every subnet (thousands
of calls). It also answers repeated
reads of things that cannot change from memory: a receipt, a block, logs and state at a block
number only once that block is final (the node's "finalized" block, which the pacer asks for with
its batches every FINAL_EVERY_S), and state at a block hash; the head and gas price for a few seconds.

With `spares`, other nodes of the same chain, it moves on to the next when the one in use fails, limits it or stands
still, and back once the first answers well again. Each node has its own pace. No caller ever sees the chain go back: a
node that takes over answers only with batches from a head, and a final block, as new as any given before (it says where
it stands in every batch), and what it says otherwise is dropped and asked again.

A caller that counts how many nodes agree (chain.agreed, the daily list) must not count one twice: a spare may be one of
the fallbacks it asks itself. So it asks at /main (common.main_node), where only the first node answers, or nobody.

It serves only the deployment's own services: each request carries the deployment's token
(`Authorization: Bearer`, from <state_dir>/rpc-pacer.token, which only the services' user can read;
chain.post_json sends it). A request without it is refused (401).

  rpc_pacer.py [--listen HOST:PORT] [--upstream URL] [--per-minute N]

The defaults come from the config's `rpc_pacer`. GET /stats answers its counters and its pid.
"""
from __future__ import annotations

import argparse
import collections
import hmac
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from chainids import bittensor_chain_id
from common import CONFIG, MAIN_PATH, STATE_DIR, create_private, log, node_request
from nodekeys import quiet, scrub

NAME = "rpc-pacer"
FOREVER = 3600
HEAD_S = 6  # the head and gas price: a block takes 12 s, and every service asks for the head
NEVER = {"eth_sendRawTransaction", "eth_estimateGas", "eth_getTransactionCount", "author_submitExtrinsic"}
SMALL = 25  # a request of at most so many calls goes before bigger ones, which keep a fifth of each batch
FINAL_EVERY_S = 12  # how often the pacer asks for the final block, with a batch it sends anyway
SPARED_TIMEOUT_S = 15  # a node with a spare behind it has this long to answer (its callers wait 30 s)
REST_S, REST_MAX_S = 5, 120  # a node that failed is tried again after this, doubled each time up to the most
LAG_S, LAGS = 1.0, 24  # a node that takes over and is behind is asked again after this, for as long as two blocks take
NONE_S = 10  # with no node left, each is tried again this soon
WAIT_S = 25  # ... and a call waits this long for one, then its caller gets an error (it waits 30 s itself)
TRIES = 8  # the only node is asked so often before the callers get an error
SPARED_TRIES = 4  # with spares, a call is sent so often (it may be the call that a node fails on)
STALL_S = 120  # no new final block for this long, while a spare has some: the node in use stands still
BLOCK_S = 12  # between two blocks of Bittensor
JUMP = 5  # blocks more than the time between two blocks allows: one of their numbers is wrong
DOUBTS = 3  # so many answers in a row that the chain seen so far can't have: it was that which was wrong
TOKEN_FILE = STATE_DIR / "rpc-pacer.token"


def token() -> str:
    """The pacer's token, made at the first start in the state folder (mode 600): only the swap miner's own processes can
    read it."""
    import secrets
    if not TOKEN_FILE.exists():
        create_private(TOKEN_FILE, secrets.token_hex(32).encode())  # another process may make it first
    return TOKEN_FILE.read_text().strip()


def _is_num(tag) -> bool:
    return isinstance(tag, int) or (isinstance(tag, str) and tag.startswith("0x") and len(tag) < 66)


def _is_hash(tag) -> bool:
    return isinstance(tag, str) and tag.startswith("0x") and len(tag) == 66


def _num(x) -> int | None:
    """A block's number or time as a node gives it (hex), or None for anything else."""
    return int(x, 16) if isinstance(x, str) and re.fullmatch(r"0x[0-9a-fA-F]{1,15}", x) else None


def _block(result) -> tuple[int, int] | None:
    """(number, time) of a block a node gave, or None if it is none, or one of the future."""
    n, t = (_num(result.get("number")), _num(result.get("timestamp"))) if isinstance(result, dict) else (None, None)
    return (n, t) if n is not None and t is not None and t <= time.time() + 60 else None


def _reach(block: tuple[int, int], t: float) -> float:
    """The highest number a chain with this block can be at by `t`."""
    return block[0] + max(0.0, t - block[1]) / BLOCK_S + JUMP


def _one_chain(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """Whether two blocks can be of one chain, by their numbers and times."""
    old, new = sorted((a, b))
    return new[0] <= _reach(old, new[1])


class BatchTooLarge(RuntimeError):
    """The node refused a batch for its size: it takes at most `most` calls a batch."""

    def __init__(self, most: int):
        super().__init__(f"the node takes at most {most} calls a batch")
        self.most = most


def _batch_limit(got: dict, sent: int) -> int | None:
    """If the node's one answer refused the batch for its size (e.g. -32010 "The batch request was
    too large", "Exceeded max limit of 50"), how many calls it takes (its number, or fewer than were
    sent); else None. A refusal for size is no rate limit: waiting would not help. A batch of one
    call refused is not about its size: that refusal goes to the callers as any other."""
    err = got.get("error") if isinstance(got.get("error"), dict) else {}
    text = f"{err.get('message', '')} {err.get('data', '')}".lower()
    if sent <= 1 or "batch" not in text or not any(w in text for w in ("too large", "max limit", "batch size")):
        return None
    m = re.search(r"limit of (\d+)", text) or re.search(r"(\d+)", str(err.get("data", "")))
    most = int(m.group(1)) if m else sent - 1
    return max(1, min(most, sent - 1))


class Down(RuntimeError):
    """A node could not answer, or not well enough to be used now: it rests for `wait` seconds (None: as long as its
    failures so far say)."""

    def __init__(self, why: str, wait: float | None = None):
        super().__init__(why)
        self.wait = wait


class Behind(Down):
    """A node that would take the callers back: its head or final block is older than one they were given."""


class Node:
    """One upstream, at its own pace: at most `per_minute` requests a minute, and where a node counts each call of a
    batch, `calls_per_minute` calls."""

    def __init__(self, upstream: str, per_minute: float, burst: int = 10, max_batch: int = 50, calls_per_minute: float | None = None):
        self.url, self.rate, self.burst, self.max_batch = upstream, per_minute / 60, burst, max_batch
        self.calls_rate = calls_per_minute / 60 if calls_per_minute else None
        self.tokens, self.calls, self.stamp = float(burst), float(max_batch), time.monotonic()
        self.mu = threading.Lock()
        self.down, self.until, self.fails = False, 0.0, 0  # resting until then; tried again before it is used
        self.lags = 0  # how often in a row it was behind
        self.known = False  # it has shown that it serves the chain

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or self.url

    def _gather(self) -> None:
        now = time.monotonic()
        gone, self.stamp = now - self.stamp, now
        self.tokens = min(self.burst, self.tokens + gone * self.rate)
        if self.calls_rate:
            self.calls = min(float(self.max_batch), self.calls + gone * self.calls_rate)

    def slot(self) -> None:
        """Waits until one more request fits its pace."""
        while True:
            with self.mu:
                self._gather()
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                wait = (1 - self.tokens) / self.rate
            time.sleep(wait)

    def take_calls(self, n: int) -> None:
        """Waits until `n` more calls fit, where the node counts calls."""
        while self.calls_rate:
            with self.mu:
                self._gather()
                if self.calls >= min(n, self.max_batch):
                    self.calls -= n
                    return
                wait = (min(n, self.max_batch) - self.calls) / self.calls_rate
            time.sleep(wait)

    def rest(self, wait: float | None) -> float:
        self.fails, self.lags = self.fails + 1, 0
        wait = min(REST_MAX_S, REST_S * 2 ** (self.fails - 1)) if wait is None else wait
        self.down, self.until = True, time.monotonic() + wait
        return wait


HEAD_ASK = {"jsonrpc": "2.0", "id": "head", "method": "eth_blockNumber", "params": []}
FINAL_ASK = {"jsonrpc": "2.0", "id": "final", "method": "eth_getBlockByNumber", "params": ["finalized", False]}
CHAIN_ASK = {"jsonrpc": "2.0", "id": "chain", "method": "eth_chainId", "params": []}


class Pacer:
    def __init__(self, upstream: str, per_minute: float, burst: int = 10, max_batch: int = 50, spares: list[dict] | tuple = (),
                 chain_id: int | None = None):
        self.nodes = [Node(upstream, per_minute, burst, max_batch), *(Node(**x) for x in spares)]
        if spares and not chain_id:
            raise ValueError("the rpc pacer's spares need the chain's id, so each is checked to serve it")
        self.chain_id, self.last = chain_id, self.nodes[0]  # `last`: the node whose answers the callers got last
        self.cv = threading.Condition()
        self.queue: list[dict] = []
        self.cache: dict[str, tuple[float, dict, bool]] = {}  # until when, the answer, and whether the first node gave it
        self.head = 0  # the newest block any caller was told of
        self.final, self.final_t = 0, 0.0  # the final block, and when it was last asked
        self.final_at = 0  # ... and its own time
        self.doubts = 0  # final blocks in a row that can't be of the chain seen so far
        self.batch: list[dict] = []  # the calls being asked now
        self.final_moved = time.monotonic()
        self.stats = collections.Counter()
        self.methods = collections.Counter()  # calls received, by method
        threading.Thread(target=self._run, daemon=True).start()
        if spares:
            threading.Thread(target=self._watch, daemon=True).start()

    @property
    def upstream(self) -> str:
        return self.last.url

    @property
    def max_batch(self) -> int:
        return self.nodes[0].max_batch

    # ---- what may be answered from memory, and for how long ----
    def _is_final(self, number) -> bool:
        """Whether block `number` (an int or hex) is final: at or below the node's final block."""
        try:
            n = number if isinstance(number, int) else int(str(number), 0)
        except ValueError:
            return False
        return 0 < self.final and n <= self.final

    def _ttl(self, method: str, params: list, resp: dict) -> float:
        if "result" not in resp or resp["result"] is None:
            return 0
        r = resp["result"]
        if method in ("eth_chainId", "net_version"):
            return FOREVER
        if method == "chain_getBlockHash":  # a number's hash changes with a reorg until it is final
            return FOREVER if params and self._is_final(params[0]) else 0
        if method in ("eth_getTransactionReceipt", "eth_getTransactionByHash"):
            return FOREVER if isinstance(r, dict) and r.get("blockNumber") and self._is_final(r["blockNumber"]) else 0
        if method in ("eth_blockNumber", "eth_gasPrice", "chain_getFinalizedHead", "eth_maxPriorityFeePerGas") \
                or (method == "chain_getHeader" and not params):
            return HEAD_S
        if method == "eth_getBlockByNumber" and params and _is_num(params[0]):
            return FOREVER if self._is_final(params[0]) else 0
        if method == "eth_getLogs" and params and _is_num(params[0].get("toBlock")):
            return FOREVER if self._is_final(params[0]["toBlock"]) else 0
        if method in ("eth_call", "eth_getBalance", "eth_getCode", "eth_getStorageAt") and len(params) > 1:
            if _is_hash(params[-1]) or (_is_num(params[-1]) and self._is_final(params[-1])):
                return FOREVER
            return 0
        if (method in ("state_getStorage", "state_call", "state_queryStorageAt") and len(params) == 2
                and _is_hash(params[1])) or (method == "state_getKeysPaged" and len(params) == 4 and _is_hash(params[3])):
            return FOREVER  # state at a given block
        return 0

    # ---- the callers' side ----
    def call(self, calls: list[dict], main: bool = False) -> list[dict]:
        """Answers ({result} or {error}) for calls ({method, params}), in order. `main`: only as the first node gives
        them, an error while it is out."""
        out: list[dict | None] = [None] * len(calls)
        waiting = []
        now = time.time()
        for i, c in enumerate(calls):
            key = json.dumps([c.get("method"), c.get("params", [])], sort_keys=True)
            hit = self.cache.get(key)
            if hit and hit[0] > now and c.get("method") not in NEVER and (hit[2] or not main):
                out[i] = hit[1]
                self.stats["from memory"] += 1
                continue
            slot = {"main": main, "bulk": len(calls) > SMALL, "method": c.get("method"), "params": c.get("params", []), "key": key,
                    "done": threading.Event(), "resp": None, "tries": 0, "t": time.monotonic()}
            waiting.append((i, slot))
        if waiting:
            with self.cv:
                self.queue += [s for _, s in waiting]
                self.cv.notify()
            for i, s in waiting:
                s["done"].wait(180)
                out[i] = s["resp"] or {"error": {"code": -32000, "message": "rpc pacer: no answer from the node"}}
        self.stats["calls"] += len(calls)
        for c in calls:
            self.methods[str(c.get("method"))] += 1
        return out  # type: ignore[return-value]

    # ---- the node's side ----
    def _ask(self, node: Node, body: list, timeout: float):
        with quiet(), urllib.request.urlopen(node_request(node.url, json.dumps(body).encode()), timeout=timeout) as r:
            return json.loads(scrub(r.read()))

    def _refused(self, got: dict, sent: int) -> bool:
        """One answer for the whole batch: the node refused it. Whether for its rate; BatchTooLarge if for its size."""
        self.stats["batch refused"] += 1
        log(NAME, f"the node refused a batch of {sent}: {json.dumps(got)[:300]}")
        most = _batch_limit(got, sent)
        if most is not None:  # too many calls in one batch: no wait helps, a smaller batch does
            raise BatchTooLarge(most)
        return any(w in json.dumps(got).lower() for w in ("rate", "too many", "limit"))

    def _post(self, node: Node, body: list) -> list | dict:
        return self._post_spared(node, body) if len(self.nodes) > 1 else self._post_alone(node, body)

    def _post_spared(self, node: Node, body: list) -> list | dict:
        """With other nodes to go to: one more try for a lost connection, and no waiting (Down)."""
        for i in range(2):
            try:
                got = self._ask(node, body, SPARED_TIMEOUT_S)
                if isinstance(got, dict) and self._refused(got, len(body)):
                    raise Down("it limits us")
                return got
            except urllib.error.HTTPError as e:
                self.stats[f"node said {e.code}"] += 1
                if e.code in (400, 413, 414, 422):  # about what was sent, not about the node
                    raise RuntimeError(f"the node refused the request: HTTP {e.code}") from None
                wait = e.headers.get("Retry-After", "")
                raise Down(f"HTTP {e.code}", min(float(wait), REST_MAX_S) if wait.replace(".", "", 1).isdigit() else None) from None
            except (OSError, HTTPException, ValueError) as e:  # no connection, a timeout, an answer that is not JSON
                self.stats["network errors"] += 1
                if i or isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
                    raise Down(type(e).__name__) from None
                time.sleep(1)
        raise Down("no answer")  # not reached

    def _post_alone(self, node: Node, body: list) -> list | dict:
        """The only node: it is waited for."""
        for i in range(TRIES):
            try:
                got = self._ask(node, body, 60)
                if isinstance(got, dict) and self._refused(got, len(body)) and i < TRIES - 1:
                    node.tokens = 0
                    time.sleep(min(5 * 2 ** i, 60))
                    continue
                return got
            except urllib.error.HTTPError as e:
                if e.code not in (429, 502, 503, 504):
                    raise
                self.stats[f"node said {e.code}"] += 1
                node.tokens = 0  # the node's count and ours disagree: slow down
                wait = e.headers.get("Retry-After", "")
                time.sleep(min(float(wait), 30) if wait.replace(".", "", 1).isdigit() else min(5 * 2 ** i, 60))
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                self.stats["network errors"] += 1
                time.sleep(min(2 ** i, 30))
        raise RuntimeError("the node did not answer")

    def _where(self, node: Node, by_id: dict) -> tuple[int, int]:
        """The head and final block a node's batch says it was answered at. Down if it doesn't say, or serves another
        chain; Behind if that would take the callers back."""
        if not node.known:
            chain = _num((by_id.get("chain") or {}).get("result"))
            if chain is None:  # limited, or broken for a moment: it rests as any node that failed
                raise Down("it did not say which chain it serves")
            if chain != self.chain_id:
                raise Down(f"it serves chain {chain}, not {self.chain_id}", 3600)
            node.known = True
        head, final = _num((by_id.get("head") or {}).get("result")), _block((by_id.get("final") or {}).get("result"))
        if head is None or final is None:
            raise Down("it did not say where it stands")
        if head > _reach(final, time.time()):
            raise Down(f"it says that the chain is at {head}, with {final[0]} final")
        if not self._believe(final):
            raise Down(f"its final block {final[0]} can't be of the chain that had {self.final} final")
        if head < self.head or final[0] < self.final:
            raise Behind(f"its blocks {head} and {final[0]} are behind {self.head} and {self.final}", LAG_S)
        return head, final[0]

    def _believe(self, final: tuple[int, int]) -> bool:
        """Whether a final block can be of the chain seen so far. One wrong number, in either, is forgotten: DOUBTS
        blocks in a row that can't be say that it was the one noted, and the chain is taken anew from there."""
        if not self.final or _one_chain(final, (self.final, self.final_at)):
            self.doubts = 0
            return True
        self.doubts += 1
        log(NAME, f"a final block {final[0]} after {self.final}: one of them is wrong")
        if self.doubts < DOUBTS:
            return False
        self.doubts = self.head = self.final = 0
        self.cache.clear()  # what was kept as final may not have been
        return True

    def _note_final(self, final: tuple[int, int]) -> None:
        if self._believe(final) and final[0] > self.final:
            (self.final, self.final_at), self.final_moved = final, time.monotonic()

    def _note_head(self, n: int | None) -> bool:
        """Keeps the newest block there is; False if the chain can't have it by now."""
        if n is None or self.final and n > _reach((self.final, self.final_at), time.time()):
            return False
        if self.final:  # else nothing says yet whether it can
            self.head = max(self.head, n)
        return True

    def _pick(self) -> Node | None:
        """The first node that is not resting. With all of them resting, None: the calls that waited WAIT_S for one get
        an error."""
        for n in self.nodes:
            if not n.down:
                return n
        now = time.monotonic()
        with self.cv:
            late = [q for q in self.queue if now - q["t"] > WAIT_S]
            self.queue = [q for q in self.queue if now - q["t"] <= WAIT_S]
        self._give_up(late)
        time.sleep(0.2)
        return None

    @staticmethod
    def _give_up(calls: list[dict], why: str = "rpc pacer: no node answered") -> None:
        for q in calls:
            q["resp"] = {"error": {"code": -32000, "message": why}}
            q["done"].set()

    def _rest(self, node: Node, wait: float | None) -> float:
        got = node.rest(wait)
        if wait is None and all(n.down for n in self.nodes):
            now = time.monotonic()
            for n in self.nodes:
                if n.until < now + REST_MAX_S + 1:  # not one that serves another chain
                    n.until = min(n.until, now + NONE_S)
            got = min(got, NONE_S)
        return got

    def _failed(self, node: Node, e: Down, batch: list[dict]) -> None:
        """A batch that got no answer: first in line again, for the next node."""
        late = isinstance(e, Behind) and node.lags < LAGS  # it is about to have the block: not down
        if late:
            node.lags += 1
            time.sleep(LAG_S)
        else:
            wait = self._rest(node, None if isinstance(e, Behind) else e.wait)
            self.stats["nodes failed"] += 1
            log(NAME, f"{node.host}: {e}: not used for {wait:.0f} s at least")
        for q in batch:
            q["tries"] += not late
        self._give_up([q for q in batch if q["tries"] >= SPARED_TRIES])
        with self.cv:
            self.queue = [q for q in batch if q["tries"] < SPARED_TRIES] + self.queue

    def _run(self) -> None:
        """The one thread that asks the nodes. Nothing a node answers, or a caller asks, may end it: every later call
        would wait for nothing."""
        while True:
            self.batch = []
            try:
                self._turn()
            except Exception as e:  # noqa: BLE001
                self.stats["turns failed"] += 1
                log(NAME, f"a batch failed: {type(e).__name__}")
                self._give_up([q for q in self.batch if not q["done"].is_set()], "rpc pacer: the batch failed")
                time.sleep(0.05)

    def _turn(self) -> None:
        """Sends the calls waiting as one batch to the node in use, and hands out its answers."""
        with self.cv:
            while not self.queue:
                self.cv.wait()
        if self.nodes[0].down:
            with self.cv:
                only = [q for q in self.queue if q["main"]]
                self.queue = [q for q in self.queue if not q["main"]]
            self._give_up(only, "rpc pacer: the main node is out")
        node = self._pick() if self.queue else None
        if node is None:
            return
        # A node that takes over, and any spare (its address may be several machines), says in each batch where it is.
        says = node is not self.last or node is not self.nodes[0]
        node.slot()
        # Where finality is, asked in the same request (nothing is kept for good above it), takes
        # one of the batch's max_batch places: the node refuses a batch of more.
        ask_final = says or node.max_batch > 1 and time.time() - self.final_t > FINAL_EVERY_S
        extra = [x for x, on in ((FINAL_ASK, ask_final), (HEAD_ASK, says), (CHAIN_ASK, says and not node.known)) if on]
        take = max(1, node.max_batch - len(extra))
        batch = self.batch = self._next(take, main=node is self.nodes[0])
        if not batch:  # only calls for the main node came while this one's pace was waited for
            return
        same: dict[str, list[dict]] = {}
        for s in batch:
            same.setdefault(s["key"], []).append(s)  # the same call twice: asked once
        groups = list(same.values())
        body = [{"jsonrpc": "2.0", "id": n, "method": g[0]["method"], "params": g[0]["params"]}
                for n, g in enumerate(groups)] + extra
        try:
            node.take_calls(len(body))
            got = self._post(node, body)
            by_id = {a.get("id"): a for a in got if isinstance(a, dict)} if isinstance(got, list) else {}
            if says:
                if isinstance(got, dict):
                    raise Down("it refused the batch")
                self._where(node, by_id)
            final = _block((by_id.get("final") or {}).get("result"))
            if ask_final and final:
                self._note_final(final)
                self.final_t = time.time()
            if says:
                self._note_head(_num((by_id.get("head") or {}).get("result")))
        except BatchTooLarge as e:  # the node takes fewer calls a batch than we thought: ask again, smaller
            node.max_batch = e.most
            self.stats["batch too large"] += 1
            log(NAME, f"the node takes at most {e.most} calls a batch: batches are {node.max_batch} from now")
            with self.cv:
                self.queue = batch + self.queue  # first in line again, unanswered
            return
        except Down as e:
            self._failed(node, e, batch)
            return
        except Exception as e:  # noqa: BLE001 - every caller gets the error
            by_id, err = {}, str(e)
        else:
            err = (f"rpc pacer: the node refused the batch: {json.dumps(got.get('error', got))[:200]}"
                   if isinstance(got, dict) else "rpc pacer: the node's answer had no entry for this call")
            node.fails = node.lags = 0
            if node is not self.last:
                log(NAME, f"reading from {node.host} now")
                self.last = node
        self.stats["batches sent"] += 1
        self.stats["calls sent"] += len(groups)
        if node is not self.nodes[0]:
            self.stats["batches to a spare"] += 1
        for n, g in enumerate(groups):
            a = by_id.get(n)
            resp = {k: a[k] for k in ("result", "error") if k in a} if a else {"error": {"code": -32000, "message": err}}
            m = g[0]["method"]
            if "result" in resp and not self._told(m, g[0]["params"], resp["result"]):
                resp = {"error": {"code": -32000, "message": "rpc pacer: the node gave no block number that can be"}}
            ttl = self._ttl(m, g[0]["params"], resp)
            if ttl:
                self.cache[g[0]["key"]] = (time.time() + ttl, resp, node is self.nodes[0])
            for s in g:
                s["resp"] = resp
                s["done"].set()
        if len(self.cache) > 50_000:
            now = time.time()
            self.cache = {k: v for k, v in self.cache.items() if v[0] > now}

    def _next(self, take: int, main: bool = True) -> list[dict]:
        """The next `take` calls off the queue: small requests' first, then big ones', each in turn as they came. While
        there are both, a fifth of the places is the big ones', so they get on too. For a spare (`main` False), the calls
        that only the first node may answer stay: they may have come after `_turn` gave up the others."""
        with self.cv:
            may = [s for s in self.queue if main or not s.get("main")]
            bulk = sum(s["bulk"] for s in may)
            left = {True: min(bulk, max(take // 5, take - (len(may) - bulk)))}
            left[False] = take - left[True]
            batch, rest = [], []
            for s in self.queue:
                if (main or not s.get("main")) and left[s["bulk"]] > 0:
                    left[s["bulk"]] -= 1
                    batch.append(s)
                else:
                    rest.append(s)
            self.queue = rest
        return sorted(batch, key=lambda s: s["bulk"])

    def _told(self, method: str, params: list, result) -> bool:
        """Keeps the newest block a caller was told of: no other node may answer from before it. False for an answer not
        to pass on: no number, or a block the chain can't have by now (every other node would look behind it)."""
        if method == "eth_blockNumber":
            return self._note_head(_num(result))
        if method == "eth_getBlockByNumber" and isinstance(result, dict) and params and params[0] == "latest":
            self._note_head(_num(result.get("number")))
        return True

    # ---- the nodes' health, with spares ----
    def _look(self, node: Node) -> tuple[int, int]:
        """Asks a node where it stands, at its own pace: its head and final block, or Down."""
        body = [CHAIN_ASK, HEAD_ASK, FINAL_ASK]
        node.slot()
        node.take_calls(len(body))
        got = self._post_spared(node, body)
        if not isinstance(got, list):
            raise Down("it refused the batch")
        node.known = False  # seen anew each time: an address may come to serve another chain
        return self._where(node, {a.get("id"): a for a in got if isinstance(a, dict)})

    def _watch(self) -> None:
        while True:
            time.sleep(1)
            try:
                self._tend()
            except Exception as e:  # noqa: BLE001 - the next second looks again
                log(NAME, f"watching the nodes failed: {type(e).__name__}")

    def _tend(self) -> None:
        """One look at the nodes' health: those that rested long enough are tried, off the callers' way, and are used
        again if they answer and are not behind; and a node in use that stands still gives way to one that doesn't."""
        now = time.monotonic()
        for n in self.nodes:
            if n.down and now >= n.until:
                try:
                    self._look(n)
                except (Down, BatchTooLarge) as e:
                    self._rest(n, e.wait if isinstance(e, Down) and not isinstance(e, Behind) else None)
                else:
                    n.down = False
                    log(NAME, f"{n.host} answers well again")
        used = next((n for n in self.nodes if not n.down), None)
        if used is None or now - self.final_moved < STALL_S or time.time() - self.final_t > STALL_S / 2:
            return  # moving, or nobody asked lately
        for n in self.nodes:
            if n is used or n.down:
                continue
            try:
                final = self._look(n)[1]
            except (Down, BatchTooLarge):
                continue
            if final > self.final:
                self._rest(used, None)
                log(NAME, f"{used.host} stands still at final block {self.final}, {n.host} has {final}")
                return
        self.final_moved = now  # the chain itself stands still: looked at again later


def serve(listen: str, pacer: Pacer, token: str | None = None) -> ThreadingHTTPServer:
    """The pacer's HTTP server; with `token`, a POST without `Authorization: Bearer <token>` is refused."""
    if not token:
        raise ValueError("the rpc pacer needs a token: without one it would answer anyone")
    want = f"Bearer {token}".encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _send(self, code: int, obj) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            self._send(200, {**pacer.stats, "pid": os.getpid(), "queued": len(pacer.queue), "cached": len(pacer.cache),
                             "per_minute": pacer.last.rate * 60, "upstream": pacer.upstream,
                             "resting": [n.url for n in pacer.nodes if n.down],
                             "methods": dict(pacer.methods.most_common())})

        def do_POST(self):
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), want):
                return self._send(401, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32001, "message": "rpc pacer: no or wrong token"}})
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            except ValueError:
                return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            calls = req if isinstance(req, list) else [req]
            answers = pacer.call(calls, main=self.path.rstrip("/") == MAIN_PATH)
            out = [{"jsonrpc": "2.0", "id": c.get("id"), **a} for c, a in zip(calls, answers)]
            self._send(200, out if isinstance(req, list) else out[0])

    host, port = listen.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.daemon_threads = True
    return srv


def main() -> None:
    cfg = CONFIG.get("rpc_pacer", {})
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--listen", default=cfg.get("listen", "127.0.0.1:38945"))
    ap.add_argument("--upstream", default=cfg.get("upstream"))
    ap.add_argument("--per-minute", type=float, default=cfg.get("per_minute", 85))
    ap.add_argument("--exit-with-parent", action="store_true", help="stop when the process that started it ends")
    a = ap.parse_args()
    if not a.upstream:
        raise SystemExit("no upstream: set rpc_pacer.upstream in the config or pass --upstream")
    pacer = Pacer(a.upstream, a.per_minute, max_batch=cfg.get("max_batch", 50),  # the testnet node takes 50
                  spares=cfg.get("spares", ()), chain_id=bittensor_chain_id(CONFIG))
    srv = serve(a.listen, pacer, token=token())
    log(NAME, f"listening on {a.listen}, {a.per_minute:g} batches a minute to {a.upstream}"
              + "".join(f", then {n.host}" for n in pacer.nodes[1:]))

    def report():
        last = collections.Counter()
        while True:
            time.sleep(60)
            d = {k: v - last.get(k, 0) for k, v in pacer.stats.items() if v - last.get(k, 0)}
            last = collections.Counter(pacer.stats)
            if d:
                log(NAME, "last minute: " + ", ".join(f"{k} {v}" for k, v in sorted(d.items())))
    threading.Thread(target=report, daemon=True).start()
    if a.exit_with_parent:
        parent = os.getppid()

        def watch() -> None:
            while os.getppid() == parent:
                time.sleep(2)
            os._exit(0)
        threading.Thread(target=watch, daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
