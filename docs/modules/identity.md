# Identity: who vouches for this carrier or broker

Module `xrpl_logistics/identity.py`. Example `examples/06_identity.py`.
Testnet only. All names and numbers are made up.

**Nothing here is an FMCSA record, filing or endorsement.** FMCSA is the US
agency that registers carriers and brokers. No agency takes part in this,
runs it or has reviewed it. A credential is a private party's statement. It
does not register a company, does not file insurance or a bond, and does not
replace any of those. To check a company's status, use FMCSA's own systems.

Where this page says "not checked against the rule text", we read the rule
through a summary. Read the rule itself before you rely on it.

## The trucking problem

A thief takes over a real carrier's contact details, or buys a carrier with
a clean record, and books loads in its name. The shipper loses the freight,
the broker pays the wrong party, and the honest carrier loses its name. An
FBI notice of April 30, 2026 (ic3.gov, PSA260430) describes the first kind.
It says thieves also change the carrier's contact details at FMCSA.

Each broker checks the same carrier again and keeps the answer to itself.
FMCSA publishes authority, insurance filings and cancellations. A liability
insurer or a surety must give it 30 days' notice before a filing ends (49 CFR
387.313T and 387.307, not checked against the rule text). What that record
does not show is which key or phone belongs to the company, cargo cover for
most freight, or whether a signature was made while the cover was good.

It goes the other way too. A carrier that hauls for a broker it does not know
may never be paid. A shipper may hand its freight to a broker that has no
authority. They need the same check, on the broker.

## How it works

An XRPL address is a key, not a company. This module records who says the two
belong together, and shows when they stop saying it.

1. **Vouch.** An attester sends `CredentialCreate` to the carrier's account:
   a type, an end date, and a URI that holds the root of a salted `Packet`.
   The packet (USDOT number, policy, what was seen) stays off the ledger.
2. **Accept.** The carrier sends `CredentialAccept`. Until then it counts for
   nothing.
3. **Check.** A broker runs `check_carrier` with **its own list** of issuers.
   The carrier shows the USDOT field of **each** packet. `check_company` does
   both: the credentials, and that every one is about the company on the
   booking. A carrier or a shipper runs it on a broker in the same way.
4. **Gates, if wanted.** `PermissionedDomainSet` makes a members' list.
   `DepositPreauth` and `AccountSet` close an account to payments that do not
   show the right credentials.
5. **Website.** `AccountSet` puts the site's name in the account's `Domain`
   field. The site serves a file that names the account.
6. **Profile.** `DIDSet` points to a public company profile and fixes its hash.
7. **End.** The attester sends `CredentialDelete`. No one has to agree. The
   carrier clears its own `Domain` (`AccountSet`) and DID (`DIDDelete`).

| Kind | Type on the ledger | What the attester says |
|---|---|---|
| `insurer` | `insurer.insured.v1` | This account belongs to our insured |
| `authority` | `saw-authority.carrier.v2` | We saw active operating authority, as a carrier, in the public record |
| `factor` | `factor.payee.v1` | We pay this carrier at the bank account on file |
| `broker_authority` | `saw-authority.broker.v2` | We saw active operating authority, as a broker, in the public record |
| `bond` | `bond.active.v1` | This broker's surety bond or trust fund is in force |

The first three are about a carrier and the last two about a broker. The two
"authority" attesters are private parties that read the public record. No
government agency takes part, and the word "authority" in a type's name does
not mean one did. The natural attester for a bond is the surety or the
trustee, because it knows first when the bond ends.

### Before an attester issues: whose key is this?

**The step that matters most is not in the code, and the code cannot check
it.** FMCSA's record says that a company has authority. It does not say who
is asking. A thief with a real carrier's USDOT number can ask an attester to
vouch for the thief's own account. If the attester does, every field in
`check_company` matches.

So before it issues, above all an `authority` or `broker_authority`
credential, an attester must establish that the person who holds this key
speaks for this company:

1. Reach the company by a way the caller did not give you: the number on the
   policy file, or one you used before this request. Not the number on FMCSA's
   record by itself, because thieves change that too.
2. Speak to someone who may act for the company. Give them a new one-time
   code, and have **this account** sign it (`handoff.sign_detached`).
3. Treat contact details that changed recently as a warning. Ask why.
4. Write in the packet how it was done and when: `bound_by`, for example
   "called the number on the policy file, account signed our code", and
   `bound_on`.

A checker can ask for those fields with `need=("bound_by",)`. Then
`check_company` refuses if the evidence of any kind does not show them. It
does not judge what they say. That is for you to read.

### USDOT and MC numbers

- **The USDOT number names the company.** FMCSA, the US agency, gives a company
  one, and it is the number to match on. Carriers that haul only their own
  goods between states have one too.
- **A docket number names an authority.** It starts with MC, FF (freight
  forwarders) or MX (some carriers based in Mexico). For-hire carriers of
  regulated freight between states need authority, and so do brokers. A private
  carrier does not, and has no MC number.
- **One company can be both a carrier and a broker.** Then it has one USDOT
  number, and FMCSA says it gives a separate MC number for the broker side.
- **MC numbers are still issued.** FMCSA's registration system, Motus, opened
  to all registrants in May 2026 and still gives docket numbers (read in search
  extracts of FMCSA's pages). FMCSA has said it is considering an end to them. We found no such proposal in the Federal
  Register as of December 25, 2026. So the MC number is optional here, and
  nothing depends on it alone.
- **New USDOT numbers can have letters after them.** Motus shows letters for
  the types of registration a new registrant holds, such as B for a broker
  (91 FR 23144). They need not be on the truck. The check takes 1 to 9 digits
  and then any capital letters, and compares only the digits. It does not know
  which letters FMCSA uses. The letters show a type of registration, not that
  it is active. Those that were shown come back in `details["shown"]`.

`check_company` takes the role, the USDOT number and, if the booking has one,
the docket number.

| What is compared | With which evidence |
|---|---|
| USDOT number | Every kind you ask for |
| Role: carrier or broker | `authority`, `broker_authority`, `bond` |
| Docket number, if you name one | The authority for that role, and no other |

- **The booking names an MC number and the evidence has none.** Refused. The
  check cannot tell a company that has none from one that is holding it back.
  Ask for the field, or decide that the USDOT number is enough and leave the
  docket number out of the call.
- **A private carrier.** Ask for `insurer` only, and name no docket number.
- **A carrier that acts as a broker.** Being vouched for as a carrier does not
  count. Ask for the broker kinds, by the role it has on *this* load.
- **How numbers are written.** `MC 000000`, `MC-000000` and `MC000000` are the
  same, and so are numbers that differ only by leading zeros. A docket number
  without its letters is refused.
- **Freight forwarders** have no role here yet.
- **Types of authority are not compared.** Property, household goods and
  passenger authority differ. The role only says carrier or broker. Read
  `authority_type`, if it is shown.

What to put in a packet:

| Kind | Fields the check reads | Fields worth adding |
|---|---|---|
| `insurer` | `usdot` | whether the issuer is the insurer or its agent, type of cover (auto liability or cargo), limit, effective and end dates, the date a cancellation takes effect |
| `factor` | `usdot` | whether it buys all invoices or some, and where it wants payers to send money |
| `authority`, `broker_authority` | `usdot`, `role`, `docket` | `authority_type`, `usdot_status`, `out_of_service`, `authority_since`, `prior_revoked_usdot`, `source`, `looked_up` |
| `bond` | `usdot`, `role` | `form` (BMC-84 for a bond, BMC-85 for a trust fund), `available` and `as_of`, `cancel_effective`, bond number, provider |
| every kind | those you name in `need` | `bound_by` and `bound_on`: how and when the issuer tied this account to the company |

The check does not judge the added fields. Those that are shown come back in
`details["shown"]`. Active authority is not the whole of vetting. The USDOT
number's own status and an out-of-service order are separate from it, and new
authority or a recent change is a reason to ask.

**For a bond.** US rules ask a broker for $75,000 (49 CFR 387.307, not checked
against the rule text). Ask for the amount still available, and on what day. A
bond that has paid claims can be below $75,000 for a time before FMCSA
suspends the broker. The example shows only the full `amount`. That sum is
shared by everyone the broker owes. It says nothing about whether one invoice
gets paid.

**For an insurer.** A pass means "somebody we insure, now". It does not say
for what. The federal minimum for general freight is liability cover, not
cargo cover, and most freight has no federal cargo filing to look up. So a
cargo limit in the packet is the field a broker or shipper will want most.
One issuer can give an account one credential of each kind, so auto
liability and cargo from the same insurer share one statement for now. When
notice of cancellation goes out, do not just delete the credential: that
would say cover has already ended. Issue a new one whose end date is the day
the cancellation takes effect. For a required filing, that day comes from the
notice to FMCSA: form BMC-35 for insurance, BMC-36 for a bond. The 30 days
start when FMCSA receives it (49 CFR 387.313T, not checked against the rule
text). The credential must not say anything different from that filing.

**For a checker.** Cover has to last through delivery, not only at signing.
Run the check again as of the delivery, with `ledger_index`, and compare the
end date in the packet with the day the load is due.

### What `check_carrier` wants

For **every** kind you list, all of these, read from one numbered ledger:

- A credential of that kind for this account, from an issuer on your list.
- The carrier has accepted it.
- It has an end date, and the ledger's clock has not passed it.
- Its URI names the evidence, in this module's format.
- The issuer is not the carrier itself. The ledger lets an account issue
  itself a credential of any type, and marks it accepted at once.

An empty list of issuers is refused. So is a "latest" ledger that is more
than 60 seconds from this machine's clock, because a stuck server would go on
showing a credential that is gone.

`check_carrier` does **not** check that the credentials are about the same
company. `check_company` does. One
account can hold an insurer's credential for one USDOT number and an
authority's for another, and it passes `check_carrier`. We ran that once on
testnet, outside the example. Checking the USDOT field for every kind is what
catches it.

### The two gates

| | Permissioned Domain | Deposit authorization |
|---|---|---|
| Rule | Any **one** listed credential | **All** listed credentials, and exactly those |
| Checked by | `check_member`, off the ledger | The ledger, on each `Payment` in |
| Stops | Nothing by itself | Payments coming **in** |

Deposit authorization has gaps by design, listed on xrpl.org. An account at or
below the base reserve can still be sent up to 1 XRP by anyone. Money that the
account claims itself, such as an escrow it finishes, is not stopped.

Neither one answers "may this carrier take this load":

- The domain cannot ask for two proofs at once. In the example the carrier's
  authority is revoked and **it is still a member**, through its insurer.
- Deposit authorization guards payments *to* the broker. A broker pays its
  carriers, not the other way round, so this gate does little for a load. It
  could fit an account that takes deposits or refunds from carriers.

So use `check_company`. A pass is one input to the decision, not the decision.

Result codes for a payment to the closed account, from
`results/06_identity.json`:

| Attempt | Result |
|---|---|
| Carrier shows both credentials | `tesSUCCESS` |
| Carrier shows none | `tecNO_PERMISSION`. The ledger does not look them up |
| Carrier shows one of the two | `tecNO_PERMISSION` |
| Carrier shows both and one more | `tecNO_PERMISSION` |
| Outsider shows none | `tecNO_PERMISSION` |
| Outsider shows the carrier's credentials | `tecBAD_CREDENTIALS` |
| Carrier shows a deleted credential | `tecBAD_CREDENTIALS` |
| Outsider shows an expired credential | `tecEXPIRED`, and the ledger deletes that credential |

### The website link

xrpl.org describes a link that needs both sides:

1. The account's `Domain` field is exactly the host that serves the file.
2. `https://<host>/.well-known/xrp-ledger.toml` lists the account under
   `[[ACCOUNTS]]`.

`toml_text` writes the file. `verify_website` checks both sides from the
file's text and the host you fetched it from. It fetches nothing. The example
hosts nothing either: it writes the file to a temporary folder.

The check is strict. `https://carrier.example/` in the `Domain` field does
not match `carrier.example`. A file that names no network is refused, because
xrpl.org says to read that as the main network, and possibly others.

Python 3.9 has no TOML reader, so `read_toml` is a small one. It knows
sections, comments and one-line values. A file with an array, a backslash or
a multi-line string is refused, even if it is valid TOML.

### When the binding ends

The authority attester deletes its credential. The example reads the ledger
before the deletion and the ledger that holds it. The check passes in the
first and fails in the second.

`verify_signed_record` judges a signed record by the ledger **it was signed
in**. The tender signed before the deletion still passes, even after the whole
binding is gone. A record signed after the deletion is refused, though the
signature itself is good.

**A revocation does not reach everything.** These still passed afterwards:

| Still passes | Why | Who can end it |
|---|---|---|
| Domain membership | Another listed credential is enough | The other attester |
| The website link | It never depended on the authority | Only the carrier |
| The DID and profile | The same | Only the carrier |

So never treat the website or the profile as proof that a carrier is in good
standing. The attesters cannot take them down.

## What the ledger proves and what it does not

It proves:

- That these issuers vouched for this account, from when, until when.
- That a credential was or was not there in a given ledger. A saved
  screenshot cannot show that there was no revocation.
- That a record was signed while the account was vouched for.

It does not prove:

- **That the attester was right.** It proves who said it.
- **That the attester tied the account to the right company.** See "whose key
  is this" above. A credential issued to a thief's account passes.
- **That no other account claims the same USDOT number.** Ask the attester.
  The check cannot see it.
- **That an issuer is a real insurer.** You decide that, off the ledger, when
  you put its address on your list. This is the hard part.
- **That the caller controls the account.** Credentials are public. Anyone can
  point at one. Make the account sign something new:
  `tender.check_pickup`, or `handoff.sign_detached` over a fresh code.
- **Which company it is**, unless you use `check_company`, or check the USDOT
  field of every kind yourself. Without that, a pass only means "somebody we
  insure, and somebody with authority", and those can be two companies.
- **That the company was not sold.** See the first limit below.
- **What FMCSA's record says now.** Nothing here looks it up. The optional
  [`fmcsa`](fmcsa.md) module reads the public data and puts it next to this. An attester can be
  wrong, late or paid to lie. Look the company up at FMCSA before you rely on
  this. But do not trust the phone number or email there by itself: the FBI
  notice above says thieves change those too. Call a number you had before
  this load, or one from a second source such as the insurer. Treat contact
  details that changed recently as a warning.
- **That a broker will pay.** A bond is one sum for everyone the broker owes. It
  can be used up by others before you claim.

**Does it need a ledger?** With one attester, no. A lookup page on the
insurer's site does the same job.

| Step | What the ledger adds over a plain database |
|---|---|
| Credentials | Something, if several attesters who share no system take part. One place to look, and nobody owns the list |
| "Was it good when it signed?" | The most. The history is public and no attester can edit it later |
| Permissioned Domain | Nothing here. The broker's own list does more |
| Deposit authorization | The ledger enforces it, but it guards the wrong direction |
| Website link | Little. It proves one party holds the key and the site, not that the site is the carrier's |
| DID | Little. The website could serve the same profile |

### What is public

Every field, read from the objects in the example. Anyone can read them.

| `Credential` field | What it tells an outsider |
|---|---|
| `Subject`, `Issuer` | Which account is vouched for, and by whom |
| `CredentialType` | What for, in plain text |
| `Expiration` | Until when |
| `URI` | A fixed prefix and the packet root. Nothing readable |
| `Flags` | 65536 once accepted |
| `PreviousTxnID`, `PreviousTxnLgrSeq` | The transaction that last changed it, so also when it was accepted |
| `SubjectNode`, `IssuerNode`, `index`, `LedgerEntryType` | Bookkeeping |

| `DID` field | What it tells an outsider |
|---|---|
| `Account` | Which account |
| `URI` | The company's website, in plain text |
| `Data` | The hash of the public profile. It has no salt, on purpose |
| `Flags`, `OwnerNode`, `PreviousTxnID`, `PreviousTxnLgrSeq`, `index`, `LedgerEntryType` | Bookkeeping, and when it last changed |

- **No free text in a credential.** The type comes from a fixed list and the
  URI holds 32 bytes in hex. The code cannot tell a salted root from any other
  32 bytes, so always pass `Packet.root()`. An unsalted hash of a USDOT or
  MC number can be guessed.
- **The type gives away the role.** Anyone can see that an account is vouched
  for as a broker, or as both, and when a bond credential was deleted.
- **What you show can be passed on.** The numbers are public at FMCSA. What a
  shown field adds is the link between the number and this account, and whoever
  gets it can prove that link to others.
- **The website and DID fields can carry a name.** For a one-person company,
  the site's name may be the person's. Leave both out in that case.
- **A one-person carrier is a person.** A proven link between its USDOT number
  and an account is a link to that person's work history. It cannot be taken
  back.
- **Deleting removes the object, not the history.** Anyone can look up that an
  insurer dropped a carrier, and when. FMCSA already publishes the history of
  required filings. What is new here is the link to this account. The carrier
  should know this before it accepts a credential.

## Measured cost

Fees from the testnet run. Base fee 10 drops, 0.2 XRP reserve for each object.

| Step | Transactions | Fee (drops) |
|---|---|---|
| Set up a carrier: three credentials, issued and accepted | 6 | 60 |
| Set up a broker: authority and bond, issued and accepted | 4 | 40 |
| Website and DID, both optional | 2 | 20 |
| **Per load: `check_carrier` or `check_company`** | **0** | **0** |
| Per load, if broker and carrier co-sign a tender | 1 | 50 |
| Revoke one credential | 1 | 10 |
| Renew one credential: delete, issue, accept | 3 | 30 |
| Both gates, once per broker | 3 | 30 |

The renewal line is worked out from the fees above. The example does not run
a renewal. The whole example is 34 transactions and 380 drops.

Reserves are locked, not spent. The number of objects was read from the ledger.

| Account | Objects | Locked |
|---|---|---|
| Attester, credential not yet accepted | 1 | 0.2 XRP |
| Attester, credential accepted | 0 | 0 |
| Carrier, three credentials and a DID | 4 | 0.8 XRP |
| Broker, both gates | 2 | 0.4 XRP |

Each account also needs the 1 XRP base reserve.

## Limits and open questions

- **A quiet sale passes.** If a seller hands over the key along with the
  company, every check here still passes until an attester notices and deletes.
  That is why a factor is on the list: it sees a new bank account. Short end
  dates limit the damage. An attester that learns of a sale should delete its
  credential, and vouch again only after a new check.
- **A company that starts again looks new.** A carrier that was shut down can
  come back with a new USDOT number and a new account. Nothing here links the
  two. FMCSA has a rule for this (49 CFR 386.73, not checked against the rule
  text). A missing history is a reason to ask.
- **A stolen key keeps its credentials.** They then help the thief. The carrier
  should ask **every** attester to delete at once, not only one.
- **Will anyone issue?** This needs insurers and factors that agree to vouch
  in public. We found none that does today. Whether they may
  name a customer this way is a question for a lawyer.
- **Attesters must watch and act.** The check fails in the same ledger as the
  deletion. The deletion itself can be weeks behind the facts.
- **No bad marks.** The carrier has to accept a credential, and can delete one
  whenever it likes. We ran that once on testnet, outside the example. So
  credentials carry only good news, and a missing one is the warning.
- **One per type.** An issuer can give an account one credential of each type.
  An account that runs two USDOT numbers needs two accounts. A company that is
  both carrier and broker can use one, because the kinds differ.
- **A proposed federal rule covers similar ground.** On December 10, 2026 FMCSA
  proposed that brokers give shippers the carrier's USDOT number and the
  vehicles' VINs before pickup (91 FR 81062). It is a proposal, not law. See
  [tender](tender.md#a-proposed-federal-rule-on-the-same-problem).
- **Old evidence has no role.** `check_company` refuses an `authority` packet
  with no `role` field. The attester has to issue it again.
- **A public server can be a ledger or two behind.** For a few seconds the
  latest ledger it shows can be from before a deletion. Name a ledger index if
  that matters.
- **Old records need a server with history.** `verify_signed_record` reads the
  ledger the record was signed in. A server that dropped it cannot answer, and
  the check refuses.
- **Same ledger, no answer.** A record signed in the very ledger where a
  credential was accepted or deleted is refused. The check does not work out
  which came first inside that ledger.
- **A delegate can change the `Domain` field.** If the carrier grants
  `AccountDomainSet`, that other account can name a site in the carrier's
  name. `verify_website` does not see who set it. The same goes for an attester
  that grants `CredentialCreate`: the credential does not show that a delegate
  issued it. We ran that once on testnet, outside the example.
- **Only the carrier's own stamp counts.** `verify_signed_record` takes a stamp
  by the carrier or its own stamp inside a Batch. It refuses any other type of
  transaction, and the stamp of a set of offline signatures, because any
  account may send that one. For such a set, use
  `handoff.verify_detached_bundle` with the carrier among the expected
  accounts, and then `check_carrier` for the stamp's ledger and the one before.
- **A domain's owner.** The ledger's permissioned exchange lets the owner in
  with no credential. `check_member` says no. We ran that once on testnet.
- **A bug in xrpl-py 4.5.0.** `Payment(credential_ids=...)` is written with the
  field name `CredentialIds`. The ledger's name is `CredentialIDs`, so signing
  raises `KeyError`. `pay_with_credentials` works around it. xrpl-py also stops
  a URI at 256 hex characters, which is 128 bytes. The ledger allows 256 bytes.

## Functions

Every public function not named above. A name ending in `=` has a default.

| Function | What it does |
|---|---|
| `usdot_number(value)` | The digits of a USDOT number as an integer, without the letters that may follow, or None if the value is not one. |
| `evidence_uri(root)` | The URI of a credential, as the hex the ledger stores. |
| `evidence_root(credential)` | The packet root in a credential's URI, or None if the URI is not in this module's form. |
| `moment_at(client, ledger_index)` | Fix the ledger a check will read. |
| `ledger_object(client, ledger_index, which)` | One ledger object, or None if that ledger does not hold it. |
| `credential_id_hex(subject, issuer, type_hex)` | XLS-70 3.1.1: the ID of a Credential comes from its subject, issuer and type. |
| `credential_id(subject, issuer, kind)` | The ledger ID of a credential. |
| `read_credential(client, subject, issuer, kind, ledger_index=)` | A Credential object as the ledger holds it, or None. |
| `read_did(client, account, ledger_index=)` | An account's DID object as the ledger holds it, or None. |
| `public_fields(node)` | Every field of a ledger object, the way any outsider can read it. |
| `delete_credential(client, wallet, subject, issuer, kind)` | End a credential. |
| `check_credential(client, carrier, kind, trusted, ledger_index=)` | Check that an issuer on your own list vouches for an account. |
| `check_company(client, account, role, usdot, trusted, shown, *, docket=, need=, ledger_index=)` | Check that an account is vouched for as the company on the booking. |
| `create_domain(client, owner, accepted)` | Make a Permissioned Domain from (issuer, kind) pairs, 1 to 10 of them. |
| `require_credentials(client, wallet, accepted)` | Close an account to payments, except from senders that show exactly these credentials, 1 to 8 (issuer, kind) pairs. |
| `set_website(client, wallet, site)` | The account names its website in its Domain field. |
| `set_profile(client, wallet, site, profile)` | Set the account's DID: a link to a public company profile on its website, and the hash of that profile. |
| `delete_profile(client, wallet)` | Delete the account's DID. |
| `verify_profile(client, account, site, profile, ledger_index=)` | Check that the account's DID points to the profile on this site, and that `profile`, as you fetched it, is the one the DID names. |

## How to run

```
python examples/06_identity.py                     # testnet, about six minutes
python -m unittest discover -s tests               # offline tests
```

In your own code:

```python
from xrpl_logistics import identity

# The insurer, and then the carrier
identity.issue_credential(client, insurer, carrier.address, "insurer", expires, evidence.root())
identity.accept_credential(client, carrier, insurer.address, "insurer")

# The broker. The list is its own, never the carrier's.
trusted = {"insurer": [insurer.address], "authority": [authority.address]}

# For each kind the carrier sends shown[kind], made with disclose(["usdot"]) on
# that packet, or disclose(["usdot", "role", "docket"]) for the authority. Add
# "bound_by" to each: how the issuer tied this account to the company.
verdict = identity.check_company(client, carrier.address, "carrier", booked_usdot, trusted,
                                 shown, docket="MC 000000", need=("bound_by",))
verdict.ok, verdict.reason

# The other way round: the carrier, or the shipper, checks the broker
identity.check_company(client, broker.address, "broker", broker_usdot,
                       {"broker_authority": [authority.address], "bond": [surety.address]},
                       broker_shown, docket="MC 000002")

# Later: was it vouched for when it signed?
identity.verify_signed_record(client, stamp_hash, tender_root, carrier.address, trusted,
                              expected_kind="tender", expected_ref=ref)
```
