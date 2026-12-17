"""Tron addresses, with the standard library only (the web API's own checks and chain.py use them).

Inside the services a Tron address is the 20 bytes the TVM and Tron's JSON-RPC use, written 0x like an EVM
address, so lock ids, logs, the daily list and scoring work unchanged. A person or an agent sees the base58
form, T…: base58check of 0x41 and the 20 bytes (its checksum is the first 4 bytes of sha256 twice). Nile and
mainnet addresses look the same: the deployment's network decides which chain an address is on.
"""

from __future__ import annotations

import hashlib
import re

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
PREFIX = 0x41
T_RX = re.compile(r"T[1-9A-HJ-NP-Za-km-z]{33}")
HEX_RX = re.compile(r"0x[0-9a-fA-F]{40}")


def b58encode(b: bytes) -> str:
    n, s = int.from_bytes(b, "big"), ""
    while n:
        n, r = divmod(n, 58)
        s = B58[r] + s
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + s


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        if ch not in B58:
            raise ValueError(f"not base58: {s!r}")
        n = n * 58 + B58.index(ch)
    return b"\0" * (len(s) - len(s.lstrip("1"))) + n.to_bytes((n.bit_length() + 7) // 8, "big")


def _check(b: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()[:4]


def to_t(address: str | bytes) -> str:
    """The T… address of 20 bytes (0x hex, bare hex, or bytes)."""
    raw = address if isinstance(address, bytes) else bytes.fromhex(address[2:] if address[:2] in ("0x", "0X") else address)
    if len(raw) != 20:
        raise ValueError(f"not a 20-byte address: {address!r}")
    data = bytes([PREFIX]) + raw
    return b58encode(data + _check(data))


def to_hex(text: str) -> str:
    """The 0x address (lowercase) of a T… address with a good checksum and the 0x41 byte, or of the 41-prefixed hex
    Tron's HTTP API gives. ValueError for anything else, a 0x address included."""
    if not isinstance(text, str):
        raise ValueError("a Tron address is text")
    if re.fullmatch(r"41[0-9a-fA-F]{40}", text):
        return "0x" + text[2:].lower()
    raw = b""
    if T_RX.fullmatch(text):
        try:
            raw = b58decode(text)
        except ValueError:
            raw = b""
    if len(raw) != 25 or raw[0] != PREFIX or _check(raw[:21]) != raw[21:]:
        raise ValueError(f"not a Tron address (T… with a good checksum): {text[:48]!r}")
    return "0x" + raw[1:21].hex()


def is_t(text) -> bool:
    """Whether `text` is a T… address with a good checksum."""
    try:
        return isinstance(text, str) and text.startswith("T") and bool(to_hex(text))
    except ValueError:
        return False
