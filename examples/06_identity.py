"""
Who is this carrier, and may it take this load, on an XRPL test network.

  1. An insurer, an authority checker and a factor vouch for a carrier's
     account. A broker checks all three against its own list of issuers.
  2. Two gates: a Permissioned Domain, and a broker account that takes
     payments only from senders that show the right credentials.
  3. The account and a website name each other. The site is not real: its
     file is written to a temporary folder and read back.
  4. A DID points to a made-up public company profile.
  5. Everything an outsider can read in those ledger objects.
  6. Broker and carrier co-sign a tender while the credentials are good.
  7. The authority is revoked. The checks fail in that same ledger, the
     record signed before it still verifies, and some things do not notice.
  8. The rest of the binding is taken apart.
  9. A credential that nobody cancels runs out by itself.
 10. The same check the other way round: the carrier checks the broker, by
     its authority and its bond. Then the bond is cancelled.

Every name, number and document in here is fake.

Usage:  python examples/06_identity.py            (testnet)
        python examples/06_identity.py devnet
"""
import os
import re
import secrets
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.requests import AccountInfo  # noqa: E402

from xrpl_logistics import handoff, identity, stamp  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    Run, ask_patiently, connect, fetch_tx, ledger_time, make_wallets, wait_until,
)
from xrpl_logistics.record import Packet, Verdict, verify_disclosure  # noqa: E402

SITE = "example-carrier.example"        # .example can never be a real site
USDOT, DOCKET = "0000000", "MC 000000"
BROKER_USDOT, BROKER_DOCKET = "0000002", "MC 000002"
PROFILE = {"name": "Example Carrier LLC", "usdot": USDOT, "equipment": ["dry van"],
           "note": "Made-up company. Test data only."}
ONE_XRP = 1_000_000


def evidence():
    """What each attester saw. Each packet stays with the attester and the carrier."""
    return {
        "insurer": Packet({"usdot": USDOT, "carrier": "Example Carrier LLC",
                           "insurer": "Example Insurance Co", "policy": "TEST-POLICY-0001"}),
        "authority": Packet({"usdot": USDOT, "role": "carrier", "docket": DOCKET,
                             "status": "active",
                             "source": "a made-up copy of the public record"}),
        "factor": Packet({"usdot": USDOT, "paid_since": "2026-03",
                          "bank_account_changed": False}),
        "broker_authority": Packet({"usdot": BROKER_USDOT, "role": "broker",
                                    "docket": BROKER_DOCKET, "status": "active",
                                    "source": "a made-up copy of the public record"}),
        "bond": Packet({"usdot": BROKER_USDOT, "role": "broker", "form": "BMC-84",
                        "amount": {"amount": "75000.00", "currency": "USD"},
                        "bond_number": "TEST-BOND-0001"}),
    }


def show(packets, kinds):
    """What an account sends to whoever checks it: a few fields of each packet, no more."""
    fields = {"authority": ["usdot", "role", "docket"],
              "broker_authority": ["usdot", "role", "docket"],
              "bond": ["usdot", "role", "form", "amount"]}
    return {kind: packets[kind].disclose(fields.get(kind, ["usdot"])) for kind in kinds}


class Desk:
    """The things every section needs: the client, the recorder and the wallets."""

    def __init__(self, client, run, wallets):
        self.client, self.run, self.codes, self.objects = client, run, {}, {}
        self.carrier, self.broker, self.outsider = (
            wallets[role] for role in ("carrier", "broker", "outsider"))
        self.issuers = {kind: wallets[kind] for kind in identity.ROLE_KINDS["carrier"]}
        self.surety = wallets["surety"]
        # The broker's own list. It never comes from the carrier.
        self.trusted = {kind: [wallet.address] for kind, wallet in self.issuers.items()}

    def turned_away(self, name, step, code, action):
        """Run a payment the ledger must refuse with exactly this code, and record it."""
        try:
            action()
        except RuntimeError as error:
            found = re.search(r"failed: (\w+) \((\w+)\)", str(error))
            if not found or found.group(1) != code:
                raise
            self.codes[name] = code
            result = self.run.step(step, fetch_tx(self.client, found.group(2)))
            self.run.check(name, Verdict(False, code), expect=False)
            return result
        raise SystemExit(f"FAILED: {name!r} was accepted")

    def owns(self, when, wallet, ledger_index):
        """Keep how many reserve-bearing objects an account owns, as of one ledger."""
        info = ask_patiently(self.client, AccountInfo(account=wallet.address,
                                                      ledger_index=ledger_index), "lgrNotFound")
        self.objects[when] = info["account_data"]["OwnerCount"]

    def settle(self, result):
        """Wait until every public server should have the ledger that holds this result."""
        wait_until(self.client, result["tx_json"]["date"] + 10)


def vouching(desk, packets):
    """Section 1. Returns the index of the ledger in which all three credentials are good."""
    client, run, carrier, outsider = desk.client, desk.run, desk.carrier, desk.outsider
    print("\n1. Three attesters vouch for the carrier")
    expires = ledger_time(client) + 90 * 86400
    for kind, issuer in desk.issuers.items():
        issued = run.step(f"{kind} issues a credential", identity.issue_credential(
            client, issuer, carrier.address, kind, expires, packets[kind].root()))
        if kind == "insurer":
            desk.owns("insurer, credential not yet accepted", issuer, issued["ledger_index"])
            run.check("the insurer's credential, before the carrier accepts it",
                      identity.check_credential(client, carrier.address, kind, desk.trusted[kind],
                                                issued["ledger_index"]), expect=False)
        taken = run.step(f"carrier accepts from the {kind}", identity.accept_credential(
            client, carrier, issuer.address, kind))
        if kind == "insurer":
            desk.owns("insurer, credential accepted", issuer, taken["ledger_index"])
        run.check(f"vouched for by the {kind}", identity.check_credential(
            client, carrier.address, kind, desk.trusted[kind], taken["ledger_index"]))
    desk.settle(taken)
    vouched = identity.check_carrier(client, carrier.address, desk.trusted)
    run.check("all three, right now", vouched)

    # A credential says "somebody we insure". The USDOT number behind it comes
    # from the carrier, and is checked against the root the attester signed for.
    # Check it for every kind: one account can be vouched for as two companies.
    for kind in desk.issuers:
        root = vouched.details["credentials"][kind]["evidence_root"]
        shown = verify_disclosure(root, packets[kind].disclose(["usdot"]))
        run.check(f"the USDOT number, against the evidence of the {kind}",
                  Verdict(shown.ok and shown.details["fields"] == {"usdot": USDOT}, shown.reason))

    # The same in one call, with the MC number and the role as well.
    def company(name, expect, usdot=USDOT, docket=DOCKET):
        run.check(name, identity.check_company(
            client, carrier.address, "carrier", usdot, desk.trusted, show(packets, desk.issuers),
            docket=docket), expect=expect)

    company("the carrier on the booking, by USDOT and MC number", True)
    company("a booking with another USDOT number", False, usdot="0000001")
    company("a booking with another MC number", False, docket="MC 000001")
    run.check("the same number, against evidence it was not in",
              verify_disclosure(root, packets["insurer"].disclose(["usdot"])), expect=False)

    # Anyone can issue a credential of any type, to itself too, and one an
    # account issues to itself needs no accepting. Only the list of issuers helps.
    own = run.step("outsider vouches for itself", identity.issue_credential(
        client, outsider, outsider.address, "insurer", expires, packets["insurer"].root()))
    here = own["ledger_index"]
    run.check("an outsider that vouches for itself", identity.check_credential(
        client, outsider.address, "insurer", desk.trusted["insurer"], here), expect=False)
    run.check("the same outsider, on a list that names it", identity.check_credential(
        client, outsider.address, "insurer", [outsider.address], here), expect=False)
    run.check("the carrier, for a broker that trusts another insurer", identity.check_credential(
        client, carrier.address, "insurer", [outsider.address], here), expect=False)
    run.check("the carrier, for a broker with an empty list", identity.check_credential(
        client, carrier.address, "insurer", [], here), expect=False)


def gates(desk):
    """Section 2. Returns the domain's ID and the IDs of the two credentials the gates want."""
    client, run, carrier, outsider = desk.client, desk.run, desk.carrier, desk.outsider
    broker = desk.broker
    print("\n2. Two gates")
    wanted = [(desk.issuers[kind].address, kind) for kind in ("insurer", "authority")]
    domain = run.step("broker makes a Permissioned Domain",
                      identity.create_domain(client, broker, wanted))
    domain_id, here = domain["domain_id"], domain["ledger_index"]
    run.check("the carrier is a member of the domain", identity.check_member(
        client, carrier.address, domain_id, broker.address, here))
    run.check("the outsider as a member", identity.check_member(
        client, outsider.address, domain_id, broker.address, here), expect=False)
    run.check("the domain, taken for the outsider's own", identity.check_member(
        client, carrier.address, domain_id, outsider.address, here), expect=False)

    locked = identity.require_credentials(client, broker, wanted)
    run.step("broker lists credentials it wants", locked[0])
    run.step("broker closes its account to others", locked[1])
    desk.owns("broker, with both gates", broker, locked[1]["ledger_index"])
    ids = [identity.credential_id(carrier.address, *pair) for pair in wanted]

    def pay(sender, shown):
        return identity.pay_with_credentials(client, sender, broker.address, ONE_XRP, shown)

    run.step("carrier pays, showing both", pay(carrier, ids))
    desk.codes["the carrier pays, showing both credentials"] = "tesSUCCESS"
    desk.turned_away("the carrier pays and shows no credential",
                     "carrier pays, showing none", "tecNO_PERMISSION", lambda: pay(carrier, []))
    desk.turned_away("the carrier pays and shows one of the two",
                     "carrier pays, showing one", "tecNO_PERMISSION", lambda: pay(carrier, ids[:1]))
    extra = identity.credential_id(carrier.address, desk.issuers["factor"].address, "factor")
    desk.turned_away("the carrier pays and shows one too many",
                     "carrier pays, showing three", "tecNO_PERMISSION",
                     lambda: pay(carrier, ids + [extra]))
    desk.turned_away("the outsider pays with nothing to show",
                     "outsider pays, showing none", "tecNO_PERMISSION", lambda: pay(outsider, []))
    desk.turned_away("the outsider pays and shows the carrier's credentials",
                     "outsider pays with borrowed IDs", "tecBAD_CREDENTIALS",
                     lambda: pay(outsider, ids))
    return domain_id, ids


def website(desk, folder):
    """Section 3. Returns the text of the site's file."""
    client, run, carrier, outsider = desk.client, desk.run, desk.carrier, desk.outsider
    print("\n3. The account and a website name each other")
    path = os.path.join(folder, "xrp-ledger.toml")
    with open(path, "w") as f:
        f.write("# Test data. The site this file would sit on does not exist.\n"
                + identity.toml_text(carrier.address, run.network, "Example Carrier LLC"))
    with open(path) as f:
        toml = f.read()                 # a real checker fetches this from the site over HTTPS
    print("  the file the site would serve at /.well-known/xrp-ledger.toml:")
    print("".join(f"    {line}\n" for line in toml.splitlines()), end="")

    def linked(name, expect, account=carrier.address, site=SITE, text=toml):
        run.check(name, identity.verify_website(client, account, site, text, here), expect=expect)

    here = run.step("carrier names its website",
                    identity.set_website(client, carrier, SITE))["ledger_index"]
    linked("the account and the site name each other", True)
    linked("a file that lists another account", False,
           text=identity.toml_text(outsider.address, run.network, "Example Carrier LLC"))
    linked("a file that lists the account but names no network", False,
           text=re.sub(r"network = .*\n", "", toml))
    linked("the same file, served from www.", False, site="www." + SITE)
    linked("an account the file lists, that names no site", False, account=outsider.address,
           text=identity.toml_text(outsider.address, run.network, "Example Carrier LLC"))
    return toml


def profile(desk):
    """Section 4."""
    client, run, carrier = desk.client, desk.run, desk.carrier
    print("\n4. A DID points to a public company profile")
    here = run.step("carrier sets its DID",
                    identity.set_profile(client, carrier, SITE, PROFILE))["ledger_index"]
    desk.owns("carrier, with three credentials and a DID", carrier, here)
    run.check("the profile the DID names", identity.verify_profile(
        client, carrier.address, SITE, PROFILE, here))
    run.check("a profile with a changed USDOT number", identity.verify_profile(
        client, carrier.address, SITE, dict(PROFILE, usdot="0000001"), here), expect=False)
    return here


def in_public(desk, here):
    """Section 5. Returns every field of the two objects, as any outsider can read them."""
    print("\n5. What an outsider can read")
    carrier, insurer = desk.carrier.address, desk.issuers["insurer"].address
    seen = {
        "Credential": identity.public_fields(identity.read_credential(
            desk.client, carrier, insurer, "insurer", here)),
        "DID": identity.public_fields(identity.read_did(desk.client, carrier, here)),
    }
    for name, fields in seen.items():
        print(f"  {name}")
        for field, value in fields.items():
            print(f"    {field:18} {value}")
    return seen


def revocation(desk, domain_id, ids, toml):
    """Sections 6 to 8. Returns the facts of the co-signed tender."""
    client, run, carrier, broker = desk.client, desk.run, desk.carrier, desk.broker
    print("\n6. Broker and carrier co-sign a tender")
    ref = "load-" + secrets.token_hex(6)
    root = Packet({"load": "LOAD-TEST-0006", "carrier_usdot": USDOT,
                   "rate": {"amount": "1850.00", "currency": "USD"}}).root()
    tender = run.step("tender co-signed", handoff.cosign_batch(
        client, [broker, carrier], root, "tender", ref))
    run.check("the tender, co-signed by both", handoff.verify_cosign_batch(
        client, tender["hash"], root, [broker.address, carrier.address],
        expected_kind="tender", expected_ref=ref))
    signed = tender["inner"][tender["accounts"].index(carrier.address)]

    def record(name, expect, tx_hash=signed, the_root=root, the_ref=ref):
        run.check(name, identity.verify_signed_record(
            client, tx_hash, the_root, carrier.address, desk.trusted, expected_kind="tender",
            expected_ref=the_ref), expect=expect)

    def cancel(kind):
        """The attester deletes its credential: good one ledger earlier, and then not."""
        issuer = desk.issuers[kind]
        result = run.step(f"{kind} deletes its credential", identity.delete_credential(
            client, issuer, carrier.address, issuer.address, kind))
        for when, ledger, expect in (
                ("one ledger before the deletion", result["ledger_index"] - 1, True),
                ("in the ledger of the deletion", result["ledger_index"], False)):
            run.check(f"the {kind} credential, {when}", identity.check_credential(
                client, carrier.address, kind, desk.trusted[kind], ledger), expect=expect)
        return result

    record("the carrier was vouched for when it signed", True)

    print("\n7. The authority is revoked")
    revoked = cancel("authority")
    desk.settle(revoked)
    run.check("the carrier, right now", identity.check_carrier(
        client, carrier.address, desk.trusted), expect=False)
    desk.turned_away("the carrier pays and shows a deleted credential",
                     "carrier pays, one ID deleted", "tecBAD_CREDENTIALS",
                     lambda: identity.pay_with_credentials(
                         client, carrier, broker.address, ONE_XRP, ids))
    record("the tender signed before the deletion", True)

    later_ref = "load-" + secrets.token_hex(6)
    later_root = Packet({"load": "LOAD-TEST-0007"}).root()
    later = run.step("carrier signs one more record", stamp.stamp(
        client, carrier, later_root, "tender", later_ref))
    here = later["ledger_index"]
    run.check("that record, as a signature alone", stamp.verify_stamp(
        client, later["hash"], later_root, carrier.address, expected_kind="tender",
        expected_ref=later_ref))
    record("that record, signed after the deletion", False, later["hash"], later_root, later_ref)

    print("  What did not notice the revocation:")
    run.check("a gap: still a member of the domain", identity.check_member(
        client, carrier.address, domain_id, broker.address, here))
    run.check("a gap: the website link still holds", identity.verify_website(
        client, carrier.address, SITE, toml, here))
    run.check("a gap: the DID still names the profile", identity.verify_profile(
        client, carrier.address, SITE, PROFILE, here))

    print("\n8. The rest of the binding is taken apart")
    cancelled = cancel("insurer")
    run.check("a member of the domain, with both credentials gone", identity.check_member(
        client, carrier.address, domain_id, broker.address, cancelled["ledger_index"]),
              expect=False)
    cancel("factor")
    run.step("carrier takes its website off", identity.set_website(client, carrier, None))
    gone = run.step("carrier deletes its DID", identity.delete_profile(client, carrier))
    here = gone["ledger_index"]
    run.check("the website link, with one side gone", identity.verify_website(
        client, carrier.address, SITE, toml, here), expect=False)
    run.check("the profile, with the DID gone", identity.verify_profile(
        client, carrier.address, SITE, PROFILE, here), expect=False)
    desk.owns("carrier, with everything taken apart", carrier, here)
    record("the first tender, with nothing left of the binding", True)
    return {"tender_ref": ref, "tender_root": root, "tender_ledger": tender["ledger_index"],
            "authority_deleted_in_ledger": revoked["ledger_index"]}


def running_out(desk, packets):
    """Section 9."""
    client, run, outsider = desk.client, desk.run, desk.outsider
    print("\n9. A credential runs out by itself")
    insurer = desk.issuers["insurer"]
    expires = ledger_time(client) + 30
    run.step("insurer vouches for 30 seconds", identity.issue_credential(
        client, insurer, outsider.address, "insurer", expires, packets["insurer"].root()))
    short = run.step("outsider accepts it", identity.accept_credential(
        client, outsider, insurer.address, "insurer"))

    def vouched(name, expect, ledger):
        run.check(name, identity.check_credential(client, outsider.address, "insurer",
                                                  desk.trusted["insurer"], ledger), expect=expect)

    vouched("the short credential, in time", True, short["ledger_index"])
    wait_until(client, expires + 10)
    vouched("the short credential, after its end date", False, "validated")
    late = desk.turned_away(
        "a payment that shows an expired credential", "outsider pays, credential expired",
        "tecEXPIRED", lambda: identity.pay_with_credentials(
            client, outsider, desk.broker.address, ONE_XRP,
            [identity.credential_id(outsider.address, insurer.address, "insurer")]))
    vouched("the short credential, swept away by that failed payment", False,
            late["ledger_index"])


def broker_checked(desk, packets):
    """Section 10. The carrier checks the broker, from its own list of issuers."""
    client, run, broker = desk.client, desk.run, desk.broker
    print("\n10. The carrier checks the broker")
    attesters = {"broker_authority": desk.issuers["authority"], "bond": desk.surety}
    trusted = {kind: [wallet.address] for kind, wallet in attesters.items()}
    expires = ledger_time(client) + 90 * 86400
    for kind, issuer in attesters.items():
        run.step(f"{kind} credential issued to the broker", identity.issue_credential(
            client, issuer, broker.address, kind, expires, packets[kind].root()))
        here = run.step(f"broker accepts the {kind} credential", identity.accept_credential(
            client, broker, issuer.address, kind))["ledger_index"]
    shown = show(packets, attesters)

    def company(name, expect, usdot=BROKER_USDOT, docket=BROKER_DOCKET, what=shown):
        verdict = identity.check_company(client, broker.address, "broker", usdot, trusted, what,
                                         docket=docket, ledger_index=here)
        run.check(name, verdict, expect=expect)
        return verdict

    good = company("the broker on the rate confirmation, by USDOT and MC number", True)
    print(f"  the bond, as the surety saw it: {good.details['shown']['bond']['amount']}")
    company("the broker, taken for the carrier's company", False, usdot=USDOT)
    company("the broker, with the carrier's MC number", False, docket=DOCKET)
    company("the broker, showing nothing of its bond", False,
            what={"broker_authority": shown["broker_authority"]})

    here = run.step("surety deletes the bond credential", identity.delete_credential(
        client, desk.surety, broker.address, desk.surety.address, "bond"))["ledger_index"]
    company("the broker, in the ledger where its bond credential ends", False)


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making seven wallets from one faucet call...")
    roles = ("carrier", "broker", "outsider", *identity.ROLE_KINDS["carrier"], "surety")
    wallets = dict(zip(roles, make_wallets(client, len(roles), xrp_each=8)))
    for role, wallet in wallets.items():
        print(f"  {role:10} {wallet.address}")

    desk, packets = Desk(client, run, wallets), evidence()
    vouching(desk, packets)
    domain_id, ids = gates(desk)
    with tempfile.TemporaryDirectory() as folder:
        toml = website(desk, folder)
    seen = in_public(desk, profile(desk))
    facts = revocation(desk, domain_id, ids, toml)
    running_out(desk, packets)
    broker_checked(desk, packets)

    print("\nSteps")
    run.table()
    path = run.save("06_identity" if network == "testnet" else "06_identity_" + network, {
        "note": "Every name, number and document in this run is fake.",
        "wallets": {role: wallet.address for role, wallet in wallets.items()},
        "domain_id": domain_id, **facts, "result_codes": desk.codes,
        "objects_owned": desk.objects, "public_fields": seen})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
