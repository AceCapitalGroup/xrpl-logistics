# detention

How long the truck waited at the dock, and who pays. Module
`xrpl_logistics/detention.py`, example `examples/09_detention.py`. Testnet
only. The dollar in it is a test token, worth nothing.

## The trucking problem

A truck is often held at a dock past its free time. In a survey for 2023, the
median truckload carrier was paid for 43.5% of those delays
([ATRI survey](https://truckingresearch.org/wp-content/uploads/2024/09/ATRI-Costs-and-Consequences-of-Truck-Driver-Detention-09-2024.pdf)).
The facility usually keeps the only gate log, so the carrier argues from a
phone and a GPS trace. The dock has its own trouble: a detention bill arrives
weeks later, and it has to find out what happened that day. And a truck that
never comes leaves a crew and a door idle. Late fees and detention exist, but
each side often has only its own record of who was late.

## How it works

**The terms.** They go in the load record as one field: times, free time,
hourly rate, cap, and the four accounts (shipper, carrier, dock, driver).
`shipper` here means whoever owes the detention. On a brokered load that is
usually the broker, and what the shipper owes the broker is a second record
with its own terms. So
whoever signs the record's root signs the terms. Every check reads the terms
out of the record (`Appointment`). Nobody can bill a signed record at another
rate. The clock below is signed by driver and dock only. The shipper's own
signature on the terms is on its Check and on the deposit `Batch`: both carry
the root.

**The clock**

1. The truck arrives. Driver and dock co-sign (`Batch` of two `AccountSet`
   stamps, kind `arrive`, ref = the appointment).
2. The truck leaves. The same again, kind `depart`.
3. `verify_wait` checks both co-signs and does the sum from the two ledger
   close times. No clock of either party counts.

| Rule in the sum | Why |
|---|---|
| The clock starts at the arrival or the appointment, whichever is later | An early truck is not the dock's fault |
| After `arrive_by`, nothing is owed | Common in contracts. Yours may differ |
| Billed by the second, rounded down to the cent, up to the cap | One clear rule. Many contracts bill in larger steps |
| The first `arrive` and the first `depart` count | A truck signed out twice cannot bill to the second time. The driver's whole history is read to make sure |

**When the dock will not sign.** The driver stamps alone (`AccountSet`, kind
`arrive-alone` or `depart-alone`). `verify_claim` does the same sum and calls
the result a one-sided claim. `verify_wait` and `verify_payment` refuse it.

**Capped pay**

1. Whoever owes the detention, often the broker, writes the carrier a Check on
   the ledger for the cap (`CheckCreate`). It is a promise, not locked money.
2. The carrier looks at it before the truck moves (`verify_check`).
3. After the departure the carrier cashes what is due (`CheckCash`).
4. `verify_payment` says whether it took the right amount, once.

The cash cannot be in the departure `Batch`. The amount depends on that
Batch's close time, which nobody knows until it is on the ledger.

A Check locks nothing. For that, see the next section.

### Locked pay: the cap in a fund

The cap goes into an account of its own, the fund. It needs two of three
signatures: payer, carrier, arbiter. It has no other key. So the payer cannot
take the money back alone, and the amount can still be decided after the wait.
The account is the holdback from [paydelivery](paydelivery.md).

The record names the fund, the arbiter and a refund deadline (`Fund`). Whoever
signs the record's root signs those too.

| Step | Who | What happens | Function |
|---|---|---|---|
| 1 | payer | Makes a fresh account into the fund: trust line, list of three signers, own key off | `open_fund` |
| 2 | payer | Puts the whole cap in, in one payment. Its memo names the record and the appointment | `lock_cap` |
| 3 | carrier | Looks at the fund before the truck waits | `verify_fund` |
| 4 | driver, dock | Co-sign the arrival and the departure, as above | `verify_wait` |
| 5 | anyone | Proposes the carrier's payment | `paydelivery.propose_release` |
| 6 | two of the three | Each checks it, then signs. One of them submits it | `check_fund_payment`, then `paydelivery.sign_release`, `submit_release` |
| 7 | two of the three | The same for the rest, back to the payer | `check_fund_refund` |
| 8 | anyone, later | Checks where all of it went | `verify_fund_settled` |

What each check refuses:

| Check | Refuses |
|---|---|
| `verify_fund` | Another key or another signer. Less than the cap, or another token. A cap not paid in by the payer for this appointment. A fund that sent money before. A payment by one of the three for another appointment. A deadline that has passed |
| `check_fund_payment` | No co-signed wait, or nothing due. Any amount but `amount_due`, so never more than the cap. Any receiver but the carrier. Another memo, or any extra field. Money that left the fund before. A number that is not the fund's next one. A release that could be used much later |
| `check_fund_refund` | Any receiver but the payer. Any amount but all that is left. A co-signed wait that was not paid, or not paid exactly. No co-signed wait and the deadline not passed. A second refund. A fund the payer also used for another appointment |
| `verify_fund_settled` | Money that went to anybody else. A carrier paid twice, too early, or not what the signed times come to. A rest that did not go back. A refund before the deadline with no co-signed wait |

`check_fund_refund` looks for the co-signs itself, in the driver's history. So
a payer that asks for a refund cannot keep quiet about a signed wait.

**A release proposed twice.** Every release carries the fund's next sequence
number, and the ledger uses each number once. Of two releases signed at the
same time only one can land. Once it has, both checks see that money has left.

**What two signers can do.** The ledger counts signatures. It does not know the
wait, the cap or the deadline. Any two of the three who agree can send the money
anywhere. None of the three agreements below was run on testnet:

| Who agrees | What they can do | What stops them |
|---|---|---|
| Carrier and arbiter | Pay the carrier the whole fund, or split it | Nothing. `verify_fund_settled` shows it afterwards |
| Payer and arbiter | Send it all back while the truck waits | Nothing. The same check shows it |
| Payer and carrier | Settle on any amount | Nothing needs to. It is their money |
| The arbiter alone | Nothing | The ledger |

The checks protect an honest signer from signing something wrong. They do not
stop a dishonest one, and they do not get money back. No check here passes a
release to the arbiter.

### Deposits from both sides

An escrow knows a time and a code. It cannot tell who was late. If nobody
acts, the money goes back to whoever locked it. So the trick is to choose who
locks it.

The obvious design fails. If the carrier locks its deposit for the shipper
until the deadline, nothing can stop the shipper from taking it when the truck
did come. So each deposit is locked by the side that should end up with it if
nothing happens:

| Lock | Locked by | Opens for | On whose code | Until | Holds |
|---|---|---|---|---|---|
| Arrive lock | shipper | carrier | the dock's, handed over at arrival | `arrive_by` | both deposits |
| Depart lock | carrier | shipper | the driver's, handed over once loaded | `load_by` | the shipper's deposit |

A carrier that never comes gets its depart lock back by default, and with it the
shipper's deposit. That is why the arrive lock holds the shipper's deposit on
top. The two cancel out, and the carrier is down by exactly its own deposit.

**The price of this is the carrier's cash.** It pays over 150 and locks 250, so
it needs 400 to put down a deposit of 150. The shipper needs only its own 250.

1. Dock and driver each make a code and give out its condition. Both
   conditions go in the record.
2. One all-or-nothing `Batch`, signed by both companies: the carrier pays its
   deposit to the shipper (`Payment`), and each side makes its lock
   (`EscrowCreate`, twice). The carrier runs `check_deposit_batch` before it
   approves. Neither side goes first.
3. At arrival the dock hands over its code. The driver can try it with no
   network (`paydelivery.code_opens`), then signs in. The carrier opens the
   arrive lock at once (`EscrowFinish`).
4. Once loaded, the driver hands over the driver's code, and the shipper opens the
   depart lock.
5. A lock nobody opened goes back after its time (`EscrowCancel`, by anyone).
6. `verify_settlement` says how both ended and who is up or down.

### What the ledger enforces, and what it does not

With deposits of 150 (carrier) and 250 (shipper), as in the example:

| What really happened | What the ledger does | Right? | Who has to be honest |
|---|---|---|---|
| On time, loaded in time, both codes handed over | Both deposits go back | Yes | The dock and the driver, once each |
| The truck never came, or came late | Carrier −150, shipper +150 | **Yes, enforced** | The shipper's own dock keeps its code to itself |
| Signed in on time, not loaded by `load_by` | Carrier +250, shipper −250 | **Yes, enforced** once the arrive lock is open | Nobody |
| On time, but the dock keeps its code | Carrier −150, shipper +150 | **No** | The dock |
| Loaded in time, but the driver keeps the code | Carrier +250, shipper −250 | **No** | The driver |
| Signed in, then drove off without waiting | Carrier +250, shipper −250 | **No** | The driver |
| The dock gives its code to a truck that is not there | Carrier +250, shipper −250 | **No** | The dock |
| The driver hands over his code while the arrive lock is closed | Carrier −400, shipper +400 | **No** | The driver's own mistake. Open the arrive lock first |

The first four rows were run on testnet. The next three were not run by
themselves: to the ledger they are the same transactions as row three. The
last one was tested offline only.

**So this is not a referee.** The ledger enforces deadlines and amounts. It
does not know if a truck is at the gate. Whoever holds a code can keep it, and
gains by doing so. Appointment six in the example shows it: the truck is on
time, the dock will not sign, and the shipper keeps the carrier's deposit. To
the ledger that is the same as a no-show.

Two ways to do better, neither built here for the deposits:

- **A neutral person with a copy of both codes.** Such a person can only send
  each lock where it would go if all went well, and can never take the money.
  But the code dies at the deadline. So set the deadlines later than the real
  cut-off, to leave time for a decision.
- **An account that needs two of three signatures.** The locked fund above is
  one, for detention pay. The same could hold deposits. It handles any outcome.
  You then have to trust the arbiter not to side with one party.

### Refusals

| Tried on testnet | Result |
|---|---|
| The carrier cashes a cent more than the cap | `tecPATH_PARTIAL` |
| The carrier cashes a cancelled Check | `tecNO_ENTRY` |
| The shipper claims a no-show before the deadline | `tecNO_PERMISSION` |
| The carrier claims a delay before the deadline | `tecNO_PERMISSION` |
| The dock's code, used after the deadline | `tecNO_PERMISSION` |
| **The carrier cashes 39 when nothing was due, under the cap of 40** | **`tesSUCCESS`. The ledger pays it.** `verify_payment` refuses it afterwards |
| The arbiter signs a payment to itself alone | `tefBAD_QUORUM` (turned away, never on the ledger) |
| The whole cap for the carrier when less is due, a release to the arbiter, a refund before the carrier is paid, a second payment, a refund before the deadline, a fund offered for another appointment | Refused by the checks in this module |
| Terms changed after signing, a wrong ref, a wrong dock, a departure before the arrival, a second sign-out, a one-sided claim offered as agreed, a payment hidden in the deposit Batch | Refused by the checks in this module |

## What the ledger proves and what it does not

It proves:

- driver and dock both signed, on the same terms, at these two times;
- the driver's own stamp existed no later than its ledger;
- both deposits were locked, and where each one went;
- what the carrier cashed, and that it was not more than the cap;
- that the cap was in the fund, that one party alone could not move it, and
  where all of it went.

It does not prove:

- **when the truck reached the gate.** It proves when the dock signed. A dock
  that takes 40 minutes to sign gets 40 free minutes, and one that signs only
  after `arrive_by` owes nothing. A driver should stamp alone at the gate
  first, and co-sign when the dock is ready. The gap then shows;
- **that the shipper agreed.** `verify_wait` rests on the driver and the dock
  alone, and the dock may be a third party. Anyone can write a record that
  names a shipper. Take the root from the shipper's Check, the deposit `Batch`,
  or a co-sign of the record by the shipper. `verify_payment` checks the Check;
- **that a lone driver was there.** A phone can send that stamp from anywhere;
- **who was at fault**, or that the truck was ready to load;
- who is behind an account. A driver and a clerk who collude can sign any wait.

**Where the ledger adds little or nothing**

| Step | What it adds over a plain database |
|---|---|
| The sum | Nothing. That is arithmetic |
| One co-signed time | Two signatures and any trusted timestamp service would do nearly the same. The gain is that neither company runs the clock |
| "The first departure counts" | Something real: the numbered history of the driver's account shows that no earlier one was left out |
| The driver's lone stamp | Nothing over any trusted timestamp. It cannot be dated back, and that is all |
| The Check | A cap that holds. Otherwise it is a promise, like a standing approval |
| The locked fund | No company holds the money, and the payer cannot pull it. A trusted company holding the money would do the same |
| The deposits | The most: no company has to hold the money, and the deadlines need nobody's consent |

None of it makes a dock sign. That takes a contract clause.

## Measured cost

From `results/09_detention.json`, testnet, 2026-12-26 (UTC). Base fee 10 drops.
1,000,000 drops are 1 XRP.

| Transaction | Fee in drops | Paid by |
|---|---|---|
| Arrival or departure, co-signed (`Batch`) | 50 | driver |
| Driver's own stamp (`AccountSet`) | 10 | driver |
| Both deposits (`Batch` of three) | 60 | shipper |
| Open a lock with its code (`EscrowFinish`) | 375 | whoever sends it |
| Send a lock back (`EscrowCancel`) | 10 | whoever sends it |
| Write a Check, cash a Check | 10 each | shipper, carrier |
| Make a fund (three transactions) | 30 | the fund's account |
| Lock the cap (`Payment`) | 10 | shipper |
| Release from the fund, two signatures (`Payment`) | 30 | the fund's account |

| One stop | Transactions | Fees |
|---|---|---|
| The clock alone | 2 | 100 drops |
| Clock and Check | 4 | 120 drops |
| Clock, Check and deposits, all kept | 7 | 930 drops |
| A no-show, deposits only | 3 | 80 drops |
| Clock and fund, with a payment and a refund | 8 | 200 drops |

A load has two stops, so double these. A failed attempt that reaches the
ledger costs its full fee.

| Reserve | Amount | Held until |
|---|---|---|
| Shipper: arrive lock and Check | 0.4 XRP | opened, cashed or cancelled |
| Carrier: depart lock | 0.2 XRP | opened or sent back |
| The fund: 1 XRP base, trust line, list of signers | 1.4 XRP | the account is closed, which is not built |

The deposits are tied up too. While both locks are closed, the shipper is down
by its own deposit and the carrier by both: 250 and 400 in the example. Once the
arrive lock is open, only the shipper's deposit is still tied up. With a fund,
the shipper's whole cap is tied up as well: 40 in the example, of which 11 was due.

## Limits and open questions

- **A Check is not a guarantee.** It locks no money. The shipper can cancel it
  at any moment, and the example does. `verify_check` says so, and shows what
  the shipper holds right now. An escrow does lock money, but it pays all or
  nothing, so it cannot pay an amount that is only known later. If you need the
  money locked, use the [fund](#locked-pay-the-cap-in-a-fund).
- **The fund rests on the arbiter.** You must trust it not to side with one
  party. Nothing here shows who it is. It could be a second account of the
  payer. The carrier should know the arbiter from somewhere else.
- **The fund does not make a dock sign.** Without a co-signed wait,
  `check_fund_payment` always refuses, and after the deadline `check_fund_refund`
  can pass. If the driver signed anything alone, its reason says so in capitals.
  An arbiter who believes the driver can still sign a payment, but no check here
  will pass it. `verify_fund_settled` will refuse it too.
- **The refund deadline is not on the ledger.** Nothing goes back by itself. If
  payer and carrier disagree and the arbiter is gone, the money stays there.
- **The cap is tied up** from `lock_cap` until the release. That is the whole
  cap for every open stop, also when nobody waits.
- **One fund for one appointment, once.** A used fund is refused. Its reserve
  stays in the account. Closing the account to get it back is not built.
- **A shared fund is only found by its memos.** A payment into it with no memo
  says nothing about what it is for.
- **A release must be signed within about a minute.** It expires after about
  twenty ledgers. Then propose it again.
- **The fund pays the release fees in XRP**, so it needs a little above its
  reserve. No check here looks at that.
- **A token whose issuer takes a transfer fee cannot be paid out of a fund** this
  way. No check here looks for that.
- **Anyone can put a harmless object in the fund's directory.** `verify_fund`
  refuses it then. The two checks before signing do not look at that.
- **Below the cap, the carrier can cash any amount at any time**, even before
  it arrives. The ledger does not know the wait. The shipper finds out
  afterwards. So keep the cap near what you would trust the carrier with.
- **A Check can be cashed once.** What is left of the cap is gone.
- **Write one Check for each appointment.** If there are two, `verify_payment`
  refuses the second payment, but the ledger pays it. Asked about the first
  payment, it still passes, and does not mention the second.
- **The clock is coarse.** Close times are good to about ten seconds.
- **The dock needs coverage and its own key at the gate.** Offline signatures
  are not taken here: their time on the ledger is when somebody stamped them,
  not when they were signed. The dock's key may belong to a third party that
  owes nothing and has no reason to sign.
- **A one-sided claim can be stretched.** The driver chooses when to stamp the
  departure. `verify_claim` refuses a stamp that comes after a co-sign of the
  same event, but does not look for a later co-sign. The dock has no stamp of
  its own here for "the truck left".
- **A departure co-signed by mistake cannot be undone.** If it was signed before
  the arrival, no wait can be verified for that appointment: the first one
  counts.
- **Take each condition from the one who made the code.** If the shipper's
  side names a condition nobody has, the carrier can never open the arrive
  lock. No check here can find that out.
- **Open a lock as soon as you have its code.** The arrive lock dies at
  `arrive_by`, the depart lock at `load_by`. A shipper that loads in time and
  opens its lock too late loses its deposit all the same.
- **A driver or carrier account that ever used Tickets fails** `verify_wait` or
  `verify_payment`. A driver's account that did also fails `check_fund_refund`
  and `verify_fund_settled`. The ledger can then not show that its history is whole.
  The same goes for a server that no longer has the full history.
- **A new driver means a new record.** The driver's account is in the terms.
- **A busy dock needs more than one account.** A co-sign uses each party's
  next sequence number, so one account can sign one thing at a time. Ten doors
  on one account would spoil each other's sign-offs. Use an account for each
  door or each clerk.
- **No reason is recorded.** The times do not say why the truck waited: wrong
  paperwork, freight not ready, or a driver who stayed on the lot.
- **Layover, truck ordered and not used, and lumper fees are not built.**
- **Notice clauses are not built.** Some contracts want the broker told before
  the free time ends. A co-signed time alone can still lose there.
- **Amounts are public.** The rate and the free time are hidden in the record.
  The deposits, their deadlines, the cap and what was cashed are not. Nor are
  the three signers of a fund.
- **The token's issuer still has power.** It can freeze a trust line. A token
  whose issuer does not allow locking cannot be used for the deposits.
- **The example compresses time.** Twenty seconds are free, and the rate is
  1,800 an hour, or 0.50 a second. The arithmetic is the same for two hours and
  75 an hour, and the offline tests use those. No live run has lasted hours.
- **No law has been checked.** Whether a forfeited deposit is a fair charge or
  a penalty, and who may hold one, are questions for a lawyer.

## How to run

```
python examples/09_detention.py       # testnet, about twelve minutes
python -m unittest discover -s tests  # offline
```

A short version, with the names from [CORE.md](../CORE.md):

```python
from xrpl_logistics import detention as det, handoff
from xrpl_logistics.net import ledger_time, new_secret

now = ledger_time(client)
dock_code, driver_code = new_secret(), new_secret()         # each on its maker's device
terms = det.Terms(shipper.address, carrier.address, dock.address, driver.address,
                  issuer.address, "USD", appointment=now, arrive_by=now + 1800,
                  free_seconds=7200, hourly_rate="75.00", cap="300.00")
deposits = det.Deposits("150.00", "250.00", load_by=now + 4 * 3600,
                        arrive_condition=dock_code.condition,
                        depart_condition=driver_code.condition)
packet = det.make_packet(terms, deposits, {"load": "LOAD-TEST-0001"})
made = det.Appointment(packet.root(), ref,
                       packet.disclose([det.TERMS_FIELD, det.DEPOSITS_FIELD]))

check = det.write_check(client, shipper, made, now + 86400)
seen = det.verify_check(client, check["hash"], made, open_until=now + 4 * 3600)  # the carrier

arrived = handoff.cosign_batch(client, [driver, dock], made.root, det.ARRIVE, made.ref)
departed = handoff.cosign_batch(client, [driver, dock], made.root, det.DEPART, made.ref)
wait = det.verify_wait(client, made, arrived["hash"], departed["hash"])
if wait and wait.details["amount"] != "0.00":
    det.cash_check(client, carrier, made, seen.details["check_id"], wait.details["amount"])
```

With the cap locked in a fund instead of the Check. In real life each signer runs
the check and signs on its own device:

```python
from xrpl_logistics import paydelivery as pay
from xrpl_logistics.tokens import amount

fund = det.Fund(fund_account.address, arbiter.address, refund_after=now + 86400)
packet = det.make_packet(terms, None, {"load": "LOAD-TEST-0001"}, fund)
made = det.Appointment(packet.root(), ref, packet.disclose([det.TERMS_FIELD, det.FUND_FIELD]))
det.open_fund(client, fund_account, made)
det.lock_cap(client, shipper, made)
det.verify_fund(client, made)                               # the carrier, before the truck waits

# after the co-signs, with something due
due = amount(issuer.address, "USD", wait.details["amount"])
payment = pay.propose_release(client, fund.account, carrier.address, due, made.root, made.ref)
if det.check_fund_payment(client, payment, made, arrived["hash"], departed["hash"]):
    pay.submit_release(client, payment, [pay.sign_release(who, payment)
                                         for who in (carrier, arbiter)])
```

| Function | What it does |
|---|---|
| `Terms(...)`, `Deposits(...)` | What was agreed. Money is a string such as `"75.00"`. Times are Ripple seconds. |
| `Fund(account, arbiter, refund_after)` | Where the cap is locked. `refund_after` must leave time for the longest wait the cap pays for. |
| `make_packet(terms, deposits=None, load=None, fund=None)` | The record that holds them. |
| `Appointment(root, ref, disclosure)` | The terms, read out of the record. `ValueError` if they do not match the root. |
| `amount_due(terms, arrived, departed)` | The sum. No network needed. |
| `verify_wait(client, made, arrive_hash, depart_hash)` | The agreed wait, and `details["amount"]`. |
| `stamp_alone(client, driver, made, event)` | The driver's own stamp. |
| `verify_claim(client, made, arrive_hash, depart_hash)` | A one-sided claim. `details["signed_by_the_driver_alone"]` names what the dock did not sign. |
| `build_deposit_batch`, `check_deposit_batch`, `submit_deposits` | The shipper builds. The carrier checks, then approves with `net.sign_batch_v1_1`. The shipper submits. |
| `verify_deposits(client, tx_hash, made)` | Both locks were made as agreed. `details["locks"]` has what `tokens.finish_token_escrow` and `tokens.cancel_token_escrow` need. |
| `verify_settlement(client, deposit_hash, made, arrive_end, depart_end)` | How both locks ended, and who is up or down. Not who was at fault. |
| `write_check`, `verify_check`, `cash_check` | The capped pay. `cash_check` refuses an amount above the cap before it sends anything. |
| `verify_payment(client, cash_hash, check_hash, made, arrive_hash, depart_hash)` | Exactly what was due, not before the departure, and no earlier payment for it. |
| `open_fund(client, account, made)` | Turns a fresh account into the fund. Three transactions. |
| `lock_cap(client, shipper, made)` | The payer puts the cap in. `ValueError`, and nothing sent, if the fund is not sound, was used, or was paid into before. |
| `verify_fund(client, made)` | The carrier's look before the truck waits. |
| `check_fund_payment(client, payment, made, arrive_hash, depart_hash)` | Before signing: exactly what is due, to the carrier, and nothing else. |
| `check_fund_refund(client, payment, made)` | Before signing: all that is left, to the payer, and it is time. `details["driver_signed"]` names what the driver signed. |
| `verify_fund_settled(client, made)` | Later: the carrier got what the signed times come to, and the rest went back. |
