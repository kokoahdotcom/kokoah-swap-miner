"""Facts that move money are confirmed by several RPC endpoints, and each chain's finality setting is checked before a
service starts.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import support
from fakenode import FakeNode

if support.HAVE_DEPS:
    import chain
    import hashlock as H
    from eth_abi import encode

ESCROW = "0x" + "e5" * 20
USDC = "0x" + "c0" * 20
PAYER = "0x" + "a1" * 20
PAYEE = "0x" + "b2" * 20
HASH = bytes.fromhex("77" * 32)
LID = bytes.fromhex("11" * 32)
DEP = {"chains": {"base": {"escrow": ESCROW, "tokens": {"USDC": USDC}}}}


def lock_answer(exists: bool = True, amount: int = 5_000_000, block: int = 500) -> str:
    v = [PAYER, 1_700_100_000, False, PAYEE, 1_700_000_000 + block, USDC, 0, amount, HASH] if exists else \
        ["0x" + "00" * 20, 0, False, "0x" + "00" * 20, 0, "0x" + "00" * 20, 0, 0, bytes(32)]
    return "0x" + encode(list(H.BASE_LOCK), v).hex()


def locks_call() -> tuple[str, str]:
    return ESCROW.lower(), "0x" + chain.calldata("locks(bytes32)", (LID,)).hex()


def locked_log(block: int, block_hash: str = "0x" + "aa" * 32) -> dict:
    return {"address": ESCROW, "topics": [H.LOCKED_BASE, "0x" + LID.hex()], "data": "0x",
            "blockNumber": hex(block), "blockHash": block_hash, "transactionHash": "0x" + "bb" * 32}


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class Agreement(unittest.TestCase):
    def setUp(self):
        self.nodes = [FakeNode(chain_id=84532) for _ in range(3)]
        chain._peers.clear()
        chain._chain_ids.clear()

    def tearDown(self):
        for n in self.nodes:
            n.close()
        chain._peers.clear()
        chain._chain_ids.clear()

    def use(self, nodes, agree=None):
        cfg = {"rpc": nodes[0].url, "rpc_fallbacks": [n.url for n in nodes[1:]], "chain_id": 84532, "finality": 0}
        if agree is not None:
            cfg["agree"] = agree
        p1 = mock.patch.dict(chain.CHAIN_CONFIG, {"base": {**chain.CHAIN_CONFIG["base"], **cfg}})
        p2 = mock.patch.dict(chain.OUTSIDE, {"base": chain.Evm(nodes[0].url)})
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def read_lock(self, ev):
        return ev.call(ESCROW, "locks(bytes32)", (LID,), H.BASE_LOCK)

    def test_two_endpoints_must_give_the_same_answer(self):
        a, b, _ = self.nodes
        self.use([a, b])
        a.calls[locks_call()] = lock_answer()
        b.calls[locks_call()] = lock_answer()
        self.assertEqual(chain.agreed("base", self.read_lock)[7], 5_000_000)
        b.calls[locks_call()] = lock_answer(amount=1)  # one answers otherwise
        with self.assertRaises(chain.Disagreement):
            chain.agreed("base", self.read_lock, tries=1)
        b.broken = True  # one fails: two of two can't agree
        with self.assertRaises(chain.Disagreement):
            chain.agreed("base", self.read_lock, tries=1)

    def test_one_lying_endpoint_of_three_is_outvoted(self):
        a, b, c = self.nodes
        self.use([a, b, c])
        a.calls[locks_call()] = lock_answer()  # the first one shows a lock that does not exist
        b.calls[locks_call()] = lock_answer(exists=False)
        c.calls[locks_call()] = lock_answer(exists=False)
        self.assertFalse(H.base_lock(DEP, LID, agree=True)["exists"])

    def test_endpoints_behind_the_block_give_no_vote(self):
        # the main endpoint has the lock at block 1000; the others have not reached it (they would
        # answer "no lock" for the block they have): that is no answer, not a vote against
        a, b, c = self.nodes
        self.use([a, b, c])
        a.calls[locks_call()] = lock_answer()
        for n in (b, c):
            n.calls[locks_call()] = lock_answer(exists=False)
            n.head = 999
        with mock.patch.object(H, "base_now", return_value=1_700_000_600):
            err = H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60)
            self.assertIsInstance(err, H.NotYet)  # not yet, and no failure
            self.assertEqual(H.settle(lambda: H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60), 1.5, 0.3)
                             .__class__, H.NotYet)
            # they catch up: the same check passes
            for n in (b, c):
                n.head = 1000
                n.calls[locks_call()] = lock_answer()
            self.assertIsNone(H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60))

    def test_a_busy_fallback_does_not_stretch_a_round(self):
        a, b, _ = self.nodes
        self.use([a, b])
        a.calls[locks_call()] = lock_answer()
        b.http_status = 429  # busy: a retrying peer would take over a minute
        t0 = time.time()
        with mock.patch.object(H, "base_now", return_value=1_700_000_600):
            err = H.settle(lambda: H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60), 5)
        self.assertIsInstance(err, H.NotYet)
        self.assertLess(time.time() - t0, 10)
        t0 = time.time()
        self.assertFalse(H.wait_final(DEP, "base", LID, 3))
        self.assertLess(time.time() - t0, 12)

    def test_a_failed_pin_read_is_not_yet(self):
        a, b, _ = self.nodes
        self.use([a, b])
        a.http_status = 500  # the main endpoint: the pin read itself fails
        with mock.patch.object(chain.time, "sleep"), mock.patch.object(H, "base_now", return_value=1_700_000_600):
            err = H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60)
            self.assertIsInstance(err, H.NotYet)

    def test_a_check_waits_for_lagging_endpoints_to_catch_up(self):
        a, b, c = self.nodes
        self.use([a, b, c])
        for n in (a, b, c):
            n.calls[locks_call()] = lock_answer()
        b.head = c.head = 999

        def catch_up():
            time.sleep(1.0)
            b.head = c.head = 1000
        threading.Thread(target=catch_up, daemon=True).start()
        with mock.patch.object(H, "base_now", return_value=1_700_000_600):
            self.assertIsNone(H.settle(lambda: H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60), 10, 0.3))

    def test_two_of_two_with_one_briefly_failing_waits(self):
        a, b, _ = self.nodes
        self.use([a, b])
        a.calls[locks_call()] = lock_answer()
        b.calls[locks_call()] = lock_answer()
        b.broken = True
        with mock.patch.object(H, "base_now", return_value=1_700_000_600):
            err = H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60)
            self.assertIsInstance(err, H.NotYet)  # not an end of the trade
            b.broken = False
            self.assertIsNone(H.settle(lambda: H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60), 10, 0.3))

    def test_wrong_terms_the_quorum_agrees_on_fail_at_once(self):
        a, b, _ = self.nodes
        self.use([a, b])
        a.calls[locks_call()] = b.calls[locks_call()] = lock_answer(amount=1)
        with mock.patch.object(H, "base_now", return_value=1_700_000_600):
            err = H.settle(lambda: H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60), 30, 1)
        self.assertIn("holds 1", err)
        self.assertNotIsInstance(err, H.NotYet)

    def test_the_agreed_lock_search_never_reads_below_the_floor(self):
        a, b, c = self.nodes
        self.use([a, b, c])
        a.head = c.head = 100_000
        b.head = 99_000  # behind the lock's block
        a.final = b.final = c.final = 99_990
        a.calls[locks_call()] = lock_answer(block=99_500)  # its own time says where to look
        for n in (a, c):
            n.logs.append(locked_log(99_500))
        self.assertTrue(H.wait_final(DEP, "base", LID, timeout=8))
        floor = 99_500 - H.FLOOR_MARGIN
        self.assertGreaterEqual(min(c.log_from), floor)  # never below the floor
        self.assertGreaterEqual(min(a.log_from[1:]), floor)  # (the main endpoint's first read gave the floor)
        self.assertGreaterEqual(min(b.log_from), floor)  # a lagging endpoint looks there too, and nowhere else

    def test_an_endpoint_of_another_chain_does_not_count(self):
        a, b, _ = self.nodes
        b.chain_id = 1
        self.use([a, b])
        a.calls[locks_call()] = lock_answer()
        b.calls[locks_call()] = lock_answer()
        with self.assertRaises(chain.Disagreement):
            chain.agreed("base", self.read_lock, tries=1)

    def test_the_customer_lock_check_needs_agreement(self):
        a, b, _ = self.nodes
        self.use([a, b])
        a.calls[locks_call()] = lock_answer()  # a lying primary: a lock the chain does not hold
        b.calls[locks_call()] = lock_answer(exists=False)
        with mock.patch.object(H, "base_now", return_value=1_700_000_600):
            err = H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60)
            self.assertIsNotNone(err)
            # an observer (the gateway, settled_ok) reads one endpoint, as before
            self.assertIsNone(H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60, settled_ok=True))
            b.calls[locks_call()] = lock_answer()
            self.assertIsNone(H.check_base_lock(DEP, LID, PAYEE, "USDC", 5_000_000, HASH, 60))

    def test_one_endpoint_reads_as_before(self):
        a = self.nodes[0]
        self.use([a])
        a.calls[locks_call()] = lock_answer()
        self.assertTrue(H.base_lock(DEP, LID, agree=True)["exists"])

    def test_final_only_when_the_endpoints_agree(self):
        a, b, _ = self.nodes
        self.use([a, b])
        a.calls[locks_call()] = lock_answer(block=100)
        a.logs.append(locked_log(100))
        self.assertFalse(H.wait_final(DEP, "base", LID, timeout=1))  # the other endpoint has no such lock
        b.logs.append(locked_log(100, "0x" + "cc" * 32))
        self.assertFalse(H.wait_final(DEP, "base", LID, timeout=1))  # in another block (a fork)
        b.logs[:] = [locked_log(100)]
        b.head = b.final = 99  # not final there yet
        self.assertFalse(H.wait_final(DEP, "base", LID, timeout=1))
        b.head, b.final = 1000, 990
        self.assertTrue(H.wait_final(DEP, "base", LID, timeout=3))


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class Finality(unittest.TestCase):
    def test_settings(self):
        local = {"rpc": "http://127.0.0.1:18545", "chain_id": 31337}
        public = {"rpc": "https://sepolia.base.org", "chain_id": 84532}
        main = {"rpc": "https://mainnet.base.org", "rpc_fallbacks": ["https://base-rpc.publicnode.com"], "chain_id": 8453}
        ok = [({**local, "finality": 0}, False), ({**public, "finality": 3}, False), ({**public, "finality": "safe"}, False),
              ({**main, "finality": "finalized"}, False), ({**main, "finality": "safe"}, False)]
        bad = [({**public, "finality": 1}, False), ({**main, "finality": 64}, False), ({**local, "finality": "latest"}, False),
               ({**local, "finality": -1}, False), ({**local, "finality": True}, False),
               ({**main, "finality": "finalized", "rpc_fallbacks": []}, False),  # a mainnet needs two endpoints
               ({**main, "finality": "finalized", "agree": 1}, False),
               ({**public, "finality": 10}, True)]  # the whole config is for mainnet: tags only
        for c, mainnet in ok:
            self.assertIsNone(H.finality_error("x", c, mainnet), c)
        for c, mainnet in bad:
            self.assertIsNotNone(H.finality_error("x", c, mainnet), c)
        self.assertIsNone(H.finality_error("bittensor", {"rpc": "http://127.0.0.1:9944", "finality": "finalized"}, False))
        self.assertIsNotNone(H.finality_error("bittensor", {"rpc": "http://127.0.0.1:9944", "finality": 2}, False))

    def test_a_service_refuses_to_start_on_a_bad_setting(self):
        cfg = json.loads((support.ROOT / "tests" / "local.json").read_text())
        cfg["identity"]["netuid"] = 1
        cfg["state_dir"] = tempfile.mkdtemp(prefix="state-")
        cfg["chains"]["base"].update(rpc="https://mainnet.base.org", chain_id=8453, finality=10)
        path = os.path.join(tempfile.mkdtemp(prefix="cfg-"), "bad.json")
        with open(path, "w") as f:
            json.dump(cfg, f)
        code = f"import sys; sys.path.insert(0, {str(support.ROOT / 'services')!r}); import hashlock"
        p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                           env={**os.environ, "KOKOAH_SWAP_CONFIG": path})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("finality", p.stderr)


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class NodeIsMainnet(unittest.TestCase):
    """A chain whose node is a mainnet (by the chain id the node itself reports) gets the mainnet
    rules, even if the config names no chain id and has no "mainnet" flag: the flag can't be forgotten."""

    def setUp(self):
        self.bt, self.base = FakeNode(chain_id=964), FakeNode(chain_id=31337)  # Bittensor mainnet's EVM id
        self.addCleanup(self.bt.close)
        self.addCleanup(self.base.close)

    def use(self, bt_cfg: dict, base_cfg: dict | None = None):
        base_cfg = {"rpc": self.base.url, "chain_id": 31337, "finality": 0, **(base_cfg or {})}
        for p in (mock.patch.dict(H.CONFIG, {"bittensor_rpc": self.bt.url}),
                  mock.patch.dict(H.BT_CONFIG, bt_cfg, clear=True),
                  mock.patch.dict(chain.CHAIN_CONFIG, {"base": base_cfg}, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def test_a_mainnet_bittensor_node_with_one_endpoint_is_refused(self):
        self.use({"finality": "finalized"})
        with self.assertRaises(SystemExit) as e:
            H.check_finality({"bittensor": 964, "base": 31337})
        self.assertIn("bittensor", str(e.exception))

    def test_with_two_agreeing_endpoints_it_is_accepted(self):
        self.use({"finality": "finalized", "rpc_fallbacks": ["https://lite.chain.opentensor.ai"], "agree": 2})
        H.check_finality({"bittensor": 964, "base": 31337})

    def test_a_local_chain_is_still_accepted(self):
        self.use({"finality": "finalized"})
        H.check_finality({"bittensor": 945, "base": 31337})  # a local (or test) Subtensor's EVM

    def test_an_outside_node_on_mainnet_is_refused_whatever_the_config_says(self):
        self.use({"finality": "finalized"}, {"finality": 10})  # the config says 31337, the node is Base mainnet
        with self.assertRaises(SystemExit) as e:
            H.check_finality({"bittensor": 945, "base": 8453})
        self.assertIn("base", str(e.exception))

    def test_the_chain_check_passes_the_ids_the_nodes_report(self):
        self.use({"finality": "finalized"})
        bt, base = chain.Evm(self.bt.url), chain.Evm(self.base.url)
        with mock.patch.dict(H._node_ids, clear=True), mock.patch.object(H, "BT", bt), \
                mock.patch.dict(chain.OUTSIDE, {"base": base}, clear=True), \
                mock.patch.object(H.M, "chain_problems", return_value=[]):
            with self.assertRaises(SystemExit) as e:  # one Bittensor endpoint, and the node is mainnet
                H.check_chains()
            self.assertIn("bittensor", str(e.exception))
            self.assertEqual(H._node_ids, {})  # nothing pinned: no service trades on it
            self.bt.chain_id = 945
            self.assertEqual(H.check_chains(), {"bittensor": 945, "base": 31337})

    def test_a_node_that_cannot_be_read_stops_it(self):
        self.use({"finality": "finalized"})
        self.base.broken = True
        with mock.patch.dict(H._node_ids, clear=True), mock.patch.object(H, "BT", chain.Evm(self.bt.url)), \
                mock.patch.dict(chain.OUTSIDE, {"base": chain.Evm(self.base.url)}, clear=True):
            with self.assertRaises(SystemExit):
                H.check_chains()


if __name__ == "__main__":
    unittest.main()
