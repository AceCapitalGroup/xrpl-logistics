# Tender: a load tender the dock can check

Module `xrpl_logistics/tender.py`. Example `examples/02_tender.py`.
Testnet only. All names and numbers are made up.

## The trucking problem

A broker hires one carrier for a load. That carrier, or a thief posing as
it, quietly hands the load to someone else. This is double brokering. The
trucker who did the work may never be paid, the broker may pay twice, and
the shipper has given its freight to a company nobody checked. The dock has
little to go on: a pickup number, which can leak, and a PDF, which can be
edited.

The law does not define that term. What it forbids is arranging the haul for
pay without broker registration (49 U.S.C. 14916, not checked against the
text). Brokers who are all registered may share a load lawfully. The check
here only says whether the truck matches the carrier named on this rate
confirmation. Nothing here is an FMCSA record, filing or endorsement.

## How it works

Two records say who was hired. The dock checks both.

| Record | What it says | Can it change? |
|---|---|---|
| Co-signed rate confirmation | What was agreed, by which two accounts, and when | Never |
| Tender NFT | Whether the tender still stands, and who holds it | Yes. The broker can cancel it at any time |

1. **Terms.** The broker puts the rate confirmation in a `Packet` and sends
   it to the carrier off the ledger. The carrier rebuilds the packet and its
   root before signing anything.
2. **Tender.** The broker sends one `NFTokenMint`. It is burnable and *not*
   transferable. Its URI holds the packet root. The same transaction carries
   a sell offer for zero with the carrier as `Destination` (the
   NFTokenMintOffer amendment), so no separate `NFTokenCreateOffer` is needed.
3. **Acceptance.** The carrier sends `NFTokenAcceptOffer`. No other account can.
   Accepting an offer pays its price, so `accept_tender` reads the offer first
   and refuses one that is not free.
4. **Co-sign.** Broker and carrier co-sign the root in one `Batch`, with kind
   `tender` and the public load id as `ref`. Use a random id. The real load
   number stays in the packet.
5. **Pickup.** The dock makes a one-time code (`new_challenge`). The carrier
   signs it with its account's key (`answer_challenge`, no network needed).
   The answer names the test network, testnet unless told otherwise.
   The dock runs `check_pickup`.
6. **Ending.** The broker cancels with `NFTokenBurn`, without asking the
   carrier. The carrier can burn it too, to drop the load. Burn it after
   delivery as well, to free the reserve.

If the terms change, cancel the tender and make a new one. The old co-sign
stays on the ledger, but it no longer passes, because its tender is gone.
When a broker cancels, the burn is a dated record of it. If the rate
confirmation has a truck-ordered-not-used term, that record can support the
carrier's claim.

A shipper that hires a carrier directly takes the broker's part: it issues
the tender and co-signs the rate confirmation.

### What `check_pickup` wants

All of these, or it refuses:

- This truck's one-time code was signed by a key that speaks for the carrier's
  account. The signer picks how long the answer is good for, so only a new
  code for every truck makes it fresh.
- That account holds the tender in the latest validated ledger, and that
  ledger is within 60 seconds of the dock's own clock.
- The tender was issued by the expected broker, was minted as a tender, and
  names this packet root.
- The rate confirmation with that root was co-signed by exactly the broker
  and this carrier, with kind `tender` and this load's `ref`.

The signed code matters. An address is public, so anyone can say "I am that
carrier". Only the carrier's key can sign the code.

**The dock must already know two things: the broker's account and the load's
`ref`.** They come from the shipper's own order with the broker. If the dock
takes them from the driver, a thief can play both broker and carrier and pass.

### What can be done with a tender

Every line was run on testnet on 2026-12-24. The codes are saved in
`results/02_tender.json`.

| Attempt | Result |
|---|---|
| Outsider accepts the offer made to the carrier | `tecNO_PERMISSION` |
| Carrier gives it to a third account | `tefNFTOKEN_IS_NOT_TRANSFERABLE` |
| Carrier sells it to a third account | `tefNFTOKEN_IS_NOT_TRANSFERABLE` |
| Carrier offers it to anyone | `tefNFTOKEN_IS_NOT_TRANSFERABLE` |
| Carrier offers it back to the broker | `tefNFTOKEN_IS_NOT_TRANSFERABLE` |
| Third account makes a buy offer | `tefNFTOKEN_IS_NOT_TRANSFERABLE` |
| Carrier accepts that buy offer | `tecOBJECT_NOT_FOUND`. The offer was never created |
| Brokered mode, either side's offer | `tefNFTOKEN_IS_NOT_TRANSFERABLE` |
| Brokered mode, the helper's match | `tecOBJECT_NOT_FOUND`. Neither offer exists |
| Third account burns it | `tecNO_PERMISSION` |
| Broker makes a buy offer, carrier accepts | Works. This is the only way back |
| Broker burns it while the carrier holds it | Works |
| Carrier burns it | Works |
| Broker's authorized minter makes a buy offer, carrier accepts | **Works. See below** |
| That minter gives the tender to a fourth account | **Works. See below** |
| That minter mints a cancelled tender again, carrier accepts | **Works, and passes the pickup check. See below** |

**Returning it.** The carrier cannot start a return. Every offer it makes is
refused, even one to the broker. The broker has to make a buy offer, and the
carrier accepts. A buy offer may not be zero, so the price is one drop. For
most cases a burn is simpler: one transaction instead of two. `give_back`
reads the offer first and refuses one for any NFT that is not a tender.
Otherwise a wrong offer ID could sell the carrier's other NFTs for a drop.

**The exception.** An account can name one authorized minter
(`NFTokenMinter`). The ledger lets that account make offers for the broker's
non-transferable NFTs. In the example it takes a tender from the carrier and
passes it on to a fourth account. So "not transferable" really means "only
through the issuer or its minter". The dock still refuses the new holder,
because its name is not on the co-signed rate confirmation.

**The minter can also undo a cancel.** It can mint in the broker's name, and
the new NFT looks exactly like one the broker made. In the example the broker
cancels, the minter mints the same tender again, and the carrier **passes the
pickup check**, because the old co-sign is still good. Removing the minter
does not end a tender it already made. The broker has to burn that one too.
The check cannot see any of this. **A broker that uses this module must not
set a minter.**

**Two kinds of refusal.** A `tec` result is in a ledger and costs its fee. A
`tef` result is not in any ledger and costs nothing, so a failed attempt to
pass the tender on **leaves no trace**. Nobody can look up later that the
carrier tried.

### At the pickup dock

`check_pickup` shows that the hired carrier answered. It does not show that
the truck at the door is that carrier's. `check_truck` adds the driver and
the truck. The clerk does this:

1. Take the broker's account and the load's `ref` from the shipper's own
   order. Never from the driver.
2. Make a new code for this truck (`new_challenge`).
3. The carrier's key signs the code, and so does the key on the driver's
   phone (`answer_challenge`, both).
4. The driver shows their proof from the carrier's list
   (`driverkey.show_driver`), and the fields of the rate confirmation that
   describe the truck. The carrier discloses those with `Packet.disclose`:
   the USDOT number, the trailer number, the VIN. Not the rate: the clerk
   does not need it to check a truck. This does not limit anyone's right to
   see the broker's record of the transaction (49 CFR 371.3(c), not checked
   against the rule text).
5. Read the USDOT number off the door and the trailer number off the trailer,
   and type them in. Do not copy them from the driver's screen. Take the
   number of the carrier that is **operating** the truck. If two names are on
   the door, it is the one after "operated by" (49 CFR 390.21T, not checked
   against the rule text). Letters after the number, such as the C in
   `0000000C`, do not count: the check compares the digits.
6. Run `check_truck`. It passes only if `check_pickup` passes, the driver's
   key signed the same code, the carrier's list names that key now, and
   every number the clerk typed equals the rate confirmation.
7. Look at the driver's photo ID. A key is not a person.
8. Mark the load as gone, so a second truck cannot pass for it.

**An honest leased truck can be refused.** On a short rental the number on the
door may be the rental company's. If the numbers do not match, ask for the
lease in the cab and call the broker. A lease can be forged too.

No pass, no load. If a phone is dead or there is no signal, call the broker
on a number the shipper already has, not one the driver gives. This module
has no other fallback.

A carrier that puts a second trucker's key on its own list still passes.
That leaves the carrier's own dated statement that the trucker was its
driver, which it cannot take back later.

### Before you sign: check the broker

A carrier has the same problem the other way round. The broker on the phone
may be a thief using a real broker's name, or a broker whose authority or
bond has lapsed. Put the broker's name, USDOT number and MC number in the
rate confirmation, with the payment terms: days to pay, any quick-pay fee,
and what is paid for detention, layover and a truck ordered and not used.
Then run `identity.check_company` on the broker's account with role
`"broker"`, look the broker up at FMCSA, and call it on a number you already
had. Do not rely on the phone number in FMCSA's record alone: thieves change
those. See [identity](identity.md).

### A proposed federal rule on the same problem

On December 10, 2026 FMCSA proposed that a broker tell the shipper, before
pickup, the carrier's USDOT number and the VINs of the truck and trailer, and
keep a record of any later carrier (91 FR 81062, docket FMCSA-2023-0257,
comments until February 8, 2027). **It is a proposal, not law.** `check_truck`
compares the same kinds of fields at the dock.

This module does not do what the proposal asks. It has no plate field by
default, no notice to the receiver, no confirmation by the shipper, and no
record of a second carrier. A hash on a ledger is not the broker's record. The
broker must still keep the record itself.

### A dispatcher who signs for the carrier

Often a dispatcher books the load, not the carrier's owner. Do not give a
dispatcher the carrier's key: that key can also move money. The carrier lists
the dispatcher's own key for records of kind `tender` only
(`driverkey.limited`). The dispatcher co-signs the rate confirmation with the
broker. The carrier itself still accepts the tender NFT, which is its consent
to the load, and still answers the dock's code. `check_pickup` takes the
dispatcher's account as `agent`, and checks the carrier's list in the ledger
of the co-sign. See [driverkey](driverkey.md).

The rate confirmation should say "signed for the carrier by its agent". A
dispatch service that becomes a named party to the contract, or is paid by
the broker, starts to look like a broker itself under FMCSA's 2023 guidance
(88 FR 39368). So does one that chooses which carrier gets a load: an agent
may not allocate traffic between carriers (49 CFR 371.2(b), not checked
against the rule text). FMCSA proposed changes to this guidance on December
10, 2026 (91 FR 81062). That is a question for a lawyer.

## What the ledger proves and what it does not

It proves:

- These two accounts co-signed this exact rate confirmation, and when.
- Which account holds the tender now, and that the broker, or a minter it named,
  issued it.
- That the tender was cancelled or dropped, by whom, and when.

It does not prove:

- **Who has the freight.** The hired carrier can still hand the load to
  someone else off the ledger. Nothing here stops that. The pickup check is
  what can catch it, and only if the dock runs it.
- **Whose truck is at the dock.** `check_pickup` shows that the hired
  carrier's key signed the code. The code can be signed from an office. An
  honest fleet may do that for its own driver. A dishonest one can do it for
  a truck it re-brokered to. `check_pickup` cannot tell them apart. So the
  dock should run `check_truck`, and check the driver's photo ID, the USDOT
  number on the door and the trailer number.
- **That the right people hold the key.** If the key is stolen, lent or
  sold, the new user passes. A key kept on an office computer is exposed to
  whoever gets into that computer. The ledger also lets an account hand its signing
  to another key, with a regular key.
- **Who is behind an account.** That the account belongs to a real carrier
  with real authority is a separate check. See [identity](identity.md), and
  what it cannot show either.

**So what does this really stop?** A second trucker who shows up without the
hired carrier's help. A thief with a stolen pickup number or a copied PDF. A
carrier whose tender was cancelled. It does not stop a carrier that lies on
purpose and helps the second truck through the check.

**Does it need a ledger?** Partly.

| Step | What the ledger adds over a plain database |
|---|---|
| Co-signed rate confirmation | Neither side can change it or move its date, and no shared vendor is needed |
| Tender NFT | A public "still hired" status that the dock can read without the broker's system. If the dock trusts the broker's system and can reach it, a yes/no answer from there does the same job |
| "Not transferable" | Little by itself. The co-sign already names the carrier, so a passed-on tender would fail the check anyway |
| The signed code at the dock | Nothing. It is an ordinary signature. The ledger only says which key speaks for the account |

## Measured cost

Fees from the testnet run. Base fee 10 drops, 0.2 XRP reserve for each object.

| Step | Transactions | Fee (drops) |
|---|---|---|
| Tender: mint and offer | 1 | 10 |
| Carrier accepts | 1 | 10 |
| Rate confirmation co-sign | 1 | 50 |
| Burn after delivery, or cancel | 1 | 10 |
| **One load, start to end** | **4** | **80** |
| Pickup check | 0 | 0 |
| Return to the broker, instead of a burn | 2 | 20, plus the 1 drop price |

Reserves are locked, not spent. The number of objects was read from the ledger.

| Moment | Broker | Carrier |
|---|---|---|
| Offered, not yet accepted | 2 objects, 0.4 XRP | 0 |
| Accepted | 0 | 1 object, 0.2 XRP |
| Burned | 0 | 0 |

The carrier's object is an NFT page. One page holds up to 32 NFTs, so many
open tenders can share it. Each account also needs the 1 XRP base reserve.

## Limits and open questions

- **One load, many passes.** The check does not remember. Two trucks from the
  same carrier would both pass. The dock must mark a load as picked up.
- **One packet, one load.** The tender names the packet root, not the `ref`. If
  one packet is co-signed for two loads, an open tender for either one passes
  for both. Make a new packet for every load, even when the terms are the same.
- **Hiring a second carrier.** If the broker re-tenders a load under the same
  `ref`, it must cancel the first tender. If it does not, both carriers pass.
- **The check needs a network.** The carrier's answer can be signed offline,
  but the dock has to read the ledger.
- **It trusts the server it asks.** A lying server can invent an answer. The
  60-second rule catches a server that is stuck. It also refuses if the
  dock's own clock is wrong.
- **The answer can be relayed.** The code proves the key was used now. It
  does not prove the key is at the dock.
- **After the gate, nothing.** A load handed over after pickup is not seen.
- **Traffic is public.** Anyone can see that a broker tendered to a carrier,
  how often, and how often it cancelled. The terms are hidden.
- **Refusals can go either way.** A dock that turns away an honest truck
  because of a dead phone has a real cost. A fallback is needed. This module
  does not have one.
- **Open:** will docks run it? Will carriers keep keys safe on drivers'
  phones? Does a co-signed hash count as a signed rate confirmation? The last
  one is a question for a lawyer.

## Functions

Every public function not named above. A name ending in `=` has a default.

| Function | What it does |
|---|---|
| `check_truck(client, nft_id, cosign_hash, root, *, driver, driver_answer, driver_shown, seen, shown, ...)` | `check_pickup`, and then the driver and the truck at the door. |
| `tender_uri(root)` | The URI of a tender NFT, as the hex the ledger stores. |
| `offer_to_take_back(client, broker, nft_id, holder_address)` | The broker offers to take a tender back. |
| `burn_tender(client, wallet, nft_id, holder_address)` | Destroy a tender. |
| `find_tender(client, account, nft_id)` | Look for an NFT among those an account holds in the latest validated ledger. |

## How to run

```
python examples/02_tender.py                       # testnet, about six minutes
python -m unittest discover -s tests               # offline tests
```

In your own code:

```python
from xrpl_logistics import handoff, tender

root = packet.root()                               # the rate confirmation
offered = tender.tender_load(client, broker, carrier.address, root)
tender.accept_tender(client, carrier, offered["offer_id"])
signed = handoff.cosign_batch(client, [broker, carrier], root, tender.KIND, ref)

code = tender.new_challenge()                      # at the dock, new for every truck
answer = tender.answer_challenge(carrier, root, code)       # on the carrier's phone
verdict = tender.check_pickup(client, offered["nft_id"], signed["hash"], root,
                              broker=broker.address, carrier=carrier.address,
                              ref=ref, challenge=code, answer=answer)
verdict.ok, verdict.reason

# The fuller check: the carrier, the driver and the truck
verdict = tender.check_truck(
    client, offered["nft_id"], signed["hash"], root, broker=broker.address,
    carrier=carrier.address, ref=ref, challenge=code, answer=answer,
    driver=driver.address, driver_answer=tender.answer_challenge(driver, root, code),
    driver_shown=driverkey.show_driver(roster, driver.address),
    seen={"usdot": "0000000", "trailer_number": "TRL-0001"},       # read off the truck
    shown=packet.disclose(["usdot", "trailer_number"]))            # from the carrier
```
