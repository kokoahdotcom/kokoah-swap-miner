"""miner.py trades: a day's settled swaps, as the daily list has them."""

from __future__ import annotations

import datetime
import json
import unittest

import support  # noqa: F401

import hashlock as H
import tronaddr
from world import ESCROW, PAYIN, Node, World, sel, word

import chain as C

DAY = "2026-12-19"
START = int(datetime.datetime(2026, 12, 19, tzinfo=datetime.timezone.utc).timestamp())
HOUR = 3_600
BLOCK_S = 60
EPOCH = START - 2 * 86_400  # block n is stamped EPOCH + n minutes


def block(ts: int) -> int:
    return (ts - EPOCH) // BLOCK_S


def topic(a: str) -> str:
    return "0x" + a[2:].lower().rjust(64, "0")


def h(n: int) -> str:
    return "0x" + word(n)


class Trades(unittest.TestCase):
    def setUp(self):
        self.w = w = World(head=block(START + 4 * 86_400))
        self.addCleanup(w.close)
        for n in w.nodes.values():
            n.epoch, n.block_s = EPOCH, BLOCK_S
        self.me, self.other, self.n = w.key.address.lower(), "0x" + "12" * 20, 0
        self.keys: dict[str, bytes] = {}  # a Bittensor lock's id -> the coldkey it pays
        locks = lambda data: "0x" + C.encode(list(H.BT_LOCK), self.bt_fields("0x" + data[-64:])).hex()  # noqa: E731
        w.nodes["bittensor"].returns[sel("locks(bytes32)")] = locks
        self.usdt(1.01, START + 4 * 86_400)

    def usdt(self, usd: float, at: int) -> None:
        """The USDT feed on Tron: its price, as of a time."""
        self.w.nodes["tron"].returns[sel("latestRoundData()")] = "0x" + C.encode(
            ["uint80", "int256", "uint256", "uint256", "uint80"], [1, int(usd * 10**8), at, at, 1]).hex()

    def bt_fields(self, lid: str) -> list:
        at = H.BT_LOCK_KEYS.index("coldkey")
        zero = {"address": "0x" + "00" * 20, "bytes32": bytes(32), "bool": False}
        return [self.keys[lid] if i == at else zero.get(t, 3 if H.BT_LOCK_KEYS[i] == "state" else 1) for i, t in enumerate(H.BT_LOCK)]

    def log(self, chain: str, ts: int, address: str, topics: list[str], data: str) -> str:
        self.n += 1
        tx = h(0xF000 + self.n)
        self.w.nodes[chain].logs.append({"address": address, "topics": topics, "data": "0x" + data, "transactionHash": tx,
                                         "blockNumber": hex(block(ts)), "logIndex": "0x0"})
        return tx

    def swap(self, hashlock: str, chain: str, ts: int, buy: bool = True, claim: int | None = 600, deliver: int | None = 700,
             me: str | None = None, pays: bytes | None = None) -> dict:
        """One trade, its outside lock at `ts`; claim and delivery so many seconds later (None: never)."""
        me, customer = me or self.me, self.other
        token = tronaddr.to_hex(self.w.cfg["chains"]["tron"]["usdt"]) if chain == "tron" else \
            self.w.cfg["chains"][chain]["token_addresses"]["USDC"]
        payer, payee = (customer, me) if buy else (me, customer)
        lid, bid = h(0xA000 + self.n), h(0xB000 + self.n)
        self.keys[bid] = pays or (b"\x77" * 32 if buy else C.mapped_account(me))
        row = {"id": hashlock, "filler": me, "chain": chain}
        row["lock_tx"] = self.log(chain, ts, ESCROW, [H.LOCKED_BASE, lid, topic(payer), topic(payee)],
                                  topic(token)[2:] + word(10**8) + word(ts + 9 * HOUR) + hashlock[2:])
        if claim is not None:
            row["claim_tx"] = self.log(chain, ts + claim, ESCROW, [H.CLAIMED, lid, topic(payee)], word(1) * 4)
        row["bittensor_lock_tx"] = self.log("bittensor", ts + (300 if buy else -900), PAYIN,
                                            [H.LOCKED_BT, bid, topic(me if buy else customer)], word(4) + word(0) + hashlock[2:] + word(5) * 2)
        if deliver is not None:
            row["bittensor_deliver_tx"] = self.log("bittensor", ts + deliver, PAYIN, [H.DELIVERED_BT, bid], word(5) + word(0))
        return row

    def rows(self, *args: str) -> list[dict]:
        r = self.w.call("trades", "--evm-key", "my-wallet/swap", "--day", DAY, *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_a_days_settled_swaps_and_no_others(self):
        want = [self.swap(h(1), "base", START + 5 * HOUR),
                self.swap(h(2), "base", START + 60, buy=False),  # its seller's Bittensor lock was made the day before
                self.swap(h(3), "ethereum", START + 24 * HOUR - 60, claim=HOUR, deliver=2 * HOUR - 60),  # settled the next day
                {**self.swap(h(4), "tron", START + 7 * HOUR), "network_fee": "3960396"},
                {**self.swap(h(5), "tron", START + 8 * HOUR, buy=False), "network_fee": "14851485"}]
        self.swap(h(6), "base", START - 60)  # the day before
        self.swap(h(7), "base", START + 24 * HOUR)  # the next day
        self.swap(h(8), "base", START + 2 * HOUR, claim=None, deliver=None)  # it went back
        self.swap(h(9), "base", START + 2 * HOUR, deliver=None)
        self.swap(h(10), "base", START + 2 * HOUR, me="0x" + "99" * 20)  # another miner's
        self.swap(h(11), "base", START + 23 * HOUR, deliver=3 * HOUR + 60)  # over two hours after the day
        self.swap(h(12), "base", START + 3 * HOUR, buy=False, pays=b"\x01" * 32)  # a lock that pays another account
        got = self.rows()
        self.assertCountEqual(got, want)
        self.assertEqual(list(got[0]), ["id", "filler", "chain", "lock_tx", "claim_tx", "bittensor_lock_tx", "bittensor_deliver_tx"])
        self.assertCountEqual(self.rows("--chain", "tron"), want[3:])
        self.usdt(1.25, START + 4 * 86_400)  # a price that is not used: 1 USD then
        self.assertCountEqual([r["network_fee"] for r in self.rows("--chain", "tron")], ["4000000", "15000000"])
        r = self.w.call("trades", "--address", self.w.key.address, "--day", DAY, "--chain", "base")  # no key at all
        self.assertCountEqual(json.loads(r.stdout), want[:2])

    def test_only_those_the_published_list_lacks(self):
        a, b = self.swap(h(1), "base", START + 5 * HOUR), self.swap(h(2), "base", START + 6 * HOUR)
        r = self.w.call("trades", "--evm-key", "my-wallet/swap", "--day", DAY, "--missing")
        self.assertIn("is not out yet", r.stderr)
        self.assertNotEqual(r.returncode, 0)
        self.w.gateway.days[DAY] = {"version": 1, "day": DAY, "trades": [a]}
        self.assertEqual(self.rows("--missing"), [b])

    def test_a_node_that_forgot_the_day_hides_nothing(self):
        a = self.swap(h(1), "base", START + 5 * HOUR)
        forgot = Node(8453, self.w.nodes["base"].head)
        self.addCleanup(forgot.close)
        forgot.epoch, forgot.block_s = EPOCH, BLOCK_S
        base = self.w.cfg["chains"]["base"]
        base.update(rpc=forgot.url, rpc_fallbacks=[self.w.nodes["base"].url])
        self.w.open()
        self.assertEqual(self.rows("--chain", "base"), [a])  # the main node says there were no logs
        self.assertTrue(forgot.log_from)
        forgot.no_logs = True
        self.assertEqual(self.rows("--chain", "base"), [a])
        self.w.nodes["base"].no_logs = True
        r = self.w.call("trades", "--evm-key", "my-wallet/swap", "--day", DAY, "--chain", "base")
        self.assertEqual((r.returncode, r.stdout, "no node gave the logs" in r.stderr), (1, "", True), r.stderr)

    def test_what_is_asked_wrong(self):
        for args, text in ((("--day", "19-12-2026"), "YYYY-MM-DD"), (("--day", DAY, "--chain", "doge"), "no chain doge")):
            r = self.w.call("trades", "--evm-key", "my-wallet/swap", *args)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(text, r.stderr)
            self.assertEqual(r.stdout, "")
        r = self.w.call("trades", "--address", "my-address", "--day", DAY)
        self.assertEqual((r.returncode, "not an EVM address" in r.stderr), (1, True), r.stderr)


if __name__ == "__main__":
    unittest.main()
