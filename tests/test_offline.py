"""
Offline tests for the core. No network, no ledger, a few seconds to run.

    python -m unittest discover -s tests

The ledger side is proven by examples/00_core.py, which runs on testnet.
"""
import copy
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl import CryptoAlgorithm  # noqa: E402
from xrpl.core.binarycodec import decode  # noqa: E402
from xrpl.models.requests import AccountTx  # noqa: E402
from xrpl.models.transactions import (  # noqa: E402
    AccountDelete, AccountSet, Batch, EscrowFinish, Payment, PaymentChannelClaim,
)
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import handoff, net, stamp  # noqa: E402
from xrpl_logistics.record import (  # noqa: E402
    Packet, canonical, digest, file_digest, hex32, verify_disclosure,
)

ROOT = "ab" * 32
FIELDS = {"load": "LOAD-TEST-0001", "rate": "1850.00", "vin": "TESTVIN0000000000"}
SALTS = {"load": "00" * 16, "rate": "11" * 16, "vin": "22" * 16}


class CanonicalTest(unittest.TestCase):

    def test_known_bytes(self):
        self.assertEqual(canonical({"b": 1, "a": "x"}), b'{"a":"x","b":1}')
        self.assertEqual(canonical({"n": None, "t": True, "list": [1, "2", -3]}),
                         b'{"list":[1,"2",-3],"n":null,"t":true}')
        self.assertEqual(canonical("\u20ac \"quoted\" \n \x01"),
                         '"\u20ac \\"quoted\\" \\n \\u0001"'.encode("utf-8"))
        self.assertEqual(digest({"b": 1, "a": "x"}),
                         "cdab067e9f3beb32d1252cfd63e492592fecbf591b0d08cadb24bb17f3864246")

    def test_key_order_is_utf16(self):
        # U+FB33 sorts after U+1F600 in UTF-16, the other way round by code point.
        self.assertEqual(canonical({"\ufb33": 1, "\U0001f600": 2}),
                         '{"\U0001f600":2,"\ufb33":1}'.encode("utf-8"))

    def test_refused_values(self):
        for bad in (1.5, float("nan"), 2 ** 53, {1: "x"}, b"bytes", {"a": {1, 2}}, "\ud800"):
            with self.assertRaises(ValueError):
                canonical(bad)

    def test_file_digest_and_hex32(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "sample.txt")
            with open(path, "wb") as f:
                f.write(b"abc")
            self.assertEqual(file_digest(path), "ba7816bf8f01cfea414140de5dae2223"
                                                "b00361a396177a9cb410ff61f20015ad")
        self.assertEqual(hex32("AB" * 32), ROOT)
        self.assertEqual(hex32(bytes.fromhex(ROOT)), ROOT)
        with self.assertRaises(ValueError):
            hex32("ab" * 31)


class PacketTest(unittest.TestCase):

    def test_known_root(self):
        self.assertEqual(Packet(FIELDS, SALTS).root(),
                         "4ff4f36b84f2677450bf26715c6cd19d4d31a89e2f55be7f198b05aa17084d86")

    def test_fresh_salts_change_the_root(self):
        self.assertNotEqual(Packet(FIELDS).root(), Packet(FIELDS).root())

    def test_every_field_can_be_disclosed(self):
        for count in range(1, 12):
            packet = Packet({f"field{i}": i for i in range(count)})
            for name in packet.to_private_dict()["fields"]:
                self.assertTrue(verify_disclosure(packet.root(), packet.disclose([name])))
        shown = verify_disclosure(packet.root(), packet.disclose(["field3", "field7"]))
        self.assertEqual(shown.details["fields"], {"field3": 3, "field7": 7})

    def test_tampering_is_refused(self):
        packet = Packet(FIELDS, SALTS)
        good = packet.disclose(["rate"])
        changes = {
            "value": lambda d: d["fields"][0].__setitem__("value", "2850.00"),
            "name": lambda d: d["fields"][0].__setitem__("name", "vin"),
            "salt": lambda d: d["fields"][0].__setitem__("salt", "33" * 16),
            "path hash": lambda d: d["fields"][0]["path"][0].__setitem__("hash", "cd" * 32),
            "path side": lambda d: d["fields"][0]["path"][0].__setitem__("side", "right"),
            "path dropped": lambda d: d["fields"][0]["path"].pop(),
            "field twice": lambda d: d["fields"].append(d["fields"][0]),
            "no fields": lambda d: d["fields"].clear(),
            "no salt": lambda d: d["fields"][0].pop("salt"),
        }
        for label, change in changes.items():
            bad = copy.deepcopy(good)
            change(bad)
            self.assertFalse(verify_disclosure(packet.root(), bad), label)
        self.assertFalse(verify_disclosure("cd" * 32, good))
        self.assertTrue(verify_disclosure(packet.root(), good))

    def test_private_copy_round_trip(self):
        packet = Packet(FIELDS)
        saved = packet.to_private_dict()
        self.assertEqual(Packet.from_private_dict(saved).root(), packet.root())
        saved["fields"]["rate"] = "2850.00"
        with self.assertRaises(ValueError):
            Packet.from_private_dict(saved)

    def test_fields_can_be_read_but_not_changed(self):
        packet = Packet(FIELDS, SALTS)
        self.assertEqual(packet.fields, FIELDS)
        packet.fields["rate"] = "2850.00"
        self.assertEqual(packet.fields, FIELDS)
        with self.assertRaises(AttributeError):
            packet.fields = {}

    def test_a_disclosure_is_a_copy(self):
        packet = Packet({"stops": ["Example Dock A", "Example Dock B"]})
        root = packet.root()
        packet.disclose(["stops"])["fields"][0]["value"].append("Example Dock C")
        self.assertEqual(packet.root(), root)


def memo_tx(data, memo_type="xrpl-logistics/v1/pickup", memo_format="application/json"):
    """A transaction JSON with one memo, written by hand."""
    return {"Memos": [{"Memo": {"MemoType": memo_type.encode().hex().upper(),
                                "MemoFormat": memo_format.encode().hex().upper(),
                                "MemoData": data.hex().upper()}}]}


class MemoTest(unittest.TestCase):

    def test_round_trip(self):
        wallet = Wallet.create()
        memo = stamp.build_memo(ROOT.upper(), "pickup", "job-1", bundle="cd" * 32)
        tx = AccountSet(account=wallet.address, memos=[memo]).to_xrpl()
        self.assertEqual(stamp.parse_memo(tx), {"bundle": "cd" * 32, "kind": "pickup",
                                                "ref": "job-1", "root": ROOT})
        self.assertEqual(bytes.fromhex(memo.memo_data),
                         b'{"bundle":"' + b"cd" * 32 + b'","kind":"pickup","ref":"job-1",'
                         b'"root":"' + b"ab" * 32 + b'"}')

    def test_bad_inputs_are_refused(self):
        for kind, ref in (("Pickup", None), ("", None), ("-x", None), ("a" * 33, None),
                          ("ok\n", None), ("ok", ""), ("ok", "a b"), ("ok", "x" * 65)):
            with self.assertRaises(ValueError):
                stamp.build_memo(ROOT, kind, ref)
        with self.assertRaises(ValueError):
            stamp.build_memo("ab" * 31, "ok")

    def test_malformed_memos_are_refused(self):
        root = b'"' + b"ab" * 32 + b'"'
        good = b'{"kind":"pickup","root":' + root + b"}"
        self.assertEqual(stamp.parse_memo(memo_tx(good)), {"kind": "pickup", "root": ROOT})
        bad = {
            "key twice": b'{"kind":"pickup","root":' + root + b',"root":' + root + b"}",
            "spaces": b'{"kind": "pickup", "root": ' + root + b"}",
            "key order": b'{"root":' + root + b',"kind":"pickup"}',
            "upper root": good.replace(b"ab", b"AB"),
            "no root": b'{"kind":"pickup"}',
            "extra key": b'{"kind":"pickup","note":"x","root":' + root + b"}",
            "null ref": b'{"kind":"pickup","ref":null,"root":' + root + b"}",
            "other kind": good.replace(b"pickup", b"delivery"),
            "array": b"[1,2]",
            "not json": b"hello",
            "not utf-8": b"\xff\xfe",
        }
        for label, data in bad.items():
            with self.assertRaises(ValueError, msg=label):
                stamp.parse_memo(memo_tx(data))
        with self.assertRaises(ValueError):
            stamp.parse_memo(memo_tx(good, memo_format="text/plain"))
        with self.assertRaises(ValueError):
            stamp.parse_memo({"Memos": memo_tx(good)["Memos"] * 2})
        with self.assertRaises(ValueError):
            stamp.parse_memo({})


class DetachedTest(unittest.TestCase):

    def signed(self, algorithm):
        """Two wallets, and a delivery both of them have signed."""
        a, b = Wallet.create(algorithm=algorithm), Wallet.create(algorithm=algorithm)
        parties, expires = [a.address, b.address], net.ripple_now() + 600
        return a, b, [handoff.sign_detached(wallet, ROOT, "delivery", parties, expires, "job-1")
                      for wallet in (a, b)]

    def test_message_starts_with_the_tag(self):
        _, _, (sig, _) = self.signed(CryptoAlgorithm.ED25519)
        message = handoff.detached_message(sig["body"])
        self.assertTrue(message.startswith(b"XRPL-LOGISTICS-HANDOFF-v2\x00{"))
        self.assertEqual(message[len(handoff.DETACHED_PREFIX):], canonical(sig["body"]))

    def test_good_signatures_and_bundle(self):
        for algorithm in (CryptoAlgorithm.ED25519, CryptoAlgorithm.SECP256K1):
            a, b, sigs = self.signed(algorithm)
            for sig in sigs:
                verdict = handoff.verify_detached(sig)
                self.assertTrue(verdict, verdict.reason)
                self.assertFalse(verdict.details["expiry_checked"])
            bundle = handoff.check_detached_bundle(sigs)
            self.assertTrue(bundle, bundle.reason)
            self.assertEqual(bundle.details["parties"], sorted([a.address, b.address]))
            self.assertEqual(bundle.details["bundle"], handoff.bundle_digest(sigs[::-1]))

    def test_every_flipped_bit_is_refused_ed25519(self):
        _, _, (sig, _) = self.signed(CryptoAlgorithm.ED25519)
        raw = bytes.fromhex(sig["signature"])
        for position in range(len(raw) * 8):
            bad = bytearray(raw)
            bad[position // 8] ^= 1 << (position % 8)
            self.assertFalse(handoff.verify_detached(dict(sig, signature=bad.hex().upper())))

    def test_loose_encodings_are_refused_secp256k1(self):
        # xrpl-py alone accepts a flipped bit in these length bytes.
        _, _, (sig, _) = self.signed(CryptoAlgorithm.SECP256K1)
        raw = bytes.fromhex(sig["signature"])
        s_length_at = 5 + raw[3]
        for index in (0, 1, 2, 3, s_length_at - 1, s_length_at, len(raw) - 1):
            for bit in range(8):
                bad = bytearray(raw)
                bad[index] ^= 1 << bit
                self.assertFalse(handoff.verify_detached(dict(sig, signature=bad.hex().upper())))
        for junk in ("", "00", sig["signature"][:-2], sig["signature"] + "00",
                     sig["signature"].lower(), None):
            self.assertFalse(handoff.verify_detached(dict(sig, signature=junk)))

    def test_second_form_of_a_signature_is_refused(self):
        # Ed25519: adding the group order to S gives a second form the library accepts.
        _, _, (sig, _) = self.signed(CryptoAlgorithm.ED25519)
        raw = bytes.fromhex(sig["signature"])
        s = int.from_bytes(raw[32:], "little") + handoff.ED25519_ORDER
        twin = raw[:32] + s.to_bytes(32, "little")
        self.assertFalse(handoff.verify_detached(dict(sig, signature=twin.hex().upper())))

    def test_changed_bodies_are_refused(self):
        a, b, (sig, other) = self.signed(CryptoAlgorithm.ED25519)
        stranger = Wallet.create()
        changes = {
            "root": lambda s: s["body"].__setitem__("root", "cd" * 32),
            "kind": lambda s: s["body"].__setitem__("kind", "pickup"),
            "ref": lambda s: s["body"].__setitem__("ref", None),
            "expires": lambda s: s["body"].__setitem__("expires", s["body"]["expires"] + 1),
            "parties": lambda s: s["body"].__setitem__(
                "parties", sorted([a.address, stranger.address])),
            "signer": lambda s: s.__setitem__("signer", b.address),
            "public key": lambda s: s.__setitem__("public_key", stranger.public_key),
            "extra key": lambda s: s.__setitem__("note", "x"),
            "bool expires": lambda s: s["body"].__setitem__("expires", True),
        }
        for label, change in changes.items():
            bad = copy.deepcopy(sig)
            change(bad)
            self.assertFalse(handoff.verify_detached(bad), label)

    def test_a_foreign_key_needs_the_ledger(self):
        a, b, _ = self.signed(CryptoAlgorithm.ED25519)
        posing = Wallet(b.public_key, b.private_key, master_address=a.address)
        sig = handoff.sign_detached(posing, ROOT, "delivery", [a.address], net.ripple_now() + 600)
        verdict = handoff.verify_detached(sig)
        self.assertFalse(verdict)
        self.assertIn("regular key", verdict.reason)

    def test_incomplete_bundles_are_refused(self):
        a, b, (sig_a, sig_b) = self.signed(CryptoAlgorithm.ED25519)
        body = sig_b["body"]
        other_root = handoff.sign_detached(b, "cd" * 32, "delivery", body["parties"],
                                           body["expires"], "job-1")
        later = handoff.sign_detached(b, ROOT, "delivery", body["parties"],
                                      body["expires"] + 5, "job-1")
        for label, bundle in (("one missing", [sig_a]), ("one twice", [sig_a, sig_a]),
                              ("two roots", [sig_a, other_root]), ("two expiries", [sig_a, later]),
                              ("empty", []), ("junk", [sig_a, {"signer": "x"}])):
            self.assertFalse(handoff.check_detached_bundle(bundle), label)

    def test_bad_requests_to_sign_are_refused(self):
        a, b, _ = self.signed(CryptoAlgorithm.ED25519)
        good = dict(root=ROOT, kind="delivery", parties=[a.address, b.address],
                    expires=net.ripple_now() + 600, ref="job-1")
        for change in (dict(parties=[b.address]), dict(kind="Bad Kind"), dict(expires=0),
                       dict(expires=1.5), dict(parties=["nope", a.address]),
                       dict(ref="has space"), dict(root="xyz")):
            with self.assertRaises(ValueError):
                handoff.sign_detached(a, **dict(good, **change))


    def test_kind_and_ref_are_bound(self):
        _, _, (sig, _) = self.signed(CryptoAlgorithm.ED25519)
        self.assertTrue(handoff.verify_detached(sig, expected_kind="delivery",
                                                expected_ref="job-1"))
        self.assertFalse(handoff.verify_detached(sig, expected_kind="pickup"))
        self.assertFalse(handoff.verify_detached(sig, expected_kind="delivery",
                                                 expected_ref="job-2"))

    def test_stamps_are_bound_to_kind_ref_and_accounts(self):
        a, b, sigs = self.signed(CryptoAlgorithm.ED25519)
        parties, ledger = [a.address, b.address], {}
        for tx_hash, ref in (("AB" * 32, "job-1"), ("CD" * 32, None)):
            memo = stamp.build_memo(ROOT, "delivery", ref, handoff.bundle_digest(sigs))
            tx = AccountSet(account=a.address, memos=[memo], fee="10").to_xrpl()
            ledger[tx_hash] = {"hash": tx_hash, "tx_json": dict(tx, date=1), "validated": True,
                               "meta": {"TransactionResult": "tesSUCCESS"}, "ledger_index": 9}

        def asked(client, request, not_yet):
            return {"account_data": {}, "validated": True}

        with mock.patch.object(stamp, "fetch_tx", lambda client, tx_hash: ledger[tx_hash]), \
                mock.patch.object(handoff, "ask_patiently", asked), \
                mock.patch.object(handoff, "network_of", lambda client: "testnet"), \
                mock.patch.object(handoff, "ledger_time", lambda client, index: 1):
            def bundle(accounts, **expected):
                return handoff.verify_detached_bundle("client", "AB" * 32, sigs, ROOT, accounts,
                                                      **expected)

            def one(tx_hash, **expected):
                return stamp.verify_stamp("client", tx_hash, ROOT, **expected)

            good = bundle(parties, expected_kind="delivery", expected_ref="job-1")
            self.assertTrue(good, good.reason)
            self.assertTrue(bundle(parties))
            self.assertIn("no expected accounts", bundle([]).reason)
            self.assertIn("kind", bundle(parties, expected_kind="pickup").reason)
            self.assertIn("ref", bundle(parties, expected_ref="job-2").reason)
            self.assertTrue(bundle(parties, exact_accounts=True))
            self.assertTrue(bundle(parties[:1]))
            self.assertIn("also signed by", bundle(parties[:1], exact_accounts=True).reason)
            both = {"allow_bundle": True}
            self.assertTrue(one("AB" * 32, expected_kind="delivery", expected_ref="job-1", **both))
            self.assertTrue(one("CD" * 32, **both))
            self.assertIn("kind", one("AB" * 32, expected_kind="pickup", **both).reason)
            self.assertIn("ref", one("AB" * 32, expected_ref="job-2", **both).reason)
            self.assertIn("ref", one("CD" * 32, expected_ref="job-1", **both).reason)  # it has none
            # The account that sent the stamp only relayed the set, party to it or not.
            for account in (None, a.address):
                self.assertIn("only relayed", one("AB" * 32, expected_account=account).reason)


class OwnStampTest(unittest.TestCase):
    """verify_stamp(expected_account=X) must mean "X itself said this"."""

    def verify(self, *, fields=None, bundle=None, memos=(), **options):
        account = "rrrrrrrrrrrrrrrrrrrrrhoLvTp"
        memo = stamp.build_memo(ROOT, "pickup", "job-1", bundle)
        tx = AccountSet(account=account, memos=[memo], fee="10", sequence=5).to_xrpl()
        tx.update({"date": 1, "ctid": "C0", "ledger_index": 9, "TxnSignature": "AB"},
                  **(fields or {}))
        tx["Memos"] = tx["Memos"] + list(memos)
        result = {"hash": "AB" * 32, "tx_json": tx, "validated": True, "ledger_index": 9,
                  "meta": {"TransactionResult": "tesSUCCESS"}}
        with mock.patch.object(stamp, "fetch_tx", lambda client, tx_hash: result):
            return stamp.verify_stamp(None, "AB" * 32, ROOT, account, expected_kind="pickup",
                                      expected_ref="job-1", **options)

    def refused(self, words, **case):
        verdict = self.verify(**case)
        self.assertFalse(verdict, case)
        self.assertIn(words, verdict.reason)

    def test_a_plain_stamp_passes(self):
        other = {"Memo": {"MemoData": "AB"}}            # somebody else's memo format
        for fields in ({}, {"Flags": 0}, {"Flags": 0x80000000}, {"Flags": 0x40000000},
                       {"Sequence": 0, "TicketSequence": 7}, {"LastLedgerSequence": 99},
                       {"SigningPubKey": "", "Signers": []}):
            verdict = self.verify(fields=fields, memos=[other])
            self.assertTrue(verdict, verdict.reason)

    def test_another_type_of_transaction_is_refused(self):
        for kind in ("Payment", "NFTokenMint", "EscrowCreate", "Batch"):
            self.refused(f"a {kind} is not a stamp", fields={"TransactionType": kind})
            self.assertTrue(self.verify(fields={"TransactionType": kind}, any_type=True))

    def test_a_changed_setting_is_refused(self):
        for fields in ({"Domain": "AB"}, {"SetFlag": 5}, {"ClearFlag": 5}, {"TickSize": 5},
                       {"NFTokenMinter": "r"}, {"MessageKey": ""}, {"SomethingNew": 1}):
            self.refused("not a plain stamp: it also carries " + next(iter(fields)), fields=fields)
            self.assertTrue(self.verify(fields=fields, any_type=True))
        self.refused("flags change a setting", fields={"Flags": 0x00010000})

    def test_a_relayed_bundle_is_refused(self):
        self.refused("only relayed", bundle="cd" * 32)
        self.refused("only relayed", bundle="cd" * 32, any_type=True)
        self.assertTrue(self.verify(bundle="cd" * 32, allow_bundle=True))
        self.refused("not a stamp", bundle="cd" * 32, allow_bundle=True,
                     fields={"TransactionType": "Payment"})

    def test_a_delegate_and_a_second_memo_are_always_refused(self):
        ours = stamp.build_memo("cd" * 32, "pickup")
        second = AccountSet(account="rrrrrrrrrrrrrrrrrrrrrhoLvTp", memos=[ours]).to_xrpl()["Memos"]
        for options in ({}, {"any_type": True, "allow_bundle": True}):
            self.refused("delegate", fields={"Delegate": "r"}, **options)
            self.refused("found 2", memos=second, **options)


class BatchCheckTest(unittest.TestCase):

    def batch(self, extra=(), last=99):
        """A co-sign Batch for two accounts, filled in by hand instead of by the ledger."""
        a, b = Wallet.create(), Wallet.create()
        memo = stamp.build_memo(ROOT, "pickup", "job-1")
        inner = [AccountSet(account=a.address, memos=[memo], sequence=11, fee="0",
                            signing_pub_key="", last_ledger_sequence=last),
                 AccountSet(account=b.address, memos=[memo], sequence=20, fee="0",
                            signing_pub_key="", last_ledger_sequence=last)]
        inner += [make(a, b) for make in extra]
        return a, b, Batch(account=a.address, flags=BatchFlag.TF_ALL_OR_NOTHING, sequence=10,
                           fee="50", raw_transactions=inner)

    def test_plain_cosign_passes(self):
        a, b, batch = self.batch()
        verdict = handoff.check_cosign_batch(batch, ROOT, "pickup", "job-1")
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["accounts"], [a.address, b.address])

    def test_anything_else_is_refused(self):
        _, _, batch = self.batch()
        self.assertFalse(handoff.check_cosign_batch(batch, "cd" * 32, "pickup", "job-1"))
        self.assertFalse(handoff.check_cosign_batch(batch, ROOT, "delivery", "job-1"))
        self.assertFalse(handoff.check_cosign_batch(batch, ROOT, "pickup"))
        extras = {
            "payment": lambda a, b: Payment(account=b.address, destination=a.address,
                                            amount="5000000", sequence=21, fee="0",
                                            signing_pub_key=""),
            "setting": lambda a, b: AccountSet(account=b.address, domain="6578616d706c65",
                                               sequence=21, fee="0", signing_pub_key=""),
            "second stamp": lambda a, b: AccountSet(
                account=b.address, memos=[stamp.build_memo(ROOT, "pickup", "job-1")],
                sequence=21, fee="0", signing_pub_key=""),
        }
        for label, extra in extras.items():
            _, _, batch = self.batch([extra])
            self.assertFalse(handoff.check_cosign_batch(batch, ROOT, "pickup", "job-1"), label)

    def changed(self, batch, inner=None, **outer):
        """The same Batch with some fields set, on each inner transaction or on the Batch itself."""
        d = dict(batch.to_dict(), **outer)
        for entry in d["raw_transactions"]:
            entry["raw_transaction"].update(inner or {})
        return Batch.from_dict(d)

    def test_nothing_extra_on_the_batch_itself(self):
        a, b, batch = self.batch()
        note = [{"memo": {"memo_data": "AB"}}]
        for field, value in (("memos", note), ("source_tag", 7),
                             ("account_txn_id", "AB" * 32)):
            bad = self.changed(batch, **{field: value})
            self.assertFalse(handoff.check_cosign_batch(bad, ROOT, "pickup", "job-1"), field)
            with self.assertRaisesRegex(ValueError, "not signing"):
                handoff.submit_cosign_batch(None, net.sign_batch_v1_1(b, bad), a)
        full = net.sign_batch_v1_1(b, self.changed(batch, last_ledger_sequence=99))
        verdict = handoff.check_cosign_batch(full, ROOT, "pickup", "job-1")
        self.assertTrue(verdict, verdict.reason)

    def test_an_approval_covers_the_inner_expiry_only(self):
        a, b, batch = self.batch(last=None)
        self.assertIn("never expire", handoff.check_cosign_batch(
            batch, ROOT, "pickup", "job-1").reason)
        self.assertIsNone(handoff.check_cosign_batch(
            batch, ROOT, "pickup", "job-1", allow_no_expiry=True).details["last_ledger"])
        with mock.patch.object(handoff, "send_batch", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):       # no risk to the one who sends it
                handoff.submit_cosign_batch(None, net.sign_batch_v1_1(b, batch), a)
        ends = self.changed(batch, {"last_ledger_sequence": 99}, last_ledger_sequence=99)
        verdict = handoff.check_cosign_batch(ends, ROOT, "pickup", "job-1")
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["last_ledger"], 99)

        def approval(of):
            return net.sign_batch_v1_1(b, of).batch_signers[0].txn_signature

        self.assertEqual(approval(ends), approval(self.changed(ends, last_ledger_sequence=5000)))
        self.assertNotEqual(approval(ends), approval(
            self.changed(ends, {"last_ledger_sequence": 5000})))

    def test_the_expiry_is_held_against_the_ledger(self):
        _, _, batch = self.batch()                  # it ends at ledger 99
        half = batch.to_dict()
        del half["raw_transactions"][1]["raw_transaction"]["last_ledger_sequence"]

        def check(latest, batch=batch, late=0, **options):
            ledger = {"ledger_index": latest, "validated": True,
                      "ledger": {"close_time": net.ripple_now() - late}}
            with mock.patch.object(net, "ask_patiently", lambda *_: ledger):
                return handoff.check_cosign_batch(batch, ROOT, "pickup", "job-1", client="client",
                                                  **options)

        for good in (check(98), check(59), check(10, max_window=89)):
            self.assertTrue(good, good.reason)
        for bad, words in ((check(99), "expired at ledger 99"), (check(150), "expired"),
                           (check(58), "41 from now, and 40"), (check(98, late=90), "clock"),
                           (check(98, Batch.from_dict(half)), "inner transaction 2"),
                           (check(80, max_window=5), "19 from now")):
            self.assertFalse(bad)
            self.assertIn(words, bad.reason)
        with mock.patch.object(net, "ask_patiently", side_effect=LookupError("noNetwork")):
            self.assertIn("could not say", net.expiry_problem("client", batch, 40))
        self.assertIsNone(net.expiry_problem(None, batch, 40))
        for window in (0, None, 1.5):
            with self.assertRaises(ValueError):
                net.expiry_problem(None, batch, window)

    def test_build_puts_the_expiry_everywhere(self):
        accounts = [Wallet.create().address for _ in range(3)]

        def autofill(batch, client, signers_count):
            self.assertTrue(all(tx.last_ledger_sequence is None for tx in batch.raw_transactions))
            return self.changed(batch, {"sequence": 5, "fee": "0", "signing_pub_key": ""},
                                sequence=4, fee="70")

        with mock.patch.object(net, "autofill", autofill), \
                mock.patch.object(net, "network_of"), \
                mock.patch.object(net, "ask_patiently", lambda *_: {"ledger_index": 100}):
            for options, last in (({}, 100 + handoff.COSIGN_WINDOW), ({"window": 300}, 400)):
                batch = handoff.build_cosign_batch(None, accounts, ROOT, "pickup", **options)
                self.assertEqual(batch.last_ledger_sequence, last)
                verdict = handoff.check_cosign_batch(
                    Batch.from_xrpl(batch.to_xrpl()), ROOT, "pickup")
                self.assertTrue(verdict, verdict.reason)
                self.assertEqual(verdict.details["last_ledger"], last)
            for bad in (0, -1, 1.5, True):
                with self.assertRaises(ValueError):
                    handoff.build_cosign_batch(None, accounts, ROOT, "pickup", window=bad)

    def test_a_high_fee_is_not_signed(self):
        a, b, batch = self.batch()
        high = net.sign_batch_v1_1(b, self.changed(batch, fee=str(handoff.MAX_FEE_DROPS + 1)))
        with mock.patch.object(handoff, "send_batch", side_effect=InterruptedError) as sent:
            with self.assertRaisesRegex(ValueError, "fee"):
                handoff.submit_cosign_batch(None, high, a)
            with self.assertRaisesRegex(ValueError, "fee"):
                handoff.submit_cosign_batch(None, net.sign_batch_v1_1(b, batch), a, max_fee=49)
            sent.assert_not_called()
            for fine, options in ((batch, {}), (batch, {"max_fee": 50}),
                                  (high, {"max_fee": 200000})):
                with self.assertRaises(InterruptedError):       # it got as far as sending
                    handoff.submit_cosign_batch(None, fine, a, **options)

    def test_batch_signer_is_added_in_order(self):
        a, b, batch = self.batch()
        signed = net.sign_batch_v1_1(b, batch)
        self.assertEqual([s.account for s in signed.batch_signers], [b.address])
        self.assertEqual(signed.raw_transactions, batch.raw_transactions)


    def test_a_changed_batch_is_not_submitted(self):
        # The first party signs last, so an approver could hand back something else.
        a, b, batch = self.batch([lambda a, b: Payment(
            account=a.address, destination=b.address, amount="5000000", sequence=12, fee="0",
            signing_pub_key="")])
        with self.assertRaisesRegex(ValueError, "not signing"):
            handoff.submit_cosign_batch(None, net.sign_batch_v1_1(b, batch), a)


class BatchReadTest(unittest.TestCase):
    """The Batch readers, against a pretend ledger that applied whatever it was given."""

    def verify(self, change=None, inner_change=None, outer_change=None, accounts=None, read=False,
               bundle=None, **expected):
        a, b = Wallet.create(), Wallet.create()
        memo = stamp.build_memo(ROOT, "pickup", "job-1", bundle)
        raws = [AccountSet(account=wallet.address, memos=[memo],
                           sequence=11).to_xrpl() for wallet in (a, b)]
        for raw in raws:
            raw.update(Fee="0", SigningPubKey="", Flags=handoff.TF_INNER_BATCH_TXN)
        if change:
            change(raws)
        ledger = {}

        def put(tx_hash, tx, **meta):
            ledger[tx_hash] = {"hash": tx_hash, "tx_json": dict(tx, date=851425200),
                               "meta": dict(meta, TransactionResult="tesSUCCESS"),
                               "ledger_index": 9, "validated": True}
            return ledger[tx_hash]

        outer = put("AB" * 32, {"TransactionType": "Batch", "Account": a.address, "Fee": "50",
                                "Flags": int(BatchFlag.TF_ALL_OR_NOTHING),
                                "RawTransactions": [{"RawTransaction": raw} for raw in raws]})
        for raw in raws:
            inner = put(net.tx_id(raw), raw, ParentBatchID="AB" * 32)
        if inner_change:
            inner_change(inner)
        if outer_change:
            outer_change(outer)

        def fetch(client, tx_hash):
            if tx_hash not in ledger:
                raise LookupError("txnNotFound")
            return ledger[tx_hash]

        with mock.patch.object(net, "fetch_tx", fetch), \
                mock.patch.object(handoff, "fetch_tx", fetch):
            if read:
                return net.read_batch(None, "AB" * 32, with_outer=read == "both")
            if accounts == "first only":
                accounts = [a.address]
            return handoff.verify_cosign_batch(None, "AB" * 32, ROOT, [a.address, b.address]
                                               if accounts is None else accounts, **expected)

    def test_plain_cosign_passes(self):
        verdict = self.verify()
        self.assertTrue(verdict, verdict.reason)

    def test_kind_ref_and_accounts_are_bound(self):
        self.assertTrue(self.verify(expected_kind="pickup", expected_ref="job-1"))
        for expected, word in ((dict(expected_kind="tender"), "kind"),
                               (dict(expected_kind="pickup", expected_ref="job-2"), "ref"),
                               (dict(accounts=[]), "no expected accounts")):
            verdict = self.verify(**expected)
            self.assertFalse(verdict)
            self.assertIn(word, verdict.reason)

    def test_exact_accounts(self):
        self.assertTrue(self.verify(exact_accounts=True))
        self.assertTrue(self.verify(accounts="first only"))
        verdict = self.verify(accounts="first only", exact_accounts=True)
        self.assertFalse(verdict)
        self.assertIn("also signed by", verdict.reason)

    def test_a_relayed_bundle_is_not_a_cosign(self):
        self.assertIn("only relayed", self.verify(bundle="cd" * 32).reason)

    def test_outer_problem_is_the_one_in_net(self):
        self.assertIs(handoff.outer_problem, net.outer_problem)

    def test_an_inner_expiry_is_fine(self):
        verdict = self.verify(lambda raws: [raw.update(LastLedgerSequence=99) for raw in raws])
        self.assertTrue(verdict, verdict.reason)
        self.assertFalse(self.verify(lambda raws: raws[1].update(LastLedgerSequence=None)))

    def test_nothing_extra_on_the_batch_itself(self):
        note = {"Memo": {"MemoData": "AB"}}
        for extra in ({"Memos": [note]}, {"SourceTag": 7}, {"TicketSequence": 5}, {"Signers": []},
                      {"SomethingNew": 1}):
            verdict = self.verify(outer_change=lambda tx: tx["tx_json"].update(extra))
            self.assertFalse(verdict, extra)
            self.assertIn("the Batch itself", verdict.reason)
        self.assertTrue(self.verify(outer_change=lambda tx: tx["tx_json"].update(
            SigningPubKey="AB", TxnSignature="AB", BatchSigners=[], LastLedgerSequence=99,
            Sequence=10, ledger_index=9)))

    def test_read_batch(self):
        def pay(raws):
            raws[1].update(TransactionType="Payment", Amount="1", Destination=raws[0]["Account"])

        inner = self.verify(pay, read=True)
        self.assertEqual([tx["tx_json"]["TransactionType"] for tx in inner],
                         ["AccountSet", "Payment"])
        outer, both = self.verify(pay, read="both")
        self.assertEqual((outer["hash"], len(both)), ("AB" * 32, 2))
        for change in (lambda tx: tx.update(validated=False),
                       lambda tx: tx["tx_json"].update(Flags=0x00080000),
                       lambda tx: tx["tx_json"].update(TransactionType="Payment"),
                       lambda tx: tx["tx_json"].update(Delegate="x"),
                       lambda tx: tx["tx_json"].update(Memos=[]),
                       lambda tx: tx["tx_json"].update(SourceTag=7),
                       lambda tx: tx["meta"].update(TransactionResult="tecINTERNAL")):
            with self.assertRaises(ValueError):
                self.verify(outer_change=change, read=True)
        for change in (lambda tx: tx.update(ledger_index=8),
                       lambda tx: tx["meta"].update(ParentBatchID="CD" * 32),
                       lambda tx: tx["meta"].update(TransactionResult="tecNO_PERMISSION")):
            with self.assertRaises(LookupError):
                self.verify(inner_change=change, read=True)

    def test_only_plain_stamps_count(self):
        a_stranger = Wallet.create().address
        other_memo = {"Memo": {"MemoData": "AB"}}
        changes = {
            "payment": lambda raws: raws[1].update(TransactionType="Payment", Amount="1",
                                                   Destination=a_stranger),
            "setting": lambda raws: raws[1].update(Domain="6578616D706C65"),
            "delegate": lambda raws: raws[1].update(Delegate=a_stranger),
            "ticket": lambda raws: raws[1].update(Sequence=0, TicketSequence=5),
            "second memo": lambda raws: raws[1].update(Memos=raws[1]["Memos"] + [other_memo]),
            "no memo": lambda raws: raws[1].pop("Memos"),
            "other kind": lambda raws: raws[1].update(
                Memos=AccountSet(account=a_stranger, memos=[
                    stamp.build_memo(ROOT, "delivery")]).to_xrpl()["Memos"]),
            "account twice": lambda raws: raws.append(dict(raws[1], Sequence=12)),
            "account missing": lambda raws: raws[1].update(Account=a_stranger),
        }
        for label, change in changes.items():
            self.assertFalse(self.verify(change), label)

    def test_only_what_this_batch_applied_counts(self):
        for change in (lambda tx: tx.update(validated=False),
                       lambda tx: tx.update(ledger_index=8),
                       lambda tx: tx["meta"].update(ParentBatchID="CD" * 32),
                       lambda tx: tx["meta"].pop("ParentBatchID"),
                       lambda tx: tx["meta"].update(TransactionResult="tecNO_PERMISSION")):
            self.assertFalse(self.verify(inner_change=change))
        for change in (lambda tx: tx.update(validated=False),
                       lambda tx: tx["tx_json"].update(Flags=0x00080000),
                       lambda tx: tx["tx_json"].update(TransactionType="Payment"),
                       lambda tx: tx["tx_json"].update(Delegate="x"),
                       lambda tx: tx["meta"].update(TransactionResult="tecINTERNAL")):
            self.assertFalse(self.verify(outer_change=change))


class SendTest(unittest.TestCase):
    """send() and expect_refusal(), against a pretend server."""

    def setUp(self):
        self.wallet = Wallet.create()
        self.tx = net.sign(AccountSet(account=self.wallet.address, sequence=5, fee="10",
                                      last_ledger_sequence=103), self.wallet)
        self.now, self.lands_as, self.lands_in = 100, None, 102
        for name, stand_in in (("network_of", lambda client: "testnet"),
                               ("autofill_and_sign", lambda tx, client, wallet: self.tx),
                               ("ask_patiently", self.latest), ("fetch_tx", self.lookup),
                               ("DROP_PAUSES", (0, 0))):
            patch = mock.patch.object(net, name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)

    def latest(self, client, request, not_yet):
        self.now += 1
        return {"ledger_index": self.now, "validated": True}

    def lookup(self, client, tx_hash):
        if self.lands_as is None or self.now < self.lands_in:
            raise LookupError("txnNotFound")
        return {"hash": tx_hash, "validated": True, "ledger_index": self.lands_in,
                "tx_json": self.tx.to_xrpl(), "meta": {"TransactionResult": self.lands_as}}

    def call(self, action, *answers, wallet=None):
        """Run send() or expect_refusal() with these first answers from the server."""
        answers = [SimpleNamespace(result={"engine_result": answer, "engine_result_message": "why"})
                   if isinstance(answer, str) else answer for answer in answers]
        with mock.patch.object(net, "submit", side_effect=answers) as self.submitted:
            return action(None, self.tx, wallet)

    def test_success_and_failure(self):
        self.lands_as = "tesSUCCESS"
        for first in ("tesSUCCESS", "terQUEUED", "tecPATH_DRY"):    # the first answer is not final
            self.assertEqual(self.call(net.send, first)["hash"], self.tx.get_hash())
        self.lands_as = "tecPATH_DRY"
        with self.assertRaisesRegex(RuntimeError, r"failed: tecPATH_DRY \([0-9A-F]{64}\)"):
            self.call(net.send, "tesSUCCESS")

    def test_turned_away_fails_at_once(self):
        for code in ("tefBAD_AUTH", "temMALFORMED", "telINSUF_FEE_P"):
            with self.assertRaisesRegex(RuntimeError, code):
                self.call(net.send, code)
        with self.assertRaisesRegex(RuntimeError, "tefPAST_SEQ"):
            self.call(net.send, "tefPAST_SEQ", wallet=self.wallet)
        self.assertEqual(self.now, 100)             # nobody waited for a ledger

    def test_a_second_submission_is_not_a_failure(self):
        self.lands_as = "tesSUCCESS"
        dropped = type("ConnectError", (Exception,), {"__module__": "httpx"})
        self.assertTrue(self.call(net.send, "tefPAST_SEQ"))     # signed earlier, maybe sent too
        self.now = 100
        self.assertTrue(self.call(net.send, dropped(), "tefPAST_SEQ", wallet=self.wallet))
        self.assertEqual(self.submitted.call_count, 2)

    def test_the_last_ledger_counts_and_then_it_is_over(self):
        self.lands_as, self.lands_in = "tesSUCCESS", 103
        self.assertTrue(self.call(net.send, "tesSUCCESS"))
        self.now, self.lands_as = 100, None
        with self.assertRaisesRegex(RuntimeError, "not confirmed.*expired"):
            self.call(net.send, "tesSUCCESS")

    def test_only_signed_transactions_that_end(self):
        for bad in (AccountSet(account=self.wallet.address), net.sign(AccountSet(
                account=self.wallet.address, sequence=5, fee="10"), self.wallet)):
            self.tx = bad
            for action in (net.send, net.expect_refusal):
                with self.assertRaises(RuntimeError):
                    self.call(action, "tesSUCCESS")
                self.submitted.assert_not_called()

    def test_expected_refusals(self):
        run = net.Run()
        with mock.patch("builtins.print"):
            for code in ("tefBAD_AUTH", "temMALFORMED", "telINSUF_FEE_P"):
                refusal = self.call(net.expect_refusal, code)
                self.assertEqual((refusal.code, refusal.message, refusal.result),
                                 (code, "why", None))
                run.refused(code, refusal, code)
            self.assertEqual((self.now, run.steps), (100, []))
            self.lands_as = "tecNO_PERMISSION"
            refusal = self.call(net.expect_refusal, "tecNO_PERMISSION")
            run.refused("not allowed", refusal, "tecNO_PERMISSION")
        self.assertEqual([step["hash"] for step in run.steps], [self.tx.get_hash()])
        self.assertEqual({check["outcome"] for check in run.checks}, {"refused"})
        self.assertEqual(len(run.checks), 4)
        with self.assertRaises(SystemExit):
            run.refused("another code", refusal, "tecPATH_DRY")

    def test_an_accepted_or_lost_one_is_not_a_refusal(self):
        self.lands_as = "tesSUCCESS"
        with self.assertRaisesRegex(RuntimeError, "accepted"):
            self.call(net.expect_refusal, "tesSUCCESS")
        self.now, self.lands_as = 100, None
        with self.assertRaisesRegex(RuntimeError, "not confirmed"):
            self.call(net.expect_refusal, "tecPATH_DRY")


    def test_a_ter_code_is_final_once_it_expired(self):
        ranges = []

        def history(client, account, first, last):
            ranges.append((first, last))
            return [{"hash": "CD" * 32}]

        with mock.patch.object(net, "account_history", history), \
                mock.patch.object(net, "LOOKUP_PAUSE", 0):
            refusal = self.call(net.expect_refusal, "terPRE_SEQ")
            self.assertEqual((refusal.code, refusal.result), ("terPRE_SEQ", None))
            self.assertGreaterEqual(self.now, 103)          # it waited for the last ledger
            self.assertEqual(ranges, [(81, 103)])
            self.now, self.lands_as = 100, "tecNO_PERMISSION"
            self.assertEqual(self.call(net.expect_refusal, "terQUEUED").code, "tecNO_PERMISSION")
            self.now, self.lands_as = 100, "tesSUCCESS"
            with self.assertRaisesRegex(RuntimeError, "accepted"):
                self.call(net.expect_refusal, "terQUEUED")
            self.now, self.lands_as = 100, None
            for lost in (LookupError("noNetwork"),
                         type("ConnectError", (Exception,), {"__module__": "httpx"})()):
                with mock.patch.object(net, "account_history", side_effect=lost):
                    with self.assertRaisesRegex(RuntimeError, "could not be reached.*terPRE_SEQ"):
                        self.call(net.expect_refusal, "terPRE_SEQ")
            here = [{"hash": self.tx.get_hash()}]           # it is there after all
            with mock.patch.object(net, "account_history", return_value=here):
                with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                    self.call(net.expect_refusal, "terPRE_SEQ")


class HistoryTest(unittest.TestCase):

    def read(self, *pages, first=10, last=20, **options):
        asked = []

        def answer(client, request, not_yet):
            self.assertIsInstance(request, AccountTx)
            asked.append(request)
            page = pages[len(asked) - 1]
            if isinstance(page, Exception):
                raise page
            return dict({"validated": True, "ledger_index_min": max(first, 5),
                         "ledger_index_max": last}, **page)

        with mock.patch.object(net, "ask_patiently", answer):
            found = net.account_history(None, Wallet.create().address, first, last, **options)
        return [entry["hash"] for entry in found], asked

    def test_all_pages_in_order(self):
        one, two = ({"hash": name, "validated": True} for name in ("one", "two"))
        found, asked = self.read({"transactions": [one], "marker": {"ledger": 12, "seq": 3}},
                                 {"transactions": [two]})
        self.assertEqual(found, ["one", "two"])
        self.assertEqual([request.marker for request in asked],
                         [None, {"ledger": 12, "seq": 3}])
        self.assertEqual((asked[0].ledger_index_min, asked[0].ledger_index_max, asked[0].forward),
                         (10, 20, True))
        self.assertEqual(self.read({"transactions": [one]}, first=-1)[0], ["one"])

    def test_newest_first_and_stop(self):
        three, two, one = ({"hash": name, "validated": True} for name in ("three", "two", "one"))
        pages = ({"transactions": [three, two], "marker": {"ledger": 12, "seq": 3}},
                 {"transactions": [one]})
        for wanted, found, asked in (("three", ["three"], 1), ("two", ["three", "two"], 1),
                                     ("one", ["three", "two", "one"], 2),
                                     ("none", ["three", "two", "one"], 2)):
            got = self.read(*pages, newest_first=True, stop=lambda entry: entry["hash"] == wanted)
            self.assertEqual((got[0], len(got[1])), (found, asked))
            self.assertFalse(got[1][0].forward)

    def test_a_server_that_is_behind(self):
        for kind in (LookupError, ValueError):
            with self.assertRaises(kind):
                net.account_history(None, "r", 21, 20)
        with self.assertRaises(ValueError) as wrong:
            net.account_history(None, "r", 0, 20)
        self.assertNotIsInstance(wrong.exception, LookupError)

    def test_full_history(self):
        me = "rrrrrrrrrrrrrrrrrrrrrhoLvTp"
        born = {"hash": "born", "tx_json": {"Account": "funder", "Sequence": 3}, "meta": {
            "AffectedNodes": [{"ModifiedNode": {}}, {"CreatedNode": {
                "LedgerEntryType": "AccountRoot", "NewFields": {"Account": me, "Sequence": 50}}}]}}
        sent = [{"hash": str(n), "tx_json": {"Account": me, "Sequence": n},
                 "meta": {"AffectedNodes": []}} for n in (50, 51, 52)]
        paid = {"hash": "paid", "tx_json": {"Account": "x", "Sequence": 9},
                "meta": {"AffectedNodes": []}}
        ticket = dict(sent[1], tx_json={"Account": me, "Sequence": 0, "TicketSequence": 51})

        def read(history, following=53, validated=True):
            state = {"validated": validated, "account_data": {"Sequence": following}}
            with mock.patch.object(net, "account_history", return_value=history), \
                    mock.patch.object(net, "ask_patiently", return_value=state):
                return [entry["hash"] for entry in net.full_history(None, me, 20)]

        self.assertEqual(read([born, sent[0], paid, sent[1], sent[2]]), ["50", "51", "52"])
        self.assertEqual(read([born], 50), [])
        for history, following in (([born, sent[0], sent[2]], 53), ([born] + sent, 54), (sent, 53),
                                   ([], 53), ([born, sent[0], ticket, sent[2]], 53),
                                   ([paid, born] + sent, 53)):
            with self.assertRaises(LookupError):
                read(history, following)
        with self.assertRaisesRegex(LookupError, "not validated"):
            read([born] + sent, validated=False)
        with self.assertRaises(ValueError):
            net.full_history(None, me, "validated")

    def test_missing_ledgers_are_an_error(self):
        for page in (LookupError("lgrIdxMalformed"), {"transactions": [], "ledger_index_min": 11},
                     {"transactions": [], "ledger_index_max": 19}):
            with self.assertRaisesRegex(LookupError, "does not hold all of ledgers 10 to 20"):
                self.read(page)
        with self.assertRaisesRegex(LookupError, "actNotFound"):
            self.read(LookupError("actNotFound"))

    def test_only_validated_answers(self):
        for page in ({"transactions": [], "validated": False},
                     {"transactions": [{"hash": "one", "validated": False}]}):
            with self.assertRaisesRegex(LookupError, "not validated"):
                self.read(page)

    def test_the_range_must_be_named(self):
        for first, last in ((None, 20), (10, None), (0, 20), (-2, 20), (21, 20), (10, -1),
                            ("10", 20), (True, 20)):
            with self.assertRaises(ValueError):
                net.account_history(None, "r", first, last)


class CredentialTest(unittest.TestCase):

    def test_credential_ids_are_signed_under_the_ledgers_name(self):
        wallet, other = Wallet.create(), Wallet.create().address
        ends = dict(account=wallet.address, credential_ids=["AB" * 32], sequence=5, fee="10",
                    last_ledger_sequence=99)
        with mock.patch.object(net, "network_of"), \
                mock.patch.object(net, "autofill", lambda tx, client: tx):
            for tx in (Payment(destination=other, amount="1", **ends),
                       EscrowFinish(owner=other, offer_sequence=1, **ends),
                       PaymentChannelClaim(channel="CD" * 32, **ends),
                       AccountDelete(destination=other, **ends)):
                signed = net.sign_with_credentials(None, tx, wallet)
                self.assertTrue(signed.is_signed())
                self.assertEqual(decode(signed.blob())["CredentialIDs"], ["AB" * 32])
                self.assertEqual(signed.get_hash(), net.tx_id(signed.to_xrpl()))


class GuardTest(unittest.TestCase):

    def test_a_stuck_server_is_noticed(self):
        ledger = {"validated": True, "ledger_index": 7, "ledger": {}}
        with mock.patch.object(net, "ask_patiently", return_value=ledger):
            for off, good in ((0, True), (50, True), (-50, True), (90, False), (-90, False)):
                ledger["ledger"]["close_time"] = closed = net.ripple_now() - off
                if good:
                    self.assertEqual(net.validated_ledger(None), (7, closed))
                else:
                    with self.assertRaisesRegex(LookupError, "seconds apart"):
                        net.validated_ledger(None)
            self.assertEqual(net.validated_ledger(None, max_age=120)[0], 7)
            ledger["validated"] = False
            with self.assertRaises(LookupError):
                net.validated_ledger(None, max_age=120)

    def test_a_malformed_hash_is_refused_not_raised(self):
        for bad in ("", None, "zz", "AB" * 31):
            self.assertFalse(stamp.verify_stamp(None, bad, ROOT))
            self.assertFalse(handoff.verify_cosign_batch(None, bad, ROOT, ["r"]))

    def test_only_test_networks(self):
        for name in ("mainnet", "xahau", "https://example.invalid", ""):
            with self.assertRaises(SystemExit):
                net.connect(name)

    def test_results_refuse_secrets(self):
        wallet = Wallet.create()
        for bad in ({"wallet": wallet}, {"note": wallet.seed}, {"seed": "x"},
                    {"deep": [{"Private_Key": "x"}]}, {"note": wallet.private_key},
                    {"note": "the seed is " + wallet.seed}, {wallet.seed: 1},
                    {"master_seed": "x"}, ["00" + "AB" * 32]):
            with self.assertRaises(ValueError):
                net._refuse_secrets(bad)
        net._refuse_secrets({"public_key": wallet.public_key})
        net._refuse_secrets({"address": wallet.address, "hash": "AB" * 32, "fee_drops": 10})

    def test_a_dropped_connection_is_tried_again(self):
        dropped = type("ConnectError", (Exception,), {"__module__": "httpx"})
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise dropped()
            return "answer"

        def broken():
            calls.append(1)
            raise KeyError("a bug, not the network")

        pauses, net.DROP_PAUSES = net.DROP_PAUSES, (0, 0, 0)
        try:
            self.assertEqual(net.retry_connection(flaky), "answer")
            self.assertEqual(len(calls), 3)
            calls.clear()
            with self.assertRaises(KeyError):
                net.retry_connection(broken)
            self.assertEqual(len(calls), 1)
        finally:
            net.DROP_PAUSES = pauses

    def test_times(self):
        self.assertEqual(net.iso_time(851425200), "2026-12-24T11:00:00Z")
        self.assertEqual(net.explorer_url("AB", "devnet"),
                         "https://devnet.xrpl.org/transactions/AB")


if __name__ == "__main__":
    unittest.main()
