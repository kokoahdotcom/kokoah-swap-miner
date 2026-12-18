"""Keeper for hash-lock settlement. Anyone can run one: it needs gas on each chain and nothing else,
and it holds no one's funds. It calls only functions anyone may call, and each of them pays only
the parties the lock names, so a keeper can be slow or wrong but never steal.

  - The two secrets of a trade, made public on one chain, complete the locks under the same hash
    on the others: a reveal on Bittensor claims the matching outside-chain lock for its payee, and
    a claim on an outside chain reveals the matching Bittensor lock for its recipient. So once a
    filler has taken the customer's lock, the customer is paid even if the filler goes offline.
  - Delivers revealed Bittensor locks (the plain TAO or alpha after the fallback delay if Gamma
    cannot be minted).
  - Refunds locks past their deadline, to whoever made them (a party's own keeper: only those it made).
  - Pays what an escrow lock still owes (a token refused its payee or payer, then took it again).
  - Settles a dissolved subnet on Bittensor, so its alpha locks pay out the TAO the chain paid for
    their alpha, and records the subnets' moving prices about once an hour while Bittensor locks
    are open (`refresh`), so subnets dissolved together share that TAO by what their alpha was worth.
    If the chain paid nothing for a gone subnet's locks, `settle` waits for TAO that is not coming:
    after ten minutes the keeper sends HashPayIn 0.001 TAO and settles, so those locks pay out what
    little there is. A gift that settles nothing doubles the wait for the next; after three in a row
    the keeper stops and logs an ALERT.

Which locks it keeps. Anyone may lock anything in the escrows, dust too, and every lock a keeper keeps
costs it reads, and its refund the keeper's gas. So it keeps only the locks of trades:
  - A party's own keeper (`only`): every lock it made, and the locks that pay it that pass the fallback rule.
    Every filler runs one inside its own process, so its trades finish without anyone else's keeper.
  The fallback rule: a listed coin (the deployment's tokens; TAO or alpha on Bittensor), worth at least
  half the least order, with a deadline no further off than the longest lock a trade asks for.

How it works through them: by urgency, each chain in its own thread. The locks under a hash whose secrets
are public are read every round, in one batch, and acted on soonest deadline first; the others are read
once a minute (READ_S; a lock kept by the fallback rule every FALLBACK_READ_S) and again at their deadline.
A transaction is sent with a cap on its gas (on Tron its energy and fee_limit) and not waited for: the next
reads see what it did, and one with no receipt after RETRY_S is sent again in its place for a higher price.

The keeper reads the contracts' logs in short block ranges (public RPCs refuse long ones) from their
deployment: to the newest block, for speed, and again once those blocks are final, so a log the first read
missed (a block that was reorged away, an endpoint that answered from behind) is read all the same; Tron only
to its final block. A lock found claimed or revealed while its secrets are not known has them read from its
own Claimed or Revealed log, for the other locks under its hash. Public secrets are kept until every lock
under their hash is finished (and at least SECRET_KEEP_S). It saves how far it has read, with the locks still
open, so a restart picks up where it stopped.

A call can pass its dry run, be mined and fail, and it is paid for all the same: the code of whoever it pays (a contract, or
an account with code of its own) can do that on purpose, every time. So after each such failure the keeper waits longer
before that call's next try, the third is alerted on, and where the call pays an address with code it was the last: what is
left is its owner's, or a person's, to send. An empty transaction sent in a call's place counts as one too. A try that was never
mined (a node's error, a dry run that fails) costs nothing and is made again at the next round.

Alerts (alert.py: logged, and posted to KOKOAH_SWAP_ALERT_URL when set), each at most once an hour: its gas
on a chain under `low_balance`; a round slower than `slow_round_s`; a chain's logs unread for five minutes; a lock under public secrets still open
with less than `alert_left_s` to its deadline, or for over half an hour; a call that was mined and failed three times; a
transaction not sent for its gas cap.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import nullcontext

import hashlock as H
import prices
from alert import alert
from common import STATE_DIR, b32, http, hx, log
from eth_abi import decode
from eth_utils import to_checksum_address

from chain import GAS_MARGIN, AtCap, GasCapped, Replaced

STATE_VERSION = 3  # adds the final-block read, the gateway's lock list, sends in flight and when to read each lock
SECRET_KEEP_S = 86_400  # a public secret is kept at least this long, and while a lock under its hash is open
REFRESH_S = 3_600  # HashPayIn's recorded subnet prices are refreshed this often while locks are open
# ... while a refresh takes at most so much gas. It grows with the subnets that have alpha locks, and anyone can make those (0.01
# TAO each, which comes back), so a dearer one is sent less often: never more than this for each hour.
REFRESH_GAS = 250_000
TRANSFER = "0x0000000000000000000000000000000000000800"  # TAO from an EVM key to any Bittensor account
# What a keeper sends HashPayIn for a pot the chain paid nothing for: 0.001 TAO, so each lock's share
# clears the chain's 500-rao minimum balance unless the lock holds under a 2,000th of its pot.
GIFT_RAO = 1_000_000
GIFT_WAIT_S = 600  # after `settle` has said NoTao this long
GIFT_EVERY_S = 3_600  # then the wait after a gift that settled nothing, doubled after each one
GIFT_MAX = 3  # gifts in a row that settle nothing: then the keeper stops sending them and alerts

SYNC_S = 5.0  # the gateway's lock list is read this often
GATEWAY_KEEPS_S = 3_600  # the gateway keeps a finished order this long (gateway.ARCHIVE_S), then archives it
SYNC_GAP_S = GATEWAY_KEEPS_S - 600  # lists read further apart than this may have missed an order
WAIT_MAX_S = 120  # a lock in the logs with no list read since it was seen: the fallback rule decides then
KEEP_S = 2 * 86_400  # a listed lock not seen yet, and a finished or ignored one, is remembered this long
READ_S = 60  # an open lock of a trade, with no public secrets yet, is read this often
FALLBACK_READ_S = 900  # ... and one kept by the fallback rule
SENT_READ_S = 15  # a lock is read again this soon after a transaction for it
RETRY_S = 90  # a transaction with no receipt after this is sent again in its place, for a higher price
BUMP = 1.25  # each time for this much more
MAX_BUMP = 4.0  # but never over this many times the chain's price now: then it waits (a halted chain's price stays)
CLOCK_SLACK_S = 600  # a deadline this much past the longest a trade asks for is still a trade's (clocks)
BATCH = 100  # locks read in one batch request
SMALL_SCAN = 1_000  # blocks of logs read at a time while no node gives more
SAVE_S = 10  # the state is saved at most this often while running
WATCH_S = 300  # balances and round times are checked this often
ALERT_EVERY_S = 3_600  # one alert of a kind (a chain, a lock) at most this often
FAILING_ALERT_S = 300  # the gateway's list, a chain's logs or its locks under public secrets unread so long: alerted
SECRETS_ALERT_AFTER_S = 120  # a lock under public secrets is alerted on only this long after the keeper's own turn
# A rescue's time: a call sent again every RETRY_S until its price is at the cap (1.25 to 4 times: seven more times),
# which also covers a few slow blocks.
RESCUE_S = 8 * RETRY_S
FAST_S = 1.0
# After a call was mined and failed: the wait for its next try, doubled each time up to the most. A claim or a reveal of a lock
# that pays no code is tried again before its deadline all the same.
FAIL_WAIT_S, FAIL_WAIT_MAX_S = 60, 3_600
FAILS = 3  # alerted on from then, and where the call pays an address with code, not tried again
CODE_FAILS_A_DAY = 12  # with so many failed calls that pay code on one chain within a day, none that failed is tried again there
OVER_S = 3_600  # a lock someone else made, so long past its deadline, is no longer a party's keeper's
STUCK_S = 1_800  # a lock under public secrets still open this long after the keeper's own turn: alerted on

# The caps stop a transaction gone wrong, never one a trade needs: a call over its cap is not sent, and nobody is
# rescued by it.
DEFAULTS = {
    "head_start_s": 120,  # how long the party that should act has before this keeper does (0: none)
    # a keeper transaction on an outside EVM chain. A claim takes up to about 134,000 with the real coins; under Ethereum's
    # Glamsterdam upgrade (EIP-8037, new storage costs far more: Sepolia since October 2026) 309,000, and 461,000 when it
    # pays the chain's own coin to an address that never held any. The same caps hold before it and on the other chains,
    # which may take the same prices: there a million gas costs a few cents
    "max_gas": 1_000_000,
    # ... and one that pays the chain's own coin to an address with code: that code is its owner's, and could burn all it
    # is given. Such a claim takes 275,000 under the new prices, so this leaves the code 109,000 (payout_room)
    "max_gas_to_code": 500_000,
    # both, on these chains instead: Arbitrum's gas counts the L1 data too (a few hundred now), which grows with L1's
    # price: room for one a thousand times today's, whatever the rules
    "max_gas_by_chain": {"arbitrum": 1_500_000},
    # on Bittensor: a delivery that mints Gamma takes about 1,060,000 (1,100,000 as estimated), one that moves alpha
    # 118,000, TAO 53,000
    "bittensor_max_gas": 3_000_000,
    # ... and for HashPayIn's settle() and refresh(), whose gas grows with its pots (one per subnet with alpha locks):
    # up to about 35,000 each, so room for a hundred
    "bittensor_pots_max_gas": 5_000_000,
    # on Tron, with no margin: a claim that pays an address with no USDT, 130,285 for the transfer and the escrow's work
    "tron_max_energy": 300_000,
    "tron_fee_cap_trx": 100,  # ... and the most its fee_limit may be (room for the energy price to rise)
    # how long after a round on a chain the next one starts. While a lock under public secrets is near its deadline there
    # (_close_s), never more than FAST_S
    "round_s": 1.0,
    "bittensor_round_s": 3.0,  # ... and at least this on Bittensor: a pacer every service shares, a block every 12 s
    "slow_round_s": 300,
    "alert_left_s": 3_600,
    "low_balance": {},  # chain -> the coin (TAO, ETH, BNB, TRX) under which its balance is alerted on
}


# A claim's own gas, at the most, without what the code of the payee's address does with the coin.
CLAIM_GAS = 275_000


def caps(settings: dict, chain: str, sig: str | None = None, to_code: bool = False) -> dict:
    """The most gas (on Tron energy and fee) a call completing a trade for others may take: send()'s limits. `to_code`:
    it pays the chain's own coin to an address with code (hashlock.runs_code)."""
    if chain == "bittensor":
        pots = sig in ("settle()", "refresh()")
        return {"max_gas": settings["bittensor_pots_max_gas" if pots else "bittensor_max_gas"]}
    if H.is_tron(chain):
        return {"max_gas": settings["tron_max_energy"], "cap_trx": settings["tron_fee_cap_trx"]}
    most = settings["max_gas"]
    return {"max_gas": (settings.get("max_gas_by_chain") or {}).get(
        chain, min(most, settings["max_gas_to_code"]) if to_code else most)}


def payout_room(settings: dict, chain: str) -> int:
    """The gas the code of a claim's payout address may take to receive the chain's own coin, for the claim to stay in its
    cap."""
    return int(caps(settings, chain, to_code=True)["max_gas"] / GAS_MARGIN) - CLAIM_GAS


def _types(sig: str) -> list[str]:
    inner = sig[sig.index("(") + 1:-1]
    return inner.split(",") if inner else []


def _chunks(xs: list, n: int):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


class Keeper:
    def __init__(self, name: str, key, dep: dict, only: set[str] | None = None,
                 send_locks: dict[str, threading.Lock] | None = None, gateway: str | None = None,
                 settings: dict | None = None):
        self.name, self.key, self.dep = name, key, dep
        self.only = {x.lower() for x in only} if only else None  # EVM addresses and Bittensor coldkeys (hex)
        self.send_locks = send_locks or {}
        self.gateway = gateway  # the URL of the gateway's lock list (GET /locks), or None
        self.s = {**DEFAULTS, **(settings or {})}
        self.head_start = 0 if self.only is not None else self.s["head_start_s"]  # a party's own keeper is the party
        self.chains = ["bittensor", *dep["chains"]]
        self.state_file = STATE_DIR / f"{name}-state.json"
        self.next_block = {c: H.start_block(dep, c) for c in self.chains}  # read to the newest block from here
        self.final_next = dict(self.next_block)  # ... and to the final block from here
        self.locks: dict[str, str] = {}  # "chain lock-id" -> hashlock, while open
        self.info: dict[str, dict] = {}  # "chain lock-id" -> src (gateway, own, fallback), block, deadline, next read
        # hashlock -> [filler's, customer's, first seen, when made public], once public; the last is [chain, block]
        # until that block's time is read (_date), or None
        self.secrets: dict[str, list] = {}
        self.expect: dict[str, list] = {}  # "chain lock-id" -> [hashlock, listed at]: a gateway order's, not seen yet
        self.waiting: dict[str, dict] = {}  # "chain lock-id" -> its log's facts: seen, on no list read yet
        self.ignored: dict[str, dict] = {}  # "chain lock-id" -> its log's facts: no trade's (taken if listed later)
        self.done: dict[str, float] = {}  # "chain lock-id" -> when it was finished
        self.pending: dict[str, dict] = {}  # "chain call lock-id" -> a transaction sent, with no receipt yet
        self.failed: dict[str, dict] = {}  # "chain call lock-id" -> {"n": times mined and failed, "next": try, "stop"}
        self.code_fails: dict[str, list[float]] = {}  # chain -> when calls that pay an address with code failed there
        self.cover_from: float | None = None  # since when the lock list was read with no gap that could miss an order
        self.synced_at = 0.0  # when the last good read of the list started
        self.refreshed, self.refresh_every = 0.0, float(REFRESH_S)
        self.no_tao_since: float | None = None  # when `settle` first said NoTao, while it does
        self.gifted = 0.0
        self.gifts = 0  # gifts sent since `settle` last worked
        self.mu = threading.RLock()
        self.learned = 0  # secrets learned: a round that learns some reads the other chains' hot locks again
        self.wake = {c: threading.Event() for c in self.chains}
        self.rounds: dict[str, list] = {}  # chain -> [start, end] of its last round
        self._said: dict[str, float] = {}
        self._failing: dict[str, float] = {}  # "sync", "logs CHAIN" or "hot CHAIN" (its hot locks) unread -> since
        self._cache: dict = {}
        self._tl = threading.local()
        self._saved = 0.0
        self._load()

    # ---------- saved progress ----------

    def _contracts(self) -> dict:
        return {c: H.contract(self.dep, c).lower() for c in self.chains}

    def _load(self) -> None:
        try:
            s = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        if s.get("version") not in (2, STATE_VERSION) or s.get("contracts") != self._contracts() \
                or s.get("only") != sorted(self.only or []):
            return  # another deployment, or another party's view
        self.next_block.update(s["next_block"])
        self.final_next.update(s.get("final_next") or s["next_block"])
        self.locks, self.secrets = s["locks"], s["secrets"]
        if s["version"] == STATE_VERSION:
            self.info, self.expect, self.waiting = s["info"], s["expect"], s["waiting"]
            self.ignored, self.done, self.pending = s["ignored"], s["done"], s["pending"]
            self.cover_from, self.synced_at = s["cover_from"], s["synced_at"]
            self.failed, self.code_fails = s.get("failed") or {}, s.get("code_fails") or {}

    def _save(self) -> None:
        with self.mu:
            text = json.dumps({"version": STATE_VERSION, "contracts": self._contracts(),
                               "only": sorted(self.only or []), "next_block": self.next_block,
                               "final_next": self.final_next, "locks": self.locks, "info": self.info,
                               "secrets": self.secrets, "expect": self.expect, "waiting": self.waiting,
                               "ignored": self.ignored, "done": self.done, "pending": self.pending,
                               "cover_from": self.cover_from, "synced_at": self.synced_at,
                               "failed": self.failed, "code_fails": self.code_fails})
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.replace(self.state_file)
        self._saved = time.time()

    def _say(self, key: str, msg: str, every: float = 60) -> None:
        """Logs `msg`, at most once in `every` seconds for `key` (a node that is down fails every round)."""
        now = time.time()
        if now - self._said.get(key, 0) >= every:
            self._said[key] = now
            log(self.name, msg)

    def _alert(self, key: str, msg: str) -> None:
        now = time.time()
        if now - self._said.get("alert " + key, 0) >= ALERT_EVERY_S:
            self._said["alert " + key] = now
            alert(self.name, msg)

    # ---------- the gateway's lock list ----------

    def sync(self) -> None:
        """Reads the gateway's lock list: each lock of its orders (live, and finished in the last hour), by
        chain and id. A lock already seen in the logs is taken; one not seen yet is expected."""
        if not self.gateway:
            return
        t0 = time.time()
        st, r = http("GET", self.gateway, timeout=10)
        if st != 200 or not isinstance(r.get("locks"), list):
            raise RuntimeError(f"the gateway's lock list answered {st}")
        with self.mu:
            if self.cover_from is None or t0 - self.synced_at > SYNC_GAP_S:
                self.cover_from = t0  # a gap: an order may have come and gone unseen before now
            self.synced_at = t0
            for x in r["locks"]:
                k, h = f"{x['chain']} {x['id'].lower()}", x["hashlock"].lower()
                if k in self.locks:
                    inf = self.info.setdefault(k, {})
                    if inf.get("src") == "fallback":
                        inf.update(src="gateway", next=0)
                    continue
                if k in self.done:
                    continue
                f = self.waiting.pop(k, None) or self.ignored.pop(k, None)
                if f:
                    self._track(k, f, "gateway")
                elif k not in self.expect:
                    self.expect[k] = [h, t0]
        self._decide()

    def sync_or_alert(self) -> None:
        """sync(), logging a failure, and alerting once it has failed for FAILING_ALERT_S."""
        try:
            self.sync()
            self._failing.pop("sync", None)
        except Exception as e:
            self._say("sync", f"reading the gateway's lock list failed ({e!r}): again in {SYNC_S:.0f} s")
            since = self._failing.setdefault("sync", time.time())
            if time.time() - since > FAILING_ALERT_S:
                self._alert("sync", f"the gateway's lock list has failed for {time.time() - since:.0f} s ({e!r}): "
                                    f"new locks are decided by the fallback rule after {WAIT_MAX_S} s")

    def _lead_s(self) -> int:
        """The longest from an order's award to one of its locks being made: a counter lock is made at the
        latest against a customer's lock at its furthest, which is made within the lock window."""
        lead = max(H._plan({"kind": k, "chain": c}, H._config_timing)["max_customer_left"]
                   for c in self.dep["chains"] for k in ("pay_in", "cash_out")) if self.dep["chains"] else 0
        return lead + int(H.CONFIG.get("gateway", {}).get("lock_window_s", 0)) + 2 * H.TIMING["step_s"]

    def _knowable(self, chain: str, f: dict) -> bool:
        """Whether a lock no list named could only be a lock of an order the lists would have named: any order
        of a lock like it was awarded after the lists' coverage began (its deadline is no further than the
        longest lock from when it was made, made at most _lead_s after the award), and was read after it."""
        return self.cover_from is not None and self.synced_at > f["seen"] and \
            f["deadline"] - H.longest_lock_s(chain) - self._lead_s() >= self.cover_from

    def _decide(self) -> None:
        """Locks seen in the logs and on no list: ignored once a list read after them could not have missed
        their order; the fallback rule decides when it could have, or when no list was read for WAIT_MAX_S."""
        now = time.time()
        with self.mu:
            ready = [(k, f) for k, f in self.waiting.items()
                     if self.synced_at > f["seen"] or now - f["seen"] > WAIT_MAX_S]
        for k, f in ready:
            chain = k.split()[0]
            try:
                keep = not self._knowable(chain, f) and self._allowed(chain, f)
            except Exception as e:
                self._say(f"decide {chain}", f"deciding on a lock on {chain} failed ({e!r}): again next round")
                continue
            with self.mu:
                if self.waiting.pop(k, None) is None:
                    continue
                if keep:
                    self._track(k, f, "fallback")
                else:
                    self.ignored[k] = f

    # ---------- reading the chains ----------

    def scan(self, chain: str) -> None:
        """Reads the contract's logs from where it stopped: to the newest block, then again to the final block
        (a log the first read missed is read then). On Tron to the final (solidified) block only: its
        load-balanced endpoints may answer eth_getLogs from a backend behind the one that gave the head."""
        if chain != "bittensor" and H.is_tron(chain):
            self._scan(chain, self.next_block, H.final_block(chain))
            return
        self._scan(chain, self.next_block, H.evm(chain).block_number())
        self._scan(chain, self.final_next, H.final_block(chain))

    def _scan(self, chain: str, cursor: dict, top: int) -> None:
        c = H.contract(self.dep, chain)
        n = H._chain_config(chain).get("log_chunk", H.LOG_CHUNK)
        while cursor[chain] <= top:
            lo = cursor[chain]
            hi = min(top, lo + n - 1)
            try:
                got = H._get_logs(chain, c, [], lo, hi)
            except (RuntimeError, OSError, ValueError):
                if hi - lo < SMALL_SCAN:
                    raise
                n = SMALL_SCAN  # the nodes that take long ranges may be out: as much as a small one gives (H.LOG_PIECES)
                continue
            for lg in got:
                self._read(chain, lg)
            cursor[chain] = hi + 1

    def _read(self, chain: str, lg: dict) -> None:
        t0, data = lg["topics"][0], bytes.fromhex(lg["data"][2:])
        if t0 == H.REVEALED or t0 == H.CLAIMED:
            sf, sc = decode(["bytes32", "bytes32"] if t0 == H.REVEALED else ["uint128", "uint128", "bytes32", "bytes32"],
                            data)[-2:]
            self._add_secrets("0x" + H.secrets_open(sf, sc).hex(), sf, sc, [chain, int(lg["blockNumber"], 16)])
            return
        if t0 != (H.LOCKED_BT if chain == "bittensor" else H.LOCKED_BASE):
            return
        k = f"{chain} {lg['topics'][1].lower()}"
        with self.mu:
            if k in self.locks or k in self.done or k in self.waiting or k in self.ignored:
                return
        party = lambda t: "0x" + t[-40:].lower()  # noqa: E731
        f = {"block": int(lg["blockNumber"], 16), "seen": time.time(), "makers": [party(lg["topics"][2])]}
        if chain == "bittensor":
            kind, netuid, h, amount, deadline = decode(["uint8", "uint16", "bytes32", "uint64", "uint64"], data)
            f.update(kind=H.KINDS.get(kind), netuid=netuid, amount=amount, payees=[])
        else:
            token, amount, deadline, h = decode(["address", "uint128", "uint64", "bytes32"], data)
            f.update(token=token.lower(), amount=amount, payees=[party(lg["topics"][3])])
        f.update(h="0x" + h.hex(), deadline=deadline)
        self._consider(chain, k, f)

    def _consider(self, chain: str, k: str, f: dict) -> None:
        """A lock first seen in the logs: kept, ignored, or left for the next list read."""
        if self.only is not None:
            if set(f["makers"]) & self.only:
                self._track(k, f, "own")
                return
            mine = bool(set(f["payees"]) & self.only)
            if (mine or chain == "bittensor") and self._allowed(chain, f):
                if chain == "bittensor":  # the coldkey it pays is not in the log
                    mine = "0x" + H.bt_lock(self.dep, b32(k.split()[1]))["coldkey"].hex() in self.only
                if mine:
                    self._track(k, f, "own")
                    return
            with self.mu:
                self.ignored[k] = f
            return
        if self.gateway:
            with self.mu:
                if k in self.expect:
                    self.expect.pop(k)
                    self._track(k, f, "gateway")
                else:
                    self.waiting[k] = f
            return
        if self._allowed(chain, f):
            self._track(k, f, "fallback")
        else:
            with self.mu:
                self.ignored[k] = f

    def _track(self, k: str, f: dict, src: str) -> None:
        with self.mu:
            self.locks[k] = f["h"]
            self.info[k] = {"src": src, "block": f.get("block"), "deadline": f.get("deadline", 0), "next": 0}
            self.expect.pop(k, None)

    def _floor_usd6(self) -> int:
        """Half the least order on any chain, in millionths of a dollar: a lock worth less is no trade."""
        default = H.CONFIG.get("gateway", {}).get("min_usd", 1)
        return int(min(v for c in (self.dep["chains"] or [""]) for by in H.min_usds(c, default).values() for v in by.values()) * 10**6) // 2

    def _allowed(self, chain: str, f: dict) -> bool:
        """The fallback rule: a listed coin, worth at least half the least order, with a deadline no further
        off than the longest lock a trade asks for. A price that can't be read now lets the lock through."""
        if f["deadline"] > self._chain_now(chain) + H.longest_lock_s(chain) + CLOCK_SLACK_S:
            return False
        try:
            if chain == "bittensor":
                rao = f["amount"]
                if f["kind"] not in ("tao", "tao_to_gamma"):  # alpha: TAO per alpha times 1e18
                    rao = rao * self._alpha_price(f["netuid"]) // 10**18
                usd = rao * prices.tao_usd() // 10**12  # rao times USD per TAO (1e9) -> millionths of a dollar
            else:
                tokens = {a.lower(): s for s, a in self.dep["chains"][chain]["tokens"].items()}
                sym = tokens.get(f["token"])
                if sym is None:
                    return False
                dec = H.decimals(chain, sym)
                usd = f["amount"] * 10**6 // 10**dec if sym in prices.STABLES else H.usd6(sym, f["amount"], chain)
        except Exception:  # noqa: BLE001 (a price that can't be read keeps the lock: dust costs reads, a lost trade more)
            return True
        return usd >= self._floor_usd6()

    def _chain_now(self, chain: str) -> int:
        """The chain's time, read at most every 5 s (the fallback rule asks it for each new lock)."""
        t, v = self._cache.get(("now", chain), (0, 0))
        if time.time() - t > 5:
            v = H.chain_now(chain)
            self._cache[("now", chain)] = (time.time(), v)
        return v

    def _alpha_price(self, netuid: int) -> int:
        """TAO per alpha of `netuid`, times 1e18, read at most every minute."""
        t, v = self._cache.get(("alpha", netuid), (0, 0))
        if time.time() - t > 60:
            v = H.BT.call(H.ALPHA, "getAlphaPrice(uint16)", (netuid,), ("uint256",)) or 0
            self._cache[("alpha", netuid)] = (time.time(), v)
        return v

    def _add_secrets(self, h: str, sf: bytes, sc: bytes, at: list | int | None = None) -> None:
        with self.mu:
            if h in self.secrets:
                return
            self.secrets[h] = ["0x" + sf.hex(), "0x" + sc.hex(), time.time(), at]
            hot = any(v == h for v in self.locks.values())
            self.learned += 1
        if hot:
            for e in self.wake.values():
                e.set()

    def _date(self, chain: str) -> None:
        """Reads when the secrets that `chain`'s logs showed were made public (their block's time), for the locks they
        can complete; by `chain`'s own round, so that a chain that can't be read holds up no other's."""
        if not self.head_start:
            return
        with self.mu:
            live = set(self.locks.values())
            want = {h: v[3][1] for h, v in self.secrets.items() if h in live and len(v) > 3
                    and isinstance(v[3], list) and v[3][0] == chain}
        for h, n in want.items():
            t = H.block_time(chain, n)
            with self.mu:
                if h in self.secrets:
                    self.secrets[h][3] = t

    def _public_since(self, h: str) -> float:
        """When the secrets were made public, or, until that is known, when this keeper first saw them."""
        v = self.secrets[h]
        at = v[3] if len(v) > 3 else None
        return min(v[2], at) if isinstance(at, (int, float)) and at else v[2]

    def _close_s(self, chain: str) -> float:
        """How near its deadline a lock on `chain` is completed with no wait: the time a rescue needs after a wait, or
        half the chain's margin (a filler's lock has at least the whole margin left when its secrets can last come out:
        what is gone of it went to a halt or an outage, and the rest may be needed for another)."""
        return max(H._config_timing(chain)["margin_s"] / 2, self.head_start + RESCUE_S)

    def _theirs(self, chain: str, since: float, left: float | None = None) -> bool:
        """Whether a call that could be made since `since` is still left to the party that should make it. `left`: the
        time to the lock's deadline, where the call has one."""
        return time.time() < since + self.head_start and (left is None or left > self._close_s(chain))

    def _learn(self, chain: str, lid: str, h: str, at: int | None = None) -> bool:
        """A lock found claimed (or revealed) while its secrets are not known: reads them from its own Claimed
        (or Revealed) log, if another lock under its hash still needs them. `at`: when that was, as the lock says.
        True once nothing more is needed."""
        k = f"{chain} {lid}"
        with self.mu:
            if h in self.secrets:
                return True
            if not any(v == h and o != k for o, v in self.locks.items()) and \
                    not any(f["h"] == h for f in self.waiting.values()) and \
                    not any(e[0] == h for e in self.expect.values()):  # listed, not seen in the logs yet
                return True
            blk = (self.info.get(k) or {}).get("block")
        got = (H.revealed_secrets(self.dep, b32(lid), blk, since=at) if chain == "bittensor"
               else H.claimed_secrets(self.dep, b32(lid), chain, blk, since=at))
        if not got:
            self._say(f"learn {k}", f"{lid[:10]} on {chain} is settled but its secrets' log is not found yet: "
                                    "read again next round")
            return False
        log(self.name, f"{lid[:10]} on {chain} was settled with the secrets: read from its own log, for the "
                       "other locks under its hash")
        self._add_secrets(h, b32(got[0]), b32(got[1]), at)
        return True

    # ---------- acting ----------

    def _caps(self, chain: str, sig: str | None = None, to_code: bool = False) -> dict:
        return caps(self.s, chain, sig, to_code)

    def send(self, chain: str, sig: str, args: tuple, what: str, pays: tuple[str, str] | None = None) -> bool:
        """Sends the call if it would succeed now, without waiting for its block: True if it was sent, or one
        like it is on its way (the next reads see what it did), or if it was mined and failed and it is not time for the next
        try; False if it would fail now. `pays`: the coin and the address an escrow's call pays, which says its cap."""
        k = f"{chain} {sig.split('(')[0]} {hx(args[0]) if args and isinstance(args[0], bytes) else '-'}"
        with self.mu:
            f = self.failed.get(k)
            if k in self.pending or f and (f["stop"] or time.time() < f["next"]):
                return True
        ev, c = H.evm(chain), H.contract(self.dep, chain)
        with self.send_locks.get(chain) or nullcontext():
            if H.call_error(ev, c, self.key.address, sig, args):
                return False
            to_code = bool(pays) and H.runs_code(chain, *pays)
            if to_code and f and self._code_tries(chain) >= CODE_FAILS_A_DAY:  # a first try always goes: it may be an honest payee's
                self._alert(f"code {chain}", f"{what} on {chain} not tried again: {CODE_FAILS_A_DAY} calls that pay an address with code "
                                             "were mined and failed there within a day, each paid for by this keeper. "
                                             f"{self._by_hand(chain, sig, args)}")
                return True
            try:
                r = ev.tx(self.key, c, sig, args, wait=False, **self._caps(chain, sig, to_code))
            except GasCapped as e:
                self._alert(f"cap {chain}", f"{what} on {chain} not sent: {e}")
                return False
            except RuntimeError as e:
                if H.done_by_another(e):
                    return False
                raise
        with self.mu:
            self.pending[k] = {"sig": sig, "call": sig, "pays": pays and pays[1], "args": [hx(a) if isinstance(a, bytes) else a for a in args],
                               "what": what, "t": time.time(), "txs": [r["transactionHash"]], "nonce": r.get("nonce"),
                               "gas_price": r.get("gas_price"), "expiration": r.get("expiration"), "bumps": 0,
                               "to_code": to_code}
        self._tl.sent = True
        log(self.name, f"{what} on {chain}: sent {r['transactionHash']}")
        return True

    def _args(self, p: dict) -> tuple:
        return tuple(b32(a) if t == "bytes32" else a for a, t in zip(p["args"], _types(p["sig"])))

    def _follow(self, chain: str) -> None:
        """The transactions sent on `chain` with no receipt yet: logged once mined; sent again in their place
        for a higher price after RETRY_S (on Tron, once lapsed: sent anew by the next read)."""
        with self.mu:
            mine = [(k, dict(p)) for k, p in self.pending.items() if k.split()[0] == chain]
        if not mine:
            return
        ev, c = H.evm(chain), H.contract(self.dep, chain)
        for k, p in mine:
            try:
                rc = next((r for r in (ev.receipt(t) for t in reversed(p["txs"])) if r), None)
                now = time.time()
                if rc:
                    self._mined(chain, k, p, rc)
                elif chain != "bittensor" and H.is_tron(chain):
                    if now > (p.get("expiration") or p["t"] + 60) + 30:
                        self._drop(k, "lapsed with no block: sent again if still needed")
                elif now - p["t"] >= RETRY_S:
                    self._replace(chain, ev, c, k, p)
            except Exception as e:
                self._say(f"follow {k}", f"following {p['what']} on {chain} failed ({e!r}): again next round")

    def _mined(self, chain: str, k: str, p: dict, rc: dict) -> None:
        lost = False
        if not rc["status_ok"] and p["sig"]:  # another keeper, or the party, may have been first in that block
            try:
                lost = H.call_error(H.evm(chain), H.contract(self.dep, chain), self.key.address, p["sig"],
                                    self._args(p)) in ("WrongState", "IdTaken")
            except Exception:
                pass
        log(self.name, f"{p['what']} on {chain}: {rc['transactionHash']} "
                       f"{'ok' if rc['status_ok'] else 'reverted: another sender was first' if lost else 'FAILED'}")
        if not rc["status_ok"] and not lost or not p["sig"]:
            self._paid_for_nothing(chain, k, p, rc)
        elif rc["status_ok"]:
            with self.mu:
                self.failed.pop(k, None)
                if p["sig"] == "refresh()":
                    self.refresh_every = REFRESH_S * max(1.0, rc["gas"] / REFRESH_GAS)
        self._drop(k)

    def _paid_for_nothing(self, chain: str, k: str, p: dict, rc: dict) -> None:
        """A call whose transaction was mined and did nothing: it failed though its dry run passed, or it was an empty one
        in its place. Says when it may be tried again, if at all."""
        now, (_, call, lid) = time.time(), k.split()
        with self.mu:
            f = self.failed.setdefault(k, {"n": 0, "next": 0.0, "stop": False})
            f["n"] += 1
            wait = min(FAIL_WAIT_S * 2 ** (f["n"] - 1), FAIL_WAIT_MAX_S)
            left = (self.info.get(f"{chain} {lid}") or {}).get("deadline", 0) - now
            if p.get("to_code"):
                f["stop"] = f["n"] >= FAILS
                self.code_fails.setdefault(chain, []).append(now)
            elif call in ("claim", "reveal") and left > 0:
                wait = min(wait, max(FAIL_WAIT_S, left / 2))
            f["next"] = now + wait
            n, stop = f["n"], f["stop"]
        if n < FAILS:
            return
        sig = p.get("call") or p["sig"] or call
        then = (f"It pays {p.get('pays')}, an address with code of its own, which can do this on purpose: the keeper does not try "
                "again, and its owner can send the call itself" + (", or pay(id, another address)" if call == "pay" else "")
                if stop else f"The next try is in {wait / 60:.0f} min")
        self._alert(f"failing {k}", f"{p['what']} on {chain} was mined and did nothing {n} times, though its dry run passes, and each "
                                    f"was paid for (the last: {rc['transactionHash']}). {then}. {self._by_hand(chain, sig, p['args'], left)}")

    def _code_tries(self, chain: str) -> int:
        """Calls that pay an address with code on `chain`: those that failed within a day, and those on their way."""
        with self.mu:
            return sum(time.time() - t <= 86_400 for t in self.code_fails.get(chain, ())) + \
                sum(bool(p.get("to_code")) for k, p in self.pending.items() if k.split()[0] == chain)

    def _by_hand(self, chain: str, sig: str, args, left: float = 0) -> str:
        """How a person can send a call anyone may make (its secrets, if any, are public on the chain already)."""
        by = f", within {left / 3600:.1f} hours" if left > 0 and sig in (H.CLAIM, H.REVEAL) else ""
        return (f"By hand{by}: send {sig} with ({', '.join(hx(a) if isinstance(a, bytes) else str(a) for a in args)}) to "
                f"{H.contract(self.dep, chain)} on {chain}, from any key with gas")

    def _drop(self, k: str, why: str | None = None) -> None:
        with self.mu:
            p = self.pending.pop(k, None)
            lk = f"{k.split()[0]} {k.split()[2]}"
            if lk in self.info:
                self.info[lk]["next"] = 0  # read again now: did it work?
        if p and why:
            log(self.name, f"{p['what']} on {k.split()[0]}: {why}")

    def _replace(self, chain: str, ev, c: str, k: str, p: dict) -> None:
        """A transaction with no receipt after RETRY_S: sent again at its nonce for a higher price (or, if the
        call would fail now, an empty one in its place, to free the nonce), as often as it takes, each time for
        BUMP more but never over MAX_BUMP times the chain's price now. One already at that cap waits (a halted
        chain's price doesn't rise, so neither does its fee), and if no node knows it any more, its nonce is
        given up (the next read sends it anew)."""
        addr = self.key.address
        if ev.nonce(addr, "latest") > p["nonce"]:  # mined (ours, or one in its place): its receipt is late
            if time.time() - p["t"] > 3 * RETRY_S:
                self._drop(k, "its nonce was used, its receipt never shown: the next read tells")
            return
        bump = min(BUMP ** (p["bumps"] + 1), MAX_BUMP)
        with self.send_locks.get(chain) or nullcontext():
            args = self._args(p) if p["sig"] else None
            err = H.revert_error(ev, c, addr, p["sig"], args) if p["sig"] else "cancel"  # a node's own trouble is asked again
            try:
                if err:
                    # its gas is estimated too: on Arbitrum even an empty transaction takes more than 21,000
                    r = ev.send(self.key, addr, b"", wait=False, replace=p, fee_bump=bump, max_bump=MAX_BUMP)
                else:
                    r = ev.tx(self.key, c, p["sig"], args, wait=False, replace=p, fee_bump=bump, max_bump=MAX_BUMP,
                              **self._caps(chain, p["sig"], p.get("to_code", False)))
            except Replaced:
                self._drop(k, "mined before its replacement: the next read tells")
                return
            except AtCap:
                if not any(ev.rpc("eth_getTransactionByHash", [t]).get("result") for t in p["txs"]):
                    ev.sent.pop(addr, None)  # dropped by the nodes: let them say the nonce again
                    self._drop(k, "dropped by the nodes with no block: sent again if still needed")
                    return
                with self.mu:
                    if k in self.pending:
                        self.pending[k]["t"] = time.time()  # it waits at its price: look again after RETRY_S
                self._say(f"atcap {k}", f"{p['what']} on {chain}: no receipt yet, and already at {MAX_BUMP:g} "
                                        "times the chain's price: it waits")
                return
            except GasCapped as e:
                self._alert(f"cap {chain}", f"{p['what']} on {chain} not sent again: {e}")
                return
        with self.mu:
            q = self.pending.get(k)
            if q is not None:
                q.update(t=time.time(), txs=q["txs"] + [r["transactionHash"]], nonce=r["nonce"],
                         gas_price=r["gas_price"], bumps=q["bumps"] + 1, sig=None if err else q["sig"])
        log(self.name, f"{p['what']} on {chain}: no receipt in {RETRY_S} s, "
                       f"{'an empty transaction in its place (no longer needed)' if err else 'sent again'} "
                       f"for {bump:.2f}x: {r['transactionHash']}")

    def settle(self, lk: dict) -> None:
        """An alpha lock whose payout fails may be on a dissolved subnet: the chain paid HashPayIn
        TAO for its alpha, and `settle` sets it aside for the subnet's locks (sent only if it
        would succeed: once per dissolution)."""
        if lk["kind"] not in ("alpha", "alpha_to_gamma"):
            return
        if self.send("bittensor", "settle()", (), f"settle subnet {lk['netuid']}'s TAO for its locks"):
            self.no_tao_since, self.gifts = None, 0
            return
        ev, hp = H.evm("bittensor"), H.contract(self.dep, "bittensor")
        if H.call_error(ev, hp, self.key.address, "settle()", ()) != "NoTao":
            self.no_tao_since = None
            return
        # A subnet is gone and the chain paid nothing for its pot (its share rounded to nothing):
        # `settle` waits for TAO that is not coming, and the pot's locks with it. A little TAO lets
        # it set that aside, and the locks pay out.
        now = time.time()
        self.no_tao_since = self.no_tao_since or now
        if (self.gifts >= GIFT_MAX or now - self.no_tao_since < GIFT_WAIT_S
                or self.gifts and now - self.gifted < GIFT_EVERY_S * 2 ** (self.gifts - 1)):
            return
        self.gifted, self.gifts = now, self.gifts + 1
        with self.send_locks.get("bittensor") or nullcontext():
            rc = ev.tx(self.key, TRANSFER, "transfer(bytes32)", (ev.call(hp, "self()", (), ("bytes32",)),),
                       value_wei=GIFT_RAO * 10**9, max_gas=self.s["bittensor_max_gas"])  # 10^9 wei a rao
        log(self.name, f"settle has waited {now - self.no_tao_since:.0f} s for TAO for a gone subnet: sent "
                       f"HashPayIn {GIFT_RAO} rao (gift {self.gifts} of at most {GIFT_MAX}): {rc['transactionHash']} "
                       f"{'ok' if rc['status_ok'] else 'FAILED'}")
        if rc["status_ok"] and self.send("bittensor", "settle()", (), "settle the gone subnet with the gift"):
            self.no_tao_since, self.gifts = None, 0
        elif self.gifts >= GIFT_MAX:
            self._alert("gift", f"{GIFT_MAX} gifts and settle still says NoTao: no more gifts from this keeper; "
                                "check HashPayIn's balance against taoHeld")

    def act(self, chain: str, lid: str, h: str, lk: dict, now: int) -> bool:
        """Moves one lock on if it can, from `lk`, its state as just read, at chain time `now`; True once the
        lock is finished (paid out either way)."""
        i = bytes.fromhex(lid[2:])
        sec = self.secrets.get(h)
        s = (b32(sec[0]), b32(sec[1])) if sec else None
        inf = self.info.get(f"{chain} {lid}") or {}
        gone = now > inf.get("deadline", now) + 86_400
        left = lk["deadline"] - now
        # public secrets complete an open lock: the party that should has the head start
        wait = s and left >= 0 and self._open(chain, lk) and self._theirs(chain, self._public_since(h), left)
        if chain == "bittensor":
            st = lk["state"]
            if st == "locked":
                if s and left >= 0:
                    if not wait and self.send(chain, H.REVEAL, (i, *s), f"reveal {lid[:10]} with the public secrets"):
                        inf["ours"] = True
                elif left < -self.head_start:
                    if self._anothers(lk.get("locker")):
                        return left < -OVER_S
                    if not self.send(chain, "refund(bytes32)", (i,), f"refund {lid[:10]}"):
                        self.settle(lk)
                return False
            at = lk.get("revealed_at") or 0
            learned = s or st not in ("revealed", "delivered") or self._learn(chain, lid, h, at)
            if st == "delivered" and not learned:  # kept until its secrets are read, for the other locks
                return False
            if st == "revealed":  # delivered whether or not its secrets are read yet: it needs none
                ours = inf.get("ours")  # the filler is gone, or this keeper would not have made the reveal
                if not ours and self._theirs(chain, at):
                    return False
                if self.send(chain, "deliver(bytes32)", (i,), f"deliver {lid[:10]}"):
                    return False
                plain_at = at + self.dep.get("fallback_delay_s", 0)
                if not ours and self._theirs(chain, plain_at) or \
                        not self.send(chain, "deliverPlain(bytes32)", (i,), f"deliverPlain {lid[:10]}"):
                    self.settle(lk)
                return False
            return st in ("delivered", "refunded") or (st == "none" and gone)  # none: reorged away, a day past
        if not lk.get("exists", True):
            return gone
        if lk["settled"]:
            learned = s or not lk["claimed_at"] or self._learn(chain, lid, h, lk["claimed_at"])
            if H.owed(self.dep, i, chain):  # the token refused the payee at the claim, or the payer at the refund
                who = "payee" if lk["claimed_at"] else "payer"
                self.send(chain, "pay(bytes32,address)", (i, to_checksum_address(lk[who])),
                          f"pay {lid[:10]} what it owes its {who}", (lk["token_address"], lk[who]))  # it needs no secrets
                return False
            return bool(learned)  # finished once its secrets, if any other lock needs them, are read
        if s and left >= 0:
            if not wait:
                self.send(chain, H.CLAIM, (i, *s), f"claim {lid[:10]} for its payee with the public secrets",
                          (lk["token_address"], lk["payee"]))
        elif left < -self.head_start:
            if self._anothers(lk["payer"]):
                return left < -OVER_S
            self.send(chain, "refund(bytes32)", (i,), f"refund {lid[:10]}", (lk["token_address"], lk["payer"]))
        return False

    def _anothers(self, maker: str | None) -> bool:
        """Whether a party's own keeper leaves a lock's refund to others: it was made by someone else, who could make any
        number of them and have the party pay to send each back."""
        return self.only is not None and bool(maker) and maker.lower() not in self.only

    def _read_locks(self, chain: str, keys: list[str]) -> list:
        ids = [bytes.fromhex(k.split()[1][2:]) for k in keys]
        return H.bt_locks(self.dep, ids) if chain == "bittensor" else H.base_locks(self.dep, ids, chain)

    def _open(self, chain: str, lk: dict) -> bool:
        return lk["state"] == "locked" if chain == "bittensor" else lk.get("exists", True) and not lk["settled"]

    def work(self, chain: str, hot: bool) -> bool:
        """One pass over `chain`'s locks. hot: those under a hash with public secrets, all of them, soonest
        deadline first; else those due to be read. Returns whether it learned secrets."""
        wall, learned = time.time(), self.learned
        with self.mu:
            keys = [k for k, h in self.locks.items() if k.split()[0] == chain and (h in self.secrets) == hot]
            if not hot:
                keys = [k for k in keys if (self.info.get(k) or {}).get("next", 0) <= wall]
            keys.sort(key=lambda k: (self.info.get(k) or {}).get("deadline", 0))
        if not keys:
            return False
        now = H.chain_now(chain)
        for part in _chunks(keys, BATCH):
            try:
                got = sorted(zip(part, self._read_locks(chain, part)), key=lambda x: x[1]["deadline"])
            except Exception as e:
                self._say(f"read {chain}", f"reading {len(part)} locks on {chain} failed ({e!r}): again soon")
                with self.mu:
                    for k in part:
                        if k in self.info:
                            self.info[k]["next"] = wall + 30
                since = self._failing.setdefault(f"hot {chain}", wall) if hot else wall
                if wall - since > FAILING_ALERT_S:
                    self._alert(f"read {chain}", f"the locks under public secrets on {chain} have not been read for "
                                                 f"{wall - since:.0f} s ({e!r}): a customer's coin may be at stake "
                                                 "(check the chain's endpoints)")
                continue
            if hot:
                self._failing.pop(f"hot {chain}", None)
            for k, lk in got:
                self._one(chain, k, lk, now, wall, hot)
        return self.learned > learned

    def _stopped(self, k: str) -> bool:
        """Whether a call for this lock ("chain lock-id") is not tried again (said once it was)."""
        with self.mu:
            return any(f["stop"] and f"{x.split()[0]} {x.split()[2]}" == k for x, f in self.failed.items())

    def _one(self, chain: str, k: str, lk: dict, now: int, wall: float, hot: bool) -> None:
        lid = k.split()[1]
        with self.mu:
            h = self.locks.get(k)
        if h is None:
            return
        self._tl.sent = False
        try:
            finished = self.act(chain, lid, h, lk, now)
        except Exception as e:
            self._say(f"lock {k}", f"lock {lid[:10]} on {chain}: {e!r}")
            finished = False
        if hot and not finished and self._open(chain, lk):
            seen = (self.secrets.get(h) or [0, 0, wall])[2] + self.head_start
            left = lk["deadline"] - now
            if left < self.s["alert_left_s"] and wall - seen > SECRETS_ALERT_AFTER_S or \
                    wall - seen > STUCK_S and not self._stopped(k):
                self._alert(f"left {k}", f"lock {lid} on {chain} is still open {abs(left) // 60} min "
                                         f"{'before' if left >= 0 else 'past'} its deadline, though its secrets "
                                         "are public: a customer's coin may be at stake (check the keeper's gas "
                                         "and the chain)")
        with self.mu:
            if finished:
                self.locks.pop(k, None)
                self.info.pop(k, None)
                self.failed = {x: f for x, f in self.failed.items() if x.split()[0] != chain or x.split()[2] != lid}
                self.done[k] = wall
                return
            inf = self.info.setdefault(k, {})
            gap = FALLBACK_READ_S if inf.get("src") == "fallback" else READ_S
            nxt = wall + gap
            left = lk["deadline"] - now
            if left + self.head_start >= 0:
                nxt = min(nxt, wall + left + self.head_start + 5)  # read again once its refund is due
            if getattr(self._tl, "sent", False):
                nxt = min(nxt, wall + SENT_READ_S)
            inf.update(next=nxt, deadline=lk["deadline"])

    def refresh(self) -> None:
        if time.time() - self.refreshed > self.refresh_every and any(k.startswith("bittensor ") for k in list(self.locks)):
            self.refreshed = time.time()
            try:
                self.send("bittensor", "refresh()", (), "record the subnets' moving prices for the open alpha locks")
            except Exception as e:
                log(self.name, f"refresh on bittensor: {e}")

    def prune(self) -> None:
        """Forgets public secrets once no lock under their hash is open (after SECRET_KEEP_S at the least), and
        listed, finished and ignored locks after KEEP_S."""
        now = time.time()
        with self.mu:
            live = set(self.locks.values()) | {f["h"] for f in self.waiting.values()}
            self.secrets = {h: v for h, v in self.secrets.items() if h in live or now - v[2] <= SECRET_KEEP_S}
            self.expect = {k: v for k, v in self.expect.items() if now - v[1] <= KEEP_S}
            self.ignored = {k: f for k, f in self.ignored.items() if now - f["seen"] <= KEEP_S}
            self.done = {k: t for k, t in self.done.items() if now - t <= KEEP_S}
            self.failed = {k: f for k, f in self.failed.items()
                           if f"{k.split()[0]} {k.split()[2]}" in self.locks or now - f["next"] <= KEEP_S}
            self.code_fails = {c: [t for t in ts if now - t <= 86_400] for c, ts in self.code_fails.items()}

    # ---------- rounds ----------

    def round(self, chain: str) -> None:
        """One chain's round: its logs, its transactions in flight, its hot locks, then its due ones (and the hot
        ones again if those taught it secrets)."""
        try:  # a chain whose logs can't be read still has its locks tended
            self.scan(chain)
            self._failing.pop(f"logs {chain}", None)
        except Exception as e:
            now = time.time()
            since = self._failing.setdefault(f"logs {chain}", now)
            said = f"reading {chain}'s logs failed ({type(e).__name__}: {str(e)[:200]}): again next round"
            if now - since > FAILING_ALERT_S:
                self._alert(f"logs {chain}", f"{said}. Failing for {(now - since) / 60:.0f} min: secrets made public there are "
                                             "not seen, so no trade that needs them is rescued")
            else:
                self._say(f"scan {chain}", said)
        self._dated(chain)
        self._follow(chain)
        if self.work(chain, True) | self.work(chain, False):
            self.work(chain, True)
        if chain == "bittensor":
            self.refresh()

    def _dated(self, chain: str) -> None:
        try:
            self._date(chain)
        except Exception as e:  # the time the keeper saw them stands until it can be read
            self._say(f"date {chain}", f"reading when secrets were made public on {chain} failed ({e!r})")

    def tend(self) -> None:
        """Every chain once, one after the other (tests and tools; `run` gives each chain its own thread): the
        gateway's list, every chain's logs, hot locks on every chain, then the due ones, then hot ones again if
        those taught it secrets."""
        try:
            self.sync()
        except Exception as e:
            self._say("sync", f"reading the gateway's lock list failed ({e!r}): again next round")
        for chain in self.chains:
            try:  # one chain that can't be read holds none of the others' locks
                self.scan(chain)
            except Exception as e:
                log(self.name, f"reading {chain}'s logs failed ({type(e).__name__}: {str(e)[:200]}): again next round")
        self._decide()
        for chain in self.chains:
            self._dated(chain)
        for chain in self.chains:
            self._safe(self._follow, chain)
        for chain in self.chains:
            self._safe(self.work, chain, True)
        if any([self._safe(self.work, chain, False) for chain in self.chains]):
            for chain in self.chains:
                self._safe(self.work, chain, True)
        self.refresh()
        self.prune()
        self._save()

    def _safe(self, fn, chain: str, *a):
        try:
            return fn(chain, *a)
        except Exception as e:
            log(self.name, f"locks on {chain}: {e!r}")
            return False

    def _pause(self, chain: str, every: float) -> float:
        """How long to wait after a round on `chain`: `every`, or no more than FAST_S while a rescue there is near its
        deadline. Secrets learned on another chain end the wait at once (`wake`)."""
        now = time.time()
        with self.mu:
            left = [((self.info.get(k) or {}).get("deadline") or now) - now for k, h in self.locks.items()
                    if h in self.secrets and k.split()[0] == chain and not self._stopped(k)]
        left = [x for x in left if x > -OVER_S]  # long past it there is nothing to hurry for
        if left and min(left) < self._close_s(chain):
            every = min(every, FAST_S)
        return max(every, self.s["bittensor_round_s"]) if chain == "bittensor" else every

    def _chain_loop(self, chain: str, every: float) -> None:
        while True:
            t0 = time.time()
            self.rounds[chain] = [t0, None]
            try:
                self.round(chain)
            except Exception as e:
                self._say(f"round {chain}", f"round on {chain} failed: {e!r}")
            took = time.time() - t0
            self.rounds[chain] = [t0, t0 + took]
            if took > self.s["slow_round_s"]:
                self._alert(f"slow {chain}", f"a keeper round on {chain} took {took:.0f} s")
            self.wake[chain].wait(self._pause(chain, every))
            self.wake[chain].clear()

    def watch(self) -> None:
        """Alerts on a balance under `low_balance` and on a round that has run longer than `slow_round_s`."""
        now = time.time()
        for chain, (t0, end) in list(self.rounds.items()):
            if end is None and now - t0 > self.s["slow_round_s"]:
                self._alert(f"slow {chain}", f"a keeper round on {chain} has run {now - t0:.0f} s")
        for chain, least in (self.s.get("low_balance") or {}).items():
            if chain not in self.chains or not least:
                continue
            try:
                dec = 18 if chain == "bittensor" else int(H.CHAIN_CONFIG[chain].get("native_decimals", 18))
                have = H.evm(chain).balance_wei(self.key.address) / 10**dec
            except Exception as e:
                self._say(f"balance {chain}", f"reading the keeper's balance on {chain} failed ({e!r})")
                continue
            if have < least:
                coin = "TAO" if chain == "bittensor" else H.CHAIN_CONFIG[chain].get("native", "")
                self._alert(f"low {chain}", f"the keeper holds {have:.6g} {coin} on {chain}, under {least:g}: "
                                            "send it gas")
        for chain in self.chains:
            for token in (self.dep["chains"].get(chain) or {}).get("tokens") or {}:
                try:
                    why = H.escrow_frozen(self.dep, chain, token)
                except Exception as e:
                    self._say(f"frozen {chain} {token}", f"checking whether {token} froze the {chain} escrow "
                                                         f"failed ({e!r})")
                    continue
                if why:
                    self._alert(f"frozen {chain} {token}", f"{why}: the gateway takes no {token} orders on {chain} "
                                                           "and fillers quote none while it holds; the locks open "
                                                           "there can't be paid out until it is lifted")

    def run(self, every: float | None = None) -> None:
        every = self.s["round_s"] if every is None else every
        what = ("its parties' trades" if self.only else "the gateway's trades" if self.gateway
                else "every trade by the fallback rule")
        log(self.name, f"keeper {self.key.address} on {', '.join(self.chains)}, for {what}: completes locks with "
                       f"public secrets, delivers, refunds after deadlines; holds no funds")
        for chain in self.chains:
            threading.Thread(target=self._chain_loop, args=(chain, every), daemon=True,
                             name=f"{self.name}-{chain}").start()
        watched = 0.0
        while True:
            self.sync_or_alert()
            try:
                self._decide()
                self.prune()
                if time.time() - watched > WATCH_S:
                    watched = time.time()
                    self.watch()
                if time.time() - self._saved > SAVE_S:
                    self._save()
            except Exception as e:
                log(self.name, f"keeper round failed: {e!r}")
            time.sleep(SYNC_S if self.gateway else max(every, 1.0))


def settings_of(cfg: dict, name: str) -> dict:
    """The config's `keeper` settings, with `low_balance` by default half of what `funding` gives this keeper."""
    k = {x: v for x, v in (cfg.get("keeper") or {}).items() if x in DEFAULTS}
    fund = cfg.get("funding") or {}
    low = {}
    if (fund.get("tao") or {}).get(name):
        low["bittensor"] = fund["tao"][name] / 2
    for chain, per in (fund.get("native") or {}).items():
        if (per or {}).get(name):
            low[chain] = per[name] / 2
    k["low_balance"] = {**low, **(k.get("low_balance") or {})}
    return k
