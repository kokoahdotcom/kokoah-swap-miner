"""State files: written whole and synced with a copy kept, never read as empty when they are bad, one
process per service, and the filler's secrets kept only as long as a lock could need them."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support

import common


class Json(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="state-"))
        self.f = self.dir / "orders.json"

    def test_round_trip_private_and_synced(self):
        synced = []
        real = os.fsync
        with mock.patch.object(os, "fsync", side_effect=lambda fd: (synced.append(fd), real(fd))):
            common.save_json(self.f, {"a": 1})
        self.assertTrue(synced)
        self.assertEqual(common.load_json(self.f, None), {"a": 1})
        self.assertEqual(stat.S_IMODE(self.f.stat().st_mode), 0o600)

    def test_a_group_file_follows_the_umask_and_a_secret_stays_private(self):
        old = os.umask(0o027)
        try:
            common.save_json(self.f, {"a": 1}, mode=0o666)
            common.save_json(self.f, {"a": 2}, mode=0o666)
            private = self.dir / "keys.json"
            common.save_json(private, {"k": 1})
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(self.f.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(self.f.with_name(self.f.name + ".bak").stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o600)

    def test_missing_is_the_default(self):
        self.assertEqual(common.load_json(self.f, {"empty": True}), {"empty": True})

    def test_the_last_good_copy_is_kept(self):
        common.save_json(self.f, {"v": 1})
        common.save_json(self.f, {"v": 2})
        self.assertEqual(common.load_json(self.f.with_name(self.f.name + ".bak"), None), {"v": 1})
        self.f.write_text('{"v": 3, "cut off')  # a bad file: the copy is read instead
        self.assertEqual(common.load_json(self.f, None), {"v": 1})

    def test_a_bad_file_with_no_good_copy_refuses(self):
        self.f.write_text("{not json")
        with self.assertRaises(common.StateError):
            common.load_json(self.f, {})
        (self.dir / "orders.json.bak").write_text("")
        with self.assertRaises(common.StateError):
            common.load_json(self.f, {})


class OneProcess(unittest.TestCase):
    def test_a_second_process_is_refused(self):
        lock = Path(tempfile.mkdtemp(prefix="lock-")) / "gateway.lock"
        common.single_instance(lock)
        code = ("import sys; sys.path.insert(0, %r); import common; common.single_instance(__import__('pathlib').Path(%r))"
                % (str(support.ROOT / "services"), str(lock)))
        p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("already running", p.stderr + p.stdout)


class Secrets(unittest.TestCase):
    def setUp(self):
        self.f = Path(tempfile.mkdtemp(prefix="secrets-")) / "filler-secrets.json"

    def test_kept_and_found(self):
        st = common.Secrets(self.f)
        st.add("0xAB", "0x01")
        self.assertEqual(st.get("0xab"), "0x01")
        self.assertIsNone(st.get("0xcd"))
        self.assertEqual(stat.S_IMODE(self.f.stat().st_mode), 0o600)

    def test_old_secrets_are_dropped(self):
        st = common.Secrets(self.f, keep_s=100)
        with mock.patch.object(common.time, "time", return_value=1_000.0):
            st.add("0x01", "0xs1")
        with mock.patch.object(common.time, "time", return_value=1_050.0):
            st.add("0x02", "0xs2")
        with mock.patch.object(common.time, "time", return_value=1_120.0):
            st.add("0x03", "0xs3")
        self.assertIsNone(st.get("0x01"))
        self.assertEqual(st.get("0x02"), "0xs2")
        self.assertEqual(st.get("0x03"), "0xs3")

    def test_the_old_format_is_read_and_kept(self):
        self.f.write_text('{"0x01": "0xs1"}')
        st = common.Secrets(self.f, keep_s=100)
        self.assertEqual(st.get("0x01"), "0xs1")
        st.add("0x02", "0xs2")
        self.assertEqual(st.get("0x01"), "0xs1")

    def test_a_bad_file_is_never_overwritten(self):
        self.f.write_text('{"0x01": "0xs1", "0x02"')
        st = common.Secrets(self.f)
        with self.assertRaises(common.StateError):
            st.add("0x03", "0xs3")
        with self.assertRaises(common.StateError):
            st.get("0x01")
        self.assertEqual(self.f.read_text(), '{"0x01": "0xs1", "0x02"')


if __name__ == "__main__":
    unittest.main()
