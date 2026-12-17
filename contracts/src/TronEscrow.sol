// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

interface ITRC20 {
    function balanceOf(address) external view returns (uint256);
    function transfer(address to, uint256 value) external returns (bool);
    function transferFrom(address from, address to, uint256 value) external returns (bool);
}

/// Hash lock on Tron (the TVM) for a TRC-20 token: HashEscrow's locks, claims, refunds, owed
/// payments and fees, with the same events and the same lock ids, for Tron's USDT.
///
/// What differs from HashEscrow, and why:
/// - Token calls are judged by balances, never by what they return. Tron's USDT
///   (TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t) returns false from a transfer() that moved the coins (its
///   transfer has no `return true`), so a return value can't be trusted either way: a lock counts
///   only if exactly its amount arrived, and a payment only if exactly its amount left.
/// - No native coin: TRX pays for energy only, and is never locked (no payable function).
/// - No signed locks (EIP-3009): Tron's USDT has none. A payer approves this contract, then locks.
///
/// A payer locks coins for a payee under a hash of two secrets, one from each side of the trade:
/// `hashlock = hashOf(fillerSecret, customerSecret)`. Anyone who shows both before the deadline
/// pays the payee, minus the fee, which is kept for the treasury. After the deadline, if nobody
/// did, anyone can send the coins back to the payer. The other side of the trade is locked on
/// Bittensor under the same hash (HashPayIn), so the secrets shown on one chain settle the other.
///
/// A claim or a refund stands even when its payee or payer cannot be paid at once (a paused token,
/// or an address the token refuses): the amount is then owed, and `pay` sends it later, so the payer
/// can never take back coins whose secrets are out, and no refund is stuck. A token call that moves
/// some other amount than asked reverts the whole claim or refund instead (nothing is ever both paid
/// and owed). (Tether can also freeze this contract's own USDT, as on any chain: then nothing moves
/// until it lifts that.)
///
/// Locked coins can only ever go to the payee or back to the payer, and fees only to the
/// treasury. No owner, no admin, no upgrade path; settings are fixed at deployment. A lock must
/// receive exactly its amount, so a token that takes a fee on transfer is refused. Use only tokens
/// with fixed balances; the services lock only the coins in their config. No lock lasts longer than
/// `MAX_LIFE`, as in HashEscrow and HashPayIn.
///
/// Addresses are 20 bytes inside the TVM, as on Ethereum (Tron shows them as base58 T... with a
/// 0x41 byte in front): the lock id keccak256(abi.encode(payer, token, hashlock)) is computed
/// alike on both. block.timestamp is in seconds on the TVM too.
contract TronEscrow {
    struct Lock {
        address payer;
        uint64 deadline;
        bool settled;
        address payee;
        uint64 lockedAt;
        address token;
        uint64 claimedAt;
        uint128 amount;
        bytes32 hashlock;
    }

    /// The longest a lock may last, from when it is made (HashEscrow's and HashPayIn's too): far over
    /// the longest lock the services make (about 30 hours), so that no lock is left open for years.
    uint64 public constant MAX_LIFE = 7 days;

    address public immutable treasury;
    uint16 public immutable feeBps;
    mapping(bytes32 => Lock) public locks;
    /// Fees held for the treasury, per token. Kept apart so that no claim depends on the treasury.
    mapping(address => uint256) public fees;
    /// What a claim still owes its payee, or a refund its payer, per lock id (see `pay`).
    mapping(bytes32 => uint256) public owed;
    /// Set while the escrow is inside any of its own entry points (lock, claim, pay, refund,
    /// sendFees): no token or recipient called from one can enter another, so balances checked
    /// around a token call move only by that call (one deposit can't count twice, one payment can't
    /// be both paid and owed).
    /// 1 outside, 2 inside: a word that is never zero again costs less energy to set each time.
    uint256 private busy = 1;

    event Locked(
        bytes32 indexed id, address indexed payer, address indexed payee, address token, uint128 amount,
        uint64 deadline, bytes32 hashlock
    );
    event Claimed(
        bytes32 indexed id, address indexed payee, uint128 toPayee, uint128 fee, bytes32 fillerSecret,
        bytes32 customerSecret
    );
    event Refunded(bytes32 indexed id, address indexed payer, uint128 amount);
    event Owed(bytes32 indexed id, address indexed to, uint128 amount);
    event Paid(bytes32 indexed id, address indexed to, uint256 amount);
    event FeesSent(address indexed token, uint256 amount);

    error FeeTooHigh();
    error NoTreasury();
    error BadLock();
    error IdTaken();
    error WrongState();
    error DeadlinePassed();
    error DeadlineNotPassed();
    error WrongSecret();
    error TransferFailed();
    error NotOwed();
    error NotPayee();

    constructor(address treasury_, uint16 feeBps_) {
        if (feeBps_ > 1_000) revert FeeTooHigh();
        if (treasury_ == address(0)) revert NoTreasury();
        treasury = treasury_;
        feeBps = feeBps_;
    }

    /// The hash a lock is opened with: keccak256(keccak256(fillerSecret) ‖ keccak256(customerSecret)).
    /// Each side shares only the hash of its own secret, so either can compute it.
    function hashOf(bytes32 fillerSecret, bytes32 customerSecret) public pure returns (bytes32) {
        return keccak256(abi.encodePacked(keccak256(abi.encodePacked(fillerSecret)),
            keccak256(abi.encodePacked(customerSecret))));
    }

    /// One entry at a time (see `busy`).
    modifier guarded() {
        if (busy == 2) revert WrongState();
        busy = 2;
        _;
        busy = 1;
    }

    /// Locks `amount` of `token` (approve this contract first) for `payee` until `deadline`. The id
    /// is keccak256(abi.encode(payer, token, hashlock)): a lock in another token, real or not, can
    /// never take a lock's id.
    function lock(address token, bytes32 hashlock, address payee, uint128 amount, uint64 deadline)
        external
        guarded
        returns (bytes32 id)
    {
        if (token == address(0)) revert BadLock();
        id = _store(msg.sender, token, hashlock, payee, amount, deadline);
        _pull(token, amount);
    }

    /// Pays the payee (minus the fee) when the two secrets match the hash, before the deadline.
    /// Anyone may send it; only the payee is paid. Both secrets are published in the event. If the
    /// payee cannot be paid now, the claim stands and the amount is owed (`pay`).
    function claim(bytes32 id, bytes32 fillerSecret, bytes32 customerSecret) external guarded {
        Lock storage l = _open(id);
        if (block.timestamp > l.deadline) revert DeadlinePassed();
        if (hashOf(fillerSecret, customerSecret) != l.hashlock) revert WrongSecret();
        l.claimedAt = uint64(block.timestamp);
        uint128 fee = uint128(uint256(l.amount) * feeBps / 10_000);
        uint128 toPayee = l.amount - fee;
        fees[l.token] += fee;
        emit Claimed(id, l.payee, toPayee, fee, fillerSecret, customerSecret);
        _payOrOwe(id, l.token, l.payee, toPayee);
    }

    /// Sends what a claim or a refund still owes: to whom it is owed, the payee of a claimed lock or
    /// the payer of a refunded one (anyone may send it), or, sent by that party, to another address
    /// (for one the token refuses).
    function pay(bytes32 id, address to) external guarded {
        uint256 amount = owed[id];
        if (amount == 0) revert NotOwed();
        Lock storage l = locks[id];
        address owner = l.claimedAt != 0 ? l.payee : l.payer;
        if (to != owner && msg.sender != owner) revert NotPayee();
        owed[id] = 0;
        _send(l.token, to, amount);
        emit Paid(id, to, amount);
    }

    /// After the deadline, returns the coins to the payer. Anyone may send it. If the payer cannot
    /// be paid now, the refund stands and the amount is owed (`pay`).
    function refund(bytes32 id) external guarded {
        Lock storage l = _open(id);
        if (block.timestamp <= l.deadline) revert DeadlineNotPassed();
        emit Refunded(id, l.payer, l.amount);
        _payOrOwe(id, l.token, l.payer, l.amount);
    }

    /// Sends the fees held in `token` to the treasury. Anyone may send it.
    function sendFees(address token) external guarded {
        uint256 amount = fees[token];
        fees[token] = 0;
        emit FeesSent(token, amount);
        _send(token, treasury, amount);
    }

    function _store(address payer, address token, bytes32 hashlock, address payee, uint128 amount, uint64 deadline)
        private
        returns (bytes32 id)
    {
        if (payee == address(0) || payee == address(this) || amount == 0 || deadline <= block.timestamp
            || deadline > block.timestamp + MAX_LIFE) revert BadLock();
        id = keccak256(abi.encode(payer, token, hashlock));
        if (locks[id].payer != address(0)) revert IdTaken();
        locks[id] = Lock(payer, deadline, false, payee, uint64(block.timestamp), token, 0, amount, hashlock);
        emit Locked(id, payer, payee, token, amount, deadline, hashlock);
    }

    /// Takes `amount` from the payer (its allowance) and checks exactly that much arrived. The call
    /// must not revert; what it returns is not read (see the contract's note). The balance read
    /// first fails if the token has no code.
    function _pull(address token, uint128 amount) private {
        uint256 before = ITRC20(token).balanceOf(address(this));
        (bool ok,) = token.call(abi.encodeCall(ITRC20.transferFrom, (msg.sender, address(this), amount)));
        if (!ok || ITRC20(token).balanceOf(address(this)) - before != amount) revert BadLock();
    }

    /// An unsettled lock, marked settled: each lock pays out once.
    function _open(bytes32 id) private returns (Lock storage l) {
        l = locks[id];
        if (l.payer == address(0) || l.settled) revert WrongState();
        l.settled = true;
    }

    /// Sends `amount` to `to`, or records it as owed for the lock if `to` cannot be paid now.
    function _payOrOwe(bytes32 id, address token, address to, uint128 amount) private {
        if (!_trySend(token, to, amount)) {
            owed[id] = amount;
            emit Owed(id, to, amount);
        }
    }

    function _send(address token, address to, uint256 amount) private {
        if (!_trySend(token, to, amount)) revert TransferFailed();
    }

    /// Whether `amount` of `token` left this contract for `to`. The transfer's return value is not read
    /// (Tron's USDT returns false on success), and no return data is copied, so a token cannot make
    /// the call too costly. Judged by this contract's balance around the call: fell by exactly
    /// `amount`: sent; the call reverted, or nothing left: not sent (the caller owes it, or reverts);
    /// anything else (some other amount left, the balance rose, or can't be read after a call that
    /// went through) reverts the whole transaction, so nothing is ever both paid and owed. A token
    /// with no code, or whose balance can't be read before, sends nothing.
    function _trySend(address token, address to, uint256 amount) private returns (bool) {
        if (amount == 0) return true;
        (bool okBefore, uint256 before) = _balance(token);
        if (!okBefore || before < amount) return false;
        bytes memory data = abi.encodeCall(ITRC20.transfer, (to, amount));
        bool ok;
        assembly ("memory-safe") {
            ok := call(gas(), token, 0, add(data, 32), mload(data), 0, 0)
        }
        if (!ok) return false;
        (bool okAfter, uint256 afterwards) = _balance(token);
        if (okAfter && afterwards == before) return false;
        if (!okAfter || afterwards > before || before - afterwards != amount) revert TransferFailed();
        return true;
    }

    /// This contract's balance of `token`, read without reverting: (false, 0) if the token has no
    /// code or the read fails or answers short.
    function _balance(address token) private view returns (bool ok, uint256 amount) {
        if (token.code.length == 0) return (false, 0);
        bytes memory data = abi.encodeCall(ITRC20.balanceOf, (address(this)));
        uint256 size;
        assembly ("memory-safe") {
            ok := staticcall(gas(), token, add(data, 32), mload(data), 0, 32)
            size := returndatasize()
            amount := mload(0)
        }
        if (!ok || size < 32) return (false, 0);
    }
}
