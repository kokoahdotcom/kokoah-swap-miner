// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

interface IERC20 {
    function balanceOf(address) external view returns (uint256);
    function transfer(address to, uint256 value) external returns (bool);
    function transferFrom(address from, address to, uint256 value) external returns (bool);
}

/// EIP-3009, as USDC has it: a transfer the holder signs, that only `to` may carry out.
interface IERC3009 {
    function receiveWithAuthorization(
        address from,
        address to,
        uint256 value,
        uint256 validAfter,
        uint256 validBefore,
        bytes32 nonce,
        uint8 v,
        bytes32 r,
        bytes32 s
    ) external;
}

/// Hash lock on an outside EVM chain (Base, Ethereum, Arbitrum, ...) for any ERC-20 token, or
/// the chain's native coin (token = address(0)). No attester, and no bonds.
///
/// A payer locks coins for a payee under a hash of two secrets, one from each side of the trade:
/// `hashlock = hashOf(fillerSecret, customerSecret)`. Anyone who shows both before the deadline
/// pays the payee, minus the fee, which is kept for the treasury. After the deadline, if nobody
/// did, anyone can send the coins back to the payer. The other side of the trade is locked on
/// Bittensor under the same hash (HashPayIn), so the secrets shown on one chain settle the other.
///
/// A customer can lock without sending a transaction: it signs an EIP-3009 authorization whose
/// nonce names the lock (`lockNonce`), and anyone, usually the filler, sends it with
/// `lockWithAuthorization`, paying the gas. The lock is then the customer's, exactly as signed.
///
/// A claim or a refund stands even when its payee or payer cannot be paid at once (a paused token,
/// or an address the token or the chain refuses): the amount is then owed, and `pay` sends it
/// later, so the payer can never take back coins whose secrets are out, and no refund is stuck.
///
/// Locked coins can only ever go to the payee or back to the payer, and fees only to the
/// treasury. No owner, no admin, no upgrade path; settings are fixed at deployment. A lock must
/// receive exactly its amount, so a token that takes a fee on transfer is refused. A rebasing
/// token is not detected: if its balances shrink, the escrow holds less than it owes and the last
/// claims stay owed. Use only tokens with fixed balances; the services lock only the coins in their
/// config. No lock lasts longer than `MAX_LIFE`, as in HashPayIn.
contract HashEscrow {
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

    /// The longest a lock may last, from when it is made (HashPayIn's too): far over the longest
    /// lock the services make (about 30 hours), so that no lock is left open for years.
    uint64 public constant MAX_LIFE = 7 days;

    address public immutable treasury;
    uint16 public immutable feeBps;
    mapping(bytes32 => Lock) public locks;
    /// Fees held for the treasury, per token. Kept apart so that no claim depends on the treasury.
    mapping(address => uint256) public fees;
    /// What a claim still owes its payee, or a refund its payer, per lock id (see `pay`).
    mapping(bytes32 => uint256) public owed;
    /// Set while a lock calls its token: a token cannot make another lock inside that call, which
    /// would count one deposit for both.
    bool private locking;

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

    /// The EIP-3009 nonce a payer signs to authorize the lock (hashlock, payee, deadline).
    function lockNonce(bytes32 hashlock, address payee, uint64 deadline) public pure returns (bytes32) {
        return keccak256(abi.encode(hashlock, payee, deadline));
    }

    /// Locks `amount` of `token` (approve this contract first), or of the native coin sent with
    /// the call, for `payee` until `deadline`. The id is keccak256(abi.encode(payer, token, hashlock)):
    /// a lock in another token, real or not, can never take a lock's id.
    function lock(address token, bytes32 hashlock, address payee, uint128 amount, uint64 deadline)
        external
        payable
        returns (bytes32 id)
    {
        if (msg.value != (token == address(0) ? amount : 0)) revert BadLock();
        id = _store(msg.sender, token, hashlock, payee, amount, deadline);
        if (token != address(0)) {
            _pull(token, amount, abi.encodeCall(IERC20.transferFrom, (msg.sender, address(this), amount)));
        }
    }

    /// Locks `amount` of `token` from `payer`, who signed an EIP-3009 ReceiveWithAuthorization to this
    /// contract, valid from 0 until `validBefore`, with nonce `lockNonce(hashlock, payee, deadline)`.
    /// Anyone may send it; the lock is the payer's, exactly as it signed, and nothing else can be
    /// done with the signature.
    function lockWithAuthorization(
        address token,
        address payer,
        bytes32 hashlock,
        address payee,
        uint128 amount,
        uint64 deadline,
        uint256 validBefore,
        uint8 v,
        bytes32 r,
        bytes32 s
    ) external returns (bytes32 id) {
        if (token == address(0)) revert BadLock();
        id = _store(payer, token, hashlock, payee, amount, deadline);
        bytes32 nonce = lockNonce(hashlock, payee, deadline);
        _pull(token, amount, abi.encodeCall(IERC3009.receiveWithAuthorization,
            (payer, address(this), amount, 0, validBefore, nonce, v, r, s)));
    }

    /// Pays the payee (minus the fee) when the two secrets match the hash, before the deadline.
    /// Anyone may send it; only the payee is paid. Both secrets are published in the event. If the
    /// payee cannot be paid now, the claim stands and the amount is owed (`pay`).
    function claim(bytes32 id, bytes32 fillerSecret, bytes32 customerSecret) external {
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
    /// (for one the token or the chain refuses).
    function pay(bytes32 id, address to) external {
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
    function refund(bytes32 id) external {
        Lock storage l = _open(id);
        if (block.timestamp <= l.deadline) revert DeadlineNotPassed();
        emit Refunded(id, l.payer, l.amount);
        _payOrOwe(id, l.token, l.payer, l.amount);
    }

    /// Sends the fees held in `token` to the treasury. Anyone may send it.
    function sendFees(address token) external {
        uint256 amount = fees[token];
        fees[token] = 0;
        emit FeesSent(token, amount);
        _send(token, treasury, amount);
    }

    function _store(address payer, address token, bytes32 hashlock, address payee, uint128 amount, uint64 deadline)
        private
        returns (bytes32 id)
    {
        if (payee == address(0) || amount == 0 || deadline <= block.timestamp || deadline > block.timestamp + MAX_LIFE
            || locking) revert BadLock();
        id = keccak256(abi.encode(payer, token, hashlock));
        if (locks[id].payer != address(0)) revert IdTaken();
        locks[id] = Lock(payer, deadline, false, payee, uint64(block.timestamp), token, 0, amount, hashlock);
        emit Locked(id, payer, payee, token, amount, deadline, hashlock);
    }

    /// Makes the token call that brings `amount` in, and checks exactly that much arrived. The
    /// balance read first fails if the token has no code.
    function _pull(address token, uint128 amount, bytes memory data) private {
        locking = true;
        uint256 before = IERC20(token).balanceOf(address(this));
        _call(token, data);
        if (IERC20(token).balanceOf(address(this)) - before != amount) revert BadLock();
        locking = false;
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

    /// Whether `amount` of `token` (or the native coin) reached `to`. Copies no return data
    /// beyond one word, so a recipient or token cannot make the call too costly.
    function _trySend(address token, address to, uint256 amount) private returns (bool ok) {
        if (token == address(0)) {
            assembly ("memory-safe") {
                ok := call(gas(), to, amount, 0, 0, 0, 0)
            }
            return ok;
        }
        bytes memory data = abi.encodeCall(IERC20.transfer, (to, amount));
        uint256 size;
        uint256 word;
        assembly ("memory-safe") {
            ok := call(gas(), token, 0, add(data, 32), mload(data), 0, 32)
            size := returndatasize()
            word := mload(0)
        }
        // no return data (as USDT), or a true; a token with no code returns nothing but does nothing
        return ok && (size == 0 ? token.code.length != 0 : size >= 32 && word == 1);
    }

    /// A token call that must succeed and return true or nothing (as USDT does).
    function _call(address token, bytes memory data) private {
        (bool ok, bytes memory ret) = token.call(data);
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TransferFailed();
    }
}
