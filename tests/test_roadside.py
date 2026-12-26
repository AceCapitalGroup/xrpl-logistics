"""
Offline tests for roadside.py, qr.py and the page in app/. No network: a
small pretend ledger answers instead.

    python -m unittest discover -s tests

The real ledger's side is proven by examples/12_roadside.py, which runs on
testnet.
"""
import base64
import copy
import hashlib
import http.client
import importlib.util
import json
import os
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

TOP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TOP)

import httpx  # noqa: E402
from xrpl.models.transactions import AccountSet, Batch  # noqa: E402
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import net, qr  # noqa: E402
from xrpl_logistics.record import Packet, Verdict, canonical, verify_disclosure  # noqa: E402
from xrpl_logistics.roadside import (  # noqa: E402
    MAX_PAYLOAD, PREFIX, ROADSIDE_FIELDS, check_payload, decode_payload, encode_payload,
)
from xrpl_logistics.stamp import build_memo  # noqa: E402

_spec = importlib.util.spec_from_file_location("roadside_app", os.path.join(TOP, "app",
                                                                            "roadside.py"))
app = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(app)

SHIPPER, DRIVER, STRANGER = (Wallet.create() for _ in range(3))
KNOWN = {SHIPPER.address: "Example Shipper dock", DRIVER.address: "Example Carrier driver"}
KIND, REF, HASH = "bol-pickup", "job-0a1b2c3d4e5f", "AB" * 32
BILL = Packet({
    "bill_number": "BOL-TEST-0001", "bill_type": "straight", "carrier": "Example Carrier LLC",
    "commodity": "Sample goods", "consignee": "Example Receiver Co", "document_sha256": "ab" * 32,
    "freight_terms": "prepaid", "pieces": 22, "seal_number": "SEAL-TEST-0001",
    "shipper": "Example Shipper Inc", "usdot": "0000000", "vin": "TESTVIN0000000000",
    "weight_lb": 38500})
SHOWN = BILL.disclose(ROADSIDE_FIELDS)
CLIENT = SimpleNamespace(url=net.NETWORKS["testnet"]["url"])
NASTY = '<script>alert("x")</script>&\'"'


def raw_payload(body):
    """A payload with any body at all, for the ones encode_payload() would not make."""
    data = body if isinstance(body, bytes) else canonical(body)
    return PREFIX + base64.urlsafe_b64encode(data).decode().rstrip("=")


def body_of(text):
    data = text[len(PREFIX):]
    return json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))


class PayloadTest(unittest.TestCase):

    def test_round_trip(self):
        text = encode_payload("testnet", HASH.lower(), KIND, REF, SHOWN)
        self.assertEqual(set(body_of(text)), {"n", "t", "k", "r", "d"})
        claim = decode_payload(text)
        self.assertEqual([claim[name] for name in ("network", "tx_hash", "kind", "ref")],
                         ["testnet", HASH, KIND, REF])
        checked = verify_disclosure(BILL.root(), claim["disclosure"])
        self.assertTrue(checked)
        self.assertEqual(checked.details["fields"], {
            "usdot": "0000000", "vin": "TESTVIN0000000000", "seal_number": "SEAL-TEST-0001"})
        self.assertEqual(encode_payload(**claim), text)
        bare = decode_payload(encode_payload("devnet", HASH, KIND, REF))
        self.assertEqual((bare["network"], bare["disclosure"]), ("devnet", None))

    def test_any_choice_of_fields_survives(self):
        for count in range(1, 9):
            packet = Packet({f"f{i}": {"n": i, "list": [None, True, "\u20ac"]}
                             for i in range(count)})
            for chosen in range(1, 2 ** count):
                names = [f"f{i}" for i in range(count) if chosen >> i & 1]
                claim = decode_payload(encode_payload("testnet", HASH, KIND, REF,
                                                      packet.disclose(names[::-1])))
                checked = verify_disclosure(packet.root(), claim["disclosure"])
                self.assertEqual(sorted(checked.details["fields"]), names)

    def test_only_one_spelling_is_read(self):
        text = encode_payload("testnet", HASH, KIND, REF, SHOWN)
        body = body_of(text)
        spaced = json.dumps(body).encode()
        twice = canonical(body)[:-1] + b',"t":"' + b"A" * 43 + b'"}'
        # The last character of 32 bytes in base64url has two bits that carry nothing.
        loose = body["t"][:-1] + chr(ord(body["t"][-1]) + 1)
        for bad in (raw_payload(spaced), raw_payload(twice), text + "=", text + "A", " " + text,
                    text + "\n", text.lower(), text[4:], "xl1:" + text[4:], "XL2:" + text[4:],
                    raw_payload(dict(body, t=loose)), raw_payload(dict(body, extra=1))):
            with self.assertRaises(ValueError, msg=bad[-30:]):
                decode_payload(bad)

    def test_malformed_payloads(self):
        good = body_of(encode_payload("testnet", HASH, KIND, REF, SHOWN))
        leaf = ["vin", "X", "A" * 22]
        bodies = [dict(good, **{key: value}) for key, value in (
            ("n", 0), ("n", 3), ("n", True), ("n", "1"), ("n", None), ("n", [1]), ("n", 1025),
            ("t", ""), ("t", "AA"), ("t", None), ("t", HASH), ("t", 5),
            ("k", ""), ("k", "Bad Kind"), ("k", NASTY), ("k", None), ("k", ["a"]),
            ("r", None), ("r", ""), ("r", "two words"), ("r", NASTY), ("r", "a" * 65),
            ("d", None), ("d", []), ("d", {}), ("d", "A" * 43), ("d", ["A" * 43, "A" * 43]),
            ("d", [leaf]), ("d", [leaf, leaf]), ("d", [leaf, "short"]), ("d", ["", "X", "A" * 22]),
            ("d", [1, "X", "A" * 22]), ("d", ["vin", "X", "A" * 21]), ("d", ["vin", "X", 5]),
            ("d", [leaf, 5]))]
        bodies += [{key: value for key, value in good.items() if key != name} for name in "ntkr"]
        floats = canonical(dict(good, d=["vin", "FLOAT", "A" * 22])).replace(b'"FLOAT"', b"1.5")
        bodies += [[], "text", 5, b"\xff\xfe", b"", b"{", b"NaN", floats]
        for body in bodies:
            with self.assertRaises(ValueError, msg=str(body)[:80]):
                decode_payload(raw_payload(body))
        for bad in (None, 5, b"XL1:AAAA", "", "XL1:", "XL1:\u20ac", "XL1:../../etc/passwd"):
            with self.assertRaises(ValueError):
                decode_payload(bad)

    def test_nested_too_deeply(self):
        with self.assertRaisesRegex(ValueError, "nested too deeply"):
            decode_payload(raw_payload(b'{"d":' + b"[" * 1700))

    def test_size_limit(self):
        with self.assertRaisesRegex(ValueError, "show fewer fields"):
            encode_payload("testnet", HASH, KIND, REF,
                           Packet({"note": "x" * 2000}).disclose(["note"]))
        with self.assertRaisesRegex(ValueError, "longer than"):
            decode_payload(PREFIX + "A" * MAX_PAYLOAD)
        self.assertEqual(MAX_PAYLOAD, qr.max_bytes(40))

    def test_encoder_refuses_bad_input(self):
        crossed = {"fields": SHOWN["fields"][:1] + Packet({"a": 1, "vin": 2}).disclose(
            "vin")["fields"]}
        doubled = {"fields": SHOWN["fields"][:1] * 2}
        odd = copy.deepcopy(SHOWN)
        odd["fields"][0]["path"][0]["side"] = "up"
        for disclosure in (crossed, doubled, odd, {"fields": []}):
            with self.assertRaises(ValueError):
                encode_payload("testnet", HASH, KIND, REF, disclosure)
        for network, tx_hash, kind, ref in (
                ("mainnet", HASH, KIND, REF), ("testnet", "AB", KIND, REF),
                ("testnet", HASH, "No Good", REF), ("testnet", HASH, KIND, None)):
            with self.assertRaises(ValueError):
                encode_payload(network, tx_hash, kind, ref)


class PretendLedger:
    """Just enough of a server to answer tx."""

    def __init__(self):
        self.txs, self.now = {}, 100

    def add(self, tx, **meta):
        tx = dict({"Fee": "10", "Sequence": len(self.txs) + 1, "SigningPubKey": ""}, **tx)
        result = {"hash": net.tx_id(tx), "validated": True, "ledger_index": self.now,
                  "tx_json": dict(tx, date=self.now * 10),
                  "meta": dict({"TransactionResult": "tesSUCCESS"}, **meta)}
        self.txs[result["hash"]] = result
        return result["hash"]

    def stamp(self, wallet, root):
        self.now += 1
        return self.add(AccountSet(account=wallet.address,
                                   memos=[build_memo(root, KIND, REF)]).to_xrpl())

    def cosign(self, wallets, root, kind=KIND, ref=REF, applied=True):
        """An all-or-nothing Batch of one stamp each."""
        self.now += 1
        batch = Batch(account=wallets[0].address, flags=BatchFlag.TF_ALL_OR_NOTHING,
                      raw_transactions=[AccountSet(
                          account=w.address, memos=[build_memo(root, kind, ref)], fee="0",
                          signing_pub_key="", sequence=len(self.txs) + 5) for w in wallets])
        outer = self.add(batch.to_xrpl())
        for inner in batch.raw_transactions if applied else ():
            self.add(inner.to_xrpl(), ParentBatchID=outer)
        return outer

    def answer(self, client, request, not_yet):
        if request.transaction.upper() not in self.txs:
            raise LookupError("txnNotFound")
        return self.txs[request.transaction.upper()]


class LedgerCase(unittest.TestCase):

    def setUp(self):
        self.ledger = PretendLedger()
        patch = mock.patch.object(net, "ask_patiently", self.ledger.answer)
        self.asked = patch.start()
        self.addCleanup(patch.stop)
        self.pickup = self.ledger.cosign([SHIPPER, DRIVER], BILL.root())

    def code(self, tx_hash=None, kind=KIND, ref=REF, shown=SHOWN, network="testnet"):
        return encode_payload(network, tx_hash or self.pickup, kind, ref, shown)

    def check(self, text, known=KNOWN, kinds=(KIND,), **more):
        return check_payload(CLIENT, text, known, kinds, **more)

    def refuse(self, text, why, **more):
        verdict = self.check(text, **more)
        self.assertFalse(verdict, verdict.reason)
        self.assertIn(why, verdict.reason)
        return verdict


class CheckTest(LedgerCase):

    def test_a_good_code(self):
        verdict = self.check(self.code(), expected_ref=REF)
        self.assertTrue(verdict, verdict.reason)
        facts = verdict.details
        self.assertEqual(facts["fields"], {
            "usdot": "0000000", "vin": "TESTVIN0000000000", "seal_number": "SEAL-TEST-0001"})
        self.assertEqual({s["address"]: s["name"] for s in facts["signers"]}, KNOWN)
        self.assertEqual((facts["close_time"], facts["close_time_iso"]),
                         (1010, "2000-01-01T00:16:50Z"))
        self.assertEqual((facts["tx_hash"], facts["kind"], facts["ref"]), (self.pickup, KIND, REF))

    def test_every_changed_character_is_refused(self):
        text = self.code()
        for at in range(len(text)):
            changed = text[:at] + ("A" if text[at] != "A" else "B") + text[at + 1:]
            self.assertFalse(self.check(changed), at)

    def test_changed_fields(self):
        for name, value in (("seal_number", "SEAL-TEST-0777"), ("vin", "TESTVIN0000000001")):
            changed = copy.deepcopy(SHOWN)
            next(f for f in changed["fields"] if f["name"] == name)["value"] = value
            # The paths no longer meet in one tree, so the honest encoder will not write it.
            with self.assertRaises(ValueError):
                self.code(shown=changed)
            forged = Packet(dict(BILL.fields, **{name: value}), BILL.to_private_dict()["salts"])
            self.refuse(self.code(shown=forged.disclose(ROADSIDE_FIELDS)),
                        "does not match the root")

    def test_missing_fields(self):
        self.refuse(self.code(shown=BILL.disclose(["usdot", "vin"])), "not show seal_number")
        self.refuse(self.code(shown=None), "not show usdot, vin, seal_number")
        bare = self.check(self.code(shown=None), needs=[])
        self.assertTrue(bare, bare.reason)
        self.assertEqual(bare.details["fields"], {})
        self.assertIn("no fields", bare.reason)

    def test_more_fields_than_needed(self):
        verdict = self.check(self.code(shown=BILL.disclose([*ROADSIDE_FIELDS, "pieces"])))
        self.assertEqual(verdict.details["fields"]["pieces"], 22)

    def test_signers_who_are_not_on_the_list(self):
        root = BILL.root()
        self.refuse(self.code(self.ledger.cosign([STRANGER, DRIVER], root)), STRANGER.address)
        self.refuse(self.code(self.ledger.cosign([SHIPPER, DRIVER, STRANGER], root)),
                    STRANGER.address)
        self.refuse(self.code(), SHIPPER.address, known={DRIVER.address: "driver"})

    def test_one_signature_is_not_enough(self):
        self.refuse(self.code(self.ledger.stamp(DRIVER, BILL.root())), "a single AccountSet")
        # The hash of one party's own stamp inside a good co-sign is not the co-sign.
        inner = [h for h in self.ledger.txs if h != self.pickup]
        self.refuse(self.code(inner[0]), "a single AccountSet")

    def test_a_batch_that_recorded_nothing(self):
        hollow = self.ledger.cosign([SHIPPER, DRIVER], BILL.root(), applied=False)
        self.refuse(self.code(hollow), "recorded nothing")

    def test_a_batch_that_is_not_a_plain_cosign(self):
        payment = {"TransactionType": "Payment", "Destination": STRANGER.address, "Amount": "5"}
        for change, why in (({"Delegate": STRANGER.address}, "sent by a delegate"),
                            (payment, "not a plain stamp")):
            tx = copy.deepcopy(self.ledger.txs[self.pickup]["tx_json"])
            del tx["date"]
            stamps = [entry["RawTransaction"] for entry in tx["RawTransactions"]]
            stamps[1].update(change)
            outer = self.ledger.add(tx)
            for stamp in stamps:
                self.ledger.add(stamp, ParentBatchID=outer)
            self.refuse(self.code(outer), why)

    def test_wrong_labels(self):
        self.refuse(self.code(kind="bol-delivery"), "'bol-delivery', not 'bol-pickup'")
        self.refuse(self.code(kind="bol-delivery"), "the kind is 'bol-pickup'",
                    kinds=["bol-delivery"])
        self.refuse(self.code(ref="job-other"), "the ref is")
        self.refuse(self.code(), "not 'job-other'", expected_ref="job-other")
        self.refuse(self.code(network="devnet"), "is for devnet")
        self.refuse(self.code("CD" * 32), "no such transaction")

    def test_a_failed_or_unvalidated_batch(self):
        self.ledger.txs[self.pickup]["validated"] = False
        self.refuse(self.code(), "not in a validated ledger")
        self.ledger.txs[self.pickup].update(validated=True, meta={"TransactionResult": "tecX"})
        self.refuse(self.code(), "failed on the ledger")

    def test_no_answer_is_never_a_pass(self):
        for error in (httpx.ConnectError("down"), httpx.ReadTimeout("slow"),
                      LookupError("tooBusy")):
            with mock.patch.object(net, "ask_patiently", side_effect=error):
                verdict = self.refuse(self.code(), "nothing was checked")
            self.assertEqual(verdict.details, {"no_answer": True})

    def test_a_server_fault_half_way_is_not_evidence(self):
        for good_reads in (1, 2, 3):        # the Batch again, then each stamp inside it
            answers = [self.ledger.txs[h] for h in [self.pickup, *self.ledger.txs]][:good_reads]
            with mock.patch.object(net, "ask_patiently",
                                   side_effect=[*answers, LookupError("tooBusy")]):
                verdict = self.refuse(self.code(), "nothing was checked")
            self.assertEqual(verdict.details, {"no_answer": True})

    def test_bad_codes_never_reach_the_ledger(self):
        with mock.patch.object(net, "ask_patiently", side_effect=AssertionError):
            for text in ("", "hello", self.code()[:-1], self.code(kind="other"),
                         self.code(network="devnet"), self.code(shown=None)):
                self.assertFalse(self.check(text))

    def test_the_checkers_own_mistakes_raise(self):
        for known, kinds in (({}, [KIND]), (KNOWN, []), (KNOWN, KIND), (KNOWN, ["Bad Kind"]),
                             ({"rNotAnAddress": "x"}, [KIND]), ({DRIVER.address: ""}, [KIND])):
            with self.assertRaises(ValueError):
                self.check(self.code(), known=known, kinds=kinds)
        with self.assertRaises(ValueError):
            self.check(self.code(), needs="vin")


class PageTest(LedgerCase):

    def get(self, target):
        return app.respond(target, self.check)

    def test_verified(self):
        status, body = self.get("/check?p=" + self.code())
        self.assertEqual(status, 200)
        for part in ("SIGNATURES MATCH", "TESTVIN0000000000", "SEAL-TEST-0001",
                     "Example Shipper dock",
                     DRIVER.address, "2000-01-01T00:16:50Z", "compare these with the truck"):
            self.assertIn(part, body)
        self.assertNotIn("REFUSED", body)
        self.assertNotIn("Example Receiver Co", body)
        # The colon as a browser's form writes it, and a line end from a paste.
        self.assertIn("SIGNATURES MATCH", self.get("/check?p=" + self.code().replace(":", "%3A")
                                           + "%0D%0A")[1])

    def test_refused(self):
        for target in ("/check?p=" + self.code()[:-1], "/check?p=hello",
                       "/check?p=" + self.code(kind="bol-delivery")):
            status, body = self.get(target)
            self.assertEqual(status, 200)
            self.assertIn("REFUSED", body)
            self.assertNotIn("SIGNATURES MATCH", body)
            self.assertNotIn("TESTVIN", body)

    def test_bad_addresses(self):
        good = self.code()
        for status, target in (
                (400, "/check"), (400, "/check?"), (400, "/check?q=" + good), (400, "/check?p"),
                (400, f"/check?p={good}&p={good}"), (400, f"/check?p={good}&q=1"),
                (404, "/../results/12_roadside.json"), (404, "//example.test/check?p=" + good),
                (404, "/roadside.html"), (404, "/check/?p=" + good), (404, "/?p=" + good),
                (414, "/check?p=" + "A" * 5000)):
            got, body = self.get(target)
            self.assertEqual(got, status, target)
            self.assertIn("REFUSED", body)
            self.assertNotIn("SIGNATURES MATCH", body)

    def test_everything_shown_is_escaped(self):
        for made_up in ({"no_answer": True}, {}):
            body = app.result_page(Verdict(False, NASTY, made_up))
            self.assertNotIn("<script", body)
            self.assertIn("&lt;script&gt;", body)
        names = {SHIPPER.address: NASTY, DRIVER.address: "driver"}
        packet = Packet(dict(BILL.fields, vin=NASTY, usdot={"<b>": ["<i>"]},
                             seal_number="SEAL\u202e1000", **{"<u>$result": "$title"}))
        code = self.code(self.ledger.cosign([SHIPPER, DRIVER], packet.root()),
                         shown=packet.disclose([*ROADSIDE_FIELDS, "<u>$result"]))
        status, body = app.respond("/check?p=" + code, lambda text: self.check(text, known=names))
        self.assertIn("SIGNATURES MATCH", body)
        for bad in ("<script", "<b>", "<i>", "<u>", "\u202e"):
            self.assertNotIn(bad, body)
        self.assertIn("&lt;u&gt;$result", body)         # shown as it is, not filled in
        self.assertIn("\\u202e", body)
        self.assertIn("REFUSED", self.get("/check?p=%3Cscript%3Ealert(1)%3C/script%3E")[1])
        self.assertNotIn("alert(1)", self.get("/check?p=%3Cscript%3Ealert(1)%3C/script%3E")[1])

    def test_a_fault_or_no_answer_is_not_a_verdict(self):
        def broken(text):
            raise KeyError("oops")
        status, body = app.respond("/check?p=" + self.code(), broken)
        self.assertEqual(status, 500)
        for text in (body, app.result_page(Verdict(False, "no answer", {"no_answer": True}))):
            self.assertIn("NOT CHECKED", text)
            self.assertNotIn("SIGNATURES MATCH", text)
            self.assertNotIn("oops", text)

    def test_template_loads_nothing(self):
        text = app.page("x").lower()
        for bad in ("<script", "src=", "href=", "http:", "https:", "url(", "@import"):
            self.assertNotIn(bad, text)

    def test_age(self):
        self.assertEqual([app.age(s) for s in (-5, 59, 60, 7200, 86400 * 3)],
                         ["less than a minute ago", "less than a minute ago", "1 minute ago",
                          "2 hours ago", "3 days ago"])
        self.assertIn("not known", app.age(-86400))     # a wrong clock must not say "just now"

    def test_the_server(self):
        server = app.make_server(self.check)
        host, port = server.server_address
        self.assertEqual(host, "127.0.0.1")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def ask(target, method="GET", **headers):
            link = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            self.addCleanup(link.close)
            link.request(method, target, headers=headers)
            answer = link.getresponse()
            return answer, answer.read().decode()

        with mock.patch("sys.stderr") as noise:         # where http.server writes its log
            answer, body = ask("/check?p=" + self.code())
            self.assertEqual(answer.status, 200)
            self.assertIn("SIGNATURES MATCH", body)
            self.assertIn("default-src 'none'", answer.headers["Content-Security-Policy"])
            self.assertEqual(answer.headers["Cache-Control"], "no-store")
            self.assertEqual(ask("/")[0].status, 200)
            answer, body = ask("/check?p=" + self.code(), Host="example.test")
            self.assertEqual(answer.status, 403)
            self.assertNotIn("SIGNATURES MATCH", body)
            self.assertEqual(ask("/check", method="POST")[0].status, 501)
        noise.write.assert_not_called()

    def test_command_line_accounts(self):
        self.assertEqual(app.known_account("rTest=Example dock = 4"), ("rTest", "Example dock = 4"))
        for bad in ("rTest", "=name", "rTest="):
            with self.assertRaises(app.argparse.ArgumentTypeError):
                app.known_account(bad)


class QrTest(unittest.TestCase):
    """
    The numbers in the first four tests are published in the QR code tutorial
    at thonky.com/qr-code-tutorial. The symbols in the fifth were made by
    another encoder, the one in macOS (CIQRCodeGenerator).
    """

    def test_published_correction_codewords(self):
        # "HELLO WORLD" at 1-M.
        self.assertEqual(qr.correction_codewords(
            [32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17], 10),
            [196, 35, 39, 119, 235, 215, 231, 226, 93, 23])

    def test_published_byte_mode_message(self):
        # A 53-byte message at 5-Q: 62 data codewords, four uneven blocks of 18 correction ones.
        text = b"There\\'s a frood who really knows where his towel is."
        words = qr.data_codewords(text, 5, 62)
        self.assertEqual(words[:15], [67, 85, 70, 134, 87, 38, 85, 194, 119, 50, 6, 18, 6, 103, 38])
        self.assertEqual(words[-9:], [50, 224, 236, 17, 236, 17, 236, 17, 236])
        self.assertEqual(qr.add_correction(words, 4, 18), [
            67, 246, 182, 70, 85, 246, 230, 247, 70, 66, 247, 118, 134, 7, 119, 86, 87, 118, 50,
            194, 38, 134, 7, 6, 85, 242, 118, 151, 194, 7, 134, 50, 119, 38, 87, 224, 50, 86, 38,
            236, 6, 22, 82, 17, 18, 198, 6, 236, 6, 199, 134, 17, 103, 146, 151, 236, 38, 6, 50,
            17, 7, 236, 213, 87, 148, 140, 199, 204, 116, 100, 11, 96, 177, 250, 45, 60, 212, 247,
            115, 202, 76, 108, 247, 182, 133, 131, 241, 124, 75, 37, 223, 157, 242, 104, 229, 200,
            238, 253, 248, 134, 76, 113, 154, 27, 195, 111, 117, 129, 230, 235, 154, 209, 189, 197,
            111, 17, 10, 83, 86, 163, 108, 6, 161, 163, 240, 205, 111, 120, 192, 89, 39, 133, 141,
            74])

    def test_published_format_and_version_information(self):
        self.assertEqual([format(qr.format_bits(mask), "015b") for mask in range(8)], [
            "101010000010010", "101000100100101", "101111001111100", "101101101001011",
            "100010111111001", "100000011001110", "100111110010111", "100101010100000"])
        for version, bits in ((7, "000111110010010100"), (15, "001111100100101000"),
                              (18, "010010101000010111"), (26, "011010111110101011"),
                              (40, "101000110001101001")):
            self.assertEqual(format(qr.version_bits(version), "018b"), bits)

    def test_published_tables(self):
        self.assertEqual([qr.capacity(version) for version in range(1, 41)], [
            16, 28, 44, 64, 86, 108, 124, 154, 182, 216, 254, 290, 334, 365, 415, 453, 507, 563,
            627, 669, 714, 782, 860, 914, 1000, 1062, 1128, 1193, 1267, 1373, 1455, 1541, 1631,
            1725, 1812, 1914, 1992, 2102, 2216, 2334])
        for version, spots in ((1, []), (2, [6, 18]), (7, [6, 22, 38]), (15, [6, 26, 48, 70]),
                               (18, [6, 30, 56, 82]), (28, [6, 26, 50, 74, 98, 122]),
                               (32, [6, 34, 60, 86, 112, 138]),
                               (36, [6, 24, 50, 76, 102, 128, 154]),
                               (39, [6, 26, 54, 82, 110, 138, 166])):
            self.assertEqual(qr.alignment_spots(version), spots)

    def test_whole_symbols_match_another_encoder(self):
        rows = ["".join("01"[module] for module in row) for row in qr.symbol("example load")]
        self.assertEqual(rows, [
            "111111100110101111111", "100000100100101000001", "101110100010101011101",
            "101110100010001011101", "101110100101101011101", "100000101010001000001",
            "111111101010101111111", "000000000110000000000", "100101101111110100000",
            "111001001101010111101", "110011110011011000101", "100111011000101001001",
            "010111100111000110011", "000000001111011101001", "111111100111100110110",
            "100000101001000100010", "101110100011110110000", "101110101010100111111",
            "101110100011110111101", "100000100100010110000", "111111101111101010010"])
        large = qr.symbol("example-load-" * 43)         # version 18
        rows = "\n".join("".join("01"[module] for module in row) for row in large)
        self.assertEqual(hashlib.sha256(rows.encode()).hexdigest(),
                         "e1c8ba922f6f9d5dbbd469c14a7a0fe00e41e2aa8708735f19312ab5d8a8bc0f")

    def test_sizes(self):
        for version in (1, 9, 10, 15, 26, 27, 40):
            most = qr.max_bytes(version)
            self.assertEqual(len(qr.symbol(b"x" * most, mask=0)), 17 + 4 * version)
            if version < 40:
                self.assertEqual(len(qr.symbol(b"x" * (most + 1), mask=0)), 21 + 4 * version)
        with self.assertRaises(ValueError):
            qr.symbol(b"x" * 2332)

    def test_output(self):
        modules = qr.symbol("example load")
        drawn = qr.svg(modules)
        dark = set()
        for bar in drawn.split('d="')[2].split('"')[0].split("M")[1:]:
            x, rest = bar.split(" ")
            y, length = rest.split("v")[0].split("h")
            dark |= {(int(y) - 4, int(x) - 4 + i) for i in range(int(length))}
        self.assertEqual(dark, {(y, x) for y, row in enumerate(modules)
                                for x, module in enumerate(row) if module})
        self.assertIn('viewBox="0 0 29 29"', drawn)
        lines = qr.text(modules).splitlines()
        self.assertEqual((len(lines), {len(line) for line in lines}), (15, {29}))


if __name__ == "__main__":
    unittest.main()
