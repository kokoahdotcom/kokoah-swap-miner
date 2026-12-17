"""The swap miner's EVM key, read from btcli's encrypted file.

`btcli evm key new --name swap -w my-wallet` writes ~/.bittensor/wallets/my-wallet/evmkeys/swap, a standard Ethereum
keystore (version 3): the key encrypted with your password, its address in the clear. This module unlocks it in memory.
It never makes a key, never writes one, and never logs or prints one; an error names the file, never what is in it. Before
it asks for the password it turns off core dumps, so a crash can't write the key to disk either.

The password, from the first of these there is:
  - the systemd credential `evm-key-password` (deploy/kokoah-swap-miner.service);
  - BT_WALLET_PASSWORD in the environment, as btcli reads it. It is taken out of the environment at once;
  - a prompt, on a terminal.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
from pathlib import Path

PASSWORD_ENV = "BT_WALLET_PASSWORD"
KEY_CREDENTIAL, PASSWORD_CREDENTIAL = "evm-key", "evm-key-password"
WALLETS = "~/.bittensor/wallets"
PR_SET_DUMPABLE = 4  # prctl's
MAKE_ONE = "Make one with btcli (`btcli evm key new`), or name the right file. This program never makes a key"


class KeyProblem(Exception):
    """The key can't be used. Its text is for the miner, and holds nothing of the key or the password."""


def _credential(name: str) -> Path | None:
    folder = os.environ.get("CREDENTIALS_DIRECTORY")
    f = Path(folder) / name if folder else None
    return f if f and f.is_file() else None


def key_file(evm_key: str | None, keystore: str | None, wallet_path: str | None = None) -> Path:
    """Where the encrypted key is: `keystore`, a file; or `evm_key`, WALLET/NAME as btcli has it; or the credential the
    service was handed."""
    if keystore:
        return Path(keystore).expanduser()
    if evm_key:
        wallet, _, name = evm_key.partition("/")
        if not wallet or not name or "/" in name or {wallet, name} & {".", ".."}:
            raise KeyProblem(f"--evm-key takes WALLET/NAME, as in my-wallet/swap, not {evm_key!r}")
        folder = wallet_path or os.environ.get("BT_WALLET_PATH") or WALLETS
        return Path(folder).expanduser() / wallet / "evmkeys" / name
    f = _credential(KEY_CREDENTIAL)
    if not f:
        raise KeyProblem("say which key: --evm-key WALLET/NAME (as in my-wallet/swap), or --keystore FILE")
    return f


def read(path: Path) -> dict:
    """The encrypted key file, checked to be one."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise KeyProblem(f"no key file {path}. {MAKE_ONE}") from None
    except (OSError, UnicodeDecodeError) as e:
        raise KeyProblem(f"the key file {path} can't be read ({type(e).__name__})") from None
    try:
        d = json.loads(text)
        ok = d["version"] == 3 and bool(d["crypto"]) and re.fullmatch(r"(0x)?[0-9a-fA-F]{40}", d["address"])
    except (ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        raise KeyProblem(f"{path} is not an encrypted EVM key as btcli writes it (keystore version 3, with its address). "
                         "This program takes no plain private key")
    return d


def address_of(path: Path) -> str:
    """The key's address, which the file says in the clear: no password needed."""
    from eth_utils import to_checksum_address
    return to_checksum_address("0x" + read(path)["address"].removeprefix("0x"))


def password(path: Path) -> str:
    f = _credential(PASSWORD_CREDENTIAL)
    env = os.environ.pop(PASSWORD_ENV, None)  # whatever is used: no child process gets it
    if f:
        return f.read_text().rstrip("\r\n")
    if env:
        return env
    if not sys.stdin.isatty():
        raise KeyProblem(f"no password for {path}: there is no terminal to ask on, no {PASSWORD_ENV}, and no systemd "
                         f"credential {PASSWORD_CREDENTIAL}")
    return getpass.getpass(f"Password of the EVM key {path}: ")


def no_dumps() -> None:
    """From now on this process leaves no core dump, and no other program of the same user can read its memory."""
    import resource
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform == "linux":
        import ctypes
        if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0):
            raise KeyProblem("this system doesn't let the program protect its memory: not unlocking the key")


def unlock(path: Path):
    """The account of the key at `path`, decrypted in memory."""
    from eth_account import Account
    d, address = read(path), address_of(path)
    no_dumps()
    secret = password(path)
    try:
        key = Account.from_key(Account.decrypt(d, secret))
    except Exception as e:  # only what kind of error: its text could quote the file
        if isinstance(e, ValueError) and str(e) == "MAC mismatch":  # eth-keyfile's: the two can't be told apart
            raise KeyProblem(f"wrong password for the EVM key {path}. If you are sure of the password, the file is damaged: "
                             "use your backup") from None
        raise KeyProblem(f"the key file {path} is damaged ({type(e).__name__}): use your backup") from None
    if key.address != address:
        raise KeyProblem(f"the key file {path} says it is {address}, but holds the key of {key.address}: not using it")
    return key
