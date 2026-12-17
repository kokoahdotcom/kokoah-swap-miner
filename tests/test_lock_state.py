"""An escrow lock read while a claim is in flight: Tron's nodes answer "latest" reads from the state with
the transactions they have taken in but not yet put in a block, where the lock is settled and claimed_at is
still 0. Before the lock's deadline that can't be a refund, so base_lock reads it as not settled yet."""

from __future__ import annotations

import unittest
from unittest import mock

import support

if support.HAVE_DEPS:
    import hashlock as H

PAYER, PAYEE, USDC = "0x" + "a1" * 20, "0x" + "b2" * 20, "0x" + "c0" * 20
DEP = {"chains": {"base": {"escrow": "0x" + "e5" * 20, "tokens": {"USDC": USDC}}}}
DEADLINE = 1_800_000_000


class Node:
    def __init__(self, settled: bool, claimed_at: int):
        self.answer = (PAYER, DEADLINE, settled, PAYEE, DEADLINE - 600, USDC, claimed_at, 5_000_000, b"\x77" * 32)

    def call(self, *a, **k):
        return self.answer


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class LockState(unittest.TestCase):
    def read(self, settled: bool, claimed_at: int, now: int) -> dict:
        with mock.patch.dict(H.OUTSIDE, {"base": Node(settled, claimed_at)}), \
                mock.patch.object(H, "base_now", lambda chain="base": now):
            return H.base_lock(DEP, b"\x11" * 32, "base")

    def test_a_claim_seen_before_its_block_is_not_a_refund(self):
        lk = self.read(True, 0, DEADLINE - 1000)
        self.assertFalse(lk["settled"])  # not refunded: asked again, the claim's block shows it claimed
        self.assertEqual(lk["claimed_at"], 0)

    def test_after_the_deadline_settled_without_a_claim_is_a_refund(self):
        self.assertTrue(self.read(True, 0, DEADLINE + 1)["settled"])

    def test_a_claim_is_a_claim(self):
        lk = self.read(True, DEADLINE - 900, DEADLINE - 1000)
        self.assertTrue(lk["settled"])
        self.assertEqual(lk["claimed_at"], DEADLINE - 900)

    def test_an_open_lock_asks_no_time(self):
        with mock.patch.dict(H.OUTSIDE, {"base": Node(False, 0)}), \
                mock.patch.object(H, "base_now", side_effect=AssertionError("no time read for an open lock")):
            self.assertFalse(H.base_lock(DEP, b"\x11" * 32, "base")["settled"])


if __name__ == "__main__":
    unittest.main()
