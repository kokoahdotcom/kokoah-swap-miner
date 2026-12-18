"""A fake EVM JSON-RPC node for the unit tests: answers from what the test sets, on a free local port."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeNode:
    """`calls`: eth_call answers by the call's `to` and data (hex, "0x..."); `logs`: eth_getLogs answers
    (filtered by topics only: a list in a topic's place is any of them); `head`, `final`: block
    numbers; `chain_id`; `salt`: changes every block's hash (a chain started again). `broken`: every
    call fails. `asked`: the methods asked; `posts`: the HTTP requests (a batch is one). `keeps`: only its
    last so many blocks, as Bittensor's public node (256): for an older one it has no block, no state and no
    receipt, and answers that there are no logs. `block_s`: the time between blocks, from `epoch`; `receipts`: a
    transaction's block; `storage`: Subtensor's storage by key."""

    def __init__(self, chain_id: int = 31337):
        self.chain_id, self.head, self.final, self.broken, self.salt, self.posts = chain_id, 1000, 990, False, 0, 0
        self.http_status = 200  # 429: a busy public node
        self.max_batch = 0  # > 0: a batch of more calls is refused whole, as the Bittensor testnet node does (50)
        self.batches: list[int] = []  # the size of each batch asked
        self.refuses: dict[str, tuple[int, dict]] = {}  # method -> (HTTP status, JSON-RPC error): a single call of it
        self.keeps: int | None = None
        self.block_s, self.epoch = 1, 1_700_000_000
        self.receipts: dict[str, int] = {}
        self.storage: dict[str, str] = {}
        self.calls: dict[tuple[str, str], str] = {}
        self.logs: list[dict] = []
        self.asked: list[str] = []
        self.blocks: list[int] = []  # the blocks asked for by number
        self.log_from: list[int] = []  # the lowest block of each eth_getLogs
        node = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):  # noqa: N802
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                node.posts += 1
                if node.http_status != 200:
                    self.send_response(node.http_status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if isinstance(req, list):
                    node.batches.append(len(req))
                if isinstance(req, list) and 0 < node.max_batch < len(req):
                    out = {"jsonrpc": "2.0", "id": None, "error": {
                        "code": -32010, "message": "The batch request was too large",
                        "data": f"Exceeded max limit of {node.max_batch}"}}
                else:
                    out = [node.answer(r) for r in req] if isinstance(req, list) else node.answer(req)
                status, error = node.refuses.get(req.get("method"), (200, None)) if isinstance(req, dict) else (200, None)
                if error:
                    out = {"jsonrpc": "2.0", "id": req.get("id"), "error": error}
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()  # so close() takes no half second

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def answer(self, r: dict) -> dict:
        m, p = r["method"], r.get("params", [])
        self.asked.append(m)
        base = {"jsonrpc": "2.0", "id": r.get("id")}
        if self.broken:
            return {**base, "error": {"code": -32000, "message": "rate limited"}}
        if m == "eth_chainId":
            return {**base, "result": hex(self.chain_id)}
        if m == "eth_blockNumber":
            return {**base, "result": hex(self.head)}
        if m == "eth_getBlockByNumber":
            tag = p[0]
            if tag.startswith("0x"):
                self.blocks.append(int(tag, 16))
            n = self.final if tag in ("finalized", "safe") else self.head if tag in ("latest", "pending") else int(tag, 16)
            if n > self.head or n < self.oldest():  # as a node answers for a block it does not have
                return {**base, "result": None}
            return {**base, "result": {"number": hex(n), "timestamp": hex(int(self.epoch + n * self.block_s)),
                                       "hash": "0x%064x" % (n + (self.salt << 128))}}
        if m == "eth_call":
            if len(p) > 1 and p[1].startswith("0x") and int(p[1], 16) > self.head:  # a block it has not reached
                return {**base, "error": {"code": -32000, "message": "header not found"}}
            if len(p) > 1 and p[1].startswith("0x") and int(p[1], 16) < self.oldest():
                return {**base, "error": {"code": -32603, "message": "failed to retrieve Runtime Api version"}}
            got = self.calls.get((p[0]["to"].lower(), p[0]["data"]))
            if got is None:
                return {**base, "error": {"code": 3, "message": "execution reverted"}}
            return {**base, "result": got}
        if m == "eth_getLogs":
            q = p[0]
            lo, hi = int(q["fromBlock"], 16), int(q["toBlock"], 16)
            self.log_from.append(lo)
            lo = max(lo, self.oldest())  # no error for those it dropped
            want = [[x.lower() for x in (t if isinstance(t, list) else [t])] if t else None
                    for t in q.get("topics", [])]
            hits = [lg for lg in self.logs if lo <= int(lg["blockNumber"], 16) <= hi
                    and all(t is None or lg["topics"][i].lower() in t for i, t in enumerate(want))]
            return {**base, "result": hits}
        if m == "eth_getTransactionReceipt":
            n = self.receipts.get(p[0], -1)
            return {**base, "result": {"transactionHash": p[0], "blockNumber": hex(n), "status": "0x1", "gasUsed": "0x1", "logs": []}
                    if n >= self.oldest() else None}
        if m == "eth_getBalance":
            kept = not p[1].startswith("0x") or int(p[1], 16) >= self.oldest()
            return {**base, "result": "0x0"} if kept else {**base, "error": {"code": 4003, "message": "State already discarded"}}
        if m == "chain_getHeader":
            return {**base, "result": {"number": hex(self.head), "parentHash": f"0x{self.head - 1:064x}"}}
        if m == "chain_getBlockHash":
            return {**base, "result": f"0x{p[0]:064x}"}
        if m == "state_getStorage":
            if len(p) > 1 and int(p[1], 16) < self.oldest():
                return {**base, "error": {"code": 4003, "message": f"Client error: UnknownBlock: State already discarded for {p[1]}"}}
            return {**base, "result": self.storage.get(p[0])}
        return {**base, "error": {"code": -32601, "message": f"no {m} here"}}

    def oldest(self) -> int:
        """The oldest block it still has."""
        return 0 if self.keeps is None else self.head - self.keeps + 1
