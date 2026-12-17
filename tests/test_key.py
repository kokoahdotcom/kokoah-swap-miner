"""The EVM key: read from btcli's encrypted file only, unlocked in memory only, never made, never shown."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support
from eth_account import Account

import minerkey as K
import swap
from world import PASSWORD, World


class Key(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"BT_WALLET_PATH": str(self.dir)}))
        for k in ("CREDENTIALS_DIRECTORY", K.PASSWORD_ENV):
            os.environ.pop(k, None)
        self.key = Account.create()
        self.file = self.dir / "my-wallet" / "evmkeys" / "swap"
        self.file.parent.mkdir(parents=True)
        # as btcli 11 writes it: Account.encrypt, here with a light scrypt
        self.file.write_text(json.dumps(Account.encrypt(self.key.key, PASSWORD, iterations=2), indent=2) + "\n")

    def problem(self, f, *args, **env) -> str:
        with mock.patch.dict(os.environ, env), self.assertRaises(K.KeyProblem) as e:
            f(*args)
        self.assertIsNone(e.exception.__cause__)
        for secret in (self.key.key.hex(), PASSWORD):
            self.assertNotIn(secret, str(e.exception))
        return str(e.exception)

    def test_btclis_file_by_its_name(self):
        f = K.key_file("my-wallet/swap", None)
        self.assertEqual(f, self.file)
        self.assertEqual(K.address_of(f), self.key.address)  # no password
        with mock.patch.dict(os.environ, {K.PASSWORD_ENV: PASSWORD}):
            self.assertEqual(K.unlock(f).key, self.key.key)
            self.assertNotIn(K.PASSWORD_ENV, os.environ)  # no child process gets it
        self.assertEqual(K.key_file("my-wallet/swap", None, "/other"), Path("/other/my-wallet/evmkeys/swap"))
        for bad in ("swap", "my-wallet/", "/swap", "a/b/c", "../swap", "my-wallet/.."):
            self.assertIn("WALLET/NAME", self.problem(K.key_file, bad, None))
        self.assertIn("say which key", self.problem(K.key_file, None, None))

    def test_the_prompt_and_the_credentials(self):
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("getpass.getpass", return_value=PASSWORD) as ask:
            self.assertEqual(K.unlock(self.file).address, self.key.address)
        ask.assert_called_once()
        creds = self.dir / "creds"
        creds.mkdir()
        (creds / "evm-key").write_bytes(self.file.read_bytes())
        (creds / "evm-key-password").write_text(PASSWORD + "\n")
        with mock.patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(creds), K.PASSWORD_ENV: "another"}):
            self.assertEqual(K.unlock(K.key_file(None, None)).address, self.key.address)
            self.assertNotIn(K.PASSWORD_ENV, os.environ)

    @unittest.skipUnless(sys.platform == "linux", "Linux's own protection")
    def test_no_core_dump_before_the_password_is_asked(self):
        code = '''
import ctypes, getpass, resource, sys
from pathlib import Path
import minerkey as K
def ask(_):
    print(resource.getrlimit(resource.RLIMIT_CORE), ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))  # PR_GET_DUMPABLE
    return sys.argv[2]
getpass.getpass, sys.stdin = ask, type("Terminal", (), {"isatty": lambda self: True})()
K.unlock(Path(sys.argv[1]))
'''
        p = subprocess.run([sys.executable, "-B", "-c", code, str(self.file), PASSWORD], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "PYTHONPATH": str(support.ROOT / "services")})
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "(0, 0) 0"), p.stderr)

    def test_a_missing_key_stops_and_none_is_made(self):
        before = sorted(self.dir.rglob("*"))
        said = self.problem(K.unlock, K.key_file("my-wallet/swop", None), **{K.PASSWORD_ENV: PASSWORD})
        self.assertIn("no key file", said)
        self.assertIn("never makes a key", said)
        self.assertEqual(sorted(self.dir.rglob("*")), before)
        with self.assertRaises(SystemExit):  # nor does the engine have another way to one
            swap.evm_key("swap-miner")

    def test_what_is_no_encrypted_key_is_refused_unshown(self):
        for text in (self.key.key.hex(), "0x" + self.key.key.hex(), json.dumps({"key": self.key.key.hex()}), "[]", "", "{}"):
            self.file.write_text(text)
            self.assertIn("not an encrypted EVM key", self.problem(K.unlock, self.file, **{K.PASSWORD_ENV: PASSWORD}))

    def test_a_wrong_password_and_another_keys_address(self):
        self.assertIn("wrong password", self.problem(K.unlock, self.file, **{K.PASSWORD_ENV: "wrong"}))
        d = json.loads(self.file.read_text())
        for part, bad in (("kdfparams", {}), ("cipherparams", {"iv": "zz"}), ("kdf", "rot13")):
            self.file.write_text(json.dumps({**d, "crypto": {**d["crypto"], part: bad}}))
            said = self.problem(K.unlock, self.file, **{K.PASSWORD_ENV: PASSWORD})
            self.assertIn("is damaged", said)
            self.assertNotIn("wrong password", said)
        self.file.write_text(json.dumps(d))
        with mock.patch("sys.stdin.isatty", return_value=False):
            self.assertIn("no password", self.problem(K.unlock, self.file))
        d = json.loads(self.file.read_text())
        self.file.write_text(json.dumps({**d, "address": "12" * 20}))
        self.assertIn("not using it", self.problem(K.unlock, self.file, **{K.PASSWORD_ENV: PASSWORD}))


class Program(unittest.TestCase):
    def test_the_program_says_so_and_shows_no_key(self):
        w = World(deployed=False)
        self.addCleanup(w.close)
        r = w.call("run", "--evm-key", "my-wallet/nope", "--spread-bps", "50", BT_WALLET_PASSWORD=PASSWORD)
        self.assertEqual(r.returncode, 2)
        self.assertIn("no key file", r.stderr)
        r = w.call("run", "--evm-key", "my-wallet/swap", "--spread-bps", "50", BT_WALLET_PASSWORD="wrong")
        self.assertEqual((r.returncode, "wrong password" in r.stderr), (2, True))
        r = w.call("run", "--evm-key", "my-wallet/swap", "--spread-bps", "50")
        self.assertEqual((r.returncode, "no password" in r.stderr), (2, True))
        self.assertEqual([p.name for p in w.key_file.parent.iterdir()], ["swap"])
        p = w.start("run", "--evm-key", "my-wallet/swap", "--spread-bps", "50", BT_WALLET_PASSWORD=PASSWORD)
        self.assertTrue(p.wait_for("waiting for the opening"), p.output())
        w.open()
        self.assertTrue(p.wait_for("miner UID 3 on subnet 39, spread 50 bps"), p.output())
        p.stop()
        hexkey = w.key.key.hex().removeprefix("0x")
        self.assertNotIn(hexkey, p.output())
        self.assertNotIn(PASSWORD, p.output())
        for f in (w.dir / ".kokoah-swap-miner").rglob("*"):  # nor is it written anywhere
            if f.is_file():
                self.assertNotIn(hexkey, f.read_text(errors="replace"))
                self.assertNotIn(PASSWORD, f.read_text(errors="replace"))


if __name__ == "__main__":
    unittest.main()
