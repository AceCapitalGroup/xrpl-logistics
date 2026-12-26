"""
Offline tests for examples/13_one_load.py: the parts that need no network.

The run itself needs the test network. Its saved result is checked here for
shape, so the README cannot quote a run that was not saved.
"""
import importlib.util
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from xrpl.wallet import Wallet

from xrpl_logistics import bol, detention as det
from xrpl_logistics.net import _refuse_secrets

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_example():
    spec = importlib.util.spec_from_file_location(
        "one_load", os.path.join(HERE, "examples", "13_one_load.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OneLoad(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.example = load_example()
        cls.w = SimpleNamespace(**{role: Wallet.create() for role in cls.example.ROLES})

    def book(self):
        with mock.patch.object(self.example, "ledger_time", return_value=800_000_000):
            return self.example.book(None, self.w)

    def test_rate_confirmation_holds_the_detention_terms(self):
        load = self.book()
        made = det.Appointment(load.root, load.ref, load.terms_shown)
        self.assertEqual(made.terms.shipper, self.w.broker.address)
        self.assertEqual(made.terms.facility, self.w.receiver_dock.address)
        self.assertEqual(made.terms.driver, self.w.driver.address)
        self.assertEqual(load.packet.fields["rate"]["amount"], self.example.RATE)

    def test_two_bookings_do_not_share_a_ref_or_a_root(self):
        one, two = self.book(), self.book()
        self.assertNotEqual(one.ref, two.ref)
        self.assertNotEqual(one.root, two.root)         # fresh salts every time

    def test_the_bill_matches_the_truck(self):
        with tempfile.TemporaryDirectory() as folder:
            load = self.book()
            bill = self.example.sample_bill(folder, load)
        self.assertEqual(bill.fields["bill_type"], "straight")
        self.assertEqual(bill.fields["rate_root"], load.root)
        # What the dock is shown of the rate confirmation matches the truck, and has no rate.
        shown = {item["name"]: item["value"] for item in load.truck_shown["fields"]}
        self.assertEqual(shown, self.example.AT_THE_DOOR)
        for name in bol.ROADSIDE_FIELDS:
            self.assertEqual(bill.fields[name], self.example.TRUCK[name])

    def test_saved_run(self):
        path = os.path.join(HERE, "results", "13_one_load.json")
        with open(path) as f:
            saved = json.load(f)
        _refuse_secrets(saved)
        self.assertEqual(saved["network"], "testnet")
        self.assertEqual(saved["findings"], self.example.FINDINGS)
        outcomes = [check["outcome"] for check in saved["checks"]]
        self.assertEqual((outcomes.count("verified"), outcomes.count("refused")), (14, 9))
        self.assertEqual(saved["measured"]["transactions_for_the_load"], 12)
        self.assertEqual(saved["measured"]["fees_drops_for_the_load"], 735)
        file = saved["load_file"]
        for name in ("tender_tx", "lock_tx", "check_tx", "pickup_tx", "arrive_tx", "depart_tx",
                     "pay_tx", "cash_tx"):
            self.assertRegex(file[name], r"^[0-9A-F]{64}$")


if __name__ == "__main__":
    unittest.main()
