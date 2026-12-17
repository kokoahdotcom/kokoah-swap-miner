"""The token checks every party makes before a lock (hashlock: _flag, address_frozen, escrow_frozen, token_stop,
token_fee_error's retries), a replacement's price cap (chain.Evm.send: AtCap), the lock grace's bounds and the
signing cutoff. Every chain read is stubbed."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

import support

if support.HAVE_DEPS:
    import chain
    import hashlock as H
    from eth_account import Account

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "0x" + "c0" * 20
ESC = "0x" + "e5" * 20
WHO = "0x" + "11" * 20
DEP = {"hashpayin": "0x" + "aa" * 20, "chains": {"base": {"escrow": ESC, "tokens": {"USDC": TOKEN}}}}
TRUE, FALSE = "0x" + "00" * 31 + "01", "0x" + "00" * 32


class Node:
    """eth_call answers by function: a bool, a revert, or a node's error."""

    def __init__(self, answers: dict):
        self.answers, self.asked = answers, []

    def rpc(self, method, params):
        data = params[0]["data"][2:10]
        self.asked.append(data)
        for sig, a in self.answers.items():
            if chain.calldata(sig, (WHO,) if "address" in sig else ()).hex()[:8] == data:
                return a
        return {"error": {"code": 3, "message": "execution reverted"}}


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class TokenReads(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(H, "escrow", lambda dep, c: ESC),):
            p.start()
            self.addCleanup(p.stop)

    def node(self, answers):
        n = Node(answers)
        p = mock.patch.dict(H.OUTSIDE, {"base": n})
        p.start()
        self.addCleanup(p.stop)
        return n

    def test_a_flag_is_its_answer_none_for_a_revert_and_a_node_error_raises(self):
        n = Node({})
        self.assertIsNone(H._flag(n, TOKEN, "paused()"))  # no such function: it reverts
        n.answers = {"paused()": {"result": TRUE}}
        self.assertTrue(H._flag(n, TOKEN, "paused()"))
        n.answers = {"paused()": {"result": FALSE}}
        self.assertFalse(H._flag(n, TOKEN, "paused()"))
        n.answers = {"paused()": {"result": "0x"}}  # a fallback that returns nothing: no such function
        self.assertIsNone(H._flag(n, TOKEN, "paused()"))
        n.answers = {"paused()": {"error": {"code": -32000, "message": "REVERT opcode executed"}}}  # Tron
        self.assertIsNone(H._flag(n, TOKEN, "paused()"))
        for e in ({"code": -32005, "message": "limit exceeded"},
                  {"code": -32000, "message": "execution aborted (timeout = 5s)"}):
            n.answers = {"paused()": {"error": e}}
            with self.assertRaises(RuntimeError):
                H._flag(n, TOKEN, "paused()")

    def test_a_revert_is_told_from_a_nodes_trouble(self):
        n = Node({})
        answer = {}
        n.rpc = lambda method, params: answer
        call = (n, TOKEN, WHO, "paused()", ())
        answer["result"] = "0x"
        self.assertIsNone(H.revert_error(*call))
        del answer["result"]
        for e, why in (({"code": 3, "message": "execution reverted: too low", "data": "0x"}, "execution reverted: too low"),
                       ({"code": -32000, "message": "REVERT opcode executed", "data": "{}"}, "REVERT opcode executed"),
                       ({"code": -32000, "message": "x", "data": "0xdeadbeef"}, "0xdeadbeef")):
            answer["error"] = e
            self.assertEqual(H.revert_error(*call), why)
        for e in ({"code": -32000, "message": "header not found"}, {"code": -32600, "message": "this node does not support constant"},
                  "busy"):
            answer["error"] = e
            with self.assertRaises(RuntimeError):
                H.revert_error(*call)
        self.assertIn("rate-limited", chain.failed_answer({}, {"error": {"message": "You've reached the usage limit"}}))

    def test_whether_an_address_takes_the_chains_coin_for_little_gas(self):
        asked, given, answer, code = [], [], {}, ["0x6000"]
        n = Node({})
        n.rpc = lambda method, params: asked.append(params[0]) or given.append(params) or answer
        n.rpc_result = lambda method, params: code[0] if (method, params) == ("eth_getCode", [WHO, "latest"]) else None
        with mock.patch.dict(H.OUTSIDE, {"base": n}):
            answer["result"] = "0x"
            self.assertTrue(H.takes_coin(DEP, "base", WHO, 95_000, 7))
            self.assertEqual((asked[0]["from"], asked[0]["to"], int(asked[0]["gas"], 16)), (ESC, WHO, 116_000))
            self.assertEqual(int(asked[0]["value"], 16), 7)  # a contract may do with a coin what it does not with none
            self.assertGreater(int(given[0][2][ESC]["balance"], 16), 7)  # as if the escrow held it already
            del answer["result"]
            for e in ({"code": -32003, "message": "out of gas: gas required exceeds: 116000"},  # as mainnet's nodes say it
                      {"code": -32000, "message": "out of gas"}, {"code": 3, "message": "execution reverted"}):
                answer["error"] = e
                self.assertFalse(H.takes_coin(DEP, "base", WHO, 95_000, 7), e)
            for e in ({"code": -32000, "message": "header not found"}, {"code": -32005, "message": "limit exceeded"}):
                answer["error"] = e
                with self.assertRaises(RuntimeError):
                    H.takes_coin(DEP, "base", WHO, 95_000, 7)
            # An address with no code may be new, which costs 186,391 more under Glamsterdam's prices: on Sepolia every
            # sale paid in ETH to a new address was refused as a contract that takes too much gas.
            answer.clear()
            answer["result"], code[0] = "0x", "0x"
            self.assertTrue(H.takes_coin(DEP, "base", WHO, 95_000, 7))
            self.assertGreaterEqual(int(asked[-1]["gas"], 16), 21_000 + 186_391)

    def test_whose_code_a_payment_runs(self):
        n = Node({})
        n.rpc_result = lambda method, params: {WHO: "0xef0100" + "11" * 20}.get(params[0], "0x")  # a wallet's own (EIP-7702)
        with mock.patch.dict(H.OUTSIDE, {"base": n}):
            self.assertTrue(H.runs_code("base", H.NATIVE, WHO))
            self.assertFalse(H.runs_code("base", H.NATIVE, ESC))
            n.rpc_result = None  # a token's transfer runs none: not even asked
            self.assertFalse(H.runs_code("base", "0x" + "cc" * 20, WHO))

    def test_what_a_buyers_own_code_may_cost_its_filler(self):
        """Real USDC on mainnet: sending the signed lock of a buyer whose code burns 8,000,000 gas was estimated at 8,756,721."""
        n, asked, answer, block, code = Node({}), [], {"result": "0x"}, {}, {WHO: "0xef0100" + "11" * 20}
        n.rpc = lambda method, params: asked.append(params[0]) or answer
        n.rpc_result = lambda method, params: code.get(params[0], "0x") if method == "eth_getCode" else block
        call = (ESC, ESC, "claim(bytes32,bytes32,bytes32)", (b"\1" * 32,) * 3)
        with mock.patch.dict(H.OUTSIDE, {"base": n}):
            self.assertIsNone(H.heavy_signature("base", WHO, *call))
            self.assertLess(250_000, int(asked[-1]["gas"], 16))  # what a plain wallet's code needs today
            self.assertLess(int(asked[-1]["gas"], 16) * chain.GAS_MARGIN, 450_001)
            block["blockAccessListHash"] = "0x00"  # Glamsterdam's prices: five new slots and the token's two
            self.assertIsNone(H.heavy_signature("base", WHO, *call))
            self.assertLess(965_000 + 100_000, int(asked[-1]["gas"], 16))
            for e in ({"code": -32000, "message": "out of gas"}, {"code": 3, "message": "execution reverted", "data": "0x90b8ec18"}):
                answer.clear()
                answer["error"] = e
                self.assertIn("takes too much gas", H.heavy_signature("base", WHO, *call))
            answer["error"] = {"code": -32000, "message": "header not found"}
            with self.assertRaises(H.NodeError):
                H.heavy_signature("base", WHO, *call)
            code.clear()  # no code, nothing of its to run: not even asked
            asked.clear()
            self.assertIsNone(H.heavy_signature("base", WHO, *call))
            self.assertEqual((asked, H.signed_lock_gas("base", False)), ([], H.SIGNED_LOCK_GAS))

    def test_a_signed_lock_that_fails_is_not_sent_every_second(self):
        """Its filler looks for the lock once a second and sent it each time its dry run passed."""
        clock, code, oks, sends = [1_000.0], {}, [], []
        n = Node({})
        n.rpc_result = lambda method, params: code.get(params[0], "0x") if method == "eth_getCode" else {}
        o = {"id": "o1", "chain": "base", "token": "USDC", "buyer": WHO, "hashlock": "0x" + "11" * 32, "amount": 5}
        auth = {"v": 27, "r": "0x" + "01" * 32, "s": "0x" + "02" * 32, "deadline": 9, "valid_before": 8}

        def send(to, sig, args, max_gas):
            sends.append((clock[0] - 1_000, max_gas))
            if isinstance(oks[0], Exception):
                raise oks[0]
            return None if oks[0] is None else {"status_ok": oks[0], "transactionHash": "0xaa"}

        def run(ok, seconds=1_800):
            oks[:], sends[:], clock[0] = [ok], [], 1_000.0
            lock = H.SignedLock(DEP, o, ESC, "f")
            for _ in range(seconds):  # the lock window
                lock.send(auth, send)
                clock[0] += 1
            return lock, [int(t) for t, _ in sends]
        with mock.patch.dict(H.OUTSIDE, {"base": n}), mock.patch.object(H.time, "time", lambda: clock[0]), mock.patch.object(H, "log"):
            self.assertEqual(run(False)[1], [0, 30, 90, 210, 450, 930])
            self.assertEqual({g for _, g in sends}, {H.SIGNED_LOCK_GAS})
            code[WHO] = "0x6000"
            lock, at = run(False)
            self.assertEqual((at, sends[0][1], lock.stopped), ([0], H.SIGNED_LOCK_GAS_CODE, True))  # once, and for little
            with mock.patch.dict(H.OUTSIDE, {"arbitrum": n}):
                self.assertEqual(H.signed_lock_gas("arbitrum", True), H.SIGNED_LOCK_GAS_CODE + 500_000)
            lock, at = run(chain.GasCapped("the transaction needs 8,756,721 gas"))
            self.assertEqual((at, lock.stopped), ([0], True))
            self.assertEqual(len(run(None, 5)[1]), 5)  # its dry run fails now: nothing sent, asked again

    def test_an_address_the_coin_froze(self):
        self.node({"isBlackListed(address)": {"result": TRUE}})  # Tether's spelling
        self.assertIn("blacklisted by USDC", H.address_frozen(DEP, "base", "USDC", WHO))
        self.node({"isBlacklisted(address)": {"result": FALSE}})
        self.assertIsNone(H.address_frozen(DEP, "base", "USDC", WHO))
        self.assertIsNone(H.address_frozen(DEP, "base", "USDC", None))

    def test_a_node_error_makes_the_coin_unreadable_not_open(self):
        self.node({"paused()": {"result": FALSE}, "isBlacklisted(address)": {"error": {"code": 429, "message": "busy"}}})
        with self.assertRaises(RuntimeError):
            H.token_stop(DEP, "base", "USDC")

    def test_coin_wide_stops(self):
        self.node({"paused()": {"result": TRUE}})
        self.assertIn("is paused", H.token_stop(DEP, "base", "USDC"))
        n = self.node({})
        n.rpc = lambda method, params: ({"result": TRUE} if params[0]["data"][-40:] == ESC[2:] else
                                        {"error": {"code": 3, "message": "execution reverted"}})
        self.assertIn("escrow is frozen", H.token_stop(DEP, "base", "USDC"))
        self.assertIn("escrow is frozen", H.escrow_frozen(DEP, "base", "USDC"))
        self.node({})
        self.assertIsNone(H.token_stop(DEP, "base", "USDC"))  # every check reverts: an ordinary coin


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class TronFeeReads(unittest.TestCase):
    def fee(self, answers, mainnet=True):
        reads = iter(answers)
        calls = []

        def call(to, sig, args=(), out=()):
            calls.append(sig)
            a = next(reads)
            if isinstance(a, Exception):
                raise a
            return a
        ev = mock.Mock(call=call)
        ids = {H.CHAIN_CONFIG["base"].get("chain_id")} if mainnet else set()
        with mock.patch.dict(H.OUTSIDE, {"base": ev}), mock.patch.object(H, "is_tron", lambda c: True), \
                mock.patch.object(H, "MAINNET_CHAIN_IDS", ids), mock.patch.object(H.time, "sleep", lambda s: None):
            return H.token_fee_error(DEP, "base", "USDC"), len(calls)

    def test_a_failed_read_is_tried_again(self):
        self.assertEqual(self.fee([RuntimeError("timeout"), None, 0]), (None, 3))  # read on the third try
        self.assertEqual(self.fee([0]), (None, 1))

    def test_unreadable_after_every_try_counts_as_on_on_a_mainnet(self):
        why, n = self.fee([RuntimeError("timeout")] * H.FEE_READS)
        self.assertIn("can't be read", why)
        self.assertEqual(n, H.FEE_READS)
        self.assertEqual(self.fee([None] * H.FEE_READS, mainnet=False), (None, H.FEE_READS))

    def test_a_fee_on_stops_trades(self):
        why, _ = self.fee([10])
        self.assertIn("(10 bps)", why)


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class ReplacementCap(unittest.TestCase):
    """chain.Evm.send's price: fee_bump times the chain's price, at most max_bump times it, and a replacement
    must pay 9/8 of the last; over the cap it is not sent (AtCap) and waits for the chain's price to rise."""

    def setUp(self):
        self.base_fee, self.sent = 100, []
        ev = self.ev = chain.Evm("http://127.0.0.1:9")
        ev.checked_chain_id = None

        def rpc_result(method, params):
            return {"baseFeePerGas": hex(self.base_fee)} if method == "eth_getBlockByNumber" else None

        def rpc(method, params):
            if method == "eth_estimateGas":
                return {"result": hex(21_000)}
            self.sent.append(params)
            return {"result": "0x" + "ab" * 32}
        for name, fn in (("signing_chain_id", lambda: 31337), ("nonce", lambda addr, tag="latest": 7),
                         ("rpc_result", rpc_result), ("rpc", rpc), ("tip_wei", lambda: 0)):
            p = mock.patch.object(ev, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.acct = Account.create()

    def send(self, **kw):
        return self.ev.send(self.acct, WHO, b"", wait=False, max_bump=4.0, **kw)

    def test_the_price_and_its_cap(self):
        self.assertEqual(self.send()["gas_price"], 200)  # twice the base fee
        self.assertEqual(self.send(fee_bump=10.0)["gas_price"], 800)  # at most 4 times the price now
        r = self.send(fee_bump=4.0, replace={"nonce": 7, "gas_price": 700})
        self.assertEqual((r["nonce"], r["gas_price"]), (7, 800))  # 9/8 of 700 is under the cap
        with self.assertRaises(chain.AtCap):
            self.send(fee_bump=4.0, replace={"nonce": 7, "gas_price": 720})  # 9/8 of 720 is 811: over it
        n = len(self.sent)
        self.base_fee = 400  # the chain's price rose: so does the cap, and it goes out
        r = self.send(fee_bump=1.25, replace={"nonce": 7, "gas_price": 720})
        self.assertEqual((r["gas_price"], len(self.sent)), (1000, n + 1))


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class Windows(unittest.TestCase):
    def test_an_explicit_grace_is_bounded(self):
        g = H.CONFIG.setdefault("gateway", {})
        w = int(g.get("lock_window_s") or 60)
        with mock.patch.dict(g, {"lock_window_s": w, "lock_grace_s": 10 * w}):
            self.assertEqual(H.lock_grace_s(), w // 2)
        with mock.patch.dict(g, {"lock_window_s": w, "lock_grace_s": 1}):
            self.assertEqual(H.lock_grace_s(), 5)

    def test_a_signed_lock_lapses_at_lock_by_and_the_clocks_slack(self):
        p = {"sign_s": 30, "take_left": 100}
        self.assertEqual(H.lock_valid_before(1000, 2000, p, 990.5), 990 + H.auth_slack_s())
        self.assertEqual(H.lock_valid_before(1000, 2000, p, 5000), 1060)

    def test_the_tools_stop_asking_for_a_signature_a_person_s_time_before_sign_by(self):
        o = {"kind": "pay_in", "chain": "base", "award": {"awarded_at": 0, "lock_by": 10_000}}
        with mock.patch.object(H, "plan", lambda o: {"sign_s": 1_800, "lock_by": 5_400}):
            self.assertEqual(H.sign_by(o), 10_000 - 900)  # half a step before lock_by
            self.assertFalse(H.too_late_to_sign(o, 10_000 - 900 - 60))
            self.assertTrue(H.too_late_to_sign(o, 10_000 - 900 - 59))

    def test_every_config_leaves_time_to_sign_and_lapses_before_the_order_ends(self):
        for f in sorted((ROOT / "config").glob("*.json")):
            c = json.loads(f.read_text())
            g, step = c.get("gateway") or {}, (c.get("timing") or {}).get("step_s")
            if not g.get("lock_window_s"):
                continue
            p, window = {"sign_s": step}, g["lock_window_s"]
            with self.subTest(f.name), mock.patch.object(H, "CONFIG", {"gateway": g}):
                left = window - H.auth_min_s(p) - H.sign_margin_s(p)  # from the award to the tools' last ask
                self.assertGreaterEqual(left, window * 2 // 5)
                self.assertLessEqual(H.auth_slack_s(), H.lock_grace_s())
