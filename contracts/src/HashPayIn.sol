// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

// The Subtensor precompiles used (signatures from precompiles/src/solidity at release 498). Each
// call acts as this contract's mapped Substrate account, `self`.
interface IGamma {
    function mintGamma(bytes32 hotkey, uint16 netuid, uint64 amount, uint64 minOut, bool hasCap, uint64 cap) external;
    function mintGammaWithStake(
        bytes32 originHotkey, bytes32 hotkey, uint16 netuid, uint64 alpha, uint64 minOut, bool hasCap, uint64 cap
    ) external;
    function transferGamma(
        bytes32 coldkey, bool hasOrigin, bytes32 originHotkey, bool hasDest, bytes32 hotkey, uint16 netuid, uint64 amount
    ) external;
    function getGammaDeposit(uint16 netuid, bytes32 hotkey)
        external view returns (bool, bytes32, uint64 balance, bool, uint64, uint64);
}

interface IStaking {
    function transferStake(bytes32 coldkey, bytes32 hotkey, uint256 fromNetuid, uint256 toNetuid, uint256 amount)
        external payable;
    function transferStakeFrom(
        address from, address to, bytes32 hotkey, uint256 fromNetuid, uint256 toNetuid, uint256 amount
    ) external;
    /// Gives `amount` of the caller's stake on `fromHotkey` to `coldkey`, staked on `toHotkey`.
    function transferStakeAndHotkey(
        bytes32 coldkey, bytes32 fromHotkey, bytes32 toHotkey, uint16 fromNetuid, uint16 toNetuid, uint64 amount
    ) external;
    function getStake(bytes32 hotkey, bytes32 coldkey, uint256 netuid) external view returns (uint256);
    function getHotkeyOwner(bytes32 hotkey) external view returns (bool exists, bytes32 owner);
    /// Refuses other coldkeys' stake transfers that would add a hotkey to the caller's staking list,
    /// except on hotkeys the caller owns.
    function setRejectStakingHotkeyGrowth(bool enabled) external;
}

interface INeuron {
    /// Makes the caller the owner of `hotkey` if it has none; does nothing if another coldkey owns it.
    function tryAssociateHotkey(bytes32 hotkey) external;
}

interface IAddressMapping {
    function addressMapping(address) external view returns (bytes32);
}

interface ISubnet {
    /// Counts the registrations of `netuid`: it changes when a dissolved subnet's netuid is reused.
    function getRegisteredSubnetCounter(uint16 netuid) external view returns (uint64);
    /// Whether `netuid` is dissolved and the chain is still paying out and clearing it.
    function isSubnetDissolving(uint16 netuid) external view returns (bool);
}

interface IAlpha {
    /// TAO per alpha in the subnet's pool, times 1e18.
    function getAlphaPrice(uint16 netuid) external view returns (uint256);
    /// The same, as the chain's moving average.
    function getMovingAlphaPrice(uint16 netuid) external view returns (uint256);
    /// The TAO in the subnet's pool: never 0 while the subnet exists, 0 once a dissolution has paid it out.
    function getTaoInPool(uint16 netuid) external view returns (uint64);
}

interface IBalanceTransfer {
    /// Sends msg.value (TAO) to the Substrate account `coldkey`.
    function transfer(bytes32 coldkey) external payable;
}

/// Bittensor side of a hash-locked trade, for any subnet. No attester, and no bonds.
///
/// The party delivering on Bittensor locks TAO or alpha here under the same hash as the lock on
/// the outside chain (HashEscrow): `hashOf(fillerSecret, customerSecret)`, a hash of one secret
/// from each side. Revealing both before the deadline commits the lock to its recipient's
/// coldkey; after the deadline, an unrevealed lock goes back to whoever locked it.
/// A lock delivers Gamma to the recipient's deposit at `hotkey` (TAO minted, or alpha burned with
/// no pool trade), or, when `hotkey` is zero, the plain TAO or alpha.
///
/// Revealing and delivering are separate calls, so a reveal never fails because of the delivery:
/// if Gamma cannot be minted (a stale TAO/USD price, or the subnet turned Gamma off), anyone can
/// retry `deliver`, and `fallbackDelay` after the reveal anyone can send the plain TAO or alpha
/// instead (`deliverPlain`). If the deposit at `hotkey` cannot take the Gamma (another coldkey
/// opened it first, or the chain refuses to open one for the recipient), the Gamma goes to the
/// recipient coldkey's own Gamma balance, which nobody else can touch (`GammaToBalance`).
///
/// Alpha is held only on `poolHotkey`, which this contract owns, so no other hotkey's owner can
/// swap or move it. A seller first moves its alpha to `poolHotkey` and the lock takes it from
/// there; payouts go straight from `poolHotkey` to the recipient's coldkey, on the hotkey named.
/// The contract refuses other coldkeys' stake on any hotkey it does not own, so its staking list
/// holds only the two hotkeys it owns, and nobody can fill it with dust: `self`, for good, and
/// `poolHotkey` while it holds alpha (the next move to it puts it back). Each alpha lock must be
/// worth at least `MIN_ALPHA_VALUE` at the pool price, 100 times the least the chain moves (0.0001
/// TAO), so a lock's alpha stays movable unless its price falls 99%; until it is movable again, it
/// waits.
///
/// Each lock keeps the registration of its subnet, and the open alpha locks of one registration
/// share a pot. If the subnet is dissolved, the chain pays its stakers in TAO, this contract too;
/// `settle` sets that TAO aside for the pot, and each lock then pays out its share of it, in
/// proportion to its alpha, instead of the alpha. A pot's TAO is the TAO that arrived beyond what
/// the contract owes; several pots gone at once share it by the value of their alpha at the
/// moving price last recorded (`refresh` records it for every live pot). A TAO lock for Gamma on a
/// dissolved subnet sends only the plain TAO. No alpha lock opens on a subnet being dissolved; a
/// reused netuid starts a new pot, so the old subnet's locks never hold up the new one. No lock
/// lasts longer than `MAX_LIFE`.
///
/// A payout the chain refuses at its coldkey (the coldkey is reserved by a coldkey swap, rejects or
/// has too many staking hotkeys) can be sent elsewhere by its owner: `sendTo`. Each payout checks
/// that the precompile moved what it should (alpha off `poolHotkey`, Gamma out of its deposit);
/// TAO leaves with the call's value.
///
/// No lock or payout goes to `self`: a payout from `self` to `self` would be the contract's own
/// stake move, which the chain lets grow its staking list past what other coldkeys may, and which
/// the reject flag does not stop. And `self` is a hotkey, owned by `self` (made so at deployment),
/// because the chain refuses every coldkey swap into a hotkey: nobody can swap a coldkey into
/// `self`, which would reserve it against stake transfers or merge another coldkey's Gamma deposits,
/// staking list and hotkeys into it.
///
/// Locked TAO or alpha can only ever go to the lock's recipient or back to whoever locked it. No
/// owner, no admin, no upgrade path; settings are fixed at deployment.
contract HashPayIn {
    enum Kind { None, TaoToGamma, AlphaToGamma, Alpha, Tao }
    enum State { None, Locked, Revealed, Delivered, Refunded }

    struct Lock {
        Kind kind;
        State state;
        uint16 netuid;
        address locker;
        uint64 deadline;
        /// Rao of TAO, or of alpha held for it on `poolHotkey`.
        uint64 amount;
        uint64 minGamma;
        uint64 revealedAt;
        uint64 lockedAt;
        bytes32 hashlock;
        bytes32 coldkey;
        bytes32 hotkey;
        /// The hotkey a plain alpha lock's recipient gets its alpha staked on.
        bytes32 stakeHotkey;
        /// The subnet's registration count when locked (ISubnet.getRegisteredSubnetCounter).
        uint64 registration;
    }

    /// The open alpha locks of one registration of a subnet: their alpha, and once that
    /// registration is gone, the TAO set aside for them.
    struct Pot {
        uint64 alpha;
        uint64 tao;
        bool gone;
        /// 1 + its place in `held`.
        uint32 index;
        /// The subnet's moving alpha price last recorded (IAlpha.getMovingAlphaPrice): at its last
        /// lock, or by `refresh`.
        uint256 price;
    }

    /// A pot: a netuid and one of its registrations.
    struct PotId {
        uint16 netuid;
        uint64 registration;
    }

    IGamma private constant GAMMA = IGamma(0x0000000000000000000000000000000000000814);
    IStaking private constant STAKING = IStaking(0x0000000000000000000000000000000000000805);
    ISubnet private constant SUBNET = ISubnet(0x0000000000000000000000000000000000000803);
    IAlpha private constant ALPHA = IAlpha(0x0000000000000000000000000000000000000808);
    IAddressMapping private constant MAPPING = IAddressMapping(0x000000000000000000000000000000000000080C);
    uint256 private constant WEI_PER_RAO = 1e9;
    /// Least rao of TAO or alpha a lock holds: above the existential deposit, so a payout to a new
    /// account cannot fail for being too small.
    uint64 public constant MIN_AMOUNT = 1_000;
    /// Least TAO value, in rao at the pool price, of an alpha lock: 100 times the chain's least
    /// stake move (0.0001 TAO).
    uint256 public constant MIN_ALPHA_VALUE = 10_000_000;
    /// The longest a lock may last, from when it is made.
    uint64 public constant MAX_LIFE = 7 days;

    /// The hotkey of the contract's own Gamma deposits and of the alpha it holds, owned on-chain by
    /// `self`, so no other coldkey can open a deposit at it, or swap it.
    bytes32 public immutable poolHotkey;
    bytes32 public immutable self;
    /// Seconds after a reveal before the plain TAO or alpha may be sent instead of Gamma.
    uint64 public immutable fallbackDelay;

    mapping(bytes32 => Lock) public locks;
    /// Pots by netuid and registration.
    mapping(uint16 => mapping(uint64 => Pot)) public pots;
    /// Rao of TAO the contract owes: open TAO locks, and the TAO set aside for gone subnets' locks.
    uint256 public taoHeld;
    /// The pots with open alpha locks.
    PotId[] private held;

    event Locked(
        bytes32 indexed id, address indexed locker, Kind kind, uint16 netuid, bytes32 hashlock, uint64 amount,
        uint64 deadline
    );
    event Revealed(bytes32 indexed id, bytes32 fillerSecret, bytes32 customerSecret);
    event Delivered(bytes32 indexed id, uint64 amount, bool plain);
    event Refunded(bytes32 indexed id, address indexed locker, uint64 amount);
    event GammaToBalance(bytes32 indexed id);
    event Settled(uint16 indexed netuid, uint64 registration, uint64 tao);
    /// The lock was paid in TAO (its subnet is gone): the amount in Delivered or Refunded is TAO.
    event PaidInTao(bytes32 indexed id);
    /// `sendTo` paid the lock to this coldkey, on this hotkey.
    event SentTo(bytes32 indexed id, bytes32 coldkey, bytes32 hotkey);

    error PoolHotkeyNotOwned();
    error SelfNotHotkey();
    error BadLock();
    error TooSmall();
    error IdTaken();
    error WrongState();
    error DeadlinePassed();
    error DeadlineNotPassed();
    error WrongSecret();
    error TooEarly();
    error NoFallback();
    error NothingMinted();
    error SubnetGone();
    error NothingGone();
    error NoTao();
    error Dissolving();
    error NotPayee();
    error NotMoved();
    error PoolDepositTaken();

    /// Owns `poolHotkey_` and makes `self` a hotkey of its own (so no coldkey can be swapped into
    /// it), then refuses other coldkeys' stake on hotkeys it does not own. Reverts if another
    /// coldkey owns either first, or the chain won't make `self` a hotkey (a coldkey swap announced
    /// into it reserves it): deploy again at another address (the deployer's next nonce).
    constructor(bytes32 poolHotkey_, uint64 fallbackDelay_) {
        poolHotkey = poolHotkey_;
        fallbackDelay = fallbackDelay_;
        bytes32 me = MAPPING.addressMapping(address(this));
        self = me;
        INeuron neuron = INeuron(0x0000000000000000000000000000000000000804);
        neuron.tryAssociateHotkey(poolHotkey_);
        (bool exists, bytes32 owner) = STAKING.getHotkeyOwner(poolHotkey_);
        if (!exists || owner != me) revert PoolHotkeyNotOwned();
        // Owned by `self` itself, so only this contract (which never does) could swap or drop it.
        neuron.tryAssociateHotkey(me);
        (exists, owner) = STAKING.getHotkeyOwner(me);
        if (!exists || owner != me) revert SelfNotHotkey();
        STAKING.setRejectStakingHotkeyGrowth(true);
    }

    /// Locks all the TAO sent, for `coldkey`: minted into at least `minGamma` of `netuid`'s Gamma
    /// at its deposit at `hotkey`, or sent as TAO when `hotkey` is zero.
    function lockTao(bytes32 hashlock, uint16 netuid, bytes32 coldkey, bytes32 hotkey, uint64 minGamma, uint64 deadline)
        external
        payable
        returns (bytes32)
    {
        uint256 rao = msg.value / WEI_PER_RAO;
        if (msg.value % WEI_PER_RAO != 0 || rao > type(uint64).max) revert BadLock();
        taoHeld += rao;
        Kind kind = hotkey == 0 ? Kind.Tao : Kind.TaoToGamma;
        return _store(Lock(kind, State.Locked, netuid, msg.sender, deadline, uint64(rao), minGamma, 0,
            uint64(block.timestamp), hashlock, coldkey, hotkey, 0, kind == Kind.Tao ? 0 : _registration(netuid)));
    }

    /// Locks `alpha` of the caller's stake on `poolHotkey` in `netuid` (move it there and approve
    /// this contract on the staking precompile first), for `coldkey`: burned into at least
    /// `minGamma` Gamma at its deposit at `hotkey`, or sent as alpha staked on `stakeHotkey` when
    /// `hotkey` is zero.
    function lockAlpha(
        bytes32 hashlock,
        uint16 netuid,
        bytes32 coldkey,
        bytes32 hotkey,
        bytes32 stakeHotkey,
        uint64 alpha,
        uint64 minGamma,
        uint64 deadline
    ) external returns (bytes32) {
        uint64 registration = _registration(netuid);
        Pot storage p = pots[netuid][registration];
        if (netuid == 0 || SUBNET.isSubnetDissolving(netuid) || p.gone) revert BadLock();
        uint256 had = _pool(netuid);
        STAKING.transferStakeFrom(msg.sender, address(this), poolHotkey, netuid, netuid, alpha);
        uint256 got = _pool(netuid) - had;
        if (got > type(uint64).max) revert BadLock();
        if (got * ALPHA.getAlphaPrice(netuid) < MIN_ALPHA_VALUE * 1e18) revert TooSmall();
        if (p.alpha == 0) {
            held.push(PotId(netuid, registration));
            p.index = uint32(held.length);
        }
        p.alpha += uint64(got);
        p.price = ALPHA.getMovingAlphaPrice(netuid);
        Kind kind = hotkey == 0 ? Kind.Alpha : Kind.AlphaToGamma;
        return _store(Lock(kind, State.Locked, netuid, msg.sender, deadline, uint64(got), minGamma, 0,
            uint64(block.timestamp), hashlock, coldkey, hotkey, stakeHotkey, registration));
    }

    /// The hash a lock is opened with: keccak256(keccak256(fillerSecret) ‖ keccak256(customerSecret)),
    /// as in HashEscrow.
    function hashOf(bytes32 fillerSecret, bytes32 customerSecret) public pure returns (bytes32) {
        return keccak256(abi.encodePacked(keccak256(abi.encodePacked(fillerSecret)),
            keccak256(abi.encodePacked(customerSecret))));
    }

    /// Commits the lock to its recipient when the two secrets match the hash, before the deadline.
    /// Anyone may send it; it touches only this lock. Both secrets are published in the event.
    function reveal(bytes32 id, bytes32 fillerSecret, bytes32 customerSecret) external {
        Lock storage l = _move(id, State.Locked, State.Revealed);
        if (block.timestamp > l.deadline) revert DeadlinePassed();
        if (hashOf(fillerSecret, customerSecret) != l.hashlock) revert WrongSecret();
        l.revealedAt = uint64(block.timestamp);
        emit Revealed(id, fillerSecret, customerSecret);
    }

    /// Delivers a revealed lock. Anyone may send it, and retry it if it fails.
    function deliver(bytes32 id) external returns (uint64 out) {
        Lock storage l = _move(id, State.Revealed, State.Delivered);
        if (l.kind == Kind.Tao) {
            out = _plain(id, l, l.coldkey, 0);
        } else if (l.kind == Kind.Alpha) {
            out = _sendAlpha(id, l, l.coldkey, l.stakeHotkey == 0 ? poolHotkey : l.stakeHotkey);
        } else {
            _sameSubnet(l);
            (bool exists, bytes32 owner, uint64 before,,,) = GAMMA.getGammaDeposit(l.netuid, poolHotkey);
            if (exists && owner != self) revert PoolDepositTaken();
            if (l.kind == Kind.TaoToGamma) {
                taoHeld -= l.amount;
                GAMMA.mintGamma(poolHotkey, l.netuid, l.amount, l.minGamma, false, 0);
            } else {
                uint64 alpha = _alphaOf(l);
                uint256 had = _pool(l.netuid);
                GAMMA.mintGammaWithStake(poolHotkey, poolHotkey, l.netuid, alpha, l.minGamma, false, 0);
                _moved(had, _pool(l.netuid), alpha);
                _spent(l.netuid, l.registration, l.amount);
            }
            out = poolBalance(l.netuid) - before;
            if (out == 0) revert NothingMinted();
            (bool ok,) = address(GAMMA).call(abi.encodeCall(IGamma.transferGamma,
                (l.coldkey, true, poolHotkey, true, l.hotkey, l.netuid, out)));
            if (!ok) {
                GAMMA.transferGamma(l.coldkey, true, poolHotkey, false, 0, l.netuid, out);
                emit GammaToBalance(id);
            }
            if (poolBalance(l.netuid) != before) revert NotMoved();
        }
        emit Delivered(id, out, false);
    }

    /// `fallbackDelay` after the reveal of a lock that was not delivered, sends the recipient's
    /// coldkey the plain TAO, or the alpha staked on `poolHotkey` (for a stake hotkey that is gone).
    /// Anyone may send it.
    function deliverPlain(bytes32 id) external {
        Lock storage l = _move(id, State.Revealed, State.Delivered);
        if (l.kind == Kind.Tao) revert NoFallback();
        if (block.timestamp < uint256(l.revealedAt) + fallbackDelay) revert TooEarly();
        emit Delivered(id, _plain(id, l, l.coldkey, poolHotkey), true);
    }

    /// After the deadline, returns an unrevealed lock to whoever locked it, alpha staked on
    /// `poolHotkey`. Anyone may send it.
    function refund(bytes32 id) external {
        Lock storage l = _move(id, State.Locked, State.Refunded);
        if (block.timestamp <= l.deadline) revert DeadlineNotPassed();
        emit Refunded(id, l.locker, _plain(id, l, MAPPING.addressMapping(l.locker), poolHotkey));
    }

    /// Pays a lock out to `coldkey` instead of where it would go: the plain TAO, or the alpha
    /// staked on `hotkey` (`poolHotkey` if zero), or the TAO for it once its subnet is gone. For
    /// a payout the chain refuses at its own coldkey. Only the payout's owner may send it: for a
    /// revealed lock, the EVM account whose Substrate account is its recipient's coldkey; after
    /// the deadline of an unrevealed lock, its locker.
    function sendTo(bytes32 id, bytes32 coldkey, bytes32 hotkey) external {
        Lock storage l = locks[id];
        bool revealed = l.state == State.Revealed;
        if (revealed ? MAPPING.addressMapping(msg.sender) != l.coldkey : msg.sender != l.locker) revert NotPayee();
        if (coldkey == 0 || coldkey == self) revert BadLock();
        emit SentTo(id, coldkey, hotkey);
        if (revealed) {
            _move(id, State.Revealed, State.Delivered);
            emit Delivered(id, _plain(id, l, coldkey, hotkey), true);
        } else {
            _move(id, State.Locked, State.Refunded);
            if (block.timestamp <= l.deadline) revert DeadlineNotPassed();
            emit Refunded(id, l.locker, _plain(id, l, coldkey, hotkey));
        }
    }

    /// Sets aside the TAO paid for the alpha of each pot whose registration is gone (dissolved,
    /// the chain done paying its stakers): the TAO the contract holds beyond what it owes. One pot
    /// gone gets all of it; several gone at once share it by the value of their alpha at the
    /// moving price last recorded. Waits while any subnet with open locks is still being dissolved
    /// (its TAO may be here already), and while no TAO has arrived for the pots gone. Anyone may
    /// send it.
    function settle() external {
        uint256 n = held.length;
        PotId[] memory gone = new PotId[](n);
        uint256 k = 0;
        uint256 weight = 0;
        for (uint256 i; i < n; i++) {
            PotId memory q = held[i];
            Pot storage p = pots[q.netuid][q.registration];
            if (p.gone) continue;
            // A subnet the chain is still paying out may have paid its TAO already: wait for it.
            if (SUBNET.isSubnetDissolving(q.netuid)) revert Dissolving();
            if (!_isGone(q)) continue;
            p.gone = true;
            gone[k++] = q;
            weight += _weight(p);
        }
        if (k == 0) revert NothingGone();
        uint256 balance = address(this).balance / WEI_PER_RAO;
        uint256 tao = balance > taoHeld ? balance - taoHeld : 0;
        if (tao == 0) revert NoTao();
        taoHeld += tao;
        uint256 left = tao;
        for (uint256 i; i < k; i++) {
            Pot storage p = pots[gone[i].netuid][gone[i].registration];
            uint256 share = i + 1 == k ? left : tao * _weight(p) / weight;
            left -= share;
            p.tao = uint64(share);
            emit Settled(gone[i].netuid, gone[i].registration, uint64(share));
        }
    }

    /// Records the moving alpha price of every pot whose subnet is live, so that pots gone at
    /// once share their TAO by today's value. Anyone may send it; keepers send it now and then.
    function refresh() external {
        uint256 n = held.length;
        for (uint256 i; i < n; i++) {
            PotId memory q = held[i];
            Pot storage p = pots[q.netuid][q.registration];
            if (p.gone || SUBNET.isSubnetDissolving(q.netuid) || _isGone(q)) continue;
            p.price = ALPHA.getMovingAlphaPrice(q.netuid);
        }
    }

    /// Gamma in the contract's own deposit on `netuid` (0 between calls).
    function poolBalance(uint16 netuid) public view returns (uint64 balance) {
        (,, balance,,,) = GAMMA.getGammaDeposit(netuid, poolHotkey);
    }

    function _registration(uint16 netuid) private view returns (uint64) {
        return SUBNET.getRegisteredSubnetCounter(netuid);
    }

    function _pool(uint16 netuid) private view returns (uint256) {
        return STAKING.getStake(poolHotkey, self, netuid);
    }

    /// Whether the pot's registration is gone (dissolved and paid out): the netuid was registered
    /// again, or has no pool and the contract no alpha left on it.
    function _isGone(PotId memory q) private view returns (bool) {
        if (_registration(q.netuid) != q.registration) return true;
        return ALPHA.getTaoInPool(q.netuid) == 0 && _pool(q.netuid) == 0;
    }

    function _weight(Pot storage p) private view returns (uint256) {
        return uint256(p.alpha) * (p.price + 1);
    }

    /// Refuses a lock whose subnet was dissolved and its netuid registered again since it locked.
    function _sameSubnet(Lock storage l) private view {
        if (_registration(l.netuid) != l.registration) revert SubnetGone();
    }

    function _store(Lock memory l) private returns (bytes32 id) {
        if (l.amount < MIN_AMOUNT || l.deadline <= block.timestamp || l.deadline > block.timestamp + MAX_LIFE
            || l.coldkey == 0 || l.coldkey == self || l.hotkey == poolHotkey) revert BadLock();
        id = keccak256(abi.encode(msg.sender, l.hashlock));
        if (locks[id].state != State.None) revert IdTaken();
        locks[id] = l;
        emit Locked(id, msg.sender, l.kind, l.netuid, l.hashlock, l.amount, l.deadline);
    }

    function _move(bytes32 id, State from, State to) private returns (Lock storage l) {
        l = locks[id];
        if (l.state != from) revert WrongState();
        l.state = to;
    }

    /// Sends the lock's TAO to `coldkey`, or its alpha staked on `hotkey` (`poolHotkey` if zero).
    function _plain(bytes32 id, Lock storage l, bytes32 coldkey, bytes32 hotkey) private returns (uint64) {
        if (l.kind == Kind.TaoToGamma || l.kind == Kind.Tao) {
            taoHeld -= l.amount;
            _sendTao(coldkey, l.amount);
            return l.amount;
        }
        return _sendAlpha(id, l, coldkey, hotkey == 0 ? poolHotkey : hotkey);
    }

    /// Sends the lock's alpha from `poolHotkey` to `coldkey`, staked on `hotkey`; or, once its
    /// subnet is gone, its share of the TAO set aside: in proportion to its alpha, the last lock
    /// out taking what is left.
    function _sendAlpha(bytes32 id, Lock storage l, bytes32 coldkey, bytes32 hotkey) private returns (uint64 out) {
        Pot storage p = pots[l.netuid][l.registration];
        if (p.gone) {
            out = uint64(uint256(p.tao) * l.amount / p.alpha);
            p.tao -= out;
            taoHeld -= out;
            _spent(l.netuid, l.registration, l.amount);
            _sendTao(coldkey, out);
            emit PaidInTao(id);
            return out;
        }
        out = _alphaOf(l);
        _spent(l.netuid, l.registration, l.amount);
        uint256 had = _pool(l.netuid);
        if (hotkey == poolHotkey) STAKING.transferStake(coldkey, poolHotkey, l.netuid, l.netuid, out);
        else STAKING.transferStakeAndHotkey(coldkey, poolHotkey, hotkey, l.netuid, l.netuid, out);
        _moved(had, _pool(l.netuid), out);
    }

    /// Checks that `amount` of alpha left `poolHotkey` (a rao or two less if the chain rounds a
    /// share down): a precompile that returned without moving it would leave the lock unpaid.
    function _moved(uint256 had, uint256 have, uint64 amount) private pure {
        if (have > had || had - have + 2 < amount) revert NotMoved();
    }

    /// The lock's alpha: its amount, or what is left on `poolHotkey` if less (the last lock out
    /// may find a rao or two short if the chain rounds a share down).
    function _alphaOf(Lock storage l) private view returns (uint64) {
        _sameSubnet(l);
        uint256 have = _pool(l.netuid);
        if (have == 0) revert SubnetGone(); // its alpha paid out in TAO: `settle` first
        // forge-lint: disable-next-line(unsafe-typecast) (have < l.amount, a uint64)
        return have < l.amount ? uint64(have) : l.amount;
    }

    /// Takes a paid-out lock's alpha off its pot, and drops the pot once it is empty.
    function _spent(uint16 netuid, uint64 registration, uint64 amount) private {
        Pot storage p = pots[netuid][registration];
        p.alpha -= amount;
        if (p.alpha != 0) return;
        PotId memory last = held[held.length - 1];
        held[p.index - 1] = last;
        pots[last.netuid][last.registration].index = p.index;
        held.pop();
        delete pots[netuid][registration];
    }

    /// The TAO leaves this contract with the call's value; the precompile passes it on.
    function _sendTao(bytes32 coldkey, uint64 rao) private {
        IBalanceTransfer(0x0000000000000000000000000000000000000800).transfer{value: rao * WEI_PER_RAO}(coldkey);
    }
}
