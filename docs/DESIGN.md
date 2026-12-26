# Design

This file explains the idea behind the core and the choices made in it.
For the functions themselves, see [CORE.md](CORE.md).

Read next to this one:

- [THREATS.md](THREATS.md): who could attack this, and what is not stopped.
- [PRIVACY.md](PRIVACY.md): what a stamp tells the world, and what not to put
  in a record.
- [DEPENDENCIES.md](DEPENDENCIES.md): the ledger features each module needs,
  who runs the test networks, and what happens when they stop.

## The one idea

**A co-signed handoff record on a neutral clock.**

Freight moves by handoffs. A shipper's dock hands a load to a driver. The
driver hands it to a receiver's dock. At each handoff two parties need to
agree on the same facts at the same moment: what changed hands, in what
state, and when.

Today each side keeps its own copy of that agreement, on its own system,
with its own clock. When they disagree later, it is one record against
another.

The core does three things about that, and nothing more:

1. **Both parties sign the same record.** Not two records that should
   match. One record, one hash, every signature on that hash.
2. **The ledger gives the signing a time.** Neither party runs the clock,
   and neither can change it afterwards.
3. **Only a hash goes on the ledger.** The record itself stays with the
   people it belongs to.

### What this proves

- The record **existed** when that ledger closed.
- The record **has not changed** since. Change one character and the hash
  no longer matches.
- **Which accounts signed it**, and that they signed the same thing.

### What this does not prove

- That the record was **true**. Two parties can co-sign a wrong pallet
  count. The ledger will keep their mistake, or their lie, safe forever.
- **Who is behind an account.** An address is a key. Tying an address to a
  company or a driver is a separate job. The core does not do it.
- That anyone **still has the record**. If every copy is lost, the hash on
  the ledger proves nothing about anything.

## What goes on the ledger, and what never does

A stamp puts these on the ledger, in public, for good:

| On the ledger | What it is |
|---|---|
| `root` | 32 bytes. The hash that stands for the whole record. |
| `kind` | A short word for the event, such as `pickup`. |
| `ref` | Optional. A label that ties the stamps for one job together. |
| `bundle` | Optional. The hash of a set of offline signatures. |
| the signing accounts | Part of every transaction. |
| the close time | Set by the ledger, not by the signer. |

Everything else stays off the ledger: documents, scans, names, addresses,
load numbers, VINs, rates, phone numbers, anything about a driver. The
parties keep those, and show them to whoever needs to see them.

Three things need care even so.

**Hashes of guessable data can be guessed.** A load number or a VIN has few
possible values. Anyone can hash likely values and compare. That is why
every field in a packet gets its own random 16-byte salt, and why the salt
is part of what the holder must keep.

**`ref` is public.** Use a random token, or the hash of an earlier
transaction. Never a load number, a name, or anything a person could look
up. The example uses `job-` and twelve random hex characters. One module
breaks this rule on purpose: the `eld` label is made from the driver's account
and the date, so without a secret `day_key` it can be tested. [PRIVACY.md](PRIVACY.md) says what that costs.

**The pattern is public too.** The ledger shows which accounts signed
together, and when. Someone watching can learn that two accounts do
business, and how often, without learning what moved. The core does nothing
about this. A feature module could, for example by using a fresh account
for each job.

## The record: a packet of fields

A load record is not shown to everyone in full. A lender may need the rate
and the delivery signature. An inspector may need the carrier and the
truck. Neither needs the rest.

So a record is a **packet**: a set of named fields, each hashed with its
own salt, joined into one Merkle root. The root is what gets signed and
stamped. Later the holder can **disclose** any field: its value, its salt,
and the few sibling hashes that lead from it to the root. Anyone can check
that against the root on the ledger. They learn that field. About the
others they learn nothing but roughly how many there are.

The exact rules are in [CORE.md](CORE.md#merkle-rules). They are short on
purpose, so the check can be rebuilt in any language without this library.

A field can hold the hash of a file. That is how a scanned bill of lading
or a rate confirmation gets tied to the record: `file_digest(path)` goes in
a field, and the file itself goes wherever files are kept.

One caution. A disclosure proves a field was in the packet. It does not
prove the packet holds no second field with the same name and another
value. A packet made by this library never does. Anyone about to sign a
root should rebuild it from the whole packet first
(`Packet.from_private_dict` does that), not sign a root they were handed.

## Two ways to co-sign

### 1. On the ledger: one Batch

When everyone at the handoff has coverage, the co-sign is one transaction.

It is a **Batch** in all-or-nothing mode. Inside it are plain stamps, one
from each party, all with the same memo. The ledger applies every stamp or
none of them, in one ledger, with one close time. There is no moment where
one party has signed and the other has not.

How it goes:

1. One party builds the Batch (`build_cosign_batch`).
2. Each other party looks at it (`check_cosign_batch`) and adds an approval
   (`net.sign_batch_v1_1`). An approval covers every inner transaction, so
   the check refuses a Batch that holds anything but the agreed stamps.
3. The first party checks that the Batch came back unchanged, signs it,
   pays the fee and submits (`submit_cosign_batch`).

The fee is (2n + 1) times the base fee for n parties. On testnet that is 50
drops for two parties and 70 for three. Two to eight parties fit in one
Batch.

Two things to know:

- **There is a time window.** The Batch names each party's next sequence
  number and expires after twenty ledgers, unless told otherwise. Everyone must approve
  within a minute or so, and no party may send another transaction in
  between. If one does, the Batch lands, costs its fee and records nothing.
  `submit_cosign_batch` notices and raises `BatchNotApplied`. The end is on
  every inner transaction as well as on the Batch, because an approval
  covers only the inner ones. So nobody can keep an approval for later.
- **`tesSUCCESS` on a Batch does not mean it did anything.** See
  [Traps the verifiers handle](#traps-the-verifiers-handle).

### 2. Off the ledger: detached signatures, stamped later

Docks and yards have dead zones. So each party can also sign with no
network at all.

Each party signs a short message with their XRPL key
(`sign_detached`). The message names the root, the kind, the ref, every
party that must sign, an expiry, and the network it is for. The signatures travel however the
parties like: a QR code, a cable, a text message once someone has a bar of
signal. They are not secret.

When any device has coverage, it stamps the root together with the hash of
the full set of signatures (`stamp_detached_bundle`). From then on the set
has a time on the neutral clock. Any funded account can do the stamping. It
does not have to belong to one of the parties.

Things to know:

- **The time on record is the stamp, not the signing.** The ledger can say
  the signatures existed no later than the stamp. It cannot say how much
  earlier they were made.
- **The expiry keeps that gap short.** A signature must be stamped before
  its expiry or it is worthless. So it cannot sit in a drawer and be given
  a convenient date later. Pick an expiry that fits the dead zone: an hour,
  not a month.
- **The signatures are not on the ledger.** Only their hash is. The parties
  must keep the set. Without it, the stamp proves a root and nothing about
  who signed.
- **A signer needs a key, not a funded account.** Only the account that
  stamps pays anything: one ordinary transaction fee.
- **A signature here cannot be used as a transaction.** The signed message
  starts with a tag no ledger message can start with. The comment above
  `DETACHED_PREFIX` in `handoff.py` gives the reason in full.
- **A signature here is good on one network.** The message holds the network
  ID, and a check through a server on the other test network refuses it. The
  first version of the message did not hold it. Those signatures still pass,
  on either network.

### Which to use

| | Batch, on the ledger | Detached, stamped later |
|---|---|---|
| Coverage at the handoff | Every party needs it | Nobody needs it |
| Time on record | The handoff itself, to one ledger | When the set is stamped |
| Where the signatures live | On the ledger | With the parties |
| Funded accounts | Every party | Only the one that stamps |
| Parties | 2 to 8 | Any number |
| Fee | (2n + 1) × base fee | 1 × base fee |
| Main risk | The approval window | Losing the signatures |

Use the Batch when you can. Use detached signatures when you must.

## What a pass means

Every `verify_` function returns a `Verdict`: `ok`, a plain `reason`, and
the facts it learned. Here is what `ok` stands for in each case.

| Function | A pass means |
|---|---|
| `verify_disclosure` | These fields, with these values, are in the packet behind this root. |
| `verify_stamp` | The account itself stamped this root, in a validated, successful transaction that does nothing else. |
| `verify_cosign_batch` | One all-or-nothing Batch applied a stamp of this root from every expected account, in one ledger. |
| `verify_detached` | This signature is over exactly this body, by a key that speaks for the signer. With a client: it has not expired, and it was not made for another network. |
| `verify_detached_bundle` | A stamp of this root names exactly this set of signatures, the set is complete, and every signature was good when the stamp's ledger closed. |

A pass covers the `kind` and `ref` only if the caller said which ones to
expect (`expected_kind`, `expected_ref`). Say so whenever one root is used
at more than one handoff. Otherwise a tender co-sign passes as proof of
pickup. The two checks that take a list of expected accounts refuse an
empty one.

A verdict is only as good as the server that was asked. A lying server can
invent a transaction. `connect()` asks one of two public servers. To ask one
you run, start a testnet or devnet server on your own machine and use
`net.connect_own("http://localhost:5005")`. That client can only read. It
refuses any other address, and a server that says it is on the main network or
any other one. Nothing here asks two servers and compares them.

### Traps the verifiers handle

These are the ways a naive check goes wrong. The fourth turned up in
offline tests. The fifth is a precaution. The others were seen on testnet.

1. **A Batch that succeeds and does nothing.** The ledger reports
   `tesSUCCESS` for a Batch once its fee is paid, even if no inner
   transaction was applied. The verifier looks up every inner transaction
   on its own.
2. **An old inner transaction with the same ID.** Two Batches can hold an
   inner transaction that is byte for byte the same. If the first Batch
   applied it and the second did not, a lookup by ID still finds it. The
   verifier requires each inner transaction to name this Batch as its
   parent and to sit in the same ledger.
3. **A stamp sent by a delegate.** With permission delegation, an account
   that was allowed to change one small setting can send an empty
   `AccountSet`, memo and all, in the other account's name. The verifier
   refuses any stamp that carries a `Delegate` field.
4. **A changed signature that still verifies.** The signature check in
   xrpl-py accepts some encodings the ledger would reject. `verify_detached`
   first requires the one strict encoding, for both key types.
5. **A memo that reads two ways.** JSON with a repeated key means different
   things to different parsers. A memo is refused unless it is byte for
   byte the canonical form.
6. **A memo on the Batch itself.** The parties approve what is inside a
   Batch. The one that submits it can add a memo to the outside, which the
   others never approved. A co-sign with anything extra there is refused.
7. **An approval used late.** The submitter can change when a Batch ends
   after the others approved it. The end on each inner transaction stops
   that. `check_cosign_batch` refuses a Batch without one and says which
   ledger is the last one. Given a client, it refuses an end that is far off.
8. **A relay taken for a speaker.** Any account can stamp a set of offline
   signatures, and the kind comes from the set. So a stamp of kind `x` by
   account A need not be A's own word. `verify_stamp` refuses such a stamp.
   `verify_detached_bundle` reads it, and says who signed. The same goes for
   a memo on a payment or any other transaction: `verify_stamp` takes it only
   if the caller asks.

## Limits

This is early research on test networks. These are the known limits.

- **Garbage in, garbage kept.** Said above. It is the main one.
- **An address is not a company.** The core does not tie an account to a
  carrier, a broker or a person. The `identity` module does, but only
  through statements by others.
- **The clock is coarse.** A ledger's close time is rounded, to ten seconds
  in normal running, then pushed forward if needed so it is later than the
  ledger before it. Read it as good to about ten seconds.
- **One key per account.** In the core, Batch approvals and detached
  signatures work for an account that signs with its master key or a
  regular key. The core co-sign does not handle signer lists, or tickets,
  which would remove the "send nothing else meanwhile" rule from the Batch
  window. Outside the co-sign, `paydelivery` and `payee` use signer lists,
  and `driverkey` signs one-party stamps on tickets.
- **Old detached sets need a server with history.** Checking a set means
  asking what the signer's key was in the stamp's ledger. A server that has
  dropped that ledger cannot answer, and the check fails with a clear
  reason.
- **Nobody else pays.** The party that submits pays the fee. The ledger
  also allows a Batch paid for by an account with no stamp in it, such as a
  platform covering fees for both sides. That was tried by hand on testnet
  and works. The core does not build it.
- **Traffic is visible.** Who signed with whom, and when, is public.
- **No law has been checked.** Nothing here says a stamp is a valid
  signature, record or log under any rule or regulation. That is a
  question for a lawyer, per use.
- **Test networks get reset.** Transaction hashes in old results files will
  stop resolving one day.
