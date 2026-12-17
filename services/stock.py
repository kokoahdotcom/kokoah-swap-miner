"""What a filler has promised, so that it never promises the same TAO, alpha or coin twice.

A quote that wins is paid later, from what the filler's one key holds: TAO, a subnet's alpha on a hotkey, coins on each
outside chain, and each chain's own coin for gas. So a quote sets aside what its fill would need (`promise`), and is made
only if what the key holds now covers it on top of everything promised before it. The gateway can't see this: it checks
each quote alone.

  - What an order needs is set aside while its quote is open and, if it wins, until our lock is in a block: then it has
    left the balance. Its gas stays set aside until the trade ends (the claim, the reveal and the delivery come after).
  - An order that went to another filler, or ended, frees its part at the next look at the gateway's list (`sweep`).
  - The file is saved before a quote is posted and read again at a start, with each quote's terms, so a restart neither
    forgets what is promised nor quotes an order twice.

Two quotes at once for the same stock: each counts everything promised before it, also what is not checked yet, so the
first gets it. At the worst a quote too few is made, never one too many."""

from __future__ import annotations

import collections
import threading
import time
from pathlib import Path

from common import load_json, save_json

# What a lock took still counts this long after it: a node a block behind, or a balance read at the start of a quote
# (filler.reads_of), shows it as before.
LOCKED_S = 60


class Stock:
    """`held(key)`: what the filler's key holds of `key` now ("bittensor TAO", "alpha NETUID HOTKEY", "CHAIN COIN"), in
    base units. A row: {"needs": {key: amount}, "gas": {key: amount}, "quote": the quote's terms, "t": when it went out,
    "took": when we saw its award, "locked": when our lock was made, or None}."""

    def __init__(self, path: Path, held):
        self.path, self.held, self.mu = path, held, threading.RLock()
        self.rows: dict[str, dict] = {}

    def load(self) -> None:
        """What was promised before a restart. A file that can't be read raises StateError: never taken as "nothing"."""
        with self.mu:
            self.rows = {k: v for k, v in load_json(self.path, {}).items() if v.get("quote")}

    def _save(self) -> None:
        save_json(self.path, {k: v for k, v in self.rows.items() if v.get("quote")})

    def promised(self, but: str | None = None) -> collections.Counter:
        """What is set aside in all, by key, leaving out the order `but`."""
        out, now = collections.Counter(), time.time()
        with self.mu:
            for oid, r in self.rows.items():
                if oid == but:
                    continue
                out.update(r["gas"])
                if r["locked"] is None or now - r["locked"] < LOCKED_S:
                    out.update(r["needs"])
        return out

    def free(self, key: str, but: str | None = None) -> int:
        """What is held of `key` and not promised (to another order than `but`)."""
        before = self.promised(but)[key]  # first: a lock made meanwhile then counts twice, never not at all
        return max(0, self.held(key) - before)

    def promise(self, oid: str, needs: dict[str, int], gas: dict[str, int]) -> str | None:
        """Sets aside what filling `oid` would take. None, or the key there is too little of (then nothing is set aside)."""
        want = collections.Counter({k: n for k, n in needs.items() if n})
        with self.mu:
            before = self.promised(but=oid)
            self.rows[oid] = {"needs": dict(want), "gas": dict(gas), "quote": None, "locked": None}
        want.update(gas)
        try:
            short = next((k for k, n in want.items() if self.held(k) < before[k] + n), None)
        except BaseException:
            self.drop(oid)
            raise
        if short:
            self.drop(oid)
        return short

    def keep(self, oid: str, quote: dict) -> bool:
        """The promise goes out with this quote: saved first. False if the order is gone already (sweep)."""
        with self.mu:
            if oid not in self.rows:
                return False
            self.rows[oid].update(quote=quote, t=time.time())
            self._save()
            return True

    def took(self, oid: str, within: float) -> bool:
        """Whether the award for our quote came within `within` seconds of it. Saved the first time, so that after a restart an
        order being filled is still ours, and one awarded only then is not."""
        with self.mu:
            r = self.rows.get(oid)
            if not r or not r["quote"]:
                return False
            if not r.get("took") and r["locked"] is None:
                if time.time() - r.get("t", 0) > within:
                    return False
                r["took"] = time.time()
                self._save()
            return True

    def lapse(self, within: float) -> None:
        """Frees what is set aside for quotes that no award took within `within` seconds."""
        with self.mu:
            for oid in [k for k, r in self.rows.items() if r["quote"] and not r.get("took") and r["locked"] is None
                        and time.time() - r.get("t", 0) > within]:
                self.drop(oid)

    def quote(self, oid: str) -> dict | None:
        """The terms we quoted for an order, while it may still be ours to fill."""
        with self.mu:
            return (self.rows.get(oid) or {}).get("quote")

    def set_aside(self, oid: str, key: str) -> int:
        """How much of `key` the quote for `oid` was made on."""
        with self.mu:
            return (self.rows.get(oid) or {"needs": {}})["needs"].get(key, 0)

    def locked(self, oid: str) -> None:
        """Our lock for the order is in a block: what it took is no longer in the balance."""
        with self.mu:
            if oid in self.rows and self.rows[oid]["locked"] is None:
                self.rows[oid]["locked"] = time.time()
                self._save()

    def drop(self, oid: str) -> None:
        with self.mu:
            if self.rows.pop(oid, {}).get("quote"):
                self._save()

    def sweep(self, live: dict[str, bool]) -> None:
        """`live`: the orders whose promise still stands by the gateway's list (open, or ours and not ended), each with
        whether our lock is made. Everything else is freed."""
        with self.mu:
            for oid in [k for k in self.rows if k not in live]:
                self.drop(oid)
            for oid, made in live.items():
                if made:
                    self.locked(oid)
