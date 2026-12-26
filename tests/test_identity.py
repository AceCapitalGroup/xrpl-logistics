"""
Offline tests for identity.py. No network: the ledger is a pretend one.

    python -m unittest discover -s tests

The ledger's own refusals are proven by examples/06_identity.py, on testnet.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.clients import JsonRpcClient  # noqa: E402
from xrpl.core import keypairs  # noqa: E402
from xrpl.core.binarycodec import encode_for_signing  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import identity, net, stamp  # noqa: E402
from xrpl_logistics.record import Packet, Verdict, canonical  # noqa: E402

CARRIER, INSURER, AUTHORITY, OUTSIDER = (Wallet.create().address for _ in range(4))
OWNER = Wallet.create()
CLIENT = JsonRpcClient(net.NETWORKS["testnet"]["url"])      # never asked for anything
ROOT, DOMAIN_ID, TX = "ab" * 32, "CD" * 32, "EF" * 32
SITE = "example-carrier.example"
TOML = identity.toml_text(CARRIER, "testnet", "Example Carrier LLC")
PROFILE = {"name": "Example Carrier LLC", "usdot": "0000000"}
NOW = 1000                              # the pretend ledger's latest index
CLOSED = 850000000                      # and its close time


def credential(issuer=INSURER, kind="insurer", subject=CARRIER, **changed):
    """A good Credential object, with some fields changed. None takes a field out."""
    node = {"LedgerEntryType": "Credential", "Flags": identity.LSF_ACCEPTED, "Subject": subject,
            "Issuer": issuer, "CredentialType": identity._type_hex(kind),
            "Expiration": CLOSED + 100, "URI": identity.evidence_uri(ROOT),
            "PreviousTxnLgrSeq": 900, "index": identity.credential_id(subject, issuer, kind)}
    node.update(changed)
    return {key: value for key, value in node.items() if value is not None}


def domain(*pairs, owner=OWNER.address):
    return {"LedgerEntryType": "PermissionedDomain", "Owner": owner, "index": DOMAIN_ID,
            "AcceptedCredentials": [{"Credential": {
                "Issuer": issuer, "CredentialType": identity._type_hex(kind)}}
                for issuer, kind in pairs]}


class PretendLedger(unittest.TestCase):
    """Answers identity.py's questions from self.objects, for any ledger from `starts` on."""

    def setUp(self):
        self.objects, self.closed, self.asked = {}, CLOSED, []
        for name, value in (("ask_patiently", self.answer), ("ripple_now", lambda: CLOSED + 5)):
            patch = mock.patch.object(identity, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, *nodes):
        self.objects = {node["index"]: node for node in nodes}

    def answer(self, client, request, not_yet):
        index = NOW if request.ledger_index == "validated" else request.ledger_index
        if type(request).__name__ == "Ledger":
            return {"validated": True, "ledger_index": index, "ledger": {"close_time": self.closed}}
        self.asked.append(index)
        key = request.index or request.did or request.account_root
        if key not in self.objects:
            raise LookupError("entryNotFound")
        return {"validated": True, "node": self.objects[key]}

    def refused(self, verdict, words):
        self.assertFalse(verdict.ok, verdict.reason)
        self.assertIn(words, verdict.reason)


class CredentialTest(PretendLedger):

    def check(self, trusted=(INSURER,), carrier=CARRIER):
        return identity.check_credential(CLIENT, carrier, "insurer", trusted)

    def test_the_id_is_the_one_in_the_xls_70_example(self):
        self.assertEqual(
            identity.credential_id_hex("rKW2pf6kpc6jPULbfKtozdm1jxBRCQ2NtN",
                                    "rJbrMBUWTVD2h7zijckhWcPePPUAxk93CA", "4B5943"),
            "2C6E4F623D6E03D7A62AF39671D35F28ADB2969630964A7F8BB86344D6655AA9")

    def test_a_good_credential_passes_and_names_its_evidence(self):
        self.put(credential())
        verdict = self.check()
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertEqual(verdict.details["credentials"]["insurer"]["evidence_root"], ROOT)
        self.assertEqual(set(self.asked), {NOW})        # one numbered ledger, not "validated"

    def test_bad_credentials_are_refused(self):
        for words, changed in (
                ("not accepted", {"Flags": 0}),
                ("expired", {"Expiration": CLOSED - 1}),
                ("no end date", {"Expiration": None}),
                ("does not name the evidence", {"URI": None}),
                ("does not name the evidence", {"URI": "https://x.example".encode().hex()}),
                ("some other object", {"Issuer": OUTSIDER}),
                ("some other object", {"Subject": OUTSIDER}),
                ("some other object", {"CredentialType": identity._type_hex("factor")}),
                ("some other object", {"LedgerEntryType": "Check"})):
            with self.subTest(words, changed=changed):
                self.put(credential(**changed))
                self.refused(self.check(), words)

    def test_the_end_date_itself_is_still_good(self):       # the ledger's rule: later, not equal
        self.put(credential(Expiration=CLOSED))
        self.assertTrue(self.check().ok)

    def test_only_issuers_on_the_list_count(self):
        self.put(credential(issuer=OUTSIDER))
        self.refused(self.check(), "no such credential")
        self.refused(self.check(trusted=[]), "the list of trusted issuers is empty")
        self.assertTrue(self.check(trusted=[INSURER, OUTSIDER]).ok)

    def test_an_account_cannot_vouch_for_itself(self):
        self.put(credential(issuer=OUTSIDER, subject=OUTSIDER))
        self.refused(self.check(trusted=[OUTSIDER], carrier=OUTSIDER), "vouch for itself")

    def test_malformed_arguments_raise(self):
        for call in (lambda: self.check(trusted=INSURER),           # a string, not a list
                     lambda: self.check(trusted=["not an address"]),
                     lambda: self.check(carrier=None),
                     lambda: identity.check_credential(CLIENT, CARRIER, "safe", [INSURER])):
            with self.assertRaises(ValueError):
                call()

    def test_a_stuck_or_silent_server_is_refused(self):
        self.put(credential())
        self.closed = CLOSED - 600
        self.refused(self.check(), "seconds apart")
        self.refused(identity.check_credential(CLIENT, CARRIER, "insurer", [INSURER], "closed"),
                     "seconds apart")
        self.assertTrue(identity.check_credential(CLIENT, CARRIER, "insurer", [INSURER], 950).ok)
        with mock.patch.object(identity, "ask_patiently", side_effect=LookupError("lgrNotFound")):
            self.refused(self.check(), "could not be read")

    def test_every_kind_asked_for_is_needed(self):
        trusted = {"insurer": [INSURER], "authority": [AUTHORITY]}
        self.put(credential())
        self.refused(identity.check_carrier(CLIENT, CARRIER, trusted), "no good authority")
        self.put(credential(), credential(AUTHORITY, "authority"))
        self.assertTrue(identity.check_carrier(CLIENT, CARRIER, trusted).ok)
        self.refused(identity.check_carrier(CLIENT, CARRIER, {}), "no kind of credential")


class CompanyTest(PretendLedger):
    """check_company: are all the credentials about the company on the booking, in this role."""

    USDOT, MC = "0000000", "MC 000000"
    BROKER_KINDS = {"broker_authority": [AUTHORITY], "bond": [INSURER]}
    CARRIER_KINDS = {"authority": [AUTHORITY], "insurer": [INSURER]}

    def company(self, trusted, role, **changed):
        """Put one good credential on the ledger for each kind. Returns what the account shows."""
        shown, nodes = {}, []
        for kind, (issuer,) in trusted.items():
            fields = {"usdot": self.USDOT, "role": role, "docket": self.MC, "seen": "x"}
            fields.update(changed.get(kind, {}))
            packet = Packet({name: value for name, value in fields.items() if value is not None})
            nodes.append(credential(issuer, kind, URI=identity.evidence_uri(packet.root())))
            shown[kind] = packet.disclose([name for name in packet.fields if name != "seen"])
        self.put(*nodes)
        return shown

    def check(self, role, trusted, shown, usdot=USDOT, docket=MC, **more):
        return identity.check_company(CLIENT, CARRIER, role, usdot, trusted, shown, docket=docket,
                                      **more)

    def broker(self, docket=MC, **changed):
        shown = self.company(self.BROKER_KINDS, "broker", **changed)
        return self.check("broker", self.BROKER_KINDS, shown, docket=docket)

    def test_a_carrier_and_a_broker_pass_the_same_check(self):
        for role, trusted in (("carrier", self.CARRIER_KINDS), ("broker", self.BROKER_KINDS)):
            verdict = self.check(role, trusted, self.company(trusted, role))
            self.assertTrue(verdict.ok, verdict.reason)
            self.assertIn(f"USDOT number 0000000 and MC 000000, as a {role}", verdict.reason)
            self.assertEqual(set(verdict.details["shown"]), set(trusted))
            self.assertEqual(verdict.details["account"], CARRIER)
        self.assertEqual(set(self.asked), {NOW})

    def test_every_kind_must_name_the_usdot_number_on_the_booking(self):
        for kind in self.BROKER_KINDS:
            self.refused(self.broker(**{kind: {"usdot": "0000001"}}),
                         f"the {kind} evidence is about USDOT number 0000001, not 0000000")
            for bad in (None, 0, "USDOT 0000000", ""):
                self.refused(self.broker(**{kind: {"usdot": bad}}), "shows no USDOT number")

    def test_authority_in_the_other_role_does_not_count(self):
        self.refused(self.broker(broker_authority={"role": "carrier"}),
                     "is about a carrier, not a broker")
        self.refused(self.broker(bond={"role": None}), "does not say whether")
        shown = self.company(self.CARRIER_KINDS, "carrier", authority={"role": "broker"})
        self.refused(self.check("carrier", self.CARRIER_KINDS, shown),
                     "is about a broker, not a carrier")

    def test_the_docket_number_is_compared_with_the_authority_only(self):
        self.refused(self.broker(broker_authority={"docket": "MC 000001"}),
                     "the broker_authority evidence is about MC 000001, not MC 000000")
        self.refused(self.broker(broker_authority={"docket": "FF 000000"}), "is about FF 000000")
        self.assertTrue(self.broker(bond={"docket": "MC 000001"}).ok)

    def test_a_docket_number_on_the_booking_and_none_in_the_evidence(self):
        for missing in (None, "", 0, "000000"):
            self.refused(self.broker(broker_authority={"docket": missing}),
                         "the booking names MC 000000, and the broker_authority evidence shows no")

    def test_a_booking_without_a_docket_number(self):
        self.assertTrue(self.broker(docket=None).ok)
        self.assertTrue(self.broker(docket=None, broker_authority={"docket": None}).ok)

    def test_a_private_carrier_is_checked_by_usdot_number_alone(self):
        trusted = {"insurer": [INSURER]}
        shown = self.company(trusted, "carrier", insurer={"docket": None, "role": None})
        verdict = self.check("carrier", trusted, shown, docket=None)
        self.assertTrue(verdict.ok, verdict.reason)
        with self.assertRaisesRegex(ValueError, "that kind was not asked for"):
            self.check("carrier", trusted, shown)

    def test_ways_of_writing_a_number(self):
        for docket in ("MC-000000", "MC000000", "MC 0"):
            self.assertTrue(self.broker(docket=docket).ok, docket)
        for docket in ("000000", "mc 000000", "MC", "MC 00000A", "MC  000000", "MC 000000\n", 0):
            with self.assertRaisesRegex(ValueError, "not a docket number"):
                self.broker(docket=docket)
        for usdot in ("", "USDOT 0", "0000000-B", "0000000b", "B", "0000000B1", "0000000 B",
                      "0000000B\n", "0000000000", "\u0660", 0, None):
            with self.assertRaisesRegex(ValueError, "not a USDOT number"):
                self.check("broker", self.BROKER_KINDS, {}, usdot=usdot)

    def test_letters_after_a_usdot_number_are_ignored(self):
        """0000012, 0000012C and 0000012CF are the same company. Other digits are not."""
        for booked in ("0000012", "0000012C", "0000012CF"):
            for held in ("0000012", "0000012C", "0000012CF"):
                shown = self.company(self.CARRIER_KINDS, "carrier", insurer={"usdot": held},
                                     authority={"usdot": held})
                verdict = self.check("carrier", self.CARRIER_KINDS, shown, usdot=booked)
                self.assertTrue(verdict.ok, verdict.reason)
                self.assertEqual(verdict.details["shown"]["insurer"]["usdot"], held)
        self.refused(self.check("carrier", self.CARRIER_KINDS, shown, usdot="0000013CF"),
                     "is about USDOT number 0000012CF, not 0000013CF")

    def test_a_letter_does_not_stand_in_for_the_role(self):
        self.refused(self.broker(broker_authority={"usdot": "0000000B", "role": None}),
                     "does not say whether")

    def test_more_fields_can_be_asked_for(self):
        """`need`: how the issuer tied the account to the company, for example."""
        told = {"bound_by": "called the number on the policy file, account signed our code"}
        kinds = self.BROKER_KINDS
        shown = self.company(kinds, "broker", broker_authority=told, bond=told)
        verdict = self.check("broker", kinds, shown, need=("bound_by",))
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertEqual(verdict.details["shown"]["bond"]["bound_by"], told["bound_by"])
        for missing in ({}, {"bound_by": ""}):
            shown = self.company(kinds, "broker", broker_authority=told, bond=missing)
            self.refused(self.check("broker", kinds, shown, need=("bound_by",)),
                         "the bond evidence shows no bound_by")
            self.assertTrue(self.check("broker", kinds, shown).ok)
        with self.assertRaisesRegex(ValueError, "as a list"):
            self.check("broker", kinds, shown, need="bound_by")

    def test_what_the_account_shows_is_checked_against_the_ledger(self):
        shown = self.company(self.BROKER_KINDS, "broker")
        for bad in (None, {}, [], {"bond": shown["bond"]}):
            self.refused(self.check("broker", self.BROKER_KINDS, bad), "nothing was shown")
        for bad in (dict(shown, bond=shown["broker_authority"]), dict(shown, bond=None)):
            self.refused(self.check("broker", self.BROKER_KINDS, bad),
                         "the bond evidence was refused")
        self.put()
        self.refused(self.check("broker", self.BROKER_KINDS, shown), "no good broker_authority")

    def test_kinds_must_fit_the_role(self):
        for role, trusted in (("broker", self.CARRIER_KINDS), ("carrier", self.BROKER_KINDS)):
            with self.assertRaisesRegex(ValueError, "does not vouch for a " + role):
                self.check(role, trusted, {})
        with self.assertRaisesRegex(ValueError, "role must be one of"):
            self.check("shipper", self.CARRIER_KINDS, {})
        with self.assertRaisesRegex(ValueError, "does not vouch for a carrier"):
            identity.check_carrier(CLIENT, CARRIER, self.BROKER_KINDS)

    def test_every_kind_belongs_to_one_role(self):
        listed = [kind for kinds in identity.ROLE_KINDS.values() for kind in kinds]
        self.assertEqual(sorted(listed), sorted(identity.CREDENTIAL_TYPES))
        self.assertEqual(len(set(identity.CREDENTIAL_TYPES.values())), len(listed))


class SignedRecordTest(PretendLedger):

    def verify(self, stamped_in=950, stamp=None, **changed):
        if stamp is None:
            stamp = Verdict(True, "stamped", {"ledger_index": stamped_in, "close_time_iso": "then",
                                              "type": "AccountSet", "memo": {}})
        arguments = {"expected_kind": "tender", "expected_ref": "load-1", **changed}
        with mock.patch.object(identity, "verify_stamp", return_value=stamp) as self.stamp_check:
            return identity.verify_signed_record(CLIENT, TX, ROOT, CARRIER,
                                                 {"insurer": [INSURER]}, **arguments)

    def test_the_credentials_are_read_in_the_stamps_own_ledger(self):
        self.put(credential())
        self.assertTrue(self.verify().ok)
        self.assertEqual(set(self.asked), {950})
        self.assertEqual(self.stamp_check.call_args.args[1:], (TX, ROOT, CARRIER))
        self.assertEqual(self.stamp_check.call_args.kwargs,
                         {"expected_kind": "tender", "expected_ref": "load-1"})

    def test_what_is_refused(self):
        self.put(credential())
        self.refused(self.verify(stamp=Verdict(False, "a different root")), "a different root")
        self.refused(self.verify(stamped_in=900), "which came first")
        self.put()
        self.refused(self.verify(), "signed by the carrier, but no good insurer")

    def test_a_brokers_signature(self):
        self.put(credential(kind="bond"))
        found = Verdict(True, "", {"ledger_index": 950, "close_time_iso": "then",
                                   "type": "AccountSet", "memo": {}})
        with mock.patch.object(identity, "verify_stamp", return_value=found):
            def verify(**role):
                return identity.verify_signed_record(
                    CLIENT, TX, ROOT, CARRIER, {"bond": [INSURER]}, expected_kind="tender",
                    expected_ref="load-1", **role)

            self.assertIn("when the broker was vouched for by bond", verify(role="broker").reason)
            self.put()
            self.refused(verify(role="broker"), "signed by the broker, but no good bond")
            with self.assertRaisesRegex(ValueError, "does not vouch for a carrier"):
                verify()

    def test_only_the_carriers_own_stamp_counts(self):
        """The same memo, on transactions that do not say "the carrier signed this record"."""
        self.put(credential())

        def verify(words=None, bundle=None, **changed):
            memo = {"kind": "tender", "ref": "load-1", "root": ROOT, **(bundle or {})}
            tx = {"TransactionType": "AccountSet", "Account": CARRIER, "Fee": "10", "date": CLOSED,
                  "Memos": [{"Memo": {
                      "MemoType": (stamp.MEMO_TYPE_PREFIX + "tender").encode().hex(),
                      "MemoFormat": stamp.MEMO_FORMAT.encode().hex(),
                      "MemoData": canonical(memo).hex()}}], **changed}
            found = {"hash": TX, "validated": True, "ledger_index": 950, "tx_json": tx,
                     "meta": {"TransactionResult": "tesSUCCESS"}}
            with mock.patch.object(stamp, "fetch_tx", return_value=found):
                verdict = identity.verify_signed_record(
                    CLIENT, TX, ROOT, CARRIER, {"insurer": [INSURER]}, expected_kind="tender",
                    expected_ref="load-1")
            if words is None:
                self.assertTrue(verdict.ok, verdict.reason)
            else:
                self.refused(verdict, words)

        verify()
        verify("a Payment is not a stamp", TransactionType="Payment")
        verify("a Batch is not a stamp", TransactionType="Batch")
        verify("a set of offline signatures", bundle={"bundle": "11" * 32})
        verify("sent by a delegate", Delegate=OUTSIDER)
        verify("not by " + CARRIER, Account=OUTSIDER)

    def test_kind_and_ref_must_be_named(self):
        for changed in ({"expected_kind": None}, {"expected_ref": None}):
            with self.assertRaises(ValueError):
                self.verify(**changed)


class DomainTest(PretendLedger):

    def member(self, account=CARRIER, owner=OWNER.address):
        return identity.check_member(CLIENT, account, DOMAIN_ID, owner)

    def test_any_one_credential_is_enough(self):
        listed = domain((INSURER, "insurer"), (AUTHORITY, "authority"))
        self.put(listed, credential(AUTHORITY, "authority"))
        self.assertTrue(self.member().ok)
        self.refused(self.member(OUTSIDER), "not a member")
        self.refused(self.member(owner=OUTSIDER), "the domain belongs to")

    def test_a_bad_credential_does_not_let_anyone_in(self):
        for changed in ({"Flags": 0}, {"Expiration": CLOSED - 1}):
            self.put(domain((INSURER, "insurer")), credential(**changed))
            self.refused(self.member(), "not a member")
        self.put(credential())
        self.refused(self.member(), "no such domain")
        self.put(credential(index=DOMAIN_ID))
        self.refused(self.member(), "no such domain")


class WebsiteTest(PretendLedger):

    def verify(self, toml=TOML, site=SITE, named=SITE, account=CARRIER):
        node = {"index": CARRIER}
        if named is not None:
            node["Domain"] = named.encode().hex().upper()
        self.put(node)
        return identity.verify_website(CLIENT, account, site, toml)

    def test_both_sides_must_name_each_other(self):
        self.assertTrue(self.verify().ok)
        self.refused(self.verify(named=None), "names no website")
        for named in ("https://" + SITE, SITE + "/", "www." + SITE, SITE.upper(), "evil.example"):
            self.refused(self.verify(named=named), "not '" + SITE)
        self.refused(self.verify(toml=identity.toml_text(OUTSIDER, "testnet", "x")),
                     "does not list this account")
        self.refused(self.verify(account=OUTSIDER), "there is no account")

    def test_the_file_must_name_this_network(self):
        for toml in (TOML.replace('"testnet"', '"main"'), TOML.replace("network", "# network")):
            self.refused(self.verify(toml=toml), "not for testnet")

    def test_an_expired_file(self):
        self.assertTrue(self.verify("[METADATA]\nexpires = 2027-01-01T00:00:00Z\n" + TOML).ok)
        self.refused(self.verify("[METADATA]\nexpires = 2026-12-01T00:00:00Z\n" + TOML),
                     "file expired")
        self.refused(self.verify("[METADATA]\nexpires = 2027-01-01\n" + TOML), "no time zone")

    def test_the_address_must_really_be_in_an_accounts_entry(self):
        entry = f'address = "{CARRIER}"\nnetwork = "testnet"\n'
        for toml in ("[[PRINCIPALS]]\n" + entry, entry,             # the wrong place
                     "# " + TOML.replace("\n", " "),                # in a comment
                     "# note\u2028" + TOML.replace("\n", "\u2028"),   # not a line break in TOML
                     "[[accounts]]\n" + entry,
                     TOML.replace("address", "Address")):
            self.refused(self.verify(toml), "does not list this account")
        for toml in ("[ACCOUNTS]\n" + entry, 'x = """\n' + TOML + '"""\n', "# note\r" + TOML,
                     "ACCOUNTS = [1]\n", TOML + entry, '[[ACCOUNTS]\n' + entry,
                     "[METADATA]\n[METADATA]\n" + TOML, 'x = "a\\n"\n' + TOML, None):
            self.refused(self.verify(toml), "cannot be read")

    def test_a_usual_file_can_be_read(self):
        tables = identity.read_toml(
            "# comment\r\n[METADATA]\r\nmodified = 2026-12-24T00:00:00Z # when\r\n\r\n"
            "[[PRINCIPALS]]\nname = 'Example'\n[[ACCOUNTS]]\naddress=\"a # b\"\n"
            "[[ACCOUNTS]]\nok = true\ncount = 2\n")
        self.assertEqual(tables["[METADATA]"], [{"modified": "2026-12-24T00:00:00Z"}])
        self.assertEqual(tables["[[ACCOUNTS]]"],
                         [{"address": "a # b"}, {"ok": "true", "count": "2"}])

    def test_site_names_and_descriptions(self):
        for name in ("https://a.example", "a.example/", "A.example", "a", "a..example",
                     "-a.example", "a.example\n", "a b.example", "a.example:443", None):
            with self.assertRaises(ValueError):
                identity.verify_website(CLIENT, CARRIER, name, TOML)
        for desc in ('x"\naddress = "y', "back\\slash"):
            with self.assertRaises(ValueError):
                identity.toml_text(CARRIER, "testnet", desc)
        with self.assertRaises(ValueError):
            identity.toml_text(CARRIER, "main", "x")


class ProfileTest(PretendLedger):

    def test_the_profile_must_be_the_one_the_did_names(self):
        uri = ("https://" + SITE + identity.PROFILE_PATH).encode().hex()
        node = {"index": CARRIER, "URI": uri, "Data": identity.digest(PROFILE).upper()}
        self.put(node)
        verdict = identity.verify_profile(CLIENT, CARRIER, SITE, PROFILE)
        self.assertEqual(verdict.details["did"], "did:xrpl:1:" + CARRIER)
        self.refused(identity.verify_profile(CLIENT, CARRIER, SITE, dict(PROFILE, usdot="1")),
                     "not the one")
        self.refused(identity.verify_profile(CLIENT, CARRIER, "other.example", PROFILE),
                     "points to")
        self.refused(identity.verify_profile(CLIENT, OUTSIDER, SITE, PROFILE), "has no DID")
        self.refused(identity.verify_profile(CLIENT, CARRIER, SITE, {"rate": 1.5}),
                     "cannot be hashed")


class SendTest(unittest.TestCase):

    def sent(self, action, *args):
        """Every transaction a helper would send, as ledger JSON."""
        made = []

        def send(client, tx, wallet=None):
            made.append(tx.to_xrpl())
            return {"hash": TX, "ledger_index": 1, "tx_json": dict(made[-1], Fee="10"), "meta": {
                "AffectedNodes": [{"ModifiedNode": {}}, {"CreatedNode": {
                    "LedgerEntryType": "PermissionedDomain", "LedgerIndex": DOMAIN_ID}}]}}

        with mock.patch.object(identity, "send", send):
            self.result = action(CLIENT, *args)
        return made

    def test_a_credential_holds_a_fixed_type_and_a_root_and_nothing_else(self):
        root = Packet({"usdot": "0000000", "policy": "TEST-POLICY-0001"}).root()
        tx, = self.sent(identity.issue_credential, OWNER, CARRIER, "insurer", CLOSED, root)
        self.assertEqual(bytes.fromhex(tx["CredentialType"]), b"insurer.insured.v1")
        self.assertEqual(bytes.fromhex(tx["URI"]).decode(), identity.EVIDENCE_PREFIX + root)
        self.assertEqual((tx["Subject"], tx["Expiration"]), (CARRIER, CLOSED))
        for kind, evidence in (("Jane Doe", root), ("insurer", "USDOT 0000000")):
            with self.assertRaises(ValueError):
                self.sent(identity.issue_credential, OWNER, CARRIER, kind, CLOSED, evidence)

    def test_the_list_comes_before_the_lock(self):
        listed, locked = self.sent(identity.require_credentials, OWNER, [(INSURER, "insurer")])
        self.assertEqual(listed["TransactionType"], "DepositPreauth")
        self.assertEqual((locked["TransactionType"], locked["SetFlag"]), ("AccountSet", 9))

    def test_a_domain_returns_its_id(self):
        self.sent(identity.create_domain, OWNER, [(INSURER, "insurer")])
        self.assertEqual(self.result["domain_id"], DOMAIN_ID)

    def test_a_website_is_set_and_taken_off(self):
        named, = self.sent(identity.set_website, OWNER, SITE)
        self.assertEqual(bytes.fromhex(named["Domain"]).decode(), SITE)
        cleared, = self.sent(identity.set_website, OWNER, None)
        self.assertEqual(cleared["Domain"], "")

    def test_a_payment_shows_credentials_under_the_ledgers_field_name(self):
        def fill(payment, client):
            return type(payment).from_dict(dict(payment.to_dict(), sequence=1, fee="10",
                                                last_ledger_sequence=2))

        with mock.patch.object(identity, "autofill", fill):
            for ids in (["AB" * 32], []):
                tx, = self.sent(identity.pay_with_credentials, OWNER, CARRIER, 1000000, ids)
                self.assertEqual(tx.get("CredentialIDs", []), ids)
                self.assertNotIn("CredentialIds", tx)
                signature = bytes.fromhex(tx.pop("TxnSignature"))
                self.assertTrue(keypairs.is_valid_message(
                    bytes.fromhex(encode_for_signing(tx)), signature, OWNER.public_key))

    def test_public_fields_leaves_nothing_out(self):
        node = credential()
        shown = identity.public_fields(node)
        self.assertEqual(set(shown), set(node))
        self.assertEqual(shown["CredentialType"], "insurer.insured.v1")
        self.assertEqual(shown["URI"], identity.EVIDENCE_PREFIX + ROOT)


if __name__ == "__main__":
    unittest.main()
