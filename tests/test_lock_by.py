"""A filler (or matched seller) locks only inside the gateway's lock-by time, and sends nothing after it."""

from __future__ import annotations

import time
import unittest
from unittest import mock

import support

if support.HAVE_DEPS:
    import hashlock as H

P = {"step": 1.0, "lock_by": 3.0}


def locked_order(t: float, status: str = "locked") -> dict:
    return {"status": status, "history": [{"t": t - 5, "status": "awarded"}, {"t": t, "status": "locked"}]}


@unittest.skipUnless(support.HAVE_DEPS, support.NEEDS_DEPS)
class LockBy(unittest.TestCase):
    def run_checks(self, check_s: float, order=None, final=True):
        sent = []
        t = time.time()

        def check():
            time.sleep(check_s)
            return None
        with mock.patch.object(H, "wait_final", return_value=final):
            err = H.checked_in_time(check, {}, "base", b"\0" * 32, P, order or (lambda: locked_order(t)), "the lock")
        if err is None:
            sent.append("lock")  # what the callers do next
        return err, sent

    def test_fast_checks_may_lock(self):
        self.assertEqual(self.run_checks(0.0), (None, ["lock"]))

    def test_checks_that_run_past_the_lock_by_time_send_no_lock(self):
        # lock_by 3 s less one step: 2 s from "locked"; two checks of 1.2 s end after it
        err, sent = self.run_checks(1.2)
        self.assertIn("lock", err)
        self.assertEqual(sent, [])

    def test_no_lock_if_the_order_is_no_longer_locked(self):
        t = time.time()
        states = iter([locked_order(t)])  # the first read; the one before the lock says ended
        err, sent = self.run_checks(0.0, lambda: next(states, locked_order(t, "ended")))
        self.assertIn("no longer locked", err)
        self.assertEqual(sent, [])

    def test_no_lock_if_the_gateway_never_holds_it_locked(self):
        err, sent = self.run_checks(0.0, lambda: locked_order(time.time(), "awarded"))
        self.assertTrue(err)
        self.assertEqual(sent, [])

    def test_a_lock_not_final_in_the_time_left_is_refused(self):
        err, sent = self.run_checks(0.0, final=False)
        self.assertIn("not final", err)
        self.assertEqual(sent, [])

    def test_the_gateways_wait_for_locked_comes_first_and_its_error_stops_the_fill(self):
        t = time.time()
        asked = []

        def took(wait_s):
            asked.append(wait_s)
            return "the gateway has not taken the customer's lock"
        with mock.patch.object(H, "wait_final", return_value=True):
            err = H.checked_in_time(lambda: None, {}, "base", b"\0" * 32, P, lambda: locked_order(t), "the lock",
                                    took, lambda: 7.0)
        self.assertIn("not taken", err)
        self.assertEqual(asked, [7.0])

    def test_the_time_is_counted_from_the_gateways_locked_entry(self):
        self.assertEqual(H.lock_by_time(locked_order(100.0), P), 102.0)
        self.assertIsNone(H.lock_by_time(locked_order(100.0, "ended"), P))
        self.assertIsNone(H.lock_by_time(None, P))


if __name__ == "__main__":
    unittest.main()
