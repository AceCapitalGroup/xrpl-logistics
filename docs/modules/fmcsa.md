# fmcsa: what the public data said

Module `xrpl_logistics/fmcsa.py`. Example `examples/16_fmcsa.py`. Optional and
read-only. All names and numbers in the example and the tests are made up.

**Nothing here is an FMCSA record, filing or endorsement.** FMCSA is the US
agency that registers carriers and brokers. It has not reviewed this. To check
a company's status, use FMCSA's own systems.

## What it is for

Someone may ask: why not just look at FMCSA's own data? This does that. It
reads what the public data says about a USDOT number, so that you can put it
next to what the attesters say in [identity](identity.md).

1. `lookup` makes one GET request to data.transportation.gov. It needs no key.
2. `compare` puts the result next to the booking: the role, and the type of
   authority and the docket number if you name them.
3. `report` prints both.

## What it is not

- **It does not show who you are dealing with.** Thieves use the numbers of
  real carriers, and a real number gives a match. To tie an account to a
  company, see `bound_by` in [identity](identity.md).
- It is not an FMCSA determination, a rating or advice on whom to hire.
- It is not part of any other check. No other module imports it, and it never
  touches the ledger.
- It files nothing and changes nothing.

## The three answers

| Answer | When |
|---|---|
| `matches` | The set was read, and it shows active authority for that role. If you named a type and a docket number, they are in the same row. |
| `differs` | The set was read, the company is in it, and one of those is not as named. The reason says which. |
| `not checked` | Anything else. See the list below. |

`not checked` is not a pass, and it does not mean that something is wrong with
the company. An `Answer` counts as true in Python only when it is `matches`,
so read `answer` to tell the other two apart.

You get `not checked` when:

- the portal gives no answer, an error or a redirect, or takes too long;
- the layout is not the one this code knows, or the answer has no update time;
- the data is more than three days old, or the portal says its copy is out of
  date. A saved record grows old in the same way;
- the company is not in the set;
- the only authority that could fit has a type with no known role;
- you named a docket number and the row does not show one;
- the same authority is shown both as active and as not active.

The first line of every text is: "Public FMCSA data as of <time>. Not an FMCSA
determination. It does not show who you are dealing with." The time is when
the set was updated, or "an unknown time".

## Which data it reads

The set is `b7hi-urve`, "Motus Complete Carrier - All With History". The
column names come from [the set's own
metadata](https://data.transportation.gov/api/views/b7hi-urve.json), read on
2026-12-26 (UTC). They are in one table at the top of the module.

**Why this set.** There is a second one with the same columns, `inys-ebih`,
"Motus Carrier - All With History". We counted both through the portal on
2026-12-26:

| | `b7hi-urve` | `inys-ebih` |
|---|---|---|
| Rows | 1,431,167 | 237,969 |
| Active | 408,857 | 181,076 |
| Yes and no are written | `true`, `false` | `Y`, `N` |

The smaller set shows fewer than half as many active authorities. A company
missing there may well be in the larger one, so we use the larger one.
**FMCSA's reason for having two is not settled.** The metadata does not explain
it, and the data dictionary attached to both sets does not mention the
"Complete" sets. Ask FMCSA before you rely on either.

**What comes back** for each authority: docket number, type, status, and what
is required and on file for liability insurance, cargo insurance and a bond.
The code does not ask for phone, email, address or officers. Thieves change
the contact details, and for a one-person carrier they are personal data.

**Amounts are given as the set has them.** The dictionary says "in thousands",
but the set holds values such as 750000. That looks like whole dollars. We
did not find a statement that settles it.

## Limits

- **Insurance and bond are not judged.** They are in the record and in the
  text. `matches` says nothing about them.
- **Name the type if the freight matters.** Without it, authority to carry
  passengers matches `carrier`. So does a Mexico-domiciled private carrier.
- **Only two roles.** A freight forwarder can be looked up, but not compared.
- **The set is a snapshot.** FMCSA aims to update it daily. Authority that ended
  this morning can still show as active.
- **The portal is not always there.** While we built this it often answered
  with error 503. The code does not try again. You can.
- **The portal sees the question.** It learns your network address and the USDOT
  number you asked about. The request carries no name and no key.
- **The time-out is for each wait,** not for the whole request. A very slow
  answer can take longer.
- **A record can be made up.** It is plain data with no signature. Trust one
  that you looked up yourself.

**In a packet.** An attester can put `source`, `looked_up` and `rows_digest` in
the evidence behind a credential. `rows_digest` is `digest()` of the
`authorities` list, so keep the list. It shows what the attester says it read,
not that FMCSA said it.

## Terms

What we read, on 2026-12-26:

- The metadata of `b7hi-urve` gives the rights as "CC0 1.0". That of
  `inys-ebih` says "public".
- The data dictionary has a disclaimer. In short: the data is a snapshot for
  information only, it is not legal advice, and FMCSA is not liable for its
  use.
- [Socrata's page on app tokens](https://dev.socrata.com/docs/app-tokens.html)
  says requests without a token share a limit for each network address, and
  too many are answered with error 429.

What we did not read: the terms of service of the portal, or of Tyler
Technologies, which runs Socrata. The page we tried refused the request. We
also could not open FMCSA's own page about its open data. Read those before
you use this for more than a look now and then.

Do not use this as a reason to scrape SAFER or the Motus search page.

## How to run

```
python examples/16_fmcsa.py                       # made-up rows, sends nothing
python examples/16_fmcsa.py --live USDOT_NUMBER   # one real GET request
python -m unittest discover -s tests              # offline
```

```python
from xrpl_logistics import fmcsa

record = fmcsa.lookup("0000000")
answer = fmcsa.compare(record, "carrier", docket="MC 000000")
print(fmcsa.report(record, answer))
if answer.answer == "not checked":
    ...     # look it up at FMCSA yourself
```

| Function | What it does |
|---|---|
| `lookup(usdot, fetch=None, timeout=10)` | One GET request. Gives a record, with `problem` set if nothing could be read. `fetch(url, timeout)` replaces the request, and gives back headers and a body. |
| `compare(record, role, authority_type=None, docket=None)` | One of the three answers, with the reason. No network. |
| `report(record, answer=None)` | The record as text, with the answer if you give it. |
| `Answer(answer, reason, details)` | What `compare` gives back. |
| `AUTHORITY_TYPES` | Every type in the set, and the role it is for. |
