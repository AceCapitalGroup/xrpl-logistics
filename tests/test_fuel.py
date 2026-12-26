"""
Offline tests for fuel.py. No network: the ledger's answers are stood in for.

    python -m unittest discover -s tests

The ledger side is proven by examples/10_fuel.py, which runs on testnet. The
answers built here have the shape seen there.
"""
import copy
import json
import os
import sys
import unittest
from dataclasses import replace
from decimal import Decimal, getcontext, localcontext
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import AccountSet, Payment  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import fuel  # noqa: E402
from xrpl_logistics.record import Packet, Verdict  # noqa: E402
from xrpl_logistics.stamp import build_memo  # noqa: E402

PUBLISHER, BROKER, CARRIER, DOCK, DRIVER, STATION, STRANGER = (
    Wallet.create().address for _ in range(7))
FEED = fuel.Feed(PUBLISHER, 1, "DIESEL-US")
WEEK = "2026-12-21"
POSTED = fuel._week_start(WEEK) + fuel.DAY      # a Tuesday
REF, HASH, OTHER_HASH = "job-0a1b2c3d4e5f", "AB" * 32, "CD" * 32


def terms(**changes):
    facts = dict(feed=FEED, base="3.000", step="0.060", cents_per_step="1", max_age_days=14)
    return fuel.Schedule(**dict(facts, **changes))


def packet(schedule=None, miles=620):
    return Packet({"load": "LOAD-TEST-0010", "miles": miles,
                   "fuel_schedule": (schedule or terms()).to_field()})


def shown(record):
    return record.disclose(["fuel_schedule", "miles"])


def feed_node(price="1086", week=WEEK, posted=POSTED, **changes):
    """A price feed as the ledger holds it. "1086" is hex for 4230."""
    label = (fuel.URI_PREFIX + "DIESEL-US:" + week).encode().hex().upper()
    pair = {"AssetPrice": price, "BaseAsset": FEED.asset, "QuoteAsset": "USD", "Scale": 3}
    return dict({"Owner": PUBLISHER, "LastUpdateTime": posted + 946684800, "URI": label,
                 "PriceDataSeries": [{"PriceData": pair}], "PreviousTxnID": HASH}, **changes)


def answers(**nodes):
    """Stand in for ask_patiently(): answers a LedgerEntry request for each kind of entry."""
    def ask(_client, request, _not_yet):
        asked = request.to_dict()
        if "mptoken" in asked:
            node = nodes.get(asked["mptoken"]["account"])
        else:
            node = nodes.get("oracle" if "oracle" in asked else "issuance")
        if node is None:
            raise LookupError("entryNotFound")
        return {"validated": True, "node": node}
    return mock.patch.object(fuel, "ask_patiently", ask)


class Arithmetic(unittest.TestCase):
    def test_whole_steps_only(self):
        for price, cents in (("4.230", "20"), ("3.060", "1"), ("3.059", "0"), ("3.120", "2"),
                             ("3.000", "0"), ("2.500", "0"), ("4.199", "19"), ("4.200", "20")):
            self.assertEqual(fuel.cents_per_mile(terms(), Decimal(price)), Decimal(cents), price)

    def test_total_is_rounded_half_up_to_a_cent(self):
        half = terms(cents_per_step="0.5")
        self.assertEqual(fuel.surcharge(half, Decimal("3.060"), 1), Decimal("0.01"))
        self.assertEqual(fuel.surcharge(terms(), Decimal("4.230"), 620), Decimal("124.00"))

    def test_the_callers_decimal_settings_do_not_matter(self):
        with localcontext() as context:
            context.prec = 2
            self.assertEqual(fuel.surcharge(terms(), Decimal("4.230"), 1234), Decimal("246.80"))
        self.assertGreater(getcontext().prec, 2)

    def test_floats_and_bad_miles_are_refused(self):
        for price in (4.23, "4.23", Decimal("NaN"), Decimal(0), Decimal(100)):
            with self.assertRaises(ValueError):
                fuel.cents_per_mile(terms(), price)
        for miles in (0, -5, 10.5, "620", True, None):
            with self.assertRaises(ValueError):
                fuel.surcharge(terms(), Decimal("4.230"), miles)

    def test_units(self):
        self.assertEqual([fuel.units(v) for v in ("412.50", "412.5", "1")], [41250, 41250, 100])
        for value in ("0", "0.00", "1.005", "-1", "1e3", " 1", "1\n", 412.5, None, ""):
            with self.assertRaises(ValueError):
                fuel.units(value)


class Terms(unittest.TestCase):
    def test_a_schedule_survives_its_packet(self):
        record = Packet.from_private_dict(json.loads(json.dumps(packet().to_private_dict())))
        verdict = fuel.check_rate_confirmation(record.root(), shown(record), FEED)
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details, {"schedule": terms(), "miles": 620})

    def test_malformed_schedules_are_refused(self):
        good = terms().to_field()
        bad = [None, "x", [], {}, dict(good, extra=1), {k: good[k] for k in good if k != "step"},
               dict(good, rule="ask the broker"), dict(good, base=3), dict(good, step="0.000"),
               dict(good, cents_per_step="0"), dict(good, step="-0.06"),
               dict(good, max_age_days=True), dict(good, max_age_days=0),
               dict(good, feed=None), dict(good, feed=dict(good["feed"], publisher="nobody")),
               dict(good, feed=dict(good["feed"], document="1")),
               dict(good, feed=dict(good["feed"], series="diesel")),
               dict(good, feed=dict(good["feed"], note="x"))]
        for field in bad:
            with self.assertRaises(ValueError, msg=repr(field)):
                fuel.Schedule.from_field(field)
            record = Packet({"miles": 620, "fuel_schedule": field})
            self.assertFalse(fuel.check_rate_confirmation(record.root(), shown(record), FEED))

    def test_another_feed_is_refused(self):
        for changes in ({"publisher": STRANGER}, {"document": 2}, {"series": "DIESEL-CA"}):
            record = packet(terms(feed=replace(FEED, **changes)))
            verdict = fuel.check_rate_confirmation(record.root(), shown(record), FEED)
            self.assertFalse(verdict)
            self.assertIn("the schedule uses", verdict.reason)

    def test_missing_or_changed_fields_are_refused(self):
        record = packet()
        self.assertFalse(fuel.check_rate_confirmation(
            record.root(), record.disclose(["miles"]), FEED))
        self.assertFalse(fuel.check_rate_confirmation(
            record.root(), record.disclose(["fuel_schedule"]), FEED))
        changed = copy.deepcopy(shown(record))
        changed["fields"][1]["value"] = 6200
        self.assertFalse(fuel.check_rate_confirmation(record.root(), changed, FEED))
        self.assertFalse(fuel.check_rate_confirmation("00" * 32, shown(record), FEED))


class Price(unittest.TestCase):
    def verify(self, node, closed=POSTED + 3600, max_age=14 * fuel.DAY, feed=FEED):
        with answers(oracle=node), mock.patch.object(fuel, "ledger_time", return_value=closed):
            return fuel.verify_price(None, feed, max_age, 900)

    def test_the_price_is_read_as_hex(self):
        verdict = self.verify(feed_node())
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details, {"price": Decimal("4.230"), "week": WEEK,
                                           "posted": POSTED, "posting": HASH,
                                           "ledger_index": 900})

    def test_a_stale_price_is_refused(self):
        self.assertTrue(self.verify(feed_node(), POSTED + 60, fuel.DAY + 60))
        self.assertIn("stale: posted", self.verify(feed_node(), POSTED + 61, 60).reason)

    def test_an_old_week_posted_again_is_refused(self):
        verdict = self.verify(feed_node(week="2026-12-07"))
        self.assertIn("for the week of 2026-12-07", verdict.reason)

    def test_a_week_that_had_not_begun_is_refused(self):
        self.assertIn("had not begun", self.verify(feed_node(week="2026-12-28")).reason)

    def test_unreadable_feeds_are_refused(self):
        dropped = feed_node()
        del dropped["PriceDataSeries"][0]["PriceData"]["AssetPrice"]
        euros = feed_node()
        euros["PriceDataSeries"][0]["PriceData"]["QuoteAsset"] = "EUR"
        for node in (None, dropped, euros, feed_node(PriceDataSeries=[]), feed_node(price="0"),
                     feed_node(price="F" * 16), feed_node(URI=""), feed_node(URI="zz"),
                     feed_node(URI="FF"), feed_node(week="2026-02-30"), feed_node(week="soon"),
                     feed_node(week="WITHDRAWN:" + WEEK),
                     feed_node(Owner=STRANGER)):
            verdict = self.verify(node)
            self.assertFalse(verdict)
            self.assertIn("no usable price", verdict.reason)
        self.assertFalse(self.verify(feed_node(), feed=replace(FEED, series="DIESEL-CA")))

    def test_a_stuck_server_is_refused(self):
        stuck = LookupError("the server's latest ledger is old")
        with mock.patch.object(fuel, "validated_ledger", side_effect=stuck):
            self.assertFalse(fuel.verify_price(None, FEED, 60))

    def test_max_age_must_be_a_number_of_seconds(self):
        for age in (None, 0, -1, 1.5, True):
            with self.assertRaises(ValueError):
                fuel.verify_price(None, FEED, age)

    def test_posting_needs_the_publisher_a_price_and_a_week(self):
        wallet = Wallet.create()
        feed = replace(FEED, publisher=wallet.address)
        with mock.patch.object(fuel, "ledger_time", return_value=POSTED), \
                mock.patch.object(fuel, "send", side_effect=lambda _c, tx, _w: tx):
            tx = fuel.post_price(None, wallet, feed, "4.23", WEEK).to_xrpl()
            self.assertEqual(tx["PriceDataSeries"][0]["PriceData"]["AssetPrice"], 4230)
            self.assertEqual(bytes.fromhex(tx["Provider"]).decode(), "SYNTHETIC TEST PRICES")
            for args in ((feed, 4.23, WEEK), (feed, "4.2301", WEEK), (feed, "4.23", "21/12/26"),
                         (FEED, "4.23", WEEK)):
                with self.assertRaises(ValueError):
                    fuel.post_price(None, wallet, *args)


class Surcharge(unittest.TestCase):
    PICKUP_LEDGER = 900

    def setUp(self):
        self.record = packet()
        self.load = fuel.Load(self.record.root(), REF, BROKER, CARRIER, DOCK, DRIVER)
        self.ledgers = {"tender": 890, "pickup": self.PICKUP_LEDGER}
        self.histories = {DOCK: [], DRIVER: []}
        self.node, self.asked = feed_node(), []

    def stamped(self, account, kind="pickup", root=None, ref=REF, batch=None, **tx):
        """A stamp the way an account's history holds it."""
        memos = AccountSet(account=account, memos=[build_memo(root or self.load.root, kind, ref)]
                           ).to_xrpl()["Memos"]
        return {"hash": OTHER_HASH, "meta": {"TransactionResult": "tesSUCCESS",
                                             "ParentBatchID": batch},
                "tx_json": dict({"TransactionType": "AccountSet", "Account": account,
                                 "Memos": memos}, **tx)}

    def verify(self, billed="124.00", load=None, feed=FEED):
        def cosigned(_client, tx_hash, root, accounts, **named):
            self.asked.append((tx_hash, root, tuple(accounts), named))
            return Verdict(True, "", {"ledger_index": self.ledgers[named["expected_kind"]]})
        with answers(oracle=self.node), \
                mock.patch.object(fuel, "ledger_time", return_value=POSTED + 3600), \
                mock.patch.object(fuel, "verify_cosign_batch", cosigned), \
                mock.patch.object(fuel, "full_history",
                                  side_effect=lambda _c, account, _l: self.histories[account]):
            return fuel.verify_surcharge(None, load or self.load, shown(self.record), feed,
                                         "11" * 32, HASH, billed)

    def test_the_right_amount_passes(self):
        verdict = self.verify()
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["amount"], Decimal("124.00"))
        self.assertEqual(verdict.details["cents_per_mile"], Decimal(20))

    def test_accounts_kind_and_ref_are_always_named(self):
        self.verify()
        root = self.load.root
        self.assertEqual(self.asked, [
            ("11" * 32, root, (BROKER, CARRIER),
             {"expected_kind": "tender", "expected_ref": REF, "exact_accounts": True}),
            (HASH, root, (DOCK, DRIVER),
             {"expected_kind": "pickup", "expected_ref": REF, "exact_accounts": True})])

    def test_a_wrong_or_malformed_bill_is_refused(self):
        for billed in ("142.60", "124.01", "123.99", "0.00", "124.000", "-124.00", 124.0, None):
            self.assertFalse(self.verify(billed), billed)

    def test_an_earlier_pickup_is_refused(self):
        for account in (DOCK, DRIVER):          # the dock may have signed with another driver
            self.histories = {DOCK: [], DRIVER: []}
            self.histories[account] = [self.stamped(account, batch=OTHER_HASH)]
            verdict = self.verify()
            self.assertFalse(verdict)
            self.assertIn("had already signed this pickup", verdict.reason)

    def test_an_earlier_pickup_under_another_ref_is_refused(self):
        for ref in (None, "job-other"):         # seen on testnet: the root says it is this load
            self.histories[DRIVER] = [self.stamped(DRIVER, ref=ref, batch=OTHER_HASH)]
            self.assertIn("had already signed this pickup", self.verify().reason)

    def test_other_records_do_not_count_as_a_pickup(self):
        failed = self.stamped(DRIVER)
        failed["meta"]["TransactionResult"] = "tecSOMETHING"
        self.histories[DRIVER] = [
            self.stamped(DRIVER, batch=HASH),               # the pickup itself
            self.stamped(DRIVER, kind="delivery"),
            self.stamped(DRIVER, root="22" * 32), self.stamped(DRIVER, Delegate=STRANGER), failed,
            {"hash": OTHER_HASH, "meta": {"TransactionResult": "tesSUCCESS"},
             "tx_json": {"TransactionType": "Payment", "Account": DRIVER}}]
        self.assertTrue(self.verify())

    def test_history_that_cannot_be_proven_whole_is_refused(self):
        with mock.patch.object(fuel, "_earlier_pickup", side_effect=LookupError("a gap")):
            self.assertEqual(self.verify().reason, "a gap")

    def test_terms_signed_after_the_pickup_are_refused(self):
        self.ledgers["tender"] = self.PICKUP_LEDGER + 1
        self.assertIn("after the pickup", self.verify().reason)

    def test_a_stale_price_at_pickup_is_refused(self):
        self.node = feed_node(week="2026-12-07", posted=POSTED - 14 * fuel.DAY)
        self.assertIn("stale", self.verify().reason)

    def test_another_publisher_is_refused(self):
        self.assertFalse(self.verify(feed=replace(FEED, publisher=STRANGER)))

    def test_a_load_names_everything(self):
        for change in ({"ref": None}, {"ref": "two words"}, {"root": "abc"}, {"driver": None},
                       {"broker": ""}):
            with self.assertRaises(ValueError):
                replace(self.load, **change)


class Token(unittest.TestCase):
    ADVANCE = fuel.Advance(BROKER, DRIVER, STATION, "600.00", "ab" * 32, REF)
    CREATED = {"TransactionType": "MPTokenIssuanceCreate", "Account": BROKER, "Sequence": 769314,
               "Flags": 102, "AssetScale": 2, "MaximumAmount": "60000", "Fee": "10",
               "Memos": [], "SigningPubKey": "", "TxnSignature": "", "date": 1}
    TOKEN = fuel.issuance_id(CREATED)

    def issuance(self, **changes):
        return dict({"LedgerEntryType": "MPTokenIssuance", "Flags": 102, "Issuer": BROKER,
                     "Sequence": 769314, "AssetScale": 2, "MaximumAmount": "60000",
                     "OutstandingAmount": "0", "OwnerNode": "0", "PreviousTxnID": HASH,
                     "PreviousTxnLgrSeq": 1, "index": "x", "mpt_issuance_id": self.TOKEN},
                    **changes)

    def verify(self, issuance=None, driver=2, station=2, made="MPTokenIssuanceCreate", stamp=True):
        nodes = {name: None if flags is None else {"Flags": flags, "MPTAmount": "60000"}
                 for name, flags in ((DRIVER, driver), (STATION, station))}
        stamped = Verdict(stamp, "why", {"type": made, "ledger_index": 5})
        with answers(issuance=issuance or self.issuance(), **nodes), \
                mock.patch.object(fuel, "verify_stamp", return_value=stamped) as check, \
                mock.patch.object(fuel, "fetch_tx", return_value={"tx_json": self.CREATED}):
            verdict = fuel.verify_advance(None, HASH, self.ADVANCE, 900)
        check.assert_called_once_with(None, HASH, self.ADVANCE.root, BROKER, any_type=True,
                                      expected_kind="fuel-advance", expected_ref=REF)
        return verdict

    def test_the_token_id_seen_on_testnet(self):
        self.assertEqual(fuel.issuance_id({
            "Account": "rEFadQNLKokrAoB4BPKDHaQV1Y4LPxWHtV", "Sequence": 769314}),
            "000BBD22A27A02447046C9504DE21E129B22486648795E74")

    def test_a_plain_advance_passes(self):
        verdict = self.verify()
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details, {"token": self.TOKEN, "driver_holds": Decimal("600.00"),
                                           "ledger_index": 900})

    def test_a_token_that_is_not_plain_is_refused(self):
        for change in ({"Flags": 103}, {"Flags": 98}, {"Flags": 110}, {"TransferFee": 500},
                       {"AssetScale": 0}, {"MaximumAmount": "6000000"}, {"MutableFlags": 1},
                       {"DomainID": "x"}):
            self.assertFalse(self.verify(self.issuance(**change)), change)

    def test_both_holders_must_be_approved_and_unlocked(self):
        for flags in (None, 0, 1, 3):
            self.assertFalse(self.verify(driver=flags), flags)
            self.assertFalse(self.verify(station=flags), flags)

    def test_the_wrong_transaction_is_refused(self):
        self.assertFalse(self.verify(made="AccountSet"))
        self.assertFalse(self.verify(stamp=False))

    def test_a_settlement_needs_the_agreed_token(self):
        """Seen on testnet: a token in whole dollars with a fee, settled as if it were in cents."""
        made = Verdict(True, "", {"type": "MPTokenIssuanceCreate", "ledger_index": 5})
        for change, ok in (({}, True), ({"Flags": 102 | 0x40000000}, True), ({"Flags": 98}, False),
                           ({"AssetScale": 0}, False), ({"MaximumAmount": "6000000"}, False),
                           ({"TransferFee": 1000}, False), ({"MutableFlags": 1}, False)):
            tx = {"tx_json": dict(self.CREATED, **change)}
            with mock.patch.object(fuel, "verify_stamp", return_value=made), \
                    mock.patch.object(fuel, "fetch_tx", return_value=tx):
                if ok:
                    self.assertEqual(fuel._created(None, HASH, self.ADVANCE), (self.TOKEN, 5))
                    continue
                with mock.patch.object(fuel, "account_history", side_effect=AssertionError):
                    self.assertFalse(fuel.verify_settlement(
                        None, HASH, self.ADVANCE, "412.50", 900), change)

    def test_an_advance_names_everything(self):
        for change in ({"ref": None}, {"value": "0"}, {"value": 600}, {"station": DRIVER},
                       {"issuer": "x"}, {"root": "zz"}):
            with self.assertRaises(ValueError):
                replace(self.ADVANCE, **change)

    def paid(self, value="412.50", stamp=True, **changes):
        delivered = {"mpt_issuance_id": self.TOKEN, "value": "41250"}
        facts = dict({"type": "Payment", "to": STATION, "delivered": delivered}, **changes)
        stamped = Verdict(stamp, "why", {"type": facts["type"], "close_time_iso": "now"})
        result = {"tx_json": {"Destination": facts["to"]},
                  "meta": {"delivered_amount": facts["delivered"]}}
        with mock.patch.object(fuel, "verify_stamp", return_value=stamped) as check, \
                mock.patch.object(fuel, "fetch_tx", return_value=result):
            verdict = fuel.verify_fuel_payment(None, HASH, self.ADVANCE, self.TOKEN, value,
                                               "cd" * 32)
        check.assert_called_once_with(None, HASH, "cd" * 32, DRIVER, any_type=True,
                                      expected_kind="fuel-purchase", expected_ref=REF)
        return verdict

    def test_a_fuel_payment(self):
        self.assertTrue(self.paid())
        self.assertFalse(self.paid(stamp=False))
        self.assertFalse(self.paid(type="AccountSet"))
        self.assertFalse(self.paid(to=STRANGER))
        self.assertFalse(self.paid(value="412.51"))
        for delivered in (None, "41250", {"mpt_issuance_id": self.TOKEN, "value": "1"},
                          {"mpt_issuance_id": "00" * 24, "value": "41250"}):
            self.assertFalse(self.paid(delivered=delivered))

    def test_a_payment_in_another_issuers_token_is_refused(self):
        fake = fuel.issuance_id({"Account": DRIVER, "Sequence": 5})
        for token in (fake, None, "", self.TOKEN.lower()):
            verdict = fuel.verify_fuel_payment(None, HASH, self.ADVANCE, token, "412.50", "cd" * 32)
            self.assertFalse(verdict, token)
            self.assertIn("not made by the issuer", verdict.reason)

    def test_the_flags_of_a_payment_and_a_purchase_memo(self):
        memo = build_memo("cd" * 32, fuel.PURCHASE_KIND, REF)
        tx = fuel.fuel_payment(DRIVER, STATION, self.TOKEN, "412.50", [memo])
        self.assertIsInstance(tx, Payment)
        self.assertEqual(tx.to_xrpl()["Amount"], {"mpt_issuance_id": self.TOKEN, "value": "41250"})


class Settlement(unittest.TestCase):
    """The driver's history, entry by entry, and the sums read from it."""

    def entry(self, after, kind="Payment", sender=BROKER, to=None, how="ModifiedNode"):
        """One transaction that left the driver holding `after` cents. Zero is left out."""
        node = {"Account": DRIVER, "MPTokenIssuanceID": Token.TOKEN, "Flags": 2}
        if after:
            node["MPTAmount"] = str(after)
        inside = {"LedgerEntryType": "MPToken",
                  "NewFields" if how == "CreatedNode" else "FinalFields": node}
        tx = {"TransactionType": kind, "Account": sender}
        if to:
            tx["Destination"] = to
        return {"hash": HASH, "tx_json": tx, "meta": {"AffectedNodes": [
            {"ModifiedNode": {"LedgerEntryType": "AccountRoot"}}, {how: inside}]}}

    def setUp(self):
        self.history = [
            self.entry(0, "MPTokenAuthorize", DRIVER, how="CreatedNode"),
            self.entry(0, "MPTokenAuthorize"),
            self.entry(60000, to=DRIVER),
            self.entry(18750, sender=DRIVER, to=STATION),
            self.entry(18750, "MPTokenIssuanceSet"),
            self.entry(17750, sender=DRIVER, to=BROKER),
            self.entry(0, "Clawback")]

    def verify(self, deducted="412.50", held="0"):
        with mock.patch.object(fuel, "_created", return_value=(Token.TOKEN, 5)), \
                mock.patch.object(fuel, "account_history", return_value=self.history) as read, \
                mock.patch.object(fuel, "held", return_value=Decimal(held)):
            verdict = fuel.verify_settlement(None, HASH, Token.ADVANCE, deducted, 900)
        read.assert_called_once_with(None, DRIVER, 5, 900)
        return verdict

    def test_the_sums(self):
        verdict = self.verify()
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual({name: str(value) for name, value in verdict.details.items()},
                         {"issued": "600.00", "spent": "412.50", "returned": "10.00",
                          "clawed_back": "177.50", "left": "0.00"})

    def test_a_refund_by_the_truck_stop_counts(self):
        self.history[5:6] = [self.entry(28750, sender=STATION, to=DRIVER)]
        self.assertFalse(self.verify())
        self.assertTrue(self.verify("312.50"))

    def test_a_wrong_deduction_is_refused(self):
        for deducted in ("600.00", "412.51", "0.00", 412.5, None):
            self.assertFalse(self.verify(deducted), deducted)

    def test_anything_left_over_is_refused(self):
        self.history.pop()
        self.assertIn("still holds 177.50", self.verify(held="177.50").reason)

    def test_a_history_that_does_not_match_the_ledger_is_refused(self):
        self.assertIn("adds up to", self.verify(held="1.00").reason)

    def test_a_payment_to_somebody_else_is_refused(self):
        self.history[3] = self.entry(18750, sender=DRIVER, to=STRANGER)
        self.assertIn("no part in this advance", self.verify().reason)

    def test_a_short_or_double_payout_is_refused(self):
        self.history[2] = self.entry(50000, to=DRIVER)
        self.assertFalse(self.verify("312.50"))

    def test_an_entry_that_was_deleted_counts_as_zero(self):
        self.history[-1] = self.entry(17750, "Clawback", how="DeletedNode")
        self.assertTrue(self.verify())


if __name__ == "__main__":
    unittest.main()
