"""Hash-lock settlement: shared reads and checks of HashEscrow (on each outside chain: Base,
Arbitrum, BSC, ...; TronEscrow on Tron, with the same events, storage and lock ids) and HashPayIn
(Bittensor). "Base lock" means the lock on the outside chain the order names (`chain`, Base by default).

Used by the parties (buyers, sellers, fillers), the gateway and the scorer. Every check reads
the chain itself; nothing here holds or moves funds except through a party's own key.

A trade is locked on both chains under one hash of two secrets, one from each side:
hashlock = keccak256(keccak256(filler secret) ‖ keccak256(customer secret)). The customer locks
first (from a signed authorization the filler sends, or its own transaction); the filler locks
second, on the other chain, for longer. Once the customer has checked the filler's lock, it hands
over its secret; the filler takes the customer's lock with both secrets, which publishes them,
and anyone (the filler, a keeper) completes the filler's lock for the customer with them. The
customer never needs gas on the other chain, posts no bond, and can only ever get its coin back
or what it bought. No bonds: the gateway's strikes stand behind the parties' promises.
"""

from __future__ import annotations

import contextlib
import json
import secrets
import time

import margins as M
import prices
from chainids import MAINNETS, bittensor_chain_id
from common import CONFIG, RECORD_DIR, NodeError, b32, hx, log
from eth_abi import decode, encode
from eth_utils import keccak

from chain import ALPHA, BT, CHAIN_CONFIG, MAX_THIRD_PARTY_GAMMA_DEPOSITS, OUTSIDE, RAO as RAO_PER_TAO, STAKING, calldata, \
    gamma_deposit, gamma_deposit_count, hotkey_owner, mapped_account, selector, sim_mint_gamma, \
    sim_mint_gamma_with_stake, sim_sell_alpha, stake_of, subnet_gamma_on
from chain import GAS_MARGIN, AtCap, Disagreement, GasCapped, Replaced, _peer, agreed, call_fails, endpoints, is_tron, reverted

DEPLOY_FILE = RECORD_DIR / "hashlock-deploy.json"
BASE_LOCK = ("address", "uint64", "bool", "address", "uint64", "address", "uint64", "uint128", "bytes32")
BT_LOCK = ("uint8", "uint8", "uint16", "address", "uint64", "uint64", "uint64", "uint64", "uint64",
           "bytes32", "bytes32", "bytes32", "bytes32", "uint64")
KINDS = {1: "tao_to_gamma", 2: "alpha_to_gamma", 3: "alpha", 4: "tao"}
STATES = {0: "none", 1: "locked", 2: "revealed", 3: "delivered", 4: "refunded"}
ERRORS = {"0x" + selector(f"{e}()").hex(): e for e in (
    "BadLock", "IdTaken", "WrongState", "DeadlinePassed", "DeadlineNotPassed", "WrongSecret", "TooEarly", "NoFallback",
    "NothingMinted", "TransferFailed", "FeeTooHigh", "NoTreasury", "PoolHotkeyNotOwned", "TooSmall", "SubnetGone",
    "NothingGone", "Dissolving", "NotPayee", "NotOwed", "NoTao", "NotMoved", "PoolDepositTaken")}
# A call anyone may send (claim, reveal, deliver, refund, lockWithAuthorization) refused with these
# was made by someone else first. Gas is estimated on the pending block, so that call may not be mined yet.
_DONE = [k[2:] for k, n in ERRORS.items() if n in ("WrongState", "IdTaken")]


def done_by_another(e: Exception) -> bool:
    return any(x in str(e) for x in _DONE)


REVEALED = "0x" + keccak(text="Revealed(bytes32,bytes32,bytes32)").hex()
CLAIMED = "0x" + keccak(text="Claimed(bytes32,address,uint128,uint128,bytes32,bytes32)").hex()
LOCKED_BASE = "0x" + keccak(text="Locked(bytes32,address,address,address,uint128,uint64,bytes32)").hex()
REFUNDED_BASE = "0x" + keccak(text="Refunded(bytes32,address,uint128)").hex()
LOCKED_BT = "0x" + keccak(text="Locked(bytes32,address,uint8,uint16,bytes32,uint64,uint64)").hex()
DELIVERED_BT = "0x" + keccak(text="Delivered(bytes32,uint64,bool)").hex()
# An alpha lock paid in TAO (its subnet was dissolved): the amount of its Delivered or Refunded is TAO.
PAID_IN_TAO = "0x" + keccak(text="PaidInTao(bytes32)").hex()
SENT_TO = "0x" + keccak(text="SentTo(bytes32,bytes32,bytes32)").hex()  # its owner paid the lock out elsewhere
LOCK_TAO = "lockTao(bytes32,uint16,bytes32,bytes32,uint64,uint64)"  # hotkey 0: plain TAO
LOCK_ALPHA = "lockAlpha(bytes32,uint16,bytes32,bytes32,bytes32,uint64,uint64,uint64)"  # hotkey 0: plain alpha
MOVE_STAKE = "moveStake(bytes32,bytes32,uint256,uint256,uint256)"
MIN_LOCK = 1_000  # HashPayIn.MIN_AMOUNT: the least TAO (in rao) a lock may hold
MIN_ALPHA_VALUE = 10_000_000  # HashPayIn.MIN_ALPHA_VALUE: the least an alpha lock is worth, in rao of TAO
LOCK_SIG = "lock(address,bytes32,address,uint128,uint64)"
LOCK_WITH_AUTH = "lockWithAuthorization(address,address,bytes32,address,uint128,uint64,uint256,uint8,bytes32,bytes32)"
CLAIM = "claim(bytes32,bytes32,bytes32)"
REVEAL = "reveal(bytes32,bytes32,bytes32)"
ZERO32 = bytes(32)


TIMING = CONFIG["timing"]
BT_CONFIG = CONFIG.get("bittensor", {})
MAX_USD = CONFIG["limits"]["max_usd"]
GWEI = 10**9


# Coins: a USD price per symbol (fixed test prices here; a price feed in production), and per chain
# its native coin and tokens with their decimals there. The deployment maps each chain to its
# escrow and each coin to its address; the native coin is address 0.
PRICES = CONFIG["prices_usd"]
NATIVE = "0x" + "00" * 20


def deployment() -> dict:
    """The contracts' addresses, from the config. The chains are checked against their nodes first (check_chains)."""
    check_chains()
    if "deployment" in CONFIG:
        return CONFIG["deployment"]
    return json.loads(DEPLOY_FILE.read_text())


_dep = {"mtime": None, "dep": None}


def _deployed() -> dict:
    """The deployment, read again only when its file changes."""
    m = None if "deployment" in CONFIG else DEPLOY_FILE.stat().st_mtime
    if _dep["dep"] is None or _dep["mtime"] != m:
        _dep.update(mtime=m, dep=deployment())
    return _dep["dep"]


def decimals(chain: str, token: str) -> int:
    c = CHAIN_CONFIG[chain]
    return int(c.get("native_decimals", 18)) if token == c["native"] else c["tokens"][token]


def usd6(token: str, amount: int, chain: str = "base", block: int | None = None) -> int:
    """USD value, in millionths of a dollar, of `amount` base units of `token` on `chain`."""
    return amount * prices.coin_usd6(_deployed(), chain, token, block) // 10 ** decimals(chain, token)


def from_usd6(token: str, usd: int, chain: str = "base") -> int:
    """Base units of `token` on `chain` worth `usd` millionths of a dollar."""
    return usd * 10 ** decimals(chain, token) // prices.coin_usd6(_deployed(), chain, token)


# ---------- the network fee: a chain whose transactions cost more than a spread can carry ----------
# On Tron a filler's transactions burn TRX for energy: a USDT transfer alone takes 64,000 to 130,000 energy on mainnet
# (6.4 to 13 TRX at 100 sun an energy), far more than fits in a spread. So a chain may set `network_fee_usd` per kind
# of trade ({"pay_in": X, "cash_out": Y}; no EVM chain does): a fixed charge in the trade's coin, paid by the customer
# to the filler on top of the escrow's fee, and shown wherever amounts are ("Tron network cost"). A pay-in is priced
# as if the buyer paid that much less (its filler delivers for the coin after the fee less the network fee); a sale's
# payout is the value after the fee less the network fee, and a sale that can't cover it is refused. Mainnet values
# come from simulating each filler transaction on a node (POST /wallet/triggerconstantcontract with the call's owner,
# contract and data: its energy_used, which counts USDT's dynamic energy penalty) at the chain's energy price
# (getEnergyFee) and a stated TRX price: a pay-in's claim (TronEscrow pays the filler: a USDT transfer of 64,285
# energy, two balanceOf reads and the escrow's own work) about 125,000 energy; a cash-out's approve (99,764), lock
# (transferFrom 89,325 and a new lock's storage) and claim to a payout that may hold no USDT yet (130,285 and the
# escrow's work), about 510,000.
NETWORK_FEE_NAME = "Tron network cost"


def network_fee_usd6(chain: str, kind: str) -> int:
    """The network fee of a `kind` trade (pay_in, cash_out) on `chain`, in millionths of a dollar; 0 for none."""
    if chain == "bittensor" or chain not in CHAIN_CONFIG:
        return 0
    from decimal import Decimal
    v = (CHAIN_CONFIG[chain].get("network_fee_usd") or {}).get(kind) or 0
    return int(Decimal(str(v)) * 10**6)


def network_fee(chain: str, token: str, kind: str) -> int:
    """The network fee of a `kind` trade on `chain`, in base units of `token`, at its price now; 0 for none."""
    usd = network_fee_usd6(chain, kind)
    return from_usd6(token, usd, chain) if usd else 0


def before_fee(amount: int) -> int:
    """What a lock must hold for its payee to get `amount` after the escrow's fee (rounded up)."""
    bps = CONFIG["escrow"]["fee_bps"]
    return -(-amount * 10_000 // (10_000 - bps))


def priced_amount(chain: str, token: str, amount: int) -> int:
    """A pay-in of `amount` as its trade is priced: less the network fee, grossed up by the escrow's fee, so the
    filler delivers for the coin after the fee less the network fee. The amount itself on a chain without one."""
    fee = network_fee(chain, token, "pay_in")
    return max(0, amount - before_fee(fee)) if fee else amount


def sale_net(chain: str, token: str, coin: int) -> int:
    """A sale's `coin` (what the alpha or TAO is worth, before the escrow's fee) less the network fee grossed up
    by that fee: its payout then gets the value after the fee less the network fee. 0 if it can't cover it."""
    fee = network_fee(chain, token, "cash_out")
    return max(0, coin - before_fee(fee)) if fee else coin


# The smallest orders. A filler's gas is much the same for a small trade and a large one, and far more for one that mints Gamma
# than for TAO (gascost.smallest_order): under its least, an order would get no quote. And on Tron the network fee would be a
# large share of a small trade. A chain's `min_usd`, and the gateway's for the chains and trades that name none, is a number of
# USD, one per kind of trade, or one per kind and by what is bought or sold:
# {"pay_in": {"gamma": 100, "alpha": 60, "tao": 20}, "cash_out": {"alpha": 20, "tao": 20}}. Any part may be a plain number.
# An order is taken from SMALLEST_ROOM_BPS under its smallest: 100 USDC are worth 99.98 USD when the coin's feed says 0.9998, and an
# amount of ETH, BNB, alpha or TAO worked out from 100 USD moves before it is signed. Whoever types the smallest is never
# refused for that. Every text, and /api/config, names the round number.
SMALLEST_ROOM_BPS = 100
ASSETS = {"pay_in": ("gamma", "alpha", "tao"), "cash_out": ("alpha", "tao")}
ASSET_NAMES = {"gamma": "Gamma", "alpha": "alpha", "tao": "TAO"}
CHAIN_NAMES = {"base": "Base", "arbitrum": "Arbitrum", "bsc": "BNB Chain", "ethereum": "Ethereum", "tron": "Tron"}


def min_usd(chain: str, default, kind: str = "pay_in", asset: str | None = None) -> float:
    """The smallest `kind` order of `asset` on `chain`, in USD: the chain's `min_usd`, else the gateway's (`default`), else 1.
    With no asset, the largest of that kind: an order of so much is taken whatever it buys or sells."""
    if asset is None:
        return max(min_usd(chain, default, kind, a) for a in ASSETS[kind])
    for v in ((CHAIN_CONFIG.get(chain) or {}).get("min_usd"), default):
        for k in (kind, asset):
            v = v.get(k) if isinstance(v, dict) else v
        if v is not None:
            return float(v)
    return 1.0


def min_usds(chain: str, default) -> dict[str, dict[str, float]]:
    """Every smallest order on `chain`, by kind and asset."""
    return {kind: {a: min_usd(chain, default, kind, a) for a in assets} for kind, assets in ASSETS.items()}


def taken_from_usd6(least: float) -> int:
    """The least worth, in millionths of a dollar, of an order that is taken where the smallest is `least` USD."""
    return -(-round(least * 10**6) * (10_000 - SMALLEST_ROOM_BPS) // 10_000)


def too_small(chain: str, default, kind: str, asset: str, usd6: int) -> str | None:
    """Why an order worth `usd6` millionths of a dollar is too small for `chain`, or None."""
    least = min_usd(chain, default, kind, asset)
    if usd6 >= taken_from_usd6(least):
        return None
    return (f"the smallest {'order' if kind == 'pay_in' else 'sale'} of {ASSET_NAMES[asset]} on {CHAIN_NAMES.get(chain, chain)} is "
            f"{least:,g} USD, and this one is {usd6 // 10_000 / 100:,.2f} USD")


def rest_refusal(co: dict, default) -> tuple[int, str | None]:
    """(The least alpha a buyer can take of the resting sale `co`, why the sale is too small to rest or None.) A buyer of alpha or
    Gamma takes it with one whole order, so that is what the smallest of those pays for at the seller's limit price
    (gateway.match_candidate). Less can't be sold to anyone there: such a sale isn't taken, and one with no more left is done.
    Reads the coin's price."""
    chain = co["chain"]
    smallest = min(min_usd(chain, default, "pay_in", want) for want in ("alpha", "gamma"))
    coin = from_usd6(co["token"], taken_from_usd6(smallest), chain)
    coin -= coin * CONFIG["escrow"]["fee_bps"] // 10_000  # what reaches the seller
    least = max(min_alpha(co["netuid"]), -(-coin * co["alpha"] // max(1, co["min_amount"])))
    return least, None if co["alpha"] >= least else \
        (f"too small to rest: at your limit price it must be worth {smallest:,g} USD on {CHAIN_NAMES.get(chain, chain)}, the smallest "
         "order of a buyer who could take it")


def min_usd_error(v) -> str | None:
    """What is wrong with a config's `min_usd`, or None: a misspelt name would let smaller orders through unseen."""
    def amount(n) -> str | None:
        ok = not isinstance(n, bool) and isinstance(n, (int, float)) and 0 < n < 10**9
        return None if ok else f"{n!r} is no number of USD over 0"
    if not isinstance(v, dict):
        return amount(v)
    for kind, x in v.items():
        if kind not in ASSETS:
            return f"{kind!r} is no kind of trade ({', '.join(ASSETS)})"
        for asset, n in x.items() if isinstance(x, dict) else [(ASSETS[kind][0], x)]:
            odd = amount(n) if asset in ASSETS[kind] else f"{kind} has no {asset!r} ({', '.join(ASSETS[kind])})"
            if odd:
                return odd
    return None


def network_fee_fields(chain: str, token: str, kind: str) -> dict:
    """What an order records of its network fee, as it is priced net of it: `network_fee` (base units of the coin)
    and `network_fee_usd`; {} on a chain without one."""
    fee = network_fee(chain, token, kind)
    return {"network_fee": fee, "network_fee_usd": network_fee_usd6(chain, kind) / 10**6} if fee else {}


def order_refusal(chain: str, token: str, kind: str, rest: bool = False) -> str | None:
    """Why the gateway refuses a `kind` order in `token` on `chain` before anything is read, on a chain with a
    network fee (Tron): its own coin (TRX) is never swapped, and a sale there doesn't rest (a resting seller is
    matched as the filler, and no one pays it the network fee). None otherwise."""
    c = CHAIN_CONFIG.get(chain) or {}
    if is_tron(chain) and token == c.get("native"):
        return f"{token} pays for Tron's energy and is never swapped: the coin on {chain} is {', '.join(c['tokens'])}"
    if rest and network_fee_usd6(chain, "cash_out"):
        return f"a sale on {chain} can't rest: only a filler, paid the network fee, pays out there"
    return None


def energy_short(chain: str, kind: str, sun: int) -> str | None:
    """On Tron, why a filler holding `sun` can't pay the energy of a `kind` trade's transactions (less than the
    chain's `fill_trx` for it: their fee_limits and bandwidth), or None."""
    need = (CHAIN_CONFIG[chain].get("fill_trx") or {}).get(kind) if is_tron(chain) else None
    if not need or sun >= need * 10**6:
        return None
    return f"it holds {sun / 1e6:,.2f} TRX, and a {kind} trade's transactions may burn up to {need:g} TRX of energy"


def lock_trx(chain: str) -> float:
    """The TRX a customer's own approve and lock on a Tron chain may burn for energy (the chain's `lock_trx`: their
    simulated energy at the energy price, with a margin)."""
    return float(CHAIN_CONFIG[chain].get("lock_trx", 0))


def escrow(dep: dict, chain: str = "base") -> str:
    return dep["chains"][chain]["escrow"]


def symbol_of(dep: dict, address: str, chain: str = "base") -> str | None:
    return next((t for t, a in dep["chains"][chain]["tokens"].items() if a.lower() == address.lower()), None)


def balance(dep: dict, token: str, owner: str, chain: str = "base") -> int:
    """What `owner` holds of `token` on `chain`, in base units: the chain's own coin too (TRX in sun on Tron, where
    the deployment lists no TRX: it pays the energy and is never swapped)."""
    toks = dep["chains"][chain]["tokens"]
    addr = NATIVE if token not in toks and token == CHAIN_CONFIG[chain]["native"] else toks[token]
    if addr == NATIVE:
        return int(OUTSIDE[chain].rpc_result("eth_getBalance", [owner, "latest"]), 16)
    return OUTSIDE[chain].call(addr, "balanceOf(address)", (owner,), ("uint256",))


def base_lock_calls(dep: dict, token: str, hashlock: bytes, payee: str, amount: int, deadline: int,
                    chain: str = "base", owner: str | None = None) -> list:
    """The calls on `chain` that lock `amount` of `token` for `payee`: (to, signature, args, value in wei).
    With `owner` (the payer), an allowance that an approve without its lock left is set to 0 first: USDT, on
    Ethereum as on Tron, refuses to approve over one that is not zero. So it is when the allowance can't be read:
    setting it to 0 never fails."""
    addr, esc = dep["chains"][chain]["tokens"][token], escrow(dep, chain)
    lock = (esc, LOCK_SIG, (addr, b32(hashlock), payee, amount, deadline))
    if addr == NATIVE:
        return [(*lock, amount)]
    calls = [(addr, "approve(address,uint256)", (esc, amount), 0), (*lock, 0)]
    if owner:
        try:
            left = OUTSIDE[chain].call(addr, "allowance(address,address)", (owner, esc), ("uint256",))
        except NodeError:
            left = None
        if left != 0:
            calls.insert(0, (addr, "approve(address,uint256)", (esc, 0), 0))
    return calls


def new_secret() -> tuple[bytes, bytes]:
    """One side's secret and its hash (the hash is shared; the secret only once the trade is safe)."""
    s = secrets.token_bytes(32)
    return s, keccak(s)


def hash_of(secret: bytes) -> bytes:
    return keccak(secret)


def lock_hash(filler_hash: bytes, customer_hash: bytes) -> bytes:
    """The hash both locks of a trade are made under, from the two sides' hashes."""
    return keccak(b32(filler_hash) + b32(customer_hash))


def secrets_open(filler_secret: bytes, customer_secret: bytes) -> bytes:
    """The hash the two secrets open (HashEscrow.hashOf, HashPayIn.hashOf)."""
    return lock_hash(keccak(b32(filler_secret)), keccak(b32(customer_secret)))


# ---------- a customer's lock from a signed authorization (EIP-3009, as USDC has it) ----------

def signs_for(chain: str, token: str) -> bool:
    """Whether a customer can lock `token` on `chain` by signing (no transaction, no gas): the
    config lists the tokens with EIP-3009 there. Others it locks with its own transactions."""
    return token in CHAIN_CONFIG[chain].get("signed_tokens", [])


_domains: dict[tuple[str, str], tuple[str, str]] = {}


def token_domain(dep: dict, chain: str, token: str) -> dict:
    """The token's EIP-712 domain, read from the token (name and version)."""
    addr = dep["chains"][chain]["tokens"][token]
    if (chain, addr) not in _domains:
        ev = OUTSIDE[chain]
        name = ev.call(addr, "name()", (), ("string",))
        version = ev.call(addr, "version()", (), ("string",))
        if not name or not version:
            raise RuntimeError(f"{token} on {chain} gave no EIP-712 name and version")
        _domains[(chain, addr)] = (name, version)
    name, version = _domains[(chain, addr)]
    return {"name": name, "version": version, "chainId": CHAIN_CONFIG[chain]["chain_id"], "verifyingContract": addr}


def lock_nonce(hashlock: bytes, payee: str, deadline: int) -> bytes:
    """HashEscrow.lockNonce: the authorization's nonce names the lock it may make."""
    return keccak(encode(["bytes32", "address", "uint64"], [b32(hashlock), payee, deadline]))


def authorization(dep: dict, chain: str, token: str, payer: str, hashlock: bytes, payee: str, amount: int,
                  deadline: int, valid_before: int) -> dict:
    """The EIP-712 typed data a customer signs (eth_signTypedData_v4) to lock `amount` of `token` for
    `payee` under `hashlock` until `deadline`: a ReceiveWithAuthorization to the escrow, which only
    the escrow can carry out, and only as that lock."""
    return {
        "types": {
            "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                             {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
            "ReceiveWithAuthorization": [
                {"name": "from", "type": "address"}, {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"}, {"name": "validAfter", "type": "uint256"},
                {"name": "validBefore", "type": "uint256"}, {"name": "nonce", "type": "bytes32"}]},
        "primaryType": "ReceiveWithAuthorization",
        "domain": token_domain(dep, chain, token),
        "message": {"from": payer, "to": escrow(dep, chain), "value": int(amount), "validAfter": 0,
                    "validBefore": int(valid_before), "nonce": hx(lock_nonce(hashlock, payee, deadline))},
    }


def sign_authorization(acct, typed: dict) -> dict:
    """Signs the typed data with a local key: {"v", "r", "s"}."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    sig = Account.sign_message(encode_typed_data(full_message=typed), acct.key)
    return {"v": sig.v, "r": hx(sig.r.to_bytes(32, "big")), "s": hx(sig.s.to_bytes(32, "big"))}


def split_signature(signature: str) -> dict:
    """A 65-byte signature (0x r ‖ s ‖ v, as wallets give it) as {"v", "r", "s"}."""
    b = bytes.fromhex(signature[2:] if signature.startswith("0x") else signature)
    if len(b) != 65:
        raise ValueError("a signature is 65 bytes")
    v = b[64] if b[64] >= 27 else b[64] + 27
    return {"v": v, "r": hx(b[:32]), "s": hx(b[32:64])}


def authorization_signer(typed: dict, sig: dict) -> str:
    """The address that signed the typed data (lowercase)."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    r, s_ = int(sig["r"], 16), int(sig["s"], 16)
    return Account.recover_message(encode_typed_data(full_message=typed), vrs=(int(sig["v"]), r, s_)).lower()


def lock_with_authorization_call(dep: dict, chain: str, token: str, payer: str, hashlock: bytes, payee: str,
                                 amount: int, deadline: int, valid_before: int, sig: dict) -> tuple:
    """The call anyone sends to make the customer's lock from its signature: (to, signature, args)."""
    return (escrow(dep, chain), LOCK_WITH_AUTH,
            (dep["chains"][chain]["tokens"][token], payer, b32(hashlock), payee, amount, deadline, valid_before,
             int(sig["v"]), b32(sig["r"]), b32(sig["s"])))


def lock_id(locker: str, hashlock: bytes) -> bytes:
    """A HashPayIn lock's id on Bittensor."""
    return keccak(encode(["address", "bytes32"], [locker, b32(hashlock)]))


def escrow_id(payer: str, token: str, hashlock: bytes) -> bytes:
    """A HashEscrow lock's id: its payer, the token's address (NATIVE for the chain's own coin) and
    the hashlock, so no lock in another token can take it."""
    return keccak(encode(["address", "address", "bytes32"], [payer, token, b32(hashlock)]))


def token_address(dep: dict, chain: str, token: str) -> str:
    return dep["chains"][chain]["tokens"][token]


def _time(ev, chain: str) -> int:
    """The time of `chain` as the access `ev` says (chain_now)."""
    if is_tron(chain):
        return ev.latest_time()
    return int(ev.rpc_result("eth_getBlockByNumber", ["latest" if chain == "bittensor" else "pending", False])["timestamp"], 16)


def base_now(chain: str = "base") -> int:
    """The chain's time now: the pending block's timestamp. The latest block can be minutes old on a
    quiet chain (Arbitrum and anvil make blocks only for transactions), which would cut deadlines short.
    Tron has no pending block, and makes one every 3 s, busy or not: its latest block's time."""
    return _time(OUTSIDE[chain], chain)


def bt_now() -> int:
    return _time(BT, "bittensor")


def network_id() -> int:
    """The deployment's network: its Bittensor EVM's chain id (945 on testnet, 964 on mainnet), as
    its node reports it once checked (check_chains). A signed order names it, so an order signed
    for one network is refused on another."""
    return check_chains()["bittensor"]


ORDER_TTL_S = 900  # a signed order is good for this long (the gateway takes up to an hour)


def order_stamp() -> dict:
    """What every signed order carries besides its terms: the network it is for and when it lapses."""
    return {"network_id": network_id(), "expires": int(time.time()) + ORDER_TTL_S}


AUTH_CLOCK_SLACK_S = 60  # auth_slack_s at most
SIGN_MARGIN_S = 60  # sign_margin_s at most


def auth_slack_s() -> int:
    """How far a signed lock's valid_before (the chain's clock) may pass lock_by (the gateway's): for the two clocks,
    and never past the gateway's grace, so it lapses before the order ends."""
    return min(AUTH_CLOCK_SLACK_S, lock_grace_s())


def sign_margin_s(p: dict) -> int:
    """How long before the gateway's last moment for a signature (sign_by) the tools stop asking for one: a
    person's time in a wallet. A minute on mainnet, less on a network with short steps."""
    return min(SIGN_MARGIN_S, p["sign_s"] // 4)


def lock_valid_before(now: int, deadline: int, p: dict, lock_by: float | None = None) -> int:
    """Until when a buyer's signed lock is good: room for a person to sign (the gateway needs sign_s/2 left
    when it gets it), so twice sign_s when the gateway's deadline rule (take_left after valid_before) still
    holds, else sign_s; never past the award's `lock_by` (and the clocks' slack, which the gateway allows), so no
    one can send it once the order has ended."""
    long = now + 2 * p["sign_s"]
    vb = long if deadline - long >= p["take_left"] else now + p["sign_s"]
    return min(vb, int(lock_by) + auth_slack_s()) if lock_by else vb


def auth_min_s(p: dict) -> int:
    """The least time a buyer's signed lock must have left when the gateway gets it: the filler sends it at once,
    and needs a few blocks."""
    return p["sign_s"] // 2


def sign_by(o: dict) -> float:
    """The last moment (our clock) the gateway takes a buyer's signed lock for the award: auth_min_s before lock_by.
    One that comes later is refused; the first in an hour costs no strike (the gateway's _late_signature)."""
    return lock_window_end(o) - auth_min_s(plan(o))


def too_late_to_sign(o: dict, now: float | None = None) -> bool:
    """Whether the tools should no longer ask for a signature: within sign_margin_s (a person's time in a
    wallet) of sign_by."""
    return (time.time() if now is None else now) > sign_by(o) - sign_margin_s(plan(o))


def head_time(chain: str) -> int:
    """The timestamp of the chain's newest block (not its pending one): it stops while the chain is halted, or
    while the endpoint that answers lags behind."""
    if chain == "bittensor":
        return bt_now()
    return int(OUTSIDE[chain].rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)


def base_lock(dep: dict, lid: bytes, chain: str = "base", agree: bool = False) -> dict:
    """An escrow lock as the chain holds it; `agree`: as enough of the chain's endpoints give it
    alike (chain.agreed), for a fact a party moves money on."""
    pin = OUTSIDE[chain].sure_block() if agree else None  # every endpoint reads this block: one behind it errors

    def read(ev):
        return ev.call(escrow(dep, chain), "locks(bytes32)", (b32(lid),), BASE_LOCK, block=pin)
    r = agreed(chain, read) if agree else read(OUTSIDE[chain])
    if r is None:  # locks() never reverts: the node did not answer
        raise RuntimeError(f"could not read the lock on {chain}")
    payer, deadline, settled, payee, locked_at, token, claimed_at, amount, h = r
    if settled and not claimed_at and base_now(chain) <= deadline:
        # Settled with no claim, before its deadline: no refund can be (the escrow refunds only after the
        # deadline), so this is a claim seen before its block. Tron's nodes answer "latest" reads from the
        # state with the transactions they have taken in but not yet put in a block (claimed_at is still 0
        # there): seen on Nile, 1-2 s before the claim's block. Taken as not settled yet: read again.
        settled = False
    return {"exists": int(payer, 16) != 0, "payer": payer.lower(), "deadline": deadline, "settled": settled,
            "payee": payee.lower(), "locked_at": locked_at, "token": symbol_of(dep, token, chain),
            "token_address": token.lower(), "claimed_at": claimed_at, "amount": amount, "hashlock": h}


def base_locks(dep: dict, lids: list[bytes], chain: str = "base") -> list[dict]:
    """Many escrow locks in few batch requests (base_lock each, one chain time read for all); a lock the node did
    not answer for raises, as base_lock."""
    if not lids:
        return []
    got = OUTSIDE[chain].call_many([(escrow(dep, chain), "locks(bytes32)", (b32(i),), BASE_LOCK) for i in lids])
    now, out = None, []
    for r in got:
        if r is None:
            raise RuntimeError(f"could not read the locks on {chain}")
        payer, deadline, settled, payee, locked_at, token, claimed_at, amount, h = r
        if settled and not claimed_at:
            now = base_now(chain) if now is None else now
            settled = now > deadline  # as base_lock: a claim seen before its block is not settled yet
        out.append({"exists": int(payer, 16) != 0, "payer": payer.lower(), "deadline": deadline, "settled": settled,
                    "payee": payee.lower(), "locked_at": locked_at, "token": symbol_of(dep, token, chain),
                    "token_address": token.lower(), "claimed_at": claimed_at, "amount": amount, "hashlock": h})
    return out


def owed(dep: dict, lid: bytes, chain: str = "base") -> int:
    """What an escrow lock still owes: its payee, if the token refused it at the claim, or its
    payer, if refused at the refund."""
    return OUTSIDE[chain].call(escrow(dep, chain), "owed(bytes32)", (b32(lid),), ("uint256",)) or 0


BT_LOCK_KEYS = ("kind", "state", "netuid", "locker", "deadline", "amount", "min_gamma", "revealed_at", "locked_at",
                "hashlock", "coldkey", "hotkey", "stake_hotkey", "registration")


def _bt_fields(r) -> dict:
    if r is None:  # locks() never reverts: the node did not answer
        raise RuntimeError("could not read the lock on Bittensor")
    d = dict(zip(BT_LOCK_KEYS, r))
    d["kind"], d["state"], d["locker"] = KINDS.get(d["kind"]), STATES[d["state"]], d["locker"].lower()
    return d


def bt_lock(dep: dict, lid: bytes, agree: bool = False) -> dict:
    """A HashPayIn lock as the chain holds it; `agree`: as base_lock."""
    pin = BT.sure_block() if agree else None  # as base_lock

    def read(ev):
        return ev.call(dep["hashpayin"], "locks(bytes32)", (b32(lid),), BT_LOCK, block=pin)
    return _bt_fields(agreed("bittensor", read) if agree else read(BT))


def bt_locks(dep: dict, lids: list[bytes]) -> list[dict]:
    """Many HashPayIn locks in few batch requests (bt_lock each)."""
    return [_bt_fields(r) for r in BT.call_many([(dep["hashpayin"], "locks(bytes32)", (b32(i),), BT_LOCK) for i in lids])]


def pool_hotkey(dep: dict) -> bytes:
    """HashPayIn's own hotkey, where locked alpha waits. A seller moves its alpha there before a
    lock takes it. A refund or the plain fallback of alpha arrives there, staked for its
    recipient, who moves it with one moveStake (no pool trade)."""
    return BT.call(dep["hashpayin"], "poolHotkey()", (), ("bytes32",))


def min_alpha(netuid: int) -> int:
    """The least alpha (rao) to offer for one HashPayIn lock on `netuid`: worth MIN_ALPHA_VALUE at
    the pool price now, plus a quarter for the price to move before the lock (the contract refuses
    a lock worth less: TooSmall)."""
    price = BT.call(ALPHA, "getAlphaPrice(uint16)", (netuid,), ("uint256",))  # TAO per alpha, times 1e18
    if not price:
        raise RuntimeError("could not read the subnet's alpha price")
    return -(-MIN_ALPHA_VALUE * 5 * 10**18 // (4 * price))


def to_pool_calls(dep: dict, address: str, netuid: int, hotkey: bytes, amount: int) -> tuple[list, int]:
    """What a seller sends before locking `amount` of its alpha on `hotkey`: a lock takes alpha
    from HashPayIn's pool hotkey, so the seller moves it there first (same subnet: no pool trade),
    unless it holds enough there already (a move may round down a rao). Returns the calls
    (to, signature, args) and the alpha to lock."""
    pool = pool_hotkey(dep)
    if b32(hotkey) == pool:
        return [], amount
    have = stake_of(pool, mapped_account(address), netuid)
    if have >= amount - 1:
        return [], min(amount, have)
    return [(STAKING, MOVE_STAKE, (b32(hotkey), pool, netuid, netuid, amount))], amount - 1


def to_pool(send, dep: dict, address: str, netuid: int, hotkey: bytes, amount: int) -> int:
    """Moves the alpha to lock to the pool hotkey (see to_pool_calls) with `send(to, sig, args)`,
    and returns what a lock can take now: `amount`, or less if the move rounded down."""
    calls, _ = to_pool_calls(dep, address, netuid, hotkey, amount)
    for c in calls:
        send(*c)
    return min(amount, stake_of(pool_hotkey(dep), mapped_account(address), netuid))


def reclaim_alpha(acct, dep: dict, netuid: int, hotkey: bytes) -> dict | None:
    """Moves `acct`'s alpha on the pool hotkey to `hotkey`; None if it has none there."""
    pool = pool_hotkey(dep)
    amount = stake_of(pool, mapped_account(acct.address), netuid)
    if not amount:
        return None
    return BT.tx(acct, STAKING, MOVE_STAKE, (pool, b32(hotkey), netuid, netuid, amount))


def gamma_on(netuid: int) -> bool:
    """Whether Gamma can be minted on the subnet: on network-wide and on for the subnet."""
    return subnet_gamma_on(netuid)


def delivery_error(want: str, netuid: int, coldkey: bytes, hotkey: bytes | None) -> str | None:
    """Why a pay-in's delivery to (coldkey, hotkey) would fail, or None. A Gamma deposit's hotkey
    must be the coldkey's own or nobody's, and not hold another coldkey's deposit; alpha is staked
    on a registered hotkey. Checked before the order, so no one locks for a delivery that can't
    happen (it would wait for the plain fallback)."""
    if want == "tao" or hotkey is None:
        return None
    registered, owner = hotkey_owner(b32(hotkey))
    if want == "alpha":
        return None if registered else "the hotkey to stake on is not registered on Bittensor; leave it empty to stake on the subnet owner's hotkey"
    if registered and owner != b32(coldkey):
        return "the hotkey belongs to another coldkey: a Gamma deposit's hotkey must be yours, or a new one"
    d = gamma_deposit(netuid, b32(hotkey))
    if d["exists"] and d["coldkey"] != b32(coldkey):
        return "another coldkey's Gamma deposit is at this hotkey: use your own, or a new one"
    if not d["exists"] and gamma_deposit_count(b32(coldkey)) >= MAX_THIRD_PARTY_GAMMA_DEPOSITS:
        return (f"this coldkey holds {MAX_THIRD_PARTY_GAMMA_DEPOSITS} Gamma deposits, the most the chain lets others "
                "open for it: use the hotkey of one it has, or close an empty one")
    return None


def call_error(chain, to: str, sender: str, sig: str, args: tuple) -> str | None:
    """The error a call would revert with (eth_call), or None if it would succeed."""
    r = chain.rpc("eth_call", [{"from": sender, "to": to, "data": "0x" + calldata(sig, args).hex()}, "latest"])
    if "error" not in r:
        return None
    e = r["error"] if isinstance(r["error"], dict) else {"message": str(r["error"])}
    data = e.get("data") or ""
    data = str(data.get("data") or "" if isinstance(data, dict) else data)
    return ERRORS.get(data[:10], data[:10] or str(e.get("message") or "an error without a text"))


def revert_of(e) -> str | None:
    """What a JSON-RPC error of an eth_call says the call reverts with, or None if it is the node's own trouble (a rate
    limit, "header not found", a timeout), which says nothing about the call."""
    e = e if isinstance(e, dict) else {"message": e}
    data = e.get("data") or ""
    data = str(data.get("data") or "" if isinstance(data, dict) else data)
    if len(data) > 2 and data.startswith("0x"):
        return ERRORS.get(data[:10], data[:10])
    return (str(e.get("message") or "")[:120] or "reverted") if reverted(e) else None


def revert_error(chain, to: str, sender: str, sig: str, args: tuple) -> str | None:
    """As call_error, but only a revert is an answer: any other trouble of the node raises."""
    r = chain.rpc("eth_call", [{"from": sender, "to": to, "data": "0x" + calldata(sig, args).hex()}, "latest"])
    if "error" not in r:
        return None
    why = revert_of(r["error"])
    if why is None:
        raise NodeError(f"the node did not answer the call: {str(r['error'])[:120]}")
    return why


def call_errors(chain, sender: str, calls: list[tuple]) -> list[str | None]:
    """The error each call would revert with (eth_calls from `sender`, 100 to a batch request), or None where it would
    succeed. Each call is (to, sig, args). Only a revert is an error here: one with revert data, or a node's "execution
    reverted". Any other trouble (no answer, a rate limit, "header not found") raises, to be read again."""
    out: list[str | None] = []
    for start in range(0, len(calls), 100):
        part = calls[start:start + 100]
        got = chain.post([{"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [
            {"from": sender, "to": to, "data": "0x" + calldata(sig, args).hex()}, "latest"]}
            for i, (to, sig, args) in enumerate(part)])
        by = {r.get("id"): r for r in got if isinstance(r, dict)} if isinstance(got, list) else {}
        for i in range(len(part)):
            r = by.get(i) or {}
            if "result" in r:
                out.append(None)
                continue
            why = revert_of(r.get("error") or {})
            if why is None:
                raise NodeError("the node did not answer every call")
            out.append(why)
    return out


# Public RPCs refuse eth_getLogs over long block ranges, so logs are read in ranges of at most
# `log_chunk` blocks (per chain in the config), and never from before the contract's deployment. An endpoint that takes
# fewer has a limit of its own (the chain's `log_max`): it is asked for a longer range in pieces, only if no other answers,
# for at most LOG_PIECES of them, LOG_GAP_S apart. A catch-up over hours is not for such a node.
LOG_CHUNK = CONFIG.get("logs", {}).get("chunk", 2_000)
LOG_PIECES, LOG_GAP_S = 10, 0.5
LOG_NEAR = 100  # a log whose time is known is looked for in this many blocks first: every node that gives logs takes them


def _chain_config(chain: str) -> dict:
    return BT_CONFIG if chain == "bittensor" else CHAIN_CONFIG[chain]


def start_block(dep: dict, chain: str) -> int:
    """The block the chain's contract was deployed in: none of its logs is older."""
    return int((dep if chain == "bittensor" else dep["chains"][chain]).get("from_block", 0))


KEEPS_BLOCKS = 200  # how far back a main node with archive nodes behind it is trusted to give logs: Bittensor's
# public one keeps about 250 blocks, and answers "no logs" for older ones instead of an error
_newest: dict[str, tuple[float, int]] = {}  # chain -> (when read, its newest block), for that edge


def _edge(chain: str, ev) -> int:
    """The newest block whose logs are asked of the archive nodes. The chain's head is read every 10 minutes; in
    between it counts as moving on by a block every SLOT_S."""
    t, n = _newest.get(chain, (0.0, 0))
    if not 0 <= time.time() - t < 600:
        t, n = time.time(), ev.block_number()
        _newest[chain] = (t, n)
    return n + int((time.time() - t) / SLOT_S) - int(_chain_config(chain).get("keeps_blocks", KEEPS_BLOCKS))


def _get_logs(chain: str, address: str, topics: list, lo: int, hi: int, ev=None) -> list:
    """The logs in blocks lo..hi, from `ev` (one endpoint), by default the chain's main one; the blocks it may no longer
    keep from its archive nodes, if it has any (chain.Evm.past)."""
    ev, out = ev or evm(chain), []
    past = getattr(ev, "past", None)
    edge = _edge(chain, ev) if past else -1
    if lo <= edge:
        out = _ask_logs(past, address, topics, lo, min(hi, edge))
        lo = edge + 1
    return out + _ask_logs(ev, address, topics, lo, hi) if lo <= hi else out


def _ask_logs(ev, address: str, topics: list, lo: int, hi: int) -> list:
    """The logs in blocks lo..hi from `ev`, in one request, or in pieces from an endpoint that takes no more (LOG_PIECES)."""
    least = ev.log_least() if hasattr(ev, "log_least") else 0
    if not least or hi - lo < least:
        return _ask_once(ev, address, topics, lo, hi)
    if ev.log_range() is None and not (ev.log_small() and hi - lo < least * LOG_PIECES):  # one of its endpoints takes any range
        try:
            return _ask_once(ev, address, topics, lo, hi)
        except (RuntimeError, OSError, ValueError):
            if hi - lo >= least * LOG_PIECES:
                raise
    if hi - lo >= least * LOG_PIECES:
        raise NodeError(f"{hi - lo + 1} blocks of logs are too many for a node that takes {least}")
    out = []
    for a in range(lo, hi + 1, least):
        if a > lo:
            time.sleep(LOG_GAP_S)
        out += _ask_once(ev, address, topics, a, min(hi, a + least - 1))
    return out


def _ask_once(ev, address: str, topics: list, lo: int, hi: int) -> list:
    q = [{"address": address, "fromBlock": hex(lo), "toBlock": hex(hi), "topics": topics}]
    for i in range(6):
        r = ev.rpc("eth_getLogs", q)
        if "error" not in r:
            if not isinstance(r.get("result"), list):  # null is no answer, never "no logs"
                raise NodeError("eth_getLogs was answered with no list of logs")
            return r["result"]
        # A public RPC spreads calls over nodes: the one answering may be a block or two behind the
        # one that gave the head, or keep less history than the others. It refuses the range, so
        # ask again: another node, or the same one caught up, answers.
        if not any(m in str(r["error"]) for m in ("beyond current head", "pruned history")) or i == 5:
            raise RuntimeError(f"eth_getLogs: {r['error']}")
        time.sleep(1)


def logs(dep: dict, chain: str, topics: list, from_block: int | None = None, to_block: int | None = None) -> list:
    """Every log of the chain's contract that matches `topics`, oldest first, from `from_block`
    (by default the deployment's block) to `to_block` (by default the newest)."""
    lo = max(from_block or 0, start_block(dep, chain))
    hi = evm(chain).block_number() if to_block is None else to_block
    n, out = _chain_config(chain).get("log_chunk", LOG_CHUNK), []
    while lo <= hi:
        out += _get_logs(chain, contract(dep, chain), topics, lo, min(hi, lo + n - 1))
        lo += n
    return out


LOOKBACK_CHUNKS = 20  # a search with no floor of its own goes this many log_chunks back, never through all the history
FIND_CHUNKS = 20  # an event is looked for in at most this many log_chunks from its time on
PACE_S = 3600  # a chain's pace (seconds a block) is measured again after this
_pace: dict[str, tuple[float, float]] = {}  # chain -> (when measured, seconds a block over its last log_chunk blocks)


SLOT_S = 12.0  # Bittensor makes no block sooner than this after the last one (a local chain may: its pace is measured)
PACE_BLOCKS = 150  # its pace is measured over this many blocks: its main node keeps only about 250


def _block_before(chain: str, since: int, ev, n: int, near: int | None = None) -> tuple[int, int]:
    """(a block of `chain` made before `since`, or close before it; the chain's newest block). `near` (default `n`): about how
    many blocks before it, at most. One read for a moment within the last near / 2 blocks (on Bittensor, the last day), a few
    more for an older one, whatever the chain's pace was then. A block the node doesn't have is no error: the place is then
    worked out from the pace."""
    near = min(near or n, n)

    def made(k: int) -> int | None:
        try:
            b = ev.rpc_result("eth_getBlockByNumber", [hex(k), False])
        except NodeError:
            return None
        return int(b["timestamp"], 16) if b else None
    b = ev.rpc_result("eth_getBlockByNumber", ["latest", False])
    if not b:
        raise NodeError(f"{chain}: the node gave no newest block")
    head, now = int(b["number"], 16), int(b["timestamp"], 16)
    bt = chain == "bittensor"
    t, pace = _pace.get(chain, (0.0, 0.0))
    if time.time() - t > PACE_S and head:
        back = min(n, head, PACE_BLOCKS if bt else n)
        then = made(head - back)
        if then is not None:
            pace = max((now - then) / back, 0.01)
            _pace[chain] = (time.time(), pace)
        elif not pace and not bt:
            raise NodeError(f"{chain}: the node has no block {head - back}: its pace can't be told yet")
    if bt:  # never past the event: the blocks since then are at most the slots, also if some were missed
        low = max(0, head - int(max(0, now - since) / min(pace or SLOT_S, SLOT_S) * 1.02) - 10)
        if head - low <= (FIND_CHUNKS - 1) * n:
            return low, head
    else:
        ago = max(0, now - since) / (pace or 1)  # blocks, at today's pace
        if ago <= near / 2:
            return max(0, head - near + 1), head
        low = max(0, head - int(ago) - near // 2)
    after, before, k = (head, now), None, low
    for i in range(24):  # narrowed from both sides: `before` is made before that moment, `after` is not
        k = max(1, k)
        when = made(k)
        if when is None:  # no node here keeps it
            break
        if when < since:
            before = (k, when)
        else:
            after = (k, when)
        if not before and k == 1:
            return 0, head
        if not before:  # the chain was faster then: further back, a little first
            k = head - int((head - k) * (1.1 if i < 2 else 1.5)) - near // 2
            continue
        wide = after[0] - before[0]
        ahead = wide * (since - before[1]) / max(after[1] - before[1], 1)
        if wide <= near or ahead <= near and wide <= (FIND_CHUNKS - 1) * n:  # what find_log reads from there reaches `after`
            break
        k = before[0] + min(wide - 1, 2 * near if ahead <= near else wide // 2 if i % 3 == 2 else max(1, int(ahead) - near // 2))
    return before[0] if before else low, head


def block_time(chain: str, n: int) -> int:
    """When block `n` was made; on Bittensor, about when, if no node that answers keeps it any more."""
    b = None
    with contextlib.suppress(NodeError):
        b = evm(chain).rpc_result("eth_getBlockByNumber", [hex(n), False])
    if b:
        return int(b["timestamp"], 16)
    b = evm(chain).rpc_result("eth_getBlockByNumber", ["latest", False])
    back = int(b["number"], 16) - n
    if chain != "bittensor" or back < PACE_BLOCKS:  # not there yet on this node: asked again
        raise NodeError(f"{chain}: the node has no block {n}")
    return int(b["timestamp"], 16) - int(back * SLOT_S)


def find_log(dep: dict, chain: str, topics: list, since: int, ev=None) -> dict | None:
    """The first log of the chain's contract that matches `topics` (an event a lock has once), made at the chain's time
    `since` or after it: searched from there on, so it takes as few reads for an old event as for a new one; LOG_NEAR blocks
    first, which a small node takes too, then longer and longer ranges. None if it is not there (yet): a lock's state may be
    seen a moment before its event, so ask again later."""
    ev = ev or evm(chain)
    n = _chain_config(chain).get("log_chunk", LOG_CHUNK)
    size = min(LOG_NEAR, n)
    lo, head = _block_before(chain, int(since), ev, n, size)
    lo = max(lo, start_block(dep, chain))
    end = lo + FIND_CHUNKS * n
    while lo <= min(head, end):
        got = _get_logs(chain, contract(dep, chain), topics, lo, min(head, lo + size - 1), ev)
        if got:
            return got[0]
        lo, size = lo + size, min(n, 4 * size)
    return None


def last_log(dep: dict, chain: str, topics: list, from_block: int | None = None, ev=None) -> dict | None:
    """The newest log of the chain's contract that matches `topics` (a lock's events),
    searched from the newest block back to `from_block`, by default `log_lookback` blocks (the chain's
    config), or LOOKBACK_CHUNKS ranges. `ev`: one endpoint to ask, by default the chain's main one. Where
    the event's time is known, find_log finds it however old it is."""
    ev = ev or evm(chain)
    hi, cfg = ev.block_number(), _chain_config(chain)
    n = cfg.get("log_chunk", LOG_CHUNK)
    floor = from_block if from_block is not None else hi - cfg.get("log_lookback", LOOKBACK_CHUNKS * n)
    floor = max(floor, start_block(dep, chain))
    while hi >= floor:
        got = _get_logs(chain, contract(dep, chain), topics, max(floor, hi - n + 1), hi, ev)
        if got:
            return got[-1]
        hi -= n
    return None


def _log(dep: dict, chain: str, topics: list, from_block: int | None, since: int | None, ev=None) -> dict | None:
    return find_log(dep, chain, topics, since, ev) if since else last_log(dep, chain, topics, from_block, ev)


SURE_S = 60  # an event the lock's state speaks of, not found on the main node this long after it: the others are asked


def _sure_log(dep: dict, chain: str, topics: list, from_block: int | None, since: int | None) -> dict | None:
    """The log of something the chain's state says has happened. A node that has "no such log" then is wrong, or a moment
    behind: once it can't be that, the chain's other endpoints are asked, one after the other."""
    lg = _log(dep, chain, topics, from_block, since)
    if lg or len(endpoints(chain)) < 2 or since and chain_now(chain) - since < SURE_S:
        return lg
    for url in endpoints(chain)[1:]:
        with contextlib.suppress(RuntimeError, OSError, ValueError):  # this one can't say
            lg = _log(dep, chain, topics, from_block, since, _peer(chain, url))
            if lg:
                return lg
    return None


def revealed_secrets(dep: dict, lid: bytes, from_block: int | None = None, since: int | None = None) \
        -> tuple[bytes, bytes] | None:
    """The two secrets a Bittensor lock was revealed with, read from the chain (None if not revealed). `since`: the
    lock's revealed_at."""
    lg = _sure_log(dep, "bittensor", [REVEALED, hx(b32(lid))], from_block, since)
    return tuple(decode(["bytes32", "bytes32"], bytes.fromhex(lg["data"][2:]))) if lg else None


def delivery(dep: dict, lid: bytes, from_block: int | None = None, since: int | None = None) -> dict | None:
    """A Bittensor lock's delivery, read from the chain: amount, whether plain, block, transaction (None if not there
    yet). `since`: the lock's revealed_at. Read the lock's state first, and this only once it says delivered."""
    lg = _sure_log(dep, "bittensor", [DELIVERED_BT, hx(b32(lid))], from_block, since)
    if not lg:
        return None
    data = bytes.fromhex(lg["data"][2:])
    return {"out": int.from_bytes(data[:32], "big"), "plain": bool(data[63]), "block": int(lg["blockNumber"], 16),
            "tx": lg.get("transactionHash")}


def delivery_events(tx: str, lid: bytes) -> dict:
    """What else the transaction that delivered a Bittensor lock says of it: {"paid_in_tao": an alpha lock whose subnet
    was dissolved, "sent_to": the coldkey its owner sent it to (sendTo), or None}."""
    out, rc = {"paid_in_tao": False, "sent_to": None}, BT.receipt(tx, old=True)
    if not rc:
        raise RuntimeError(f"no receipt of {tx} yet")
    for lg in rc.get("logs") or []:
        if len(lg["topics"]) > 1 and lg["topics"][1].lower() == hx(b32(lid)):
            if lg["topics"][0].lower() == PAID_IN_TAO:
                out["paid_in_tao"] = True
            elif lg["topics"][0].lower() == SENT_TO:
                out["sent_to"] = "0x" + lg["data"][2:66]
    return out


def claimed_secrets(dep: dict, lid: bytes, chain: str = "base", from_block: int | None = None,
                    since: int | None = None) -> tuple[bytes, bytes] | None:
    """The two secrets a claim on `chain` published (None if not claimed). `since`: the lock's claimed_at."""
    lg = _sure_log(dep, chain, [CLAIMED, hx(b32(lid))], from_block, since)
    if not lg:
        return None
    return tuple(decode(["uint128", "uint128", "bytes32", "bytes32"], bytes.fromhex(lg["data"][2:]))[2:])


# ---------- checks a party makes before acting ----------

class NotFinal(str):
    """Why a party does not lock: the customer's lock could not be shown to be final in time."""


class NotYet(str):
    """An error of a party's check that may pass soon: the lock is not there (yet) on enough endpoints,
    or they do not answer alike. `settle` asks again until the step's time is up."""


def settle(check, timeout: float, every: float = 1.0) -> str | None:
    """`check()` (a check_base_lock / check_bt_lock call) until it gives None or an error that will not
    pass (a lock with wrong terms), at most `timeout` seconds for a NotYet; then its last error."""
    end = time.time() + timeout
    while True:
        err = check()
        if not isinstance(err, NotYet) or time.time() + every >= end:
            return err
        time.sleep(every)


def lock_by_time(cur: dict | None, p: dict) -> float | None:
    """The time the other side must start locking by, if the gateway holds the order in `locked`:
    when it went to `locked` (its history) plus the plan's lock_by, less one step for the lock
    transactions themselves. None if the order is not (or no longer) `locked`."""
    if not cur or cur.get("status") != "locked":
        return None
    t = next((h["t"] for h in reversed(cur.get("history") or []) if h.get("status") == "locked"), None)
    return None if t is None else t + p["lock_by"] - p["step"]


def checked_in_time(check, dep: dict, chain: str, lid: bytes, p: dict, order_fn, what: str,
                    took_lock=None, cap=None) -> str | None:
    """What a filler (or a matched seller) does before its first lock transaction: `check` until it
    passes, the customer's lock `lid` on `chain` final, `check` again, each using only the time left
    until the lock-by time (lock_by_time), none after it. `order_fn()` reads the gateway's order.
    `took_lock(wait_s)`: first waits for the gateway to hold the order `locked` (its error text if
    not); `cap()`: the most seconds the customer's lock leaves for all this. None if it is clear to
    lock now, else why not: it never locks late, because the gateway ends the order at lock_by, and
    a lock after that would sit until its own deadline."""
    if took_lock:
        err = took_lock(cap() if cap else p["step"])
        if err:
            return err
    by = wait(lambda: lock_by_time(order_fn(), p), p["step"], 1.0)
    if not by:
        return "the gateway does not hold the order in locked"

    def left() -> float:
        return min(by - time.time(), cap()) if cap else by - time.time()
    err = settle(check, min(p["step"], left()))
    if not err and not wait_final(dep, chain, lid, max(0.0, left())):
        err = NotFinal(f"{what} is not final in time")
    err = err or settle(check, min(p["step"], left()))  # again once final: a reorg could change the terms
    if err:
        return err
    if time.time() >= by or lock_by_time(order_fn(), p) is None:  # right before the lock
        return "too late to lock: the gateway's lock-by time has passed, or the order is no longer locked"
    return None


def check_base_lock(dep: dict, lid: bytes, payee: str, token: str, amount: int, hashlock: bytes, min_left_s: int,
                    settled_ok: bool = False, chain: str = "base", min_deadline: int | None = None,
                    max_left_s: int | None = None) -> str | None:
    """None if the Base lock pays `payee` exactly `amount` of `token` under `hashlock` and is open for at
    least `min_left_s` more seconds (and until at least `min_deadline`, if given: a filler's lock
    must outlive the customer's); otherwise what is wrong. An observer (the gateway) passes
    settled_ok: a lock already claimed or refunded is then checked for its terms only. With
    `max_left_s`, a deadline further off than that is refused: locking against it would tie up
    our own lock as long (plan's max_customer_left). A party (no settled_ok) acts on it, so the
    lock is read as the chain's endpoints agree (chain.agreed), all at one block (so one that has not
    reached it gives no answer); no lock yet, or no agreement, is a NotYet error (see `settle`)."""
    try:
        lk = base_lock(dep, lid, chain, agree=not settled_ok)
    except (Disagreement, RuntimeError, OSError, ValueError) as e:  # also a failed pin read: not yet
        if settled_ok:
            raise
        return NotYet(f"the {chain} endpoints did not agree about the lock: {e}")
    if not lk["exists"]:
        return f"no such lock on {chain}" if settled_ok else NotYet(f"no such lock on {chain} yet")
    if lk["settled"] and not settled_ok:
        return "the Base lock is already settled"
    if lk["payee"] != payee.lower():
        return "the Base lock pays someone else"
    if lk["token"] != token or lk["amount"] != amount:
        return f"the Base lock holds {lk['amount']} {lk['token']}, not {amount} {token}"
    if lk["hashlock"] != b32(hashlock):
        return "the Base lock uses another hash"
    if not lk["settled"] and lk["deadline"] < base_now(chain) + min_left_s:
        return "the Base lock's deadline is too close"
    if min_deadline is not None and lk["deadline"] < min_deadline:
        return f"the {chain} lock ends too soon after the customer's"
    if max_left_s is not None and not lk["settled"] and lk["deadline"] > base_now(chain) + max_left_s:
        return f"the {chain} lock's deadline is too far off"
    return None


def check_bt_lock(dep: dict, lid: bytes, want: dict, min_left_s: int, min_deadline: int | None = None,
                  progressed_ok: bool = False, max_left_s: int | None = None, cushion_bps: int = 0) -> str | None:
    """None if the Bittensor lock is open, under the right hash, delivers what `want` describes
    and is open for at least `min_left_s` more seconds (and until at least `min_deadline`, if
    given: a filler's lock must outlive the customer's).
    `want`: kind, netuid, coldkey, hashlock, and as the kind needs: hotkey, stake_hotkey,
    min_amount, min_gamma. An observer passes progressed_ok: a lock already revealed or
    delivered is then checked for its terms only. `max_left_s`: as for check_base_lock. A party
    reads the lock as the endpoints agree, as check_base_lock.
    A Gamma lock must mint its promised Gamma at today's price, with `cushion_bps` to spare. The
    price is checked last: PRICE_MOVED means every other term holds."""
    try:
        lk = bt_lock(dep, lid, agree=not progressed_ok)
    except (Disagreement, RuntimeError, OSError, ValueError) as e:
        if progressed_ok:
            raise
        return NotYet(f"the Bittensor endpoints did not agree about the lock: {e}")
    moved_on = progressed_ok and lk["state"] in ("revealed", "delivered")
    if lk["state"] == "none" and not progressed_ok:
        return NotYet("no Bittensor lock yet")
    if lk["state"] != "locked" and not moved_on:
        return f"the Bittensor lock is {lk['state']}"
    if lk["kind"] != want["kind"]:
        return f"the Bittensor lock is {lk['kind']}, not {want['kind']}"
    if lk["hashlock"] != b32(want["hashlock"]):
        return "the Bittensor lock uses another hash"
    if lk["coldkey"] != b32(want["coldkey"]):
        return "the Bittensor lock delivers to another coldkey"
    if want["kind"] != "tao" and lk["netuid"] != want["netuid"]:
        return "the Bittensor lock is for another subnet"
    if want["kind"] in ("tao_to_gamma", "alpha_to_gamma"):
        if lk["hotkey"] != b32(want["hotkey"]):
            return "the Bittensor lock delivers to another deposit"
        if lk["min_gamma"] < int(want["min_gamma"]):
            return "the Bittensor lock promises less Gamma than agreed"
    if want["kind"] in ("alpha", "alpha_to_gamma") and lk["stake_hotkey"] != b32(want["stake_hotkey"]):
        return "the Bittensor lock's alpha is on another hotkey"
    if lk["amount"] < int(want.get("min_amount", 0)):
        return "the Bittensor lock holds less than agreed"
    if not moved_on and lk["deadline"] < bt_now() + min_left_s:
        return "the Bittensor lock's deadline is too close"
    if min_deadline is not None and lk["deadline"] < min_deadline:
        return "the Bittensor lock ends too soon after the customer's"
    if max_left_s is not None and not moved_on and lk["deadline"] > bt_now() + max_left_s:
        return "the Bittensor lock's deadline is too far off"
    if not moved_on and want["kind"] in ("tao_to_gamma", "alpha_to_gamma"):
        # What it locked must mint the promised Gamma at today's price, or the buyer would get
        # plain TAO or alpha after the fallback delay instead.
        sim = (sim_mint_gamma if want["kind"] == "tao_to_gamma" else sim_mint_gamma_with_stake)(lk["netuid"], lk["amount"])
        if not sim or sim[2] * 10_000 < lk["min_gamma"] * (10_000 + cushion_bps):
            return PRICE_MOVED + (f" with {cushion_bps / 100:g}% to spare" if cushion_bps else "")
    return None


PRICE_MOVED = "what the Bittensor lock holds would not mint the promised Gamma now"


def want_bt(o: dict) -> dict:
    """What the Bittensor lock of an awarded gateway order must be, for check_bt_lock."""
    a = o["award"]
    if o["kind"] == "cash_out" and o.get("asset") == "tao":
        return {"kind": "tao", "coldkey": a["deliver_to"], "hashlock": o["hashlock"], "min_amount": o["tao"]}
    if o["kind"] == "cash_out":
        return {"kind": "alpha", "netuid": o["netuid"], "coldkey": a["deliver_to"], "stake_hotkey": o["stake_hotkey"],
                "hashlock": o["hashlock"], "min_amount": o["alpha"] - 1}
    w = {"kind": a["lock_kind"], "netuid": o["netuid"], "coldkey": o["coldkey"], "hashlock": o["hashlock"]}
    if a["lock_kind"] in ("tao_to_gamma", "alpha_to_gamma"):
        w.update(hotkey=o["hotkey"], min_gamma=a["out"])
    if a["lock_kind"] == "alpha_to_gamma":
        w["stake_hotkey"] = a.get("stake_hotkey") or ""
    if a["lock_kind"] == "alpha":
        w.update(stake_hotkey=a.get("stake_hotkey") or o["hotkey"], min_amount=a["out"] - 1)  # stake moves may round down 1 rao
    if a["lock_kind"] == "tao":
        w["min_amount"] = a["out"]
    return w


def wait(fn, timeout: float, every: float = 0.5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            r = fn()
        except (RuntimeError, OSError, ValueError):  # a read that failed (a busy public node): not yet, ask again
            r = None
        if r:
            return r
        time.sleep(every)
    return None


# ---------- the two legs of a trade, deadlines, finality ----------
#
# Each trade has the customer's lock on chain A and the other side's (the counter lock) on chain B:
# a pay-in locks the coin on the outside chain (A) and TAO or alpha on Bittensor (B); a cash-out the
# other way round. Order: the customer locks on A; the filler, once that lock is final, locks on B
# for longer; the customer, once that lock is final and right, hands over its secret; the filler
# takes A with both secrets (publishing them), then completes B for the customer, as anyone may.

KIND_IDS = {v: k for k, v in KINDS.items()}


def evm(chain: str):
    return BT if chain == "bittensor" else OUTSIDE[chain]


def contract(dep: dict, chain: str) -> str:
    return dep["hashpayin"] if chain == "bittensor" else escrow(dep, chain)


def chain_now(chain: str) -> int:
    return bt_now() if chain == "bittensor" else base_now(chain)


def sure_now(chain: str, early: bool = False) -> int:
    """chain_now as the middle one of the chain's endpoints says it, for the last moment at which our secret may leave, which no
    one node may move. Of two, the later (nothing is sent too late), or `early` the earlier: once a node has the secrets, no
    one node may stop us by a time in the future."""
    t = sorted(evm(chain).everyone(lambda ev: _time(ev, chain)))
    return t[(len(t) - early) // 2]


def clock() -> float:
    return time.time()


def _config_timing(chain: str) -> dict:
    """The config's "timing", with that chain's own "timing" over it."""
    own = BT_CONFIG.get("timing", {}) if chain == "bittensor" else CHAIN_CONFIG[chain].get("timing", {})
    return {**TIMING, **own}


_node_ids: dict[str, int] = {}
# The services keep it off: they refuse to start until every node answers (systemd restarts them), so no thread of
# theirs meets a SystemExit later.
LENIENT_NODES = False


def check_chains(chain: str | None = None) -> dict[str, int]:
    """Each chain's id as its node reports it (eth_chainId), read once: the config's chains must be the chains their
    nodes are, each margin_s at least the least for the chain its node is (margins.chain_problems, which fails
    closed), and each finality setting safe for it (check_finality: a mainnet node gets the mainnet rules). Refuses to
    go on otherwise, or if Bittensor's node (or the node of `chain`, when one is named) can't be read. With
    LENIENT_NODES, an outside chain's node that can't be read blocks only that chain: it is left out and read again on
    the next call; the services refuse to go on instead, as any unreadable node did before. The deployment and every
    timing go through it, so no service trades unchecked."""
    def node_id(name: str, ev) -> int:
        try:
            return int(ev.rpc_result("eth_chainId", []), 16)
        except Exception as e:
            raise SystemExit(f"{name}: can't read its chain id from its node ({e}): not trading on it") from e

    def problems(c: str | None, i: int | None) -> list[str]:
        outside = {c: (CHAIN_CONFIG[c].get("chain_id"), i, _config_timing(c)["margin_s"])} if c else {}
        return M.chain_problems((bittensor_chain_id(CONFIG), _node_ids["bittensor"],
                                 _config_timing("bittensor")["margin_s"]), outside)

    if M.name_problems(OUTSIDE):
        raise SystemExit("; ".join(M.name_problems(OUTSIDE)))
    if "bittensor" not in _node_ids:
        bt = node_id("bittensor", BT)
        _node_ids["bittensor"] = bt
        bad = problems(None, None)
        if not bad:
            try:
                check_finality({"bittensor": bt})
            except SystemExit as e:
                bad = [str(e)]
        if bad:
            del _node_ids["bittensor"]
            raise SystemExit("; ".join(bad))
        BT.checked_chain_id = bt
    for c in (list(OUTSIDE) if chain is None else [chain] if chain in OUTSIDE else []):
        if c in _node_ids:
            continue
        try:
            i = node_id(c, OUTSIDE[c])
        except SystemExit:
            if chain == c or not LENIENT_NODES:
                raise
            continue
        bad = problems(c, i)
        if bad:
            raise SystemExit("; ".join(bad))
        check_finality({c: i})
        # Every transaction from here on is signed only for the chain checked (chain.Evm.send).
        OUTSIDE[c].checked_chain_id = i
        _node_ids[c] = i
    return _node_ids


def timing(chain: str) -> dict:
    """Seconds for locks on `chain` ("bittensor" or an outside chain): the config's "timing", with
    that chain's own "timing" over it, once the chains are checked against their nodes."""
    check_chains(chain)
    return _config_timing(chain)


def plan(o: dict) -> dict:
    """Chains and times of an order's two legs.

    sign_s         a signed authorization is good for this long: the filler sends it at once
    lock_by        the filler must lock B within this of the customer's lock on A being final
    release        the customer hands over its secret within this of the filler's lock being final
    claim          the filler takes A within this of the customer's secret
    late           no claim or reveal of the customer's lock is sent in its last `late` seconds: one
                   mined after the deadline would show both secrets while the customer can refund
    release_cut    the customer's secret is taken only while its lock has this left: the filler's
                   claim time, before `late`
    fill_left      the least the customer's lock must have left when the filler locks against it:
                   B's finality (a step), the customer's release window, then release_cut
    take_left      the least it must have left when it is first seen locked (the gateway's check,
                   and the latest a signed lock may be sent): A's finality (a step), lock_by, fill_left
    customer_life  the customer's lock lasts this from when it is made (or signed): take_left, and
                   a step, lock_by and safe to sign, send (a wallet may take several transactions)
                   and be seen by the gateway
    margin         the filler's lock lasts at least this past the customer's: once the filler takes
                   A (publishing both secrets, at the latest at A's deadline), anyone has this long
                   to complete B for the customer, through halts of chain B (margins.py)
    max_customer_left  the furthest a customer's lock may end, counted when it is checked: a
                   filler locks no longer than it needs to against it
    """
    return _plan(o, timing)


def _plan(o: dict, timing_of) -> dict:
    a_chain, b_chain = (o["chain"], "bittensor") if o["kind"] == "pay_in" else ("bittensor", o["chain"])
    ta, tb, step = timing_of(a_chain), timing_of(b_chain), TIMING["step_s"]
    lock_by, release, claim, late = 3 * step, tb["window_s"], ta["claim_s"], ta["safe_s"]
    fill_left = step + release + claim + late
    take_left = step + lock_by + fill_left
    life = take_left + step + lock_by + tb["safe_s"]  # slack to sign, send (several transactions) and be seen
    return {"a": a_chain, "b": b_chain, "step": step, "sign_s": step, "lock_by": lock_by, "release": release,
            "claim": claim, "late": late, "release_cut": claim + late, "fill_left": fill_left,
            "take_left": take_left, "customer_life": life, "max_customer_left": life + 2 * step,
            "margin": tb["margin_s"], "safe": tb["safe_s"]}


def _longest_locks() -> dict[str, int]:
    """The longest each kind of trade may ask a lock to last, on either chain: the customer's own
    lock at its furthest (max_customer_left), and the filler's counter lock (that, plus the margin
    and a little: counter_deadline). Every contract refuses a lock over its MAX_LIFE."""
    out = {}
    for c in CHAIN_CONFIG:
        for kind, what in (("pay_in", f"a pay-in from {c}"), ("cash_out", f"a cash-out to {c}")):
            p = _plan({"kind": kind, "chain": c}, _config_timing)
            out[f"{what}: the customer's lock on {p['a']}"] = p["max_customer_left"]
            out[f"{what}: the counter lock on {p['b']}"] = p["max_customer_left"] + p["margin"] + p["safe"]
    return out


def longest_lock_s(chain: str) -> int:
    """The longest any lock of a trade on `chain` ("bittensor" or an outside chain) is asked to last, counted
    from when it is made: a customer's lock at its furthest (max_customer_left), or a counter lock (the
    customer's at its furthest, the margin and a little). A lock that ends later is no trade of the services."""
    if chain == "bittensor":
        return max((s for what, s in _longest_locks().items() if what.endswith(" on bittensor")), default=0)
    pay_in = _plan({"kind": "pay_in", "chain": chain}, _config_timing)
    sale = _plan({"kind": "cash_out", "chain": chain}, _config_timing)
    return max(pay_in["max_customer_left"], sale["max_customer_left"] + sale["margin"] + sale["safe"])


if _bad := M.name_problems(CHAIN_CONFIG) or M.life_problems(_longest_locks()):
    raise SystemExit("; ".join(_bad))  # a config that names a chain bittensor, or asks too long a lock, does not start


def lock_window_end(o: dict) -> float:
    """When the gateway stops waiting for the customer's lock of an awarded order: the award's `lock_by` (the
    award time and the gateway's lock window, gateway.lock_window_s), or from a gateway that does not say it, the
    award time and the plan's lock_by (three steps: the window such a gateway keeps)."""
    a = o["award"]
    return a.get("lock_by") or a.get("awarded_at", time.time()) + plan(o)["lock_by"]


def lock_grace_s() -> int:
    """The gateway's grace after an award's lock_by before it ends the order for a lock that never came: a lock
    sent near the end is mined a few blocks later, and an endpoint may show it late. The customer's tools stop
    sending a lock this long before lock_by. `gateway.lock_grace_s`, else a quarter of the lock window, from 10
    to 120 s."""
    g = CONFIG.get("gateway") or {}
    w = g.get("lock_window_s")
    if g.get("lock_grace_s"):  # bounded: near the window, no time would be left to lock (setup_error: half at most)
        return max(5, min(int(g["lock_grace_s"]), int(w) // 2 if w else 600))
    return min(120, max(10, int(w) // 4)) if w else 120


def lock_wait_s(o: dict) -> float:
    """How long the winner of an award waits for the customer's lock from now: until the gateway's lock window ends
    (lock_window_end), its grace after it (lock_grace_s), and a minute more for a lock the gateway took at the
    very end."""
    return max(60.0, lock_window_end(o) - time.time() + lock_grace_s() + 60)


def lock_too_late(o: dict, now: float | None = None) -> bool:
    """Whether a customer's lock transaction is sent too late now: within lock_grace_s of the award's lock_by, it
    could be mined after the gateway has ended the order."""
    return (time.time() if now is None else now) > lock_window_end(o) - lock_grace_s()


def final_wait_s(p: dict, chain: str, lock: dict) -> float:
    """How long a filler (or a matched seller) waits for the customer's lock on `chain` to be final: while it still leaves the
    time its own lock needs (fill_left). The gateway counts its lock_by from when that lock is final. A node a block behind
    shows no lock, with a deadline of 0: then as long as the least that the gateway takes a lock with (take_left)."""
    left = lock["deadline"] - chain_now(chain) if lock["deadline"] else p["take_left"]
    return max(1.0, left - p["fill_left"])


def counter_deadline(o: dict, customer_deadline: int) -> int:
    """The deadline a filler gives its lock on B: the customer's on A plus the margin, and a little."""
    p = plan(o)
    return customer_deadline + p["margin"] + p["safe"]


def legs(dep: dict, o: dict) -> dict:
    """The customer's lock and the counter lock of an awarded order: chain, locker, id."""
    a, h, chain = o["award"], b32(o["hashlock"]), o["chain"]
    if o["kind"] == "pay_in":
        customer = {"chain": chain, "locker": o["buyer"]}
        counter = {"chain": "bittensor", "locker": a["locker"]}
    else:
        customer = {"chain": "bittensor", "locker": o["seller"]}
        counter = {"chain": chain, "locker": a["payer"]}
    for leg in (customer, counter):
        leg["id"] = lock_id(leg["locker"], h) if leg["chain"] == "bittensor" else \
            escrow_id(leg["locker"], token_address(dep, chain, o["token"]), h)
    return {"customer": customer, "counter": counter}


def usd_to_rao(usd6_: int) -> int:
    return usd6_ * RAO_PER_TAO * RAO_PER_TAO // (10**6 * prices.tao_usd())


def native_wei(chain: str, usd6_: int) -> int:
    """`usd6_` millionths of a dollar in wei of `chain`'s native coin (TAO on Bittensor), in whole gwei."""
    if chain == "bittensor":
        return max(usd_to_rao(usd6_), 1) * GWEI
    return max(from_usd6(CHAIN_CONFIG[chain]["native"], usd6_, chain) // GWEI, 1) * GWEI


NEW_ACCOUNT_GAS = 190_000  # what the first coin an address ever gets costs more under EIP-8037 (186,391 on Sepolia)


def has_code(chain: str, who: str) -> bool:
    """Whether an address has code: a contract, or a key's account that was given some (EIP-7702)."""
    return evm(chain).rpc_result("eth_getCode", [who, "latest"]) not in ("0x", "0x0", None)


def runs_code(chain: str, token: str, to: str) -> bool:
    """Whether paying `to` in `token` (an address) runs code `to` chose: it has some, and gets the chain's own coin."""
    return token.lower() == NATIVE and has_code(chain, to)


# A buyer's signed lock is sent and paid for by its filler. If the buyer's address has code, USDC asks that code whether the
# signature is right, with all the gas there is: it could burn any amount, say yes in a dry run and no in the transaction.
# So the gas of such a lock is capped a little over what it needs with a plain wallet's code (about 250,000; 965,000 under
# Glamsterdam's prices), and it is sent once. A plain address runs none.
SIGNED_LOCK_GAS = 2_000_000
SIGNED_LOCK_GAS_CODE, SIGNED_LOCK_GAS_CODE_DEAR = 450_000, 1_400_000
SIGNED_LOCK_GAS_MORE = {"arbitrum": 500_000}  # its gas counts the L1 data too, which grows with L1's price (as a keeper's caps)
SIGNED_LOCK_WAIT_S = 30  # before the next try of one that was mined and failed, doubled each time


def signed_lock_gas(chain: str, code: bool) -> int:
    """The most gas to send a buyer's signed lock with; `code`: its address has some."""
    if not code:
        return SIGNED_LOCK_GAS
    dear = "blockAccessListHash" in evm(chain).rpc_result("eth_getBlockByNumber", ["latest", False])  # Glamsterdam's blocks
    return (SIGNED_LOCK_GAS_CODE_DEAR if dear else SIGNED_LOCK_GAS_CODE) + SIGNED_LOCK_GAS_MORE.get(chain, 0)


def heavy_signature(chain: str, buyer: str, to: str, sender: str, sig: str, args: tuple) -> str | None:
    """Why a buyer's signed lock that would succeed now is still not sent, or None: the code of its address takes more gas
    than signed_lock_gas allows. A node's trouble raises."""
    if not has_code(chain, buyer):
        return None
    r = evm(chain).rpc("eth_call", [{"from": sender, "to": to, "data": "0x" + calldata(sig, args).hex(),
                                     "gas": hex(int(signed_lock_gas(chain, True) / GAS_MARGIN))}, "latest"])
    if "error" not in r:
        return None
    if not call_fails(r["error"]):
        raise NodeError(f"the node did not answer the call: {str(r['error'])[:120]}")
    return "the code of the buyer's address takes too much gas to check the signature: buy from an address with no code"


class SignedLock:
    """Sends a buyer's signed lock for `payee`, who fills its order. One that is mined and fails was paid for: the buyer can
    move its coin away just before it and back, or have its own code refuse it. So the next try waits longer each time,
    and there is none where the buyer's address has code."""

    def __init__(self, dep: dict, o: dict, payee: str, name: str):
        self.dep, self.o, self.payee, self.name = dep, o, payee, name
        self.failed, self.next, self.stopped = 0, 0.0, False

    def send(self, auth: dict, send) -> dict | None:
        """Its receipt if `send(to, sig, args, max_gas=…)` sent it now."""
        o, chain = self.o, self.o["chain"]
        if self.stopped or time.time() < self.next:
            return None
        code = has_code(chain, o["buyer"])
        to, sig, args = lock_with_authorization_call(self.dep, chain, o["token"], o["buyer"], b32(o["hashlock"]), self.payee,
                                                     o["amount"], auth["deadline"], auth["valid_before"], auth)
        try:
            rc = send(to, sig, args, max_gas=signed_lock_gas(chain, code))
        except GasCapped as e:
            self.stopped = True
            log(self.name, f"not sending the buyer's signed lock for {o['id']}: {e}")
            return None
        if rc and not rc["status_ok"]:
            self.failed += 1
            wait_s = SIGNED_LOCK_WAIT_S * 2 ** (self.failed - 1)
            self.next, self.stopped = time.time() + wait_s, code
            log(self.name, f"the buyer's signed lock for {o['id']} was mined and failed ({rc['transactionHash']}): "
                           + ("not sent again, since the buyer's address has code" if code else f"again in {wait_s} s at the soonest"))
        return rc


def takes_coin(dep: dict, chain: str, to: str, gas: int, amount: int) -> bool:
    """Whether `to` receives `amount` (base units) of the chain's own coin from the escrow for at most `gas` more than a
    plain address: a contract's code runs then, and may refuse it or take any gas, for nothing it would do with 0. The
    call is made as if the escrow held the amount (a state override). A node's trouble raises."""
    esc = escrow(dep, chain)
    limit = 21_000 + gas + (0 if runs_code(chain, NATIVE, to) else NEW_ACCOUNT_GAS)
    r = evm(chain).rpc("eth_call", [{"from": esc, "to": to, "value": hex(amount), "gas": hex(limit)}, "latest",
                                    {esc: {"balance": hex(amount + 10**18)}}])
    if "error" not in r:
        return True
    if not call_fails(r["error"]):
        raise NodeError(f"the node did not answer the call: {str(r['error'])[:120]}")
    return False


def try_send(acct, chain: str, to: str, sig: str, args: tuple, send_lock=None, **kw) -> dict | None:
    """Sends a call anyone may make (claim, reveal, deliver, refund, lockWithAuthorization) if it would
    succeed now, else None: someone else may have made it first. `kw`: send()'s limits (max_gas, cap_trx)."""
    from contextlib import nullcontext
    ev = evm(chain)
    with send_lock or nullcontext():
        if call_error(ev, to, acct.address, sig, args):
            return None
        try:
            return ev.tx(acct, to, sig, args, **kw)
        except RuntimeError as e:
            if done_by_another(e):
                return None
            raise


RESEND_S = 60  # a claim or reveal with no receipt this long is sent again in its place, at a higher fee
BUMP, MAX_BUMP = 1.25, 4.0  # each resend's fee: 1.25 times the last bump, at most 4 times the chain's price now


def _receipt_within(ev, info: dict, wait_s: float) -> dict | None:
    """The receipt of a transaction sent without waiting, if it comes within `wait_s` (on Tron: until the
    transaction lapses, since it can't land after its expiration), else None."""
    end = info["expiration"] + 30 if info.get("expiration") else time.time() + wait_s
    pause = 1.0
    while True:
        try:
            rc = ev.receipt(info["transactionHash"])
        except Exception:  # an answer that can't be read is none
            rc = None
        if rc or time.time() >= end:
            return rc
        time.sleep(pause)
        pause = min(pause * 1.5, 5)


def _waits(ev, address: str, info: dict) -> bool:
    """Whether two nodes still count a transaction of ours with no receipt. If not, they forgot it, and its nonce is free."""
    try:
        return ev.next_tx(address)[0] > info["nonce"]
    except Exception:  # can't tell: treated as still waiting in the pool
        return True


def take(acct, chain: str, to: str, sig: str, args: tuple, done, deadline: int, what: str, send_lock=None,
         name: str = "swap", on_mined=None) -> bool:
    """Sends a call that takes a customer's lock with both secrets (a filler's claim or reveal) until `done()` shows
    the lock taken, by us or by anyone, or its `deadline` is too near (the chain's safe_s: one mined later would
    publish the secrets for nothing). Once sent, both secrets are public and anyone can complete the other side for
    the customer, so it must land. One with no receipt in RESEND_S is sent again in its place (the same nonce) at a
    higher fee, for as long as it takes: each bump 1.25 times the last, never over MAX_BUMP times the chain's price
    now (a replacement that would pay more waits for the chain's price to rise; a halted chain's doesn't). One the
    nodes forgot is sent anew. Checked and sent under `send_lock`; receipts are awaited outside it. `on_mined(receipt)`
    hears of each that is mined.
    The node it is sent through has both secrets, and could keep the call from landing for the customer: after its
    deadline that takes its coins back, and ours with the secrets. So no word of one node ends or steers this. `done` must
    read the lock as two nodes agree on it: also for "taken already". Every node gets the transaction (Evm.send), and after
    each try that doesn't take the lock, whatever the reason, the next node is used. Whatever a node answers is at most a
    reason to look again: this ends when the lock is taken, or at its deadline. Nothing is sent first when the clock says
    it is too late: on a chain that stands still it would be mined after the deadline."""
    from contextlib import nullcontext
    evs, turn = evm(chain).each(), 0
    tron = chain != "bittensor" and is_tron(chain)  # no fee market, no nonces: a lapsed one is simply sent again
    late = timing(chain)["safe_s"]
    sent, bump, out = None, 1.0, []  # out: the transactions a node was handed
    told = False  # whether a node has both secrets: the dry run shows them too

    def seen() -> bool:
        try:
            return bool(done())
        except Exception:  # not read, or no two nodes say so: not taken as far as we know
            return False

    def over() -> bool:
        try:
            now = sure_now(chain, early=told)
        except Exception as e:  # no node says the time: the clock does
            log(name, f"{what} on {chain}: the chain's time can't be read ({str(e)[:120]})")
            now = clock()
        return now >= deadline - late or not out and clock() >= deadline - late
    while True:
        ev = evs[turn % len(evs)]
        if seen():
            return True
        if over():
            return seen()
        try:
            if sent:  # ours, not mined yet
                rc = _receipt_within(ev, sent, RESEND_S)
                if rc:
                    log(name, f"{what} on {chain}: {rc['transactionHash']} {'mined' if rc['status_ok'] else 'reverted'}, "
                              f"gas {rc['gas']}")
                    if on_mined:
                        on_mined(rc)
                    sent = None
                    if not wait(seen, 30, 2.0):  # longer than an endpoint a block behind takes
                        turn += 1
                    continue
                turn += 1
                ev = evs[turn % len(evs)]
                bump = min(bump * BUMP, MAX_BUMP)
                log(name, f"{what} on {chain}: no receipt for {sent['transactionHash']}; sending it again at a higher fee")
            told = True
            with send_lock or nullcontext():
                if call_error(ev, to, acct.address, sig, args):  # taken already (a keeper), or not now
                    info = None
                else:
                    info = ev.tx(acct, to, sig, args, wait=False, fee_bump=bump, replace=None if tron else sent, max_bump=MAX_BUMP,
                                 on_send=out.append)
        except AtCap:  # it waits at its price until the chain's price rises
            if not _waits(ev, acct.address, sent):
                sent = None
            continue
        except Replaced:  # the one it was to replace was mined first
            info, sent = None, None
        except Exception as e:  # whatever it was, and also "taken already": the next node is asked
            log(name, f"{what} on {chain} not sent: {type(e).__name__}: {str(e)[:200]}; trying the next node")
            time.sleep(5)
            turn += 1
            continue
        if info:
            sent = info
            log(name, f"sent {what} on {chain}: {info['transactionHash']}")
        elif not wait(seen, 15, 2.0):
            turn += 1


def finality(chain: str):
    """How a chain's block counts as final: a block tag ("finalized", "safe") or a number of
    confirmations. Anvil stands in with 0; Bittensor's EVM serves GRANDPA finality."""
    return BT_CONFIG.get("finality", "finalized") if chain == "bittensor" else CHAIN_CONFIG[chain].get("finality", 0)


# Finality settings, checked when any service starts (finality_error). Confirmations counted from
# one endpoint are not finality: a mainnet chain takes only a tag the chain itself finalizes by, and
# at least two endpoints that must agree (chain.agreed). A public test chain may count confirmations,
# but no fewer than MIN_CONFIRMATIONS; a chain on this machine (anvil) any number.
FINAL_TAGS = ("finalized", "safe")
MIN_CONFIRMATIONS = 3
MAINNET_CHAIN_IDS = MAINNETS  # chainids.py: the network guard's own list


def _local(url: str) -> bool:
    from urllib.parse import urlsplit
    return urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")


def finality_error(name: str, c: dict, mainnet: bool) -> str | None:
    """What is wrong with chain `name`'s finality setting (its config `c`: rpc, rpc_fallbacks,
    chain_id, finality, agree), or None. `mainnet`: the whole config is for mainnet."""
    f = c.get("finality", "finalized" if name == "bittensor" else 0)
    mainnet = mainnet or c.get("chain_id") in MAINNET_CHAIN_IDS
    if isinstance(f, str):
        if f not in FINAL_TAGS:
            return f"{name}: finality {f!r} is not one of {FINAL_TAGS} or a number of confirmations"
    elif isinstance(f, bool) or not isinstance(f, int) or f < 0:
        return f"{name}: finality must be one of {FINAL_TAGS} or a number of confirmations, not {f!r}"
    elif name == "bittensor" or mainnet:
        return (f"{name}: finality must be a tag the chain finalizes by ({' or '.join(FINAL_TAGS)}), not {f} "
                "confirmations counted from one endpoint")
    elif f < MIN_CONFIRMATIONS and not _local(c.get("rpc", "")):
        return f"{name}: finality {f} is under {MIN_CONFIRMATIONS} confirmations, the least on a public chain"
    if mainnet:
        urls = set([c.get("rpc"), *c.get("rpc_fallbacks", ())]) - {None}
        if len(urls) < 2 or int(c.get("agree", 2)) < 2:
            return (f"{name}: a mainnet chain needs at least two independent endpoints (rpc and rpc_fallbacks) "
                    "that must agree (agree 2 or more)")
    return None


def finality_errors(node_ids: dict[str, int] | None = None) -> list[str]:
    """finality_error for every chain of the config. `node_ids`: the chain id each chain's node
    reports ("bittensor" and the outside chains' names): a node that is a mainnet chain gets the
    mainnet rules, whatever the config says."""
    ids = node_ids or {}
    flag = CONFIG.get("network") == "mainnet"
    bt = {**BT_CONFIG, "rpc": CONFIG["bittensor_rpc"], "chain_id": bittensor_chain_id(CONFIG)}
    return [e for e in [finality_error("bittensor", bt, flag or ids.get("bittensor") in MAINNET_CHAIN_IDS)] +
            [finality_error(n, c, flag or ids.get(n) in MAINNET_CHAIN_IDS) for n, c in CHAIN_CONFIG.items()] if e]


if finality_errors():
    raise SystemExit("unsafe finality settings in the config: " + "; ".join(finality_errors()))

def check_finality(node_ids: dict[str, int]) -> None:
    """finality_errors with the chain id each chain's node reports (check_chains): the config alone
    can leave a mainnet looking like a test chain (no chain id under "bittensor", no "mainnet"
    flag), its node can't. Refuses to go on if any setting is unsafe for the chain its node is."""
    errors = finality_errors(node_ids)
    if errors:
        raise SystemExit("unsafe finality settings for the chains the nodes are: " + "; ".join(errors))


def final_poll_s(chain: str, usual: float) -> float:
    """How often to look whether a lock on `chain` is final: its `final_poll_s` where that takes minutes (Ethereum, and
    the rollups that follow it), else as `usual`."""
    return max(usual, float(_chain_config(chain).get("final_poll_s", 0)))


def final_block(chain: str, ev=None) -> int:
    """The newest final block of `chain`, as `ev` (one endpoint; by default the main one) says."""
    f, ev = finality(chain), ev or evm(chain)
    if isinstance(f, int):
        return ev.block_number() - f
    return int(ev.rpc_result("eth_getBlockByNumber", [f, False])["number"], 16)


def lock_block(dep: dict, chain: str, lid: bytes, ev=None, from_block: int | None = None,
               since: int | None = None) -> int | None:
    """The block that holds the lock's Locked event; None if it is not found (yet). `since`: the lock's locked_at."""
    at = _lock_at(dep, chain, lid, ev, from_block, since)
    return at[0] if at else None


def _lock_at(dep: dict, chain: str, lid: bytes, ev=None, from_block: int | None = None,
             since: int | None = None) -> tuple[int, str] | None:
    """The block (number, hash) that holds the lock's Locked event, as `ev` says; None if none.
    `from_block`: no search below it; `since`: the lock's locked_at, to look from there."""
    lg = _log(dep, chain, [LOCKED_BT if chain == "bittensor" else LOCKED_BASE, hx(b32(lid))], from_block, since, ev)
    return (int(lg["blockNumber"], 16), lg.get("blockHash")) if lg else None


FLOOR_MARGIN = 50  # blocks below the block a lock was first seen in that are still searched


def lock_near(dep: dict, chain: str, lid: bytes, block: int, ev=None) -> tuple[int, str] | None:
    """_lock_at for a lock whose event was seen in `block`: looked for there and a little before (a reorg may have moved it)."""
    got = _get_logs(chain, contract(dep, chain), [LOCKED_BT if chain == "bittensor" else LOCKED_BASE, hx(b32(lid))],
                    max(block - FLOOR_MARGIN, start_block(dep, chain)), block, ev)
    return (int(got[-1]["blockNumber"], 16), got[-1].get("blockHash")) if got else None


def final_now(dep: dict, chain: str, lid: bytes, seen: dict | None = None) -> bool:
    """Whether the lock is in a final block now, as the chain's endpoints agree (chain.agreed): the same block holds the
    lock's event, it is final, and once it is, the event is still in it. An endpoint looks for the event in a few blocks,
    where another one found it, and if it isn't there, from the lock's own time on as it has it: so one that takes only short
    ranges of logs has a say too, and none can send the others to a wrong place. RuntimeError if too few of them answer
    alike. `seen`: what the looks before found (a dict this fills); its "near" may be set to a block to look in first."""
    seen = {} if seen is None else seen

    def at(ev) -> tuple[int, str] | None:
        got = None
        if seen.get("near"):
            with contextlib.suppress(RuntimeError, OSError, ValueError):  # a block another node named, which this one can't search
                got = lock_near(dep, chain, lid, seen["near"], ev)
        if not got:
            where = (dep["hashpayin"], BT_LOCK) if chain == "bittensor" else (escrow(dep, chain), BASE_LOCK)
            r = ev.call(where[0], "locks(bytes32)", (b32(lid),), where[1])
            since = r and r[BT_LOCK_KEYS.index("locked_at") if chain == "bittensor" else 4]
            got = _lock_at(dep, chain, lid, ev, since=since) if since else None
        if got:
            seen["near"] = got[0]
        return got
    if not seen.get("at"):
        seen["at"] = agreed(chain, at, tries=1)
    if not seen["at"] or not agreed(chain, lambda ev: final_block(chain, ev) >= seen["at"][0], tries=1):
        return False
    was, seen["at"] = seen["at"], agreed(chain, at, tries=1)  # still there, once final
    return seen["at"] == was


def wait_final(dep: dict, chain: str, lid: bytes, timeout: float = 60) -> bool:
    """Waits until the lock is in a final block, as two endpoints show it (final_now), so no reorg can take it away after one
    acts on it."""
    end, seen = time.time() + timeout, {}
    every = final_poll_s(chain, 1.0) if len(endpoints(chain)) > 1 else 0.25
    while time.time() < end:
        with contextlib.suppress(RuntimeError, OSError, ValueError):  # too few answer alike: not yet, ask again
            if final_now(dep, chain, lid, seen):
                return True
        time.sleep(max(0.0, min(every if seen.get("at") else 1.0, end - time.time())))
    return False


NO_LOCK = bytes(32)  # an id that no lock has


def finality_trouble(dep: dict, chain: str, most_s: float) -> str | None:
    """Why a customer's lock made on `chain` now could not be checked and shown to be final, or None. It asks what a fill asks
    (check_base_lock or check_bt_lock, then final_now), of the same endpoints: two must give the lock's state for one block,
    the logs of the last few final blocks, and a final block that is at most `most_s` old (the time a fill has for that)."""
    tag = finality(chain)

    def read(ev) -> bool:
        if isinstance(tag, int):
            top, old = ev.block_number() - tag, False
        else:
            b = ev.rpc_result("eth_getBlockByNumber", [tag, False])
            top, old = int(b["number"], 16), time.time() - int(b["timestamp"], 16) > most_s
        _get_logs(chain, contract(dep, chain), [LOCKED_BT if chain == "bittensor" else LOCKED_BASE], max(0, top - LOG_NEAR + 1), max(0, top), ev)
        return old
    try:
        _ = bt_lock(dep, NO_LOCK, agree=True) if chain == "bittensor" else base_lock(dep, NO_LOCK, chain, agree=True)
        if agreed(chain, read, tries=2, pause=1.0):
            return f"its newest final block is over {most_s / 60:.0f} minutes old"
    except (RuntimeError, OSError, ValueError) as e:
        return f"two nodes can't show it ({str(e)[:200]})"
    return None


FEE_READS = 3  # a Tron fee read that fails is tried this often before the fee counts as on


def _flag(ev, token: str, sig: str, args: tuple = ()) -> bool | None:
    """A token's yes-or-no read (paused, a blacklist): its answer; None if the call reverts or returns no bool (the
    token has no such function). Any other error of the node (a rate limit, a timeout) raises: the check can't be
    read, and the callers count that as a stop."""
    r = ev.rpc("eth_call", [{"to": token, "data": "0x" + calldata(sig, args).hex()}, "latest"])
    if "error" in r:
        if revert_of(r["error"]) is not None:
            return None
        raise RuntimeError(f"{sig} of {token} can't be read: {str(r['error'])[:120]}")
    res = r.get("result") or "0x"
    return int(res[2:66], 16) != 0 if len(res) >= 66 else None


def address_frozen(dep: dict, chain: str, token: str, who: str | None) -> str | None:
    """Why `token` on `chain` can't be paid to or from `who` now: it blacklists that address (as USDC and USDT can),
    or None. The gateway takes no order for such a buyer or payout: the trade could never complete."""
    addr = dep["chains"][chain]["tokens"][token]
    if addr == NATIVE or not who:
        return None
    ev = OUTSIDE[chain]
    if _flag(ev, addr, "isBlacklisted(address)", (who,)) or _flag(ev, addr, "isBlackListed(address)", (who,)):
        return f"{who} is blacklisted by {token} on {chain}"
    return None


def escrow_frozen(dep: dict, chain: str, token: str) -> str | None:
    """Why the chain's escrow can pay no `token` out now (the token froze it, as Tether can on Tron), or None. Tron's
    USDT checks its blacklist only against the sender: a frozen escrow still takes locks, and can pay none out."""
    if address_frozen(dep, chain, token, escrow(dep, chain)):
        return f"the {chain} escrow is frozen by {token}: nothing can be paid out of it"
    return None


def token_stop(dep: dict, chain: str, token: str) -> str | None:
    """Why no trade in `token` on `chain` may start now, whoever trades: the token paused, the escrow frozen by it,
    or on Tron its transfer fee on (or not readable on a mainnet). A node error raises (_flag): the check can't be
    read. The gateway refuses orders, and fillers don't quote, while it holds; a customer that stops then is not
    struck."""
    addr = dep["chains"][chain]["tokens"][token]
    if addr == NATIVE:
        return None
    if _flag(OUTSIDE[chain], addr, "paused()"):
        return f"{token} on {chain} is paused"
    return escrow_frozen(dep, chain, token) or token_fee_error(dep, chain, token)


def token_fee_error(dep: dict, chain: str, token: str) -> str | None:
    """On Tron, why its USDT can't be traded now: Tether's own transfer fee is on (`basisPointsRate` above 0). A
    lock would then be refused (the escrow receives less than the lock holds), and a lock already open pays out
    less than its events say. On a mainnet, a rate that can't be read (FEE_READS tries, a second apart) counts
    the same. None otherwise."""
    if not is_tron(chain):
        return None
    rate = None
    for i in range(FEE_READS):
        try:
            rate = OUTSIDE[chain].call(dep["chains"][chain]["tokens"][token], "basisPointsRate()", (), ("uint256",))
        except (RuntimeError, OSError, ValueError):
            rate = None
        if rate is not None:
            break
        if i + 1 < FEE_READS:
            time.sleep(1.0)
    if rate is None and CHAIN_CONFIG[chain].get("chain_id") in MAINNET_CHAIN_IDS:
        return f"{token}'s transfer fee on {chain} can't be read now"
    if rate:
        return f"{token} on {chain} charges its own transfer fee now ({rate} bps): no {chain} trades while it does"
    return None


def token_blocked(dep: dict, chain: str, token: str, addrs: list[str]) -> str | None:
    """Why `token` on `chain` could not be paid to or from `addrs` now (token_stop: paused, the escrow frozen, Tron's
    fee on; or an address blacklisted), or None. A claim that fails after the secret is public loses the payee its
    coin, so parties check before locking. A node error raises."""
    stop = token_stop(dep, chain, token)
    if stop:
        return stop
    esc = escrow(dep, chain).lower()
    for who in (a for a in addrs if a and a.lower() != esc):
        frozen = address_frozen(dep, chain, token, who)
        if frozen:
            return frozen
    return None


def order_usd(o: dict) -> int:
    """An order's size in millionths of a dollar (cash-outs at the pool's price)."""
    if o["kind"] == "pay_in":
        return usd6(o["token"], o["amount"], o["chain"])
    rao = o["tao"] if o.get("asset") == "tao" else sim_sell_alpha(o["netuid"], o["alpha"])
    return rao * prices.tao_usd() * 10**6 // (RAO_PER_TAO * RAO_PER_TAO)
