"""
Offline tests for detention.py. No network: a small made-up ledger answers.

    python -m unittest discover -s tests

The core's own checks run on that ledger too, so a co-sign here has to pass
the same rules as a real one. The ledger side is proven by
examples/09_detention.py, which runs on testnet.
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

from xrpl.models.requests import AccountInfo  # noqa: E402
from xrpl_logistics import detention as det, handoff, net, paydelivery as pay, stamp  # noqa: E402
from xrpl_logistics.stamp import build_memo  # noqa: E402

W = {role: Wallet.create() for role in ("shipper", "carrier", "facility", "driver", "issuer",
                                        "stranger", "arbiter", "fund")}
SHIPPER, CARRIER, FACILITY, DRIVER, ISSUER, STRANGER, ARBITER, FUND = (
    wallet.address for wallet in W.values())
NOW, REF, INNER = 851454940, "appt-0a1b2c3d4e5f", net.TF_INNER_BATCH_TXN
DOCK_CODE, DRIVER_CODE = net.new_secret(), net.new_secret()


def terms(**changes):
    facts = dict(shipper=SHIPPER, carrier=CARRIER, facility=FACILITY, driver=DRIVER,
                 issuer=ISSUER, currency="USD", appointment=NOW, arrive_by=NOW + 1800,
                 free_seconds=7200, hourly_rate="75.00", cap="300.00")
    return det.Terms(**dict(facts, **changes))


def deposits(**changes):
    facts = dict(carrier_deposit="150.00", shipper_deposit="250.00", load_by=NOW + 14400,
                 arrive_condition=DOCK_CODE.condition, depart_condition=DRIVER_CODE.condition)
    return det.Deposits(**dict(facts, **changes))


PACKET = det.make_packet(terms(), deposits(), {"load": "LOAD-TEST-0001"})
SHOWN = PACKET.disclose([det.TERMS_FIELD, det.DEPOSITS_FIELD])
MADE = det.Appointment(PACKET.root(), REF, SHOWN)

DEADLINE = NOW + 1800 + 7200 + 14400 + 3600     # the longest wait at 75 an hour, and one hour more


def fund_terms(**changes):
    return det.Fund(**dict(dict(account=FUND, arbiter=ARBITER, refund_after=DEADLINE), **changes))


def with_fund(ref=REF, **changes):
    """The same appointment, with the cap locked in a fund."""
    packet = det.make_packet(terms(), load={"load": "LOAD-TEST-0002"}, fund=fund_terms(**changes))
    return det.Appointment(packet.root(), ref, packet.disclose([det.TERMS_FIELD, det.FUND_FIELD]))


LOCKED = with_fund()


def memos(kind, root=None, ref=REF, bundle=None):
    """A stamp memo the way a transaction on the ledger carries it."""
    memo = build_memo(root or MADE.root, kind, ref, bundle)
    return AccountSet(account=DRIVER, memos=[memo]).to_xrpl()["Memos"]


def usd(value):
    return {"currency": "USD", "issuer": ISSUER, "value": value}


class Ledger:
    """A made-up ledger: transactions by hash, and what each account sent."""

    def __init__(self):
        self.by_hash, self.sent, self.count = {}, {}, 0

    def put(self, tx, at, when, meta=None, tx_hash=None):
        """Add one validated transaction."""
        self.count += 1
        tx = dict({"Fee": "10", "Sequence": self.count}, **tx)
        tx_hash = tx_hash or f"{self.count:064X}"
        self.by_hash[tx_hash] = entry = {
            "hash": tx_hash, "ledger_index": at, "validated": True, "tx_json": dict(tx, date=when),
            "meta": dict({"TransactionResult": "tesSUCCESS", "AffectedNodes": []}, **(meta or {}))}
        self.sent.setdefault(tx["Account"], []).append(entry)
        return entry

    def batch(self, inner, at, when, account=DRIVER):
        """Add an all-or-nothing Batch and everything in it."""
        raw = []
        for tx in inner:
            self.count += 1
            raw.append(dict({"Fee": "0", "SigningPubKey": "", "Flags": INNER,
                             "Sequence": self.count}, **tx))
        outer = self.put({"TransactionType": "Batch", "Account": account,
                          "Flags": int(BatchFlag.TF_ALL_OR_NOTHING),
                          "RawTransactions": [{"RawTransaction": tx} for tx in raw]}, at, when)
        for tx in raw:
            self.put(tx, at, when, {"ParentBatchID": outer["hash"]}, net.tx_id(tx))
        return outer["hash"]

    def cosign(self, kind, at, when, accounts=(DRIVER, FACILITY), extra=(), **labels):
        """Add a co-sign. `extra` are other transactions in the same Batch."""
        return self.batch([{"TransactionType": "AccountSet", "Account": account,
                            "Memos": memos(kind, **labels)} for account in accounts] + list(extra),
                          at, when)

    def alone(self, kind, at, when, account=DRIVER, **labels):
        """Add one account's own stamp."""
        return self.put({"TransactionType": "AccountSet", "Account": account,
                         "Memos": memos(kind, **labels)}, at, when)["hash"]

    def fetch(self, client, tx_hash):
        if tx_hash not in self.by_hash:
            raise LookupError("txnNotFound")
        return self.by_hash[tx_hash]

    def history(self, client, account, last):
        return [entry for entry in self.sent.get(account, []) if entry["ledger_index"] <= last]


class OnLedger(unittest.TestCase):
    """Every lookup, here and in the core, goes to the made-up ledger."""

    def setUp(self):
        self.ledger = Ledger()
        for module in (det, handoff, stamp, net):
            patch = mock.patch.object(module, "fetch_tx", self.ledger.fetch)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(det, "full_history", self.ledger.history)
        patch.start()
        self.addCleanup(patch.stop)

    def refused(self, verdict, *words):
        self.assertFalse(verdict.ok, verdict.reason)
        for word in words:
            self.assertIn(word, verdict.reason)

    def passed(self, verdict):
        self.assertTrue(verdict.ok, verdict.reason)
        return verdict.details


class TermsTest(unittest.TestCase):

    def test_bad_terms(self):
        for bad in ({"facility": DRIVER}, {"facility": CARRIER}, {"driver": SHIPPER},
                    {"carrier": SHIPPER}, {"driver": "someone"}, {"issuer": None},
                    {"arrive_by": NOW - 1}, {"free_seconds": -1}, {"free_seconds": True},
                    {"appointment": 1.5}, {"hourly_rate": 75}, {"hourly_rate": "0"},
                    {"hourly_rate": "75.005"}, {"cap": "-1"}, {"cap": "1e9"}, {"cap": "NaN"},
                    {"cap": "\u0661"}, {"currency": "XRP"}, {"currency": None},
                    {"currency": "DOLLARS"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                terms(**bad)

    def test_one_side_may_use_one_account(self):
        terms(driver=CARRIER, facility=SHIPPER)

    def test_bad_deposits(self):
        for bad in ({"carrier_deposit": "0.00"}, {"shipper_deposit": 250}, {"load_by": "soon"},
                    {"arrive_condition": DOCK_CODE.fulfillment}, {"arrive_condition": None},
                    {"arrive_condition": DRIVER_CODE.condition}):
            with self.assertRaises(ValueError, msg=str(bad)):
                deposits(**bad)

    def test_the_terms_come_out_of_the_record(self):
        self.assertEqual((MADE.terms, MADE.deposits), (terms(), deposits()))
        changed = copy.deepcopy(SHOWN)
        next(field for field in changed["fields"] if field["name"] == det.TERMS_FIELD)[
            "value"]["cap"] = "3000.00"
        for root, ref, shown in ((MADE.root, REF, changed), ("ab" * 32, REF, SHOWN),
                                 (MADE.root, None, SHOWN), (MADE.root, "two words", SHOWN),
                                 (MADE.root, REF, PACKET.disclose([det.DEPOSITS_FIELD]))):
            with self.assertRaises(ValueError):
                det.Appointment(root, ref, shown)

    def test_deposits_are_optional(self):
        packet = det.make_packet(terms())
        made = det.Appointment(packet.root(), REF, packet.disclose([det.TERMS_FIELD]))
        self.assertIsNone(made.deposits)
        with self.assertRaises(ValueError):
            det.verify_deposits(None, "00" * 32, made)

    def test_malformed_terms_in_a_signed_record(self):
        early = det.make_packet(terms(), deposits(load_by=NOW + 1800))
        extra = det.Packet({det.TERMS_FIELD: dict(vars(terms()), tip="5.00")})
        for packet, names in ((early, [det.TERMS_FIELD, det.DEPOSITS_FIELD]),
                              (extra, [det.TERMS_FIELD])):
            with self.assertRaises(ValueError):
                det.Appointment(packet.root(), REF, packet.disclose(names))


class AmountTest(unittest.TestCase):

    def due(self, arrived, departed, **changes):
        got = det.amount_due(terms(**changes), NOW + arrived, NOW + departed)
        return got["billable_seconds"], got["amount"], got["capped"]

    def test_the_arithmetic(self):
        for arrived, departed, want in (
                (0, 7200, (0, "0.00", False)),              # exactly the free time
                (0, 7201, (1, "0.02", False)),              # rounded down from 0.0208
                (0, 9000, (1800, "37.50", False)),
                (600, 9000, (1200, "25.00", False)),        # the clock starts at the arrival
                (-3600, 9000, (1800, "37.50", False)),      # but never before the appointment
                (-3600, -60, (0, "0.00", False)),           # and it does not run backwards
                (0, 21600, (14400, "300.00", False)),       # exactly the cap
                (0, 21700, (14500, "300.00", True)),
                (1800, 9001, (1, "0.02", False)),           # on the last second of on time
                (1801, 90000, (0, "0.00", False))):         # late: nothing is owed
            self.assertEqual(self.due(arrived, departed), want, (arrived, departed))

    def test_details(self):
        got = det.amount_due(terms(), NOW + 1801, NOW + 30000)
        self.assertFalse(got["on_time"])
        got = det.amount_due(terms(cap="10.00"), NOW, NOW + 9100)
        self.assertEqual((got["waited_seconds"], got["billable_minutes"], got["before_cap"],
                          got["amount"]), (9100, "31.67", "39.58", "10.00"))

    def test_no_float_creeps_in(self):
        self.assertEqual(self.due(0, 7200 + 3600, hourly_rate="0.10")[1], "0.10")
        self.assertEqual(self.due(0, 7200 + 3 * 3600, hourly_rate="0.10")[1], "0.30")

    def test_backwards(self):
        for departed in (0, -1):
            with self.assertRaises(ValueError):
                self.due(0, departed)


class WaitTest(OnLedger):

    def setUp(self):
        super().setUp()
        self.arrive = self.ledger.cosign("arrive", 100, NOW)
        self.depart = self.ledger.cosign("depart", 200, NOW + 9000)

    def wait(self, arrive=None, depart=None, made=MADE):
        return det.verify_wait(None, made, arrive or self.arrive, depart or self.depart)

    def test_good(self):
        found = self.passed(self.wait())
        self.assertEqual((found["amount"], found["arrived"], found["departed"]),
                         ("37.50", NOW, NOW + 9000))
        self.assertEqual(found["signed_by_the_driver_alone"], [])

    def test_wrong_evidence(self):
        cosign = self.ledger.cosign
        self.refused(self.wait(arrive=self.depart), "arrive", "kind")
        self.refused(self.wait(depart=self.arrive), "depart", "kind")
        self.refused(self.wait(arrive="00" * 32), "not found")
        self.refused(self.wait(arrive=cosign("arrive", 90, NOW - 9, ref="appt-other")), "ref")
        self.refused(self.wait(arrive=cosign("arrive", 90, NOW - 9, root="cd" * 32)), "root")
        self.refused(self.wait(arrive=cosign("arrive", 90, NOW - 9, (DRIVER, STRANGER))),
                     "not signed by " + FACILITY)
        self.refused(self.wait(arrive=cosign("arrive", 90, NOW - 9, (STRANGER, FACILITY))),
                     "not signed by " + DRIVER)
        self.refused(self.wait(arrive=cosign("arrive", 90, NOW - 9, (DRIVER, FACILITY, STRANGER))),
                     "not named here")

    def test_another_appointment(self):
        other = det.Appointment(MADE.root, "appt-other", SHOWN)
        self.refused(self.wait(made=other), "ref")
        packet = det.make_packet(terms(hourly_rate="150.00"))
        other = det.Appointment(packet.root(), REF, packet.disclose([det.TERMS_FIELD]))
        self.refused(self.wait(made=other), "root")

    def test_departure_not_after_arrival(self):
        for when in (NOW, NOW - 60):
            self.refused(self.wait(depart=self.ledger.cosign("depart", 101, when)), "not after")

    def test_only_the_first_counts(self):
        late = self.ledger.cosign("depart", 300, NOW + 20000)
        self.refused(self.wait(depart=late), "earlier depart", "ledger 200")
        self.passed(self.wait())
        again = self.ledger.cosign("arrive", 150, NOW + 3000)
        self.refused(self.wait(arrive=again), "earlier arrive", "ledger 100")

    def test_an_earlier_one_in_another_shape_counts_too(self):
        payment = {"TransactionType": "Payment", "Account": STRANGER, "Destination": DRIVER,
                   "Amount": "1"}
        for shape in ({"accounts": (DRIVER, FACILITY, STRANGER)}, {"extra": [payment]}):
            self.ledger.cosign("depart", 180, NOW + 5000, **shape)
            self.refused(self.wait(), "earlier depart", "ledger 180")
            self.ledger.sent[DRIVER].pop()

    def test_what_does_not_count_as_an_earlier_one(self):
        add = self.ledger
        add.cosign("depart", 150, NOW + 60, (DRIVER, STRANGER))         # with another dock
        add.cosign("depart", 151, NOW + 61, ref="appt-other")
        add.alone("depart", 152, NOW + 62)                              # the driver, by itself
        add.alone("depart-alone", 153, NOW + 63)
        add.alone("depart", 154, NOW + 64, bundle="cd" * 32)            # only relayed
        add.put({"TransactionType": "AccountSet", "Account": DRIVER}, 155, NOW + 65)
        said = {"TransactionType": "AccountSet", "Memos": memos("depart")}
        add.batch([dict(said, Account=DRIVER),                          # a delegate, not the dock
                   dict(said, Account=FACILITY, Delegate=DRIVER)], 156, NOW + 66)
        self.passed(self.wait())

    def test_a_history_with_a_gap_is_refused(self):
        with mock.patch.object(det, "full_history", side_effect=LookupError("a gap")):
            self.refused(self.wait(), "a gap")


class ClaimTest(OnLedger):

    def setUp(self):
        super().setUp()
        self.arrive = self.ledger.alone("arrive-alone", 100, NOW)
        self.depart = self.ledger.alone("depart-alone", 200, NOW + 9000)

    def claim(self, arrive=None, depart=None):
        return det.verify_claim(None, MADE, arrive or self.arrive, depart or self.depart)

    def test_a_claim_says_what_it_is(self):
        verdict = self.claim()
        self.assertIn("ONE-SIDED", verdict.reason)
        self.assertIn("would be 37.50", verdict.reason)
        self.assertEqual(self.passed(verdict)["signed_by_the_driver_alone"], ["arrive", "depart"])

    def test_half_a_claim(self):
        signed_in = self.ledger.cosign("arrive", 110, NOW + 60)
        found = self.passed(self.claim(arrive=signed_in))
        self.assertEqual(found["signed_by_the_driver_alone"], ["depart"])

    def test_a_stamp_after_the_dock_signed_the_same_event_is_refused(self):
        self.ledger.cosign("depart", 150, NOW + 8000)
        self.refused(self.claim(), "earlier depart", "ledger 150")
        self.ledger.sent[DRIVER].pop()
        self.ledger.cosign("depart", 150, NOW + 8000, (DRIVER, STRANGER))   # not the agreed dock
        self.passed(self.claim())

    def test_a_claim_is_never_an_agreed_wait(self):
        self.refused(det.verify_wait(None, MADE, self.arrive, self.depart), "arrive")
        self.refused(det.verify_payment(None, "11" * 32, "22" * 32, MADE, self.arrive,
                                        self.depart), "no agreed wait")

    def test_refused(self):
        stranger = self.ledger.alone("arrive-alone", 90, NOW - 9, STRANGER)
        self.refused(self.claim(arrive=stranger), "not by " + DRIVER)
        self.refused(self.claim(arrive=self.ledger.alone("arrive", 90, NOW - 9)), "kind")
        relayed = self.ledger.alone("arrive-alone", 90, NOW - 9, bundle="cd" * 32)
        self.refused(self.claim(arrive=relayed), "relayed")
        delegated = self.ledger.put({"TransactionType": "AccountSet", "Account": DRIVER,
                                     "Delegate": STRANGER, "Memos": memos("arrive-alone")}, 90, NOW)
        self.refused(self.claim(arrive=delegated["hash"]), "delegate")
        self.refused(self.claim(depart=self.ledger.alone("depart-alone", 300, NOW + 20000)),
                     "earlier depart-alone")
        other = self.ledger.alone("arrive-alone", 90, NOW - 9, ref="appt-other")
        self.refused(self.claim(arrive=other), "ref")

    def test_what_the_driver_did_not_say_is_not_an_earlier_stamp(self):
        said = {"TransactionType": "AccountSet", "Account": DRIVER, "Memos": memos("depart-alone")}
        self.ledger.put(dict(said, Delegate=STRANGER), 150, NOW + 60)
        self.ledger.put(said, 151, NOW + 61, {"TransactionResult": "tecINSUFF_FEE"})
        self.passed(self.claim())
        self.ledger.put(said, 152, NOW + 62)
        self.refused(self.claim(), "ledger 152")

    def test_stamp_alone(self):
        with mock.patch.object(det, "stamp", lambda client, wallet, *what: what):
            self.assertEqual(det.stamp_alone(None, W["driver"], MADE, "arrive"),
                             (MADE.root, "arrive-alone", REF))
            for wallet, event in ((W["facility"], "arrive"), (W["driver"], "arrive-alone")):
                with self.assertRaises(ValueError):
                    det.stamp_alone(None, wallet, MADE, event)


class DepositTest(OnLedger):

    def setUp(self):
        super().setUp()
        self.inner = [tx.to_xrpl() for tx in det._deposit_inner(MADE)]
        for tx in self.inner:
            tx.pop("SigningPubKey", None), tx.pop("Flags", None)
        self.hash = self.ledger.batch(self.inner, 100, NOW - 600, SHIPPER)

    def built(self, **changes):
        """The agreed Batch as it goes to the carrier, with changes."""
        batch = Batch(account=SHIPPER, flags=BatchFlag.TF_ALL_OR_NOTHING, fee="60", sequence=9,
                      raw_transactions=det._deposit_inner(MADE)).to_dict()
        for number, entry in enumerate(batch["raw_transactions"], 10):
            entry["raw_transaction"].update(fee="0", signing_pub_key="", sequence=number,
                                            last_ledger_sequence=1020)
        return dict(batch, **changes)

    def look(self, batch, latest=1000):
        with mock.patch.object(net, "validated_ledger", lambda client: (latest, NOW)):
            return det.check_deposit_batch("client", Batch.from_dict(batch), MADE)

    def test_who_locks_what(self):
        paid, arrive, depart = self.inner
        self.assertEqual((paid["Account"], paid["Destination"], paid["Amount"]["value"]),
                         (CARRIER, SHIPPER, "150"))
        self.assertEqual((arrive["Account"], arrive["Destination"], arrive["Amount"]["value"],
                          arrive["CancelAfter"], arrive["Condition"]),
                         (SHIPPER, CARRIER, "400", NOW + 1800, DOCK_CODE.condition))
        self.assertEqual((depart["Account"], depart["Destination"], depart["Amount"]["value"],
                          depart["CancelAfter"], depart["Condition"]),
                         (CARRIER, SHIPPER, "250", NOW + 14400, DRIVER_CODE.condition))

    def test_the_look_before_signing(self):
        self.assertEqual(self.passed(self.look(self.built())), {"last_ledger": 1020})
        payment = {"raw_transaction": Payment(account=CARRIER, destination=SHIPPER,
                                              amount="5000000").to_dict()}
        inner = self.built()["raw_transactions"]
        self.refused(self.look(self.built(raw_transactions=inner + [payment])), "holds 4")
        self.refused(self.look(self.built(raw_transactions=inner[:2])), "holds 2")
        for number, change in ((0, {"amount": usd("151")}), (0, {"destination": STRANGER}),
                               (1, {"amount": usd("399")}), (1, {"cancel_after": NOW + 60}),
                               (1, {"condition": net.new_secret().condition}),
                               (2, {"destination": STRANGER}), (2, {"finish_after": NOW + 60}),
                               (2, {"cancel_after": NOW + 99999})):
            bent = copy.deepcopy(inner)
            bent[number]["raw_transaction"].update(change)
            self.refused(self.look(self.built(raw_transactions=bent)), f"transaction {number + 1}")
        self.refused(self.look(self.built(account=CARRIER)), "from the shipper")
        self.refused(self.look(self.built(flags=int(BatchFlag.TF_INDEPENDENT))), "all-or-nothing")
        noted = [build_memo(MADE.root, "arrive", REF).to_dict()]
        self.refused(self.look(self.built(memos=noted)), "Memos")
        self.refused(self.look(self.built(fee="5000001")), "fee")

    def test_an_approval_that_could_be_used_later_is_refused(self):
        self.refused(self.look(self.built(), latest=1020), "expired")
        self.refused(self.look(self.built(), latest=900), "from now")
        endless = self.built()
        del endless["raw_transactions"][2]["raw_transaction"]["last_ledger_sequence"]
        self.refused(self.look(endless), "never expire")

    def test_nothing_is_signed_unless_it_passes(self):
        bad = Batch.from_dict(self.built(fee="5000001"))
        with mock.patch.object(net, "validated_ledger", lambda client: (1000, NOW)), \
                mock.patch.object(det, "send_batch") as sent, self.assertRaises(ValueError):
            det.submit_deposits("client", bad, W["shipper"], MADE)
        sent.assert_not_called()

    def test_verify_deposits(self):
        locks = self.passed(det.verify_deposits(None, self.hash, MADE))["locks"]
        self.assertEqual((locks["arrive"]["owner"], locks["depart"]["owner"]), (SHIPPER, CARRIER))
        other = det.Appointment(MADE.root, "appt-other", SHOWN)
        self.refused(det.verify_deposits(None, self.hash, other), "transaction 1")
        self.refused(det.verify_deposits(None, "00" * 32, MADE), "txnNotFound")
        carrier_sent = self.ledger.batch(self.inner, 101, NOW, CARRIER)
        self.refused(det.verify_deposits(None, carrier_sent, MADE), "not from the shipper")
        self.ledger.by_hash[self.hash]["meta"]["TransactionResult"] = "tecINSUFF_FEE"
        self.refused(det.verify_deposits(None, self.hash, MADE), "failed")

    def end(self, event, how, **changes):
        """A transaction that closed one lock. `changes` go on the escrow it closed."""
        lock = det.verify_deposits(None, self.hash, MADE).details["locks"][event]
        gone = dict({"PreviousTxnID": lock["hash"]}, **changes)
        return self.ledger.put({"TransactionType": how, "Account": STRANGER,
                                "Owner": lock["owner"], "OfferSequence": lock["sequence"]},
                               200, NOW, {"AffectedNodes": [{"DeletedNode": {
                                   "LedgerEntryType": "Escrow", "FinalFields": gone}}]})["hash"]

    def test_every_ending_adds_up(self):
        finish, cancel = "EscrowFinish", "EscrowCancel"
        for first, second, carrier in ((finish, finish, 0), (cancel, cancel, -150),
                                       (finish, cancel, 250), (cancel, finish, -400)):
            found = self.passed(det.verify_settlement(
                None, self.hash, MADE, self.end("arrive", first), self.end("depart", second)))
            self.assertEqual((Decimal(found["carrier_net"]), Decimal(found["shipper_net"])),
                             (carrier, -carrier))
            self.assertEqual(found["outcome"], det.OUTCOMES[(first, second)])

    def test_a_lock_closed_by_a_delegate_is_closed_all_the_same(self):
        arrive, depart = self.end("arrive", "EscrowCancel"), self.end("depart", "EscrowCancel")
        self.ledger.by_hash[arrive]["tx_json"]["Delegate"] = DRIVER
        self.passed(det.verify_settlement(None, self.hash, MADE, arrive, depart))

    def test_a_settlement_with_the_wrong_ending(self):
        arrive, depart = self.end("arrive", "EscrowFinish"), self.end("depart", "EscrowFinish")

        def settle(first, second):
            return det.verify_settlement(None, self.hash, MADE, first, second)

        self.refused(settle(depart, arrive), "arrive lock", "another escrow")
        self.refused(settle(arrive, arrive), "depart lock", "another escrow")
        self.refused(settle(arrive, "00" * 32), "depart lock", "not found")
        self.refused(settle(self.end("arrive", "Payment"), depart), "type Payment")
        self.refused(settle(self.end("arrive", "EscrowFinish", PreviousTxnID="EF" * 32), depart),
                     "another escrow")
        self.ledger.by_hash[arrive]["meta"]["TransactionResult"] = "tecNO_PERMISSION"
        self.refused(settle(arrive, depart), "failed")


class CheckTest(OnLedger):

    def setUp(self):
        super().setUp()
        self.arrive = self.ledger.cosign("arrive", 100, NOW)
        self.depart = self.ledger.cosign("depart", 200, NOW + 9000)     # 37.50 is due
        self.check = self.write()

    def write(self, check_id="C1" * 32, **changes):
        tx = {"TransactionType": "CheckCreate", "Account": SHIPPER, "Destination": CARRIER,
              "SendMax": usd("300"), "InvoiceID": MADE.root.upper(), "Expiration": NOW + 86400,
              "Memos": memos(det.CHECK)}
        return self.ledger.put(dict(tx, **changes), 50, NOW - 600, {"AffectedNodes": [
            {"CreatedNode": {"LedgerEntryType": "Check", "LedgerIndex": check_id}}]})["hash"]

    def cash(self, value="37.5", at=300, when=NOW + 9100, check_id="C1" * 32, **changes):
        tx = {"TransactionType": "CheckCash", "Account": CARRIER, "CheckID": check_id,
              "Amount": usd(value), "Memos": memos(det.PAID)}
        gone = {"Account": SHIPPER, "InvoiceID": MADE.root.upper()}
        return self.ledger.put(dict(tx, **changes), at, when, {
            "delivered_amount": usd(value), "AffectedNodes": [{"DeletedNode": {
                "LedgerEntryType": "Check", "FinalFields": gone}}]})["hash"]

    def look(self, check=None, open_until=NOW + 86400, now=NOW, found=None):
        with mock.patch.object(det, "ask_patiently",
                               side_effect=[found or {"validated": True, "node": {}}]), \
                mock.patch.object(det, "ledger_time", return_value=now), \
                mock.patch.object(det, "balance", return_value=Decimal(12)):
            return det.verify_check(None, check or self.check, MADE, open_until)

    def test_the_carriers_look(self):
        verdict = self.look()
        self.assertIn("not a lock", verdict.reason)
        found = self.passed(verdict)
        self.assertEqual((found["check_id"], found["shipper_holds"]), ("C1" * 32, "12"))
        self.refused(self.look(open_until=NOW + 86401), "too early")
        self.refused(self.look(now=NOW + 86400), "too early")
        self.refused(self.look(found=LookupError("entryNotFound")), "gone")
        self.refused(self.look(found={"node": {}}), "validated")

    def test_a_check_for_something_else(self):
        for change, word in (({"SendMax": usd("299")}, "agreed cap"), ({"SendMax": "300"}, "cap"),
                             ({"SendMax": dict(usd("300"), issuer=STRANGER)}, "cap"),
                             ({"Destination": STRANGER}, "to " + STRANGER),
                             ({"Account": STRANGER}, "from " + STRANGER),
                             ({"InvoiceID": "AB" * 32}, "InvoiceID"),
                             ({"Memos": memos(det.CHECK, ref="appt-other")}, "something else"),
                             ({"Memos": memos("arrive")}, "something else"),
                             ({"TransactionType": "Payment"}, "Payment"),
                             ({"Delegate": STRANGER}, "delegate")):
            self.refused(self.look(self.write(**change)), word)

    def test_writing_and_cashing(self):
        with mock.patch.object(det, "send", lambda client, tx, wallet: tx.to_xrpl()):
            written = det.write_check(None, W["shipper"], MADE, NOW + 86400)
            self.assertEqual((written["SendMax"], written["InvoiceID"], written["Memos"]),
                             (usd("300"), MADE.root.upper(), memos(det.CHECK)))
            cashed = det.cash_check(None, W["carrier"], MADE, "C1" * 32, "37.50")
            self.assertEqual((cashed["Amount"], cashed["Memos"]), (usd("37.5"), memos(det.PAID)))
            det.cash_check(None, W["carrier"], MADE, "C1" * 32, "300.00")
            for wallet, value in ((W["carrier"], "300.01"), (W["carrier"], "0.00"),
                                  (W["carrier"], 37.5), (W["shipper"], "37.50")):
                with self.assertRaises(ValueError):
                    det.cash_check(None, wallet, MADE, "C1" * 32, value)
            with self.assertRaises(ValueError):
                det.write_check(None, W["carrier"], MADE, NOW + 86400)

    def paid(self, cash, check=None, depart=None):
        return det.verify_payment(None, cash, check or self.check, MADE, self.arrive,
                                  depart or self.depart)

    def test_a_good_payment(self):
        self.assertEqual(self.passed(self.paid(self.cash()))["amount"], "37.50")

    def test_a_payment_that_is_not_what_was_due(self):
        for change, word in (({"value": "37.51"}, "37.50 USD was due"), ({"value": "300"}, "due"),
                             ({"value": "37.49"}, "due"),
                             ({"check_id": "C2" * 32}, "another Check"),
                             ({"Account": STRANGER}, "another Check"),
                             ({"when": NOW + 8999}, "before the truck left"),
                             ({"Memos": memos(det.PAID, ref="appt-other")}, "something else"),
                             ({"TransactionType": "Payment"}, "Payment")):
            self.refused(self.paid(self.cash(**change)), word)
            for sent in self.ledger.sent.values():          # each case starts clean
                sent[:] = [entry for entry in sent if entry["ledger_index"] != 300]
        self.refused(self.paid(self.cash(), depart=self.arrive), "no agreed wait")
        self.refused(self.paid("00" * 32), "not found")
        no_check = self.write(SendMax=usd("9999"))
        self.refused(self.paid(self.cash(), no_check), "agreed cap")

    def test_what_arrived_counts_not_what_was_asked(self):
        cash = self.cash()
        self.ledger.by_hash[cash]["meta"]["delivered_amount"] = usd("300")
        self.refused(self.paid(cash), "300 was taken")
        self.ledger.by_hash[cash]["meta"].pop("delivered_amount")
        self.refused(self.paid(cash), "None was taken")

    def test_paid_twice(self):
        self.write("C2" * 32)
        first = self.cash(at=290, check_id="C2" * 32)
        self.refused(self.paid(self.cash()), "already cashed", first)

    def test_a_carrier_history_with_a_gap_is_refused(self):
        def history(client, account, last):
            if account == CARRIER:
                raise LookupError("a gap")
            return self.ledger.history(client, account, last)
        with mock.patch.object(det, "full_history", history):
            self.refused(self.paid(self.cash()), "a gap")


class FundTermsTest(unittest.TestCase):

    def test_the_fund_comes_out_of_the_record(self):
        self.assertEqual(LOCKED.fund, fund_terms())
        self.assertIsNone(MADE.fund)

    def test_bad_fund_terms(self):
        for bad in ({"account": "someone"}, {"arbiter": None}, {"refund_after": "soon"},
                    {"refund_after": -1}, {"account": SHIPPER}, {"account": ISSUER},
                    {"arbiter": CARRIER}, {"arbiter": SHIPPER}, {"arbiter": DRIVER},
                    {"arbiter": FACILITY}, {"arbiter": FUND},
                    {"refund_after": NOW + 1800 + 7200 + 14400}):       # the cap is not reached
            with self.assertRaises(ValueError, msg=str(bad)):
                with_fund(**bad)
        with_fund(refund_after=NOW + 1800 + 7200 + 14401)

    def test_an_appointment_without_a_fund(self):
        for call in (lambda: det.verify_fund(None, MADE),
                     lambda: det.check_fund_payment(None, None, MADE, "", ""),
                     lambda: det.check_fund_refund(None, None, MADE),
                     lambda: det.verify_fund_settled(None, MADE),
                     lambda: det.lock_cap(None, W["shipper"], MADE),
                     lambda: det.open_fund(None, W["fund"], MADE)):
            with self.assertRaises(ValueError):
                call()


class FundTest(OnLedger):
    """A sound fund with the cap of 300 in it. The wait, once co-signed, comes to 37.50."""

    def setUp(self):
        super().setUp()
        self.at, self.now, self.next = 60, NOW - 500, 7         # the latest ledger, and the fund's
        self.root = {"Flags": pay.LSF_DISABLE_MASTER}           # next sequence number
        self.objects = [
            {"LedgerEntryType": "SignerList", "SignerQuorum": 2, "SignerEntries": [
                {"SignerEntry": {"Account": who, "SignerWeight": 1}}
                for who in (SHIPPER, CARRIER, ARBITER)]},
            {"LedgerEntryType": "RippleState"}]
        for module, name, fake in (
                (pay, "fetch_tx", self.ledger.fetch), (det, "account_history", self.touched),
                (det, "validated_ledger", lambda client: (self.at, self.now)),
                (det, "balance", self.balance), (pay, "balance", self.balance),
                (det, "ask_patiently", self.answer), (pay, "ask_patiently", self.answer)):
            patch = mock.patch.object(module, name, fake)
            patch.start()
            self.addCleanup(patch.stop)
        for kind in ("TrustSet", "SignerListSet", "AccountSet"):
            self.ledger.put({"TransactionType": kind, "Account": FUND}, 40, NOW - 700)
        self.paid_in = self.pay_in()

    def answer(self, client, request, not_yet):
        self.assertEqual((request.account, request.ledger_index), (FUND, self.at))
        if isinstance(request, AccountInfo):
            return {"validated": True, "ledger_index": self.at,
                    "account_data": dict(self.root, Sequence=self.next)}
        return {"validated": True, "account_objects": self.objects}

    def touched(self, client, account, first, last):
        return [entry for entry in self.ledger.by_hash.values()
                if account in (entry["tx_json"]["Account"], entry["tx_json"].get("Destination"))
                and first <= entry["ledger_index"] <= last]

    def balance(self, client, account, issuer, currency, ledger):
        """Added up from the payments on the made-up ledger."""
        total = Decimal(0)
        for entry in self.touched(client, account, 1, ledger):
            got = entry["meta"].get("delivered_amount")
            if isinstance(got, dict) and (got["issuer"], got["currency"]) == (issuer, currency):
                into = entry["tx_json"].get("Destination") == account
                total += Decimal(got["value"]) if into else -Decimal(got["value"])
        return total

    def put_payment(self, sender, to, amount, memo, at, when, **changes):
        tx = {"TransactionType": "Payment", "Account": sender, "Destination": to,
              "Amount": amount, "Memos": memo}
        return self.ledger.put(dict(tx, **changes), at, when, {"delivered_amount": amount})["hash"]

    def pay_in(self, value="300", sender=SHIPPER, ref=REF, root=None, kind=det.FUNDED, at=50,
               **changes):
        return self.put_payment(sender, FUND, usd(value), memos(kind, root or LOCKED.root, ref),
                                at, NOW - 600, **changes)

    def release(self, to=CARRIER, value="37.5", at=300, when=NOW + 9100,
                signed=(CARRIER, ARBITER), ref=REF, **changes):
        """A release on the ledger. The latest ledger moves on with it."""
        tx_hash = self.put_payment(
            FUND, to, usd(value), memos(pay.RELEASE, LOCKED.root, ref), at, when,
            **dict({"SigningPubKey": "", "Signers": [{"Signer": {"Account": who}}
                                                     for who in signed]}, **changes))
        self.at, self.now, self.next = at + 1, when + 4, self.next + 1
        return tx_hash

    def drop(self, tx_hash):
        """Take one transaction off the made-up ledger."""
        entry = self.ledger.by_hash.pop(tx_hash)
        self.ledger.sent[entry["tx_json"]["Account"]].remove(entry)

    def wait(self, until=NOW + 9000):
        """Co-sign the arrival and the departure."""
        self.arrive = self.ledger.cosign("arrive", 100, NOW, root=LOCKED.root)
        self.depart = self.ledger.cosign("depart", 200, until, root=LOCKED.root)
        self.at, self.now = 250, until + 60

    def proposed(self, to=CARRIER, value="37.50", **changes):
        """A release the way paydelivery.propose_release makes it."""
        facts = dict(account=FUND, destination=to, fee="30", sequence=self.next,
                     amount=pay.IssuedCurrencyAmount(**usd(value)),
                     last_ledger_sequence=self.at + 20,
                     memos=[build_memo(LOCKED.root, pay.RELEASE, REF)])
        return Payment(**dict(facts, **changes))


class FundBeforeTheWaitTest(FundTest):

    def look(self, made=LOCKED):
        return det.verify_fund(None, made)

    def test_good(self):
        self.assertEqual(self.passed(self.look()), {"holds": "300", "ledger_index": 60})
        self.pay_in("0.01", sender=STRANGER, ref="appt-other")      # an outsider cannot spoil it
        self.assertEqual(self.passed(self.look())["holds"], "300.01")

    def test_an_account_somebody_else_can_empty(self):
        self.root["Flags"] = 0
        self.refused(self.look(), "master key")
        self.root = {"Flags": pay.LSF_DISABLE_MASTER, "RegularKey": STRANGER}
        self.refused(self.look(), "regular key")
        del self.root["RegularKey"]
        self.refused(self.look(with_fund(arbiter=STRANGER)), "signer list")
        self.objects[0]["SignerQuorum"] = 1
        self.refused(self.look(), "signer list")
        self.objects[0]["SignerQuorum"] = 2
        self.objects.append({"LedgerEntryType": "Check"})
        self.refused(self.look(), "nothing else")

    def test_the_cap_is_not_there(self):
        self.drop(self.paid_in)
        self.refused(self.look(), "holds 0", "the cap is 300.00")
        self.pay_in("299.99")
        self.refused(self.look(), "holds 299.99")
        self.pay_in("0.01", at=51)                                  # enough, but not in one payment
        self.refused(self.look(), "has not put the cap in")

    def test_the_cap_is_there_for_something_else(self):
        for change, word in (({"ref": "appt-other"}, "shared"), ({"root": "cd" * 32}, "shared"),
                             ({"sender": STRANGER}, "has not put the cap in"),
                             ({"sender": CARRIER}, "has not put the cap in"),
                             ({"kind": "gift"}, "has not put the cap in"),
                             ({"Memos": []}, "has not put the cap in"),
                             ({"Delegate": STRANGER}, "has not put the cap in")):
            self.drop(self.paid_in)
            self.paid_in = self.pay_in(**change)
            self.refused(self.look(), word)

    def test_another_token_is_not_the_agreed_one(self):
        self.drop(self.paid_in)
        fake = dict(usd("300"), issuer=STRANGER)
        self.put_payment(SHIPPER, FUND, fake, memos(det.FUNDED, LOCKED.root), 50, NOW - 600)
        self.refused(self.look(), "holds 0")

    def test_a_fund_shared_by_two_appointments(self):
        for sender in (SHIPPER, CARRIER, ARBITER):
            second = self.pay_in(sender=sender, ref="appt-other", at=51)
            self.refused(self.look(), "shared", "one fund for each")
            self.refused(self.look(with_fund("appt-other")), "shared")
            self.drop(second)
        self.passed(self.look())

    def test_a_fund_that_was_used_before(self):
        self.release(at=55, when=NOW - 550)
        self.pay_in("37.5", at=56, kind="top-up")
        self.at, self.now = 60, NOW - 500
        self.refused(self.look(), "used before")

    def test_other_things_it_sent(self):
        self.ledger.put({"TransactionType": "OfferCreate", "Account": FUND}, 55, NOW,
                        {"TransactionResult": "tecUNFUNDED_OFFER"})
        self.put_payment(FUND, SHIPPER, "1000000", [], 56, NOW)     # plain XRP
        self.passed(self.look())
        self.put_payment(FUND, SHIPPER, "1000000", [], 57, NOW, SendMax=usd("5"))
        self.refused(self.look(), "used before")

    def test_after_the_deadline(self):
        self.now = DEADLINE - 1
        self.passed(self.look())
        self.now = DEADLINE
        self.refused(self.look(), "may go back since")

    def test_a_history_with_a_gap_is_refused(self):
        for name in ("full_history", "account_history", "validated_ledger"):
            with mock.patch.object(det, name, side_effect=LookupError("a gap")):
                self.refused(self.look(), "a gap")
        self.ledger.sent[FUND].clear()
        self.refused(self.look(), "never set up")

    def test_opening_and_paying_in(self):
        with mock.patch.object(det, "open_holdback") as opened:
            det.open_fund(None, W["fund"], LOCKED)
            opened.assert_called_once_with(None, W["fund"], ISSUER, "USD",
                                           [SHIPPER, CARRIER, ARBITER])
            with self.assertRaises(ValueError):
                det.open_fund(None, W["stranger"], LOCKED)
        with mock.patch.object(det, "send",
                               side_effect=lambda client, tx, wallet: tx.to_xrpl()) as sent:
            with self.assertRaisesRegex(ValueError, "paid into it before"):
                det.lock_cap(None, W["shipper"], LOCKED)
            self.drop(self.paid_in)
            with self.assertRaisesRegex(ValueError, "not the shipper"):
                det.lock_cap(None, W["carrier"], LOCKED)
            self.root["Flags"] = 0
            with self.assertRaisesRegex(ValueError, "master key"):
                det.lock_cap(None, W["shipper"], LOCKED)
            sent.assert_not_called()
            self.root["Flags"] = pay.LSF_DISABLE_MASTER
            paid = det.lock_cap(None, W["shipper"], LOCKED)
            self.assertEqual((paid["Destination"], paid["Amount"], paid["Memos"]),
                             (FUND, usd("300"), memos(det.FUNDED, LOCKED.root)))


class FundPaymentTest(FundTest):

    def setUp(self):
        super().setUp()
        self.wait()

    def look(self, payment=None, arrive=None, depart=None):
        return det.check_fund_payment(None, payment or self.proposed(), LOCKED,
                                      arrive or self.arrive, depart or self.depart)

    def test_good(self):
        self.assertEqual(self.passed(self.look()), {"amount": "37.50", "last_ledger": 270})
        self.passed(self.look(pay.sign_release(W["carrier"], self.proposed())))
        self.pay_in("5", ref="appt-other", at=240)          # the shipper cannot block it this way
        self.passed(self.look())

    def test_the_wrong_amount(self):
        for value in ("37.51", "37.49", "300", "300.01"):
            self.refused(self.look(self.proposed(value=value)), f"pays {value}", "37.50 USD")
        self.refused(self.look(self.proposed(amount="37")), "pays XRP")
        fake = pay.IssuedCurrencyAmount(**dict(usd("37.5"), issuer=STRANGER))
        self.refused(self.look(self.proposed(amount=fake)), "37.50 USD")

    def test_the_cap_holds(self):
        self.drop(self.depart)
        self.wait(until=NOW + 90000)
        self.refused(self.look(self.proposed(value="862.50")), "300.00 USD is right")
        self.passed(self.look(self.proposed(value="300")))

    def test_nobody_but_the_carrier(self):
        for to in (ARBITER, STRANGER, SHIPPER, ISSUER):
            self.refused(self.look(self.proposed(to=to)), "it pays " + to, "nobody else")

    def test_nothing_rides_along(self):
        noted = build_memo(LOCKED.root, pay.RELEASE, "appt-other")
        for change, word in (({"send_max": pay.IssuedCurrencyAmount(**usd("300"))}, "SendMax"),
                             ({"flags": 0x00010000}, "Flags"), ({"destination_tag": 7}, "Tag"),
                             ({"memos": [noted]}, "Memos"), ({"memos": None}, "Memos"),
                             ({"memos": [build_memo(LOCKED.root, pay.RELEASE, REF), noted]},
                              "Memos"),
                             ({"account": STRANGER}, "Account"), ({"invoice_id": "AB" * 32},
                                                                  "InvoiceID")):
            self.refused(self.look(self.proposed(**change)), word)
        self.refused(self.look(self.proposed(fee="1001")), "fee")

    def test_a_release_that_could_be_used_later(self):
        for last in (None, 250, 291):
            self.refused(self.look(self.proposed(last_ledger_sequence=last)), "later")
        self.passed(self.look(self.proposed(last_ledger_sequence=290)))

    def test_proposed_twice(self):
        self.refused(self.look(self.proposed(sequence=self.next + 1)), "next one is 7")
        first = self.release()
        self.refused(self.look(), "left the fund before", first)

    def test_no_agreed_wait(self):
        self.refused(self.look(depart=self.arrive), "no agreed wait")
        alone = self.ledger.alone("depart-alone", 210, NOW + 9000, root=LOCKED.root)
        self.refused(self.look(depart=alone), "no agreed wait")

    def test_nothing_due(self):
        self.drop(self.depart)
        self.wait(until=NOW + 60)
        self.refused(self.look(), "nothing is due")

    def test_the_fund_is_not_what_it_should_be(self):
        self.drop(self.paid_in)
        self.refused(self.look(), "has not put the cap in")
        self.paid_in = self.pay_in()
        with mock.patch.object(det, "balance", return_value=Decimal(20)):
            self.refused(self.look(), "holds 20")
        with mock.patch.object(det, "account_history", side_effect=LookupError("a gap")):
            self.refused(self.look(), "a gap")


class FundRefundTest(FundTest):

    def look(self, value="262.50", to=SHIPPER, **changes):
        return det.check_fund_refund(None, self.proposed(to, value, **changes), LOCKED)

    def test_after_the_carriers_payment(self):
        self.wait()
        self.refused(self.look("300"), "37.50 USD is due", "paid 0")
        self.release()
        self.assertEqual(self.passed(self.look())["amount"], "262.5")
        for value in ("262.49", "262.51", "300"):
            self.refused(self.look(value), "262.5 USD is right")
        for to in (ARBITER, STRANGER, CARRIER):
            self.refused(self.look(to=to), "it pays " + to)
        self.refused(self.look(destination_tag=7), "DestinationTag")
        self.refused(self.look(sequence=99), "next one is 8")

    def test_an_unpaid_wait_blocks_it_after_the_deadline_too(self):
        self.wait()
        self.now = DEADLINE + 1
        self.refused(self.look("300"), "37.50 USD is due")

    def test_the_carrier_was_paid_something_else(self):
        self.wait()
        self.release(value="10")
        self.refused(self.look("290"), "37.50 USD is due", "paid 10")

    def test_nothing_was_due(self):
        self.wait(until=NOW + 60)
        self.assertIn("nothing was due", self.look("300").reason)
        self.passed(self.look("300"))

    def test_no_wait(self):
        self.now = DEADLINE
        self.refused(self.look("300"), "no wait is co-signed", "before")
        self.now = DEADLINE + 1
        self.assertEqual(self.passed(self.look("300"))["driver_signed"], [])

    def test_a_dock_that_would_not_sign_is_named(self):
        self.ledger.cosign("arrive", 100, NOW, root=LOCKED.root)
        self.ledger.alone("depart-alone", 200, NOW + 9000, root=LOCKED.root)
        self.at, self.now = 250, DEADLINE + 1
        verdict = self.look("300")
        self.assertEqual(self.passed(verdict)["driver_signed"], ["arrive", "depart-alone"])
        self.assertIn("BUT THE DRIVER SIGNED", verdict.reason)

    def test_co_signs_that_do_not_add_up(self):
        self.ledger.cosign("arrive", 100, NOW, root=LOCKED.root)
        self.ledger.cosign("depart", 90, NOW - 60, root=LOCKED.root)
        self.at, self.now = 250, DEADLINE + 1
        self.refused(self.look("300"), "do not add up", "settle")

    def test_what_left_before(self):
        self.wait()
        self.release()
        self.release(value="1", at=310)
        self.refused(self.look("261.50"), "more than once")
        self.release(SHIPPER, "261.5", at=320)
        self.refused(self.look("1"), "not for the carrier")

    def test_nothing_left(self):
        self.wait(until=NOW + 90000)
        self.release(value="300", when=NOW + 90100)
        self.refused(self.look("1"), "nothing is left")

    def test_a_shared_fund(self):
        self.now = DEADLINE + 1
        self.pay_in(ref="appt-other", at=51)
        self.refused(self.look("600"), "shared")

    def test_a_gap(self):
        self.now = DEADLINE + 1
        def history(client, account, last):
            if account == DRIVER:
                raise LookupError("a gap")
            return self.ledger.history(client, account, last)
        with mock.patch.object(det, "full_history", history):
            self.refused(self.look("300"), "a gap")
        self.drop(self.paid_in)
        self.refused(self.look("300"), "has not put the cap in")


class FundSettledTest(FundTest):

    def look(self):
        return det.verify_fund_settled(None, LOCKED)

    def test_paid_and_returned(self):
        self.wait()
        self.refused(self.look(), "nothing has left")
        paid = self.release()
        self.refused(self.look(), "0 came back")
        back = self.release(SHIPPER, "262.5", at=310)
        found = self.passed(self.look())
        self.assertEqual((found["payment"], found["refunds"], found["returned"]),
                         (paid, [back], "262.5"))
        self.ledger.cosign("arrive", 320, NOW + 99999, root=LOCKED.root)    # later: no matter
        self.pay_in("1", at=321)
        self.at = 330
        self.assertEqual(self.passed(self.look())["still_held"], "1.0")

    def test_the_whole_cap_was_due(self):
        self.wait(until=NOW + 90000)
        self.release(value="300", when=NOW + 90100)
        self.assertEqual(self.passed(self.look())["refunds"], [])

    def test_nothing_was_due(self):
        self.wait(until=NOW + 60)
        self.release(SHIPPER, "300", when=NOW + 200)
        self.assertIsNone(self.passed(self.look())["payment"])

    def test_no_wait(self):
        early = self.release(SHIPPER, "300", when=DEADLINE)
        self.refused(self.look(), "before the deadline")
        self.drop(early)
        self.release(SHIPPER, "300", when=DEADLINE + 1)
        self.assertFalse(self.passed(self.look())["signed_wait"])

    def test_the_carrier_and_the_arbiter_pay_too_much(self):
        self.wait()
        self.release(value="300")
        self.refused(self.look(), "paid 300", "signed times come to 37.50")

    def test_the_shipper_and_the_arbiter_take_it_back(self):
        self.wait()
        self.release(SHIPPER, "300", signed=(SHIPPER, ARBITER))
        self.refused(self.look(), "paid 0", "37.50")

    def test_money_for_somebody_else(self):
        self.wait()
        self.release()
        self.release(ARBITER, "262.5", at=310)
        self.refused(self.look(), "did not go to the carrier or back")

    def test_paid_on_the_drivers_word_alone(self):
        self.release(when=NOW + 9100)
        self.refused(self.look(), "no wait is co-signed")

    def test_paid_twice(self):
        self.wait()
        self.release()
        second = self.release(value="262.5", at=310)
        self.refused(self.look(), "more than once", second)

    def test_paid_before_the_truck_left(self):
        self.wait()
        self.release(at=300, when=NOW + 8999)
        self.release(SHIPPER, "262.5", at=310)
        self.refused(self.look(), "before the truck left")

    def test_a_release_in_the_wrong_shape(self):
        self.wait()
        for change, word in (({"signed": (CARRIER,)}, "two of the three"),
                             ({"signed": (CARRIER, STRANGER)}, "two of the three"),
                             ({"ref": "appt-other"}, "something else"),
                             ({"SendMax": usd("300")}, "more than it delivered")):
            bad = self.release(**change)
            self.refused(self.look(), word, bad)
            self.drop(bad)

    def test_the_cap_never_came(self):
        self.drop(self.paid_in)
        self.refused(self.look(), "has not put the cap in")
        with mock.patch.object(det, "full_history", side_effect=LookupError("a gap")):
            self.refused(self.look(), "a gap")


if __name__ == "__main__":
    unittest.main()
