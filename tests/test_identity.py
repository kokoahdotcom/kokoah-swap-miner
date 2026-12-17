"""identity and the address mapping: a filler's miner UID is checked closed, never passed on a failed read."""

from __future__ import annotations

import unittest
from unittest import mock

import support

if support.HAVE_DEPS:
    import chain
    import identity

ADDR = "0x1234567890abcdef1234567890abcdef12345678"
# What the Bittensor testnet's address-mapping precompile answered for ADDR (eth_call, 2026-12-15).
MAPPED = bytes.fromhex("0bb1a74daab45c56ccd4e4a51ad2b18a410f7da17dddd11d4bf06e66af98262b")


def no_rpc(*_a, **_k):
    raise AssertionError("no chain read expected")


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class Mapping(unittest.TestCase):
    def test_worked_out_without_a_node(self):
        with mock.patch.object(chain.BT, "rpc", no_rpc), mock.patch.object(chain, "post_json", no_rpc):
            self.assertEqual(chain.mapped_account(ADDR), MAPPED)
            self.assertEqual(chain.mapped_account(ADDR.upper().replace("0X", "0x")), MAPPED)
            self.assertEqual(chain.ss58_decode(chain.h160_to_ss58(ADDR)), MAPPED)

    def test_refuses_what_is_not_an_address(self):
        for bad in ("0x1234", "", "0x" + "zz" * 20):
            with self.assertRaises(ValueError):
                chain.mapped_account(bad)


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class Check(unittest.TestCase):
    def setUp(self):
        identity._ok.clear()

    def test_a_failed_read_fails_the_check_and_is_not_kept(self):
        with mock.patch.object(identity, "coldkey_of_uid", return_value=None) as read:
            self.assertIsNotNone(identity.check(ADDR, 7))
            self.assertIsNotNone(identity.check(ADDR, 7))  # asked again, not cached
            self.assertEqual(read.call_count, 2)
        self.assertEqual(identity._ok, {})

    def test_another_coldkey_fails(self):
        with mock.patch.object(identity, "coldkey_of_uid", return_value=bytes(32)):
            self.assertIn("not this EVM key's miner", identity.check(ADDR, 7))

    def test_the_right_coldkey_passes_and_is_kept_a_minute(self):
        with mock.patch.object(identity, "coldkey_of_uid", return_value=MAPPED) as read:
            self.assertIsNone(identity.check(ADDR, 7))
            self.assertIsNone(identity.check(ADDR, 7))
            self.assertEqual(read.call_count, 1)

    def test_miners_refuses_a_failed_read(self):
        with mock.patch.object(identity, "eth_call", return_value=None):
            with self.assertRaises(RuntimeError):
                identity.miners(1)
        with mock.patch.object(identity, "eth_call", return_value=2), \
                mock.patch.object(identity.BT, "call_many", return_value=[MAPPED, None]):
            with self.assertRaises(RuntimeError):
                identity.miners(1)
        with mock.patch.object(identity, "eth_call", return_value=2), \
                mock.patch.object(identity.BT, "call_many", return_value=[MAPPED, MAPPED]):
            self.assertEqual(identity.miners(1), {MAPPED: 0})


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class Quick(unittest.TestCase):
    """With Bittensor's main node down, a miner's check of its own UID read all 256 through the pacer's spare: 40 to 61 seconds."""
    MAIN, SECOND, THIRD = NODES = "http://main", "http://second", "http://third"
    OTHER = "0x" + "09" * 32

    def setUp(self):
        self.say = {u: {7: "0x" + MAPPED.hex()} for u in self.NODES}  # each node's coldkeys by UID; None: it hangs
        self.waited, self.asked = 0, []
        for name, v in (("post_json", self.post_json), ("endpoints", lambda c: list(self.NODES)), ("_peers", {}),
                        ("_chain_ids", {("bittensor", u): 964 for u in self.NODES})):
            self.enterContext(mock.patch.object(chain, name, v))
        self.enterContext(mock.patch.object(chain.BT, "urls", [self.MAIN]))
        self.enterContext(mock.patch.object(chain.BT, "chain_id", None))

    def post_json(self, url, body, tries=8, timeout=30):
        items = body if isinstance(body, list) else [body]
        self.asked.append((url, len(items)))
        if self.say[url] is None:
            self.waited += tries * timeout
            raise TimeoutError("timed out")
        if len(items) > 50:
            return {"error": {"code": -32010, "message": "The batch request was too large"}}
        count = chain.selector("getUidCount(uint16)").hex()
        out = [{"id": q["id"], "result": "0x" + f"{256:064x}" if d[2:10] == count else self.say[url].get(int(d[-64:], 16), self.OTHER)}
               for q in items for d in (q["params"][0]["data"],)]
        return out if isinstance(body, list) else out[0]

    def test_a_known_uid_takes_one_call(self):
        self.assertEqual(identity.quick_uid(ADDR, 7), 7)
        self.assertEqual(self.asked, [(self.MAIN, 1)])

    def test_the_next_node_is_asked_soon(self):
        self.say[self.MAIN] = None
        self.assertEqual(identity.quick_uid(ADDR, 7), 7)
        self.say[self.SECOND] = None
        self.assertEqual(identity.quick_uid(ADDR), 7)  # also when it has to look for it
        self.assertLessEqual(self.waited, 18)  # three times one short try

    def test_an_answer_is_taken_as_it_is(self):
        self.say[self.MAIN] = {7: self.OTHER}
        self.assertIsNone(identity.quick_uid(ADDR, 7))
        self.say[self.MAIN], self.say[self.SECOND] = None, {3: "0x" + MAPPED.hex()}
        self.assertIsNone(identity.quick_uid(ADDR, 7))
        self.assertEqual(identity.quick_uid(ADDR), 3)
        self.say[self.SECOND] = {}
        self.assertIsNone(identity.quick_uid(ADDR))

    def test_no_answer_is_none(self):
        self.say = dict.fromkeys(self.NODES)
        for known in (7, None):
            with self.assertRaises(OSError):
                identity.quick_uid(ADDR, known)
        self.say[self.THIRD] = {7: "0x"}  # nor is one that can't be read
        with self.assertRaises(OSError):
            identity.quick_uid(ADDR, 7)


if __name__ == "__main__":
    unittest.main()
