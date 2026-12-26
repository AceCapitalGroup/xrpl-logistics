"""
Offline tests for refusals: one bad input for each, and the reason it gets.

    python -m unittest discover -s tests

Many of these inputs would be refused further on for some other reason, or
by luck. So every test here looks at the words of the refusal, and not only
at the fact of it. No network: a pretend server answers each request.
"""
import base64
import copy
import os
import re
import sys
import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.core import addresscodec  # noqa: E402
from xrpl.models.requests import ServerInfo, Tx  # noqa: E402
from xrpl.models.transactions import AccountSet, Batch, NFTokenMint, Payment  # noqa: E402
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import (  # noqa: E402
    bol, detention, driverkey, eld, factoring, fuel, handoff, identity, net, roadside, stamp,
    tender, tokens,
)
from xrpl_logistics.record import Packet, Verdict, canonical, verify_disclosure  # noqa: E402

SHIPPER, DRIVER, RECEIVER, CARRIER, BROKER, OUTSIDER = (Wallet.create() for _ in range(6))
ROOT, OTHER_ROOT, UNKNOWN = "ab" * 32, "cd" * 32, "EF" * 32
REF = "job-test"


class Server:
    """
    A pretend testnet server. `txs` are the transactions it knows, `nodes` the
    ledger entries, by the name of the request field that asks for them.
    """
    url = net.NETWORKS["testnet"]["url"]

    def __init__(self):
        self.now, self.txs, self.nodes = 100, {}, {}
        self.account = {"Flags": 0, "Sequence": 5, "Balance": "100000000"}
        self.nfts, self.hidden = [], set()      # hidden: hashes left out of any history
        self.errors, self.unvalidated = {}, set()       # both by the type of the request
        self.asked = []

    def add(self, tx, validated=True, new_ledger=True, **meta):
        self.now += int(new_ledger)
        tx = dict({"Fee": "10", "Sequence": len(self.txs) + 1, "SigningPubKey": ""}, **tx)
        tx_hash = net.tx_id(tx)
        self.txs[tx_hash] = {
            "hash": tx_hash, "ledger_index": self.now, "validated": validated,
            "tx_json": dict(tx, date=net.ripple_now()),
            "meta": dict({"TransactionResult": "tesSUCCESS", "TransactionIndex": len(self.txs),
                          "AffectedNodes": []}, **meta)}
        return tx_hash

    def stamp(self, wallet, root, kind, ref=REF, bundle=None, **more):
        memo = stamp.build_memo(root, kind, ref, bundle)
        return self.add(AccountSet(account=wallet.address, memos=[memo]).to_xrpl(), **more)

    def cosign(self, wallets, root, kind, **outer):
        """An all-or-nothing Batch with one stamp from each wallet, and all of it applied."""
        raws = [dict(AccountSet(account=wallet.address, memos=[
            stamp.build_memo(root, kind, REF)]).to_xrpl(), Fee="0", SigningPubKey="",
            Sequence=number, Flags=net.TF_INNER_BATCH_TXN)
            for number, wallet in enumerate(wallets, len(self.txs) + 50)]
        batch = self.add(dict({"TransactionType": "Batch", "Account": wallets[0].address,
                               "Flags": int(BatchFlag.TF_ALL_OR_NOTHING),
                               "RawTransactions": [{"RawTransaction": raw} for raw in raws]},
                              **outer))
        for raw in raws:
            self.add(raw, new_ledger=False, ParentBatchID=batch)
        return batch

    def request(self, request):
        kind = type(request).__name__
        self.asked.append(kind)
        error = self.errors.get(kind)
        if isinstance(error, Exception):
            raise error
        result = {"error": error} if error else getattr(self, "answer_" + kind)(request)
        if "error" in result:
            return SimpleNamespace(result=result, is_successful=lambda: False)
        result = dict({"validated": True}, **result)
        if kind in self.unvalidated:
            result["validated"] = False
        return SimpleNamespace(result=result, is_successful=lambda: True)

    def answer_Tx(self, request):
        return self.txs.get(request.transaction.upper(), {"error": "txnNotFound"})

    def answer_Ledger(self, request):
        index = self.now if request.ledger_index == "validated" else request.ledger_index
        return {"ledger_index": index, "ledger": {"close_time": net.ripple_now()}}

    def answer_AccountInfo(self, request):
        return {"account_data": self.account}

    def answer_AccountNFTs(self, request):
        return {"ledger_index": self.now, "account_nfts": self.nfts}

    def answer_AccountTx(self, request):
        first, last = request.ledger_index_min, request.ledger_index_max
        found = [tx for tx in self.txs.values()
                 if tx["hash"] not in self.hidden and first <= tx["ledger_index"] <= last]
        return {"transactions": found, "ledger_index_min": first, "ledger_index_max": last}

    def answer_LedgerEntry(self, request):
        for name, node in self.nodes.items():
            if getattr(request, name, None) is not None:
                return {"node": node}
        return {"error": "entryNotFound"}


class Refusals(unittest.TestCase):

    def setUp(self):
        self.server = Server()
        patch = mock.patch.object(net, "LOOKUP_PAUSE", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def refused(self, words, verdict):
        self.assertFalse(verdict.ok, verdict.reason)
        self.assertIn(words, verdict.reason)

    def passes(self, verdict):
        self.assertTrue(verdict.ok, verdict.reason)

    def raises(self, words, call, kind=ValueError):
        with self.assertRaisesRegex(kind, re.escape(words)):
            call()


class RecordTest(Refusals):

    def test_a_float_is_refused_for_what_it_is(self):
        self.raises("floats are not allowed", lambda: canonical({"rate": 1850.5}))

    def test_a_packet_needs_a_named_field(self):
        for fields in ({}, None, ["load"]):
            self.raises("at least one named field", lambda: Packet(fields))
        for name in ("", 7):
            self.raises("non-empty strings", lambda: Packet({name: "x"}))

    def test_a_packet_needs_one_whole_salt_for_each_field(self):
        salt = "00" * 16
        for salts in ({}, {"other": salt}, {"load": salt, "other": salt}):
            self.raises("exactly one salt", lambda: Packet({"load": "x"}, salts))
        for bad in ("00" * 15, "00" * 17, "zz" * 16, None):
            self.raises("a salt is 16 bytes", lambda: Packet({"load": "x"}, {"load": bad}))

    def test_a_field_that_is_not_there_cannot_be_shown(self):
        self.raises("no field named 'rate'", lambda: Packet({"load": "x"}).disclose(["rate"]),
                    KeyError)

    def test_a_path_has_two_sides(self):
        packet = Packet({"load": "x", "rate": "y"})
        shown = packet.disclose(["load"])           # the first of two, so its sibling is right
        self.passes(verify_disclosure(packet.root(), shown))
        shown["fields"][0]["path"][0]["side"] = "up"
        self.refused("malformed path", verify_disclosure(packet.root(), shown))


class StampTest(Refusals):

    def test_a_stamp_that_is_not_validated(self):
        good = self.server.stamp(CARRIER, ROOT, "pickup")
        self.passes(stamp.verify_stamp(self.server, good, ROOT))
        early = self.server.stamp(CARRIER, ROOT, "pickup", validated=False)
        self.refused("not in a validated ledger", stamp.verify_stamp(self.server, early, ROOT))

    def test_a_bundle_that_is_not_a_digest(self):
        for bad in ("xyz", "AB" * 32, None, 7):
            memo = AccountSet(account=CARRIER.address, memos=[
                stamp.build_memo(ROOT, "pickup")]).to_xrpl()["Memos"]
            memo[0]["Memo"]["MemoData"] = canonical(
                {"kind": "pickup", "root": ROOT, "bundle": bad}).hex().upper()
            tx_hash = self.server.add({"TransactionType": "AccountSet", "Memos": memo,
                                       "Account": CARRIER.address})
            self.refused("bundle must be 64 lowercase hex", stamp.verify_stamp(
                self.server, tx_hash, ROOT, allow_bundle=True))


class DetachedBundleTest(Refusals):

    def setUp(self):
        super().setUp()
        self.signed = self.sign()

    def sign(self, kind="delivery", root=ROOT, wallets=(DRIVER, RECEIVER)):
        parties, expires = [wallet.address for wallet in wallets], net.ripple_now() + 600
        return [handoff.sign_detached(wallet, root, kind, parties, expires, REF)
                for wallet in wallets]

    def verify(self, kind="delivery", ref=REF, signed=None, stamped=None,
               accounts=(DRIVER, RECEIVER)):
        """Check `signed` against a stamp that names the digest of `stamped`."""
        signed = signed or self.signed
        tx_hash = self.server.stamp(OUTSIDER, ROOT, kind, ref,
                                    handoff.bundle_digest(stamped or signed))
        return handoff.verify_detached_bundle(self.server, tx_hash, signed, ROOT,
                                              [wallet.address for wallet in accounts])

    def test_a_good_one_passes(self):
        self.passes(self.verify())

    def test_the_digest_of_another_set(self):
        self.refused("not for this set of signatures", self.verify(stamped=self.sign("pickup")))
        plain = self.server.stamp(OUTSIDER, ROOT, "delivery")       # and no digest at all
        self.refused("not for this set of signatures", handoff.verify_detached_bundle(
            self.server, plain, self.signed, ROOT, [DRIVER.address]))

    def test_a_stamp_for_another_record_than_the_one_signed(self):
        for changed in ({"kind": "pickup"}, {"ref": "job-other"}, {"ref": None},
                        {"signed": self.sign(root=OTHER_ROOT)}):
            with self.subTest(changed):
                self.refused("for different records", self.verify(**changed))

    def test_an_expected_signer_who_did_not_sign(self):
        self.refused("not signed by " + OUTSIDER.address,
                     self.verify(accounts=(DRIVER, OUTSIDER)))

    def test_a_bad_set_is_not_stamped(self):
        with mock.patch.object(handoff, "stamp") as stamped:
            self.raises("not stamping this bundle", lambda: handoff.stamp_detached_bundle(
                self.server, OUTSIDER, self.signed[:1]))
        stamped.assert_not_called()

    def test_a_stamp_that_landed_after_the_signatures_expired(self):
        ends = self.signed[0]["body"]["expires"]
        for closed, late in ((ends, False), (ends + 1, True)):
            landed = {"hash": UNKNOWN, "close_time": closed}
            with mock.patch.object(handoff, "stamp", return_value=landed):
                def send():
                    return handoff.stamp_detached_bundle(self.server, OUTSIDER, self.signed)
                if late:
                    self.raises("landed after the signatures expired", send, RuntimeError)
                else:
                    self.assertEqual(send(), landed)


class DetachedSignatureTest(Refusals):

    def setUp(self):
        super().setUp()
        self.good = handoff.sign_detached(DRIVER, ROOT, "delivery", [DRIVER.address],
                                          net.ripple_now() + 600, REF)

    def changed(self, body=None, **outside):
        bad = dict(copy.deepcopy(self.good), **outside)
        bad["body"].update(body or {})
        return handoff.verify_detached(bad)

    def test_what_is_malformed_is_named(self):
        self.passes(self.changed())
        self.refused("must hold exactly root, kind", self.changed({"note": "x"}))
        self.refused("must hold exactly root, kind",
                     handoff.verify_detached(dict(self.good, body={"root": ROOT})))
        self.refused("root must be lowercase hex", self.changed({"root": ROOT.upper()}))
        self.refused("signer and body.signer disagree", self.changed(signer=OUTSIDER.address))
        for key in ("ED" + "ab" * 32, "04" + "AB" * 32, "", None):
            self.refused("malformed public key", self.changed(public_key=key))

    def test_a_server_that_cannot_answer_is_not_an_account_with_no_settings(self):
        self.passes(handoff.verify_detached(self.good, self.server))
        self.server.errors["AccountInfo"] = "actNotFound"       # an answer: it is not there
        self.passes(handoff.verify_detached(self.good, self.server))
        self.server.errors["AccountInfo"] = "noNetwork"
        self.refused("could not answer (noNetwork)",
                     handoff.verify_detached(self.good, self.server))


class CosignTest(Refusals):

    def batch(self, *wallets, **outer):
        memo = stamp.build_memo(ROOT, "pickup", REF)
        inner = [AccountSet(account=wallet.address, memos=[memo], sequence=number, fee="0",
                            signing_pub_key="", last_ledger_sequence=99)
                 for number, wallet in enumerate(wallets, 11)]
        return Batch(**dict({"account": wallets[0].address, "sequence": 10, "fee": "50",
                             "flags": BatchFlag.TF_ALL_OR_NOTHING, "raw_transactions": inner},
                            **outer))

    def check(self, *wallets, **outer):
        return handoff.check_cosign_batch(self.batch(*wallets, **outer), ROOT, "pickup", REF)

    def test_a_batch_that_is_not_all_or_nothing(self):
        self.passes(self.check(SHIPPER, DRIVER))
        for flag in (BatchFlag.TF_INDEPENDENT, BatchFlag.TF_ONLY_ONE, BatchFlag.TF_UNTIL_FAILURE):
            self.refused("not all-or-nothing", self.check(SHIPPER, DRIVER, flags=flag))
            landed = self.server.cosign([SHIPPER, DRIVER], ROOT, "pickup", Flags=int(flag))
            self.refused("not an all-or-nothing Batch", handoff.verify_cosign_batch(
                self.server, landed, ROOT, [SHIPPER.address, DRIVER.address]))

    def test_the_same_account_twice(self):
        self.refused("an account appears twice", self.check(SHIPPER, DRIVER, DRIVER))
        landed = self.server.cosign([SHIPPER, DRIVER, DRIVER], ROOT, "pickup")
        self.refused("an account appears twice", handoff.verify_cosign_batch(
            self.server, landed, ROOT, [SHIPPER.address, DRIVER.address]))

    def test_a_cosign_is_built_for_two_to_eight_different_accounts(self):
        many = [Wallet.create().address for _ in range(9)]
        with mock.patch.object(handoff, "fill_batch", lambda client, batch, *_, **__: batch):
            for good in (many[:2], many[:8]):
                built = handoff.build_cosign_batch(self.server, good, ROOT, "pickup")
                self.assertEqual(len(built.raw_transactions), len(good))
            for bad in ([], many[:1], many, [many[0], many[0]]):
                self.raises("2 to 8 different accounts", lambda: handoff.build_cosign_batch(
                    self.server, bad, ROOT, "pickup"))

    def test_only_the_batchs_own_account_sends_it_and_only_all_or_nothing(self):
        with mock.patch.object(net, "send") as sent:
            self.raises("all-or-nothing Batches only", lambda: net.send_batch(
                self.server, self.batch(SHIPPER, DRIVER, flags=BatchFlag.TF_INDEPENDENT), SHIPPER))
            self.raises("signed by its own account", lambda: net.send_batch(
                self.server, self.batch(SHIPPER, DRIVER), DRIVER))
        sent.assert_not_called()

    def test_a_batch_read_back_names_a_delegate_and_a_memo(self):
        memo = {"Memo": {"MemoData": "AB"}}
        for words, extra in (("sent by a delegate", {"Delegate": OUTSIDER.address}),
                             ("the Batch itself carries a memo", {"Memos": [memo]})):
            landed = self.server.cosign([SHIPPER, DRIVER], ROOT, "pickup", **extra)
            self.raises(words, lambda: net.read_batch(self.server, landed))
            self.refused(words, handoff.verify_cosign_batch(self.server, landed, ROOT,
                                                            [SHIPPER.address]))


class NetTest(Refusals):

    def signed(self):
        return net.sign(AccountSet(account=CARRIER.address, sequence=5, fee="10",
                                   last_ledger_sequence=103), CARRIER)

    def test_the_time_of_a_ledger_that_is_not_validated(self):
        self.server.unvalidated = {"Ledger"}
        self.raises("ledger not validated", lambda: net.ledger_time(self.server), LookupError)

    def test_a_failed_request_is_an_error_and_not_an_answer(self):
        self.server.errors["ServerInfo"] = "noNetwork"
        self.raises("noNetwork", lambda: net.ask(self.server, ServerInfo()), LookupError)

    def test_only_not_yet_is_asked_again(self):
        for error, times in (("txnNotFound", net.LOOKUP_TRIES), ("noNetwork", 1)):
            self.server.errors["Tx"], self.server.asked = error, []
            self.raises(error, lambda: net.ask_patiently(
                self.server, Tx(transaction=UNKNOWN), "txnNotFound"), LookupError)
            self.assertEqual(len(self.server.asked), times)

    def test_a_whole_history_is_as_of_one_numbered_ledger(self):
        for last in ("validated", None, 20.0, True):
            self.raises("last must be a ledger index",
                        lambda: net.full_history(self.server, CARRIER.address, last))
        self.assertEqual(self.server.asked, [])

    def test_an_unsigned_transaction_is_not_submitted(self):
        tx = AccountSet(account=CARRIER.address, sequence=5, fee="10", last_ledger_sequence=103)
        with mock.patch.object(net, "submit") as submitted:
            for action in (net.send, net.expect_refusal):
                self.raises("is not signed: pass the wallet", lambda: action(self.server, tx),
                            RuntimeError)
        submitted.assert_not_called()

    def test_a_bug_is_not_taken_for_a_server_out_of_reach(self):
        self.server.errors["Ledger"] = TypeError("a bug, not the network")
        answer = SimpleNamespace(result={"engine_result": "tecPATH_DRY"})
        with mock.patch.object(net, "submit", return_value=answer):
            self.raises("a bug, not the network", lambda: net.expect_refusal(
                self.server, self.signed()), TypeError)

    def test_wallets_nobody_can_fund(self):
        with mock.patch.object(net, "generate_faucet_wallet", return_value=CARRIER) as faucet:
            for count, each in ((0, 20), (-1, 20), (1, 1)):
                self.raises("at least one wallet and at least 2 XRP", lambda: net.make_wallets(
                    self.server, count, each))
            faucet.assert_not_called()
            self.server.account["Balance"] = "10000000"
            self.assertEqual(net.make_wallets(self.server, 1, 10), [CARRIER])
            self.raises("the faucet gives 10 XRP", lambda: net.make_wallets(self.server, 1, 11))

    def test_a_results_file_keeps_its_own_facts(self):
        run = net.Run()
        with mock.patch.object(net, "save_result") as saved:
            for name in ("name", "network", "steps", "checks"):
                self.raises("extra must not reuse", lambda: run.save("sample", {name: "x"}))
            saved.assert_not_called()
            run.save("sample", {"note": "x"})
            saved.assert_called_once()


class NotValidatedTest(Refusals):
    """An answer from a ledger that is still open proves nothing, whoever asks."""

    def setUp(self):
        super().setUp()
        self.server.unvalidated = {"LedgerEntry", "AccountNFTs"}

    def test_readers(self):
        line = {"Balance": {"value": "5"}, "LowLimit": {"issuer": CARRIER.address}}
        self.server.nodes = {"ripple_state": line, "mptoken": {"MPTAmount": "5"},
                             "delegate": {"Permissions": []}}
        us, them = CARRIER.address, BROKER.address
        for name, read in {
            "a balance": lambda: tokens.balance(self.server, us, them, "USD"),
            "a tender": lambda: tender.find_tender(self.server, us, UNKNOWN),
            "delegated rights": lambda: driverkey.delegated_rights(self.server, us, them),
            "an advance": lambda: fuel.held(self.server, us, "00" * 24),
        }.items():
            with self.subTest(name):
                self.raises("ledger not validated", read, LookupError)

    def test_a_credential(self):
        def check():
            return identity.check_credential(self.server, CARRIER.address, "insurer",
                                             [BROKER.address])

        self.server.nodes = {"index": {}}
        self.refused("could not be read (ledger not validated)", check())
        self.server.unvalidated, self.server.nodes = {"Ledger"}, {}
        self.refused("could not be read (ledger not validated)", check())

    def test_a_roster(self):
        self.server.unvalidated = {"Ledger"}
        self.refused("no roster to judge by: ledger not validated", driverkey.verify_on_roster(
            self.server, CARRIER.address, DRIVER.address, {}))

    def test_a_detention_check(self):
        terms = detention.Terms(
            shipper=SHIPPER.address, carrier=CARRIER.address, facility=RECEIVER.address,
            driver=DRIVER.address, issuer=BROKER.address, currency="USD", appointment=1000,
            arrive_by=2000, free_seconds=7200, hourly_rate="75.00", cap="300.00")
        packet = detention.make_packet(terms)
        appointment = detention.Appointment(packet.root(), REF,
                                            packet.disclose([detention.TERMS_FIELD]))
        for validated, words in ((False, "not in a validated ledger"),
                                 (True, "it is a Check from")):
            written = self.server.add({
                "TransactionType": "CheckCreate", "Account": OUTSIDER.address,
                "Destination": CARRIER.address, "SendMax": "5"}, validated=validated)
            self.refused(words, detention.verify_check(self.server, written, appointment, 3000))


class IdentityTest(Refusals):

    def test_a_server_error_is_not_a_missing_credential(self):
        for error, words in (("noNetwork", "could not be read (noNetwork)"),
                             ("entryNotFound", "no such credential")):
            self.server.errors["LedgerEntry"] = error
            self.refused(words, identity.check_credential(
                self.server, CARRIER.address, "insurer", [BROKER.address]))

    def test_trusted_issuers_come_as_a_list(self):
        self.raises("give the trusted issuers as a list", lambda: identity.check_credential(
            self.server, CARRIER.address, "insurer", BROKER.address))

    def test_a_record_is_the_carriers_own_plain_stamp_even_if_verify_stamp_lets_more_through(self):
        for words, kind, memo in (("a Payment is not a stamp", "Payment", {}),
                                  ("a set of offline signatures", "AccountSet", {"bundle": ROOT})):
            found = Verdict(True, "", {"type": kind, "memo": memo, "ledger_index": 100,
                                       "close_time_iso": "then"})
            with mock.patch.object(identity, "verify_stamp", return_value=found):
                self.refused(words, identity.verify_signed_record(
                    self.server, UNKNOWN, ROOT, CARRIER.address, {"insurer": [BROKER.address]},
                    expected_kind="tender", expected_ref=REF))


class BillTest(Refusals):

    def setUp(self):
        super().setUp()
        self.bill = self.make_bill(bol.ORDER)
        self.root = self.bill.root()
        born = {"LedgerEntryType": "AccountRoot", "NewFields": {"Account": CARRIER.address}}
        self.server.add(Payment(account=OUTSIDER.address, destination=CARRIER.address,
                                amount="9").to_xrpl(), AffectedNodes=[{"CreatedNode": born}])
        self.pickup = self.server.cosign([SHIPPER, DRIVER], self.root, bol.PICKUP)
        self.nft_id = "00080000" + addresscodec.decode_classic_address(
            CARRIER.address).hex().upper() + "00" * 8
        self.mint = self.issue(CARRIER)
        self.server.nfts = [{"NFTokenID": self.nft_id}]

    def make_bill(self, bill_type):
        return bol.make_bill({
            "bill_type": bill_type, "bill_number": "BOL-TEST-0001", "pieces": 22,
            "shipper": "Example Shipper Inc", "consignee": "Example Receiver Co",
            "carrier": "Example Carrier LLC", "usdot": "0000000", "vin": "TESTVIN0000000000",
            "weight_lb": 38500, "commodity": "Sample goods", "seal_number": "SEAL-TEST-0001",
            "freight_terms": "prepaid", "document_sha256": ROOT})

    def issue(self, wallet):
        return self.server.add(NFTokenMint(
            account=wallet.address, nftoken_taxon=0, uri=bol.bill_uri(self.root),
            memos=[stamp.build_memo(self.root, bol.ISSUE, REF)]).to_xrpl(),
            nftoken_id=self.nft_id)

    def names(self, **more):
        return dict({"shipper": SHIPPER.address, "driver": DRIVER.address, "ref": REF}, **more)

    def look(self, mint=None):
        return bol.verify_order_bill(
            self.server, self.root, bol.make_proof(self.bill, self.pickup, mint or self.mint),
            **self.names(carrier=CARRIER.address, holder=SHIPPER.address))

    def test_a_bill_somebody_else_issued(self):
        self.passes(self.look())
        self.refused("the order bill: stamped by " + OUTSIDER.address,
                     self.look(self.issue(OUTSIDER)))

    def test_a_mint_that_the_carriers_history_does_not_show(self):
        self.server.hidden = {self.mint}
        self.refused("the mint is missing from the carrier's history", self.look())

    def test_a_holder_read_from_an_open_ledger(self):
        self.server.unvalidated = {"AccountNFTs"}
        self.refused("the holder could not be read: ledger not validated", self.look())
        self.refused("could not be worked out: ledger not validated", bol.verify_holder(
            self.server, self.mint, self.server.now, CARRIER.address))

    def test_a_release_that_is_not_an_all_or_nothing_batch(self):
        delivery = bol.make_delivery(self.bill, "SEAL-TEST-0001")
        both = [DRIVER, RECEIVER]
        for landed in (
                self.server.stamp(DRIVER, delivery.root(), bol.DELIVERY),
                self.server.cosign(both, delivery.root(), bol.DELIVERY,
                                   Flags=int(BatchFlag.TF_INDEPENDENT)),
                self.server.cosign(both, delivery.root(), bol.DELIVERY,
                                   Delegate=OUTSIDER.address)):
            proof = bol.make_proof(self.bill, self.pickup, self.mint, delivery, landed)
            self.refused("release: not a validated all-or-nothing Batch",
                         bol.verify_order_delivery(self.server, self.root, proof, **self.names(
                             carrier=CARRIER.address, receiver=RECEIVER.address)))

    def test_exceptions_with_a_part_missing_or_too_many(self):
        bill = self.make_bill(bol.STRAIGHT)
        pickup = self.server.cosign([SHIPPER, DRIVER], bill.root(), bol.PICKUP)
        good = bol.make_delivery(bill, "SEAL-TEST-0001").fields["exceptions"]
        for bad in ({name: good[name] for name in good if name != "note"},
                    dict(good, extra="x"), "clean", None):
            delivery = Packet({"pickup_root": bill.root(), "exceptions": bad})
            proof = bol.make_proof(bill, pickup, None, delivery, UNKNOWN)
            self.refused("exceptions must hold shortage", bol.verify_straight_delivery(
                self.server, bill.root(), proof, **self.names(receiver=RECEIVER.address)))

    def test_a_roadside_pickup_that_one_account_stamped_alone(self):
        alone = self.server.stamp(DRIVER, self.root, bol.PICKUP)
        seen = {name: self.bill.fields[name] for name in bol.ROADSIDE_FIELDS}
        self.refused("the pickup is not a Batch", bol.verify_roadside(
            self.server, alone, self.bill.disclose(bol.ROADSIDE_FIELDS), seen,
            driver=DRIVER.address, ref=REF))


class FuelTest(Refusals):

    FEED = fuel.Feed(BROKER.address, 1, "DIESEL-US")
    WEEK, STARTS = "2026-12-21", 851126400          # that Monday at 00:00 UTC, in Ripple seconds

    def feed(self, week=WEEK, **changed):
        """A price of 4.230, posted a day into the week. A changed field of None is left out."""
        pair = {"BaseAsset": self.FEED.asset, "QuoteAsset": "USD", "AssetPrice": "1086",
                "Scale": 3}
        node = {"Owner": BROKER.address, "PriceDataSeries": [{"PriceData": pair}],
                "LastUpdateTime": self.STARTS + fuel.DAY + net.RIPPLE_EPOCH,
                "URI": (fuel.URI_PREFIX + "DIESEL-US:" + week).encode().hex(),
                "PreviousTxnID": UNKNOWN}
        self.server.nodes = {"oracle": dict(node, **changed)}

    def price(self, max_age=14 * fuel.DAY):
        with mock.patch.object(fuel, "ledger_time", return_value=self.STARTS + 2 * fuel.DAY):
            return fuel.verify_price(self.server, self.FEED, max_age, 100)

    def test_an_old_week_in_a_fresh_posting(self):
        self.feed()
        self.passes(self.price())
        self.feed(week="2026-12-07")                # 16 days before that ledger
        self.refused("stale: the price is for the week of 2026-12-07", self.price())
        self.passes(self.price(max_age=16 * fuel.DAY))

    def test_a_feed_with_no_price_or_no_week(self):
        dropped = {"PriceData": {"BaseAsset": self.FEED.asset, "QuoteAsset": "USD"}}
        for series in ([], [dropped]):
            self.feed(PriceDataSeries=series)
            self.refused("no current price for DIESEL-US", self.price())
        for label in ("", "urn:example:something-else:" + self.WEEK):
            self.feed(URI=label.encode().hex())
            self.refused("does not say which week", self.price())

    def test_a_week_is_written_one_way(self):
        publisher = BROKER
        with mock.patch.object(fuel, "send") as sent:
            for week in ("2026-12-1", "2026-1-05", "20261221", " 2026-12-21", None):
                self.raises("written as the date it starts", lambda: fuel.post_price(
                    self.server, publisher, self.FEED, "4.230", week))
        sent.assert_not_called()

    def test_a_server_error_is_not_an_empty_balance(self):
        def held():
            return fuel.held(self.server, DRIVER.address, "00" * 24)

        self.assertEqual(held(), 0)                 # entryNotFound: it never opted in
        self.server.errors["LedgerEntry"] = "noNetwork"
        self.raises("noNetwork", held, LookupError)

    def test_a_token_that_is_not_there_has_no_total(self):
        self.raises("there is no such token", lambda: fuel.outstanding(self.server, "00" * 24),
                    LookupError)

    def test_a_schedule_needs_a_real_feed(self):
        for feed in (None, "DIESEL-US", {"publisher": BROKER.address}):
            self.raises("feed must be a Feed", lambda: fuel.Schedule(
                feed=feed, base="3.000", step="0.060", cents_per_step="1", max_age_days=14))

    def test_a_surcharge_on_terms_nobody_cosigned(self):
        schedule = fuel.Schedule(self.FEED, "3.000", "0.060", "1", 14)
        packet = Packet({"miles": 620, "fuel_schedule": schedule.to_field()})
        load = fuel.Load(packet.root(), REF, BROKER.address, CARRIER.address, SHIPPER.address,
                         DRIVER.address)
        shown = packet.disclose(["miles", "fuel_schedule"])
        agreed = self.server.cosign([BROKER, CARRIER], packet.root(), fuel.RATE_KIND)
        for first, second, words in ((UNKNOWN, UNKNOWN, "the tender co-sign: transaction not"),
                                     (agreed, agreed, "the pickup co-sign: the kind is")):
            self.refused(words, fuel.verify_surcharge(self.server, load, shown, self.FEED, first,
                                                      second, "124.00"))

    def test_a_token_that_is_gone_or_locked(self):
        advance = fuel.Advance(BROKER.address, DRIVER.address, RECEIVER.address, "412.50", ROOT,
                               REF)
        with mock.patch.object(fuel, "send", lambda client, tx, wallet: tx.to_xrpl()):
            created = self.server.add(fuel.issue_advance(self.server, BROKER, advance))
        token = {"LedgerEntryType": "MPTokenIssuance", "Flags": fuel.ADVANCE_FLAGS,
                 "Issuer": BROKER.address, "AssetScale": 2, "MaximumAmount": "41250"}
        holder = {"Flags": fuel.APPROVED, "MPTAmount": "100"}
        for words, nodes in ((None, {"mpt_issuance": token, "mptoken": holder}),
                             ("the token is gone", {"mptoken": holder}),
                             ("locked the whole token", {"mptoken": holder, "mpt_issuance": dict(
                                 token, Flags=fuel.ADVANCE_FLAGS | fuel.LOCKED)})):
            self.server.nodes = nodes
            verdict = fuel.verify_advance(self.server, created, advance)
            if words is None:
                self.passes(verdict)
            else:
                self.refused(words, verdict)


class LogTest(Refusals):

    DAY, SALT = date(2027, 1, 6), "11" * 16

    def setUp(self):
        super().setUp()
        morning = datetime(2027, 1, 7, 12, tzinfo=timezone.utc)     # the next day, 0600 local
        at = int(morning.timestamp()) - net.RIPPLE_EPOCH
        self.certify = lambda log: eld.certify(log, self.DAY, at)
        self.sample = eld.sample_log(self.DAY, at)
        self.log = self.certify(self.sample)
        self.data = eld.write_file(self.log)

    def test_a_file_that_does_not_end_in_a_check_value(self):
        self.passes(eld.check_file(self.data))
        for last in (b"XYZW", b"abcd", b"123", b"12345"):
            self.refused("the last line is not a file check value",
                         eld.check_file(self.data[:-5] + last + b"\r"))

    def test_an_edit_to_an_event_that_is_not_there(self):
        for edit in (eld.edit_log, eld.propose_edit):
            self.raises("there is no event FF", lambda: edit(
                self.log, "FF", {"time": "054500"}, "Pre-trip began at 0545"))

    def test_a_carriers_proposal_needs_an_annotation_too(self):
        for note in ("", "abc", "x" * 61):
            self.raises("an annotation of 4 to 60 characters", lambda: eld.propose_edit(
                self.log, "1A", {"time": "133000"}, note))

    def test_only_an_open_request_can_be_accepted(self):
        asked, proposal = eld.propose_edit(self.log, "1A", {"time": "133000"}, "Dock papers")
        accepted = eld.accept_edit(asked, "1A", proposal)
        for log, old, new in ((self.log, "1A", "19"), (accepted, "1A", proposal),
                              (asked, proposal, proposal)):
            self.raises("accept a requested change, to an active event",
                        lambda: eld.accept_edit(log, old, new))

    def test_an_edit_check_says_which_file_is_bad(self):
        self.refused("the first file: ", eld.check_edit(b"junk", self.data))
        self.refused("the second file: ", eld.check_edit(self.data, b"junk"))

    def test_a_packet_from_a_bad_file(self):
        self.raises("titles", lambda: eld.make_packet(b"junk\r", self.DAY, self.SALT))

    def test_an_event_of_another_day(self):
        self.sample["events"][0]["date"] = "010527"
        data = eld.write_file(self.certify(self.sample))
        self.raises("the file holds events of another day",
                    lambda: eld.make_packet(data, self.DAY, self.SALT))

    def test_an_approval_with_no_end_even_if_the_core_lets_it_through(self):
        packet = eld.make_packet(self.data, self.DAY, self.SALT)
        asked = Verdict(True, "", {"accounts": [DRIVER.address, CARRIER.address],
                                   "last_ledger": None})
        with mock.patch.object(eld, "check_cosign_batch", return_value=asked):
            self.refused("would never expire", eld.check_before_signing(
                None, {"file": self.data, "packet": packet.to_private_dict()},
                driver=DRIVER.address, carrier=CARRIER.address, day=self.DAY, id_salt=self.SALT,
                usdot="0000000"))


class OtherModulesTest(Refusals):

    def test_a_carrier_with_no_roster(self):
        self.server.stamp(CARRIER, ROOT, "pickup")
        self.refused("had stamped no roster by ledger 150", driverkey.verify_on_roster(
            self.server, CARRIER.address, DRIVER.address, {}, 150))

    def test_a_roster_that_is_gone_when_the_history_is_read_again(self):
        roster = driverkey.make_roster(CARRIER.address, [DRIVER.address])
        self.server.stamp(CARRIER, roster.root(), driverkey.ROSTER_KIND, None)
        whole = self.server.answer_AccountTx

        def answer(request):                        # only the first reading starts at -1
            page = whole(request)
            return page if request.ledger_index_min == -1 else dict(page, transactions=[])

        def check():
            return driverkey.verify_on_roster(self.server, CARRIER.address, DRIVER.address,
                                              driverkey.show_driver(roster, DRIVER.address), 150)

        self.passes(check())
        with mock.patch.object(self.server, "answer_AccountTx", answer):
            self.refused("the server gave two different histories", check())

    def test_a_payer_check_by_a_server_that_is_behind(self):
        deal = factoring.Deal(SHIPPER.address, CARRIER.address, RECEIVER.address, BROKER.address,
                              REF, OUTSIDER.address)
        invoice = factoring.build_invoice(deal, "INV-TEST-0001", "1850.00", "2027-02-05", ROOT,
                                          OTHER_ROOT)
        pickup = self.server.cosign([SHIPPER, CARRIER], ROOT, factoring.KIND_PICKUP)
        landed = self.server.now
        delivery = self.server.cosign([CARRIER, RECEIVER], OTHER_ROOT, factoring.KIND_DELIVERY)

        def check():
            return factoring.verify_before_approval(self.server, invoice, deal, pickup, delivery)

        self.passes(check())
        self.server.now = landed - 1                # it no longer has the pickup's ledger
        self.refused(f"the server has no ledger {landed} yet", check())

    def payload(self, **changed):
        def text(raw):
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

        body = {"n": 1, "t": text(b"\xab" * changed.pop("size", 32)), "k": "pickup", "r": REF}
        return roadside.PREFIX + text(canonical(dict(body, **changed)))

    def test_a_code_with_a_hash_of_the_wrong_size(self):
        self.assertEqual(roadside.decode_payload(self.payload())["tx_hash"], "AB" * 32)
        for size in (31, 33):
            self.raises(f"expected 32 bytes, found {size}",
                        lambda: roadside.decode_payload(self.payload(size=size)))

    def test_a_code_with_two_fields_in_one_place(self):
        fields = [{"name": name, "value": "x", "salt": "00" * 16, "path": []}
                  for name in ("usdot", "vin")]
        self.raises("two fields in one place", lambda: roadside.encode_payload(
            "testnet", UNKNOWN, "pickup", REF, {"fields": fields}))

    def test_a_bug_in_a_code_check_is_not_a_server_out_of_reach(self):
        def check():
            return roadside.check_payload(self.server, self.payload(), {
                CARRIER.address: "Example Carrier LLC"}, ["pickup"], needs=[])

        self.server.errors["Tx"] = "noNetwork"
        self.assertEqual(check().details, {"no_answer": True})
        self.server.errors["Tx"] = TypeError("a bug, not the network")
        self.raises("a bug, not the network", check, TypeError)


if __name__ == "__main__":
    unittest.main()
