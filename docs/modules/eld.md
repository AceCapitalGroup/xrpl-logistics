# ELD: a driver's certified log on a neutral clock

Module `xrpl_logistics/eld.py`. Example `examples/08_eld.py`.
Testnet only. All names, numbers and logs are made up. **This is not a
certified ELD and must not be used as one.**

**Do not use this with a real driver.** The ledger shows when this account
signs. Anyone who learns the address can follow one person's work and rest,
for good.

**It has not been tried with a real roadside transfer.** An ELD makes a new file
for each transfer, so the file's SHA-256 will not match the stamp. A second
value, over the day's events alone, does survive a new export of this module's
own made-up files. No file from a real ELD has been tried.

## The trucking problem

The ELD rule already requires that an edit keep the original and carry a note,
and that the driver confirm it. The provider also signs a value in the file.
That works when the ELD and its provider follow the rule. The three check values
do not help when they do not: they are sums with no key, and anyone who changes
the file can work them out again.

After a 2022 crash with a fictitious co-driver, the NTSB asked FMCSA to require
an audit log in ELDs: driver logins, who logged them in, and who edited
([H-24-19](https://www.ntsb.gov/safety/safety-recs/recletters/H-24-019-024.pdf)).
Where that request stands today was not checked.

This module is not that audit log. It tests one narrow piece: can a driver hold
proof of what they certified that neither the carrier nor the ELD provider can
change? It could help later, in an audit, a harassment complaint or a crash case.

## How it works

1. **The file.** The ELD writes its output file. The driver certifies the
   day. In this module `sample_log`, `certify` and `write_file` stand in for
   the device.
2. **The record.** `make_packet` reads the file and builds a `Packet`: the
   driver's license as a salted hash, the date, the file's SHA-256, its file
   check value, the day's own digest (`day_digest`, below), the ELD
   registration ID, the USDOT number, and the root of the version before it
   (none for the first). It refuses a file that fails
   its checks, or one the driver has not certified as it stands.
3. **The signature.** The driver stamps the packet root with an `AccountSet`
   that sets nothing. Or driver and carrier co-sign it in one `Batch` with a
   stamp from each. `stamp_label(driver, day)` gives the public kind,
   `eld-cert`, and the driver-day label, which is `day_ref(driver, day)`. With a
   private day key both say less: see below.
4. **An edit.** The carrier proposes a change (`propose_edit`). The original
   event stays. The driver reads the proposal (`check_edit`, which lists what
   was added, in every list), accepts it (`accept_edit`) or says no
   (`reject_edit`), and certifies again. That makes a new file and a new packet,
   which names the last root. It is signed like the first one. The party that
   did not build the Batch runs `check_before_signing` first. The rule gives the
   driver the right to say no (395.30(d)). A stamped "no" has a date the carrier
   cannot move.
5. **The history.** `verify_history` takes every version and walks the chain.
6. **A later check.** The driver shows three fields: the date, the file check
   value and the file's SHA-256. `verify_roadside` finds the record on the
   ledger by itself and checks the fields, and the file, against it. For a fresh
   export the driver shows the date and the day's digest instead
   (`DAY_FIELDS`).

### Match, mismatch, not checked

A false log is a serious charge, so "no" is not one answer here. Every check puts
an `outcome` in its `details`:

| Outcome | Meaning |
|---|---|
| `match` | It passed |
| `mismatch` | Something is not as it was signed, or not as it was asked for |
| `not_supported` | **Not checked.** The log may be lawful. This module cannot judge it |
| `no_answer` | **Not checked.** The ledger server did not answer, or does not have the transaction |

`not_supported` covers a file this module cannot read, a file with more than one
day in it, and the lawful changes in the "Simplified" table below. If the same
edit also erased something, the answer is `mismatch`. A `mismatch` is a question
to ask, not proof of a false log.

### The day's digest

`day_digest` hashes one day's events with their record status, annotations and
certifications, plus the driver's name and license, the ELD username, the
carrier, the USDOT number, the start of the day and the time zone. It leaves out
the export time, the output comment and the current truck, trailer and shipping
numbers. So a new export of the same day gives the same value, even if the file covers other days too.

It does **not** cover logins, engine and malfunction lines or unidentified
driving. Those can change without this value moving. The file's SHA-256 covers
them, for whoever kept the file that was stamped.

### The private day key

By default the kind says `eld-cert`, and anyone who knows the driver's account
can test a date against the label. With `day_key`, 32 random bytes that the
driver keeps, the kind is the plain word `record` and the label cannot be tested
without the key. The real kind goes in the packet.

- **A second set of books still shows.** With the key, the verifier works out the
  label of every day and compares it with every `record` stamp of the account. One
  that fits no day was made with another key, and the answer is "not checked".
  Without the key the answer is "not checked" too.
- **The key opens every day,** not one. Whoever gets it can see which days have
  records, and how many.
- **The account and the time of each stamp stay public.** So the warning at the
  top stands. That would end only if one account stamped for many drivers, which
  is not built.

The example and its saved run use the default, without a key.

### What `verify_history` wants

All of these, or it refuses:

| Check | What it catches |
|---|---|
| Each file has the SHA-256 in its packet, and the packet says what the file says | A file changed without a new record |
| Each packet names the root of the version before it | A missing link |
| Nothing from the last version was erased or changed in place, and no event was made inactive without a new one. New events are duty statuses that a person entered, with an annotation. What the ELD recorded itself was not shortened, replaced or added to for a time already certified | A rewrite passed off as an edit |
| The driver certified again after each edit | An edit slipped in after the signature |
| No event is later than the moment the driver certified | A log written and stamped before the day happened |
| Signed by the driver alone, or by exactly the driver and the carrier, with the kind and label for this day | A stranger's stamp, an extra signer, a record for another day |
| The time the file claims is not before the version it replaces was stamped | A backdated edit |
| The time the file claims is at most an hour before its own stamp. The caller can allow more | A late record with an early date |
| The driver's account stamped no other record for this day | A version left out, or a second set of books |

The last check does not trust the list it is given. An account's transactions
are numbered without a gap from the day it was created. The verifier reads
them all, and refuses if one is missing.

The label is worked out from the driver's account and the date, and the day key
if there is one. The verifier does the same, so nobody can offer a label of
their own.

### The forged file

The example moves the start of driving from 08:30 to 09:20 and hides 50
minutes. Both times have a digit sum of 11. The event check, the line check
and the file check all still pass, with nothing worked out again. Of the
1,440 minutes in a day, 124 have that digit sum. The stamped SHA-256 catches
it at once.

## What follows the rule, and what is simplified

The rule is 49 CFR Part 395, Subpart B, Appendix A. The text was read on two
public copies, at Cornell's Legal Information Institute and at govinfo.gov,
on 2026-12-24. Table 3 is an image in the rule. Its values here come from a
typed copy and were not checked against the image.

| Part | Follows the rule text |
|---|---|
| Layout (4.8.2.1) | The header's seven lines and all ten other segments, in order, with the rule's titles and columns. ASCII, comma-separated, each line ended by a carriage return. Commas in a value become semicolons. Newest event first |
| Check values (4.4.5) | All three levels: event (XOR `C3`), line (XOR `96`), file (XOR `969C`), with the Table 3 character values |
| Sequence IDs (4.4.4.1) | Hexadecimal, one per event, across all lists |
| Edits (4.4.4.2) | Original kept and set to status 2. A carrier's proposal has status 3 and origin 3, and becomes active only when the driver accepts. Annotations of 4 to 60 characters |
| Driving time (4.3.2.8.2) | Driving that the ELD recorded itself cannot be replaced or shortened. Neither can its hourly records |
| Certification (4.3.2.3, 395.30) | Certified again after every edit, with the next code |
| File name (4.8.2.2) | The 25 characters |

| Part | Simplified or not checked |
|---|---|
| Event codes | Table 6 is published only as an image and was not read. The codes used here are the commonly documented ones |
| Period covered | One day in each stamped file. A real roadside file covers the current day and the seven before it. `not_supported`, except when it is checked by the day's digest |
| A 24-hour period that does not start at midnight | Supported. The carrier picks the start (395.8(f)(8)). That the day is named after the date it starts on is our reading |
| Event check on hourly records | The rule is not clear on whether type 2 events get one. The column is in the list, so the module fills it in |
| Whose username is in the event check | The driver's, for every event. For unidentified driving, an empty one. This is our reading |
| ELD authentication value | A plain hash, and not checked. A real one is made with the provider's private key and covers data in the file |
| VIN | Visibly fake, so its check digit is wrong |
| Segments with no rows | The title alone. The rule text we read does not say |
| Team drivers' corrections (395.30(c)(3)), driving taken over from the unidentified records (395.32(b)), personal use and yard moves | `not_supported` as an edit |
| Changes to truck, trailer or shipping number, or any other header line but the driver's and carrier's identity | `not_supported` as an edit. The rule allows some (395.24(c)(2)) |
| Malfunctions, sequence numbers that wrap | Columns exist. No logic |
| Transfer to inspectors | Not built. A real ELD sends its file to the officer's system (4.9.1). The driver does not hand it over |

The file has not been run through the government's own File Validator.

## What the ledger proves and what it does not

It proves:

- This exact file **existed** when that ledger closed.
- It **has not changed** since.
- **Which account certified it**, and whether the carrier's account signed too.
- The order of the versions, and that this account stamped no others for
  that day.

It does not prove:

- **That the log was true.** A cheating device upstream still cheats. If the
  ELD hid three hours before the driver certified, the ledger keeps that false
  log safe forever.
- **What happened before the first stamp.** Changes made earlier leave no
  trace here.
- **Who was driving**, or who held the key. An account is a key, not a person.
- **When the driver really pressed the button.** The ledger gives the latest
  time it can have been. The earlier time is the device's word.
- **That there is no other account.** A second set of books under a second
  account passes. The verifier must know the driver's account from somewhere
  else.

**Does it need a ledger?** Partly.

| Step | What the ledger adds over a plain database or a timestamp service |
|---|---|
| The file has not changed | Nothing over any signed timestamp |
| Who certified it | Nothing over an ordinary signature, except that the time is outside both parties' control |
| No version was left out, no second set of books | This is the real gain. A timestamp proves one file. It cannot show that another was withheld. Here the numbered history of one account can |
| The co-sign | The carrier cannot say later that its account did not sign this version, and needs no shared vendor. It does not show that anybody read it |
| The edit history | Little, if the ELD and its provider follow the rule. The file already lists edits |
| The three check values | Nothing. That is arithmetic |

A stamp made by the ELD vendor alone would be weak, because a crooked vendor
would stamp the false log. The driver's own key is the point.

## Measured cost

From the testnet run. Base fee 10 drops.

| Step | Transactions | Fee (drops) |
|---|---|---|
| Certified day, driver alone | 1 | 10 |
| Certified day, or an edit, co-signed with the carrier | 1 | 50 |
| Edit, driver alone | 1 | 10 |
| History check, roadside check | 0 | 0 |
| **A day with one co-signed edit** | **2** | **60** |

This is per driver-day, not per load. 300 days with no edits cost 3,000
drops, or 0.003 XRP.

No ledger objects are made. All three accounts owned none after the run, so
nothing is locked beyond the 1 XRP base reserve of each account.

## Limits and open questions

- **An honest second export fails by its SHA-256.** The file header holds the
  time of export. The example shows this. The day's digest passes, but only for
  the lines it covers, and `verify_history` still wants the exact files that were
  stamped. Keep them.
- **An uncertified day has no record at all.** Drivers skip certifying, and
  those may be the worst days. A daily count of open days would help. It is
  not built.
- **A day must be over when it is certified.** If the driver certifies at noon
  and drives on, the events the ELD adds later have no annotation, and the
  next version is refused. A day certified early passes, and says nothing
  about the hours after. `details["versions"]` gives the claimed time.
- **Only stamps by the driver's account are searched.** A signature the driver
  made offline (`handoff.sign_detached`), stamped by some other account, is not
  found. This module does not accept one as a record either.
- **Two records for one day fail for good.** If a driver stamps the same
  version twice by mistake, or starts a second chain, `verify_history`
  refuses that day from then on. That is on purpose, but there is no repair.
- **Without a day key the label can be tested.** Anyone who knows a driver's account can check
  whether it signed a log for a given date, and how many versions. The time of
  the stamp says nearly as much. A random label would hide the date and would
  let a second set of books through.
- **Work patterns are public.** One account that stamps every day shows when
  its owner works, with or without a day key. This matters more for a driver than
  for a company.
- **A lost day key is lost records.** Nobody can check a day without it.
- **The driver's account must be simple.** Tickets leave gaps in the numbering,
  and then the check refuses. So does an account that was deleted, and a server
  without the account's full history.
- **Roadside sees less.** The fields do not show the reasons for an edit, the
  USDOT number, or a second set of books. `details["records"]` says how many
  records there are. More than one means "ask for the history".
- **Without the file, the roadside check is thin.** It then only shows that
  the driver signed these values, and not that the claimed time fits.
- **The one-hour rule needs coverage.** A driver in a dead zone stamps late.
  The caller can allow more, and then a late date can hide in that gap.
- **The license hash needs its salt.** Lose the salt or the packet and the
  record cannot be checked.
- **Sealing makes evidence.** Late edits become permanent and dated. A carrier
  should talk to a lawyer first.
- **Nobody has to look at it.** The research behind this module found no
  regulator, inspector or court that uses anchored logs.
- **Patents.** That research also found a granted US patent on a
  blockchain-based hours-of-service system. A patent lawyer must look before
  anyone ships something like this.

## Functions

Every public function not named above. A name ending in `=` has a default.

| Function | What it does |
|---|---|
| `character_sum(text)` | Table 3: 1-9 count 1 to 9, A-Z count 17 to 42, a-z count 49 to 74, all else counts 0. |
| `event_check(event, unit, username)` | The event data check value (4.4.5.1): the sum over type, code, date, time, miles, engine hours, latitude, longitude, truck number and ELD username. |
| `line_check(line)` | The line data check value (4.4.5.2), over a line without its own check value. |
| `file_check(line_checks)` | The file data check value (4.4.5.3): the line check values added up as numbers. |
| `file_name(log, suffix=)` | The 25-character name the rule gives an output file (4.8.2.2). |
| `day_ref(driver, day, day_key=)` | The public label of a driver-day. |
| `edit_log(log, seq, changes, note)` | The driver's own edit (origin 2). |
| `driver_id_hash(state, number, id_salt)` | The driver's license as a salted hash. |
| `claimed_time(log, day)` | When the driver last certified this day by the file's own clock, in Ripple seconds. |
| `check_record(record, previous=, *, day, id_salt, usdot, day_key=)` | One version of a day, checked without the ledger. |
| `ledger_records(client, driver, day, until, day_key=)` | Every record of this day that the driver's account ever stamped, up to ledger `until`, oldest first: {"tx", "root", "kind", "ref", "close_time", "ledger_index"}. |

## How to run

```
python examples/08_eld.py                          # testnet, about four minutes
python tests/test_eld.py                           # offline tests of this module
python -m unittest discover -s tests               # all offline tests
```

In your own code:

```python
import secrets
from datetime import date
from xrpl_logistics import eld
from xrpl_logistics.stamp import stamp

day = date(2027, 1, 6)
verdict = eld.check_file(data)                     # data: the output file, as bytes
verdict.details["mismatches"]                      # every check value that is wrong

packet = eld.make_packet(data, day, id_salt)       # id_salt: 16 random bytes in hex. Keep it.
done = stamp(client, driver, packet.root(), *eld.stamp_label(driver.address, day))
record = {"file": data, "packet": packet.to_private_dict(), "tx": done["hash"]}

# After an edit, the new packet names the old one:
packet_2 = eld.make_packet(data_2, day, id_salt, previous_root=packet.root())

eld.verify_history(client, [record, record_2], driver=driver.address, carrier=carrier.address,
                   day=day, id_salt=id_salt, usdot="0000000")

shown = packet_2.disclose(eld.ROADSIDE_FIELDS)     # date, file check value, SHA-256
eld.verify_roadside(client, shown, driver=driver.address, carrier=carrier.address, day=day,
                    data=data_2)                   # data=None checks the three fields alone

shown = packet_2.disclose(eld.DAY_FIELDS)          # date and the day's digest, for a fresh export

# With a private day key, give the same key to make_packet, stamp_label and every check:
day_key = secrets.token_bytes(32)                  # keep it for good
```
