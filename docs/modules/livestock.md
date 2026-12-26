# Livestock haul packet

Module `xrpl_logistics/livestock.py`. Example `examples/11_livestock.py`.
Testnet only. All names, numbers and documents are made up.

**Do not use this with a real driver.** The ledger shows when this account
signs. Anyone who learns the address can follow one person's work and rest,
for good.

## The trucking problem

A cattle load changes on the way. Animals lose weight, some may go down, and one
may die. At the other end the seller, the hauler and the feedlot can each have
their own head count and their own scale ticket, and the one with the weaker
paper pays. The hauler carries papers for everybody and is the easy one to
blame. How long the animals stood on the truck is often one person's word.

**Who would use it:** order buyers, feedlots, sale barns, haulers and livestock
insurers. That is a guess. Nobody has been asked.

## How it works

1. **Load record.** `make_load_record` puts these in a `Packet`: lot ID, head
   count, class, scale weights, the brand inspection certificate's number and
   digest, the veterinary certificate's digest, two premises IDs as salted
   hashes, and the trailer ID.
2. **Loading.** The seller's side and the driver co-sign its root: one
   all-or-nothing `Batch` of two `AccountSet` stamps, kind `livestock-load`. The
   ref is the haul ID, a random public label.
3. **On the road.** The driver stamps the same root twice for each rest: an
   `AccountSet` of kind `rest-start`, and one of kind `rest-end`.
4. **Unload record.** `make_unload_record` holds the load record's root, the head
   received alive, the dead on arrival, the downers, and the weights.
5. **Unloading.** The receiver and the driver co-sign it the same way, kind
   `livestock-unload`, same ref. If a buyer signs too, that is a third stamp in
   the same `Batch`. The verifier must then be told the buyer's account.
6. **Check.** `verify_haul` checks both co-signs and the link, and works out the
   numbers. `verify_road` runs the clock.

**Before signing.** The party that did not draw up the record runs
`check_load_signing` or `check_unload_signing`. It must say what it counted
itself. The check refuses a record with any other count, a record that is not
whole, a `Batch` with anything extra in it or with no near end, an unload record
for another load, and a haul that already has that record. It does not compare
the weights, the class or the papers. They are in `details["fields"]`, and the
party has to read them before it approves.

**One record of each kind.** The verifiers read every transaction the driver's
account ever sent, and prove that none is missing. If the driver and the seller
co-signed two load records for one haul, or the driver and the receiver or buyer
two unload records, the haul is refused, whichever one is shown. It takes two
parties to make a second record, so a driver cannot add one alone. But a driver
can end the checks alone: see the limits.

### The numbers

All in `Decimal`, two places, halves away from zero.

| Number | How |
|---|---|
| Death loss | dead on arrival / head loaded |
| Head missing | loaded - alive - dead. Below zero means more got off than got on |
| Shrink | 1 - (net weight unloaded / head alive) / (net weight loaded / head loaded) |
| Weight loss | 1 - net weight unloaded / net weight loaded |

Shrink is per animal. Weight loss is for the whole load, so the dead and the
missing are in it. In the example they are 4.68% and 6.22% for the same cattle.
Which one a contract means is for the contract to say. The unload weight must be
for the animals received alive. If either end did not weigh, both are `None`.

### The clock

As we read the federal 28-hour law (49 U.S.C. 80502): after 28
hours the animals must be unloaded for 5 hours of feed, water and rest, and the
owner can allow 36 hours in a separate written request. The module uses those
numbers. This is the animals' clock. The driver's own hours and rest are a
separate rule, and 5 hours for cattle does not meet it.

- The clock starts at the ledger time of the load record. It stops at the unload
  record, or at the latest ledger for a haul still under way.
- A rest of 5 hours or more starts a new stretch. A shorter one does not count,
  and two short ones do not add up.
- A rest that was never ended counts for nothing once the haul has arrived.
- The longest stretch decides. Over the limit, `verify_road` refuses and says
  `CHECK`. That means over the limit on these records. It did not look at the
  exceptions.
- Rests are looked up in the driver's own account. A stamp by anybody else, for
  another load, or sent by a delegate is passed over.

Nobody can wait 28 hours in an example. The live run uses the same code with a
limit of 90 seconds and a rest of 30. The real limits are tested offline on
invented times.

### Who sees what

| Who | Shown | Not shown |
|---|---|---|
| Brand inspector on the road (`verify_brand`) | Certificate number, head count | Everything else. A disclosure with a third field is refused |
| Insurer (`make_proof(..., weights=False)`) | Head loaded, alive, dead, down, and the load root | Weights, lot, class, papers, trailer |
| Buyer or feedlot settling up (`make_proof`) | The counts and the weights | Lot, class, papers, trailer |
| Seller, driver, receiver, buyer who sign | The whole record they sign | The premises IDs, unless told the salt |

`verify_brand` is for cattle still on the truck. Once the driver has stamped an
unload for the haul it refuses, so old papers do not pass for a new load. A haul
that never got an unload record still passes, so the inspector should read the
loading time in the answer.

### What stays off the ledger

Animal IDs and ear tag numbers, premises IDs, names, addresses, brands, lot and
trailer IDs, certificates, weights and counts. The records hold no animal IDs at
all. On the ledger: the two roots, the kinds, the haul ID, the accounts and the
times.

## What the ledger proves and what it does not

It proves:

- these accounts signed these counts and weights, and when,
- the counts have not changed since,
- this unload record belongs to this load record,
- this driver's account and these parties made no second record for this haul,
- when the driver's account said a rest began and ended.

It does not prove:

- that the count was true. Two people can miscount together, or lie together,
- **that the animals rested.** The driver alone stamps the rests, and can do it
  from the cab. The ledger stops the driver from making up the times afterwards,
  and no more,
- when the last animal got on. The clock starts when the record is signed. If
  both sides sign late, the clock starts late,
- why an animal died, or who pays for it,
- who owns the cattle. This is not a brand inspection,
- which person or company is behind an account.

**Does the ledger beat a plain database here?**

| Step | What the ledger adds |
|---|---|
| Head count signed by both sides | Little. The two signatures on one record do most of the work. The ledger adds a clock neither side runs |
| No second record held back | A lot. A signed paper cannot show that another one exists. The numbered history of the driver's account can |
| Hours on the truck | Some. The times cannot be written in later. What they say is still one person's word |
| Death loss and shrink | Nothing. That is arithmetic on the two records |
| Showing two fields only | Little. The salted hashes do the work. The ledger holds the root to check against |

If seller, hauler and feedlot already share one system they all trust, that
system can do most of this.

## Measured cost

Testnet, 2026-12-25 UTC, base fee 10 drops, from `results/11_livestock.json`.

| Step | Transactions | Fee (drops) |
|---|---|---|
| Load record, two parties | 1 | 50 |
| One rest: start and end | 2 | 20 |
| Unload record, two parties | 1 | 50 |
| Unload record, with the buyer | 1 | 70 |
| Any check | 0 | 0 |
| **A haul with no rest** | **2** | **100** |
| **A haul with one rest** | **4** | **120** |
| **The same, with the buyer** | **4** | **140** |

No ledger objects are made, so no owner reserve is locked. All five accounts
owned nothing after the run. Each needs the 1 XRP base reserve once, not for
each load. The whole example is 11 transactions and 410 drops, bad records
included.

## Limits and open questions

- **A mistake cannot be repaired.** If the parties sign a wrong unload record,
  a second one does not fix it: the haul is refused from then on. The example
  shows this. A record that openly replaces an earlier one is not built. It would
  be the first thing a feedlot asks for, because counts do get corrected.
- **The driver can end the checks.** The proof that no record is missing needs the
  driver's whole numbered history. One Ticket made on that account, even after
  the haul, breaks it for good, and so does deleting the account. Every check
  here then refuses. We saw the Ticket do it on testnet. The two co-signs are
  still there and can be read one by one with `handoff.verify_cosign_batch` and
  `record.verify_disclosure`, but nothing then rules out a second record.
- **Approve once.** Two approved Batches for one haul can both land, and two
  records void it. The signing check cannot see an approval that has not landed
  yet. So do not approve another one until the first has landed, or the ledger in
  its `details["last_ledger"]` has passed.
- **If the two sides do not agree, there is no record.** A driver who counts 61
  against a dock that says 62 can only refuse to sign. A way to stamp "we did not
  agree" is not built.
- **Coverage is needed at both ends.** A ranch can be a dead zone. The core can
  co-sign offline and stamp later, but then the clock would start at the late
  stamp. So this module reads Batches only.
- **An offline set is not seen.** If driver and receiver sign a second record
  offline and a third account stamps it, the search does not find it. It is no
  record under this module either.
- **A second account gets around the search.** A driver with two accounts can
  make a second haul with the same cattle and another haul ID. The verifier must
  know the driver's account from somewhere else.
- **The rests need a witness.** A stamp from the rest yard, next to the driver's,
  would make them worth much more. Not built.
- **Two weights off two scales.** The module cannot tell whether both were taken
  the same way: on the truck or in pens, before feed or after. That alone can
  move the shrink.
- **One class of cattle for each record.** A mixed load needs one record, and one
  haul ID, for each class.
- **The 28-hour rule is simplified, and can flag a legal haul.** Loading and
  unloading time does not count under the law (80502(a)(3)). Here the clock runs
  until the unload record is signed, so a late signature adds hours. Trucks with
  feed, water, space and room to rest are exempt (80502(c)), and are flagged here
  all the same. Night hours, sheep and delays nobody could help are not handled.
  The 36 hours are the caller's choice: the module does not look for the owner's
  request. A lawyer should read the law before anyone relies on the flag.
- **A flag is a question to ask, not a violation.** USDA enforces this law and the
  Attorney General brings the cases. FMCSA does not. GAO found one referral from
  2013 through 2025, and no action on it
  ([GAO-26-108123](https://www.gao.gov/products/gao-26-108123)).
- **`rest-start` is a public word.** It tells anyone who knows the account that the
  truck has just stopped. That is a theft and safety risk. Stamping both times
  after the rest has ended would avoid it, but the start would then be the
  driver's word alone. Not built: this module reads the times off the ledger.
- **The state's papers stay as they are.** This replaces no brand inspection,
  veterinary certificate or hauling permit. A paper copy still rides in the cab.
- **Collusion on names.** Two signers could build a packet with two fields of the
  same name and show a different one to each outsider. A party that runs the
  signing check cannot be fooled this way. An outsider who sees a few fields can.
- **One driver for each haul.** If another driver takes over on the way, their
  rests are not found, and the unload record does not match the load record.
- **Trade is public.** Anyone can see that a seller's account and a feedlot's
  account keep using the same driver, and when. Fresh accounts for each haul
  would hide that, and would weaken the search for second records.
- **The driver's account must be simple.** Tickets leave gaps in the numbering,
  and then the check refuses. So does a server without the full history. A long
  history takes many requests.

## Functions

Every public function not named above. A name ending in `=` has a default.

| Function | What it does |
|---|---|
| `premises_hash(premises_id, salt)` | A premises ID as a salted hash. |
| `shared_numbers(load, unload)` | What both sides can work out from the same two records. |
| `road_clock(loaded, rests, end, arrived, limit=, rest=)` | How long the animals stood on the truck. |

## How to run

```
python examples/11_livestock.py                 # testnet, about four minutes
python tests/test_livestock.py                  # offline tests of this module
python -m unittest discover -s tests            # all offline tests
```

The example makes five test wallets and runs three hauls. It prints a step
table, 12 checks that pass and 16 that are refused, and writes
`results/11_livestock.json`.

```python
from xrpl_logistics import handoff, livestock
from xrpl_logistics.stamp import stamp

load = livestock.make_load_record({...})                    # the fields in LOAD_FIELDS
loaded = handoff.cosign_batch(client, [seller, driver], load.root(), livestock.LOAD, ref)

stamp(client, driver, load.root(), livestock.REST_START, ref)
stamp(client, driver, load.root(), livestock.REST_END, ref)

unload = livestock.make_unload_record(load.root(), {
    "head_received": 61, "dead_on_arrival": 1, "downers": 1,
    "weights": {"gross_lb": 76900, "tare_lb": 33000, "net_lb": 43900}})
done = handoff.cosign_batch(client, [receiver, driver], unload.root(), livestock.UNLOAD, ref)

proof = livestock.make_proof(load, loaded["hash"], unload, done["hash"])
names = {"seller": seller.address, "driver": driver.address, "receiver": receiver.address,
         "ref": ref}
livestock.verify_haul(client, proof, **names).details["numbers"]["shrink_percent"]
livestock.verify_road(client, proof, **names).details["hours_since_loading"]
```

On two devices, the driver checks before approving:

```python
batch = handoff.build_cosign_batch(client, [seller.address, driver.address], load.root(),
                                   livestock.LOAD, ref)
livestock.check_load_signing(client, batch, load.to_private_dict(),
                             counted={"head_count": 62},    # the driver's own count
                             seller=seller.address, driver=driver.address, ref=ref)
```
