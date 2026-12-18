"""miner.py as a miner runs it, against a small world on this machine: the check, the wait for the opening, and
the quotes."""

from __future__ import annotations

import json
import unittest

import support

import common
import miner
from world import HOTKEY, PASSWORD, World, sel

ROOT = support.ROOT
RUN = ("run", "--evm-key", "my-wallet/swap", "--spread-bps", "50")


def order(oid: str, kind: str = "pay_in", want: str | None = "tao", asset: str | None = None, chain: str = "base") -> dict:
    o = {"id": oid, "kind": kind, "status": "open", "chain": chain, "token": "USDC" if chain != "tron" else "USDT",
         "amount": 200 * 10**6, "netuid": 7, "customer_hash": "0x" + "33" * 32, "coldkey": "0x" + "22" * 32,
         "hotkey": "0x" + HOTKEY.hex()}
    who = "0x" + "12" * 20
    return {**o, "want": want, "buyer": who} if kind == "pay_in" else \
        {**o, "asset": asset, "tao": 4 * 10**9, "alpha": 400 * 10**9, "stake_hotkey": "0x" + HOTKEY.hex(), "payout": who, "seller": who}


class Run(unittest.TestCase):
    def test_waits_for_the_opening_then_quotes(self):
        w = World(deployed=False)
        self.addCleanup(w.close)
        w.gateway.status = 404
        p = w.start(*RUN, BT_WALLET_PASSWORD=PASSWORD)
        self.assertTrue(p.wait_for("waiting for the opening"), p.output())
        for text in ("Kokoah Swap isn't open yet", f"key: {w.key.address}", "miner UID 3 on subnet 39", "isn't open yet (HTTP 404)",
                     "your set-up is ready"):
            self.assertIn(text, p.output())
        self.assertEqual(w.gateway.quotes, [])
        w.gateway.status = 200
        kinds = {"a": ("pay_in", "tao"), "b": ("pay_in", "alpha"), "c": ("pay_in", "gamma"), "d": ("cash_out", None, "tao"),
                 "e": ("cash_out", None, "alpha"), "f": ("pay_in", "tao", None, "tron"), "g": ("cash_out", None, "tao", "tron")}
        w.gateway.orders = [order(oid, *k) for oid, k in kinds.items()]
        w.open()
        self.assertTrue(p.wait_for(lambda: len(w.gateway.quotes) == len(kinds)), p.output())
        for path, body in w.gateway.quotes:
            o = next(o for o in w.gateway.orders if path == f"/orders/{o['id']}/quote")
            self.assertEqual(common.signer(path, body), w.key.address.lower())
            self.assertEqual(body["uid"], 3)
            self.assertGreater(body.get("out") or body.get("amount_out"), 0)
            self.assertEqual("out" in body, o["kind"] == "pay_in")
        self.assertEqual([n.sent for n in w.nodes.values() if n.sent], [])  # a quote sends nothing
        p.stop()

    def test_without_a_uid_it_neither_quotes_nor_registers(self):
        w = World()
        self.addCleanup(w.close)
        w.nodes["bittensor"].returns = {**w.nodes["bittensor"].returns, **{
            sel("getColdkey(uint16,uint16)"): "0x" + "00" * 32}}
        w.gateway.orders = [order("a")]
        p = w.start(*RUN, BT_WALLET_PASSWORD=PASSWORD)
        self.assertTrue(p.wait_for("miner UID None on subnet 39"), p.output())
        self.assertFalse(p.wait_for(lambda: w.gateway.quotes, timeout=3))
        self.assertIsNone(p.p.poll())
        self.assertEqual(w.nodes["bittensor"].sent, [])

    def test_a_gateway_that_is_not_open_yet(self):
        w = World()
        self.addCleanup(w.close)
        w.gateway.status = 404
        p = w.start(*RUN, BT_WALLET_PASSWORD=PASSWORD)
        self.assertTrue(p.wait_for("the gateway isn't open yet (HTTP 404): it quotes as soon as it opens"), p.output())
        w.gateway.orders, w.gateway.status = [order("a")], 200
        self.assertTrue(p.wait_for(lambda: w.gateway.quotes), p.output())

    def test_a_second_copy_stops(self):
        w = World()
        self.addCleanup(w.close)
        p = w.start(*RUN, BT_WALLET_PASSWORD=PASSWORD)
        self.assertTrue(p.wait_for("miner UID 3"), p.output())
        r = w.call(*RUN, BT_WALLET_PASSWORD=PASSWORD)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is another swap miner running here?", r.stderr)
        self.assertIsNone(p.p.poll())


    def test_a_spread_out_of_reason_is_refused(self):
        w = World()
        self.addCleanup(w.close)
        for option, bps in (("--spread-bps", "-5000"), ("--spread-bps", "-201"), ("--spread-bps", "201"), ("--liquid-spread-bps", "5000")):
            r = w.call("run", "--evm-key", "my-wallet/swap", "--spread-bps", "50", f"{option}={bps}", BT_WALLET_PASSWORD=PASSWORD)
            self.assertEqual((r.returncode, f"not {bps}" in r.stderr), (2, True), r.stderr)
        self.assertEqual(w.nodes["bittensor"].posts, 0)

    def test_the_least_order_it_takes(self):
        w = World()
        self.addCleanup(w.close)
        for bad in ("-1", "1001", "nan"):
            r = w.call(*RUN, f"--min-order-usd={bad}", BT_WALLET_PASSWORD=PASSWORD)
            self.assertEqual((r.returncode, "--min-order-usd is in USD, from 0 to 1,000" in r.stderr), (2, True), r.stderr)
        w.gateway.orders = [order("small"), {**order("big"), "amount": 900 * 10**6}]
        p = w.start(*RUN, "--min-order-usd", "500", BT_WALLET_PASSWORD=PASSWORD)
        self.assertTrue(p.wait_for(lambda: w.gateway.quotes and "not quoting pay_in small: it is under 500 USD (--min-order-usd)" in p.output()), p.output())
        self.assertEqual([path for path, _ in w.gateway.quotes], ["/orders/big/quote"])


class Check(unittest.TestCase):
    def test_says_what_is_missing(self):
        w = World(deployed=False)
        self.addCleanup(w.close)
        w.gateway.status = 404
        args = ("check", "--evm-key", "my-wallet/swap")
        r = w.call(*args)  # no password
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("to do", r.stdout)
        self.assertIn("3 of 3 nodes answer" if len(w.cfg["bittensor"]["rpc_fallbacks"]) == 2 else "nodes answer", r.stdout)
        # TAO at 250 USD and 10 gwei there; next to nothing for the gas outside, and the network fees of Tron
        self.assertIn("ok     base: the smallest orders that carry their gas now, in USD: buys of Gamma 238, alpha 140, TAO 41; sales of alpha 29, TAO 16", r.stdout)
        self.assertIn("ok     tron: the smallest orders that carry their gas now, in USD: buys of Gamma 242, alpha 144, TAO 45; sales of alpha 44, TAO 31", r.stdout)
        self.assertEqual([n.sent for n in w.nodes.values() if n.sent], [])
        for n in w.nodes.values():
            n.wei = 0
        w.nodes["base"].broken = True
        r = w.call(*args)
        self.assertEqual(r.returncode, 1)
        for text in ("to do  bittensor: 0 TAO", "to do  base: 0 of 2 nodes answer", "to do  no outside chain has gas yet",
                     "note   ethereum: 0 ETH"):
            self.assertIn(text, r.stdout)
        w.gateway.status = 200
        self.assertIn("to do  Kokoah Swap is open, but this version has no contract addresses", w.call(*args).stdout)


class Nodes(unittest.TestCase):
    CFG = json.loads((ROOT / "config" / "mainnet.json").read_text())

    def test_only_the_nodes_can_be_changed(self):
        own = {"bittensor": {"rpc": "https://mine.example", "per_minute": 600},
               "base": {"rpc": "https://base.example", "rpc_fallbacks": ["https://b.example"], "log_chunk": 100,
                        "log_max": {"https://b.example": 50}, "no_logs": ["https://base.example"]}}
        cfg = miner.with_nodes(self.CFG, own)
        self.assertEqual((cfg["rpc_pacer"]["upstream"], cfg["rpc_pacer"]["per_minute"]), ("https://mine.example", 600))
        self.assertEqual(cfg["bittensor_rpc"], self.CFG["bittensor_rpc"])  # still through the pacer
        self.assertEqual(cfg["chains"]["base"]["rpc"], "https://base.example")
        self.assertEqual(cfg["chains"]["base"]["token_addresses"], self.CFG["chains"]["base"]["token_addresses"])
        for k, v in (("log_max", {"https://b.example": 50}), ("no_logs", ["https://base.example"])):  # beside the public ones'
            self.assertEqual(cfg["chains"]["base"][k], v | self.CFG["chains"]["base"][k] if k == "log_max" else self.CFG["chains"]["base"][k] + v)
        for bad in ({"deployment": {}}, {"limits": {"max_usd": 10**6}}, {"base": {"token_addresses": {}}}, {"base": {"chain_id": 1}},
                    {"base": {"rpc": "http://base.example"}}, {"base": {"rpc": 7}}, {"bittensor": {"agree": 1}}, {"base": []},
                    {"doge": {}}, {"base": {"rpc_fallbacks": "https://b.example"}}, {"base": {"rpc": ["https://b.example"]}},
                    {"base": {"rpc_fallbacks": []}}, {"base": {"log_chunk": "5000"}}, {"base": {"log_chunk": 0}}, {"base": {"log_max": {"https://b.example": 0}}},
                    {"base": {"log_max": ["https://b.example"]}}, {"base": {"log_max": {"b": 100}}}, {"base": {"no_logs": "https://b.example"}}, {"bittensor": {"per_minute": True}}):
            with self.assertRaises(miner.Problem, msg=bad):
                miner.with_nodes(self.CFG, bad)

    def test_a_nodes_key_is_named_by_its_file(self):
        own = {"rpc_keys": {"https://base.example/v2/{key}": {"file": "base-node.key"}}, "base": {"rpc": "https://base.example/v2/{key}"}}
        self.assertEqual(miner.with_nodes(self.CFG, own)["rpc_keys"], own["rpc_keys"])
        with self.assertRaises(miner.Problem):
            miner.with_nodes(self.CFG, {"rpc_keys": "base-node.key"})

    def test_the_config(self):
        c = self.CFG
        self.assertEqual((c["network"], c["identity"]["netuid"], c["bittensor_chain_id"]), ("mainnet", 39, 964))
        self.assertLessEqual(c["limits"]["max_usd"], 1_000)
        self.assertEqual(c["gateway"]["url"], "https://api.kokoah.com/swap/gateway")
        self.assertEqual(c["bittensor_rpc"], "http://" + c["rpc_pacer"]["listen"])


if __name__ == "__main__":
    unittest.main()
