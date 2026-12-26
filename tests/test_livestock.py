"""
Offline tests for livestock.py. No network: a small pretend ledger answers.

    python -m unittest discover -s tests

The real ledger's side is proven by examples/11_livestock.py, on testnet.
"""
import copy
import os
import sys
import unittest
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.requests import AccountInfo, AccountTx, Ledger, Tx  # noqa: E402
from xrpl.models.transactions import AccountSet, Batch, Payment  # noqa: E402
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import livestock, net  # noqa: E402
from xrpl_logistics.livestock import HOUR, LOAD, REST_END, REST_START, UNLOAD  # noqa: E402
from xrpl_logistics.record import Packet  # noqa: E402
from xrpl_logistics.stamp import build_memo  # noqa: E402

SELLER, DRIVER, RECEIVER, BUYER, STRANGER = (Wallet.create() for _ in range(5))
CLIENT = "client"               # never used: the pretend ledger answers
REF = "haul-test"
NAMES = {"seller": SELLER.address, "driver": DRIVER.address}
ENDS = dict(NAMES, receiver=RECEIVER.address)
ALL = dict(ENDS, buyer=BUYER.address)
LOADED = {
    "lot_id": "LOT-TEST-0001", "animal_class": "feeder steers", "head_count": 62,
    "weights": {"gross_lb": 79800, "tare_lb": 32990, "net_lb": 46810},
    "brand_certificate_number": "BRAND-TEST-0001", "brand_certificate_sha256": "ab" * 32,
    "vet_certificate_sha256": "cd" * 32,
    "origin_premises_hash": livestock.premises_hash("PREMISES-TEST-A", "11" * 16),
    "destination_premises_hash": livestock.premises_hash("PREMISES-TEST-B", "22" * 16),
    "trailer_id": "TRAILER-TEST-01"}
UNLOADED = {"head_received": 61, "dead_on_arrival": 1, "downers": 1,
            "weights": {"gross_lb": 76900, "tare_lb": 33000, "net_lb": 43900}}
LOAD_COUNT = {"head_count": 62}
UNLOAD_COUNT = {name: UNLOADED[name] for name in livestock.UNLOAD_COUNTS}


class PretendLedger:
    """Just enough of a server to answer tx, account_tx, account_info and ledger."""

    def __init__(self):
        self.index, self.now, self.txs, self.next = 100, 800_000_000, {}, {}
        for wallet in (SELLER, DRIVER, RECEIVER, BUYER, STRANGER):
            self.next[wallet.address] = 100
            made = {"CreatedNode": {"LedgerEntryType": "AccountRoot", "NewFields": {
                "Account": wallet.address, "Sequence": 100}}}
            self.add({"TransactionType": "Payment", "Account": "rrrrrrrrrrrrrrrrrrrrrhoLvTp",
                      "Fee": "10", "Sequence": len(self.txs)}, wallet.address,
                     AffectedNodes=[made])

    def __enter__(self):
        self.patches = [mock.patch.object(net, "ask_patiently", self.answer),
                        mock.patch.object(net, "ripple_now", lambda: self.now)]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_):
        for patch in self.patches:
            patch.stop()

    def close(self, seconds=10):
        self.index, self.now = self.index + 1, self.now + seconds

    def add(self, tx, touched, **meta):
        place = sum(1 for old in self.txs.values() if old["ledger_index"] == self.index)
        entry = {"hash": net.tx_id(tx), "tx_json": dict(tx, date=self.now), "validated": True,
                 "ledger_index": self.index, "touched": touched,
                 "meta": dict({"TransactionResult": "tesSUCCESS", "TransactionIndex": place,
                               "AffectedNodes": []}, **meta)}
        self.txs[entry["hash"]] = entry
        return entry["hash"]

    def take(self, wallet):
        self.next[wallet.address] += 1
        return self.next[wallet.address] - 1

    def stamp(self, wallet, root, kind, after=10, ref=REF, bundle=None, extra=None, **meta):
        """One stamp by one account, `after` seconds later."""
        self.close(after)
        tx = AccountSet(account=wallet.address, sequence=self.take(wallet), fee="10",
                        memos=[build_memo(root, kind, ref, bundle)]).to_xrpl()
        return self.add(dict(tx, **(extra or {})), wallet.address, **meta)

    def cosign(self, wallets, root, kind, after=10, ref=REF, applied=True, delegate_for=None):
        """An all-or-nothing Batch of one stamp each."""
        self.close(after)
        outer_sequence = self.take(wallets[0])
        raws = []
        for wallet in wallets:
            raw = dict(AccountSet(account=wallet.address, sequence=self.next[wallet.address],
                                  memos=[build_memo(root, kind, ref)]).to_xrpl(),
                       Fee="0", SigningPubKey="", Flags=net.TF_INNER_BATCH_TXN)
            if applied:
                self.take(wallet)
            if wallet is delegate_for:
                raw["Delegate"] = DRIVER.address
            raws.append(raw)
        outer = self.add({"TransactionType": "Batch", "Account": wallets[0].address, "Fee": "50",
                          "Sequence": outer_sequence, "Flags": int(BatchFlag.TF_ALL_OR_NOTHING),
                          "RawTransactions": [{"RawTransaction": raw} for raw in raws]},
                         wallets[0].address)
        for raw in raws if applied else ():
            self.add(raw, raw["Account"], ParentBatchID=outer)
        return outer

    def answer(self, client, request, not_yet):
        if isinstance(request, Tx):
            if request.transaction not in self.txs:
                raise LookupError("txnNotFound")
            return self.txs[request.transaction]
        if isinstance(request, AccountTx):
            return {"validated": True, "ledger_index_min": 1,
                    "ledger_index_max": request.ledger_index_max,
                    "transactions": [tx for tx in self.txs.values()
                                     if tx["touched"] == request.account]}
        if isinstance(request, AccountInfo):
            return {"validated": True,
                    "account_data": {"Sequence": self.next[request.account]}}
        if isinstance(request, Ledger):
            return {"validated": True, "ledger_index": self.index,
                    "ledger": {"close_time": self.now}}
        raise AssertionError("an unexpected question")


class RecordTest(unittest.TestCase):

    def bad(self, message, make, *args):
        with self.assertRaisesRegex(ValueError, message):
            make(*args)

    def test_good_records(self):
        load = livestock.make_load_record(LOADED)
        self.assertEqual(load.fields, LOADED)
        unload = livestock.make_unload_record(load.root().upper(), UNLOADED)
        self.assertEqual(unload.fields["load_root"], load.root())

    def test_a_load_record_must_be_whole_and_well_formed(self):
        make = livestock.make_load_record
        self.bad("exactly these", make, {k: v for k, v in LOADED.items() if k != "lot_id"})
        self.bad("exactly these", make, dict(LOADED, driver_name="Sample"))
        for wrong in (0, -1, "62", True, None):
            self.bad("head_count", make, dict(LOADED, head_count=wrong))
        self.bad("trailer_id", make, dict(LOADED, trailer_id=""))
        self.bad("vet_certificate_sha256", make, dict(LOADED, vet_certificate_sha256="AB" * 32))
        self.bad("weights", make, dict(LOADED, weights=dict(LOADED["weights"], net_lb=46811)))
        self.bad("weights", make, dict(LOADED, weights={"net_lb": 46810}))
        self.assertIsNone(make(dict(LOADED, weights=None)).fields["weights"])

    def test_an_unload_record_must_not_contradict_itself(self):
        def make(**changes):
            return livestock.make_unload_record("ab" * 32, dict(UNLOADED, **changes))
        self.bad("downers", lambda: make(downers=62))
        self.bad("dead_on_arrival", lambda: make(dead_on_arrival=-1))
        self.bad("at least one", lambda: make(head_received=0, dead_on_arrival=0, downers=0))
        self.bad("received alive", lambda: make(head_received=0, dead_on_arrival=62, downers=0))
        make(head_received=0, dead_on_arrival=62, downers=0, weights=None)
        self.bad("32-byte", livestock.make_unload_record, "ab", UNLOADED)

    def test_premises_hash(self):
        one = livestock.premises_hash("PREMISES-TEST-A", "11" * 16)
        self.assertEqual(one, livestock.premises_hash("PREMISES-TEST-A", "11" * 16))
        self.assertNotEqual(one, livestock.premises_hash("PREMISES-TEST-A", "12" * 16))
        self.bad("salt", livestock.premises_hash, "PREMISES-TEST-A", "11")
        self.bad("text", livestock.premises_hash, "", "11" * 16)


class NumbersTest(unittest.TestCase):

    def test_worked_example(self):
        numbers = livestock.shared_numbers(LOADED, UNLOADED)
        # 1 / 62. Then 46810/62 = 755 lb and 43900/61 = 719.672 lb. Then 2910/46810.
        self.assertEqual(numbers["death_loss_percent"], Decimal("1.61"))
        self.assertEqual(numbers["shrink_percent"], Decimal("4.68"))
        self.assertEqual(numbers["weight_loss_percent"], Decimal("6.22"))
        self.assertEqual(numbers["head_missing"], 0)
        self.assertIsInstance(numbers["shrink_percent"], Decimal)

    def test_no_deaths_means_both_weight_numbers_agree(self):
        numbers = livestock.shared_numbers(LOADED, dict(UNLOADED, head_received=62,
                                                        dead_on_arrival=0))
        self.assertEqual(numbers["shrink_percent"], numbers["weight_loss_percent"])
        self.assertEqual(numbers["death_loss_percent"], Decimal("0.00"))

    def test_missing_and_extra_head(self):
        self.assertEqual(livestock.shared_numbers(LOADED, dict(
            UNLOADED, head_received=59))["head_missing"], 2)
        self.assertEqual(livestock.shared_numbers(LOADED, dict(
            UNLOADED, head_received=63))["head_missing"], -2)

    def test_no_weights_no_shrink(self):
        for load, unload in ((dict(LOADED, weights=None), UNLOADED),
                             (LOADED, dict(UNLOADED, weights=None))):
            numbers = livestock.shared_numbers(load, unload)
            self.assertIsNone(numbers["shrink_percent"])
            self.assertIsNone(numbers["weight_loss_percent"])

    def test_halves_round_up_and_huge_numbers_do_not_break_it(self):
        self.assertEqual(livestock._percent(1, 800), Decimal("0.13"))       # 0.125
        big = 2 ** 53 - 1
        huge = {"head_count": big, "weights": {"net_lb": 1}}
        livestock.shared_numbers(huge, dict(UNLOADED, head_received=1, weights={"net_lb": big}))


class ClockTest(unittest.TestCase):
    """The 28 hours, on invented times."""

    def clock(self, end, *rests, arrived=True, **options):
        events = [(kind, int(hour * HOUR)) for kind, hour in rests]
        return livestock.road_clock(0, events, int(end * HOUR), arrived, **options)

    def test_the_limit_itself(self):
        self.assertFalse(self.clock(28)["flagged"])
        self.assertTrue(livestock.road_clock(0, [], 28 * HOUR + 1, True)["flagged"])
        self.assertEqual(self.clock(12.5)["hours_since_loading"], Decimal("12.50"))

    def test_a_full_rest_starts_a_new_stretch(self):
        found = self.clock(50, (REST_START, 20), (REST_END, 25))
        self.assertEqual((found["flagged"], found["full_rests"]), (False, 1))
        self.assertEqual(found["longest_stretch_seconds"], 25 * HOUR)
        self.assertTrue(self.clock(54, (REST_START, 20), (REST_END, 25))["flagged"])
        self.assertTrue(self.clock(34, (REST_START, 28.5), (REST_END, 33.5))["flagged"])

    def test_a_short_rest_does_not_count(self):
        found = self.clock(29, (REST_START, 20), (REST_END, 24.9))
        self.assertEqual((found["flagged"], found["short_rests"]), (True, 1))
        self.assertEqual(found["longest_stretch_seconds"], 29 * HOUR)

    def test_two_short_rests_do_not_add_up(self):
        self.assertTrue(self.clock(30, (REST_START, 5), (REST_END, 9),
                                   (REST_START, 15), (REST_END, 19))["flagged"])

    def test_odd_orders_never_help_the_driver(self):
        self.assertTrue(self.clock(30, (REST_END, 10))["flagged"])
        # Two starts: the later one counts, and 4 hours are not a rest.
        self.assertTrue(self.clock(30, (REST_START, 10), (REST_START, 14),
                                   (REST_END, 18))["flagged"])
        found = self.clock(30, (REST_START, 10), (REST_END, 15), (REST_END, 40))
        self.assertEqual(found["full_rests"], 1)

    def test_a_rest_that_never_ended(self):
        here = self.clock(31, (REST_START, 27), arrived=False)
        self.assertEqual((here["flagged"], here["resting"]), (False, True))
        self.assertTrue(self.clock(31, (REST_START, 27))["flagged"])
        self.assertTrue(self.clock(31, (REST_START, 28.5), arrived=False)["flagged"])

    def test_the_owners_36_hours(self):
        self.assertFalse(self.clock(36, limit=36 * HOUR)["flagged"])
        self.assertTrue(self.clock(36)["flagged"])


class OnLedger(unittest.TestCase):
    """One haul on a pretend ledger: loaded, and unloaded eight hours later."""

    def setUp(self):
        self.ledger = PretendLedger()
        self.ledger.__enter__()
        self.addCleanup(self.ledger.__exit__)
        self.load = livestock.make_load_record(LOADED)
        self.load_tx = self.ledger.cosign([SELLER, DRIVER], self.load.root(), LOAD)

    def unloaded(self, wallets=(RECEIVER, DRIVER), root=None, after=8 * HOUR, **changes):
        unload = livestock.make_unload_record(root or self.load.root(), dict(UNLOADED, **changes))
        tx = self.ledger.cosign(list(wallets), unload.root(), UNLOAD, after)
        return livestock.make_proof(self.load, self.load_tx, unload, tx)

    def refused(self, verdict, why):
        self.assertFalse(verdict)
        self.assertIn(why, verdict.reason)


class HaulTest(OnLedger):

    def haul(self, proof, names=ENDS, ref=REF):
        return livestock.verify_haul(CLIENT, proof, ref=ref, **names)

    def test_two_parties(self):
        verdict = self.haul(self.unloaded())
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.reason, "62 loaded, 61 alive (1 down), 1 dead, 0 missing; "
                                         "death loss 1.61%, shrink 4.68%")
        self.assertEqual(verdict.details["load_root"], self.load.root())

    def test_three_parties(self):
        proof = self.unloaded([RECEIVER, DRIVER, BUYER])
        self.assertTrue(self.haul(proof, ALL))
        self.refused(self.haul(proof), "also signed by " + BUYER.address)

    def test_a_missing_party(self):
        self.refused(self.haul(self.unloaded(), ALL), "not signed by " + BUYER.address)
        self.setUp()
        self.refused(self.haul(self.unloaded([RECEIVER, STRANGER])), "not signed by")

    def test_a_count_changed_after_signing(self):
        proof = self.unloaded()
        for name, field, value in (("load", "head_count", 63), ("unload", "dead_on_arrival", 0)):
            changed = copy.deepcopy(proof)
            next(item for item in changed[name]["fields"] if item["name"] == field)["value"] = value
            self.refused(self.haul(changed), f"'{field}' does not match the root")

    def test_a_wrong_ref_and_wrong_names(self):
        proof = self.unloaded()
        self.refused(self.haul(proof, ref="haul-other"), "the ref is")
        self.refused(self.haul(proof, dict(ENDS, seller=STRANGER.address)), "not signed by")
        self.refused(self.haul(proof, dict(ENDS, driver=STRANGER.address)), "not signed by")

    def test_the_wrong_load_root(self):
        self.refused(self.haul(self.unloaded(root="ee" * 32)), "a different load root")

    def test_the_records_swapped(self):
        proof = self.unloaded()
        proof["load_tx"], proof["unload_tx"] = proof["unload_tx"], proof["load_tx"]
        self.refused(self.haul(proof), "load record")

    def test_a_second_unload_record(self):
        first = self.unloaded()
        self.assertTrue(self.haul(first))
        second = self.unloaded(dead_on_arrival=0, head_received=62)
        for proof in (first, second):
            self.refused(self.haul(proof), "2 livestock-unload records exist")

    def test_a_second_load_record_with_another_count(self):
        proof = self.unloaded()
        other = livestock.make_load_record(dict(LOADED, head_count=60))
        self.ledger.cosign([DRIVER, SELLER], other.root(), LOAD)
        self.refused(self.haul(proof), "2 livestock-load records exist")

    def test_a_second_record_with_the_buyer_counts_too(self):
        proof = self.unloaded()
        self.unloaded([RECEIVER, DRIVER, BUYER], head_received=60)
        self.refused(self.haul(proof), "2 livestock-unload records exist")

    def test_the_driver_alone_cannot_spoil_the_records(self):
        proof = self.unloaded()
        self.ledger.stamp(DRIVER, "ee" * 32, UNLOAD)
        self.ledger.cosign([DRIVER, STRANGER], "ee" * 32, UNLOAD)
        self.ledger.cosign([DRIVER, RECEIVER], "ee" * 32, UNLOAD, delegate_for=RECEIVER)
        self.ledger.cosign([DRIVER, RECEIVER], "ee" * 32, UNLOAD, applied=False)
        self.ledger.cosign([DRIVER, RECEIVER], "ee" * 32, UNLOAD, ref="haul-other")
        verdict = self.haul(proof)
        self.assertTrue(verdict, verdict.reason)

    def test_a_ticket_ends_every_check(self):
        proof = self.unloaded()
        self.ledger.close()
        self.ledger.add({"TransactionType": "TicketCreate", "Account": DRIVER.address, "Fee": "10",
                         "TicketCount": 1, "Sequence": self.ledger.take(DRIVER)}, DRIVER.address)
        self.ledger.take(DRIVER)                # the number that is now a Ticket
        self.refused(self.haul(proof), "has used Tickets")

    def test_an_unload_before_the_load(self):
        ledger = self.ledger
        unload = livestock.make_unload_record(self.load.root(), UNLOADED)
        with PretendLedger() as self.ledger:
            tx = self.ledger.cosign([RECEIVER, DRIVER], unload.root(), UNLOAD)
            load_tx = self.ledger.cosign([SELLER, DRIVER], self.load.root(), LOAD)
            proof = livestock.make_proof(self.load, load_tx, unload, tx)
            self.refused(self.haul(proof), "not later than")
        self.ledger = ledger

    def test_a_hollow_unload(self):
        unload = livestock.make_unload_record(self.load.root(), UNLOADED)
        tx = self.ledger.cosign([RECEIVER, DRIVER], unload.root(), UNLOAD, applied=False)
        self.refused(self.haul(livestock.make_proof(self.load, self.load_tx, unload, tx)),
                     "recorded nothing")

    def test_a_history_with_a_gap(self):
        proof = self.unloaded()
        self.ledger.take(DRIVER)                # a transaction the server does not show
        self.refused(self.haul(proof), "could not answer")

    def test_a_stuck_server(self):
        proof = self.unloaded()
        with mock.patch.object(net, "ripple_now", lambda: self.ledger.now + 900):
            self.refused(self.haul(proof), "could not answer")

    def test_a_malformed_record_is_refused_even_if_signed(self):
        for change in ({"downers": 99}, {"head_received": -1}, {"dead_on_arrival": "1"}):
            self.setUp()
            unload = Packet(dict(UNLOADED, load_root=self.load.root(), **change))
            tx = self.ledger.cosign([RECEIVER, DRIVER], unload.root(), UNLOAD)
            self.assertFalse(self.haul(livestock.make_proof(self.load, self.load_tx, unload, tx)))

    def test_nonsense_is_refused_not_raised(self):
        proof = self.unloaded()
        for bad in (None, {}, [], dict(proof, unload=None), dict(proof, unload_tx="AB" * 32),
                    dict(proof, load_tx=5), dict(proof, load="x"), dict(proof, load={"fields": 3}),
                    dict(proof, load=self.load.disclose(["lot_id"]))):
            self.assertFalse(self.haul(bad))
        lone = self.ledger.stamp(DRIVER, self.load.root(), LOAD)
        self.refused(self.haul(dict(proof, load_tx=lone)), "not a Batch")

    def test_the_caller_must_name_everything(self):
        proof = self.unloaded()
        for names, ref in ((dict(ENDS, seller=None), REF), (ENDS, None),
                           (dict(ENDS, receiver=DRIVER.address), REF),
                           (dict(ENDS, seller="nobody"), REF)):
            with self.assertRaises(ValueError):
                self.haul(proof, names, ref)

    def test_an_insurer_sees_counts_only(self):
        unload = livestock.make_unload_record(self.load.root(), UNLOADED)
        tx = self.ledger.cosign([RECEIVER, DRIVER], unload.root(), UNLOAD)
        proof = livestock.make_proof(self.load, self.load_tx, unload, tx, weights=False)
        self.assertEqual([item["name"] for item in proof["load"]["fields"]], ["head_count"])
        self.assertEqual({item["name"] for item in proof["unload"]["fields"]},
                         {"load_root", "head_received", "dead_on_arrival", "downers"})
        verdict = self.haul(proof)
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["numbers"]["death_loss_percent"], Decimal("1.61"))
        self.assertIsNone(verdict.details["numbers"]["shrink_percent"])


class BrandTest(OnLedger):

    def look(self, shown=None, seen=None, **changes):
        shown = shown or self.load.disclose(livestock.BRAND_FIELDS)
        seen = seen or {name: LOADED[name] for name in livestock.BRAND_FIELDS}
        return livestock.verify_brand(CLIENT, self.load_tx, shown, seen,
                                      **dict(NAMES, ref=REF, **changes))

    def test_number_and_head_count_and_no_more(self):
        verdict = self.look()
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(set(verdict.details["fields"]), set(livestock.BRAND_FIELDS))
        self.refused(self.look(self.load.disclose(["head_count"])), "exactly")
        self.refused(self.look(self.load.disclose(livestock.BRAND_FIELDS + ("lot_id",))), "exactly")

    def test_what_was_seen_must_match(self):
        self.refused(self.look(seen={"brand_certificate_number": "BRAND-TEST-0002",
                                     "head_count": 62}), "BRAND-TEST-0002")
        self.refused(self.look(seen={"brand_certificate_number": "BRAND-TEST-0001",
                                     "head_count": 64}), "signed 62, seen 64")
        with self.assertRaises(ValueError):
            self.look(seen={"head_count": 62})

    def test_another_load_or_a_second_record(self):
        other = livestock.make_load_record(dict(LOADED, head_count=60))
        self.refused(self.look(other.disclose(livestock.BRAND_FIELDS)), "does not match the root")
        self.refused(self.look(seller=STRANGER.address), "not signed by")
        self.ledger.cosign([SELLER, DRIVER], other.root(), LOAD)
        self.refused(self.look(), "2 livestock-load records exist")

    def test_old_papers_do_not_pass_for_a_new_load(self):
        self.assertTrue(self.look())
        self.unloaded()
        self.refused(self.look(), "already stamped the unloading")


class RoadTest(OnLedger):

    def road(self, proof=None, **options):
        proof = proof or livestock.make_proof(self.load, self.load_tx)
        return livestock.verify_road(CLIENT, proof, ref=REF, **dict(NAMES, **options))

    def rest(self, kind, after, wallet=DRIVER, **options):
        return self.ledger.stamp(wallet, options.pop("root", self.load.root()), kind,
                                 int(after * HOUR), **options)

    def test_under_way(self):
        self.ledger.close(27 * HOUR)
        verdict = self.road()
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["hours_since_loading"], Decimal("27.00"))
        self.ledger.close(2 * HOUR)
        self.refused(self.road(), "Exceptions were not looked at. 29:00:00 on the truck "
                                  "without a rest of 5:00:00")
        self.assertTrue(self.road(limit=36 * HOUR))

    def test_a_rest_on_the_way(self):
        self.rest(REST_START, 20)
        self.ledger.close(8 * HOUR + 60)
        verdict = self.road()
        self.assertTrue(verdict.details["resting"])
        self.assertIn("off the truck now", verdict.reason)
        self.rest(REST_END, 0.01)
        proof = self.unloaded(after=20 * HOUR)
        self.assertTrue(self.road(proof, receiver=RECEIVER.address))
        self.refused(self.road(proof), "was unloaded: name the receiver")

    def test_a_rest_cut_short_and_one_never_ended(self):
        self.rest(REST_START, 20)
        self.rest(REST_END, 4)
        self.rest(REST_START, 3)
        proof = self.unloaded(after=2 * HOUR)
        verdict = self.road(proof, receiver=RECEIVER.address)
        self.refused(verdict, "Exceptions were not looked at. 29:00:00")
        self.assertEqual(verdict.details["short_rests"], 1)

    def test_stamps_that_are_not_the_drivers_own_rest_for_this_load(self):
        def pair(**options):
            self.setUp()
            self.rest(REST_START, 10, **options)
            self.rest(REST_END, 6, **options)
            self.ledger.close(13 * HOUR)
            return self.road()
        self.assertTrue(pair())
        for options in ({"wallet": STRANGER}, {"root": "ee" * 32}, {"ref": "haul-other"},
                        {"bundle": "ee" * 32}, {"extra": {"Delegate": STRANGER.address}},
                        {"extra": {"Domain": "61"}}, {"TransactionResult": "tecNO_PERMISSION"},
                        {"extra": {"TransactionType": "Payment", "Amount": "1",
                                   "Destination": STRANGER.address}}):
            self.refused(pair(**options), "Exceptions were not looked at. 29:00:00")

    def test_a_rest_after_unloading_does_not_count(self):
        proof = self.unloaded(after=29 * HOUR)
        self.rest(REST_START, 1)
        self.rest(REST_END, 6)
        self.refused(self.road(proof, receiver=RECEIVER.address),
                     "Exceptions were not looked at. 29:00:00")

    def test_names(self):
        with self.assertRaises(ValueError):
            self.road(buyer=BUYER.address)
        with self.assertRaises(ValueError):
            self.road(receiver=DRIVER.address)
        for wrong in (None, 0, -1, "90", 90.0, float("nan"), float("inf")):
            for name in ("limit", "rest"):
                with self.assertRaises(ValueError):
                    self.road(**{name: wrong})
        self.refused(self.road(receiver=RECEIVER.address), "no unload record")


class SigningTest(OnLedger):

    def batch(self, wallets, root, kind, end=20, ref=REF, more=()):
        inner = {"fee": "0", "signing_pub_key": "", "sequence": 7,
                 "last_ledger_sequence": self.ledger.index + end}
        stamps = [AccountSet(account=wallet.address, memos=[build_memo(root, kind, ref)], **inner)
                  for wallet in wallets]
        return Batch(account=wallets[0].address, flags=BatchFlag.TF_ALL_OR_NOTHING,
                     raw_transactions=stamps + [tx(inner) for tx in more])

    def unload_check(self, unload, batch, counted=UNLOAD_COUNT, copy_of=None, names=ENDS):
        return livestock.check_unload_signing(
            CLIENT, batch, copy_of or unload.to_private_dict(),
            livestock.make_proof(self.load, self.load_tx), counted=counted, ref=REF, **names)

    def test_a_load_record(self):
        with PretendLedger() as self.ledger:
            batch = self.batch([SELLER, DRIVER], self.load.root(), LOAD)

            def check(batch=batch, copy=None, counted=LOAD_COUNT, ref=REF, names=NAMES):
                return livestock.check_load_signing(
                    CLIENT, batch, copy or self.load.to_private_dict(), counted=counted, ref=ref,
                    **names)
            verdict = check()
            self.assertTrue(verdict, verdict.reason)
            self.assertEqual(verdict.details["fields"], LOADED)
            self.assertEqual(verdict.details["last_ledger"], self.ledger.index + 20)
            self.refused(check(counted={"head_count": 61}), "this party counted 61")
            self.refused(check(ref="haul-other"), "not a plain stamp of this record")
            self.refused(check(names=dict(NAMES, seller=STRANGER.address)), "exactly the parties")
            with self.assertRaises(ValueError):
                check(counted={})
            changed = self.load.to_private_dict()
            changed["fields"]["head_count"] = 64
            self.refused(check(copy=changed), "does not match its root")
            partial = Packet({"head_count": 62})
            self.refused(check(copy=partial.to_private_dict()), "exactly these fields")
            for nonsense in ({"fields": {}}, [1], "x"):
                self.refused(check(copy=nonsense), "the record is not good")
            crowd = self.batch([SELLER, DRIVER, STRANGER], self.load.root(), LOAD)
            self.refused(check(crowd), "exactly the parties")
            late = self.batch([SELLER, DRIVER], self.load.root(), LOAD, end=400)
            self.refused(check(late), "400 from now")
            paid = self.batch([SELLER, DRIVER], self.load.root(), LOAD, more=[
                lambda inner: Payment(account=DRIVER.address, destination=SELLER.address,
                                      amount="5000000", **inner)])
            self.refused(check(paid), "not a plain stamp")

    def test_a_haul_that_already_has_its_record(self):
        batch = self.batch([SELLER, DRIVER], self.load.root(), LOAD)
        verdict = livestock.check_load_signing(CLIENT, batch, self.load.to_private_dict(),
                                               counted=LOAD_COUNT, ref=REF, **NAMES)
        self.refused(verdict, "already has a livestock-load record")

    def test_an_unload_record(self):
        unload = livestock.make_unload_record(self.load.root(), UNLOADED)
        batch = self.batch([RECEIVER, DRIVER], unload.root(), UNLOAD)
        verdict = self.unload_check(unload, batch)
        self.assertTrue(verdict, verdict.reason)
        self.refused(self.unload_check(unload, batch, dict(UNLOAD_COUNT, downers=0)),
                     "counted 0")
        self.refused(self.unload_check(unload, batch, names=ALL), "exactly the parties")
        three = self.batch([RECEIVER, DRIVER, BUYER], unload.root(), UNLOAD)
        self.assertTrue(self.unload_check(unload, three, names=ALL))
        self.ledger.cosign([RECEIVER, DRIVER], unload.root(), UNLOAD)
        self.refused(self.unload_check(unload, batch), "already has a livestock-unload record")

    def test_an_unload_record_for_another_load(self):
        unload = livestock.make_unload_record("ee" * 32, UNLOADED)
        batch = self.batch([RECEIVER, DRIVER], unload.root(), UNLOAD)
        self.refused(self.unload_check(unload, batch), "a different load root")


if __name__ == "__main__":
    unittest.main()
