# Dependencies: what has to keep working

This code depends on one public ledger, on features of that ledger, and on
one Python library. This page says which, and what happens when one fails.

## Ledger features each module needs

A feature of the XRP Ledger is called an amendment. A network either has it
switched on or it does not. The six below were looked up on 2026-12-25.
This project does not run on the main network, and the code refuses it. The
last column is there because a reader will ask.

| Amendment | Used for | Testnet | Devnet | Main network |
|---|---|---|---|---|
| BatchV1_1 | Every co-sign on the ledger | on | on | on |
| Credentials | `identity`, `payee` | on | on | on |
| TokenEscrow | `tokens`, and the locks in `paydelivery`, `detention`, `factoring` | on | on | on |
| PermissionedDomains | The gate in `identity` | on | on | on |
| MPTokensV1 | The fuel advance in `fuel` | on | on | on |
| PriceOracle | The price feed in `fuel` | on | on | on |

By module:

| Module | Needs Batch? | Also needs |
|---|---|---|
| `record`, `qr` | no | Nothing. No ledger at all |
| `stamp` | no | Plain transactions with a memo |
| `handoff` | For a co-sign on the ledger. Not for offline signatures | |
| `tender` | yes | NFTs, minted with an offer in one step |
| `bol` | yes | NFTs, for the order bill |
| `paydelivery` | For a delivery that pays in one step | TokenEscrow, signer lists |
| `factoring` | yes | NFTs, TokenEscrow |
| `identity` | no | Credentials, PermissionedDomains, decentralized identifiers (DID), deposit approval |
| `driverkey` | Only to check a co-sign | Delegated rights and Tickets, for two of the ways it compares |
| `eld` | For a co-sign with the carrier. Not for the driver alone | |
| `detention` | yes | TokenEscrow, Checks, signer lists |
| `fuel` | For the rate confirmation and the pickup | PriceOracle, MPTokensV1, Clawback |
| `livestock` | yes | |
| `roadside` | It checks a Batch co-sign | |
| `payee` | For a change that swaps the details in one step | Credentials, signer lists |

The status of the features in the last column that are not in the first table
was not checked here. The saved runs in `results/` used them on testnet.
No saved run is from devnet.

## Batch is new

Every co-sign on the ledger depends on Batch. Its history matters.

- The first version was withdrawn in February 2026, before it was active. A
  serious flaw had been found.
- The replacement, BatchV1_1, went live on the main network on 2026-10-09,
  according to press reports.
- xrpl.org has a [report](https://xrpl.org/blog/2026/vulnerabilitydisclosurereport-bug-20261009)
  on server version 3.4.1. It describes a second Batch flaw, fixed before
  activation. It also describes a separate payment bug, later rated critical,
  that could have created new XRP. It says no use of it was found.
- xrpl-py 4.5.0 signs the older Batch format. So this project has its own
  signing code, `net.sign_batch_v1_1`. It has had no outside review.

If Batch were withdrawn again, co-signing on the ledger would stop. Offline
signatures with one plain stamp (`sign_detached`, `stamp_detached_bundle`) do
not need it.

## Who runs the test networks

xrpl.org [says](https://xrpl.org/docs/concepts/networks-and-servers/parallel-networks)
that Testnet and Devnet do not have a diverse set of validators, that Ripple
runs the primary servers, and that it can reset them at any time.

So the saved runs show that the code works. **They do not show that the clock
is independent.** On these networks one company runs it.

Testnet was last [reset](https://xrpl.org/blog/2026/testnet-devnet-reset) on
2026-11-25. The stated cause was the crash of a single full-history server. All
Testnet data was deleted. After the next reset, no transaction in `results/`
will be found.

## If the network stops

Nothing can be stamped, and nothing can be checked against the ledger. Two
parties can still sign offline and stamp later, if the signatures have not
expired by then. Keep paper.

There is no service agreement. Nobody is under contract to keep a network or a
public server running, or to answer a call. The main network is reported to
have stopped for about an hour in February 2025. That was not checked here.

## If a server drops old history

A server need not keep every old ledger. One that has dropped a ledger cannot
answer for a record in it. No one in this project keeps history for years.

At signing time, save the transaction and the ledger header with the record.
That makes the record easier to argue for later. No function here checks a
record from such a saved copy.

## Fees are paid in XRP

Every transaction costs a fee in XRP, and every account and most ledger objects
lock some XRP. XRP is a traded asset, and its price moves. On a test network
it is free and worth nothing. In real use, somebody would have to buy it and hold it. The
module pages give the measured fees and reserves.

## Software

| Part | Version | Note |
|---|---|---|
| Python | 3.9 or newer | |
| xrpl-py | 4.5.0 or newer, below 5 | The only package this needs. The notes in [CORE.md](CORE.md#notes-for-builders) list its bugs that this code works around |

## Without this ledger

`record.py` uses no ledger. The packet, its root and the disclosures work with
any service that can put a trusted time on 32 bytes, such as a timestamp
service (RFC 3161). The stamp, the co-sign and the feature modules are written
for this ledger. Moving them would mean writing them again.
