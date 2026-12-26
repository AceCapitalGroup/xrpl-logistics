# Roadside: a code to scan, and a page that says verified or refused

Modules `xrpl_logistics/roadside.py` and `xrpl_logistics/qr.py`. Page
`app/roadside.py`. Example `examples/12_roadside.py`.
Testnet only. All names, numbers and documents are made up.

## The trucking problem

An officer at a scale or a worker at a dock is handed a paper or a phone screen
and has to decide if it is real. A forged paper looks like a real one, and the
way to be sure is to call whoever issued it. Honest drivers lose time while that
happens, and the shipper loses the load when a forged pickup paper works. The
checker has no shared system with the shipper or the carrier to look it up in.

## How it works

1. **Pickup.** The shipper's dock and the driver co-sign the bill: one
   all-or-nothing `Batch` of two `AccountSet` stamps (see [bol](bol.md)). This
   module adds no transaction of its own.
2. **The code.** `encode_payload` names that Batch and shows three fields of the
   bill: USDOT number, VIN and seal number. `qr.symbol` and `qr.svg` turn the
   text into a QR code.
3. **The check.** `check_payload` reads the text strictly, looks the Batch up,
   runs `verify_cosign_batch`, takes the root from the ledger and checks the
   fields against it with `verify_disclosure`.
4. **The answer.** "Signatures match" or refused, with the reason. On a pass: who signed,
   when, and the fields. The page shows it green or red. "Signatures match" means that
   the signatures match. It is not a check of the truck, the driver, authority
   or hours.
5. **The checker compares the fields with the truck.** The page says so first.

### What the code cannot decide for itself

Anyone can print a code. So the checker, not the code, says:

| The checker names | Why |
|---|---|
| The accounts it knows, with a name for each | Two accounts made this morning can co-sign a perfect forgery. If one signer is not on the list, it is refused |
| The kinds of record it accepts | A tender or a delivery is not a pickup |
| The fields it needs to see | A driver with a broken seal would leave the seal out |
| The job, if it knows it (`expected_ref`) | For a dock that expects one load |

A code with no fields is made of public facts alone. Anyone who reads the ledger
can make one for any record. The check refuses it unless the caller asks for no
fields at all.

### Payload format

`XL1:` and then base64url, without padding, of canonical JSON
([rules](../CORE.md#canonical-json)). At most 2,331 characters, which is what
one QR code holds at level M.

| Key | Holds |
|---|---|
| `n` | The XRPL network ID: `1` testnet, `2` devnet. No other is read |
| `t` | The transaction hash of the co-sign Batch: 32 bytes, base64url |
| `k` | The kind, as in the stamp memo |
| `r` | The ref, as in the stamp memo. Required |
| `d` | Optional. The disclosed fields |

`d` is the part of the Merkle tree that leads to the shown fields. Each node is
one of three things:

| Node | Meaning |
|---|---|
| `"<43 characters>"` | A hash, 32 bytes in base64url. What is below it stays hidden |
| `[left, right]` | A node with something shown below it |
| `[name, value, salt]` | A shown field. The salt is 16 bytes in base64url |

This holds the same facts as `packet.disclose()`, with no hash written twice.
`decode_payload` turns it back into that form for the core's own check. There is
one way to write a payload, and any other spelling is refused.

### The QR encoder

`qr.py` makes byte-mode codes at error-correction level M, versions 1 to 40. How
it was checked:

| Check | Against | Result |
|---|---|---|
| Correction codewords, a byte-mode message, interleaving, all 8 format patterns, 5 version patterns, the capacity of all 40 versions | Numbers published in the [QR code tutorial at thonky.com](https://www.thonky.com/qr-code-tutorial/) | All equal. In the test file |
| Whole symbols, all 40 versions | The encoder built into macOS | Every module equal, once the same mask is used. It chose another mask for 2 of 40 |
| The SVG files, all 40 versions | The reader built into macOS | 40 of 40 read back |

The second and third were done by hand on 2026-12-24. Two of those whole symbols
are in the test file. No printed code has been tried with a phone camera.

### The page

`app/roadside.py` answers on 127.0.0.1 only. It treats the code as hostile: a size
limit, strict parsing, and everything shown is escaped. Characters that do not
print, such as those that reverse the reading order, are written out. No part of
a request is used as a file path. The page loads nothing from anywhere, has no
script, keeps nothing and logs no request. It refuses requests that name another
host.

There is a third answer besides green and red. If the ledger does not answer, the
page says NOT CHECKED. That is not the driver's fault, and it is not a pass.

## What the ledger proves and what it does not

A pass proves:

- the accounts named, all on the checker's own list, signed this record together,
- when, on a clock neither of them runs,
- the fields shown are in that record and have not changed since.

It does not prove:

- **that the record is about this truck.** A genuine code can be photographed.
  The example does it: the check says verified, because the record is real, and
  only the VIN on the door gives it away,
- that the record was true when it was signed,
- that nothing has changed since, such as a newer bill or a finished delivery,
- anything about authority, insurance, the driver's license or hours. Officers
  see those in government systems, and those are the record.

**Does the ledger beat a plain database here?**

| Step | What the ledger adds |
|---|---|
| Showing three fields and hiding the rest | Nothing. Salted hashes do that |
| "Did these two sign this?" | Little. Signatures in the code would show it with no ledger and no signal |
| "When?" | Some. Neither signer can backdate it |
| One place to look for records from firms that share no system | Some. The checker does not depend on the carrier's or the shipper's web site |
| Who is behind an account | Nothing. The checker's list does that work, and somebody has to keep it |

If one agency or one platform already serves every party, its own lookup page does
the same job.

## Measured cost

Testnet, 2026-12-25 UTC, base fee 10 drops, from `results/12_roadside.json`.

| | Cost |
|---|---|
| Pickup co-sign, needed anyway | 1 transaction, 50 drops |
| Making the code | nothing, and no network |
| Each check | nothing. Four reads, about one second |
| Reserves locked | none |

The whole example is 4 transactions and 160 drops. Three of the four are there to
be refused.

Size of the code, for a bill of 13 fields:

| Fields shown | Characters | QR version | Modules wide |
|---|---|---|---|
| none | 134 | 8 | 49 |
| VIN | 466 | 17 | 85 |
| USDOT number, VIN, seal number | 544 | 18 | 89 |
| those three, carrier and pieces | 872 | 24 | 113 |
| all 13 | 1,179 | 28 | 129 |

At half a millimetre a module, the three-field code is about two inches wide with
its border. base64url makes the text a third longer. Plain JSON would fit in
version 15, but would not survive a web address or a careless copy as well.

## Limits and open questions

- **The list of accounts is the hard part.** Nothing here says how an officer
  would get one, or keep it up to date. The [identity](identity.md) module is a
  start. Never fill the list from the code or from whoever shows it.
- **Two names on the list are not two sides.** If a carrier has two accounts on it,
  they can sign for each other. The page shows the names. Read them.
- **It does not look for a newer record.** After a seal is changed on the road, the
  old code still verifies. The seal on the doors will not match. The page shows how
  old the record is, by the clock of the machine it runs on.
- **Only a co-sign made on the ledger can be shown.** Refused: a stamp by one
  account, a set of signatures made offline (they do not fit in the code), a Batch
  that also moves something, such as an order bill's release, and a stamp sent by
  a delegate.
- **It needs signal.** The checker's page asks the ledger. A check with no signal is
  not built.
- **No phone yet.** The page runs on the machine that shows it. It has no camera:
  scan with any QR reader, copy the text and paste it. A public page would need
  hosting, and should take the code after a `#`, so that it never reaches the
  server.
- **The code is text, not a link.** That is on purpose. A link in a forged code could
  lead to a page that always says verified. The price is the extra step above.
- **A code stays in the browser's history,** because it is in the address.
- **Whoever scans it sees it.** The code shows its fields to anyone, and leads to
  the shipper's and the driver's accounts on the public ledger.
- **"No such transaction" can mean "not on this server".** A server drops old
  ledgers, and test networks get reset.
- **A server fault half way is read from the core's wording.** The core reports it the
  same way as a Batch that recorded nothing, with the server's error code in the
  reason. The check looks for that code, and says "not checked" rather than refused.
- **Not for hazardous materials.** Those shipping papers must be in the truck in
  the form the rules require (49 CFR 172.200 and following, 177.817).
- **It replaces nothing a driver must produce.** Hours-of-service records must be
  transferred on request (49 CFR 395.24(d)), and supporting documents in the
  driver's possession must be made available (395.11(g)).
- **Nobody has to accept it.** We found no rule that makes an officer scan
  anything. The paper stays in the truck. No lawyer has reviewed this. 49 CFR
  390.32 allows electronic records and signatures on conditions, and one is a
  method that identifies a particular person. A key alone does not.

## How to run

```
python examples/12_roadside.py                  # testnet, about one minute
python tests/test_roadside.py                   # offline tests of this module
python -m unittest discover -s tests            # all offline tests
```

The example makes three test wallets and prints the code, 3 checks that pass and
14 that are refused. It writes `results/12_roadside.json` and
`results/12_roadside_qr.svg`. Its last lines are the command that opens the page
with the right accounts:

```
python app/roadside.py --known ADDRESS="Example Shipper dock" --known ADDRESS="Example Carrier driver"
```

Then open `http://127.0.0.1:8012/` and paste the code, or open `/check?p=` followed
by the code. `--kind` and `--need` change which records and fields it wants.

In your own code:

```python
from xrpl_logistics import bol, qr
from xrpl_logistics.roadside import ROADSIDE_FIELDS, check_payload, encode_payload

code = encode_payload("testnet", pickup["hash"], bol.PICKUP, ref,
                      bill.disclose(ROADSIDE_FIELDS))       # the holder
picture = qr.svg(qr.symbol(code))

known = {shipper.address: "Example Shipper dock", driver.address: "Example Carrier driver"}
verdict = check_payload(client, code, known, [bol.PICKUP])  # the checker
verdict.reason                          # 'signed by ... at 2026-12-25T01:17:21Z, shows ...'
verdict.details["fields"]               # compare these with the truck
```
