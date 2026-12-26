# payee

The payee-change lock: new pay-to details need two keys and a wait. Module
`xrpl_logistics/payee.py`, example `examples/14_payee_lock.py`. Testnet
only. Every name and number in the example is fake, and no real bank
details are used anywhere.

## The trucking problem

A thief gets into a carrier's mailbox and sends its customers "our new bank
details". The email comes from the right address, in the right thread. A
payer updates its records and the next payment goes to the thief. The
carrier finds out when it asks where its money is.

The payer can call a number it already has, or ask for a bank letter. Busy
offices skip that, and letters are forged. The lock is another place to look. One
payer can use it with one carrier: nobody else has to join.

## How it works

The carrier sets up one account for this and then cannot use it alone.

1. **Payee.** The account issues a credential to itself (`CredentialCreate`,
   type `payee.current.v1`). Its URI holds the root of the pay-to details, a
   `record.Packet`. The details stay private. The payer gets them from the
   carrier, with their salts, and works out the same root.
2. **Keys.** `SignerListSet`: three keys, any two needed. One should sit
   outside the company: a factor, an insurer, a bank.
3. **Master key off.** `AccountSet`. From here two keys sign everything.

The payer runs `check_payee` before it pays, and before it changes the
details it has on file. On a refusal it holds the payment and calls the
carrier on a number it already had.

**To change the details**

4. Two keys announce them: a second credential, type `payee.next.v1`. The
   wait starts when it lands. Only one change can be out at a time.
5. Any one key holder can object: a payment of one drop to the lock, from
   the key's own account, with the announced root in its memo. The wait
   starts again.
6. After the wait, two keys swap: one all-or-nothing `Batch` that deletes
   the old payee credential, makes the new one, and deletes the announcement.

**No wait.** If all three keys sign the announcement and nobody objects,
there is nobody left to ask. The swap may follow at once. This holds only
for the three keys the lock was opened with. Keys that were replaced always
wait.

**Lost phone.** Two keys replace the list of three (`propose_keys`). A new
list can announce nothing that counts for one full wait.

Each key holder runs `check_proposal` before signing. It passes only if the
transaction does the one thing that was named, to the details that were
named, and nothing else, and has an end so a signature cannot be kept. For
a swap it also reads the lock, and refuses if the wait is not over.

## What the ledger enforces, and what the check enforces

| Rule | Who enforces it |
|---|---|
| One key alone can do nothing | The ledger (`tefBAD_QUORUM`) |
| The account's own key is dead | The ledger (`tefMASTER_DISABLED`) |
| One payee credential, one announcement at a time | The ledger |
| The swap is all or nothing | The ledger |
| The wait | `check_payee` only |
| An objection starts the wait again | `check_payee` only |
| New keys wait before they announce | `check_payee` only |
| Details must be announced before they come into force | `check_payee` only |

Two keys can swap at any moment, and the ledger takes it. So the wait is
the payer's rule, in seconds, given to `check_payee`. The check reads the
account's whole history, with proof that nothing the account sent is
missing, plays it back, and refuses details that came into force too early.
Details that were swapped in too early stay refused. They have to be
announced and waited for again.

These end the lock for good, and `check_payee` refuses from then on: the
master key switched back on, a regular key, a delegated permission, any
change to the account's settings, a key list that is not three with two
needed, or any step of the lock that two keys did not sign. The settings
rule is there because an objection is a payment: an account set to keep
payments out would silence the third key. The carrier opens a new lock on
a new account and tells its payers in person.

## What the ledger proves and what it does not

It proves:

- which details root was in force at any moment, and since when,
- when a change was announced, which keys signed it, and who objected,
- every change of the keys, and when.

It does not prove:

- whose bank account the details name. The root hides them, and an address
  is a key, not a company,
- that the key holders are who the carrier says they are,
- that a payer checked. The wait exists only in the payer's check.

**Does it need a ledger?** Partly. Two signatures on a change need none. The
ledger adds a clock that neither the carrier nor a thief controls, and one
place where a payer, a key holder and an outsider all read the same history.

A payer's check, in full:

```python
from xrpl_logistics import payee
from xrpl_logistics.net import connect

client = connect("testnet")
details = payee.make_details({"pay_to": "Example Carrier LLC", "bank": "Example Bank"})
# In real use the payer rebuilds the packet from what the carrier sent,
# salts included, so the roots match. WAIT is the payer's own rule.
verdict = payee.check_payee(client, LOCK_ADDRESS, details.root(), wait=3 * 24 * 3600)
if not verdict:
    print("hold the payment:", verdict.reason)
```

## The run

From `results/14_payee_lock.json`, testnet, 2026-12-26 (UTC). The wait was
45 seconds, to keep the run short. 14 transactions, 490 drops in fees, 10
checks verified and 11 refused as they should be.

| Step | What happened |
|---|---|
| Stolen mailbox | The emailed details were refused. Nothing on the ledger had changed |
| One stolen key | `tefBAD_QUORUM`. The old master key: `tefMASTER_DISABLED` |
| A real change | Refused during the wait, with the time it may come into force. Passed after the swap. The old details were refused from then on |
| All three keys | Announced and swapped 18 seconds apart, and passed |
| Two stolen keys | The factor objected. The thief swapped at once, and the ledger took it. The check refused the thief's details. It refused the true details too: they were gone from the ledger, so the payer holds the payment |
| Two keys and patience | The thief replaced the factor's key, waited, announced, waited, swapped. **The check passed.** It took 120 seconds, 2.7 times the wait |

## Holes found while testing, and the fixes

Before this page was written the module was attacked on purpose, by a second
pass that had not written it. It proved nine holes, four of them on testnet.
All are closed, and each has a test.

| Hole | Fix |
|---|---|
| Two keys set the account to refuse payments. The third key's objection bounced, and the thief got through in one wait with a clean record | Any change to the account's settings after opening ends the lock |
| Two keys replaced the third with their own, then signed as "all three" and skipped the second wait | Only the opening three keys can skip the wait |
| An announcement with an end date vanished from the ledger and still counted | It never counts |
| The key list was set to one needed, and single signatures counted as two | That ends the lock |
| `check_proposal` passed a swap that was too early | It reads the lock and refuses |
| Smaller: key order, an old regular key, the third signature | Fixed, or said in the verdict |

## Measured cost

| What | Transactions | Fees |
|---|---|---|
| Open the lock | 3 | 30 drops |
| One change (announce and swap, two keys) | 2 | 100 drops |
| An objection | 1 | 10 drops, plus the one drop sent |

The lock account keeps a signer list and one credential, and a second
credential while a change is out. Each locks one owner reserve. Keys that
only sign need no account on the ledger. A key that objects needs one, with
a few XRP.

## Limits and open questions

- **A factor can use it for itself.** A factor can open a lock for its own
  remit-to details and print the address on every notice. One lock serves
  all its clients, and a forged notice in the factor's name then fails the
  check. For a factored carrier, the payee details can name the factor, and
  the factor can hold the outside key.
- **The outside key can object, not block.** The carrier's own two keys can
  replace the third key, wait, and change the details. A factor holding the
  third key sees that happen and cannot stop it.
- **It protects only payers who check.** A clerk who types in details from
  an email is not protected. The payer's software must hold the payment on
  a refusal, not just warn.
- **Two stolen keys and patience get through.** The thief replaces the
  third key, waits, announces, waits and swaps. That takes a little over
  twice the wait, and anyone reading the lock sees the keys change. A wait
  of days, an outside key holder who watches, and a payer who looks at
  `keys_since` are the defence. None of it is automatic.
- **The wait is the gap between announcement and swap, not age.** Details
  swapped in after three days fail a payer whose wait is five, for good.
  A carrier has to tell its payers how long it waits.
- **Many small payments to the lock would slow the check.** It reads the
  whole history. Not measured.
- **Two stolen keys can wreck the lock at once.** They can swap in details
  early, or delete the payee credential. No payer who checks will pay the
  thief, but none will pay the carrier either until it is sorted out.
- **One stolen key can stall.** It can object to every real change. The
  other two then replace it, and wait.
- **The first address is the weak point.** A thief can open a lock of its
  own and email that. The payer must get the lock's address from somewhere
  a thief could not have written it: the carrier packet, a contract, or a
  call to a number the payer already had. The number on FMCSA's record is not
  enough by itself. An FBI notice of April 30, 2026 (ic3.gov, PSA260430) says
  thieves change the contact details there.
- **An address is a key, not a company.** The lock says the details were
  not changed without two keys and a wait. It does not say whose bank
  account it is. The outside key holder is the one who would know.
- **The check trusts its server.** It proves that nothing the account
  *sent* is missing. An objection is sent by someone else, so a server
  that hides one is not caught. Use a server you run or trust.
- **The root shows that details changed, and when.** Not what they are.
  How often a carrier changes its bank is public.
- **An account that ever used Tickets fails the check**, because its
  history cannot be shown to be whole. Use an account made for the lock.
- **The dollar size of this fraud in trucking is unknown.** We found no
  sound total.
- Nothing here has been checked against any law or regulation, and no
  payer, factor or bank has been asked whether they would use it.

## Functions

Every public function not named above. A name ending in `=` has a default.

| Function | What it does |
|---|---|
| `payee_uri(root)` | The URI of a payee credential, as the hex the ledger stores. |
| `uri_root(uri)` | The root in a credential's URI, or None if the URI is not in this module's form. |
| `open_lock(client, account, keys, details_root)` | Turn a fresh account into a lock: the payee credential, the signer list, then its own master key is switched off. |
| `propose_change(client, account, new_root, *, signers=, window=)` | Announce new pay-to details. |
| `propose_withdraw(client, account, *, signers=, window=)` | Take an announced change back. |
| `propose_swap(client, account, new_root, *, signers=, window=)` | Put announced details in force, in one all-or-nothing Batch: the old payee credential goes, the new one is made, the announcement goes. |
| `sign_part(key, tx)` | One key's signature on a proposal. |
| `submit(client, tx, signed)` | Put the signed copies of one proposal together and send it. |
| `object_to(client, key, account, next_root)` | One key holder objects to an announced change: a payment of one drop to the lock, from the key's own account, with the announced root in its memo. |
| `ripe_at(pending, keys_since, wait)` | The earliest ledger time at which an announced change may be swapped in. |
| `replay(history, account, wait)` | Play an account's history back and say how its lock got to where it is. |
| `read_lock(client, account, wait, ledger_index=)` | The lock as the ledger and the account's whole history show it: what replay() returns, plus `ledger_index`, `closed` and `state_problem`. |

## How to run

```
python examples/14_payee_lock.py            # testnet, about five minutes
python -m unittest tests.test_payee         # offline
```
