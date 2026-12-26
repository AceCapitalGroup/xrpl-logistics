# xrpl-logistics

Co-signed handoff records for trucking, timed by a public ledger that no party to the load controls.

**Status: early research. Testnet only. Not a product. No warranty.**

Not affiliated with, endorsed by or reviewed by FMCSA, USDOT or any other
agency. Nothing here is a registration, an insurance or bond filing, or a
government record, and nothing here replaces one. To check a company's
status, use FMCSA's own systems.

> **For a reviewer with ten minutes**
>
> - **What it is:** a test of one idea. Two parties at a dock sign the same
>   record, and only a salted hash of it is published.
> - **What it is not:** a product, a certified ELD, a filing system, or a
>   proposal to replace any government system.
> - **What is unproven:** that anyone in trucking wants it. No carrier, broker,
>   shipper or agency has used it.
> - **What it ran on:** XRPL Testnet. Ripple runs the primary servers there and
>   can reset the network. The saved runs show that the code works. They do
>   not show that the clock is independent.
> - **Where to push:** [docs/THREATS.md](docs/THREATS.md),
>   [docs/PRIVACY.md](docs/PRIVACY.md) and
>   [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md).

The article that explains this model and where it could fail:
[Verifiable Freight: A Distributed-Ledger Model for Logistics](https://medium.com/@AceX47/verifiable-freight-a-distributed-ledger-model-for-logistics-c387c25b92dc).

Ace Capital Group is exploring what a public
ledger can do for trucking and logistics: bills of lading, factoring, payment
on delivery, signed records at pickup and delivery, and checking who a
carrier or a broker is. This repository is the test case. It is in development. Nothing in it is
guaranteed, and it may fail. We publish it so the work can be read, run and
picked apart.

It shows how features of the XRP Ledger (XRPL) can serve US trucking
paperwork and payments. It has a core, and feature modules built on it.

## The one idea

Freight moves by handoffs: dock to driver, driver to dock. At each one, two
parties need to agree on the same facts at the same moment. Today each side
keeps its own copy, with its own clock. The broker who booked the load is at
neither dock. It works from what others send it.

The core does three things about that:

1. Both parties sign the **same record**.
2. The ledger gives the signing a **time neither of them controls**.
3. **Only a hash goes on the ledger.** Documents and personal data never do.

## What the ledger proves, and what it does not

It proves:

- the record **existed** at a certain time,
- the record **has not changed** since,
- **which accounts signed** it.

It does not prove:

- that the record was **true**. Two parties can sign a wrong pallet count.
- **who is behind an account**. An address is a key, not a company.
- that anyone **still has the record**. Lose it, and the hash proves nothing.

## Do you need a ledger?

Often not.

- If one trusted platform already serves every party, use its database.
- If you only need to show that a file existed on a date, use a standard
  timestamp service (RFC 3161). For that, this ledger adds nothing.
- If you only need to know who signed, an ordinary digital signature does it.

A ledger may help in two cases: when several firms that share no system must
sign one record in one step, or when a version that somebody kept back has to
show. Each module page says what the ledger adds for each step, and often the
answer is "little" or "nothing".

## Do not use this if

- you need a certified ELD, a legal filing, or a record that a law accepts;
- you may have to delete or correct the record. A stamp cannot be removed;
- you need a service that somebody is contracted to keep running. There is no
  service agreement, and test networks get reset;
- the pattern of who signs, with whom and when, must stay private. It is
  public. For a driver who signs every day, it is a work diary;
- you would put real personal data, real documents or real money through it.

## Who it is for

One line for each party in a load: what is here for it, and where to start.
[docs/PARTIES.md](docs/PARTIES.md) has the long version, with what is missing.

| You are | What is here for you | Start with |
|---|---|---|
| A carrier | A rate confirmation the broker cannot change, dock times both sides signed, proof that the linehaul is locked before you roll, a lock on your pay-to details, and a way to see who vouches for the broker's authority and bond. It does not look them up at FMCSA. | `tender`, `detention`, `paydelivery`, `payee`, `identity` |
| A dispatcher | A place on the carrier's list that lets you sign rate confirmations and nothing else, with an end date. Signed dock times for detention. | `driverkey`, `tender`, `detention` |
| A broker | A check at the dock that the truck is from the carrier you hired. Vouching for a carrier that its issuers can take back. A second place to look before you change bank details. | `tender`, `identity`, `payee` |
| A shipper | A pickup check of the carrier, the driver and the truck, and a bill both sides signed. | `tender`, `bol` |
| A receiver | A delivery record the driver also signed, with shortage, overage, damage, refused freight and the seal. Arrival and departure times neither side can move. | `bol`, `detention` |
| A factor | An invoice the payer approved, tied to a signed delivery with its exceptions shown, and a check for a second sale on this ledger. | `factoring`, `payee` |
| An insurer or a surety | A statement only you can make and only you need to take back, with a public record of when it was good. | `identity` |
| An ELD provider | A way to show that a certified log was not changed later, outside your own platform. Not a certified ELD. | `eld`, `driverkey` |
| An enforcement officer | Today, one QR code that checks the signatures on a bill of lading. A design, not built, for a repair statement signed by the shop and an inspection record, with a read-only check anyone can run. | `roadside`, [docs/ENFORCEMENT.md](docs/ENFORCEMENT.md) |

It does not track a truck between stops, file a cargo claim, or move real
money. Nobody in the trade has used it.

## What is in the core

| Module | What it does |
|---|---|
| `xrpl_logistics/record.py` | Turns a record into one exact hash. Splits it into fields, so one field can be shown without the others. No network needed. |
| `xrpl_logistics/stamp.py` | Puts a hash on the ledger in a transaction that changes nothing else, and reads it back. |
| `xrpl_logistics/handoff.py` | The co-sign. Either one all-or-nothing Batch on the ledger, or signatures made offline and stamped later. |
| `xrpl_logistics/tokens.py` | A test dollar for feature modules: trust lines, payments, and escrows that hold tokens. |
| `xrpl_logistics/net.py` | The testnet guard, sending, Batch plumbing, test wallets, and a recorder for example runs. |
| `xrpl_logistics/qr.py` | A small QR code encoder in plain Python, for the roadside module. No network needed. |

## Feature modules

| Module | What it does |
|---|---|
| [`tender`](docs/modules/tender.md) | A rate confirmation both sides sign, and a check at the dock that the truck is from the carrier the broker hired. It cannot stop a carrier that helps the second truck. |
| [`bol`](docs/modules/bol.md) | Bills of lading: the straight bill, and the order bill that is given up at delivery. |
| [`paydelivery`](docs/modules/paydelivery.md) | Pay on delivery, a fuel advance, and a holdback with an arbiter. |
| [`factoring`](docs/modules/factoring.md) | Invoice factoring, with a check that the invoice was not already sold on this ledger. A sale on paper is not seen. |
| [`identity`](docs/modules/identity.md) | Who a carrier or a broker is: statements from an insurer, a surety and others who know it, which they can take back. Checked against the USDOT and MC numbers on the booking. |
| [`driverkey`](docs/modules/driverkey.md) | A list of who may sign for a carrier, drivers and dispatchers, and a way to cut one off when a phone is lost. |
| [`eld`](docs/modules/eld.md) | A driver's certified log on the ledger's clock, so a later edit shows. Not a certified ELD. |
| [`detention`](docs/modules/detention.md) | How long the truck waited at the dock, on two co-signed ledger times, and a capped payment for it: as a promise, or with the cap locked up front in an account that needs two of three signatures. |
| [`fuel`](docs/modules/fuel.md) | A diesel price feed, a fuel surcharge worked out from it, and a fuel advance that can only be spent at the truck stop the broker approved. |
| [`livestock`](docs/modules/livestock.md) | A livestock haul: head count on and off, dead and downers, and rest stops against the 28-hour limit. |
| [`roadside`](docs/modules/roadside.md) | A QR code for one co-signed record, and a small local page that says verified or refused. |
| [`payee`](docs/modules/payee.md) | The payee-change lock: new pay-to details need two of three keys and a wait, so a payer who checks the lock will not follow bank details from a stolen mailbox. |
| [`fmcsa`](docs/modules/fmcsa.md) | Optional and read-only: what FMCSA's public data said about a USDOT number, next to the booking. It uses no ledger, and it does not show who you are dealing with. |

Each one is a file in `xrpl_logistics/` with an example in `examples/`.
`app/roadside.py` is a small page, served on this machine only, that checks a
scanned QR code. The
list of examples, in order, is in [examples/README.md](examples/README.md).

## One load, from tender to payment

`examples/13_one_load.py` runs a single made-up load through five of the
modules, with one public label on every transaction: the tender, the
carrier's driver list, a locked linehaul, the dock's check of the carrier,
the driver and the truck, the bill of lading at pickup and delivery, a wait at the receiver's dock, and both payments. Then someone who
was not there checks all of it again from a short load file and the ledger.

From `results/13_one_load.json`, testnet, 2026-12-26 (UTC). Not counting
setup, the load took 12 transactions and 735 drops in fees, and 141 seconds
on the ledger's clock.
14 checks verified and 9 were refused as they should be.

Running the modules together brought out six things. They are limits of
this design, not bugs:

1. One label ties the load together, and the bill of lading carries the
   rate confirmation's root. The shipper's dock is no party to the rate
   confirmation, so it signs for that root as a number the carrier gave it.
2. Delivery takes two Batches, not one: the co-signed delivery record, then
   the stamps that release the linehaul. A dock could sign the first and
   hold back the second.
3. The linehaul is locked before pickup. The carrier is paid in full even
   if the delivery record shows a shortage. The shipper or receiver must
   still file a cargo claim. Nothing here files one.
4. At the pickup dock the carrier's key and the driver's key both sign the
   dock's code, and the clerk compares the truck with the rate
   confirmation. The driver is still tied to the carrier only by the
   carrier's own published driver list.
5. The linehaul lock is public, with its amount. Anyone who knows the
   carrier's account can read what the broker pays for this load. That
   includes the shipper's dock. `paydelivery.private_terms` was added
   because of this: a lock between two payment accounts that does not
   point at the load. This run still uses the plain lock.
6. Detention is paid from a Check, which is a promise. The linehaul is paid
   from a lock, which is not.

Not in that run: factoring, carrier identity, ELD logs, the fuel clause,
livestock, the QR code and the payee-change lock. Each has its own example.

## Run it

You need Python 3.9 or newer and `xrpl-py` 4.5.0 or newer.

```
pip install -r requirements.txt       # or: pip install .
python examples/00_core.py            # the whole core on testnet, about two minutes
python examples/01_tokens.py          # test tokens and token escrows, about two minutes
python examples/13_one_load.py        # one load from tender to payment, about four minutes
python -m unittest discover -s tests  # offline tests, about ten seconds
```

The first example makes three test wallets (a shipper's dock, a carrier's driver,
a receiver's dock) and a made-up load. It stamps the record, co-signs a
tender and a pickup on the ledger, co-signs a delivery offline, and shows
two fields of the record to an outsider. Then it tries nineteen things
that must be refused, and prints each refusal. Every name and number in it is
fake.

The code refuses to run on any network but testnet and devnet. Wallets are
made fresh from the faucet and live in memory. No seed or private key is
printed or saved.

## Check a saved run yourself

Every saved run lists its transactions. This asks a public testnet server
for each one and compares the result, the ledger and the fee with the file.
It sends nothing.

```
python examples/check_run.py                         # every saved run
python examples/check_run.py results/13_one_load.json
```

On 2026-12-26 all 352 transactions in the 16 saved runs agreed. Test
networks are reset now and then. After a reset the old transactions are
gone, and a new run of an example makes a file that checks again.

## A real run

From `results/00_core.json`, testnet, 2026-12-24. Ten transactions, 605 drops in fees,
12 checks verified and 19 refused as they should be.

| Step | Fee (drops) | Ledger | Transaction |
|---|---|---|---|
| stamp packet root | 10 | 764851 | [`EB5CF8534B75E6D8...`](https://testnet.xrpl.org/transactions/EB5CF8534B75E6D86DD39FA06F56EACFDF284DE526E43D526CE1651A519F8640) |
| tender co-sign, 3 parties | 70 | 764854 | [`E4EDA71842729B87...`](https://testnet.xrpl.org/transactions/E4EDA71842729B877E79FE479FEBC47CC998FEC94E6C1E79F8F8C396AFA16928) |
| pickup co-sign, 2 parties | 50 | 764857 | [`D3B75A3E1DE2225C...`](https://testnet.xrpl.org/transactions/D3B75A3E1DE2225CAB8188BF18311108A85730A01C9C2BA85E78AFD56CC03FAC) |
| delivery signatures stamped | 10 | 764860 | [`A4D1207510FC77A6...`](https://testnet.xrpl.org/transactions/A4D1207510FC77A69ECCA446869EDEE55C6E28E146277500931C5A98B403825D) |
| hollow Batch: tesSUCCESS, no stamps | 50 | 764866 | [`1A79DC67EDFB070C...`](https://testnet.xrpl.org/transactions/1A79DC67EDFB070C9112CAC64D3A4CE826B115AE983799A19B108391E407AC18) |
| receiver delegates one small setting | 10 | 764871 | [`8FA5605A9F6C5F42...`](https://testnet.xrpl.org/transactions/8FA5605A9F6C5F420465AC8EAFABC96C01935E51D4E4988C283254B25B44F927) |
| stamp sent by the delegate | 10 | 764873 | [`58F222D99102673C...`](https://testnet.xrpl.org/transactions/58F222D99102673CE5027E9911740A0E7EC279275E7943169F399D6F8F97B416) |
| receiver sets a regular key | 10 | 764875 | [`2F9D02575692540F...`](https://testnet.xrpl.org/transactions/2F9D02575692540FC0633362001F8DBB9577EF44519B2EFF993B88710B303E37) |
| escrow locked on a code | 10 | 764877 | [`FBE32063E15DC0EC...`](https://testnet.xrpl.org/transactions/FBE32063E15DC0ECC029AD232336A0ECE86C0B1006AF240CB3937FFD162AC789) |
| escrow opened with the code | 375 | 764879 | [`3CD779FC6CBC0F41...`](https://testnet.xrpl.org/transactions/3CD779FC6CBC0F41093CA3C39B4500022E83CFC71074044925A9AB90EA10AF3D) |

The fifth row is on purpose: a Batch the ledger reports as `tesSUCCESS` that
recorded nothing. The verifier refuses it. Test networks are reset now and
then, so these links will stop working one day.

## Limits

- The ledger keeps what it is given. It cannot tell a true record from a
  false one.
- Who signed with whom, and when, is public. Only the content is hidden.
- The clock is good to about ten seconds, not to the second.
- The core co-sign takes accounts that sign with one key. Two modules use
  signer lists (`paydelivery`, `payee`); a signer list cannot co-sign a
  handoff yet.
- We read the federal rules named in these pages, some of them only through a
  summary, and give the citations. No lawyer or agency has checked our
  reading. Nothing here is compliance advice.
- No carrier, dispatcher, broker, shipper, receiver, factor or insurer has used
  or reviewed this.

The full list, and the reasons for each design choice, are in
[docs/DESIGN.md](docs/DESIGN.md).

## Docs

- [docs/DESIGN.md](docs/DESIGN.md): the idea, the two ways to co-sign and
  when to use each, what stays off the ledger, the limits.
- [docs/CORE.md](docs/CORE.md): the public functions of `record`, `stamp`,
  `handoff`, `tokens` and `net` with short examples, the exact memo format
  and Merkle rules, and notes for people building on this.
- [docs/modules/](docs/modules/): one page for each feature module.
- [docs/THREATS.md](docs/THREATS.md): who could attack this, and what is not
  stopped.
- [docs/PRIVACY.md](docs/PRIVACY.md): what a stamp tells the world, and what not
  to put in a record.
- [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md): the ledger features each module
  needs, who runs the test networks, and what happens when they stop.
- [examples/README.md](examples/README.md): every example, what it shows,
  and where its saved run is.

## License

MIT. See [LICENSE](LICENSE).
