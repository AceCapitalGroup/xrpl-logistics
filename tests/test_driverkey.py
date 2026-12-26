"""
Offline tests for driverkey.py. No network: the ledger is a pretend one.

    python -m unittest discover -s tests

The ledger's own refusals are proven by examples/07_driverkey.py, on testnet.
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.core import keypairs  # noqa: E402
from xrpl.core.binarycodec import encode_for_signing  # noqa: E402
from xrpl.models.transactions import AccountSet  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import driverkey, net, stamp  # noqa: E402
from xrpl_logistics.record import Packet, Verdict  # noqa: E402

CARRIER, DOCK, OTHER = (Wallet.create().address for _ in range(3))
DRIVER = Wallet.create()
ANN, BEN = DRIVER.address, Wallet.create().address
ROOT, REF, TX = "ab" * 32, "job-0a1b2c3d4e5f", "EF" * 32
CLOSED = 850000000
RIGHT = driverkey.STAMP_RIGHT.value


def memos(root=ROOT, kind="delegated-pickup", ref=REF, **more):
    memo = stamp.build_memo(root, kind, ref, **more)
    return AccountSet(account=CARRIER, memos=[memo]).to_xrpl()["Memos"]


def result(ledger=100, index=0, code="tesSUCCESS", validated=True, tx_hash=TX, **changed):
    """A transaction result with a good delegated stamp in it. None takes a field out."""
    tx = {"TransactionType": "AccountSet", "Account": CARRIER, "Delegate": ANN, "Fee": "10",
          "Sequence": 7, "LastLedgerSequence": 120, "SigningPubKey": "ED", "TxnSignature": "00",
          "Memos": memos(), "date": CLOSED + ledger}
    tx.update(changed)
    return {"hash": tx_hash, "validated": validated, "ledger_index": ledger,
            "meta": {"TransactionResult": code, "TransactionIndex": index},
            "tx_json": {key: value for key, value in tx.items() if value is not None}}


def rostered(packet, ledger, index=0, **changed):
    """The carrier's own stamp of a roster."""
    fields = {"Delegate": None, "Memos": memos(packet.root(), driverkey.ROSTER_KIND, None)}
    fields.update(changed)
    return result(ledger, index, **fields)


class PretendLedger(unittest.TestCase):

    def patch(self, name, value):
        patch = mock.patch.object(driverkey, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def refused(self, verdict, words):
        self.assertFalse(verdict.ok, verdict.reason)
        self.assertIn(words, verdict.reason)

    def passed(self, verdict):
        self.assertTrue(verdict.ok, verdict.reason)


class DelegatedStampTest(PretendLedger):

    def setUp(self):
        self.found, self.rights, self.asked = result(), [RIGHT], []
        self.patch("fetch_tx", lambda client, tx_hash: self.found)
        self.patch("ask_patiently", self.answer)

    def answer(self, client, request, not_yet):
        self.asked.append((request.delegate.account, request.delegate.authorize,
                           request.ledger_index))
        if isinstance(self.rights, str):
            raise LookupError(self.rights)
        return {"validated": True, "node": {"Permissions": [
            {"Permission": {"PermissionValue": right}} for right in self.rights]}}

    def check(self, root=ROOT, **changed):
        wanted = dict({"carrier": CARRIER, "driver": ANN, "kind": "pickup", "ref": REF}, **changed)
        return driverkey.verify_delegated_stamp(None, TX, root, **wanted)

    def test_a_good_one_passes_and_the_delegation_is_read_in_its_own_ledger(self):
        verdict = self.check()
        self.passed(verdict)
        self.assertEqual(self.asked, [(CARRIER, ANN, 100)])
        self.assertEqual(verdict.details["rights"], [RIGHT])

    def test_one_signed_on_a_ticket_passes(self):
        self.found = result(Sequence=0, TicketSequence=9)
        self.passed(self.check())

    def test_the_wrong_expectation_is_refused(self):
        for words, changed in (("not of", {"carrier": OTHER}), ("not by", {"driver": BEN}),
                               ("different kind", {"kind": "delivery"}),
                               ("different ref", {"ref": REF + "-other"}),
                               ("different root", {"root": "cd" * 32})):
            with self.subTest(changed):
                self.refused(self.check(**changed), words)

    def test_a_changed_transaction_is_refused(self):
        for words, changed in (
                ("not in a validated ledger", {"validated": False}),
                ("failed on the ledger", {"code": "tecNO_PERMISSION"}),
                ("not an AccountSet", {"TransactionType": "Payment"}),
                ("not by a delegate", {"Delegate": None}),
                ("carries TickSize", {"TickSize": 5}),
                ("carries Domain", {"Domain": "61"}),
                ("carries SetFlag", {"SetFlag": 8}),
                ("carries Signers", {"Signers": []}),
                ("carries SourceTag", {"SourceTag": 1}),
                ("flags or a second memo", {"Flags": 0x40000000}),      # inside a Batch
                ("flags or a second memo", {"Memos": memos() + [{"Memo": {"MemoData": "00"}}]}),
                ("different kind", {"Memos": memos(kind="pickup")}),
                ("different ref", {"Memos": memos(ref=None)}),
                ("different shape", {"Memos": memos(bundle=ROOT)}),
                ("found 0", {"Memos": None})):
            with self.subTest(words, changed=changed):
                self.found = result(**changed)
                self.refused(self.check(), words)

    def test_no_delegation_in_that_ledger_is_refused(self):
        for rights in ("entryNotFound", [], ["Payment"], ["TrustlineAuthorize"]):
            with self.subTest(rights):
                self.rights = rights
                self.refused(self.check(), "holds no delegation")
        self.rights = "lgrNotFound"
        self.refused(self.check(), "could not say")

    def test_kind_ref_and_accounts_must_be_named(self):
        for changed in ({"ref": None}, {"kind": None}, {"carrier": None}, {"driver": "r"}):
            with self.subTest(changed), self.assertRaises(ValueError):
                self.check(**changed)

    def test_the_core_refuses_a_delegated_stamp(self):
        with mock.patch.object(stamp, "fetch_tx", lambda client, tx_hash: result()):
            self.refused(stamp.verify_stamp(None, TX, ROOT, CARRIER,
                                            expected_kind="delegated-pickup", expected_ref=REF),
                         "sent by a delegate")


class PretendHistory(PretendLedger):
    """Answers with self.history, for a server that holds every ledger from `starts` on."""

    def setUp(self):
        self.history, self.starts = [], 1
        self.patch("account_history", self.read)

    def read(self, client, account, first, last):
        if first != -1 and first < self.starts:
            raise LookupError("the server does not hold it all")
        return [entry for entry in self.history if first <= entry["ledger_index"] <= last]


class RosterTest(PretendHistory):

    def on(self, driver, shown, ledger=100, carrier=CARRIER):
        return driverkey.verify_on_roster(None, carrier, driver, shown, ledger)

    def test_a_proof_names_one_driver_only(self):
        roster = driverkey.make_roster(CARRIER, [ANN, BEN, OTHER])
        shown = json.dumps(driverkey.show_driver(roster, ANN))
        self.assertIn(ANN, shown)
        self.assertNotIn(BEN, shown)
        self.assertNotIn(OTHER, shown)
        with self.assertRaises(KeyError):
            driverkey.show_driver(roster, DOCK)

    def test_two_rosters_of_the_same_drivers_have_different_roots(self):
        self.assertNotEqual(driverkey.make_roster(CARRIER, [ANN]).root(),
                            driverkey.make_roster(CARRIER, [ANN]).root())

    def test_a_carrier_cannot_publish_a_roster_that_names_another(self):
        wallet = Wallet.create()
        with mock.patch.object(driverkey, "stamp") as sent:
            with self.assertRaises(ValueError):
                driverkey.publish_roster(None, wallet, driverkey.make_roster(CARRIER, [ANN]))
            sent.assert_not_called()
            roster = driverkey.make_roster(wallet.address, [ANN])
            driverkey.publish_roster(None, wallet, roster)
            sent.assert_called_once_with(None, wallet, roster.root(), "driver-roster")

    def test_the_roster_in_force_is_the_last_one_by_then(self):
        first, second = (driverkey.make_roster(CARRIER, who) for who in ([ANN, BEN], [BEN]))
        self.history = [rostered(first, 50), rostered(second, 80)]
        old, new = driverkey.show_driver(first, ANN), driverkey.show_driver(second, BEN)
        self.refused(self.on(ANN, old, 49), "had stamped no roster")
        self.passed(self.on(ANN, old, 50))
        self.passed(self.on(ANN, old, 79))
        self.refused(self.on(ANN, old, 80), "does not match the root")
        self.refused(self.on(BEN, driverkey.show_driver(first, BEN), 80), "does not match")
        self.passed(self.on(BEN, new, 80))

    def test_two_rosters_in_one_ledger_go_by_their_order_in_it(self):
        first, second = (driverkey.make_roster(CARRIER, [who]) for who in (ANN, BEN))
        self.history = [rostered(second, 50, 9), rostered(first, 50, 3)]
        self.passed(self.on(BEN, driverkey.show_driver(second, BEN)))
        self.refused(self.on(ANN, driverkey.show_driver(first, ANN)), "does not match")

    def test_only_the_carriers_own_good_stamps_count(self):
        good, bad = driverkey.make_roster(CARRIER, [ANN]), driverkey.make_roster(CARRIER, [BEN])
        for changed in ({"Delegate": BEN}, {"Account": OTHER}, {"code": "tecNO_TARGET"},
                        {"Memos": memos(bad.root(), "pickup", REF)}, {"Memos": None}):
            with self.subTest(changed):
                self.history = [rostered(good, 50), rostered(bad, 60, **changed)]
                self.passed(self.on(ANN, driverkey.show_driver(good, ANN)))
                self.refused(self.on(BEN, driverkey.show_driver(bad, BEN)), "does not match")

    def test_a_malformed_last_roster_is_refused_and_not_skipped(self):
        good = driverkey.make_roster(CARRIER, [ANN])
        broken = memos(good.root(), driverkey.ROSTER_KIND, None)
        broken[0]["Memo"]["MemoData"] = "00"
        self.history = [rostered(good, 50), rostered(good, 60, Memos=broken)]
        self.refused(self.on(ANN, driverkey.show_driver(good, ANN)), "malformed")

    def test_a_set_the_carrier_only_relayed_is_not_its_roster(self):
        # Any key can sign a set of kind "driver-roster" and have the carrier stamp it.
        good, hers = driverkey.make_roster(CARRIER, [ANN]), driverkey.make_roster(CARRIER, [BEN])
        relayed = memos(hers.root(), driverkey.ROSTER_KIND, None, bundle=ROOT)
        self.history = [rostered(good, 50), rostered(hers, 60, Memos=relayed), rostered(good, 70)]
        self.refused(self.on(BEN, driverkey.show_driver(hers, BEN), 60), "offline signatures")
        self.refused(self.on(ANN, driverkey.show_driver(good, ANN), 60), "offline signatures")
        self.passed(self.on(ANN, driverkey.show_driver(good, ANN), 70))

    def test_a_gap_in_the_history_is_refused(self):
        roster = driverkey.make_roster(CARRIER, [ANN])
        self.history, self.starts = [rostered(roster, 50)], 70
        self.refused(self.on(ANN, driverkey.show_driver(roster, ANN)), "does not hold it all")

    def test_a_proof_must_name_this_driver_and_this_carrier(self):
        roster = driverkey.make_roster(CARRIER, [ANN, BEN])
        self.history = [rostered(roster, 50)]
        self.refused(self.on(BEN, driverkey.show_driver(roster, ANN)), "not for " + BEN)
        self.refused(self.on(ANN, roster.disclose(["driver:" + ANN])), "is this carrier's")
        for shown in (None, {}, {"fields": []}, []):
            self.refused(self.on(ANN, shown), "not proven")
        # Another carrier stamps a copy of this carrier's roster as its own.
        self.history = [rostered(roster, 50, Account=OTHER)]
        self.refused(self.on(ANN, driverkey.show_driver(roster, ANN), carrier=OTHER),
                     "is this carrier's")
        off = Packet({"carrier": CARRIER, "driver:" + ANN: False})
        self.history = [rostered(off, 50)]
        self.refused(self.on(ANN, driverkey.show_driver(off, ANN)), "not for " + ANN)

    def test_a_dispatcher_signs_only_the_kinds_it_is_listed_for(self):
        desk = driverkey.limited("dispatcher", ["tender", "status"], until=CLOSED + 100)
        roster = driverkey.make_roster(CARRIER, [ANN], {BEN: desk})
        self.history = [rostered(roster, 50)]
        shown = driverkey.show_driver(roster, BEN)

        def on(kind, closed=CLOSED):
            with mock.patch.object(driverkey, "ledger_time", lambda *_: closed):
                return driverkey.verify_on_roster(None, CARRIER, BEN, shown, 100, kind)
        self.passed(on("tender"))
        self.assertEqual(on("status").details["entry"]["role"], "dispatcher")
        self.refused(on("invoice-approved"), "may not sign a record of kind")
        self.refused(on(None), "name the kind")
        self.refused(on("tender", CLOSED + 100), "its entry ended")

        def stuck(*_):
            raise LookupError("lgrNotFound")
        with mock.patch.object(driverkey, "ledger_time", stuck):
            self.refused(driverkey.verify_on_roster(None, CARRIER, BEN, shown, 100, "tender"),
                         "could not be read")
        # A driver's entry has no limits, whatever kind is named.
        self.passed(driverkey.verify_on_roster(None, CARRIER, ANN,
                                               driverkey.show_driver(roster, ANN), 100, "tender"))

    def test_a_limited_entry_is_checked_when_it_is_made_and_when_it_is_read(self):
        for bad in (("", ["tender"]), ("dispatcher", []), ("dispatcher", ["tender"], -5),
                    ("dispatcher", ["tender"], 1.5)):
            with self.assertRaises(ValueError):
                driverkey.limited(*bad)
        with self.assertRaises(ValueError):
            driverkey.make_roster(CARRIER, [ANN], {ANN: driverkey.limited("dispatcher", ["x"])})
        self.assertIsNone(driverkey.limited("dispatcher", ["tender"])["until"])
        for entry in ("yes", 1, {"role": "dispatcher"}, {"role": "d", "kinds": "tender",
                                                         "until": None}):
            odd = Packet({"carrier": CARRIER, "driver:" + BEN: entry})
            self.history = [rostered(odd, 50)]
            self.refused(driverkey.verify_on_roster(None, CARRIER, BEN,
                                                    driverkey.show_driver(odd, BEN), 100, "tender"),
                         "malformed")

    def test_an_empty_roster_cuts_everyone_off(self):
        full, empty = driverkey.make_roster(CARRIER, [ANN]), driverkey.make_roster(CARRIER, [])
        self.history = [rostered(full, 50), rostered(empty, 60)]
        self.refused(self.on(ANN, driverkey.show_driver(full, ANN)), "does not match")

    def test_now_needs_a_server_that_is_not_stuck(self):
        roster = driverkey.make_roster(CARRIER, [ANN])
        self.history = [rostered(roster, 50)]
        latest = {"validated": True, "ledger_index": 100, "ledger": {"close_time": CLOSED}}
        clock = mock.patch.object(net, "ripple_now", lambda: CLOSED + 5)
        for patch in (mock.patch.object(net, "ask_patiently", lambda *_: latest), clock):
            patch.start()
            self.addCleanup(patch.stop)
        verdict = self.on(ANN, driverkey.show_driver(roster, ANN), None)
        self.passed(verdict)
        self.assertEqual(verdict.details["judged_in_ledger"], 100)
        clock.stop()
        with mock.patch.object(net, "ripple_now", lambda: CLOSED + 500):
            self.refused(self.on(ANN, driverkey.show_driver(roster, ANN), None),
                         "seconds apart")
        clock.start()


class HandoffTest(PretendHistory):
    """The roster decides, and it is the one in force in the handoff's own ledger."""

    def setUp(self):
        super().setUp()
        self.first = driverkey.make_roster(CARRIER, [ANN])
        self.history = [rostered(self.first, 50), rostered(driverkey.make_roster(CARRIER, []), 80)]
        self.shown = driverkey.show_driver(self.first, ANN)
        self.asked = []

    def signed(self, name, ledger=60, ok=True, **details):
        """Make a core check answer without a ledger, and note what it was asked."""
        def check(*args, **named):
            self.asked.append((args[1:], named))
            return Verdict(ok, "signed", dict({"ledger_index": ledger, "memo": {}}, **details))
        self.patch(name, check)

    def handoff(self, others=(DOCK,), signatures=None, **changed):
        wanted = dict({"carrier": CARRIER, "driver": ANN, "others": others, "shown": self.shown,
                       "kind": "pickup", "ref": REF, "signatures": signatures}, **changed)
        return driverkey.verify_driver_handoff(None, TX, ROOT, **wanted)

    def alone(self, **changed):
        wanted = dict({"carrier": CARRIER, "driver": ANN, "shown": self.shown, "kind": "pickup",
                       "ref": REF}, **changed)
        return driverkey.verify_driver_stamp(None, TX, ROOT, **wanted)

    def test_a_batch_is_asked_for_exactly_these_accounts(self):
        self.signed("verify_cosign_batch")
        self.passed(self.handoff())
        (_, root, accounts), named = self.asked[0]
        self.assertEqual((root, set(accounts)), (ROOT, {ANN, DOCK}))
        self.assertEqual(named, {"expected_kind": "pickup", "expected_ref": REF,
                                 "exact_accounts": True})

    def test_a_handoff_after_the_cut_off_is_refused(self):
        for ledger, good in ((49, False), (50, True), (79, True), (80, False), (90, False)):
            with self.subTest(ledger):
                self.signed("verify_cosign_batch", ledger)
                self.assertEqual(self.handoff().ok, good)
                self.signed("verify_stamp", ledger, type="AccountSet")
                self.assertEqual(self.alone().ok, good)

    def test_a_bad_signature_is_refused_whatever_the_roster_says(self):
        self.signed("verify_cosign_batch", ok=False)
        self.refused(self.handoff(), "signed")
        self.signed("verify_stamp", ok=False)
        self.refused(self.alone(), "signed")

    def test_an_offline_handoff_names_exactly_its_parties(self):
        self.signed("verify_detached_bundle", parties=sorted([ANN, DOCK]))
        self.passed(self.handoff(signatures=["pretend"]))
        self.signed("verify_detached_bundle", parties=sorted([ANN, DOCK, OTHER]))
        self.refused(self.handoff(signatures=["pretend"]), "other parties")

    def test_a_handoff_has_two_sides(self):
        for others in ((), (ANN,)):
            self.refused(self.handoff(others=others), "two sides")

    def test_a_driver_stamp_is_an_account_set(self):
        self.signed("verify_stamp", type="Payment")
        self.refused(self.alone(), "not a stamp")

    def test_a_set_the_driver_only_relayed_is_not_the_drivers_stamp(self):
        self.signed("verify_stamp", type="AccountSet", memo={"bundle": ROOT})
        self.refused(self.alone(), "offline signatures")

    def test_kind_and_ref_must_be_named(self):
        for check in (self.handoff, self.alone):
            for changed in ({"ref": None}, {"kind": None}, {"carrier": "r"}):
                with self.subTest(changed), self.assertRaises(ValueError):
                    check(**changed)


class DeadZoneTest(PretendLedger):

    def signed_by(self, tx, wallet):
        plain = {key: value for key, value in tx.to_xrpl().items() if key != "TxnSignature"}
        return keypairs.is_valid_message(bytes.fromhex(encode_for_signing(plain)),
                                         bytes.fromhex(tx.txn_signature), wallet.public_key)

    def test_a_ticket_stamp_is_signed_with_no_network(self):
        with mock.patch("httpx.AsyncClient", side_effect=AssertionError("asked the network")):
            tx = driverkey.sign_ticket_stamp(DRIVER, 12, ROOT, "arrival", REF, 5000)
        self.assertTrue(self.signed_by(tx, DRIVER))
        sent = tx.to_xrpl()
        self.assertEqual((sent["Account"], sent["Sequence"], sent["TicketSequence"],
                          sent["LastLedgerSequence"], sent["Fee"]), (ANN, 0, 12, 5000, "10"))
        self.assertNotIn("Delegate", sent)
        self.assertEqual(stamp.parse_memo(sent), {"kind": "arrival", "ref": REF, "root": ROOT})

    def test_a_delegated_one_is_in_the_carriers_name(self):
        tx = driverkey.sign_ticket_stamp(DRIVER, 12, ROOT, "arrival", REF, 5000, carrier=CARRIER)
        self.assertTrue(self.signed_by(tx, DRIVER))
        self.assertEqual((tx.account, tx.delegate), (CARRIER, ANN))
        self.assertEqual(stamp.parse_memo(tx.to_xrpl())["kind"], "delegated-arrival")

    def test_a_ticket_stamp_needs_a_ref(self):
        for carrier in (None, CARRIER):
            with self.assertRaises(ValueError):
                driverkey.sign_ticket_stamp(DRIVER, 12, ROOT, "arrival", None, 5000,
                                            carrier=carrier)

    def test_a_ticket_stamp_needs_an_end(self):
        with self.assertRaises(ValueError):
            driverkey.sign_ticket_stamp(DRIVER, 12, ROOT, "arrival", REF, None)

    def test_ticket_numbers_come_from_the_ledger(self):
        made = result(Delegate=None)
        made["meta"]["AffectedNodes"] = [{"ModifiedNode": {"LedgerEntryType": "AccountRoot"}}] + [
            {"CreatedNode": {"LedgerEntryType": "Ticket", "NewFields": {"TicketSequence": n}}}
            for n in (9, 8)]
        self.patch("send", lambda *_: made)
        found = driverkey.make_tickets(None, DRIVER, 2)
        self.assertEqual((found["tickets"], found["hash"]), ([8, 9], TX))

    def test_last_ledger_follows_the_pace_of_the_ledger(self):
        def answer(client, request, not_yet):
            index = 5000 if request.ledger_index == "validated" else request.ledger_index
            return {"validated": True, "ledger_index": index, "ledger": {"close_time": index * 4}}
        self.patch("ask_patiently", answer)
        self.assertEqual(driverkey.last_ledger_in(None, 3600), 5900)
        self.assertEqual(driverkey.last_ledger_in(None, 1), 5001)


class CostTest(unittest.TestCase):

    def test_reserves(self):
        for structure, xrp in (("delegation", (2.2, 13, 241)), ("roster-accounts", (2, 11, 201)),
                               ("roster-keys", (1, 1, 1)), ("signer-list", (1.2, 1.2, 8.4))):
            self.assertEqual(tuple(driverkey.structure_cost(structure, n)["reserve_drops"] / 1e6
                                   for n in (1, 10, 200)), xrp)
        self.assertEqual([driverkey.structure_cost("signer-list", n)["accounts"]
                          for n in (32, 33)], [1, 2])
        # The 33rd key needs a second account as well as a second list.
        self.assertEqual([driverkey.structure_cost("signer-list", n)["add_one"]
                          for n in (31, 32, 33)], [1, 2, 1])
        with self.assertRaises(ValueError):
            driverkey.structure_cost("roster-keys", 0)


if __name__ == "__main__":
    unittest.main()
