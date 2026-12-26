# paydelivery

Pay on delivery, a fuel advance, and a holdback with an arbiter. Testnet
only. The dollar in it is a test token, worth nothing.

## The trucking problem

A carrier delivers first and is paid later, often 30 to 45 days later. It
can check the broker's credit and its $75,000 bond, but it cannot see money
set aside for this load. To be paid sooner it takes quick pay or sells the
invoice, for a fee. The broker has the opposite worry: money sent early,
such as a fuel advance, can go to a truck that never arrives. When part of
the pay is kept back over a claim, one side holds it, and the other side
has to argue for it.

## How it works

Nobody in the middle holds the money. It sits in an escrow on the ledger, or
in an account that needs two of three signatures.

**Linehaul on delivery**

1. The receiver's dock makes a code. It has to agree to this first: it is
   not a party to the freight bill and gains nothing from it. It gives the
   code's *condition* to the broker and to the carrier. The code stays on
   the dock's device.
2. The broker locks the linehaul: `EscrowCreate`, to the carrier, on that
   condition, with a cancel time. A memo ties it to the load record.
3. Before the truck moves, the carrier runs `verify_lock`. Is the money
   there, on the agreed terms, on the dock's own condition, for long enough?
4. At delivery, dock and driver co-sign (`Batch` of two `AccountSet` stamps).
   The dock hands over the code.
5. The carrier opens the lock: `EscrowFinish` with the code. The money can
   only go to the carrier, whoever sends this transaction.
6. No delivery: after the cancel time the code stops working and the broker
   takes the money back with `EscrowCancel`.

**Fuel advance.** The same thing, smaller. The shipper's dock holds the code
and hands it over at pickup.

**Proof and payment in one Batch.** Steps 4 and 5 can be one all-or-nothing
`Batch` with three parts: the dock's stamp, the driver's stamp, and the
`EscrowFinish`. The dock builds and approves it. The driver checks it
(`check_delivery_batch`), signs it, pays the fee and submits it.

The dock's approval runs out. `build_delivery_batch(..., window=20)` puts an
end, about a minute away, on the Batch and on everything in it. The approval
covers the inner ends, so the driver cannot keep it for later. The driver runs
`check_delivery_batch(..., client=client)`. It refuses an inner transaction with
no end, one whose end has passed, and one whose end is more than `max_window`
ledgers away (`MAX_WINDOW`, 40). Leave `client` out and only a missing end is
refused: `details["expiry_checked"]` is then `False`. `submit_delivery_batch`
always checks all of it. If you build with a `window` above 40, pass a larger
`max_window` to both.

**Holdback**

1. A fresh account opens a trust line (`TrustSet`). It names broker, carrier
   and arbiter as signers, two needed (`SignerListSet`). Then it switches
   off its own master key (`AccountSet`).
2. Each party runs `verify_holdback`. Only then does the broker pay in
   (`Payment`).
3. Any two sign a `Payment` out.

| The arbiter alone | |
|---|---|
| Can | Nothing on the ledger. It can offer its signature to either side, or to neither. |
| Cannot | Move the money, block a release the other two agree on, or change the signers. |

Two parties together can do anything. Broker and carrier can drop the
arbiter. **Arbiter and broker can take all the money back.** So the carrier
must trust the arbiter not to side with the broker unfairly. The ledger only
makes sure that no one acts alone, and shows who signed.

**The holdback has no cancel time.** If broker and carrier disagree and the
arbiter will not sign, or two of the three lose their keys, the money stays
stuck there, with no way back by itself.

### Refusals, as the ledger gave them

| Tried on testnet | Result code |
|---|---|
| Opening a lock with a wrong code | `tecCRYPTOCONDITION_ERROR` |
| The right code, after the cancel time | `tecNO_PERMISSION` |
| The carrier cancels early | `tecNO_PERMISSION` |
| The broker takes the money back early | `tecNO_PERMISSION` |
| The arbiter alone signs a release | `tefBAD_QUORUM` (turned away, never on the ledger) |
| The holdback account's old master key | `tefMASTER_DISABLED` (turned away, never on the ledger) |
| A Batch with a wrong code in it | `tesSUCCESS`, and nothing applied: no pay, no stamps |
| The dock's approval, used after its window with the Batch's own end moved | [`tesSUCCESS`, and nothing applied](https://testnet.xrpl.org/transactions/8FC65CA99E7BBF7EB822940F582214CB8D64C3D9217EB6EB27A078D7A95CF008) |
| The same, from a Batch with no inner ends (tried by hand) | [**It paid**](https://testnet.xrpl.org/transactions/292948885390402A53C3D76E41C6CF30DAA1E3EA432E73E05519D7E10A25EC57). So the check refuses such a Batch |

### What the one Batch does and does not do

**It works.** Stamps and payment landed in one ledger. With a wrong code
inside, neither stamp landed either.

**It does not mean "no payment without proof".** The code alone opens the
lock, and the Batch carries the code. That leaks in two ways:

- The driver sees the code before signing. The driver could drop the Batch
  and open the lock directly.
- A Batch that lands empty still puts the code on the public ledger. In the
  example a stranger reads it there and opens the lock. The carrier is paid.
  There is no delivery stamp.

The end on the Batch does not help with this. The code itself opens the lock
until the cancel time. A Batch sent too late lands empty and publishes the code,
which is why the driver's check refuses one whose end has passed.

The money still reaches the right party, and only after the dock let go of
the code. But a payout is not proof of delivery. `verify_payout` says so,
and `verify_delivery_batch` refuses such a payment.

### A lock that does not point at the load

A ledger cannot hide an amount. What can be hidden is which load the amount
is for. `private_terms` makes a lock that carries a random label and the root
of a small payment record. The record holds the load's root and label,
salted, and stays with the payer and the carrier.

| Step | Who | Function |
|---|---|---|
| 1. Each side opens a payment account that signs nothing else | payer, carrier | none: an ordinary account |
| 2. Make the terms and the payment record | payer | `private_terms` |
| 3. Lock the money | payer's payment account | `lock_payment` |
| 4. Check the lock, and that the record is about this load | carrier | `verify_lock`, `verify_private_record` |
| 5. Open the lock with the dock's code | carrier's payment account | `tokens.finish_token_escrow` |
| 6. Check the payout | anyone shown the record | `verify_payout` |

The example runs it and then checks the lock for everything a shipper knows:
the load's root, its label, and the broker's, carrier's and driver's
accounts. None of them is on it. Looking the lock up by the load's own root
and label is refused.

What it costs, and what still leaks:

- **Both payment accounts must stay apart.** Fund them from outside the
  ledger, and never move money between them and the accounts on the
  paperwork. One payment between the two is enough to tie them together.
- **No proof and payment in one Batch.** That Batch puts the dock, the driver
  and the lock in one transaction, which ties the lock to the load again.
  With a private lock the delivery is co-signed as its own step.
- **The dock that made the code can find the lock.** The lock carries the
  code's condition, and the dock knows it. So the receiver's dock can read
  the amount. The shipper and everyone else cannot.
- **Timing and round numbers.** Someone who watches every lock on the ledger
  can guess that a lock made minutes after a tender belongs to it. This
  stops a party from looking the rate up. It does not stop a determined
  analyst.
- **Anyone shown the payment record can find the payment.** That is what the
  record is for: an auditor, a factor or a court.

## What the ledger proves and what it does not

It proves:

- the money was locked, for whom, how much, and until when;
- it was released by the code, at a certain time, or went back;
- with the Batch, that both stamps and the payment happened in one ledger;
- which two parties signed a holdback release.

It does not prove:

- that the goods arrived, or arrived in good order. It proves the dock let
  the code out;
- that the arbiter's decision was fair;
- that the three signers are three different people;
- who is behind any address.

**Where the ledger adds little or nothing.** Speed: instant bank transfers
already settle in seconds. A fuel advance: if the broker is awake at pickup,
a plain payment does the same job. What the lock adds is that the carrier can
see the money beforehand, that the broker cannot pull it back early, and that
no company holds the money. Whether anyone here needs a license is a question
for a lawyer.

## Measured cost

From `results/04_paydelivery.json`, testnet, 2026-12-26 (UTC). Base fee 10 drops.
1,000,000 drops are 1 XRP.

| Transaction | Fee in drops | Paid by |
|---|---|---|
| Lock (`EscrowCreate`) | 10 | broker |
| Co-sign at a dock, two parties (`Batch`) | 50 | the first signer, here the dock |
| Open a lock with a code (`EscrowFinish`) | 375 | whoever sends it |
| Stamps and payment in one `Batch` | 425 | driver |
| Take the money back (`EscrowCancel`) | 10 | broker |
| Holdback release, two signatures | 30 | the holdback account |
| Set up a holdback account, once | 30 (3 transactions) | the holdback account |
| Set up two payment accounts for private locks, once | 20 (2 trust lines) | each account |
| A private lock, and opening it | 10 and 375 | the two payment accounts |

A failed attempt that reaches the ledger costs its full fee.

Counted from the example: the fuel, pickup and holdback steps of load one, with
the delivery step of load one or of load two.

| One load, with fuel advance and one holdback release | Transactions | Fees |
|---|---|---|
| Delivery and payment as separate steps | 8 | 910 drops |
| Delivery and payment in one Batch | 7 | 910 drops |

The Batch saves a transaction, not money.

The library fills in more than the ledger asks for an `EscrowFinish` with a
code. Tried by hand on testnet: 349 drops was turned away
(`telINSUF_FEE_P`), 350 was accepted.

| Reserve | Amount | Held until |
|---|---|---|
| Each open lock, on the broker | 0.2 XRP | the lock is opened or cancelled |
| Both locks of one load | 0.4 XRP | same |
| Holdback account: 1 XRP base, signer list, trust line | 1.4 XRP | the account is closed. It can serve many loads between the same three parties. |

In the saved run the payment came two ledgers after the delivery co-sign, 9
seconds on the ledger's clock. That clock is only good to about ten seconds.
With the Batch both are in one ledger.

## Which money works where

Every example runs on testnet with a test dollar that is worth nothing. This
table is about a later version with real money. Fees are always paid in XRP,
whatever the load is paid in.

| Tool | A dollar token whose issuer allows locking | RLUSD on testnet | RLUSD on mainnet |
|---|---|---|---|
| Lock on a code (escrow): linehaul, fuel advance, detention deposits, a factor's reserve | Yes | Yes. Its testnet issuer has locking on | No, as read from a web page on 2026-12-24. Check again before relying on it |
| Account that needs two of three signatures: holdback, locked detention | Yes | Yes | Yes. It uses ordinary payments |
| Check: detention as a promise | Yes | Yes | Yes |
| Plain payment: an invoice, a release, the price of an invoice | Yes | Yes | Yes |

On testnet, the lock and the two-of-three account were run with RLUSD on
2026-12-26: `examples/15_rlusd.py`, saved as `results/15_rlusd.json`. The
Check and the mainnet column have not been run. The issuer of RLUSD can
freeze a balance and claw it back, and that reaches into a two-of-three
account as well. `tokens.issuer_rules()` reads both switches from the
ledger.

**XRP as the money is not supported.** The ledger would allow it, and a
payment channel holds nothing else. But every function here takes an issued
token, and a freight bill paid in XRP would move with XRP's price between
the lock and the delivery. So the two work together this way: a stable
dollar such as RLUSD for the money, and XRP for the fees and the reserves.

Two modules stand apart. `fuel` uses its own token, made for one load, by
design. A credential in `identity` can only be priced in XRP.

## Limits and open questions

- **RLUSD cannot be put in an escrow on mainnet today**, as far as we could
  read. See the table above. The locks here need a token whose issuer allows
  it.
- **The amount is public, and a plain lock points at the load.** The load
  record hides the rate behind a hash. An escrow shows the amount, the payer
  and the carrier to everyone. A lock made with `Terms` also carries the
  load's label, and runs between the accounts that sign the load's paperwork.
  So a shipper's dock, which learns both accounts at the pickup check, can
  read what the broker pays and work out its margin. Use a private lock,
  below, when that matters.
- **It pays the carrier, not its factor.** A lock names one account. A
  factored carrier's lock goes around its factor.
- **Paid in full, whatever the delivery record says.** A shortage or damage
  noted at delivery does not reduce the linehaul. A cargo claim is still to
  be filed, outside this module.
- **The dock holds the power.** If it refuses to hand over the code, or loses
  it, the money goes back to the broker after the cancel time, delivered or
  not. A dock and a carrier who collude can take the money with no delivery.
- **A late truck.** After the cancel time the code is worthless. Set the time
  with room to spare.
- **A lock is all or nothing.** A short delivery cannot be part paid from it.
  That is what the holdback is for.
- **The broker's cash is tied up** from the day it locks the money. It loses
  the weeks of float it has now. Few will offer that for free.
- **Use a code once.** Opening a lock publishes it. A second lock on the same
  condition could then be opened by anyone.
- **Never take the condition from the broker.** A broker could lock the money
  on a code nobody has. `verify_lock` compares it with the one in the terms,
  so put the dock's own there.
- **The issuer still has power.** It can stop a lock from opening. Tried by
  hand on testnet: after the issuer deep-froze the carrier's trust line, the
  right code gave `tecFROZEN`, and `verify_lock` still passed. An issuer that
  allows clawback could use it on the holdback account. Not tested here. The
  only issuer setting `verify_lock` looks at is a transfer fee, which it refuses.
- **The carrier should open a trust line first.** `verify_lock` does not check
  for one. Tried by hand on testnet: without it, nobody else can open the lock
  (`tecNO_LINE`), so a delivery Batch sent by the driver's account would land
  empty and publish the code. The carrier's own `EscrowFinish` worked and opened
  the line. An account that blocks unapproved deposits must also open its locks
  itself. That was not tested.
- **Signing a release takes two people within about a minute.** It names a
  sequence number and expires. Tickets would remove the rush. Not built.
- **Nothing checks a release before it is signed.** `sign_release` signs whatever
  payment it is given. Read the destination, the amount and the memo first.
- **`verify_payout` needs the lock's own transaction.** The load record is in the
  memo on the `EscrowCreate`, so a server that no longer has it gets a refusal.
- **`verify_holdback` is strict.** Someone else can put a harmless object,
  such as a Check, in the account's list, and the check then refuses the
  account. That is a nuisance, not a loss.
- **Empty Batches may get rarer.** The `fixCleanup3_5_0` amendment, not
  active on testnet on 2026-12-24, makes servers turn away an all-or-nothing
  Batch whose sequence numbers are already used. The code has still been
  shown to that server.
- **No law has been checked.** Whether an arbiter needs a license, and what a
  lock means in a bankruptcy, are questions for a lawyer.

## How to run

```
python examples/04_paydelivery.py     # testnet, about six minutes
python -m unittest discover -s tests  # offline
```

A short version, with the names from [CORE.md](../CORE.md):

```python
from xrpl_logistics import paydelivery as pay
from xrpl_logistics.net import ledger_time, new_secret
from xrpl_logistics.tokens import amount, finish_token_escrow

code = new_secret()                                     # on the dock's device
terms = pay.Terms(broker.address, carrier.address, amount(issuer.address, "USD", "1300"),
                  code.condition, root, "linehaul-lock", ref)
deadline = ledger_time(client) + 3 * 86400

locked = pay.lock_payment(client, broker, terms, deadline)
seen = pay.verify_lock(client, locked["hash"], terms, open_until=deadline)     # the carrier
sequence = seen.details["sequence"]

paid = finish_token_escrow(client, carrier, broker.address, sequence,          # after delivery
                           terms.condition, code.fulfillment)
pay.verify_payout(client, paid["hash"], terms, sequence)
```

| Function | What it does |
|---|---|
| `Terms(payer, carrier, amount, condition, root, kind, ref)` | One payment as agreed. Every check takes one, so nothing goes unnamed. |
| `lock_payment(client, payer, terms, cancel_after)` | The payer locks the money. |
| `verify_lock(client, tx_hash, terms, open_until)` | The carrier's check before the truck moves. Gives the `sequence` the others need. |
| `code_opens(condition, fulfillment)` | Does this code fit? No network needed. |
| `verify_payout(client, tx_hash, terms, sequence)` | The carrier was paid from this lock, and the lock was made for this job. |
| `build_delivery_batch(client, terms, sequence, dock, driver, fulfillment, *, window=20)` | The dock's step. Approve the result with `net.sign_batch_v1_1`. |
| `check_delivery_batch(batch, terms, sequence, dock, driver, *, client=None, max_window=40)` | The driver's look before signing. Refuses anything extra, a memo on the Batch itself included, and an approval that does not run out soon. |
| `submit_delivery_batch(client, batch, driver, terms, sequence, dock, *, max_window=40)` | Checks, signs, submits, confirms. |
| `verify_delivery_batch(client, tx_hash, terms, sequence, dock, driver)` | Delivery and payment, from one hash. Refuses a memo or any other extra field on the Batch itself. |
| `open_holdback(client, account, issuer, currency, parties)` | Makes a two-of-three account. |
| `verify_holdback(client, address, parties, amount, ledger_index)` | No other key, no other signer, no back door, exactly this much. |
| `propose_release`, `sign_release`, `submit_release` | A payment out, signed by two. |
| `verify_release(client, tx_hash, holdback, to, amount, signers, root, ref)` | Who released what, for which job. |
