# Core reference

Everything public in five modules of `xrpl_logistics`: `record`, `stamp`,
`handoff`, `tokens` and `net`. The QR encoder is described in
[modules/roadside.md](modules/roadside.md), and each feature module has its
own page in [modules/](modules/). The exact formats
are at the end, so the checks can be rebuilt without this library. For the
reasons behind the design, see [DESIGN.md](DESIGN.md).

- [Conventions](#conventions)
- [`record`](#record): canonical JSON, digests, packets, disclosure
- [`stamp`](#stamp): put a root on the ledger and read it back
- [`handoff`](#handoff): co-sign with a Batch, or offline
- [`tokens`](#tokens): test tokens, trust lines, token escrows
- [`net`](#net): the guard, sending, Batch plumbing, test wallets
- [Formats, stated exactly](#formats-stated-exactly)
- [Notes for builders](#notes-for-builders)
- [Notes for module builders](#notes-for-module-builders)
- [Adding a feature module](#adding-a-feature-module)

## Conventions

- **Test networks only.** Every function that touches a ledger refuses a
  client that is not on testnet or devnet.
- **Verdicts.** Every `verify_` and `check_` function returns a `Verdict`
  with `ok`, `reason` and `details`. It is truthy only on a pass, so
  `if verify_stamp(...):` reads the way it behaves. Bad evidence is refused,
  not raised. These functions raise `ValueError` only when a value of your
  own, such as `expected_root`, is malformed. The two exceptions are
  `check_kind` and `check_ref` in `stamp`, which return the value or raise.
- **Hashes** are SHA-256, written as 64 lowercase hex characters. A
  function that takes a root accepts 32 bytes, or hex in either case.
- **Times** are Ripple seconds: seconds since 2000-01-01 00:00 UTC.
  `iso_time()` turns one into text.
- **Errors.** `SystemExit` from the network guard. `RuntimeError` when a
  transaction fails on the ledger. `LookupError` when the server does not
  have what was asked for. `ValueError` for input that breaks a rule.
- **Keys.** Wallets live in memory. Nothing here prints or stores a seed.

The snippets below share these names:

```python
from xrpl_logistics.net import connect, make_wallets

client = connect()                                  # testnet. "devnet" is the only other choice.
shipper, driver, receiver = make_wallets(client, 3)
ref = "job-4f1c9a2b7d3e"                            # a random public label
```

## `record`

Pure Python. No network, no ledger, nothing from xrpl-py.

| Function | What it does |
|---|---|
| `canonical(obj)` | The one byte string that stands for a record. [Rules](#canonical-json). Raises `ValueError` for floats and other values the rules leave out. |
| `digest(obj)` | SHA-256 of `canonical(obj)`, as hex. |
| `file_digest(path)` | SHA-256 of a file's bytes, read in pieces. |
| `hex32(value)` | 32 bytes, or 64 hex characters in either case, as lowercase hex. |
| `Packet(fields, salts=None)` | A record split into named fields under one Merkle root. Leave `salts` out to get fresh random ones. |
| `packet.fields` | Every field by name, as a copy, without the salts. Read only. |
| `packet.root()` | The Merkle root. The only part meant for the ledger. |
| `packet.disclose(names)` | The chosen fields, each with its salt and Merkle path. Safe to hand to an outsider. |
| `packet.to_private_dict()` | Every value and every salt, plus the root. The holder's own copy. |
| `Packet.from_private_dict(data)` | Rebuilds a packet. Refuses a copy that does not match its root. |
| `verify_disclosure(root, disclosure)` | Checks disclosed fields against a root. Needs nothing else. |
| `leaf_hash(name, value, salt)`, `node_hash(left, right)` | The two hashes a packet is built from. |
| `Verdict(ok, reason, details)` | The answer from every check in the project. |

```python
from xrpl_logistics.record import Packet, canonical, digest, file_digest, verify_disclosure

canonical({"b": 1, "a": "x"})           # b'{"a":"x","b":1}'
digest({"b": 1, "a": "x"})              # 'cdab067e9f3beb32d1252cfd63e492592fecbf591b0d08cadb24bb17f3864246'

packet = Packet({
    "load": "LOAD-TEST-0001",
    "rate": {"amount": "1850.00", "currency": "USD"},       # decimals are strings
    "truck_vin": "TESTVIN0000000000",
    "bol_sha256": file_digest("sample-bill-of-lading.pdf"),  # the file stays off the ledger
})
root = packet.root()

private = packet.to_private_dict()      # store this somewhere safe. Lose it and the root is useless.
packet = Packet.from_private_dict(private)

shown = packet.disclose(["rate"])       # hand this to whoever needs to see the rate
verdict = verify_disclosure(root, shown)
verdict.ok                              # True
verdict.details["fields"]               # {'rate': {'amount': '1850.00', 'currency': 'USD'}}
```

Take the root from the ledger when you check a disclosure, not from
whoever sent you the fields.

## `stamp`

A stamp is an `AccountSet` that sets nothing and carries one memo. The
close time of the ledger it lands in is the timestamp.

| Function | What it does |
|---|---|
| `stamp(client, wallet, root, kind, ref=None, bundle=None)` | Puts a root on the ledger. Returns the stamp as `as_stamp()` describes it. |
| `read_stamp(client, tx_hash)` | Reads whatever carries a stamp memo, and **checks nothing**: also a payment, a failed transaction, or a relayed set. Use `verify_stamp()` to learn what an account said. `LookupError` if the server does not have it, `ValueError` if it is not a stamp. |
| `verify_stamp(client, tx_hash, expected_root, expected_account=None, *, expected_kind=None, expected_ref=None, allow_bundle=False, any_type=False)` | Passes if the account itself stamped that root, in a validated, successful transaction. [What it refuses](#what-verify_stamp-refuses). |
| `plain_problem(tx_json)` | Why a transaction is not an `AccountSet` that changes nothing, or `None`. For checks of your own. |
| `build_memo(root, kind, ref=None, bundle=None)` | The one memo a stamp carries. [Format](#memo-format). |
| `parse_memo(tx_json)` | Reads that memo off a transaction. `ValueError` unless there is exactly one and it is well formed. |
| `as_stamp(result)` | Describes any transaction result as a stamp. |
| `stamp_problem(found, expected_root)` | Why a stamp does not prove a root, or `None`. For checks of your own. It looks at neither the type of transaction nor `bundle`. |
| `check_kind(kind)`, `check_ref(ref)` | Return the value if it is allowed, else raise `ValueError`. |

A stamp, as `stamp()`, `read_stamp()` and `as_stamp()` return it:

| Key | Meaning |
|---|---|
| `hash` | The transaction hash. |
| `account` | The account the transaction is from. |
| `type`, `result`, `validated` | `AccountSet`, `tesSUCCESS` and `True` for a good stamp. |
| `ledger_index` | The ledger it is in. |
| `close_time`, `close_time_iso` | That ledger's close time, in Ripple seconds and as text. |
| `fee_drops` | What it cost. |
| `memo` | `{"kind", "root"}`, plus `"ref"` and `"bundle"` when present. |
| `delegate` | The account that sent it in another's name, or `None`. A good stamp has `None`. |
| `parent_batch` | The hash of the Batch it was part of, or `None`. |

```python
from xrpl_logistics.stamp import read_stamp, stamp, verify_stamp

done = stamp(client, shipper, root, "load", ref)
done["hash"], done["ledger_index"], done["close_time_iso"]

found = read_stamp(client, done["hash"])
found["memo"]                           # {'kind': 'load', 'ref': 'job-4f1c9a2b7d3e', 'root': '...'}

verdict = verify_stamp(client, done["hash"], root, expected_account=shipper.address,
                       expected_kind="load", expected_ref=ref)
verdict.reason                          # 'stamped by r... at 2026-12-24T13:05:50Z'
```

### What `verify_stamp` refuses

A pass with `expected_account=X` means "X itself said this". So these are
refused:

| Shape | Let through by |
|---|---|
| Sent by a delegate, not validated, or failed | nothing |
| No `xrpl-logistics` memo, or more than one | nothing |
| Another type of transaction, such as a payment, a mint or an escrow | `any_type=True` |
| An `AccountSet` that changes a setting, by a field or a flag | `any_type=True` |
| A stamp with a `bundle`: the account only relayed other people's offline signatures | `allow_bundle=True`, but use `verify_detached_bundle()` |

With `any_type=True`, check `details["type"]` and what the transaction does.
Memos in other formats are ignored. So are tickets, a source tag and signer
lists, which change nothing.

## `handoff`

Two or more parties sign the same root at one moment. There are two ways.
[DESIGN.md](DESIGN.md#two-ways-to-co-sign) says when to use which.

**Say which kind and ref you expect.** Every `verify_` function here and in
`stamp` takes `expected_kind` and `expected_ref`, by keyword. One that is
given must match, or the check refuses. One left out, or `None`, is not
checked. If one root is used for a tender and a pickup, only the kind tells
the two co-signs apart.

**Name the accounts you expect.** An empty list is refused. Other accounts
may have signed as well. `details["accounts"]` (Batch) or
`details["parties"]` (detached) says who signed. Pass `exact_accounts=True`
to refuse anyone who was not named. Feature modules should always pass it.

### On the ledger: one Batch

| Function | What it does |
|---|---|
| `cosign_batch(client, wallets, root, kind, ref=None, *, window=20, max_fee=100000)` | The whole co-sign in one call, for when one process holds every wallet. The first wallet submits and pays. |
| `build_cosign_batch(client, addresses, root, kind, ref=None, *, window=20)` | Step 1. Builds the unsigned Batch: one stamp per address, all or nothing. The first address will submit. 2 to 8 addresses. It expires after `window` ledgers (`COSIGN_WINDOW`, about a minute), and so does every approval. |
| `check_cosign_batch(batch, root, kind, ref=None, *, client=None, max_window=40, allow_no_expiry=False)` | Step 2, for every other party, before approving. Passes only if the Batch holds plain stamps of this record and nothing else, inside or on the Batch itself. Every inner transaction must have a `LastLedgerSequence`. Pass a client, and an end that has passed or is more than `max_window` ledgers away (`MAX_WINDOW`) is refused too. With no client, nobody has looked at how far off it is. It does not know who the parties should be: look at `details["accounts"]`. `details["last_ledger"]` is the last ledger in which an approval can be used. |
| `outer_problem(tx)` | Why a Batch, as ledger JSON, has more on its outside than a plain co-sign needs, or `None`. For mixed Batches of your own. Also in `net`. |
| `net.sign_batch_v1_1(wallet, batch)` | Step 2, the approval itself. Returns the Batch with one more signer. |
| `submit_cosign_batch(client, batch, wallet, *, max_fee=100000)` | Step 3. The first party signs, submits, and confirms every inner stamp was applied. Raises `ValueError`, and signs nothing, if the Batch is not a plain co-sign of one record, or if its fee is above `max_fee` drops (`MAX_FEE_DROPS`). Raises `net.BatchNotApplied` if the Batch landed and recorded nothing. |
| `verify_cosign_batch(client, tx_hash, expected_root, expected_accounts, *, expected_kind=None, expected_ref=None, exact_accounts=False)` | Checks a co-sign later. [What it checks](#how-a-batch-co-sign-is-verified). With `exact_accounts=True`, signers who were not named are refused. |
| `is_plain_stamp(inner, memos)` | True if an inner transaction, as ledger JSON, is an `AccountSet` that sets nothing and carries exactly this `Memos` list. It may have a `LastLedgerSequence`. For mixed Batches of your own. |
| `TF_INNER_BATCH_TXN` | `0x40000000`, the flag on every inner transaction. Also in `net`. |

`cosign_batch()` and `submit_cosign_batch()` return the facts of the outer
transaction (`hash`, `account`, `ledger_index`, `close_time`,
`close_time_iso`, `fee_drops`, ...) plus `memo`, `accounts` (who co-signed)
and `inner` (the hash of each party's own stamp). Each inner hash also
passes `verify_stamp()` by itself.

```python
from xrpl.models.transactions import Batch
from xrpl_logistics import handoff
from xrpl_logistics.net import sign_batch_v1_1

# One process holds the wallets:
done = handoff.cosign_batch(client, [shipper, driver], root, "pickup", ref)

# Or each party on its own device:
batch = handoff.build_cosign_batch(client, [shipper.address, driver.address], root, "pickup", ref)
wire = batch.to_xrpl()                          # plain JSON, to send to the driver
theirs = Batch.from_xrpl(wire)                  # on the driver's device
if handoff.check_cosign_batch(theirs, root, "pickup", ref, client=client):
    theirs = sign_batch_v1_1(driver, theirs)
back = theirs.to_xrpl()                         # send it back the same way
if {k: v for k, v in back.items() if k != "BatchSigners"} != wire:      # on the shipper's device
    raise SystemExit("the Batch was changed: do not sign it")
done = handoff.submit_cosign_batch(client, Batch.from_xrpl(back), shipper)

verdict = handoff.verify_cosign_batch(client, done["hash"], root,
                                      [shipper.address, driver.address],
                                      expected_kind="pickup", expected_ref=ref,
                                      exact_accounts=True)
verdict.details["accounts"]                     # both addresses
verdict.details["close_time_iso"]               # the one moment they share
```

The first party signs last, and that signature covers the fee and every
inner transaction. So compare what came back with what was sent out.
`submit_cosign_batch()` refuses a hidden payment and a fee above the cap,
but it cannot know the right root.

The Batch must be approved and submitted within its window, about a minute
unless you set another, and no party may send another transaction in
between.

**The window binds the approvals too.** An approval covers the inner
transactions, but not the `LastLedgerSequence` of the Batch itself. So the
builder puts the same `LastLedgerSequence` on every inner transaction.
Without it the first party could keep an approval, change the end of the
Batch, and use it much later. `check_cosign_batch()` refuses a Batch
without it, unless you pass `allow_no_expiry=True`. If you build with a longer
`window`, tell the other parties, so they can pass a `max_window` that fits.

### Off the ledger: detached signatures

| Function | What it does |
|---|---|
| `sign_detached(wallet, root, kind, parties, expires, ref=None, *, network="testnet")` | One party's signature, made with no network. `network` is where the set will be stamped: `"testnet"` or `"devnet"`. Returns `{signer, public_key, signature, body}`. |
| `verify_detached(sig, client=None, ledger_index="validated", *, expected_kind=None, expected_ref=None)` | Checks one signature. See below for what each argument adds. |
| `check_detached_bundle(signatures, client=None, ledger_index="validated")` | Checks a whole set: every signature good, all over the same record, every named party signed once. |
| `bundle_digest(signatures)` | The hash of a set of signatures. [Format](#detached-signatures). |
| `stamp_detached_bundle(client, wallet, signatures)` | Stamps the root with the bundle digest. Any funded account can do it. The kind comes from the signatures: look at it first. Refuses a set that is incomplete, invalid or expired. |
| `verify_detached_bundle(client, tx_hash, signatures, expected_root, expected_accounts, *, expected_kind=None, expected_ref=None, exact_accounts=False)` | Checks an offline co-sign after it was stamped. With `exact_accounts=True`, signers who were not named are refused. `details["account"]` only relayed the set. |
| `detached_message(body)` | The exact bytes a party signs. |

What `verify_detached` checks:

| Call | Signature over the body | Whose key | Expiry |
|---|---|---|---|
| `verify_detached(sig)` | yes | master key only | not checked |
| `verify_detached(sig, client)` | yes | master key, if not disabled, or the regular key, as the ledger has them now | against the latest validated ledger |
| `verify_detached(sig, client, n)` | yes | the same, as ledger `n` had them | against the close time of ledger `n` |

With a client, a signature made for the other network is refused.
`details["network"]` is the network ID that was signed, or `None` for a
version 1 signature, which names none and passes on both.

With no client there is no clock to trust, and the reason says that the
expiry was not checked. Compare
`verdict.details["expires"]` with `ripple_now()` if the device's own clock
will do.

```python
from xrpl_logistics.net import ripple_now

parties = [driver.address, receiver.address]
expires = ripple_now() + 3600                   # stamp it within the hour, or it is void

sig_d = handoff.sign_detached(driver, root, "delivery", parties, expires, ref)      # offline
sig_r = handoff.sign_detached(receiver, root, "delivery", parties, expires, ref)    # offline
handoff.verify_detached(sig_d, expected_kind="delivery", expected_ref=ref)      # offline check

done = handoff.stamp_detached_bundle(client, driver, [sig_d, sig_r])    # once there is coverage

verdict = handoff.verify_detached_bundle(client, done["hash"], [sig_d, sig_r], root, parties,
                                         expected_kind="delivery", expected_ref=ref,
                                         exact_accounts=True)
verdict.details["parties"]                      # both addresses
verdict.details["close_time_iso"]               # when the set went on the ledger's clock
```

Keep the signatures. Only their hash is on the ledger.

## `tokens`

A stand-in dollar for feature modules. The issuer is any test wallet. The
token is worth nothing. `examples/01_tokens.py` runs all of this on testnet.
Nothing here cares whose dollar it is: `examples/15_rlusd.py` runs the same
locks with testnet RLUSD, which this library does not issue.

| Function | What it does |
|---|---|
| `issue_test_token(client, issuer, allow_locking=True, clawback=False)` | Gets the issuer ready: Default Ripple always, Allow Trust Line Locking and Allow Clawback when asked. Call it before any trust line exists. Returns a list of results, one for each setting. |
| `trust(client, holder, issuer_address, currency, limit="1000000")` | Opens a trust line. |
| `issuer_rules(client, issuer_address)` | What an issuer has switched on, read from the ledger: `locking`, without which a lock of its token is refused, and `clawback`, with which it can take the token back. Read it before you lock. |
| `currency_name(currency)` | A currency code as people write it. `"USD"` stays as it is. The 40-character form comes back as its text, such as `RLUSD`. |
| `pay_token(client, sender, destination, issuer_address, currency, value)` | Sends tokens. When the issuer sends, this creates them. |
| `balance(client, account, issuer_address, currency, ledger_index="validated")` | What an account holds, as a `Decimal`. Zero if it has no trust line. Tokens locked in an escrow are not counted. |
| `amount(issuer_address, currency, value)` | The xrpl-py `IssuedCurrencyAmount`, for transactions of your own. |
| `create_token_escrow(client, sender, destination, issuer_address, currency, value, cancel_after, condition=None, finish_after=None, memos=None)` | Locks tokens. Needs a `condition`, a `finish_after`, or both. Times are Ripple seconds. `memos` is a list of memos for the same transaction, such as one from `stamp.build_memo()`. |
| `finish_token_escrow(client, wallet, owner, sequence, condition=None, fulfillment=None)` | Releases them to the destination. With a condition, pass both optional values. |
| `cancel_token_escrow(client, wallet, owner, sequence)` | Returns them to the owner, once `cancel_after` has passed. |

`RLUSD` is the 40-character code for RLUSD, and `RLUSD_TESTNET_ISSUER` is
its issuer on testnet as read on 2026-12-26. A code longer than three
letters has to be written that way: plain `"RLUSD"` is refused. Check the
address against the issuer's own list before you use it.

`issuer`, `holder`, `sender` and `wallet` are wallets. `destination`,
`issuer_address`, `account` and `owner` are addresses. `sequence` is
`tx_json["Sequence"]` of the escrow's own transaction. The functions that
send return what `send()` returns, and raise `RuntimeError` as it does.

```python
from xrpl_logistics.net import ledger_time, new_secret
from xrpl_logistics.tokens import (balance, create_token_escrow, finish_token_escrow,
                                   issue_test_token, pay_token, trust)

issuer, = make_wallets(client, 1)
issue_test_token(client, issuer)
trust(client, shipper, issuer.address)
trust(client, driver, issuer.address)
pay_token(client, issuer, shipper.address, issuer.address, "USD", "1000")

secret = new_secret()
locked = create_token_escrow(client, shipper, driver.address, issuer.address, "USD", "250",
                             ledger_time(client) + 3600, condition=secret.condition)
opened = finish_token_escrow(client, driver, shipper.address, locked["tx_json"]["Sequence"],
                             secret.condition, secret.fulfillment)
balance(client, driver.address, issuer.address, "USD", opened["ledger_index"])      # Decimal('250')
```

Things to know:

- **Values** are strings, integers or `Decimal`. A float is a `ValueError`.
- **Pass `ledger_index` to `balance()`** after a transaction. A public
  server can be a ledger behind, and would show the old balance.
- **Locking is the issuer's choice.** Without Allow Trust Line Locking, an
  escrow of the token fails with `tecNO_PERMISSION`. The issuer cannot put
  its own token in an escrow either.
- **`cancel_after` is required.** The ledger refuses a token escrow without
  one.
- **Clawback comes first or not at all.** The ledger refuses the setting
  once a trust line exists. It cannot be turned off again.
- **A wrong fulfillment** fails with `tecCRYPTOCONDITION_ERROR`. The escrow
  stays as it was, and the attempt costs its fee.

## `net`

### The guard

| Function | What it does |
|---|---|
| `connect(network="testnet")` | A client for `"testnet"` or `"devnet"`. Refuses any other name, and refuses if the server reports another network ID. |
| `connect_own(url, network="testnet")` | A read-only client for a testnet or devnet server on this machine, such as `"http://localhost:5005"`. Refuses any other address before asking it anything, and refuses if the server reports another network ID. It cannot send. |
| `network_of(client)` | `"testnet"` or `"devnet"`. `SystemExit` for a client on anything else. Every ledger helper calls it. |
| `explorer_url(tx_hash, network="testnet")` | A link to the transaction on the public explorer. |

### Time

| Function | What it does |
|---|---|
| `ledger_time(client, ledger_index="validated")` | Close time of a validated ledger, in Ripple seconds. The latest unless told otherwise. |
| `validated_ledger(client, max_age=60)` | The latest validated ledger, as `(index, close_time)`. `LookupError` if its close time is more than `max_age` seconds from this machine's clock: a stuck server shows an old state. |
| `wait_until(client, ripple_time)` | Blocks until the ledger's clock has passed that time. |
| `ripple_now()` | This machine's clock in Ripple seconds. For offline use only. |
| `iso_time(ripple_time)` | Text such as `2026-12-24T11:00:00Z`. |

### Reading and writing

| Function | What it does |
|---|---|
| `send(client, tx, wallet=None)` | Submits, waits for validation, raises `RuntimeError` on anything but `tesSUCCESS`. Pass the wallet to sign here. Leave it out for a signed transaction. A `tef`, `tem` or `tel` answer fails at once. |
| `expect_refusal(client, tx, wallet=None)` | Submits once something the ledger should refuse. Returns a `Refusal`. `RuntimeError` if it was accepted. For a `ter` answer it waits until the transaction has expired and is in no ledger, about a minute. Give the transaction a close `LastLedgerSequence` to wait less. |
| `Refusal(code, message, result)` | `result` is the validated result for a `tec` code. It is `None` for `tef`, `tem`, `tel` and `ter`: those are in no ledger, so there is nothing to look up. |
| `account_history(client, account, first, last, *, newest_first=False, stop=None)` | Every validated transaction that touched an account in ledgers `first` to `last`, oldest first, all pages, failed ones included. `LookupError` if the server does not hold the whole range. `first=-1` means as far back as the server goes, and then nothing says what is missing. `stop` is a function of one entry: reading ends at the first one for which it returns True, and that one is the last in the list. |
| `LedgerOrderError` | Raised by `account_history()` when `first` comes after `last`. It is a `LookupError` and a `ValueError`, because a server one ledger behind can cause it. |
| `full_history(client, account, last)` | Every transaction the account ever sent, up to ledger `last`, oldest first, with proof that none is missing. `LookupError` if there is no proof. An account that ever used Tickets, or was deleted, never has one. |
| `ask(client, request)` | One read request. `LookupError` with the server's error code if it fails. |
| `ask_patiently(client, request, not_yet)` | `ask()` that asks again a few times while the server answers with the error code `not_yet`, or with data not yet validated. |
| `retry_connection(action)` | Runs `action()`, and again if the connection drops. `send()`, `ask()` and `fill_batch()` already use it. Wrap your own direct xrpl-py calls in it, if they are safe to repeat. |
| `fetch_tx(client, tx_hash)` | A transaction by hash. `LookupError` if the server does not have it, or if it is not 64 hex characters. |
| `receipt(result)` | The facts worth keeping: `hash`, `account`, `type`, `result`, `validated`, `ledger_index`, `close_time`, `close_time_iso`, `fee_drops`. |
| `sign_with_credentials(client, tx, wallet)` | Fills in and signs a transaction with `credential_ids`, which xrpl-py 4.5.0 cannot do. Pass the answer to `send()` or `expect_refusal()` without a wallet. |
| `tx_id(tx_json)` | The ID the ledger gives a transaction. Used to find the inner transactions of a Batch. |

```python
from xrpl.models.transactions import Payment
from xrpl_logistics.net import explorer_url, iso_time, ledger_time, receipt, send

result = send(client, Payment(account=shipper.address, destination=driver.address,
                              amount="1000000"), shipper)
receipt(result)["fee_drops"]            # 10 on testnet
explorer_url(result["hash"])            # 'https://testnet.xrpl.org/transactions/...'
iso_time(ledger_time(client))           # the ledger's clock, as text
```

The latest stamp of one kind, without reading the whole history:

```python
from xrpl_logistics.net import account_history, validated_ledger

def is_load_stamp(entry):
    memos = entry["tx_json"].get("Memos", [])
    return any(m["Memo"].get("MemoType") == b"xrpl-logistics/v1/load".hex().upper() for m in memos)

latest, _ = validated_ledger(client)
found = account_history(client, shipper.address, -1, latest,
                        newest_first=True, stop=is_load_stamp)
found[-1]["hash"]                       # the match, if is_load_stamp(found[-1]). Then verify it.
```

### Batch

| Function | What it does |
|---|---|
| `fill_batch(client, batch, approvals, *, window=None)` | Fills in the fee and sequence numbers of a Batch. `approvals` is how many accounts besides the Batch's own will approve it. With `window`, the Batch and every inner transaction expire that many ledgers from now, so the approvals expire too. |
| `sign_batch_v1_1(wallet, batch)` | Adds one account's approval to a multi-account Batch. Use this, not xrpl-py's own signer. [Why](#notes-for-builders). |
| `send_batch(client, batch, wallet)` | `send()` for an all-or-nothing Batch. Claims success only after every inner transaction was found on the ledger under this Batch. The inner results are under `"inner"`. |
| `batch_inner(client, outer)` | The inner transactions of a validated Batch, each checked. `LookupError` if any was not applied by this Batch. |
| `expiry_problem(client, batch, max_window)` | Why an approval of this Batch could be used too late, or `None`: an inner transaction with no `LastLedgerSequence`, an end that has passed, or one more than `max_window` ledgers away. Ask before `sign_batch_v1_1()`. With `None` for the client, only a missing end is found. |
| `outer_problem(tx)` | Why the Batch itself, as ledger JSON, carries a field a plain co-sign does not need, or `None`. |
| `read_batch(client, tx_hash, *, with_outer=False)` | The inner transactions of an all-or-nothing Batch, by its hash, checked the same way. With `with_outer=True`, a pair: the Batch's own result and that list. For mixed Batches. `LookupError` if it is not found or applied nothing. `ValueError` if it is not a validated, successful all-or-nothing Batch, was sent by a delegate, or carries a memo or any other field that `outer_problem()` refuses. |
| `TF_INNER_BATCH_TXN` | `0x40000000`, the flag on every inner transaction. |
| `BatchNotApplied` | Raised by `send_batch()` when a Batch landed as `tesSUCCESS` and did nothing. `error.result` is the outer result. |

### Test wallets

| Function | What it does |
|---|---|
| `make_wallets(client, n, xrp_each=20)` | `n` funded wallets from one faucet call. The faucet wallet pays the others. The first wallet in the list holds more than the rest. |

### Escrow conditions

| Function | What it does |
|---|---|
| `new_secret()` | A fresh `Secret(condition, fulfillment)` pair for a conditional escrow. |
| `fulfillment_from_ledger(client, finish_tx_hash)` | The fulfillment an `EscrowFinish` made public. |

```python
from xrpl.models.transactions import EscrowCreate, EscrowFinish
from xrpl_logistics.net import fulfillment_from_ledger, ledger_time, new_secret, send

secret = new_secret()
locked = send(client, EscrowCreate(
    account=shipper.address, destination=driver.address, amount="1000000",
    condition=secret.condition, cancel_after=ledger_time(client) + 3600), shipper)
opened = send(client, EscrowFinish(
    account=driver.address, owner=shipper.address,
    offer_sequence=locked["tx_json"]["Sequence"],
    condition=secret.condition, fulfillment=secret.fulfillment), driver)
fulfillment_from_ledger(client, opened["hash"]) == secret.fulfillment      # True
```

### Recording a run

| Function | What it does |
|---|---|
| `Run(network="testnet")` | A recorder for one example run. |
| `run.step(name, result)` | Records a validated transaction: name, hash, fee in drops, ledger index. Takes a `send()` result, a receipt or a stamp, and returns it. |
| `run.check(name, verdict, expect=True)` | Prints `verified` or `refused` with the reason, and records it. Stops the run if the verdict is not what `expect` says. |
| `run.refused(name, refusal, code)` | Records what `expect_refusal()` returned. Stops the run unless the code is exactly `code`. A `tec` refusal is recorded as a step too. |
| `run.table()` | Prints the steps as a table. |
| `run.save(name, extra=None)` | Writes `results/<name>.json`: steps with explorer links, checks, and `extra`. |
| `save_result(name, data)` | Writes `results/<name>.json`. Refuses data that holds a wallet, a seed, or a private key, known by its shape or its name. An Ed25519 public key has the same shape, so store it under a name such as `public_key`. |

```python
from xrpl.models.transactions import Payment
from xrpl_logistics.net import Run, expect_refusal

run = Run("testnet")
done = run.step("stamp packet root", stamp(client, shipper, root, "load", ref))
run.check("root stamped by the shipper",
          verify_stamp(client, done["hash"], root, shipper.address,
                       expected_kind="load", expected_ref=ref))
run.check("a wrong root", verify_stamp(client, done["hash"], "00" * 32), expect=False)
run.refused("a payment of nothing", expect_refusal(client, Payment(
    account=shipper.address, destination=driver.address, amount="0"), shipper), "temBAD_AMOUNT")
run.table()
run.save("10_my_feature", {"wallets": {"shipper": shipper.address}})
```

## Formats, stated exactly

### Canonical JSON

RFC 8785 (JSON Canonicalization Scheme), with floats left out.

1. Allowed values: object with string keys, array, string, integer, `true`,
   `false`, `null`. A float is an error. Write a decimal as a string, such
   as `"1850.00"`.
2. An integer must lie within ±(2^53 − 1). It is written in plain decimal.
3. Object keys are sorted by their UTF-16 code units. For ASCII keys that
   is plain byte order.
4. No whitespace. The separators are `,` and `:`.
5. Output is UTF-8. Inside strings only `"`, `\` and the control characters
   below U+0020 are escaped: `\"`, `\\`, `\b`, `\f`, `\n`, `\r`, `\t`, and
   `\u00xx` with lowercase hex for the others. Everything else, non-ASCII
   included, is written as it is.
6. Strings are used exactly as given. Nothing is trimmed or normalised.

```
canonical({"b": 1, "a": "x"})  =  {"a":"x","b":1}
SHA-256                        =  cdab067e9f3beb32d1252cfd63e492592fecbf591b0d08cadb24bb17f3864246
```

### Merkle rules

```
leaf = SHA-256( 0x00 || salt || canonical({"name": name, "value": value}) )
node = SHA-256( 0x01 || left || right )
```

1. `salt` is 16 random bytes, new for every field.
2. Leaves are ordered by field name, in the key order of canonical JSON.
3. Each level pairs its nodes from the left: (0,1), (2,3), and so on.
4. **Odd count:** when a level has an odd number of nodes, the last one
   moves up to the next level unchanged. It is never paired with a copy of
   itself.
5. The root is the single node left at the top. A packet with one field
   has that field's leaf as its root.
6. A field name is a non-empty string. A packet has no name twice.

### Worked example

Three fields, with fixed salts so the numbers can be reproduced:

| Field | Value | Salt (hex) | Leaf |
|---|---|---|---|
| `load` | `"LOAD-TEST-0001"` | `00` × 16 | `e8608ba6bfefaddef2915cdaf33c3b165aea1d48137ff1453689ce359223a129` |
| `rate` | `"1850.00"` | `11` × 16 | `3692470b34e376f171c1b5664fa932477d2de8a739a6bffee8d0c09c86965f66` |
| `vin` | `"TESTVIN0000000000"` | `22` × 16 | `5dcc86159918ec65dfca8d03aeb9c5e20fce06665202dc0ebc9f956465a78cba` |

The bytes hashed for the `load` leaf are `0x00`, then sixteen `0x00` bytes
of salt, then `{"name":"load","value":"LOAD-TEST-0001"}`.

```
level 0   leaf(load)   leaf(rate)   leaf(vin)
level 1   node(leaf(load), leaf(rate)) = 232ebe2217cecd15a012c88f6f894ddedf951f9c080d9ee790507d54e4d9170b
          leaf(vin) moves up unchanged
root      node(232ebe22..., leaf(vin)) = 4ff4f36b84f2677450bf26715c6cd19d4d31a89e2f55be7f198b05aa17084d86
```

### Disclosure format

`packet.disclose(["rate"])` for the packet above:

```json
{
  "fields": [
    {
      "name": "rate",
      "value": "1850.00",
      "salt": "11111111111111111111111111111111",
      "path": [
        {"side": "left",  "hash": "e8608ba6bfefaddef2915cdaf33c3b165aea1d48137ff1453689ce359223a129"},
        {"side": "right", "hash": "5dcc86159918ec65dfca8d03aeb9c5e20fce06665202dc0ebc9f956465a78cba"}
      ]
    }
  ]
}
```

To check a field: compute its leaf, then walk the path. At each step the
sibling `hash` sits on the named `side`: for `left` the next node is
`node(hash, current)`, for `right` it is `node(current, hash)`. The result
must equal the root. A level where the node moved up unchanged has no step.

### Memo format

A stamp carries one memo. All three parts are hex on the ledger.

| Part | Content |
|---|---|
| `MemoType` | The text `xrpl-logistics/v1/<kind>` |
| `MemoFormat` | The text `application/json` |
| `MemoData` | Canonical JSON, as above, of an object with the keys below and no others |

| Key | Required | Rule |
|---|---|---|
| `kind` | yes | 1 to 32 characters: `a-z`, `0-9` and `-`, not starting with `-`. Must match `MemoType`. |
| `root` | yes | 64 lowercase hex characters. |
| `ref` | no | 1 to 64 characters from `A-Z a-z 0-9 . _ : -`. Leave the key out when there is none. |
| `bundle` | no | 64 lowercase hex characters. Only on a stamp of detached signatures. |

A reader refuses `MemoData` that is not byte for byte the canonical form,
and a transaction with more than one memo of this type. Other memos on the
same transaction are ignored.

Example, for the root above with kind `pickup`:

```
MemoType    7872706C2D6C6F676973746963732F76312F7069636B7570
MemoFormat  6170706C69636174696F6E2F6A736F6E
MemoData    hex of  {"kind":"pickup","ref":"job-0a1b2c3d4e5f","root":"4ff4f36b84f2677450bf26715c6cd19d4d31a89e2f55be7f198b05aa17084d86"}
```

### Detached signatures

This is version 2. Version 1 had no `network` key and the tag
`XRPL-LOGISTICS-HANDOFF-v1`. It is still read, and no longer made.

**Body.** An object with exactly these keys:

| Key | Rule |
|---|---|
| `root` | 64 lowercase hex characters. |
| `kind` | As in a memo. |
| `ref` | As in a memo, or `null` when there is none. |
| `signer` | The address this signature speaks for. Must be one of `parties`. |
| `parties` | Every address that must sign, sorted in plain byte order, none twice. |
| `expires` | Integer, Ripple seconds. The set must be on the ledger by then. |
| `network` | Integer, the network ID: `1` for testnet, `2` for devnet. Absent in version 1. |

**Message.** The bytes that get signed:

```
"XRPL-LOGISTICS-HANDOFF-v2" || 0x00 || canonical(body)
```

A body with no `network` takes the version 1 tag. The tag is signed, so nobody
can turn a signature of one version into the other.

**Signature.** Made with the signer's XRPL key the way the ledger signs:
Ed25519 over the message itself, or ECDSA on secp256k1 over the first half
of its SHA-512. Written as uppercase hex. A verifier must refuse an Ed25519
signature whose S is not below the group order, and a secp256k1 signature
that is not strict DER with S in the low half.

**Signature object.** `{"signer", "public_key", "signature", "body"}`, with
`signer` equal to `body.signer` and `public_key` as uppercase hex (33
bytes, the first being `ED` for Ed25519).

**Bundle digest.** SHA-256 of the canonical JSON of the list of signature
objects, sorted by `signer`. This is the `bundle` in the stamp's memo.

**A set is complete** when every signature is good, every body is the same
apart from `signer`, and the signers are exactly the `parties`.

Why the tag makes replay impossible: the signed bytes of a transaction, a
multi-signature, a Batch approval and a channel claim start with three
letters and a zero byte (`STX\0`, `SMT\0`, `BCH\0`, `CLM\0`). The fourth
byte of this tag is `L`. So no signature made
here is a signature on any of those, and none of those can pass as a handoff.

### Test vectors

[tests/vectors.json](../tests/vectors.json) has fixed inputs and answers for
the canonical JSON, the leaves and roots, and both versions of the offline
message. The answers for the hashes and messages were worked out by separate
code, not by this library. Use it to check a version in another language.

### How a Batch co-sign is verified

`verify_cosign_batch` does this, in order. Any failure is a refusal. An
empty list of expected accounts is refused before anything is looked up.

1. Look up the outer transaction by hash. It must be in a validated ledger.
2. Its `TransactionType` must be `Batch`, and its `Flags` must include
   all-or-nothing (`0x00010000`). It must have no `Delegate` field and no
   `Memos`. Its only fields may be `TransactionType`, `Account`, `Flags`,
   `Sequence`, `Fee`, `LastLedgerSequence`, `RawTransactions`,
   `BatchSigners`, `SigningPubKey` and `TxnSignature`. Names that start with
   a small letter, such as `date`, are added by the server and ignored.
3. Its `meta.TransactionResult` must be `tesSUCCESS`. This proves the fee
   was paid. It proves nothing about the inner transactions.
4. For each entry in `RawTransactions`, work out the inner transaction's
   ID: the first half of SHA-512 over the bytes `54 58 4E 00` followed by
   the binary form of the `RawTransaction` object.
5. Look that ID up as a transaction of its own. It must be found and
   `validated`, with `meta.TransactionResult` of `tesSUCCESS`,
   `meta.ParentBatchID` equal to the outer hash, and `ledger_index` equal
   to the outer transaction's.
6. Each inner transaction must be a plain stamp: an `AccountSet` with
   `Account`, `Sequence`, `Fee` of `"0"`, empty `SigningPubKey`, `Flags` of
   `0x40000000` and `Memos`, and no other field but an optional
   `LastLedgerSequence`. It must carry exactly one
   memo, in the format above, with `root` equal to the expected root.
7. Every inner memo must be the same, with no `bundle`, and with the
   expected kind and ref if those were given. No account may appear twice.
8. Every expected account must be the `Account` of an inner transaction.
   With `exact_accounts=True`, there may be no other.

Steps 4 and 5 are `net.batch_inner()`. A Batch that holds anything but
stamps of one record fails at step 6. For a Batch that mixes stamps with
other transactions, see [Adding a feature module](#adding-a-feature-module).

## Notes for builders

Things about the ledger and about xrpl-py 4.5.0 that cost time to find.
Checked on testnet on 2026-12-24.

- **Use `sign_batch_v1_1` for multi-account Batches.** xrpl-py's
  `sign_multiaccount_batch` signs the Batch flags and the inner transaction
  IDs only. The live rule also wants the outer account, the outer sequence
  and the signer's own account in the signed bytes, so the ledger rejects
  it.
- **A Batch is `tesSUCCESS` when its fee is paid.** That is all it means.
  If one inner transaction of an all-or-nothing Batch fails, none is
  applied and the outer result still says success. Use `send_batch()` to
  submit and `batch_inner()` to check.
- **Inner transactions are found by their own ID.** An applied inner
  transaction is a validated transaction of its own, in the same ledger,
  with `ParentBatchID` in its metadata. Its `Fee` is `"0"`, its
  `SigningPubKey` is empty and its `Flags` include `0x40000000`.
- **An inner ID can be found and still be the wrong one.** If an earlier
  Batch applied a byte-identical inner transaction, a lookup by ID returns
  that old one. Always compare `ParentBatchID` and the ledger index.
- **Batch fee.** (2 + approvals + inner transactions) × the base fee. A
  co-sign by n parties has n − 1 approvals and n inner transactions.
- **Delegation reaches further than it looks.** An account granted only
  `AccountDomainSet` can send an `AccountSet` with no fields in the
  granter's name, memos included. It can also put one inside a Batch
  without the granter's approval. Check for a `Delegate` field on anything
  you treat as an account's own statement.
- **xrpl-py's signature check is loose.** `keypairs.is_valid_message`
  accepts some secp256k1 signatures with a wrong length byte or a high S,
  and Ed25519 signatures with the group order added to S. It also raises,
  rather than returning `False`, on some malformed input. Check the
  encoding first, as `handoff.verify_detached` does, and catch exceptions.
- **`keypairs.derive_classic_address("")` returns an address.** Check that
  a public key is well formed before deriving anything from it.
- **Public servers can lag each other.** A transaction that one request saw
  validated can be `txnNotFound`, or not yet validated, on the next.
  `fetch_tx()` and `ask_patiently()` ask again before believing it.
- **A regular-key wallet.** `Wallet(public_key, private_key,
  master_address=account)` signs for `account` with another key pair. Its
  `.address` is the account.
- **Result shape.** `send()` returns the API v2 form: `hash`, `tx_json`,
  `meta`, `ledger_index`, `validated`. The close time is `tx_json["date"]`,
  in Ripple seconds. `receipt()` picks out the useful parts.
- **Testnet and devnet differ.** They run different sets of amendments and
  different base fees. A feature that works on one may not exist on the
  other. `examples/00_core.py` takes `devnet` as an argument, but so far it
  has only been run on testnet.
- **Connections drop.** xrpl-py opens a new connection for every request
  and lets connection errors through as they are. `send()`, `ask()` and
  `fill_batch()` try again. `send()` also looks the transaction up before
  it reports a failure, because a transaction can be validated while the
  wait for it was interrupted.
- **An error from `send()` can mean "not known yet".** If the connection
  stays down, or the server gives up during the wait, the transaction may
  still land. Calling `send()` again with a wallet makes a new, second
  transaction. To be able to repeat safely, sign first with xrpl-py's
  `autofill_and_sign` and give `send()` the signed transaction. Sending
  that one again can only apply it once. When you do, a code such as
  `tefPAST_SEQ` can mean the first try landed, so `send()` waits and looks.

## Notes for module builders

- **`send_batch()` does not look inside the Batch.** Mixed Batches need
  that. `submit_cosign_batch()` has the plain-stamp check. If you build a
  mixed Batch, compare what came back with what you sent out before the
  last signature.
- **A detached set can name one party and still be complete.** If you need
  two signers, pass both as `expected_accounts`.
- **A repeated key in a disclosure file is lost before the check.**
  `verify_disclosure` works on parsed JSON, and Python's parser keeps the
  last of two equal keys without a word. What was verified is what is in
  `details["fields"]`, so use that.
- **`network_of()` compares the client's URL only.** The network ID is
  checked once, in `connect()`. A client from `connect_own()` carries the
  network its server reported, also checked once.
- **Pass `exact_accounts=True`** to `verify_cosign_batch()` and
  `verify_detached_bundle()`. Otherwise a co-sign with an extra signer passes.
- **`verify_stamp()` takes a plain stamp only.** By default it refuses other
  transaction types, changed settings and a relayed set of offline
  signatures. Each of those once passed as the account's own word. Say
  `any_type=True` when the memo sits on a mint or an escrow.
- **A relay should read what it relays.** The kind of a bundle stamp comes
  from the signatures. Check it before you stamp somebody else's set.
- **`as_stamp()`, `read_stamp()` and `parse_memo()` check none of that.** If
  you search a history with them, skip a memo with a `bundle` and any entry
  with a `Delegate`.
- **One co-sign serves one kind.** Two modules that expect different kinds or
  signers cannot share a co-sign. Co-sign once for each kind of record.

Found on testnet on 2026-12-24:

- **A hollow Batch still publishes what is inside it.** The inner
  transactions of a Batch that applied nothing are on the ledger for all to
  read, an escrow's fulfillment included.
- **A Batch approval has no end of its own.** It covers the outer account,
  sequence and flags and the inner IDs, not the outer `LastLedgerSequence`.
  Put one on the inner transactions with `fill_batch(..., window=20)`. An
  approval used after that applies nothing. Your own shape check must then
  allow that field on each inner transaction.
- **An old NFT offer can come back to life.** If the NFT returns to the
  account that made the offer, the offer works again. Set `Expiration`, and
  cancel old offers when the NFT comes back.
- **A buy offer with no `Destination` is open to any later owner.** Whoever
  owns the NFT at the time can take it.
- **"Non-transferable" has a way around it.** The issuer's authorized minter
  can still move such an NFT, and can mint a burned one again.
- **A `tef` result leaves no trace on the ledger.** There is no fee and
  nothing to look up. Record the code with `run.refused()`.
- **The public testnet server is plain rippled.** `nft_info`, `nft_history`
  and `nfts_by_issuer` answer `unknownCmd`. Rebuild the history from
  `account_tx`, with `account_history()`.
- **`expected_kind=None` and `expected_ref=None` mean "not checked".** Never
  pass a variable that might be `None`.
- **A `ter` code is final only after the transaction expires.** The server
  may try it again. `expect_refusal()` waits for that.
- **A delegate uses the granting account's next sequence number.** One
  delegated stamp can make a co-sign Batch that account already approved land
  hollow. Send nothing else from a party's account while its co-sign waits.
- **A delegate's transaction inside a Batch needs no approval from the
  granting account.** It applies all the same.
- **A Permissioned Domain admits an account with ANY ONE listed credential.**
  It cannot stand for "holds all of these".
- **Deposit authorization by credential wants exactly the listed set.** One
  credential too many fails like one too few.
- **An account can issue itself a credential of any type.** The ledger marks
  it accepted at once. Always check the issuer.
- **xrpl-py 4.5.0 misspells `CredentialIDs`,** so signing raises `KeyError`.
  Use `net.sign_with_credentials()`.
- **xrpl-py 4.5.0 stops a URI at 256 hex characters,** which is 128 bytes.
  The ledger allows 256 bytes.
- **An account's transactions are numbered without a gap.** So a check can
  prove that a server showed the whole history: `net.full_history()`.
- **xrpl-py overpays for an `EscrowFinish` with a fulfillment.** It fills in
  375 drops where the ledger's minimum was 350.

## Adding a feature module

The core is meant to be built on. A feature module is one file in
`xrpl_logistics/` and one example in `examples/` that runs on testnet.

House rules:

1. **Start from `connect()`.** Never build a client by hand.
2. **Fake data only.** `Example Carrier LLC`, `LOAD-TEST-0001`,
   `USDOT 0000000`. No real company, person or account.
3. **Hashes on the ledger, records off it.** If a feature needs a fact on
   the ledger, put it in a packet and stamp the root.
4. **Return a `Verdict` from every check**, and show the refusals in the
   example with `run.check(..., expect=False)`.
5. **Record with `Run`.** `run.save()` refuses to write a seed.
6. **Say what does not work.** Limits go in the docs, plainly.

A common need is a Batch that holds stamps and something else, such as a
delivery co-sign and a payment that must land together. Build it with the
`net` and `stamp` pieces:

```python
from xrpl.models.transactions import AccountSet, Batch, Payment
from xrpl.models.transactions.batch import BatchFlag
from xrpl_logistics.net import fill_batch, read_batch, send_batch, sign_batch_v1_1
from xrpl_logistics.stamp import as_stamp, build_memo, stamp_problem

memo = build_memo(root, "delivery", ref)
batch = fill_batch(client, Batch(
    account=receiver.address,
    flags=BatchFlag.TF_ALL_OR_NOTHING,
    raw_transactions=[
        AccountSet(account=receiver.address, memos=[memo]),
        AccountSet(account=driver.address, memos=[memo]),
        Payment(account=receiver.address, destination=driver.address, amount="1000000"),
    ]), approvals=1, window=20)                 # the driver. The receiver signs the Batch itself.
batch = sign_batch_v1_1(driver, batch)          # the driver has read all three
result = send_batch(client, batch, receiver)    # raises BatchNotApplied if nothing landed

# Later, from the hash alone:
inner = read_batch(client, result["hash"])
stamps = [as_stamp(tx) for tx in inner if tx["tx_json"]["TransactionType"] == "AccountSet"]
all(stamp_problem(found, root) is None for found in stamps)     # True
inner[2]["tx_json"]["TransactionType"]          # 'Payment', applied in the same ledger
```

`verify_cosign_batch()` refuses that Batch, because it is not made of
stamps alone. Write the check your feature needs from the same pieces.

Left out of the core, on purpose. Feature modules now do some of it: tying
an account to a company (`identity`) or a driver (`driverkey`), payment and
escrow flows (`paydelivery`, `detention`, `factoring`), signer lists
(`paydelivery`, `payee`) and tickets (`driverkey`). Nothing here does the
rest: real tokens, a third party that pays the fees, fresh accounts per job,
and where packets and signatures are stored.
