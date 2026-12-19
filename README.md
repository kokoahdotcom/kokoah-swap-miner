# Kokoah Swap miner

The program a swap miner runs to fill [Kokoah Swap](https://kokoah.com) trades on Bittensor subnet 39. It quotes the orders at Kokoah Swap's gateway, fills those it wins with your own funds, and settles each one with hash locks on both chains. No one else holds your coins at any point.

**Swaps are not open yet: they open soon,** and [kokoah.com/swap](https://kokoah.com/swap) says when. **Don't register before then.** The contracts are not live yet: their addresses come as an [update](#update) before swaps open. You can set everything else up now. Until then the program checks your set-up, says that Kokoah Swap isn't open yet, and waits.

How swap mining works, and how it is scored and paid, is in the subnet's [miner guide, section 13](https://github.com/kokoahdotcom/kokoah-subnet/blob/main/docs/miners.md#13-swap-mining). This page is about running the program, with the steps to register.

## What you need

- **A server that stays on:** Ubuntu 24.04 (it has Python 3.12), 1 GB of free memory, and [uv](https://docs.astral.sh/uv/). No port has to be open: the program only calls out.
- **An EVM key made with btcli**, for this program only. One key works on every chain: the same address on Ethereum, Base, Arbitrum and BNB Chain, its `T…` form on Tron, and its own account on Bittensor.
- **A miner UID on subnet 39, registered from that key:** see [Register](#register). The program never registers by itself: without a UID it runs, but does not quote.
- **Funds under that key,** for the orders you want to fill: see [Funds](#funds).

## Install

```sh
sudo install -d -o "$USER" /opt/kokoah-swap-miner
git clone https://github.com/kokoahdotcom/kokoah-swap-miner /opt/kokoah-swap-miner
cd /opt/kokoah-swap-miner
uv sync --locked --python /usr/bin/python3.12
uv run miner.py --help
```

`uv.lock` pins every package by its hash, so you install exactly the ones this version was tested with.

## Register

`btcli` comes with the subnet's tools. Install them on the computer with your Bittensor wallet:

```sh
git clone https://github.com/kokoahdotcom/kokoah-subnet
cd kokoah-subnet && uv sync
```

Every `btcli` command on this page runs in that folder. **Now,** make a hotkey and the EVM key, and send the key some TAO:

```sh
uv run btcli wallet new-hotkey -w my-wallet -H my-hotkey
uv run btcli evm key new --name swap -w my-wallet
uv run btcli evm fund --evm-key my-wallet/swap --amount-tao 1 -w my-wallet --network finney
```

**Back up `~/.bittensor/wallets/my-wallet/evmkeys/swap` and its password.** Your wallet's recovery phrase doesn't restore this key, and it alone controls the UID, its pay and its funds. The TAO pays for the registration, the gas and your first swaps: change the amount to fit.

**On the day you start, before your first swap,** look at the price and register:

```sh
uv run btcli subnets burn-cost 39 --network finney
uv run btcli evm call neuron registerLimit 39 <hotkey ss58> 10000000 --evm-key my-wallet/swap -w my-wallet --network finney
```

- **When:** Don't register yet. Until swaps open there is nothing to earn with them, and a new UID is protected for only about 50 hours on a subnet that is full. Register on the opening day, before your first swap, best after 04:00 UTC: the UID is then still protected when the first swap pay arrives, at about 06:00 UTC two days later. If many register at once the price rises for a while: if `burn-cost` shows more than your limit, wait or raise the limit. A swap filled before you register is never paid.
- **The price:** the last number is the most you agree to pay, in rao: 10000000 is 0.01 TAO. On 17 December 2026 the price is 0.0005 TAO, plus about 0.01 TAO of gas.

`uv run btcli subnets metagraph 39 --network finney` then lists your UID. The program can run before that: it sees the new UID within a minute and starts to quote. Until then `check` marks the UID as `to do`. Everything else is in the [miner guide](https://github.com/kokoahdotcom/kokoah-subnet/blob/main/docs/miners.md#13-swap-mining).

## The key

`btcli evm key new --name swap -w my-wallet` ([Register](#register)) wrote the key to `~/.bittensor/wallets/my-wallet/evmkeys/swap`, encrypted with your password. The program reads that file as it is.

- **It is named as in btcli:** `--evm-key my-wallet/swap`. If the wallets are in another folder, add `--wallet-path DIR` or set `BT_WALLET_PATH`. `--keystore FILE` names the file itself.
- **The password** is asked for when the program starts. For a service it is a systemd credential ([below](#run-it-as-a-service)). `BT_WALLET_PASSWORD` works too, as in btcli, but other programs of your user can read it there.
- **The unlocked key stays in the program's memory.** It is never written to a file, logged or printed, and a crash leaves no copy of the memory on the disk. A plain private key is refused.
- **The program never makes a key.** If the file is not there, it stops and says so.

Keep a backup of the encrypted file and its password somewhere else. Whoever has both has your funds on every chain, and your miner UID: its coldkey is this key's Bittensor account, so your subnet pay is under this key too. Don't keep more on it than you need to fill orders.

To run on another machine than the one with your wallet, copy only that one encrypted file there. Your coldkey and your hotkeys never need to be on the server.

## Funds

The program quotes an order only if the key holds all that filling it takes, gas included, on top of what its other open orders need. So fund the chains and the directions you want; it leaves the other orders alone.

- **To fill buys** (the customer pays coins, and gets TAO, alpha or Gamma): **TAO** worth all that the customer pays, up to 0.03 TAO more for gas on Bittensor, and gas on the customer's chain.
- **To fill sales** (the customer sells TAO or alpha for coins): **the coin** the customer wants, on that chain, gas there, and a little TAO for gas on Bittensor. You get the TAO or alpha.

The gateway's smallest orders, in USD:

| Chain | Buy Gamma | Buy alpha | Buy TAO | Sell alpha or TAO |
|---|---|---|---|---|
| Base, Arbitrum, BNB Chain | 100 | 60 | 20 | 20 |
| Ethereum | 150 | 100 | 60 | 60 |
| Tron | 100 | 60 | 40 | 150 |

The least that fills one of them, at the prices of 17 December 2026 (TAO at 160 USD):

| Chain | A buy of Gamma, alpha or TAO | A sale | Gas there, for each |
|---|---|---|---|
| Base | 0.65, 0.40 or 0.13 TAO | 20 USDC, USDT or DAI, and 0.005 TAO | 0.00003 ETH |
| Arbitrum | 0.65, 0.40 or 0.13 TAO | 20 USDC or USDT, and 0.005 TAO | 0.0001 ETH |
| BNB Chain | 0.65, 0.40 or 0.13 TAO | 20 USDC or USDT, and 0.005 TAO | 0.0002 BNB |
| Ethereum | 0.96, 0.65 or 0.38 TAO | 60 USDC, USDT or DAI, and 0.005 TAO | 0.001 ETH |
| Tron | 0.65, 0.40 or 0.26 TAO | 150 USDT, and 0.005 TAO | 25 TRX for a buy, 80 TRX for a sale |

Hold several times that. Each order's funds are tied up until it settles, usually within the hour, and for up to about 30 hours if the customer walks away. No order is over 1,000 USD. Gas prices move: the program sets aside gas at twice the current price.

On Tron every transaction burns TRX for energy: about 12 TRX for a buy and 50 TRX for a sale. Each Tron trade pays you a fixed network cost for it, 4 USDT for a buy and 15 USDT for a sale, on top of your spread.

To take TAO or alpha out of the key's Bittensor account again:

```sh
# TAO, to your coldkey
uv run btcli evm send-to-ss58 --to <coldkey ss58> --amount-tao 1 --evm-key my-wallet/swap --network finney

# alpha, to your coldkey as alpha
uv run btcli evm call staking-v2 transferStake <coldkey ss58> <hotkey ss58> 39 39 1000000000 --evm-key my-wallet/swap -w my-wallet --network finney

# alpha, sold for TAO that stays under the key
uv run btcli evm stake remove --netuid 39 --amount-alpha 1 --hotkey <hotkey ss58> --evm-key my-wallet/swap --network finney
```

In `transferStake` the last number is the amount: 1000000000 is 1 alpha. `<hotkey ss58>` is the hotkey that the alpha is staked on: for your pay, the one you registered. For another subnet's alpha, put its number in the place of 39. Leave what your open orders need.

## Check your set-up

```sh
uv run miner.py check --evm-key my-wallet/swap
```

It prints your addresses, your miner UID, your balance on each chain, how many nodes answer, how small an order may be to carry its gas now, and whether the gateway is open. It asks for no password and sends nothing. Put right every line marked `to do`. A `note` only tells you something, for example that a chain without gas gets no quotes.

## Run it

```sh
uv run miner.py run --evm-key my-wallet/swap --spread-bps 50
```

- **`--spread-bps`** is what you keep of an order against the pool's price after the fee, in hundredths of a percent: `50` is 0.5%. Below 0 you give more than the pool does. It goes from `-200` to `200`. The best quote wins the order, so a smaller spread wins more of them. It is for buys of Gamma; `--liquid-spread-bps` is for buys of TAO and alpha and for sales, the same as `--spread-bps` unless you set it.
- **Gas comes off the quote, on top of your spread.** The program counts what a whole swap really uses on both chains, at the gas prices of now, and 5% more for transactions that fail or are sent twice. With TAO at 160 USD that is about 1.10 USD on Bittensor for a buy of Gamma (1.40 USD when it comes from alpha you hold), 0.70 USD for a buy of alpha, 0.20 USD for a buy of TAO, 0.14 USD for a sale of alpha and 0.08 USD for a sale of TAO. On the customer's chain it is 0.15 to 0.30 USD on Ethereum and about 0.02 USD or less on the others. On Tron the network cost pays for it. If gas gets dearer after your quote, you still fill the order.
- **On Gamma your lock holds 0.5% more than the quote promises,** in case the pool moves, and the buyer gets that too. It comes off the promise, not out of your spread.
- **The program keeps away from the 2% limit.** A swap more than 2% worse than the pool scores nothing, and the pool's price is read when the customer locks, after your quote. So no quote is worse than the pool by more than 1.5%, or by more than 1.9% on Gamma, where the buyer gets 0.5% back. That covers most moves of the first ten minutes, but not of the whole half hour that a customer has to lock. It also means that a spread over 150 (140 on Gamma) changes nothing.
- **`--min-order-usd 50`** leaves orders under 50 USD to others. Without it the program quotes every order that can carry its gas.
- **`--no-inventory`** delivers Gamma from TAO only, never from alpha you took in sales.

The log says what it quotes, locks, claims and pays out. Run one copy only: a second one on the same machine stops, and a second one elsewhere with the same key would promise the same funds twice.

### Small orders

What is left between the pool's price and that limit is 1.5% of an order (1.4% on Gamma), for the gas and your spread together. The gas comes first. On a small order your spread shrinks, and an order that can't carry its gas gets no quote; the log says so: `25.00 USD of Gamma can't carry about 1.09 USD of gas`. On 17 December 2026 the limit was at these sizes, in USD:

| | Buy Gamma | Buy alpha | Buy TAO | Sell alpha | Sell TAO |
|---|---|---|---|---|---|
| Base, Arbitrum, BNB Chain: a quote | 79 | 47 | 15 | 11 | 7 |
| with a whole spread of 0.5% | 123 | 71 | 22 | 16 | 10 |
| Ethereum: a quote | 97 to 109 | 63 to 76 | 31 to 43 | 29 to 43 | 25 to 39 |
| Tron: a quote | 82 | 50 | 17 | 25 | 20 |

The gateway's smallest orders ([Funds](#funds)) are larger than that, so all of them could be quoted. When gas gets much dearer, the smallest get no quote for a while.

`miner.py check` prints the limit for every chain at the prices of now. A spread below 0 lets smaller orders through: you then pay part of their gas yourself.

### Run it as a service

[`deploy/kokoah-swap-miner.service`](deploy/kokoah-swap-miner.service) runs it under systemd, as a user of its own that can write nothing but its state. systemd hands it the encrypted key and the password, and the password is stored encrypted for this machine only.

```sh
cd /opt/kokoah-swap-miner
sudo install -d -m 755 /etc/kokoah-swap-miner
sudo install -m 600 ~/.bittensor/wallets/my-wallet/evmkeys/swap /etc/kokoah-swap-miner/evm-key
systemd-ask-password "Password of the EVM key:" | sudo systemd-creds encrypt --name=evm-key-password - /etc/kokoah-swap-miner/evm-key-password.cred
sudo cp deploy/kokoah-swap-miner.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl edit --full kokoah-swap-miner
```

The last command opens your copy of the service file. Set your spread in its `ExecStart` line, and save. Change it there, not in this folder, so that `git pull` finds no changed file. Then start it:

```sh
sudo systemctl enable --now kokoah-swap-miner
sudo journalctl -fu kokoah-swap-miner
```

To get its alerts in Discord or Slack, put `KOKOAH_SWAP_ALERT_URL=https://…` (the webhook) in `/etc/kokoah-swap-miner/alert.env`, with mode 600.

| | |
|---|---|
| Its log | `sudo journalctl -fu kokoah-swap-miner` |
| Is it running? | `systemctl status kokoah-swap-miner` |
| Change its options | `sudo systemctl edit --full kokoah-swap-miner`, then `sudo systemctl restart kokoah-swap-miner` |
| Stop it | `sudo systemctl stop kokoah-swap-miner` |
| Start it again | `sudo systemctl start kokoah-swap-miner` |
| Check the set-up beside it | `uv run miner.py check --keystore FILE`, with your copy of the encrypted key |

**Before you stop it,** look at the log: let the swaps it has won finish first. While it is stopped it fills nothing, and an order it won and doesn't fill counts against it. After a restart it goes on with its open trades by itself. Don't stay down for over a minute while an order you won waits: after 90 seconds the program refuses it, because the price may have moved.

**Its state** is in `/var/lib/kokoah-swap-miner` (run by hand: `~/.kokoah-swap-miner`). It holds the secrets of the trades under way, so never delete it or share it while trades are open. The service and a run by hand each have their own: change from one to the other, or move to another server, only when no trade is open.

## Update

```sh
cd /opt/kokoah-swap-miner
git pull
uv sync --locked --python /usr/bin/python3.12
sudo systemctl restart kokoah-swap-miner
```

**Update once the contract addresses are there,** before swaps open. The program can't quote without them.

## Nodes

The program reads every chain through its nodes. `config/mainnet.json` names free public nodes for each chain, which is enough to start. They are shared and promise nothing, so a miner that wants to win orders should use its own.

**Every number must come from two nodes.** The program takes a customer's lock, and every price in a quote, only when two nodes of that chain say the same. One node that lies or fails can't change a price. You don't have to set anything up for this: the config names three to five nodes for each chain, and two for Tron. If you name your own, keep at least three for each chain, from different companies: then one can be out. With only one left answering, the program doesn't quote there.

**It quotes only where it could lock.** You may lock only once two nodes show that the customer's lock is final. So the program looks every minute, on every chain, whether two nodes could show that now, and quotes no order with a lock on a chain where they can't. Its log says which chain and why, and it starts again by itself.

The gateway waits 15 seconds for quotes. What your nodes must allow:

| What | Bittensor | Each other chain |
|---|---|---|
| While it waits for orders | about 30 requests a minute | about 25 requests a minute |
| A quote | 2 or 3 requests, with 3 to 10 calls in each, and one request to a second node | 1 request with about 10 calls, one request to each of two nodes, and every half minute two calls to each node for the gas price |

One request a second to Bittensor is enough, also for three orders at once. A node that counts each call of a batch must allow about 10 a second for a moment.

- **Log reads:** besides ordinary calls, at least two nodes of each chain must serve `eth_getLogs` over ranges of `log_chunk` blocks: 5,000 on Base and Arbitrum, 2,000 on Ethereum, 1,000 on Tron, and 500 on BNB Chain and Bittensor. Many free plans don't. A third node may give fewer: name it and the most blocks it gives in `log_max`, and a node that gives no logs in `no_logs`. For the public nodes the config has both.
- **Tron:** only two free nodes serve all that a trade needs, so while one is out the program quotes no Tron orders. One of them, TronGrid, takes about one call a second without a key. If you want Tron orders, get a free key there, or name a node of your own.
- **Bittensor:** the program keeps to 60 requests a minute to the main node. The others must be archive nodes: they are asked for older blocks.

To use your own nodes, write `/etc/kokoah-swap-miner/nodes.json`. Name only what you change:

```json
{
  "bittensor": {"rpc": "https://your-bittensor-node", "per_minute": 600},
  "base": {"rpc": "https://your-base-node", "rpc_fallbacks": ["https://base-rpc.publicnode.com", "https://base.api.pocket.network", "https://base.drpc.org"]},
  "ethereum": {"rpc": "https://your-ethereum-node", "log_max": {"https://your-ethereum-node": 500}}
}
```

**A node that needs a key:** never write the key in `nodes.json`. Put `{key}` in its place in the address, and name the file that holds the key:

```json
{
  "rpc_keys": {"https://base.example.com/v2/{key}": {"file": "base-node.key"}},
  "base": {"rpc": "https://base.example.com/v2/{key}", "rpc_fallbacks": ["https://base-rpc.publicnode.com", "https://base.api.pocket.network", "https://base.drpc.org"]}
}
```

The service gets the file with one more line in its service file: `LoadCredential=node-base-node.key:/etc/kokoah-swap-miner/base-node.key`. Run by hand, name the file's folder: `KOKOAH_SWAP_RPC_KEYS_DIR=DIR`. A node that takes its key in a header has `"header": "ITS-NAME"` beside `file`, and no `{key}`.

## The swaps it settled

```sh
uv run miner.py trades --evm-key my-wallet/swap --day YYYY-MM-DD --missing > trades.json
```

This reads the chains and prints the swaps your key settled on that UTC day, in the form of Kokoah Swap's daily list. With `--missing` it prints only those that the published list lacks: the file is ready for `kokoah-subnet swap add` in the miner guide. `[]` means that nothing is missing. One `swap add` takes at most 20 swaps, and a day takes at most 5 of them: split a longer list into files of 20. The command takes a few minutes; `--chain base` reads one chain only. It asks for no password, and works on any machine: `--address 0x…` takes the place of the key.

## Risks

- **Your key is on a server that is online.** Someone who takes over that server can take what the key holds. Keep the server for this program alone, log in to it with keys only, and keep only what you need on it.
- **The contracts are new** and have had no outside audit yet. That is why no swap may be over 1,000 USD.
- **Prices move.** You quote a price, then lock funds and wait for both chains to be final: on Ethereum, Base and Arbitrum about 20 minutes. What you give or get may be worth less by then. Your spread is your only cushion.
- **Funds can be tied up.** If a customer walks away after you lock, your lock comes back only after its deadline, up to about 30 hours later.
- **A stopped program costs you.** If you win an order and don't lock, or don't claim in time, you get strikes, and the gateway stops taking your quotes for a while: the miner guide has the rules. Your locked funds are not lost while you are offline: the trade completes, or they come back after their deadline.
- **Coins can be frozen.** The companies behind USDC and USDT can pause their coin or freeze an address. The program doesn't quote a coin that is paused, but one can be paused in the middle of a trade. If it freezes your address or the contract while your claim is on its way, you can lose that trade's coins.

### What can still cost you

The program fills only what its own quote says: it checks every award against the quote it saved, and refuses anything else. What each of the others can still do:

| Who | What it can still do |
|---|---|
| **A dishonest gateway** | Give you no orders, or strikes. Set your stock aside with orders nobody fills, for up to a minute and a half each. Hold back a customer's secret after you lock: your lock comes back after its deadline, up to about 30 hours later, and you have paid the gas. |
| **A dishonest customer** | Walk away after you lock, with the same cost, until it has 3 strikes in an hour. Lock only if the price moves its way within the half hour it has. Make its signed lock fail, for the gas. Push the pool up between your quote and your lock: the trade can then cost you your spread, the gas you counted and up to 0.75% more. |
| **One lying or broken node** | Stop your quotes. Make a fill late, which can be a strike. Make a transaction fail, for its gas. Make a Gamma lock hold up to all that the buyer pays: your spread, the gas you counted and the fee more than it needs. Make you buy the alpha of an order and not lock it: you keep the alpha. While another node is down, make you pay the highest gas price the program ever signs: 100 gwei on Ethereum, 50 gwei on Base, Arbitrum and BNB Chain. The dearest transaction of an ordinary trade, a buyer's signed lock (about 250,000 gas), then costs about 0.025 ETH on Ethereum, 0.0125 ETH on Base or Arbitrum, and 0.0125 BNB on BNB Chain. A customer whose address has code can make one take up to 500,000 gas, 1,500,000 on Arbitrum: at most 0.05 ETH on Ethereum, 0.025 ETH on Base, 0.075 ETH on Arbitrum and 0.025 BNB on BNB Chain. After Ethereum's Glamsterdam upgrade an ordinary signed lock takes about four times as much, and one with such a customer's code up to 1,400,000 gas: at most 0.14 ETH. |
| **Two lying nodes of one chain** | Anything. Take them from different companies. |

You run this program at your own risk: see the [license](LICENSE).

## Check the contracts

The sources of the three contracts are in [`contracts/src`](contracts/src), with the settings they are built with: `HashPayIn` on Bittensor, `TronEscrow` on Tron, and `HashEscrow` on the other chains. None of them has an owner, an admin or an upgrade path. To see that the deployed code is the same, with [Foundry](https://getfoundry.sh):

```sh
cd contracts && forge build --ast && cd ..
uv run contracts/verify.py
```

It compares the code on each chain with the code built here, byte for byte, and prints the few values that were set at the deployment, such as the address that receives the fees.

## Troubleshooting

| It says | What to do |
|---|---|
| `no key file …` | The path or the name is wrong. `btcli evm key list -w my-wallet` shows your EVM keys. |
| `wrong password …` | For the service, make `evm-key-password.cred` again. If you are sure of the password, the key file is damaged: use your backup. |
| The service ends with `status=243/CREDENTIALS` | `/etc/kokoah-swap-miner/evm-key` or `evm-key-password.cred` is missing, or was encrypted on another machine. |
| `no miner UID on subnet 39 belongs to this key` | [Register](#register) one from this key. If it had one, it lost its seat and needs a new one. |
| `not quoting …: too little … that is not promised to its other orders` | It needs more of that coin to take more orders at once. |
| `not quoting …: … USD of … can't carry about … USD of gas` | Nothing is wrong: the order is too small for the gas prices of now. |
| `not quoting …: no two nodes give the same numbers for it` | A node of that chain is slow, behind or wrong. If you see it often, use better nodes, or name a third one. |
| `not quoting orders with a lock on …: two nodes can't show it` | Too few nodes of that chain answer, or give logs. It starts again by itself. If you see it often, name a node of your own (see [Nodes](#nodes)). |
| `can't read its chain id from its node` | A chain's node doesn't answer. The program needs all six chains at its start; the service tries again every 30 seconds. |
| `another program is on 127.0.0.1:38940` | Another copy is running on this machine. |

## What is in here

- `miner.py`: the commands above.
- `services/` and `scripts/lib/`: the engine, as Kokoah Swap builds and tests it. In the code a swap miner is called a `filler`.
- `config/mainnet.json`: the chains, coins, price feeds, public nodes, limits and contract addresses.
- `tests/`: run them with `uv run python -m unittest discover -s tests`. They use no real chain.
