"""
Offline tests for two things: the network named in an offline signature, and
the fixed answers in tests/vectors.json.

    python -m unittest discover -s tests

tests/vectors.json is for anyone who writes the hashes and messages again in
another language. Its answers were worked out by separate code, not by this
library. Its version 1 signatures were made before the network was added to
the message, so they also show that old signatures still pass.
"""
import copy
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import handoff, net  # noqa: E402
from xrpl_logistics.record import Packet, canonical, digest, leaf_hash  # noqa: E402

ROOT = "ab" * 32
with open(os.path.join(HERE, "tests", "vectors.json"), encoding="utf-8") as handle:
    VECTORS = json.load(handle)
OLD, NEW = (group["signatures"] for group in VECTORS["detached"])


class LedgerCase(unittest.TestCase):
    """A pretend ledger whose clock stands before every expiry used here."""

    def setUp(self):
        for name, stand_in in (("ask_patiently", lambda *_: {"account_data": {}}),
                               ("ledger_time", lambda *_: 1)):
            patch = mock.patch.object(handoff, name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)
        self.testnet, self.devnet = (SimpleNamespace(url=net.NETWORKS[name]["url"])
                                     for name in ("testnet", "devnet"))


class NetworkTest(LedgerCase):

    def setUp(self):
        super().setUp()
        self.wallet = Wallet.create()

    def sign(self, **network):
        return handoff.sign_detached(self.wallet, ROOT, "delivery", [self.wallet.address],
                                     net.ripple_now() + 600, "job-1", **network)

    def test_a_signature_passes_on_its_own_network_only(self):
        for sig, network_id, here, there in (
                (self.sign(), 1, self.testnet, self.devnet),
                (self.sign(network="testnet"), 1, self.testnet, self.devnet),
                (self.sign(network="devnet"), 2, self.devnet, self.testnet)):
            with self.subTest(network_id):
                self.assertEqual(sig["body"]["network"], network_id)
                good = handoff.verify_detached(sig, here)
                self.assertTrue(good, good.reason)
                self.assertEqual(good.details["network"], network_id)
                bad = handoff.verify_detached(sig, there)
                self.assertFalse(bad)
                self.assertIn(f"signed for network {network_id}", bad.reason)
                self.assertIn("signed for network",
                              handoff.check_detached_bundle([sig], there).reason)

    def test_a_set_for_another_network_is_not_stamped(self):
        with mock.patch.object(handoff, "stamp") as stamped, \
                self.assertRaisesRegex(ValueError, "signed for network 2"):
            handoff.stamp_detached_bundle(self.testnet, self.wallet, [self.sign(network="devnet")])
        stamped.assert_not_called()

    def test_the_network_cannot_be_changed_or_taken_out(self):
        def moved(body):
            body["network"] = 2

        def removed(body):
            del body["network"]             # what is left has the shape of an old body

        for change in (moved, removed):
            with self.subTest(change.__name__):
                bad = copy.deepcopy(self.sign())
                change(bad["body"])
                self.assertIn("does not match the body", handoff.verify_detached(bad).reason)
        added = copy.deepcopy(OLD[0])
        added["body"]["network"] = 1
        self.assertIn("does not match the body", handoff.verify_detached(added).reason)

    def test_no_other_network_can_be_named(self):
        for name in ("mainnet", "", None, 1):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "testnet or devnet"):
                self.sign(network=name)
        for network_id in (0, 3, True, "1", None):
            with self.subTest(network_id):
                bad = copy.deepcopy(self.sign())
                bad["body"]["network"] = network_id
                self.assertIn("network must be 1", handoff.verify_detached(bad).reason)

    def test_with_no_ledger_the_reason_says_what_was_not_checked(self):
        sig = self.sign()
        self.assertIn("expiry not checked", handoff.verify_detached(sig).reason)
        self.assertNotIn("not checked", handoff.verify_detached(sig, self.testnet).reason)


class OldSignatureTest(LedgerCase):
    """Signatures made before the network was part of the message."""

    def test_they_still_pass_and_name_no_network(self):
        for client in (None, self.testnet, self.devnet):
            for sig in OLD:
                verdict = handoff.verify_detached(sig, client)
                self.assertTrue(verdict, verdict.reason)
                self.assertIsNone(verdict.details["network"])
            self.assertTrue(handoff.check_detached_bundle(OLD, client))

    def test_an_old_and_a_new_one_are_not_one_set(self):
        self.assertIn("not all over the same record",
                      handoff.check_detached_bundle([OLD[0], NEW[0]]).reason)


class VectorTest(unittest.TestCase):

    def test_canonical_json(self):
        for case in VECTORS["canonical"]:
            with self.subTest(case["record"]):
                self.assertEqual(canonical(case["record"]).hex(), case["utf8_hex"])
                self.assertEqual(digest(case["record"]), case["sha256"])

    def test_packets(self):
        for case in VECTORS["packets"]:
            with self.subTest(sorted(case["fields"])):
                self.assertEqual([leaf_hash(name, case["fields"][name],
                                            bytes.fromhex(case["salts"][name])).hex()
                                  for name in sorted(case["fields"])], case["leaves"])
                self.assertEqual(Packet(case["fields"], case["salts"]).root(), case["root"])

    def test_detached_signatures(self):
        for group in VECTORS["detached"]:
            with self.subTest(group["version"]):
                self.assertEqual([handoff.detached_message(sig["body"]).hex()
                                  for sig in group["signatures"]], group["messages_hex"])
                verdict = handoff.check_detached_bundle(group["signatures"])
                self.assertTrue(verdict, verdict.reason)
                self.assertEqual(verdict.details["bundle"], group["bundle"])


if __name__ == "__main__":
    unittest.main()
