# Enforcement: a repair statement, inspections and a read-only check

**This page is a design, not code.** One small piece exists today. The rest
is written down so it can be argued with before anyone builds it. No officer
or agency has seen it.

**If one thing here is worth building, it is the repair statement:** signed by
the shop that did the work, tied to the inspection report's number, for a
state that asks for proof. That is our guess at what an agency would want.

## The problem, from the officer's seat

An officer at a scale or on the roadside has a few minutes for each truck,
and has to decide what is real.

- **Papers are easy to forge.** A bill of lading, a lease or a repair receipt
  all look the same forged or real.
- **Proof of repair is weak.** The carrier certifies its own repairs. The shop
  that did the work does not sign the inspection report.
- **Earlier inspections are not the gap.** Officers can look up past
  inspections in government systems. The driver has the report, and a vehicle
  that passes a Level I or V inspection can carry a CVSA decal. How often the
  lookups are late or incomplete was not checked. Officers would know.
- **A company put out of service can come back under a new name.** Nothing on
  this page fixes that. A new company gets a new key.

Agencies have their own systems, and those stay the system of record. The names
we found are SafeSpect, MCMIS, Query Central, PRISM, eRODS (hours records) and
DataQs (corrections). What each one holds today was not checked. The question here
is narrower: what can a ledger add between parties who share no system?

## What exists today

| Piece | What it can show | Page |
|---|---|---|
| Roadside code | That the bill of lading was signed by the shipper's dock and the driver, when, and its USDOT number, VIN and seal number. Then compare those with the truck. | [roadside](modules/roadside.md) |
| Carrier and broker identity | Whether an insurer still stands behind the carrier, as of now or as of the day a record was signed. | [identity](modules/identity.md) |
| Driver list | Whether the driver's key was on the carrier's own list at pickup. | [driverkey](modules/driverkey.md) |
| Driver's log | Whether a certified log was changed after it was certified. Not whether it was true. Not tried with a real roadside transfer. | [eld](modules/eld.md) |
| Livestock | Signed rest stops against the 28-hour limit. USDA enforces that law, not FMCSA. | [livestock](modules/livestock.md) |

An officer has no reason to scan the code today, and no rule makes anyone
accept it.

## What could be built

Two records, made the way the rest of this repository makes them: the facts go
in a packet that stays with the parties, and only the packet's root goes on the
ledger. Two more were looked at and dropped.

### 1. Repair statement

- **Today.** Within 15 days the carrier signs the inspection report to certify
  that the violations were corrected. It keeps a copy for 12 months, and
  returns it if the issuing state asks (49 CFR 396.9(d)(3), as changed July 22,
  2026). This record does not replace that. A vehicle placed out of service has
  to be repaired before it moves (396.9(c)(2)).
- **What is new.** The shop signs too. The packet names the inspection report
  number, each violation, the work done, the parts, the technician, and the
  digest of the invoice.
- **What the ledger adds.** The statement existed by this time and has not
  changed. It does not show when the work was done, or that it was done well.
  A shop and a carrier can lie together.
- **Who might want it.** A state that asks for proof, an auditor, or an
  insurer. The carrier would send it with the signed form.

### 2. Inspection record

Low priority. The agency's own report already does most of this.

- **Who signs.** The agency's system signs, not the officer. The officer's name
  and badge stay in the agency's report. The driver may sign for receipt. The
  record is complete without it.
- **In the packet.** The digest of the agency's report, and the fields from it
  that a holder may want to show.
- **On the ledger.** One root for each agency each day, covering all of that
  day's reports. It is stamped the next day. No record for each stop, no officer
  key, no kind that says "inspection".
- **What it adds.** Anyone who is shown a copy can check that it is the report
  the agency issued, without an account in the agency's system.
- **Corrections.** A record can be amended or withdrawn. The new record names
  the old root and the reason. A checker must be told "there is a later version"
  before it shows the old one. The state's DataQs decision controls, not the
  ledger. Today's roadside check does not look for a later record, so that has
  to be built first.

### Out-of-service order: not proposed

A vehicle order ends when the required repairs are done (396.9(c)(2)). A driver
order ends when the driver may lawfully drive again (395.13(d)). No officer
signs either one closed, so an "open order" on a ledger would go stale and stop
legal trucks. A driver's order must never be public: driver inspection history
needs the driver's written consent (49 U.S.C. 31150). For an order against a
whole company, a dock should look the carrier up with FMCSA.

### Scale record: not proposed

A certified ticket or the state's own scale record already does this.

## A read-only check that anyone can run

The ledger is public, so reading needs no approval and no account with any
carrier or shipper. The useful form is a small function that an agency's
existing inspection software could call. A web page is only a demonstration.

1. **Scan.** A code from the driver's screen. There is no search by USDOT number
   or VIN, because neither is on the ledger. A search would need a database that
   somebody owns.
2. **What the code shows.** The fields the holder put in it, and no others. The
   ledger shows that they are what was signed.
3. **The answer.** Signatures match, refused, or not checked. Then who signed,
   when, and what to compare with the truck by eye.

**The driver's choice covers only the extra records described here.** It does not
change what a driver must produce. Hours-of-service records must be transferred
on request (49 CFR 395.24(d)), and supporting documents in the driver's possession
must be made available (395.11(g)). An officer who sees only what is here has not
done a check.

It would grow out of `roadside.check_payload`, which already does this for a
bill of lading. `app/roadside.py` is the demonstration page.

### Whose keys count

This is the hard part, and code does not solve it.

- **Agencies.** One key for the agency's system, on a list the agency publishes.
- **Officers have no keys here.** A public key for each officer would show when
  and how often that person works.
- **Shops.** Somebody has to say which key belongs to which shop.
- **Who vouches for the agency's own account.** Without that, an account made
  this morning can sign a perfect "inspection".

### What is public, and what stays off the ledger

The accounts, the time of each stamp, the kind of record and its random label are
public. Someone who learns whose account it is can follow it for good.

Everything else stays in the packet: names, licence numbers, medical cards,
violations, USDOT numbers and VINs. No drug or alcohol testing or Clearinghouse
information, not even as a hash. FMCSA itself publishes inspection files with the
VIN and plate, and leaves driver information out.

**A missing record proves nothing.** A driver with a bad inspection will not show
it. The agency's own system is the place to look. The ledger helps the honest
driver. It does not catch the dishonest one.

## Does it need a ledger?

| Record | Honest answer |
|---|---|
| Repair statement | Partly. It dates the shop's statement, not the repair. |
| Inspection | Barely. The agency's signature on the report does most of it. The ledger adds a date the agency cannot move. |
| Out-of-service order, scale record | No. Dropped. |
| The read-only check | No ledger of its own. It is a reader. |

## Limits and open questions

- **Nobody has to accept any of it.** No rule tells an officer to scan a code.
- **It has not been reviewed by a lawyer.** We have read some of the rules. 49 CFR
  390.32 allows electronic records and signatures for documents a carrier must
  keep. It asks for a method that identifies a particular person, a record that
  can be reproduced, and proof of consent. A key alone does not identify a
  person, so this does not meet it as built. Nothing here replaces a required
  record or a registered ELD. State rules were not checked.
- **It is not evidence by itself.** It can help show that a document has not
  changed since a certain time. Who held the key, and whether the document is
  true, need other proof. Test network records can disappear.
- **Signal.** A check reads the ledger, and it cannot be done offline.
- **Time at the roadside.** If this adds a minute to each stop, nobody will use it.
- **Would an agency or a shop ever sign?** Unknown. Nobody has been asked.
