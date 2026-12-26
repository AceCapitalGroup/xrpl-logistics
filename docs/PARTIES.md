# What is here for each party

A load has many parties. This page says, for each one, what this repository
gives it today, what it would have to do, and what is missing. It was written
after reading the whole package once from each seat.

Read this first: it is research code on a test network. Nobody in the trade
has used it. Most of it only works if the other side of the load takes part.
"Nothing" is written where that is the honest answer.

## Carrier

| Module | What you get |
|---|---|
| `tender` | A rate confirmation the broker cannot change later. A dated record if the broker cancels. |
| `identity` | A way to check the broker before you sign: its broker authority and its bond, against the USDOT and MC numbers on the rate confirmation. A way to show a broker who you are. |
| `paydelivery` | You can see the linehaul locked for you before the truck moves. |
| `detention` | Arrival and departure times the dock also signed, and the sum that follows from them. If the shipper locks the cap in a fund, the money is there before you wait. If the dock will not sign, a dated claim of your own. |
| `bol` | Proof of what was loaded and what the receiver signed for: count, seal, who counted, shortage, overage, damage, refused freight. |
| `payee` | A thief with your mailbox cannot move your pay with payers who check. |
| `factoring` | A cleaner invoice to sell: the payer approved it, and the delivery is signed. |
| `driverkey` | Cut off a lost phone and prove when you did. Let a dispatcher book loads without your key. |
| `fuel` | A fuel surcharge you can recompute. |
| `eld` | Proof that a certified log was not changed later. |
| `livestock` | For a cattle hauler: head counts on and off, and rest stops. |
| `roadside` | Little. |

What you would do: keep a key for the company and a key on each driver's
phone, publish your list of drivers, and answer the dock's code at pickup.

Missing: a file for a claim on a broker's bond when it does not pay. Notice
to the broker before free time ends. Layover, a truck ordered and not used,
and lumper receipts. Nothing here makes a broker pay.

## Dispatcher

| Module | What you get |
|---|---|
| `driverkey` | A place on the carrier's list for your own key. It lets you sign rate confirmations and nothing else, until a date the carrier sets. The carrier can cut it off with one transaction. |
| `tender` | The dock's check accepts a rate confirmation that you signed for the carrier. The carrier still accepts the tender itself. |
| `detention` | Signed dock times for the detention bill you have to chase. |
| `bol` | A signed delivery record with its exceptions, for the invoice packet. |
| `paydelivery` | Before you send the truck you can check that the linehaul is really locked. |
| `payee` | Somewhere to point a broker who gets a "new bank details" email. You should not hold one of its keys. |
| the rest | Nothing. |

What you would do: use one key for each carrier you book for, so that a lost
key touches one carrier. Tell each carrier about the others. Never take the
carrier's own key.

Missing: check calls and status between stops. Changes to a rate confirmation
after booking: today the tender is cancelled and made again. One packet that
ties the rate confirmation, the bill, the delivery record and the receipts
together for the factor. Nothing here plans hours of service.

A dispatch service that chooses between carriers for a load, has no written
agency contract with the carrier, is a named party on the shipping contract,
or is paid by the broker or the factor may need broker authority. See
FMCSA's guidance of June 16, 2023 (88 FR 39368). FMCSA proposed changes to
this guidance on December 10, 2026 (91 FR 81062). It is a proposal, not law.
Ask a lawyer.

## Broker

| Module | What you get |
|---|---|
| `tender` | A co-signed rate confirmation, and a check at the shipper's dock: the carrier you hired, a driver on its list, and a truck that matches the rate confirmation. |
| `identity` | Statements about a carrier from an insurer and others, checked against the USDOT and MC numbers on the booking, and good as of the day the carrier signed. The same check lets you prove your own authority and bond to a carrier or a shipper. |
| `payee` | A second place to look before you change a carrier's bank details. |
| `detention` | Two co-signed dock times and one agreed sum. |
| `bol` | A delivery record signed by driver and receiver, if someone sends you the proof. |
| `factoring` | An answer to "whom do I pay on this invoice", when the factor bought it on this ledger. |
| `paydelivery` | A way to show a carrier the money is there. It costs you: cash is locked before pickup. |
| `fuel` | A surcharge both sides can recompute. |
| the rest | Nothing. |

What you would do: issue the tender, co-sign the rate confirmation, give the
shipper your account and the load's label, and keep your own list of the
issuers you trust.

Missing, and one warning. **A locked payment is public, with its amount.**
A plain lock also points at the load, so a shipper's dock can read what you
pay the carrier. A private lock (`paydelivery.private_terms`) runs between
two payment accounts and does not point at the load: the amount is still on
the ledger, but a shipper cannot tell which lock is for its freight. No
insurer, surety or authority issues these statements today. There is no
tracking, no accessorial approval and no claim file.

## Shipper

| Module | What you get |
|---|---|
| `tender` | The most useful one. Your dock can refuse a truck whose carrier was not hired or was cancelled, whose driver is not on that carrier's list, or whose USDOT or trailer number is not the one on the rate confirmation. It beats a pickup number. |
| `bol` | A bill your dock and the driver both signed, which nobody can alter later: count, weight, seal, who loaded and counted. |
| `identity` | A check on the broker you hand freight to, and on a carrier you hire directly. |
| `detention` | Times nobody can move, and a cap on what you can be billed. |
| `payee` | If you pay carriers directly: protection against a bank-details change made by email. |
| the rest | Little or nothing. |

What your dock clerk would do is in
[tender, "At the pickup dock"](modules/tender.md#at-the-pickup-dock).

Missing: a screen a dock worker can use. Today it is Python. A fallback when
a phone is dead. A cargo claim: the delivery record is evidence for one, and
does not file one. A busy dock needs an account for each door.

## Receiver

| Module | What you get |
|---|---|
| `bol` | A delivery record the driver also signed: pieces short, over, damaged and refused, the seal found, and a note. |
| `detention` | An arrival and a departure time neither side can move. An early truck does not start the clock, and a late one earns nothing. |
| `livestock` | For a feedlot: head count, dead, downers and shrink. |
| `paydelivery` | A burden. Your dock holds the code that releases someone else's money. Agree to it first, or decline. |
| the rest | Nothing. |

Missing: your dock cannot stamp alone when a driver will not sign out. No
reason is recorded for a wait. Damage found after the driver leaves has no
record of its own.

## Factor

| Module | What you get |
|---|---|
| `factoring` | The payer's own approval of the invoice, tied to a signed pickup and delivery, with the delivery's exceptions shown. One token for one invoice, and a check for a second one on this ledger. Money and title change hands together. |
| `payee` | A lock for your own remit-to details, so a forged notice in your name fails. Or the outside key on a client's lock. |
| `identity` | A check on a new client, and on the broker that owes the invoice. |
| `bol`, `detention` | Backup for the invoice: a receiver-signed delivery, and signed dock times. |
| the rest | Nothing. |

A standing assignment covers every invoice a carrier bills, and only you can
end it. Missing: a sale or a blanket assignment on paper is not seen. Short-pays,
chargebacks and buy-backs are not built. This does not replace a UCC-1
filing, and whether the token changes anyone's priority is a question for a
lawyer.

## Insurer or surety

| Module | What you get |
|---|---|
| `identity` | A statement only you can make, which you can withdraw without asking anyone, with a public record of when it was good. A forged certificate fails for anyone who has your real address. |
| `bol` | The first page of a cargo claim: count, seal and exceptions at both ends. |
| `eld` | Whether a certified log was changed after a crash. Not whether it was true. |
| `livestock` | Head loaded, alive, dead and down. Not the cause. |
| the rest | Nothing. |

Missing: the check does not judge coverage. It returns what you stated, such
as a limit or an end date, and the reader compares. One statement for each
kind, so auto liability and cargo from one insurer cannot be two statements
yet. Nothing compares the truck or the commodity with the policy. Naming an
insured in public, even as a hash, is a question for a lawyer.

## ELD provider or fleet software

| Module | What you get |
|---|---|
| `eld` | A certified log stamped on a clock nobody owns. A later edit shows, and an unedited log can be shown to be unedited, outside your own platform. |
| `driverkey` | A driver's own key, on the carrier's list, that your app could hold and sign with. |
| `detention` | Arrival and departure times both sides signed. Your arrival and departure events could feed them. |

Missing: this is not a certified ELD and does not replace one. It does not
read a device, plan hours or track a truck between stops. A stamp proves
when a record was signed, not that the record is true. Nothing here has been
checked against the ELD rule.

## Enforcement officer or regulator

| Module | What you get |
|---|---|
| `roadside` | A QR code to scan: the bill of lading was signed by the shipper's dock and the driver, when, and its USDOT number, VIN and seal number. |
| `identity` | Whether an insurer still stands behind the carrier, now or on the day a record was signed. |
| `eld` | Whether a certified log was changed later. |
| the rest | Nothing built. |

Missing: almost everything an officer would want. Agencies keep their own
inspection systems, and nothing here replaces them. No rule makes anyone
accept the code. [ENFORCEMENT.md](ENFORCEMENT.md) is a design for two
records, a repair statement signed by the shop and an inspection record,
and a read-only check that anyone can run. It is not built. It proposes no
out-of-service record and no scale record, and says why.

## What nobody gets yet

- Tracking between stops.
- Cargo claims.
- Accessorials other than detention.
- Real money. Every dollar here is a test token.
- A screen for someone who does not write code, apart from one small page
  for the QR code.
