# Privacy: what a stamp tells the world

**A hash is not anonymous data.** Treat every stamp as information about the
accounts that signed it.

No privacy impact assessment has been done. An agency or a company would need
its own. Nothing here has been checked against a privacy law.

## Public, for as long as any copy of the ledger exists

| What | Where it shows |
|---|---|
| The accounts, and who signed with whom | Every stamp and co-sign |
| The time | Every ledger |
| The kind of event, in plain text, such as `pickup` or `eld-cert` | The memo |
| The label that ties one job together (`ref`) | The memo |
| Amounts: a linehaul lock, a fuel advance, detention, an invoice sale | The payment modules. A plain linehaul lock shows what the broker pays |
| What an account is vouched for, by whom and until when | `identity` |
| A company's website, if it sets a profile | `identity` |
| The accounts that hold keys for another account | Signer lists and delegated rights |

When the modules are used as their pages say, they do not publish names,
license numbers, VINs, USDOT numbers, load numbers or documents. The code cannot
enforce that. `stamp()` takes any 32 bytes, and a `ref` can be any short text.

## It cannot be undone

A stamp cannot be deleted, corrected or recalled. Deleting a credential or a
profile removes the object and leaves its history. The ledger is copied by
servers that nobody here controls, and they can be in any country.

A test network can be wiped by its operator. That is not a way to delete
something: anyone may have kept a copy.

## Hashes that can be guessed

Many trucking fields have few possible values. There are not many USDOT
numbers, dates or piece counts, and a VIN follows a pattern. Anyone can hash
every likely value and compare.

- **Fields in a `Packet`** each get 16 random bytes of salt. That stops
  guessing for as long as the salt is secret.
- **A field that was shown** has no secret left. The receiver has its value and
  its salt, and can pass both on with proof.
- **A bare hash** has no such protection. The code cannot tell a salted root
  from a plain hash of a USDOT number. Always stamp `Packet.root()`.
- **Two hashes here have no salt on purpose.** The `eld` day label is made from
  the driver's account and the date, so anyone who knows the account can test
  any date. With a `day_key` that the driver keeps secret, they cannot. The `identity` profile hash stands for a page that is public
  anyway.

## One account links everything

An address is not a name. But one shown record, one signed QR code or one
business contact can tie it to a person. From then on, everything that account
ever signed is tied to that person, past stamps included.

Two accounts that sign together are linked as well. Over time the ledger shows
who a carrier works for, and how often.

## A driver's daily stamps are a work diary

**This is the worst case here.** A driver who signs with one account every day
publishes when they work, when they rest and which docks they meet. A stamp of
kind `eld-cert` says what it is, in plain text. With a `day_key` the kind is
only `record`. The account and the time stay public either way. The content of
the log is hidden. The pattern is not.

This matters more for a driver than for a company. A new account for each job
would hide some of it, but no module here does that. The `eld` check for a
missing version depends on one account, so there the two goals conflict.

## What not to put in a record

Even with salts, a record gets copied and shown. Do not put these in one:

- medical data, or drug and alcohol test results,
- a Social Security number, a full bank account number or a password,
- anything a law may require you to erase,
- anything about a person that the other signers do not need.

And never put these in a `ref`, a kind or any other plain field: a name, a
phone number, a load number, a plate, a VIN, or a license number. Use a random
label.

The project is on test networks. Do not put real personal data through it at
all. The examples use made-up names and numbers.
