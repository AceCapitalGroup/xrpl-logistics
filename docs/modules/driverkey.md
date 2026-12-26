# Driver keys: who may sign for a carrier, dead zones, lost phones

Module `xrpl_logistics/driverkey.py`. Example `examples/07_driverkey.py`.
Testnet only. All names and numbers are made up.

## The trucking problem

A carrier needs other people to sign for it: drivers at the dock, and often a
dispatcher who books the load. Each should be able to sign their own kind of
record, and nothing else. Phones get lost, stolen and handed on, and drivers
leave. If a lost phone still counts, a thief signs for a load and the shipper
loses the freight. If the list of good phones sits only in the carrier's own
system, nobody can show later whether the phone was cut off before the pickup
or after it, so the honest carrier cannot prove it acted in time.

## Which way to use

| Structure | Can the key do more than sign handoffs? | Verdict |
|---|---|---|
| **Roster, keys only.** Drivers hold a key with no account and sign offline | No | **Use this** for handoffs signed offline. `bol` and `detention` read on-ledger co-signs only, so there the driver needs a funded account |
| Roster, funded accounts. Drivers can also co-sign on the ledger | Only with the XRP in the driver's own account | Good, if both sides have signal |
| Delegation. The driver's account stamps in the carrier's name | **Yes** | Too broad for a phone |
| Signer list. The driver's key is a signer on the carrier's account | **Yes, everything**, payments included | Rejected |

## How it works

### Roster

1. **List.** The carrier puts its drivers' addresses in a `Packet`, one field
   each, plus its own address (`make_roster`). Every field is hashed with its
   own salt.
2. **Publish.** It stamps the root with an `AccountSet`, kind `driver-roster`
   (`publish_roster`). From that ledger on, this roster replaces the last one.
3. **Proof.** Each driver gets a proof for their own field (`show_driver`). It
   names no other driver.
4. **Handoff.** Driver and dock co-sign as in the core: one `Batch`, or
   detached signatures and one `AccountSet` stamp.
5. **Check.** `verify_driver_handoff` checks the co-sign, then reads the
   carrier's history for the last roster at or before **the handoff's own
   ledger**, then checks the proof against that root. `verify_driver_stamp`
   does the same for a stamp the driver signed alone. With no ledger named,
   `verify_on_roster` answers "is this driver on it now?" for a dock.
6. **Cut-off.** The carrier stamps a new roster without that driver. One
   transaction cuts off any number of drivers.

### A dispatcher who books for the carrier

A dispatch service works under the carrier's USDOT and MC numbers and has
none of its own. The broker needs to know that this dispatcher may book for
this carrier. The carrier needs the dispatcher to be able to do that and
nothing more.

Use the roster. The carrier lists the dispatcher's own key with limits:

```python
desk = driverkey.limited("dispatcher", ["tender"], until=ripple_now() + 90 * 86400)
roster = driverkey.make_roster(carrier.address, drivers, {dispatcher_address: desk})
```

- **Kinds.** The entry names the kinds of record the key may sign. Here that
  is the rate confirmation. A check for any other kind, such as an approved
  invoice, refuses it.
- **End date.** After `until` the entry counts for nothing, by the ledger's
  clock. A record signed before the end stays good.
- **Cut-off.** A new roster without the entry, one transaction.
- **No rights on the account.** The key is the dispatcher's own. It cannot
  pay out of the carrier's account or change anything on it. The payee lock
  is a separate account with its own keys, so the dispatcher cannot change
  where the carrier is paid either.

`tender.check_pickup` accepts a rate confirmation co-signed by the broker and
a listed dispatcher (`agent`). The carrier itself still accepts the tender.

Do not use delegation for this, and never delegate `NFTokenAcceptOffer`:
accepting an offer can pay its price out of the carrier's account. Do not
give a dispatcher the carrier's own key or a key of the payee lock. A
dispatcher who works for several carriers should use one key for each, so
that a lost key or a cut-off touches one carrier. This hides nothing from
the carriers: tell each of them about the others. A dispatcher who can
choose which carrier gets a load is allocating traffic, and may then need
broker authority (49 CFR 371.2(b), not checked against the rule text).
Separate keys do not change that.

A driver can also stamp alone: "arrived", "loaded", "departed"
(`verify_driver_stamp`, any kind). That gives a dated status the dispatcher
can pass on. It proves when the stamp was sent, not where the truck was.

The check finds the roster itself. Nobody hands it over. It refuses if the
server does not hold every ledger since that roster, if the last roster is
malformed, or if the proof is from another roster.

**A set of offline signatures is not the word of the account that stamps it.**
Any account may stamp one for others. So `verify_driver_stamp` refuses such a
stamp, and `roster_at` refuses one of kind `driver-roster`: otherwise a thief
could sign a roster and have the carrier stamp it. If the carrier's account
stamps sets for its drivers, look at the kind first. After a false one, every
later handoff is refused until the carrier publishes a roster again.

**A new roster makes every old proof stale.** The salts are new, so each driver
who stays needs a new proof. The carrier can send it to the dock instead of the
phone. Old handoffs keep needing the old proof, so keep every roster.

### Delegation

1. The driver has a funded account. The carrier sends `DelegateSet` with one
   permission, `AccountTickSizeSet` (`grant_stamp_right`).
2. The driver's account sends an `AccountSet` that names the carrier as
   `Account` and itself as `Delegate`, with a stamp memo (`delegated_stamp`).
   The driver's account signs it and pays the fee.
3. `verify_delegated_stamp` checks the carrier, the driver, the kind, the ref
   and the root, that nothing else is in the transaction, and that the
   delegation was there in that ledger.
4. The carrier sends `DelegateSet` with an empty list (`revoke_stamp_right`).

A delegated stamp is a record type of its own. Its kind on the ledger starts
with `delegated-`, and the core's own checks refuse it because of its
`Delegate` field. It says "the carrier's delegate said this", not "the carrier
signed this".

An honest server cannot show a delegated transaction with no delegation behind
it, because the ledger refuses one. So the last part of step 3 only ever
refuses a right that was taken back in the very ledger of the stamp.

### What else that permission lets the driver's key do

`AccountSet` cannot be delegated as a whole. No permission means "stamp only".
Five permissions each allow one setting, and all common fields, memos
included. `AccountTickSizeSet` looks like the least harmful of the five, and
**it is still too broad for a phone.** Run on testnet, on the carrier's
account, with the key of a driver called Ann:

| Attempt with Ann's key | Result |
|---|---|
| Change the carrier's `TickSize` | `tesSUCCESS` |
| Write **any** memo in the carrier's name: any kind, any load, even a false roster | `tesSUCCESS` |
| Use up a Ticket the carrier had set aside | `tesSUCCESS`, Ticket gone |
| Take the carrier's next sequence number while a co-sign waits | `tesSUCCESS`, and the co-sign `Batch` lands hollow |
| Pay out of the carrier's account | `terNO_DELEGATE_PERMISSION` |
| Change the carrier's `Domain` | `terNO_DELEGATE_PERMISSION` |
| Set a new key on the carrier's account | `temINVALID` |

So the key cannot take money or widen its own rights. It can put words in the
carrier's mouth and block the carrier's own transactions, again and again,
until it is cut off. The false roster is harmless here only because `roster_at`
ignores every delegated stamp. Software that does not look at `Delegate` would
believe it.

The five permissions, from XLS-74 and the `AccountSet` page on xrpl.org. Only
the first was run here. `examples/00_core.py` runs `AccountDomainSet`.

| Permission | What the driver could also change | Who reads that setting |
|---|---|---|
| `AccountTickSizeSet` | Rounding of prices for tokens this account issues | Nobody, if the carrier issues none |
| `AccountEmailHashSet` | A hash some apps turn into a picture | Apps that show account pictures |
| `AccountTransferRateSet` | The fee on tokens this account issues | Holders of its tokens |
| `AccountMessageKeySet` | The key others use to encrypt messages to it | Anyone who writes to the carrier |
| `AccountDomainSet` | The website the account names | The identity module. **Do not grant** |

Delegated stamps also use the carrier's sequence number. Two drivers who send
at the same moment collide. Tickets avoid that, at 0.2 XRP each.

### Signer list: why not

With `SignerListSet` a driver's key can sign for the carrier's account. The
ledger has no way to say what for. In the example, a key with weight 1 and a
quorum of 1 sends one drop of the carrier's XRP to another account, alone, with
no account of its own. It could as well have sent all of it, or replaced the
carrier's keys.

A higher quorum helps. With dispatch at weight 32, the driver at 1 and a quorum
of 33, the same payment is refused (`tefBAD_QUORUM`). But then dispatch must
sign every handoff, and must read each one, because the pair can still do
anything. That is a co-signature by dispatch, not a narrow right for a phone.
The driver addresses in the list are public as well.

### Dead zones

1. With signal, the driver's account sends `TicketCreate` (`make_tickets`), and
   the phone works out an end (`last_ledger_in`).
2. With no signal, the phone signs a stamp on each Ticket
   (`sign_ticket_stamp`). Nothing touches the network.
3. With signal again, the stamps are sent, in any order.

**One Ticket spoils the account for the other modules.** `detention`, `eld`,
`fuel` and `livestock` read an account's whole numbered history. An account
that ever made a Ticket has gaps in it, and their checks then refuse. Use
Tickets on an account kept for that, not on the one a driver signs dock
times with.

The example signs arrival, then departure, and sends departure first. Both land
and both verify. The ledger then shows them in the order they were **sent**.
A Ticket stamp does not record when it was signed.

**The `LastLedgerSequence` trade-off.** The end is fixed at signing, as a ledger
number.

| End | What happens |
|---|---|
| Too soon | The stamp dies in the dead zone: `tefMAX_LEDGER`. The Ticket stays, and stays locked |
| Too late | A signed stamp stays good. Whoever has a copy can send it, at a time of their choosing |

Eight hours was about 8,300 to 8,400 ledgers on testnet that day. The pace
changes, so leave a margin. The core refuses to send a transaction with no end
at all. To void a signed stamp early, use its Ticket for something else.

| | Tickets | Detached signatures (core) |
|---|---|---|
| Signal **before** the dead zone | Needed, to create the Tickets | Not needed |
| Signal **at** the handoff | Not needed | Not needed |
| Signal **after** | Needed for every stamp | Needed once, by any device, for the whole set |
| Who can send it | Anyone who holds the signed stamp | Anyone with a funded account and the set |
| Driver's account | Funded | None needed |
| Locked | 0.2 XRP for each unused Ticket, 250 at most | Nothing |
| Ties both sides together | No. Each side has its own stamp, and one may never be sent | Yes. The set is complete or it is refused |
| End | A ledger number, so an estimate | A time |
| Time on record | When it was sent | When it was stamped |

For a handoff, detached signatures win on every line that matters. Tickets fit
a stamp by one party alone, or many senders sharing one account.

### Lost phone

| | Delegation | Roster |
|---|---|---|
| Cut-off | One `DelegateSet` per phone | One `AccountSet` for any number of phones |
| The phone sends a stamp afterwards | The **ledger** refuses it: `terNO_DELEGATE_PERMISSION` | It lands, and the **check** refuses it |
| Signed before, sent after | The ledger refuses it, in the same way. Tried once by hand on testnet, not in the example | Lands, and the check refuses it |
| Stamped before | Still passes, by its own ledger | Still passes, by its own ledger |

The third line is on purpose. The ledger cannot tell an honest stamp that was
late from one a thief sent. If the driver was honest, the carrier can stamp the
record itself.

Never put an old key back. A signed stamp that was never sent would count again.
Give the driver a new key.

## What the ledger proves and what it does not

It proves:

- That a key was on the carrier's roster, or was its delegate, **in the ledger
  of the handoff**. The carrier cannot backdate a cut-off or a hiring.
- That the roster in force was that one. Every stamp the carrier sent is in its
  history.

It does not prove:

- **Who held the phone.** A key is not a person. Someone still has to look at a
  photo ID.
- **That a roster is right.** It proves what the carrier said, and when.
- **Which carrier the driver was working for.** A roster needs no consent. Any
  carrier can list any address it has seen, and that driver's next handoffs then
  pass for that carrier too. Put the carrier in the record that both sides sign.
- **When an offline stamp was signed.** Only when it was sent.
- **Anything about the time between the loss and the cut-off.** What the thief
  signs then counts.

**Does it need a ledger?** Partly.

| Step | What the ledger adds over a plain database |
|---|---|
| "Is this phone good now?" | Little. A page on the carrier's site does the same |
| "Was it good at that handoff?" | The most. Neither side can move the date |
| Delegation | The ledger itself blocks a phone that was cut off |
| Signing in a dead zone | Nothing. Plain signatures do it |
| Keeping the key safe on the phone | Nothing |

### What an outsider sees

| Structure | Public |
|---|---|
| Roster, keys only | That the carrier changed its roster, and when. No driver address, if the dock or the carrier stamps the set |
| Roster, funded accounts | Each driver account's handoffs. If the carrier paid to open the account, that ties it to the carrier |
| Delegation | **The whole list of drivers' accounts.** One `account_objects` request shows it. The example does this |
| Signer list | The whole list, in the same way |

The length of a proof also gives away roughly how many drivers there are. One
address used for years is a trail of one person's work, even with no name on it.
Anyone who learns whose address it is can follow that person, for good. So do not
use a funded driver account with a real driver.

## Measured cost

Fees are from the testnet run. The base fee is 10 drops. The example is 23
transactions and 320 drops.

| Step | Transactions | Fee (drops) |
|---|---|---|
| Publish a roster, or cut drivers off | 1 | 10 |
| **Per handoff, offline signatures, one stamp** | **1** | **10** |
| Per handoff, co-signed in a Batch | 1 | 50 |
| Check a handoff | 0 | 0 |
| Grant, or revoke, a delegation | 1 | 10 |
| A delegated stamp. The driver's account pays | 1 | 10 |
| Create Tickets, any number up to 250 | 1 | 10 |
| A stamp on a Ticket | 1 | 10 |

Reserves are locked, not spent: 1 XRP for each account, 0.2 XRP for each object.
The carrier's own account is counted.

| Structure | Drivers | Accounts | Objects | XRP locked | Transactions to set up | To add one | To cut one off |
|---|---|---|---|---|---|---|---|
| Roster, keys only | 1 | 1 | 0 | 1 | 1 | 1 | 1 |
| | 10 | 1 | 0 | 1 | 1 | 1 | 1 |
| | 200 | 1 | 0 | 1 | 1 | 1 | 1 |
| Roster, funded accounts | 1 | 2 | 0 | 2 | 2 | 2 | 1 |
| | 10 | 11 | 0 | 11 | 11 | 2 | 1 |
| | 200 | 201 | 0 | 201 | 201 | 2 | 1 |
| Delegation | 1 | 2 | 1 | 2.2 | 2 | 2 | 1 |
| | 10 | 11 | 10 | 13 | 20 | 2 | 1 |
| | 200 | 201 | 200 | 241 | 400 | 2 | 1 |
| Signer list | 1 | 1 | 1 | 1.2 | 1 | 1 | 1 |
| | 10 | 1 | 1 | 1.2 | 1 | 1 | 1 |
| | 200 | 7 | 7 | 8.4 | 13 | 1 | 1 |

- The table is arithmetic (`structure_cost`). The example read the number of
  objects from the ledger for one delegate, one signer list and three Tickets:
  1, 1 and 3. Nothing was run with 10 or 200 drivers.
- To set up means: open each driver's account with a `Payment`, then one
  `DelegateSet` each, or one roster for all.
- A signer list holds 32 keys, so 200 drivers need seven carrier accounts: six
  more to open, and seven lists. When every list is full, adding one driver
  takes two transactions, not one.
- A delegate must have a funded account. For a key without one, `DelegateSet`
  fails with `tecNO_TARGET`.
- Tickets come on top: 0.2 XRP for each one not used yet.
- Cutting a driver off does not free the 1 XRP in the driver's account. Deleting
  that account costs 0.2 XRP (xrpl.org), needs its key, and was not run here.

## Limits and open questions

- **The driver's own account stays open to a thief.** The roster says its stamps
  do not count. It does not stop them, or save the XRP in it. Keep little there,
  or use keys only. The carrier could also hold each account's master key and
  give the phone a regular key, which it could then replace. Not built.
- **The key sits in an app.** The ledger takes secp256k1 and Ed25519 keys. An
  iPhone's secure chip holds only P-256 keys, so the app has the plain key in
  memory while it signs.
- **A tricked or bribed driver still signs.** No key design helps with that.
- **A driver's entry lists a key, not duties.** A driver's key can sign any
  kind of record, a tender included. Decide which kinds you take from a
  driver, and name the kind in every check. Only an entry made with `limited`
  is held to its kinds.
- **A dock with no signal does not see a cut-off.** Check the roster as late as
  possible before loading.
- **Same ledger.** A roster counts for the whole ledger it lands in. A handoff
  in the same ledger is judged by the new roster, whichever came first.
- **A roster has no end date.** The last one stays in force until the carrier
  stamps another. Only an entry made with `limited` can end by itself.
- **The check reads the carrier's whole history.** For a carrier with thousands
  of transactions that is slow. Keep the roster on an account that does little
  else. It also needs a server that holds every ledger since the last roster.
- **A delegated stamp has one side.** It is not a co-sign, and the core's Batch
  checks refuse a delegate. By XLS-75 a delegate can take part in a Batch. That
  was not built.
- **Refusals for want of a right are slow.** `terNO_DELEGATE_PERMISSION` means
  "maybe later" to the server. It is final only once the transaction has expired.
- **Not checked by a lawyer.** Whether a driver's key counts as the driver's
  signature, or the carrier's, is not settled here. For documents a carrier must
  keep, 49 CFR 390.32 asks for a method that identifies a particular person. A
  key alone does not.

## Functions

Every public function not named above. A name ending in `=` has a default.

| Function | What it does |
|---|---|
| `delegated_rights(client, carrier, driver, ledger_index=)` | The rights the carrier has delegated to the driver's account, as one ledger holds them. |

## How to run

```
python examples/07_driverkey.py                    # testnet, about five minutes
python -m unittest discover -s tests               # offline tests
```

In your own code:

```python
from xrpl_logistics import driverkey, handoff
from xrpl_logistics.net import ripple_now

# The carrier. Drivers send in the address of the key on their phone.
roster = driverkey.make_roster(carrier.address, [driver_1, driver_2])
driverkey.publish_roster(client, carrier, roster)       # keep roster.to_private_dict()
shown = driverkey.show_driver(roster, driver_1)         # goes to the driver, or to the dock

# The dock, before loading
driverkey.verify_on_roster(client, carrier.address, driver_1, shown)

# The handoff, with no signal on either side. Each signs on their own device.
parties, expires = [driver_1, dock.address], ripple_now() + 3600
signatures = [handoff.sign_detached(wallet, root, "pickup", parties, expires, ref)
              for wallet in (driver_wallet, dock)]
done = handoff.stamp_detached_bundle(client, dock, signatures)      # once there is signal

# Anyone, later
driverkey.verify_driver_handoff(client, done["hash"], root, carrier=carrier.address,
                                driver=driver_1, others=[dock.address], shown=shown,
                                kind="pickup", ref=ref, signatures=signatures)

# A phone is lost
driverkey.publish_roster(client, carrier, driverkey.make_roster(carrier.address, [driver_2]))
```
