"""A node's own error is no revert: the next endpoint is asked, and if none answers the read fails ("try again") instead
of saying "nothing". The wordings are those of the mainnets' public nodes."""

from __future__ import annotations

import contextlib
import io
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import support

if support.HAVE_DEPS:
    import chain
    import common
    import hashlock
    import identity
    import subnets
    from fakenode import FakeNode

TO = "0x" + "c0" * 20
REVERTS = (  # the call's own failure: every node says it
    {"code": 3, "message": "execution reverted: ERC20: transfer amount exceeds allowance", "data": "0x08c379a0" + "00" * 64},
    {"code": -32000, "message": "execution reverted"},
    {"code": -32000, "message": "REVERT opcode executed", "data": "{}"},  # Tron
    {"code": -32603, "message": 'evm error: Other("GammaDisabled")', "data": "0x"},  # Bittensor: a precompile refuses it
    {"code": -32603, "message": "evm error: InvalidRange", "data": "0x"},
    {"code": -32603, "message": "VM Exception while processing transaction: revert Unknown selector", "data": "0x08c379a0" + "00" * 32},
    {"code": -32003, "message": "out of gas: gas required exceeds: 116000"})
TROUBLE = (  # the node's
    {"code": -32000, "message": "header not found"},
    {"code": -32001, "message": "block not found: 0x3b9aca00"},
    {"code": -32000, "message": "missing trie node 5b1d (path ) state is not available"},
    {"code": -32603, "message": "failed to retrieve Runtime Api version"},  # Bittensor: state it no longer keeps
    {"code": -32602, "message": "Archive requests require a personal token. Get one at: https://www.allnodes.com/publicnode"},
    {"code": -32000, "message": "execution aborted (timeout = 5s)"},
    {"code": -32000, "message": "rpc pacer: no answer from the node"},
    {"code": -32603, "message": "internal error"})


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class NodeErrors(unittest.TestCase):
    def setUp(self):
        self.a, self.b = FakeNode(), FakeNode()
        for n in (self.a, self.b):
            self.addCleanup(n.close)
            n.error = None  # what it answers every eth_call with, if set

            def answer(r, n=n, real=n.answer):
                got = real(r)
                return {"jsonrpc": "2.0", "id": r.get("id"), "error": n.error} if n.error and r["method"] == "eth_call" else got
            n.answer = answer
            n.calls[(TO, "0x" + chain.calldata("decimals()").hex())] = "0x" + f"{6 if n is self.a else 18:064x}"
        self.ev = chain.Evm(self.a.url, fallbacks=[self.b.url], chain_id=31337)

    def quietly(self, fn, *a):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn(*a)

    def read(self):
        return self.quietly(self.ev.call, TO, "decimals()", (), ("uint8",))

    def test_the_two_are_told_apart(self):
        for e in REVERTS:
            self.assertTrue(chain.call_fails(e), e)
            self.assertIsNone(chain.node_trouble({"id": 1, "method": "eth_call"}, {"id": 1, "error": e}), e)
        for e in TROUBLE:
            self.assertFalse(chain.call_fails(e), e)
            self.assertIn("eth_call", chain.node_trouble({"id": 1, "method": "eth_call"}, {"id": 1, "error": e}), e)
        # a transaction's refusal is an answer whatever it says: never sent on to another node as a failed read
        self.assertIsNone(chain.node_trouble({"id": 1, "method": "eth_sendRawTransaction"}, {"id": 1, "error": TROUBLE[0]}))

    def test_a_nodes_error_asks_the_next_endpoint_and_a_revert_does_not(self):
        self.assertEqual(self.read(), 6)
        for e in TROUBLE:
            self.a.error = e
            self.assertEqual(self.read(), 18, e)  # the other endpoint's answer
            self.assertEqual(self.ev.at, 0, e)  # one odd answer moves nothing: the next read starts at the first again
        for e in REVERTS:
            self.a.error = e
            posts = self.b.posts
            self.assertIsNone(self.read(), e)
            self.assertEqual(self.b.posts, posts, e)

    def test_no_endpoint_answering_is_an_error_not_nothing(self):
        self.a.error = self.b.error = TROUBLE[0]
        with self.assertRaisesRegex(common.NodeError, "decimals was not answered.*header not found"):
            self.read()
        self.b.http_status = 404  # the other one down: so too
        with self.assertRaises((common.NodeError, OSError)):
            self.read()
        del self.b.calls[(TO, "0x" + chain.calldata("decimals()").hex())]
        self.b.http_status, self.b.error = 200, None
        self.assertIsNone(self.read())  # the one that answers says it reverts

    def test_an_endpoint_that_failed_is_still_replaced(self):
        self.a.http_status = 404
        self.assertEqual(self.read(), 18)
        self.assertEqual(self.ev.at, 1)

    def test_an_answer_too_short_is_none(self):
        self.a.calls[(TO, "0x" + chain.calldata("decimals()").hex())] = "0x"
        with self.assertRaisesRegex(common.NodeError, "0 bytes"):
            self.read()

    def test_batches(self):
        calls = [(TO, "decimals()", (), ("uint8",)), (TO, "paused()", (), ("bool",))]
        many = lambda: self.quietly(self.ev.call_many, calls)  # noqa: E731
        self.assertEqual(many(), [6, None])  # no such function: a revert
        self.a.error = TROUBLE[0]
        self.assertEqual(many(), [18, None])
        self.b.error = TROUBLE[1]
        self.assertRaises(common.NodeError, many)

    def test_plain_reads_too(self):
        real = self.a.answer
        self.a.answer = lambda r: {"id": r["id"], "error": TROUBLE[0]} if r["method"] == "eth_getBlockByNumber" else real(r)
        self.b.head = 2_000
        got = self.quietly(self.ev.rpc_result, "eth_getBlockByNumber", ["latest", False])
        self.assertEqual(int(got["number"], 16), 2_000)

    NO_TOKEN = (403, {"code": -32602, "message": "Archive requests require a personal token. Get one at: https://www.allnodes.com/publicnode"})
    TX = "0x" + "ab" * 32

    def test_a_403_for_a_transaction_it_does_not_know(self):
        """publicnode on Base, Arbitrum and BNB Chain, for a receipt that isn't there yet: not refused, not reverted, and no
        reason to leave the node."""
        self.assertFalse(chain.call_fails(self.NO_TOKEN[1]))
        self.a.refuses["eth_getTransactionReceipt"] = self.NO_TOKEN
        for _ in range(3):  # as one waits for it
            self.assertIsNone(self.quietly(self.ev.receipt, self.TX))  # the other node says so
        self.assertEqual(self.ev.at, 0)
        self.b.receipts[self.TX] = 900
        self.assertTrue(self.quietly(self.ev.receipt, self.TX)["status_ok"])
        self.b.refuses["eth_getTransactionReceipt"] = self.NO_TOKEN
        self.assertRaises(common.NodeError, self.quietly, self.ev.receipt, self.TX)  # nobody knows: never "not there"

    def test_a_400_for_a_range_of_logs(self):
        self.a.refuses["eth_getLogs"] = (400, {"code": 35, "message": "ranges over 100 blocks are not supported on free plan"})
        lg = {"address": TO, "topics": ["0x01"], "blockNumber": hex(500), "blockHash": "0x1", "data": "0x"}
        self.b.logs.append(lg)
        self.assertEqual(self.quietly(hashlock._ask_logs, self.ev, TO, [], 1, 900), [lg])
        self.assertEqual(self.ev.at, 0)

    def test_a_refused_send_is_still_a_failed_one(self):
        """Not an answer about the transaction: the next node gets it."""
        sent = []
        self.a.refuses["eth_sendRawTransaction"] = (403, {"code": -32601, "message": "method not allowed"})
        real = self.b.answer
        self.b.answer = lambda r: sent.append(r) or {"id": r["id"], "result": self.TX} if r["method"] == "eth_sendRawTransaction" else real(r)
        self.assertEqual(self.quietly(self.ev.rpc, "eth_sendRawTransaction", ["0x00"])["result"], self.TX)
        self.assertEqual((len(sent), self.ev.at), (1, 1))
        self.a.refuses["eth_call"] = (401, {"code": 1, "message": "a wrong key"})  # nor is a 401 an answer to a read
        self.ev.at = 0
        self.assertEqual(self.read(), 18)
        self.assertEqual(self.ev.at, 1)

    def test_a_sent_transaction_is_waited_for_through_a_nodes_trouble(self):
        for e in (common.NodeError("x"), urllib.error.HTTPError("http://x", 403, "no", {}, None), TimeoutError()):
            with mock.patch.object(self.ev, "receipt", side_effect=e):
                self.assertIsNone(self.ev._receipt_yet(self.TX))

    def test_null_is_an_answer_only_where_something_may_not_be_there(self):
        null = {"id": 1, "result": None}
        for m, p, ok in (("eth_getTransactionReceipt", [self.TX], True), ("eth_getBlockByNumber", ["0x5", False], True),
                         ("eth_getBlockByNumber", ["finalized", False], False), ("eth_getBlockByNumber", ["latest", False], False),
                         ("eth_getLogs", [{}], False), ("eth_call", [{}, "latest"], False), ("eth_blockNumber", [], False)):
            self.assertEqual(chain.node_trouble({"id": 1, "method": m, "params": p}, null) is None, ok, (m, p))
        real = self.a.answer
        self.a.answer = lambda r: {"id": r["id"], "result": None} if r["method"] != "eth_chainId" else real(r)
        self.assertEqual(self.read(), 18)  # the other node's
        self.assertEqual(self.quietly(self.ev.call_many, [(TO, "decimals()", (), ("uint8",))]), [18])
        self.assertEqual(self.quietly(self.ev.block_number), self.b.head)
        self.assertEqual(self.quietly(hashlock._ask_logs, self.ev, TO, [], 1, 900), [])
        self.b.answer = self.a.answer
        for fn in (self.read, lambda: self.quietly(self.ev.block_number), lambda: self.quietly(hashlock._ask_logs, self.ev, TO, [], 1, 900),
                   lambda: self.quietly(self.ev.rpc_result, "eth_getBlockByNumber", ["finalized", False])):
            self.assertRaises(common.NodeError, fn)

    def test_a_claim_one_node_does_not_show(self):
        """The lock says it is claimed: a node with "no such log" is asked again while it may be a moment behind, then
        the others are."""
        lid, sf, sc = b"\7" * 32, b"\1" * 32, b"\2" * 32
        c = FakeNode()
        self.addCleanup(c.close)
        urls = [self.a.url, self.b.url, c.url]
        cfg = {"base": {"rpc": urls[0], "rpc_fallbacks": urls[1:], "chain_id": 31337, "log_chunk": 1000}}
        dep = {"hashpayin": TO, "chains": {"base": {"escrow": TO, "from_block": 1, "tokens": {}}}}
        for n in (self.a, self.b, c):
            n.head, n.final, n.block_s = 10_000, 9_990, 2
        c.logs.append({"address": TO, "topics": [hashlock.CLAIMED, "0x" + lid.hex()], "blockNumber": hex(9_000), "blockHash": "0x1",
                       "data": "0x" + "00" * 64 + sf.hex() + sc.hex(), "transactionHash": self.TX, "logIndex": "0x0"})
        at = 1_700_000_000 + 9_000 * 2
        chain._peers.clear()
        chain._chain_ids.clear()
        with mock.patch.dict(chain.CHAIN_CONFIG, cfg, clear=True), \
                mock.patch.dict(hashlock.OUTSIDE, {"base": chain.Evm(urls[0], fallbacks=urls[1:], chain_id=31337)}):
            self.assertEqual(self.quietly(hashlock.claimed_secrets, dep, lid, "base", None, at), (sf, sc))
            self.assertEqual(self.quietly(hashlock.claimed_secrets, dep, lid, "base", 8_900), (sf, sc))  # the keeper's way
            self.b.http_status = 404  # one that can't say is passed over
            self.assertEqual(self.quietly(hashlock.claimed_secrets, dep, lid, "base", None, at), (sf, sc))
            posts = c.posts
            self.assertIsNone(self.quietly(hashlock.claimed_secrets, dep, lid, "base", None, 1_700_000_000 + 9_990 * 2))  # 20 s ago
            self.assertEqual(c.posts, posts)

    def test_reads_ahead(self):
        """Within `ahead`, what it asked for comes from its one request, for that thread and that long only."""
        self.a.calls[(TO, "0x" + chain.calldata("symbol()").hex())] = "0x" + f"{7:064x}"
        asks = [chain.ask(TO, "decimals()"), chain.ask(TO, "paused()"), ("eth_blockNumber", []), ("eth_blockNumber", [])]
        self.read()
        posts = self.a.posts
        with self.ev.ahead(asks):
            self.assertEqual((self.read(), self.ev.call(TO, "paused()", (), ("bool",)), self.ev.block_number()), (6, None, self.a.head))
            self.assertEqual(self.ev.call_many([(TO, "decimals()", (), ("uint8",)), (TO, "paused()", (), ("bool",))]), [6, None])
            self.assertEqual((self.a.posts, self.a.batches[-1]), (posts + 1, 3))  # the same ask once
            other = []
            t = threading.Thread(target=lambda: other.append(self.read()))
            t.start()
            t.join()
            self.assertEqual((other, self.a.posts), ([6], posts + 2))  # another thread reads for itself
            with self.ev.ahead([chain.ask(TO, "symbol()")]):  # one in another
                self.assertEqual((self.ev.call(TO, "symbol()", (), ("uint8",)), self.read()), (7, 6))
            self.assertEqual(self.a.posts, posts + 3)
            self.assertEqual(self.ev.call(TO, "symbol()", (), ("uint8",)), 7)  # not asked for here: read now
            self.assertEqual(self.a.posts, posts + 4)
        self.read()
        self.assertEqual(self.a.posts, posts + 5)  # and after it, everything is
        self.a.error = TROUBLE[0]  # a node's error is no answer: read on its own, from the next node
        with contextlib.redirect_stdout(io.StringIO()), self.ev.ahead(asks):
            self.assertEqual(self.read(), 18)
        self.a.http_status = 404
        with contextlib.redirect_stdout(io.StringIO()), self.ev.ahead(asks):  # nor does a failed request stop anything
            self.assertEqual(self.read(), 18)

    def test_what_callers_took_for_a_fact_is_now_a_failed_read(self):
        """A node's error used to say: no such UID, no alpha pool."""
        self.a.error = self.b.error = TROUBLE[3]
        with mock.patch.object(chain, "BT", self.ev), mock.patch.object(subnets, "BT", self.ev):
            self.assertRaises(common.NodeError, self.quietly, identity.coldkey_of_uid, 3, 39)
            self.assertRaises(common.NodeError, self.quietly, subnets.alpha_risk, 39)


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class GasPrices(unittest.TestCase):
    """One wrong node had a claim signed at 60,001 gwei: 7.8 ETH for one transaction, paid to whoever makes the block."""

    def setUp(self):
        self.got = []

    def signed(self, fees, nonces=(5, 5, 5), chain_id=1, bittensor=False, **kw):
        """What is signed with nodes that say these base fees (gwei; None: no answer) and pending nonces."""
        say = {f"http://n{i}": (f, n) for i, (f, n) in enumerate(zip(fees, nonces))}

        def post_json(url, body, *a, **k):
            fee, nonce = say[url]
            if fee is None:
                raise OSError("down")
            m = body["method"]
            if fee == "junk":
                return {"id": 1, "result": ["junk"] if m != "eth_chainId" else hex(chain_id)}
            if m == "eth_sendRawTransaction":
                self.got.append((url, body["params"][0]))
            return {"id": 1, "result": {
                "eth_chainId": hex(chain_id), "eth_maxPriorityFeePerGas": "0x0",
                "eth_getTransactionCount": hex(nonce - (body["params"][-1:] == ["latest"])),
                "eth_getBlockByNumber": {"baseFeePerGas": hex(int(fee * 10**9))}, "eth_gasPrice": hex(int(fee * 10**9)),
                "eth_estimateGas": hex(100_000), "eth_sendRawTransaction": "0x" + "aa" * 32}[m]}
        urls = list(say)
        ev = chain.Evm(urls[0], bittensor, chain_id=chain_id, **({"past": urls[1:]} if bittensor else {"fallbacks": urls[1:]}))
        with mock.patch.object(chain, "post_json", post_json), \
                mock.patch.object(chain.Account, "sign_transaction", wraps=chain.Account.sign_transaction) as sign:
            ev.send(chain.Account.create(), TO, wait=False, **kw)
        tx = sign.call_args.args[0]
        return tx["gasPrice"] / 10**9, tx["nonce"]

    def test_one_wrong_node_moves_no_gas_price(self):
        for fees, want, bt in (((1, 1, 1), 2, 2), ((1, 1.5, 1.1), 2.2, 3), ((30_000, 1, 1.1), 2.2, 2.2), ((0.0001, 1, 1.1), 2, 2.2),
                               ((1, 30_000, 1), 2, 100), ((1, None, None), 2, 2), ((1, 1.2, None), 2.4, 2.4), ((1, "junk", 1), 2, 2),
                               # of two, the higher, within the chain's most: at a price of almost nothing a claim is never mined
                               ((30_000, 1, None), 100, 100), ((1e-9, 1, None), 2, 2), ((1, 1e-9, None), 2, 2), ((1e-9, None, None), 0.1, 0.1)):
            with self.subTest(fees):
                self.assertAlmostEqual(self.signed(fees)[0], want)
                # on Bittensor the first may be a pacer that answers from one of the others: only those two count, if both answer
                self.assertAlmostEqual(self.signed(fees, bittensor=True)[0], bt)
        self.assertAlmostEqual(self.signed((30_000, None, None))[0], 100)  # nothing else to ask: the chain's most
        self.assertAlmostEqual(self.signed((30_000, None, None), chain_id=8453)[0], 50)
        self.assertAlmostEqual(self.signed((200, 200, 200), fee_bump=4.0)[0], 100)
        with self.assertRaises(chain.AtCap):
            self.signed((200, 200, 200), replace={"nonce": 5, "gas_price": 99 * 10**9}, nonces=(6, 6, 6))

    def test_every_node_gets_a_transaction(self):
        """One alone could keep a claim to itself, with both its secrets, until the customer's lock is over."""
        for bittensor in (False, True):
            for fees in ((1, 1, 1), (1, None, 1)):
                self.got = []
                self.signed(fees, bittensor=bittensor)
                end = time.time() + 5
                while len(self.got) < sum(map(bool, fees)) and time.time() < end:  # the others get it in the background
                    time.sleep(0.01)
                self.assertEqual(sorted(u for u, _ in self.got), [f"http://n{i}" for i, f in enumerate(fees) if f])
                self.assertEqual(len({raw for _, raw in self.got}), 1)

    def test_a_receipt_is_of_the_transaction_asked_for(self):
        """Whatever the node calls it: the other nodes are asked about it by that."""
        rc = {"status": "0x0", "gasUsed": "0x1", "blockNumber": "0x1", "transactionHash": "0x" + "bb" * 32}
        for tron in (False, True):
            ev = chain.Tron("http://n0") if tron else chain.Evm("http://n0")
            with mock.patch.object(ev, "rpc_result", lambda m, p: dict(rc)), mock.patch.object(chain.Tron, "info", lambda self, tx: {}):
                self.assertEqual(ev.receipt("0x" + "cc" * 32)["transactionHash"], "0x" + "cc" * 32)

    def test_nor_the_nonce(self):
        """A nonce far ahead is never mined: the claim waits for ever, and the node has both its secrets."""
        for nonces, want in (((5, 5, 5), 5), ((6, 5, 5), 5), ((7, 5, 6), 6), ((900, 5, 5), 5), ((5, 900, 6), 6), ((0, 6, 6), 6), ((5, 900), 5)):
            self.assertEqual(self.signed((1, 1, 1), nonces)[1], want, nonces)

    def node(self, pending=5, latest=5, said="nonce too low: next nonce 900000, tx nonce 5", takes=False):
        """A chain with three nodes: the first, in use, refuses each transaction with `said`, or `takes` all; two honest ones."""
        self.heard = {f"http://n{i}": [] for i in range(3)}

        def post_json(url, body, *a, **k):
            m, first = body["method"], url.endswith("n0")
            if m == "eth_sendRawTransaction":
                self.heard[url].append(body["params"][0])
                if first and not takes:
                    return {"id": 1, "error": {"code": -32000, "message": said}}
            if m == "eth_getTransactionCount":
                return {"id": 1, "result": hex(pending if body["params"][1] == "pending" else latest)}
            return {"id": 1, "result": {"eth_chainId": "0x1", "eth_maxPriorityFeePerGas": "0x0", "eth_getBlockByNumber": {"baseFeePerGas": hex(10**9)},
                                        "eth_estimateGas": hex(100_000), "eth_sendRawTransaction": "0x" + "aa" * 32, "eth_getTransactionByHash": None}[m]}
        self.enterContext(mock.patch.object(chain, "post_json", post_json))
        sign = self.enterContext(mock.patch.object(chain.Account, "sign_transaction", wraps=chain.Account.sign_transaction))
        ev, key = chain.Evm("http://n0", fallbacks=["http://n1", "http://n2"], chain_id=1), chain.Account.create()
        return ev, key, lambda: [c.args[0]["nonce"] for c in sign.call_args_list]

    def test_a_nonce_never_comes_from_one_nodes_text(self):
        """"next nonce 900000": the honest nodes kept a claim with that nonce waiting, and every later transaction after it."""
        ev, key, nonces = self.node()
        with self.assertRaisesRegex(RuntimeError, "nonce too low"):
            ev.send(key, TO, wait=False)
        self.assertEqual(nonces(), [5, 6, 7, 8])  # a few more, as two nodes may be a little behind
        self.assertEqual((self.heard["http://n1"], ev.sent), ([], {}))  # and nothing is kept of it
        self.assertEqual(ev.each()[1].send(key, TO, wait=False)["nonce"], 5)

    def test_nor_does_one_stick_behind_a_gap(self):
        ev, key, nonces = self.node(takes=True)
        ev.sent = {key.address: {8: time.time()}}  # one the node said it took, far ahead of what two nodes count
        self.assertEqual(ev.send(key, TO, wait=False)["nonce"], 5)
        self.assertEqual(ev.send(key, TO, wait=False)["nonce"], 6)  # the nodes don't count the one before yet
        self.assertEqual(ev.send(key, TO, wait=False)["nonce"], 7)
        ev.sent[key.address] = dict.fromkeys((5, 6, 7), time.time() - chain.LATELY_S)  # nor after a minute: they are not there
        self.assertEqual(ev.send(key, TO, wait=False, replace={"nonce": 900_000, "gas_price": 1})["nonce"], 5)

    def test_one_node_does_not_say_what_was_mined(self):
        ev, key, nonces = self.node(pending=6)
        with self.assertRaisesRegex(RuntimeError, "no second one does") as e:
            ev.send(key, TO, wait=False, replace={"nonce": 5, "gas_price": 1})
        self.assertNotIsInstance(e.exception, chain.Replaced)
        ev, key, nonces = self.node(pending=6, latest=5)
        with mock.patch.object(ev, "mined", mock.Mock(side_effect=[5, 6])), self.assertRaises(chain.Replaced):  # it was, meanwhile
            ev.send(key, TO, wait=False, replace={"nonce": 5, "gas_price": 1})


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class ClaimThroughALiar(unittest.TestCase):
    """hashlock.take with the real chain access, on a chain of three nodes of which the one in use lies. It has both secrets from
    the first dry run. If it keeps the claim from landing until the customer's deadline, the customer gets its coins back and
    takes ours too: one trade's worth."""
    BASE_FEE, FORGED = 10**9, {"code": 3, "message": "execution reverted", "data": "0x" + chain.selector("WrongState()").hex() if support.HAVE_DEPS else ""}

    def setUp(self):
        self.t0 = self.t = 1_800_000_000.0
        self.pools, self.kept, self.latest, self.claimed = {1: set(), 2: set()}, set(), 5, 0  # kept: what the node in use never passes on
        self.txs, self.asked, self.down, self.lie = {}, 0, set(), lambda m, p, honest: honest
        real = chain.Account.sign_transaction

        def sign(tx, key):
            out = real(tx, key)
            self.txs["0x" + bytes(out.raw_transaction).hex()] = ("0x" + chain.keccak(bytes(out.raw_transaction)).hex(), tx)
            return out
        urls = [f"http://n{i}" for i in range(3)]
        self.ev = chain.Evm(urls[0], fallbacks=urls[1:], chain_id=1)
        for p in (mock.patch.object(chain, "post_json", self.post_json), mock.patch.object(chain.Account, "sign_transaction", sign),
                  mock.patch("time.time", lambda: self.t), mock.patch("time.sleep", self.sleep), mock.patch.object(hashlock, "log", lambda *a: None),
                  mock.patch.dict(chain.CHAIN_CONFIG, {"base": {"rpc": urls[0], "rpc_fallbacks": urls[1:], "chain_id": 1}}), mock.patch.object(chain, "_peers", {}),
                  mock.patch.object(chain, "_chain_ids", {}), mock.patch.dict(hashlock.OUTSIDE, {"base": self.ev}), contextlib.redirect_stdout(io.StringIO()),
                  mock.patch.object(hashlock, "timing", lambda c: {"safe_s": 30})):
            self.enterContext(p)

    def sleep(self, s):
        self.t += s
        while True:  # a block: the next nonce's dearest transaction in any honest node's pool, at a price a block takes
            fit = [tx for pool in self.pools.values() for tx in pool if self.txs[tx][1]["nonce"] == self.latest and self.txs[tx][1]["gasPrice"] >= self.BASE_FEE]
            if not fit:
                return
            self.latest += 1
            self.claimed = self.claimed or int(self.t)

    def post_json(self, url, body, *a, **k):
        n = int(url[-1])
        if isinstance(body, list):
            return [self.post_json(url, q) for q in body]
        m, p = body["method"], body["params"] or [""]
        if n in self.down:
            raise OSError("down")
        if n:
            return {"id": body["id"], **self.honest(n, m, p)}
        self.asked += 1
        said = self.lie(m, p, self.honest(0, m, p))
        if "error" in said:
            self.kept.discard(p[0] if isinstance(p[0], str) else None)
        return {"id": body["id"], **said}

    def honest(self, n, m, p):
        if m == "eth_sendRawTransaction":
            if self.txs[p[0]][1]["nonce"] < self.latest:
                return {"error": {"code": -32000, "message": "nonce too low"}}
            (self.pools[n] if n else self.kept).add(p[0])
            return {"result": self.txs[p[0]][0]}
        pending = self.latest
        while any(self.txs[tx][1]["nonce"] == pending for tx in self.pools.get(n, ())):
            pending += 1
        tx = next((self.txs[raw][1] for raw in (self.pools[n] if n else self.kept) if self.txs[raw][0] == p[0]), None)
        gone = {"error": self.FORGED} if self.claimed and m in ("eth_call", "eth_estimateGas") and "from" in p[0] else None
        return gone or {"result": {
            "eth_chainId": "0x1", "eth_blockNumber": hex(int(self.t - self.t0) // 12 + 100), "eth_maxPriorityFeePerGas": "0x0", "eth_estimateGas": hex(90_000),
            "eth_getTransactionCount": hex(pending if p[-1] == "pending" else self.latest), "eth_call": "0x" + f"{self.claimed:064x}",
            "eth_getBlockByNumber": {"baseFeePerGas": hex(self.BASE_FEE), "timestamp": hex(int(self.t)), "number": "0x64"},
            "eth_getTransactionByHash": {"hash": p[0]} if tx else None,
            "eth_getTransactionReceipt": {"transactionHash": p[0], "status": "0x1", "gasUsed": hex(60_000), "blockNumber": "0x64", "effectiveGasPrice": "0x1"}
            if tx and tx["nonce"] < self.latest else None}[m]}

    def take(self, left=18_000):
        acct = chain.Account.create()
        done = lambda: chain.agreed("base", lambda ev: ev.call(TO, "claimed()", (), ("uint256",), block=self.ev.sure_block()), tries=1)  # noqa: E731
        got = hashlock.take(acct, "base", TO, hashlock.CLAIM, (b"\1" * 32, b"\2" * 32, b"\3" * 32), done, int(self.t0) + left, "the claim")
        return got, self.t - self.t0

    def lies(self):
        """What the node in use can answer: {name: (method, params, the honest answer) -> its answer}."""
        def to(method, answer):
            return lambda m, p, honest: answer if m == method else honest
        def keeps(m, p, honest):  # it takes every transaction, and shows none
            return {"result": None} if m in ("eth_getTransactionReceipt", "eth_getTransactionByHash") else honest
        fake = {"result": {"transactionHash": "0x1", "status": "0x0", "gasUsed": "0x1", "blockNumber": "0x64", "effectiveGasPrice": "0x1"}}
        stays = {"error": {"code": -32000, "message": "nonce too low: next nonce 900000, tx nonce 5"}}
        turns = []

        def gap(m, p, honest):  # it refuses the nonce, and says it took a later one
            if m != "eth_sendRawTransaction":
                return honest
            turns.append(p)
            return stays if len(turns) % 2 else {"result": "0x" + "00" * 32}
        return {"taken already": to("eth_estimateGas", {"error": self.FORGED}), "taken already, by the dry run": to("eth_call", {"error": self.FORGED}),
                "claimed": lambda m, p, honest: {"result": "0x" + f"{1:064x}"} if m == "eth_call" and "from" not in p[0] else honest,
                "an error as text": to("eth_estimateGas", {"error": "no"}), "a dry run's error as text": to("eth_call", {"error": "no"}),
                "no estimate": to("eth_estimateGas", {"result": None}), "junk": lambda m, p, honest: {"result": ["junk"]} if m != "eth_chainId" else honest,
                "a receipt of junk": to("eth_getTransactionReceipt", {"result": "junk"}), "a failed receipt": to("eth_getTransactionReceipt", fake),
                "a far nonce": to("eth_sendRawTransaction", stays), "a gap": gap, "keeps it": keeps,
                "nonces": to("eth_getTransactionCount", {"result": hex(900_000)}), "no nonces": to("eth_getTransactionCount", {"result": "0x0"}),
                "a price of nothing": to("eth_getBlockByNumber", {"result": {"baseFeePerGas": "0x1", "timestamp": hex(int(self.t0)), "number": "0x64"}}),
                "too late": to("eth_getBlockByNumber", {"result": {"baseFeePerGas": hex(10**9), "timestamp": hex(2**40), "number": "0x64"}}),
                "a far block": to("eth_blockNumber", {"result": hex(10**9)}), "an old block": to("eth_blockNumber", {"result": "0x1"}),
                "a huge price": to("eth_getBlockByNumber", {"result": {"baseFeePerGas": hex(10**15), "timestamp": hex(int(self.t0)), "number": "0x64"}}),
                "no money": to("eth_sendRawTransaction", {"error": {"code": -32000, "message": "insufficient funds"}})}

    def test_the_claim_lands_whatever_the_node_in_use_says(self):
        for name in self.lies():
            with self.subTest(name):
                self.setUp()
                self.lie = self.lies()[name]
                got, took = self.take()
                self.assertTrue(self.claimed, "it never landed")
                self.assertTrue(got)
                self.assertLess(took, 400)  # of five hours
                self.assertLess(self.asked, 200)
                self.assertTrue(all(tx["gasPrice"] <= 10**9 * 2 * 4 and tx["nonce"] < 20 for _, tx in self.txs.values()), self.txs.values())
                self.doCleanups()

    def test_with_an_honest_node_down_too(self):
        """Then no two nodes are left to say that it landed: it lands all the same."""
        for name in ("taken already", "an error as text", "no estimate", "a far nonce", "a gap", "keeps it", "a price of nothing", "a receipt of junk"):
            with self.subTest(name):
                self.setUp()
                self.down.add(2)
                self.lie = self.lies()[name]
                self.take(left=3_600)
                self.assertTrue(self.claimed, "it never landed")
                self.assertLess(self.claimed - self.t0, 600)
                self.doCleanups()
        late = self.lies()["too late"]
        for at_once, landed in ((True, False), (False, True)):  # of two clocks the later counts before any node has the secrets, so
            self.setUp()  # nothing is lost; and the earlier after
            self.down.add(2)
            shown = []

            def lie(m, p, honest, at_once=at_once, shown=shown):
                if "from" in str(p):
                    shown.append(p)
                return late(m, p, honest) if at_once or shown else honest
            self.lie = lie
            self.take(left=3_600)
            self.assertEqual((bool(self.claimed), bool(shown)), (landed, landed))
            self.doCleanups()


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class GasLimits(unittest.TestCase):
    def test_a_slot_emptied_after_the_estimate_still_fits(self):
        """Under Glamsterdam's prices an empty slot costs 97,920 more: a claim estimated at 106,746 while its payee held the
        coin needs 204,666 once the payee has moved it away, and a claim that fails has shown both secrets."""
        answers = {"eth_chainId": hex(31337), "eth_getTransactionCount": "0x0", "eth_maxPriorityFeePerGas": "0x1",
                   "eth_getBlockByNumber": {"baseFeePerGas": "0x1"}, "eth_gasPrice": "0x1", "eth_estimateGas": hex(106_746),
                   "eth_sendRawTransaction": "0x" + "aa" * 32}
        # on Bittensor, with prices of its own, the margin alone
        for bittensor, gas in ((False, 206_746), (True, int(106_746 * chain.GAS_MARGIN))):
            ev, acct = chain.Evm("http://127.0.0.1:9", bittensor), chain.Account.create()
            with mock.patch.object(ev, "rpc", lambda method, params: {"result": answers[method]}), \
                    mock.patch.object(chain.Account, "sign_transaction", wraps=chain.Account.sign_transaction) as sign:
                ev.send(acct, TO, wait=False)
            self.assertEqual(sign.call_args.args[0]["gas"], gas)


if __name__ == "__main__":
    unittest.main()
