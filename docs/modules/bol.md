# Bill of lading: straight bill and order bill

Module `xrpl_logistics/bol.py`. Example `examples/03_bol.py`.
Testnet only. All names, numbers and documents are made up.

## The trucking problem

The bill of lading is the receipt for the freight, and on paper each side keeps
its own copy. When pieces are short, a pallet is crushed or a seal number does
not match, carrier, shipper and receiver argue over whose copy is right, and the
one with the weaker paper pays. An order bill, rare in US trucking today, adds a
risk: the freight goes to whoever holds the bill. If the carrier releases the
load without taking the bill back, the bank or seller still holding it is left
with paper and no freight.

## How it works

| | Straight bill | Order bill |
|---|---|---|
| Who gets the freight | The receiver named on it | Whoever holds it |
| On the ledger | Two co-signs | Two co-signs and one NFT |
| Given up at delivery? | No | Yes, in the same Batch as the delivery |

### Straight bill

1. **The bill.** `make_bill` puts the shipper, consignee, carrier, USDOT
   number, VIN, pieces, weight, commodity, seal number, freight terms and the
   digest of the document image in a `Packet`. It may also carry the origin
   and destination, the MC number, the trailer number, a PO number, a load
   number, the broker, who loaded and counted (`counted_by`: shipper or
   driver), and the root of the rate confirmation (`rate_root`). An unsealed
   load has the seal number `none`. Each party rebuilds the packet from the
   full copy before signing its root.
2. **Pickup.** Shipper's dock and driver co-sign the root: one all-or-nothing
   `Batch` of two `AccountSet` stamps, kind `bol-pickup`.
3. **Delivery.** `make_delivery` makes a second packet: the bill's root, the
   pieces received, the seal found on the doors, and the exceptions: pieces
   short, over, damaged and refused, whether the seal matched, a note, and
   the word clean. Driver and receiver's dock co-sign it the
   same way, kind `bol-delivery`. The bill's root inside it chains the two.
4. **Check.** `verify_straight_delivery` checks both co-signs, the link, the
   order in time, and that the exceptions are shown.

### Roadside

The driver shows three fields: USDOT number, VIN and seal number.
`verify_roadside` takes the root from the pickup on the ledger, checks the
three against it, and compares them with what the checker reads off the truck.
The checker sees no shipper, no consignee and no freight terms. A disclosure
that shows more than the three is refused.

### Order bill

1. **Pickup.** As above. The packet says `bill_type: order`.
2. **Issue.** The carrier sends one `NFTokenMint`. Its URI is
   `xrpl-logistics:order-bill:<root>`, and a memo stamps the root. The same
   transaction offers the NFT to the shipper for zero. The shipper sends
   `NFTokenAcceptOffer`. The only flag is "transferable": the carrier cannot
   burn the bill in someone's hands or change its URI.
3. **Look before taking.** A bank or buyer runs `verify_order_bill`: pickup
   co-signed, right carrier, safe terms, the first NFT the carrier ever made for
   this root, and held by the account that offers it. The proof shows one field.
   Ask for the full bill too, and rebuild its root with
   `Packet.from_private_dict`: a proof cannot rule out a second field of the
   same name.
4. **Endorse.** The holder sends `NFTokenCreateOffer`: a sell offer for zero, to
   one named `Destination`, with an end time. That account sends
   `NFTokenAcceptOffer`. `accept_bill` reads the offer first, because accepting
   an offer pays its price.
5. **Deliver against surrender.** One all-or-nothing `Batch` holds three inner
   transactions: the driver's stamp of the delivery record, the receiver's
   stamp of the same record, and the receiver's `NFTokenBurn`. The driver signs
   last and submits. The receiver's approval does not cover the fee, so
   `check_release` and `submit_release` refuse one above 0.1 XRP. They also
   refuse a memo or any other extra field on the Batch itself, and so does
   `verify_order_delivery`. No approval covers those either.
   **The doors stay shut until `submit_release` returns.**
6. **Check.** `verify_order_delivery` checks everything from pickup to burn.

**An approval runs out.** `build_release(..., window=20)` puts an end, about a
minute away, on the Batch and on every transaction in it. The receiver's
approval covers the inner ends, so the driver cannot use it later. Before
signing, each side runs `check_release(..., client=client)`. It refuses an inner
transaction with no end, one whose end has passed, and one whose end is more than
`max_window` ledgers away (`MAX_WINDOW`, 40). Leave `client` out and only a
missing end is refused: `details["expiry_checked"]` is then `False`.
`submit_release` always checks all of it. If you build with a `window` above 40,
pass a larger `max_window` to both.

**One Batch does hold all of it.** No fallback was needed. When a stranger
tried, with the driver going along, the burn could not apply, so neither stamp
was recorded. The ledger still called that Batch `tesSUCCESS` and charged 60
drops. `submit_release` raises `BatchNotApplied`, and the verifier refuses it.

**Why a burn and not a return to the carrier.** A return needs an offer and an
acceptance by the carrier's own account, and leaves a live token that could go
out again. A burn is final. The driver's signature covers the whole Batch, so
the record still shows that the carrier's side took part in the surrender.

### Who held it at ledger N

`who_held(client, mint_tx, n)` gives the holder and the endorsement chain. The
server the core uses does not offer `nft_info` or `nft_history` (it answers
`unknownCmd`; they need a Clio server). So the chain is rebuilt with
`account_tx`: start at the mint, read that holder's transactions until the NFT
moves, go to the next holder, and repeat. The result is then compared with
`account_nfts` for the last holder at that ledger. If the two differ, or the
server lacks part of the history, there is no answer rather than a guess.
`verify_holder` asks the same question about one account. Neither checks that the
NFT is the original bill. `verify_order_bill` does, at any ledger you name. The
chain from the example was compared by hand with `nft_history` on a public
Clio testnet server. The mint, every transfer and the burn matched.

## What the ledger proves and what it does not

It proves:

- shipper and driver signed this exact bill, and when,
- driver and receiver signed this exact delivery record, with these exceptions,
- which account held the order bill at any ledger the server still has, and every
  step before that,
- the receiver held the order bill when it was surrendered. An NFT burns once,
  so an order bill has one verified delivery at most.

It does not prove:

- that the count, the weight or the condition was true,
- that the freight left the trailer. The Batch joins two records. The driver
  has to keep the doors shut until it lands,
- which company or person is behind an account,
- that there is only one bill for one load. The verifier refuses a second NFT
  for the same root, even if shipper and driver sign the pickup again to match.
  It cannot see that shipper and driver signed two different
  bills for the same freight.

Whether holding the NFT amounts to legal "control" of a document of title is a
question for a lawyer.

**Does the ledger beat a plain database here?**

| Step | What the ledger adds |
|---|---|
| Straight bill co-signs | Little. The two signatures do most of the work. The ledger adds a clock neither side runs |
| Roadside check | Little. The salted hashes do the work. The ledger shows the root is the one signed at pickup |
| One holder at a time, passed between firms | A lot, when the firms share no system. Inside one trusted platform, a database does the same |
| Surrender and delivery together | A lot. Nobody has to run the exchange, and that Batch cannot land by half |
| Two bills for one load | Nothing |

## Measured cost

Testnet, 2026-12-24, base fee 10 drops, from `results/03_bol.json`.

| Load | Transactions | Fees |
|---|---|---|
| Straight bill: pickup, delivery | 2 | 100 drops |
| Order bill with no endorsement: pickup, mint, shipper takes it, release | 4 | 130 drops |
| Each endorsement: offer, acceptance | 2 | 20 drops |
| Order bill with two endorsements, as in the example | 8 | 170 drops |

The no-endorsement row is worked out from the measured steps: 50 + 10 + 10 + 60.

| Reserve, at 0.2 XRP an item | Items | Until |
|---|---|---|
| Straight bill | 0 | |
| Carrier, after the mint | 2 (the NFT's page and the offer) | the shipper takes it |
| Holder | 1 (a page holds up to 32 NFTs) | it is passed on or surrendered |
| Holder with an open endorsement | 1 more | the offer is taken or cancelled |

After the surrender the receiver's count was back to zero. Every account also
needs the 1 XRP base reserve. The whole example is 17 transactions and 510
drops, refusals included.

## Limits and open questions

- **A delivery note is not a cargo claim.** The record shows what both sides
  saw at the dock. A claim still has to be filed in writing with the carrier,
  within the time the bill allows. Federal law does not let a carrier set
  less than nine months for that (49 U.S.C. 14706(e)). Nothing here files
  one, and nothing tells the shipper or the broker that a delivery was not
  clean.
- **Damage found later has no record of its own.** A second delivery record
  can be signed for a straight bill, but nothing marks it as a correction.
- **Not for hazardous materials.** Those shipping papers must be in the truck in
  the form the rules require (49 CFR 172.200 and following, 177.817).
- **These may be hours-of-service supporting documents.** 49 CFR 395.11 covers
  bills of lading and similar trip records. A carrier may have to keep them for 6
  months and match them to the driver's log. A stamp does not do that. Dock times
  that do not agree with the log will raise questions.
- **One seal, at each end.** A seal cut at an inspection and replaced on the
  road shows only as a mismatch and a note.
- **A busy dock needs more than one account.** One account can co-sign one
  thing at a time. Use an account for each door or each clerk.
- **Old offers come back to life.** An endorsement nobody took stays on the
  ledger after the bill moves on. It fails while someone else holds the bill.
  If the bill returns to the account that made the offer, it works again. This
  was tried on testnet and
  [it went through](https://testnet.xrpl.org/transactions/1C5A10629793DB93F85D41AD46643A57E6D1919008C1E41965174287D9CF4D97).
  That is why `endorse` requires an end time. Keep it short.
- **A lost or stolen key is a lost bill.** The holder's key is the bill. The
  carrier cannot burn or replace it. A burn power would fix lost keys and
  would also let the carrier cancel a bank's bill alone. This module chose
  no power for the carrier. How to replace a lost bill is open.
- **An approval with no inner end never runs out.** The driver can move the end
  of the Batch itself and submit later. Tried on testnet: without an inner end
  [the late release landed](https://testnet.xrpl.org/transactions/12FE71F47BCB05A70B7CADBDEEBF90B5783E769797F76F2C2EE868B4135B99ED),
  and with one
  [it applied nothing](https://testnet.xrpl.org/transactions/D649A11532FDD6A019066208941F5A8CAFC1524A2BCD9A88D597183818FDCF11).
  So run `check_release` with a client before approving a Batch that someone
  else built. `verify_order_delivery` accepts a release with or without inner
  ends, because by then it has been applied.
- **The release is signed before the doors open.** So the count and the damage in
  it cannot have been checked yet. What turns up later needs a record of its own,
  which this module does not build.
- **An endorsement is not tied to a payment.** The offer is for zero. If
  money changes hands for the bill, whoever moves first has to trust the other.
- **A co-sign without the surrender can still be made.** Driver and receiver can
  sign a plain delivery of an order bill. The ledger allows it. The verifiers
  refuse it, both as an order bill and as a straight bill.
- **A straight bill can have more than one delivery record.** The verifier
  checks the one it is given. The parties could sign another with different
  exceptions. Only the order bill rules that out.
- **The receiver's dock must be the holder.** One account signs for the freight
  and burns the bill. A separate dock account would need one more approval.
- **Delivery in full only.** No partial release and no balance bill.
- **Coverage is needed at the dock.** A burn cannot be done offline. The straight
  bill could use the core's detached signatures, but the verifiers here read
  Batches only.
- **The exceptions note is shown with the proof.** Keep names out of it. The
  verifier reads the exceptions. It does not recompute them from both records.
- **The roadside check trusts the driver's co-signer.** It passes if the driver
  and any other account signed the pickup. A driver with two accounts could sign
  alone. The checker sees no shipper, so it cannot tell.
- **Accounts are public.** The roadside checker learns no names, but the
  shipper's address is on the pickup Batch. The chain of holders is public too.
  Use a fresh account for each load if that matters.
- **Not tied to a carrier's identity.** The caller must know which account is
  the carrier's. Nothing here checks that the driver works for that carrier.
- **History can be long.** `who_held` reads each holder's transactions from the
  day it got the bill up to the ledger you ask about. `verify_order_bill` and
  `verify_order_delivery` read the carrier's, from the day its account was made
  up to the mint. A busy account means many pages, and a server that lacks any of them gives a refusal. A
  carrier can keep one account for order bills only.
- **Tested on testnet only**, with accounts that sign with one key.

## Functions

Every public function not named above. A name ending in `=` has a default.

| Function | What it does |
|---|---|
| `bill_uri(bill_root)` | The URI of an order bill, in hex, as the NFT holds it. |
| `issue_order_bill(client, carrier, bill_root, shipper, ref, expires)` | The carrier mints the bill and offers it to the shipper for nothing, in one transaction. |

## How to run

```
python examples/03_bol.py                       # testnet, about three minutes
python -m unittest discover -s tests            # offline tests
```

The example makes six test wallets and prints a step table, 10 checks that pass
and 19 that are refused. It writes `results/03_bol.json`.

```python
from xrpl_logistics import bol, handoff

bill = bol.make_bill({...})                     # bill_type "straight" or "order"
pickup = handoff.cosign_batch(client, [shipper, driver], bill.root(), bol.PICKUP, ref)

delivery = bol.make_delivery(bill, "SEAL-TEST-0001", shortage=2)
done = handoff.cosign_batch(client, [driver, receiver], delivery.root(), bol.DELIVERY, ref)

proof = bol.make_proof(bill, pickup["hash"], delivery=delivery, delivery_tx=done["hash"])
verdict = bol.verify_straight_delivery(client, bill.root(), proof, shipper=shipper.address,
                                       driver=driver.address, receiver=receiver.address, ref=ref)
verdict.details["exceptions"]                   # a pass does not mean the freight was fine
```
