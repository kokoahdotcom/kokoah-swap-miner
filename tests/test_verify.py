"""contracts/verify.py: the same code but for its immutables, and nothing else."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import support
from fakenode import FakeNode

spec = importlib.util.spec_from_file_location("verify_contracts", support.ROOT / "contracts" / "verify.py")
V = importlib.util.module_from_spec(spec)
spec.loader.exec_module(V)

CODE = bytes(range(1, 101))  # a built contract, its one immutable (4 bytes, used twice) still zero
PLACES = {"7": [{"start": 10, "length": 4}, {"start": 50, "length": 4}]}


def built() -> bytes:
    b = bytearray(CODE)
    b[10:14] = b[50:54] = bytes(4)
    return bytes(b)


def deployed(value: bytes = b"\xaa\xbb\xcc\xdd", second: bytes | None = None) -> bytes:
    b = bytearray(built())
    b[10:14], b[50:54] = value, second or value
    return bytes(b)


class Verify(unittest.TestCase):
    def test_only_the_immutables_may_differ(self):
        self.assertEqual(V.compare(deployed(), built(), PLACES, {"7": "treasury"}), (True, {"treasury": "0xaabbccdd"}))
        for other in (deployed(second=b"\xaa\xbb\xcc\xde"), deployed() + b"\0", deployed()[:-1],
                      bytes([deployed()[0] ^ 1]) + deployed()[1:], b""):
            self.assertFalse(V.compare(other, built(), PLACES, {})[0])

    def test_every_contract_of_the_config(self):
        node, codes = FakeNode(1), {"0x" + "22" * 20: deployed(), "0x" + "44" * 20: deployed()}
        self.addCleanup(node.close)
        real = node.answer
        node.answer = lambda r: {"jsonrpc": "2.0", "id": r["id"], "result": "0x" + codes.get(r["params"][0], b"").hex()} \
            if r["method"] == "eth_getCode" else real(r)
        here = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("HashPayIn", "HashEscrow", "TronEscrow"):
            f = here / "out" / f"{name}.sol" / f"{name}.json"
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps({"deployedBytecode": {"object": "0x" + built().hex(), "immutableReferences": PLACES}}))
        self.enterContext(unittest.mock.patch.object(V, "HERE", here))
        cfg = {"rpc_pacer": {"upstream": node.url}, "bittensor": {}, "chains": {"base": {"rpc": node.url}, "tron": {"rpc": node.url, "kind": "tron"}},
               "deployment": {"hashpayin": "0x" + "22" * 20, "chains": {c: {"escrow": "0x" + "44" * 20} for c in ("base", "tron")}}}

        def said() -> tuple[int, str]:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                return V.main(cfg), out.getvalue()
        code, text = said()
        self.assertEqual((code, text.count("the same code; 7 0xaabbccdd")), (0, 3), text)
        codes["0x" + "44" * 20] = deployed()[::-1]
        code, text = said()
        self.assertEqual((code, text.count("DIFFERENT CODE")), (1, 2), text)
        del codes["0x" + "44" * 20]
        self.assertIn("no code there", said()[1])
        cfg["deployment"] = None
        self.assertEqual((said()[0], "no contract addresses yet" in said()[1]), (0, True))


if __name__ == "__main__":
    unittest.main()
