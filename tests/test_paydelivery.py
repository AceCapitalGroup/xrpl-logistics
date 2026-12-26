"""
Offline tests for paydelivery.py. No network: sending and asking are replaced.

    python -m unittest discover -s tests

The ledger side is proven by examples/04_paydelivery.py, which runs on
testnet. The ledger answers built here have the shape seen there.
"""
import copy
import os
import sys
import unittest
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import AccountSet, Batch, Payment  # noqa: E402
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import net, paydelivery as pay, tokens  # noqa: E402
from xrpl_logistics.tokens import amount  # noqa: E402

ISSUER, BROKER, CARRIER, DRIVER, DOCK, ARBITER, HOLDBACK, STRANGER = (
    Wallet.create().address for _ in range(8))
CODE = net.new_secret()
ROOT, REF, HASH, SEQUENCE, NOW = "ab" * 32, "job-0a1b2c3d4e5f", "CD" * 32, 77, 851454940
PARTIES = [BROKER, CARRIER, ARBITER]


def usd(value):
    return amount(ISSUER, "USD", value)


def terms(**changes):
    facts = dict(payer=BROKER, carrier=CARRIER, amount=usd("1300"), condition=CODE.condition,
                 root=ROOT, kind="linehaul-lock", ref=REF)
    return pay.Terms(**dict(facts, **changes))


def memos(memo):
    """A memo the way a transaction on the ledger carries it."""
    return AccountSet(account=BROKER, memos=[memo]).to_xrpl()["Memos"]


def result(tx, meta=None, **changes):
    """A transaction result as the ledger gives it."""
    tx = dict({"Fee": "10", "date": NOW}, **tx)
    return dict({"hash": HASH, "ledger_index": 900, "validated": True, "tx_json": tx,
                 "meta": dict({"TransactionResult": "tesSUCCESS"}, **(meta or {}))}, **changes)


def escrow(**changes):
    """An open escrow on the agreed terms, as the ledger holds it."""
    entry = {"Account": BROKER, "Destination": CARRIER, "Amount": usd("1300").to_dict(),
             "Condition": CODE.condition, "CancelAfter": NOW + 3600, "PreviousTxnID": HASH}
    return dict(entry, **changes)


def create_tx(**changes):
    """The transaction that made that escrow."""
    return result(dict({"TransactionType": "EscrowCreate", "Account": BROKER,
                        "Sequence": SEQUENCE, "Memos": memos(terms().memo())}, **changes))


def closed(entry):
    """The metadata of an EscrowFinish that closed this escrow."""
    return {"AffectedNodes": [{"ModifiedNode": {"LedgerEntryType": "AccountRoot"}},
                              {"DeletedNode": {"LedgerEntryType": "Escrow",
                                               "FinalFields": entry}}]}


def finish_tx(**changes):
    return dict({"TransactionType": "EscrowFinish", "Account": DRIVER, "Owner": BROKER,
                 "OfferSequence": SEQUENCE}, **changes)


class Refusals(unittest.TestCase):

    def refused(self, verdict, *words):
        self.assertFalse(verdict.ok, verdict.reason)
        for word in words:
            self.assertIn(word, verdict.reason)


class TermsTest(unittest.TestCase):

    def test_bad_terms(self):
        for bad in ({"carrier": BROKER}, {"amount": usd("0")}, {"condition": "A0258020"},
                    {"condition": CODE.fulfillment}, {"ref": None}, {"ref": "two words"},
                    {"kind": "Linehaul"}, {"root": "ab"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                terms(**bad)

    def test_code_opens(self):
        self.assertTrue(pay.code_opens(CODE.condition, CODE.fulfillment))
        for bad in (net.new_secret().fulfillment, "", "00", CODE.condition,
                    CODE.fulfillment.lower(), CODE.fulfillment + "00"):
            self.assertFalse(pay.code_opens(CODE.condition, bad), bad)

    def test_lock_payment(self):
        broker = Wallet.create()
        with mock.patch.object(tokens, "send", lambda client, tx, wallet: tx.to_xrpl()):
            sent = pay.lock_payment(None, broker, terms(payer=broker.address), NOW + 60)
            with self.assertRaises(ValueError):
                pay.lock_payment(None, broker, terms(), NOW + 60)
        self.assertEqual((sent["Destination"], sent["Condition"], sent["CancelAfter"]),
                         (CARRIER, CODE.condition, NOW + 60))
        self.assertIsNone(pay._memo_problem(sent, ROOT, "linehaul-lock", REF))


class PrivateTest(unittest.TestCase):
    """A lock that does not point at the load."""

    def make(self):
        return pay.private_terms(BROKER, CARRIER, usd("1300"), CODE.condition, ROOT, REF)

    def test_the_memo_does_not_point_at_the_load(self):
        made, record = self.make()
        memo = str(memos(made.memo())).lower()
        self.assertNotIn(ROOT, memo)
        self.assertNotIn(REF.encode().hex(), memo)
        self.assertNotIn(REF, made.ref)
        self.assertEqual((made.kind, made.root), (pay.PRIVATE, record.root()))
        self.assertNotEqual(made.ref, self.make()[0].ref)       # a fresh label every time
        self.assertNotEqual(made.root, self.make()[0].root)     # and a fresh salt

    def test_the_record_ties_the_lock_to_the_load(self):
        made, record = self.make()
        shown = record.disclose(["load_root", "load_ref", "payer", "carrier"])
        self.assertTrue(pay.verify_private_record(made, shown, ROOT, REF))
        for root, ref in (("cd" * 32, REF), (ROOT, REF + "-x")):
            self.assertIn("another load", pay.verify_private_record(made, shown, root, ref).reason)
        other = pay.private_terms(ARBITER, CARRIER, usd("1300"), CODE.condition, ROOT, REF)[0]
        self.assertFalse(pay.verify_private_record(other, shown, ROOT, REF))
        self.assertFalse(pay.verify_private_record(
            made, record.disclose(["load_root", "load_ref"]), ROOT, REF))
        moved = terms(payer=ARBITER, root=made.root, kind=pay.PRIVATE, ref=made.ref)
        self.assertIn("other accounts", pay.verify_private_record(moved, shown, ROOT, REF).reason)

    def test_bad_input(self):
        for ref in ("", None):
            with self.assertRaises(ValueError):
                pay.private_terms(BROKER, CARRIER, usd("1300"), CODE.condition, ROOT, ref)
        with self.assertRaises(ValueError):
            pay.private_terms(BROKER, CARRIER, usd("1300"), CODE.condition, "ab", REF)


class LockTest(Refusals):

    def verify(self, tx=None, entry=None, open_until=NOW + 3600, **changes):
        made = {"TransactionType": "EscrowCreate", "Account": BROKER, "Sequence": SEQUENCE,
                "Memos": memos(terms().memo())}
        answer = entry if isinstance(entry, Exception) else {
            "validated": True, "node": escrow(**(entry or {}))}
        with mock.patch.object(pay, "fetch_tx", return_value=result(
                dict(made, **(tx or {})), **changes)), \
                mock.patch.object(pay, "ask_patiently", side_effect=[answer]) as asked, \
                mock.patch.object(pay, "ledger_time", return_value=NOW):
            verdict = pay.verify_lock(None, HASH, terms(), open_until)
        self.asked = asked.call_args[0][1].to_dict() if asked.called else None
        return verdict

    def test_good(self):
        verdict = self.verify()
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertEqual((verdict.details["sequence"], verdict.details["cancel_after"]),
                         (SEQUENCE, NOW + 3600))
        ticketed = self.verify(tx={"Sequence": 0, "TicketSequence": 12})
        self.assertEqual(ticketed.details["sequence"], 12)
        self.assertEqual(self.asked["escrow"]["seq"], 12)

    def test_wrong_terms(self):
        for entry, word in (
                ({"Destination": STRANGER}, "goes to"), ({"Account": STRANGER}, "is from"),
                ({"Amount": usd("1299").to_dict()}, "amount"), ({"Amount": "1300"}, "amount"),
                ({"Amount": amount(STRANGER, "USD", "1300").to_dict()}, "amount"),
                ({"Condition": net.new_secret().condition}, "condition"),
                ({"Condition": None}, "condition"), ({"FinishAfter": NOW + 10}, "before a date"),
                ({"TransferRate": 1010000000}, "fee"),
                ({"PreviousTxnID": "EF" * 32}, "not the one"),
                ({"CancelAfter": NOW + 3599}, "too early"), ({"CancelAfter": NOW}, "too early")):
            self.refused(self.verify(entry=entry), word)

    def test_passed_deadline_is_refused_whatever_the_carrier_asks_for(self):
        self.refused(self.verify(entry={"CancelAfter": NOW - 1}, open_until=0), "too early")

    def test_wrong_transaction(self):
        self.refused(self.verify(entry=LookupError("entryNotFound")), "no longer open")
        self.refused(self.verify(validated=False), "validated")
        self.refused(self.verify(tx={"TransactionType": "Payment"}), "Payment")
        self.refused(self.verify(tx={"Delegate": STRANGER}), "delegate")
        self.refused(self.verify(tx={"Memos": []}), "memo")
        other_job = {"Memos": memos(terms(ref="job-other").memo())}
        self.refused(self.verify(tx=other_job), "something else")
        self.refused(self.verify(meta={"TransactionResult": "tecNO_PERMISSION"}), "failed")


class PayoutTest(Refusals):

    def verify(self, tx=None, entry=None, meta=None, lock=None):
        answer = result(finish_tx(**(tx or {})), meta or closed(escrow(**(entry or {}))))
        with mock.patch.object(pay, "fetch_tx", side_effect=[answer, lock or create_tx()]):
            return pay.verify_payout(None, HASH, terms(), SEQUENCE)

    def test_good(self):
        verdict = self.verify()
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertIn(CARRIER, verdict.reason)

    def test_refused(self):
        self.refused(self.verify(tx={"OfferSequence": SEQUENCE + 1}), "different escrow")
        self.refused(self.verify(tx={"Owner": STRANGER}), "different escrow")
        self.refused(self.verify(tx={"TransactionType": "EscrowCancel"}), "EscrowCancel")
        self.refused(self.verify(meta={"AffectedNodes": []}), "closed no escrow")
        self.refused(self.verify(entry={"Destination": STRANGER}), "goes to")
        self.refused(self.verify(entry={"Amount": usd("1").to_dict()}), "amount")
        with mock.patch.object(pay, "fetch_tx", side_effect=LookupError("txnNotFound")):
            self.refused(pay.verify_payout(None, HASH, terms(), SEQUENCE), "not found")

    def test_a_lock_for_something_else_is_refused(self):
        for other in ({"root": "cd" * 32}, {"kind": "fuel-lock"}, {"ref": "job-other"}):
            lock = create_tx(Memos=memos(terms(**other).memo()))
            self.refused(self.verify(lock=lock), "something else")
        self.refused(self.verify(lock=create_tx(Memos=[])), "memo")
        self.refused(self.verify(lock=LookupError("txnNotFound")), "cannot be checked")


class DeliveryBatchTest(Refusals):

    def setUp(self):
        built = Batch(account=DRIVER, flags=BatchFlag.TF_ALL_OR_NOTHING, fee="425", sequence=9,
                      raw_transactions=pay._delivery_inner(terms(), SEQUENCE, DOCK, DRIVER,
                                                           CODE.fulfillment)).to_dict()
        for number, entry in enumerate(built["raw_transactions"], 10):
            entry["raw_transaction"].update(fee="0", signing_pub_key="", sequence=number,
                                            last_ledger_sequence=1020)
        self.built = built

    def check(self, **changes):
        return self.look(Batch.from_dict(dict(copy.deepcopy(self.built), **changes)))

    def look(self, batch, **options):
        return pay.check_delivery_batch(batch, terms(), SEQUENCE, DOCK, DRIVER, **options)

    def with_inner(self, number, **changes):
        inner = copy.deepcopy(self.built["raw_transactions"])
        inner[number]["raw_transaction"].update(changes)
        return inner

    def ending(self, end, *numbers):
        """The agreed Batch, with another end on these inner transactions."""
        built = copy.deepcopy(self.built)
        for number in numbers:
            built["raw_transactions"][number]["raw_transaction"]["last_ledger_sequence"] = end
        return Batch.from_dict(built)

    def test_good(self):
        verdict = self.check()
        self.assertTrue(verdict.ok, verdict.reason)

    def test_an_approval_that_could_be_used_later_is_refused(self):
        with mock.patch.object(net, "validated_ledger", lambda *_: (1000, 0)):
            for end, why in ((1001, None), (1040, None), (1041, "41 from now"),
                             (1000, "expired"), (None, "would never expire")):
                for number in range(3):          # one bad end is enough
                    verdict = self.look(self.ending(end, number), client="client")
                    self.assertEqual(verdict.ok, why is None, verdict.reason)
                    self.assertIn(why or "", verdict.reason)
            far = self.ending(1100, 0, 1, 2)
            self.assertTrue(self.look(far, client="client", max_window=100))
        self.assertFalse(self.look(self.ending(None, 0)))      # refused with no ledger to ask, too
        verdict = self.look(far)
        self.assertEqual((verdict.ok, verdict.details), (True, {
            "last_ledger": 1100, "expiry_checked": False}))
        with mock.patch.object(net, "validated_ledger", side_effect=LookupError("noNetwork")):
            self.assertIn("noNetwork", self.look(far, client="client").reason)

    def test_the_built_batch_has_an_end(self):
        asked = []
        with mock.patch.object(pay, "fill_batch", lambda client, batch, approvals, window:
                               asked.append((approvals, window))):
            for options in ({}, {"window": 5}):
                pay.build_delivery_batch(None, terms(), SEQUENCE, DOCK, DRIVER, CODE.fulfillment,
                                         **options)
        self.assertEqual(asked, [(1, 20), (1, 5)])

    def test_a_changed_batch_is_refused(self):
        payment = {"raw_transaction": Payment(account=DRIVER, destination=DOCK,
                                              amount="5000000").to_dict()}
        inner = self.built["raw_transactions"]
        self.refused(self.check(raw_transactions=inner + [payment]), "holds 4")
        self.refused(self.check(raw_transactions=inner[:2]), "holds 2")
        self.refused(self.check(raw_transactions=inner[:2] + [payment]), "transaction 3")
        self.refused(self.check(raw_transactions=self.with_inner(1, domain="00")), "transaction 2")
        self.refused(self.check(raw_transactions=self.with_inner(0, account=STRANGER)),
                     "transaction 1")
        self.refused(self.check(raw_transactions=self.with_inner(2, owner=STRANGER)),
                     "transaction 3")
        self.refused(self.check(raw_transactions=self.with_inner(2, offer_sequence=1)),
                     "transaction 3")
        self.refused(self.check(raw_transactions=self.with_inner(
            2, fulfillment=net.new_secret().fulfillment)), "does not open")
        self.refused(self.check(fee="5000000"), "fee")
        self.refused(self.check(account=DOCK), "driver's account")
        self.refused(self.check(flags=int(BatchFlag.TF_INDEPENDENT)), "all-or-nothing")

    def test_anything_more_on_the_batch_itself_is_refused(self):
        other = pay.build_memo("ee" * 32, "pickup", "job-other").to_dict()
        self.refused(self.check(memos=[other]), "Memos")
        self.refused(self.check(delegate=STRANGER), "Delegate")

    def test_one_account_cannot_be_dock_and_driver(self):
        batch = Batch.from_dict(self.built)
        self.refused(pay.check_delivery_batch(batch, terms(), SEQUENCE, DRIVER, DRIVER),
                     "two accounts")

    def test_a_changed_batch_is_not_signed(self):
        batch = Batch.from_dict(dict(self.built, fee="5000000"))
        driver = mock.Mock(address=DRIVER)
        with mock.patch.object(pay, "send_batch") as sent:
            with self.assertRaises(ValueError):
                pay.submit_delivery_batch(None, batch, driver, terms(), SEQUENCE, DOCK)
            for latest, why in ((900, "120 from now"), (1020, "expired")):
                with mock.patch.object(net, "validated_ledger",
                                       lambda *_: (latest, 0)), \
                        self.assertRaisesRegex(ValueError, why):
                    pay.submit_delivery_batch("client", Batch.from_dict(self.built), driver,
                                              terms(), SEQUENCE, DOCK)
        sent.assert_not_called()

    def verify(self, outer=None, last=None, applied=None, sequence=SEQUENCE, lock=None,
               **changes):
        raw = [{"RawTransaction": tx.to_xrpl()}
               for tx in Batch.from_dict(self.built).raw_transactions]
        tx = dict({"TransactionType": "Batch", "Account": DRIVER, "RawTransactions": raw,
                   "Flags": int(BatchFlag.TF_ALL_OR_NOTHING)}, **(outer or {}))
        inner = [result(entry["RawTransaction"]) for entry in raw]
        inner[2]["meta"].update(closed(escrow(**(last or {}))))
        answers = [result(tx, **changes), lock or create_tx()]
        with mock.patch.object(pay, "fetch_tx", side_effect=answers), \
                mock.patch.object(pay, "batch_inner", side_effect=[applied or inner]):
            return pay.verify_delivery_batch(None, HASH, terms(), sequence, DOCK, DRIVER)

    def test_verify(self):
        verdict = self.verify()
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertEqual(len(verdict.details["stamps"]), 2)
        for entry in self.built["raw_transactions"]:        # an older Batch, with no end inside
            del entry["raw_transaction"]["last_ledger_sequence"]
        self.assertTrue(self.verify())

    def test_verify_refuses(self):
        self.refused(self.verify(applied=LookupError("not found")), "did nothing")
        self.refused(self.verify(outer={"Flags": int(BatchFlag.TF_INDEPENDENT)}), "all-or-nothing")
        self.refused(self.verify(outer={"TransactionType": "EscrowFinish"}), "EscrowFinish")
        self.refused(self.verify(outer={"Delegate": STRANGER}), "delegate")
        other = memos(pay.build_memo("ee" * 32, "pickup", "job-other"))
        self.refused(self.verify(outer={"Memos": other}), "itself carries Memos")
        self.refused(self.verify(validated=False), "validated")
        self.refused(self.verify(sequence=SEQUENCE + 1), "transaction 3")
        self.refused(self.verify(last={"Destination": STRANGER}), "goes to")
        fuel = create_tx(Memos=memos(terms(kind="fuel-lock").memo()))
        self.refused(self.verify(lock=fuel), "something else")


class HoldbackTest(Refusals):

    def verify(self, account=None, objects=None, held="200", parties=PARTIES, signers=None,
               **listed):
        """verify_holdback against a sound account, with something changed."""
        root = dict({"Flags": pay.LSF_DISABLE_MASTER}, **(account or {}))
        signer_list = {"LedgerEntryType": "SignerList", "SignerQuorum": 2, "SignerEntries": [
            {"SignerEntry": {"Account": party, "SignerWeight": 1}} for party in PARTIES]}
        owned = [dict(signer_list, **(signers or {})), {"LedgerEntryType": "RippleState"}]
        answers = [{"validated": True, "ledger_index": 900, "account_data": root},
                   dict({"validated": True, "account_objects": owned + (objects or [])}, **listed)]
        with mock.patch.object(pay, "ask_patiently", side_effect=answers) as asked, \
                mock.patch.object(pay, "balance", return_value=Decimal(held)) as balance:
            verdict = pay.verify_holdback(None, HOLDBACK, parties, usd("200"))
        self.ledgers = [call[0][1].ledger_index for call in asked.call_args_list] + [
            call[0][4] for call in balance.call_args_list]
        return verdict

    def test_good(self):
        verdict = self.verify()
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertEqual(self.ledgers, ["validated", 900, 900])     # one ledger, not three

    def test_another_way_in_is_refused(self):
        self.refused(self.verify(account={"Flags": 0}), "master key")
        self.refused(self.verify(account={"RegularKey": STRANGER}), "regular key")
        for left_behind in ("Check", "Delegate", "Offer", "NFTokenOffer", "Ticket", "SignerList",
                            "RippleState"):
            self.refused(self.verify(objects=[{"LedgerEntryType": left_behind}]), "nothing else")
        self.refused(self.verify(marker="more"), "nothing else")

    def test_wrong_signers_are_refused(self):
        self.refused(self.verify(signers={"SignerQuorum": 1}), "signer list")
        heavy = [{"SignerEntry": {"Account": party, "SignerWeight": weight}}
                 for party, weight in zip(PARTIES, (1, 1, 2))]
        self.refused(self.verify(signers={"SignerEntries": heavy}), "signer list")
        self.refused(self.verify(parties=[BROKER, CARRIER, STRANGER]), "signer list")
        self.refused(self.verify(parties=PARTIES[:2]), "signer list")
        self.refused(self.verify(parties=[]), "signer list")

    def test_wrong_balance_and_no_answer(self):
        self.refused(self.verify(held="199.99"), "holds 199.99")
        self.refused(self.verify(validated=False), "validated")
        with mock.patch.object(pay, "ask_patiently", side_effect=LookupError("actNotFound")):
            self.refused(pay.verify_holdback(None, HOLDBACK, PARTIES, usd("200")), "actNotFound")

    def test_open_needs_three_parties(self):
        account = Wallet.create()
        for parties in (PARTIES[:2], [BROKER, BROKER, ARBITER], [account.address, *PARTIES[:2]]):
            with self.assertRaises(ValueError):
                pay.open_holdback(None, account, ISSUER, "USD", parties)


class ReleaseTest(Refusals):

    def verify(self, tx=None, delivered="50", signed=(ARBITER, CARRIER), named=(CARRIER, ARBITER)):
        paid = dict({"TransactionType": "Payment", "Account": HOLDBACK, "Destination": CARRIER,
                     "Memos": memos(pay.build_memo(ROOT, pay.RELEASE, REF)),
                     "Signers": [{"Signer": {"Account": who}} for who in signed]},
                    **(tx or {}))
        answer = result(paid, {"delivered_amount": usd(delivered).to_dict()})
        with mock.patch.object(pay, "fetch_tx", return_value=answer):
            return pay.verify_release(None, HASH, HOLDBACK, CARRIER, usd("50"), named, ROOT, REF)

    def test_good(self):
        verdict = self.verify()
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertEqual(verdict.details["signers"], sorted([ARBITER, CARRIER]))

    def test_refused(self):
        self.refused(self.verify(named=(BROKER, CARRIER)), "not by the parties named")
        self.refused(self.verify(named=()), "not by the parties named")
        self.refused(self.verify(signed=(), named=()), "one key")
        self.refused(self.verify(delivered="5"), "delivered")
        self.refused(self.verify(tx={"SendMax": usd("200").to_dict()}), "cost the holdback more")
        self.refused(self.verify(tx={"Destination": STRANGER}), STRANGER)
        self.refused(self.verify(tx={"Account": STRANGER}), STRANGER)
        self.refused(self.verify(tx={"Delegate": STRANGER}), "delegate")
        lock_memo = {"Memos": memos(terms().memo())}
        self.refused(self.verify(tx=lock_memo), "something else")

    def test_two_signatures_on_one_payment(self):
        parties = [Wallet.create(), Wallet.create()]
        payment = Payment(account=HOLDBACK, destination=CARRIER, amount=usd("50"), fee="30",
                          sequence=5, last_ledger_sequence=100)
        with mock.patch.object(pay, "send", lambda client, tx: tx):
            sent = pay.submit_release(None, payment, [pay.sign_release(party, payment)
                                                      for party in parties])
        self.assertTrue(sent.is_signed())
        self.assertEqual({signer.account for signer in sent.signers},
                         {party.address for party in parties})


if __name__ == "__main__":
    unittest.main()
