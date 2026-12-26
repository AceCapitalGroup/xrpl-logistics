"""
Offline tests for bol.py. No network: a small pretend ledger answers instead.

    python -m unittest discover -s tests

The real ledger's side is proven by examples/03_bol.py, which runs on testnet.
"""
import copy
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.core import addresscodec  # noqa: E402
from xrpl.models.requests import AccountNFTs, AccountTx, Tx  # noqa: E402
from xrpl.models.transactions import (  # noqa: E402
    AccountSet, Batch, NFTokenBurn, NFTokenMint, Payment,
)
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import bol, net  # noqa: E402
from xrpl_logistics.record import Packet, verify_disclosure  # noqa: E402
from xrpl_logistics.stamp import build_memo  # noqa: E402

SHIPPER, DRIVER, RECEIVER, CARRIER, BANK = (Wallet.create() for _ in range(5))
REF = "job-test"
INNER = {"fee": "0", "signing_pub_key": ""}      # what every inner transaction has
FIELDS = {
    "bill_type": "straight", "bill_number": "BOL-TEST-0001", "shipper": "Example Shipper Inc",
    "consignee": "Example Receiver Co", "carrier": "Example Carrier LLC", "usdot": "0000000",
    "vin": "TESTVIN0000000000", "pieces": 22, "weight_lb": 38500, "commodity": "Sample goods",
    "seal_number": "SEAL-TEST-0001", "freight_terms": "prepaid", "document_sha256": "AB" * 32}
TRUCK = {name: FIELDS[name] for name in bol.ROADSIDE_FIELDS}
NAMES = {"shipper": SHIPPER.address, "driver": DRIVER.address}


def bill_of(bill_type="straight", **changes):
    return bol.make_bill(dict(FIELDS, bill_type=bill_type, **changes))


def token_id(issuer=CARRIER, flags="0008", fee="0000", serial=1):
    account = addresscodec.decode_classic_address(issuer.address).hex().upper()
    return flags + fee + account + f"{serial:016X}"


class PretendLedger:
    """Just enough of a server to answer tx, account_tx and account_nfts."""

    def __init__(self):
        self.now, self.txs, self.states = 100, {}, {}
        self.first, self.held = 1, {}   # the first ledger it has; token -> holder
        made = {"LedgerEntryType": "AccountRoot", "NewFields": {"Account": CARRIER.address}}
        self.add(Payment(account=BANK.address, destination=CARRIER.address, amount="9").to_xrpl(),
                 [CARRIER.address], {"AffectedNodes": [{"CreatedNode": made}]})

    def add(self, tx, accounts, meta=None, new_ledger=True):
        """Record one validated transaction that touched these accounts."""
        self.now += int(new_ledger)
        index = sum(1 for old in self.txs.values() if old["ledger_index"] == self.now)
        tx = dict({"Fee": "10", "Sequence": len(self.txs) + 1, "SigningPubKey": ""}, **tx)
        result = {"hash": net.tx_id(tx), "validated": True, "ledger_index": self.now,
                  "tx_json": dict(tx, date=self.now * 10), "accounts": accounts,
                  "meta": dict({"TransactionResult": "tesSUCCESS", "TransactionIndex": index,
                                "AffectedNodes": []}, **(meta or {}))}
        self.txs[result["hash"]] = result
        self.states[self.now] = dict(self.held)
        return result["hash"]

    def cosign(self, wallets, root, kind, ref=REF, extra=(), applied=True, end=None, **more):
        """An all-or-nothing Batch of one stamp each, plus anything extra."""
        stamps = [AccountSet(account=w.address, memos=[build_memo(root, kind, ref)],
                             sequence=len(self.txs) + 5, last_ledger_sequence=end, **INNER)
                  for w in wallets]
        batch = Batch(account=wallets[0].address, flags=BatchFlag.TF_ALL_OR_NOTHING,
                      raw_transactions=stamps + list(extra), **more)
        outer = self.add(batch.to_xrpl(), [w.address for w in wallets])
        for inner in batch.raw_transactions if applied else ():
            self.add(inner.to_xrpl(), [inner.account], {"ParentBatchID": outer}, new_ledger=False)
        return outer

    def mint(self, root, issuer=CARRIER, token=None, **changes):
        token = token or token_id(issuer)
        tx = NFTokenMint(account=issuer.address, nftoken_taxon=0, uri=bol.bill_uri(root),
                         memos=[build_memo(root, bol.ISSUE, REF)]).to_xrpl()
        self.held[token] = issuer.address
        return self.add(dict(tx, **changes), [issuer.address], {"nftoken_id": token})

    def pass_on(self, seller, buyer, token=None, new_ledger=True, mode="sell", **meta):
        """An accepted offer: the buyer takes a sell offer, or the seller takes a buy offer."""
        token, offer, sells = token or token_id(), "0F" * 32, mode == "sell"
        self.held[token] = buyer.address
        gone = {"LedgerEntryType": "NFTokenOffer", "LedgerIndex": offer, "FinalFields": {
            "NFTokenID": token, "Owner": (seller if sells else buyer).address}}
        return self.add(
            {"TransactionType": "NFTokenAcceptOffer",
             "Account": (buyer if sells else seller).address,
             "NFTokenSellOffer" if sells else "NFTokenBuyOffer": offer},
            [seller.address, buyer.address],
            dict({"AffectedNodes": [{"DeletedNode": gone}]}, **meta), new_ledger)

    def surrender(self, root, receiver=RECEIVER, token=None, applied=True, end=None, **more):
        """A release Batch. If it applied, the token is gone."""
        token = token or token_id()
        burn = NFTokenBurn(account=receiver.address, nftoken_id=token, sequence=6,
                           last_ledger_sequence=end, **INNER)
        if applied:
            self.held.pop(token, None)
        return self.cosign([DRIVER, receiver], root, bol.DELIVERY, extra=[burn],
                           applied=applied, end=end, **more)

    def answer(self, client, request, not_yet):
        if isinstance(request, Tx):
            if request.transaction.upper() not in self.txs:
                raise LookupError("txnNotFound")
            return self.txs[request.transaction.upper()]
        if isinstance(request, AccountTx):
            first, last = max(request.ledger_index_min, self.first), request.ledger_index_max
            # Two to a page, to see that every page is read.
            found = [tx for tx in self.txs.values() if request.account in tx["accounts"]
                     and first <= tx["ledger_index"] <= last]
            at = request.marker or 0
            page = {"validated": True, "ledger_index_min": first,
                    "ledger_index_max": last, "transactions": found[at:at + 2]}
            return dict(page, marker=at + 2) if at + 2 < len(found) else page
        if isinstance(request, AccountNFTs):
            at = self.now if request.ledger_index == "validated" else request.ledger_index
            held = self.states[at]
            return {"validated": True, "account_nfts": [
                {"NFTokenID": token} for token in held if held[token] == request.account]}
        raise AssertionError("an unexpected question")

    def __enter__(self):
        self.patches = [mock.patch.object(module, "ask_patiently", self.answer)
                        for module in (net, bol)]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *error):
        for patch in self.patches:
            patch.stop()


class RecordTest(unittest.TestCase):

    def test_a_bill_has_exactly_its_fields(self):
        self.assertEqual(len(bill_of().fields), len(FIELDS))
        for bad in ({"bill_type": "bearer"}, {"pieces": 0}, {"pieces": "22"}, {"weight_lb": True},
                    {"usdot": 0}, {"seal_number": ""}, {"document_sha256": "ab"}, {"rate": "1"}):
            with self.assertRaises(ValueError):
                bol.make_bill(dict(FIELDS, **bad))
        with self.assertRaises(ValueError):
            bol.make_bill({key: FIELDS[key] for key in FIELDS if key != "vin"})

    def test_exceptions(self):
        def noted(*args, **options):
            return bol.make_delivery(bill_of(), *args, **options).fields
        clean = noted("SEAL-TEST-0001")
        self.assertTrue(clean["exceptions"]["clean"])
        self.assertEqual((clean["pieces_received"], len(clean["pickup_root"])), (22, 64))
        self.assertEqual(noted("SEAL-TEST-0001", shortage=2)["pieces_received"], 20)
        for args, options in ((["SEAL-TEST-0002"], {}), (["SEAL-TEST-0001"], {"shortage": 1}),
                              (["SEAL-TEST-0001"], {"damage": 1}),
                              (["SEAL-TEST-0001"], {"note": "one corner wet"})):
            self.assertFalse(noted(*args, **options)["exceptions"]["clean"])
        for bad in ({"shortage": -1}, {"damage": 1.5}, {"shortage": 20, "damage": 3}, {"note": 5}):
            with self.assertRaises(ValueError):
                noted("SEAL-TEST-0001", **bad)

    def test_a_bill_may_add_the_optional_fields_and_no_others(self):
        more = {"origin": "Sample City, ST", "destination": "Example Town, ST", "mc": "MC000000",
                "trailer_number": "TRL-0001", "po_number": "PO-TEST-1", "load_number": "L-TEST-1",
                "broker": "Example Broker LLC", "counted_by": "shipper", "rate_root": "CD" * 32}
        bill = bill_of(**more)
        self.assertEqual(len(bill.fields), len(FIELDS) + len(more))
        self.assertEqual(bill.fields["rate_root"], "cd" * 32)
        self.assertEqual(set(more), set(bol.OPTIONAL_FIELDS))
        for bad in ({"counted_by": "receiver"}, {"mc": 123456}, {"origin": ""},
                    {"rate_root": "abc"}, {"rate": "1850.00"}):
            with self.assertRaises(ValueError):
                bill_of(**bad)

    def test_an_unsealed_load(self):
        bill = bill_of(seal_number=bol.NO_SEAL)
        self.assertTrue(bol.make_delivery(bill, bol.NO_SEAL).fields["exceptions"]["clean"])
        other = bol.make_delivery(bill, "SEAL-TEST-0009")
        self.assertFalse(other.fields["exceptions"]["seal_match"])

    def test_overage_and_refused_freight(self):
        def noted(**options):
            return bol.make_delivery(bill_of(), "SEAL-TEST-0001", **options).fields
        self.assertNotIn("overage", noted(shortage=1)["exceptions"])     # the old shape still
        over = noted(overage=2)
        self.assertEqual((over["pieces_received"], over["exceptions"]["clean"]), (24, False))
        self.assertEqual(over["exceptions"]["refused"], 0)
        self.assertEqual(noted(refused=22, note="wet")["pieces_received"], 0)
        self.assertEqual(noted(shortage=2, refused=5, damage=3)["pieces_received"], 15)
        for bad in ({"refused": 23}, {"overage": -1}, {"refused": 20, "damage": 3},
                    {"shortage": 23, "overage": 5}, {"refused": 1.0}):
            with self.assertRaises(ValueError):
                noted(**bad)
        self.assertIn("together", bol._exceptions_problem(
            {"shortage": 0, "damage": 0, "seal_match": True, "note": "", "clean": True,
             "overage": 0}))
        self.assertIn("contradict", bol._exceptions_problem(
            {"shortage": 0, "damage": 0, "seal_match": True, "note": "", "clean": True,
             "overage": 1, "refused": 0}))

    def test_a_proof_shows_three_fields_only(self):
        bill = bill_of()
        delivery = bol.make_delivery(bill, "SEAL-TEST-0001")
        proof = bol.make_proof(bill, "AA" * 32, "BB" * 32, delivery, "CC" * 32)
        shown = {item["name"] for part in ("bill", "delivery") for item in proof[part]["fields"]}
        self.assertEqual(shown, {"bill_type", "pickup_root", "exceptions"})
        self.assertNotIn("Example Shipper", str(proof))

    def test_the_uri_names_the_root(self):
        self.assertEqual(bytes.fromhex(bol.bill_uri("AB" * 32)).decode(),
                         "xrpl-logistics:order-bill:" + "ab" * 32)


class StraightBillTest(unittest.TestCase):

    def setUp(self):
        self.ledger, self.bill = PretendLedger(), bill_of()
        self.root = self.bill.root()
        self.delivery = bol.make_delivery(self.bill, "SEAL-TEST-0001", shortage=2)
        self.pickup = self.ledger.cosign([SHIPPER, DRIVER], self.root, bol.PICKUP)
        self.delivered = self.ledger.cosign([DRIVER, RECEIVER], self.delivery.root(), bol.DELIVERY)
        self.proof = bol.make_proof(self.bill, self.pickup, delivery=self.delivery,
                                    delivery_tx=self.delivered)

    def verify(self, root=None, receiver=RECEIVER, ref=REF, proof=None, **swap):
        with self.ledger:
            return bol.verify_straight_delivery(
                None, root or self.root, dict(self.proof, **swap) if proof is None else proof,
                **NAMES, receiver=receiver.address, ref=ref)

    def test_a_good_delivery(self):
        verdict = self.verify()
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["exceptions"]["shortage"], 2)
        self.assertIn("short 2", verdict.reason)

    def test_wrong_records_are_refused(self):
        later = self.ledger.cosign
        other = bol.make_delivery(bill_of(), "SEAL-TEST-0001")
        crossed = later([DRIVER, RECEIVER], other.root(), bol.DELIVERY)
        crowd = later([DRIVER, RECEIVER, BANK], self.delivery.root(), bol.DELIVERY)
        alone = later([DRIVER, BANK], self.delivery.root(), bol.DELIVERY)
        hollow = later([DRIVER, RECEIVER], self.delivery.root(), bol.DELIVERY, applied=False)
        wrong_kind = later([DRIVER, RECEIVER], self.delivery.root(), bol.PICKUP)
        contradiction = Packet({"pickup_root": self.root, "exceptions": {
            "shortage": 2, "damage": 0, "seal_match": True, "note": "", "clean": True}})
        lie = later([DRIVER, RECEIVER], contradiction.root(), bol.DELIVERY)
        shown = ["pickup_root", "exceptions"]
        for swap, reason in (
                ({"delivery_tx": crossed, "delivery_root": other.root(),
                  "delivery": other.disclose(shown)}, "different pickup root"),
                ({"delivery": self.delivery.disclose(["pickup_root"])}, "must show"),
                ({"delivery": self.delivery.disclose(["exceptions"])}, "must show"),
                ({"delivery_tx": lie, "delivery_root": contradiction.root(),
                  "delivery": contradiction.disclose(shown)}, "contradict"),
                ({"delivery_tx": crowd}, "not named"), ({"delivery_tx": alone}, "not signed by"),
                ({"delivery_tx": hollow}, "recorded nothing"),
                ({"delivery_tx": wrong_kind}, "the kind is"),
                ({"delivery_tx": self.pickup}, "different root"),
                ({"delivery_tx": "AA" * 32}, "not found"), ({"delivery_tx": None}, "needs"),
                ({"delivery_root": "xyz"}, "expected a 32-byte"), ({"delivery": 7}, "unreadable"),
                ({"pickup_tx": self.delivered}, "different root"),
                ({"bill": self.bill.disclose(["usdot"])}, "not shown"),
                ({"bill": {"fields": 7}}, "unreadable")):
            verdict = self.verify(**swap)
            self.assertFalse(verdict, reason)
            self.assertIn(reason, verdict.reason)
        self.assertFalse(self.verify(proof=[]))

    def test_a_changed_bill_is_refused(self):
        private = self.bill.to_private_dict()
        changed = Packet(dict(private["fields"], weight_lb=41000), private["salts"])
        verdict = self.verify(root=changed.root(), bill=changed.disclose(["bill_type"]))
        self.assertIn("different root", verdict.reason)

    def test_an_order_bill_is_not_a_straight_bill(self):
        bill = bill_of("order")
        delivery = bol.make_delivery(bill, "SEAL-TEST-0001")
        proof = bol.make_proof(
            bill, self.ledger.cosign([SHIPPER, DRIVER], bill.root(), bol.PICKUP),
            delivery=delivery, delivery_tx=self.ledger.cosign(
                [DRIVER, RECEIVER], delivery.root(), bol.DELIVERY))
        self.assertIn("'straight'", self.verify(root=bill.root(), proof=proof).reason)

    def test_a_delivery_before_the_pickup_is_refused(self):
        again = self.ledger.cosign([SHIPPER, DRIVER], self.root, bol.PICKUP)
        self.assertIn("not later", self.verify(pickup_tx=again).reason)

    def test_the_caller_must_name_names(self):
        self.assertIn("the ref is", self.verify(ref="job-other").reason)
        self.assertFalse(self.verify(receiver=BANK))
        with self.assertRaises(ValueError):
            self.verify(ref=None)
        with self.assertRaises(ValueError):
            self.verify(receiver=DRIVER)
        with self.assertRaises(ValueError):
            bol.verify_straight_delivery(None, self.root, self.proof, shipper=None,
                                         driver=DRIVER.address, receiver=RECEIVER.address, ref=REF)

    def test_roadside(self):
        def look(shown, seen=TRUCK, tx=self.pickup, driver=DRIVER, ref=REF):
            with self.ledger:
                return bol.verify_roadside(None, tx, shown, seen, driver=driver.address, ref=ref)
        shown = self.bill.disclose(bol.ROADSIDE_FIELDS)
        self.assertEqual(look(shown).details["fields"], TRUCK)
        lied = copy.deepcopy(shown)
        lied["fields"][2]["value"] = "SEAL-TEST-0777"
        for verdict in (look(lied), look(lied, dict(TRUCK, seal_number="SEAL-TEST-0777")),
                        look(shown, dict(TRUCK, vin="TESTVIN0000000001")),
                        look(self.bill.disclose(["usdot", "vin"])),
                        look(self.bill.disclose([*bol.ROADSIDE_FIELDS, "shipper"])),
                        look(shown, tx=self.delivered), look(shown, tx="AA" * 32),
                        look(shown, driver=BANK), look(shown, ref="job-other")):
            self.assertFalse(verdict)
        with self.assertRaises(ValueError):
            look(shown, {"usdot": "0000000"})


class OrderBillTest(unittest.TestCase):

    def setUp(self):
        self.ledger, self.bill = PretendLedger(), bill_of("order")
        self.root = self.bill.root()
        self.pickup = self.ledger.cosign([SHIPPER, DRIVER], self.root, bol.PICKUP)
        self.mint = self.ledger.mint(self.root)
        self.steps = [self.ledger.now]
        for seller, buyer in ((CARRIER, SHIPPER), (SHIPPER, BANK), (BANK, RECEIVER)):
            self.ledger.pass_on(seller, buyer)
            self.steps.append(self.ledger.now)
        self.proof = bol.make_proof(self.bill, self.pickup, self.mint)

    def bill_check(self, holder=RECEIVER, carrier=CARRIER, **swap):
        with self.ledger:
            return bol.verify_order_bill(None, self.root, dict(self.proof, **swap), **NAMES,
                                         carrier=carrier.address, holder=holder.address, ref=REF)

    def held(self, ledger_index, mint=None):
        with self.ledger:
            return bol.who_held(None, mint or self.mint, ledger_index)

    def test_the_holder_at_every_ledger(self):
        delivery = bol.make_delivery(self.bill, "SEAL-TEST-0001")
        self.ledger.surrender(delivery.root())
        wanted = [w.address for w in (CARRIER, SHIPPER, BANK, RECEIVER)]
        for at, holder in zip(self.steps + [self.ledger.now, self.steps[0] - 1],
                              wanted + [None, None]):
            self.assertEqual(self.held(at)["holder"], holder)
            with self.ledger:
                self.assertFalse(bol.verify_holder(None, self.mint, at, DRIVER.address))
        chain = self.held(self.ledger.now)["chain"]
        self.assertEqual([step["event"] for step in chain],
                         ["issued", "endorsed", "endorsed", "endorsed", "burned"])
        self.assertEqual([step["to"] for step in chain], wanted + [None])
        with self.ledger:
            self.assertTrue(bol.verify_holder(None, self.mint, self.steps[2], BANK.address))

    def test_moves_in_one_ledger_and_moves_back(self):
        for seller, buyer in ((RECEIVER, BANK), (BANK, SHIPPER), (SHIPPER, BANK)):
            self.ledger.pass_on(seller, buyer, new_ledger=False)
        self.ledger.pass_on(BANK, SHIPPER, mode="buy")
        self.assertEqual(len(self.held(self.ledger.now)["chain"]), 8)
        self.assertEqual(self.held(self.ledger.now)["holder"], SHIPPER.address)

    def test_what_is_not_a_move(self):
        self.ledger.pass_on(RECEIVER, BANK, token=token_id(serial=2))
        self.assertEqual(self.held(self.ledger.now)["holder"], RECEIVER.address)

    def test_a_brokered_sale(self):
        nodes = [{"DeletedNode": {"LedgerEntryType": "NFTokenOffer", "LedgerIndex": index,
                                  "FinalFields": {"NFTokenID": token_id(), "Owner": owner.address}}}
                 for index, owner in (("0A" * 32, SHIPPER), ("0B" * 32, BANK))]
        entry = {"tx_json": {"TransactionType": "NFTokenAcceptOffer", "Account": CARRIER.address,
                             "NFTokenSellOffer": "0A" * 32, "NFTokenBuyOffer": "0B" * 32},
                 "meta": {"TransactionResult": "tesSUCCESS", "AffectedNodes": nodes}}
        self.assertEqual(bol._move(entry, token_id()), (SHIPPER.address, BANK.address))
        self.assertIsNone(bol._move(entry, token_id(serial=2)))
        entry["meta"]["TransactionResult"] = "tecNO_PERMISSION"
        self.assertIsNone(bol._move(entry, token_id()))

    def test_a_gap_in_the_history_is_no_answer(self):
        self.ledger.states[self.ledger.now] = {}        # the state says nobody has it
        with self.assertRaises(LookupError):
            self.held(self.ledger.now)
        self.ledger.first = self.steps[1]               # the server lost the mint's ledger
        with self.assertRaises(LookupError):
            self.held(self.steps[2])
        with self.ledger:
            self.assertFalse(bol.verify_holder(None, self.mint, self.steps[2], BANK.address))
        with self.assertRaises(ValueError):
            self.held(self.ledger.now, mint=self.pickup)

    def test_the_original_passes_and_others_do_not(self):
        self.assertTrue(self.bill_check())
        self.assertIn("does not hold", self.bill_check(holder=BANK).reason)
        self.assertFalse(self.bill_check(carrier=BANK))
        self.assertFalse(self.bill_check(mint_tx=self.pickup))
        stamp_only = self.ledger.add(AccountSet(account=CARRIER.address, memos=[
            build_memo(self.root, bol.ISSUE, REF)]).to_xrpl(), [CARRIER.address])
        self.assertIn("not a mint", self.bill_check(mint_tx=stamp_only).reason)
        second = self.ledger.mint(self.root, token=token_id(serial=2))
        self.assertIn("duplicate", self.bill_check(holder=CARRIER, mint_tx=second).reason)
        self.assertTrue(self.bill_check())              # the first one stays good

    def test_a_second_bill_after_a_second_pickup_is_refused(self):
        again = self.ledger.cosign([SHIPPER, DRIVER], self.root, bol.PICKUP)
        second = self.ledger.mint(self.root, token=token_id(serial=2))
        self.assertIn("duplicate", self.bill_check(holder=CARRIER, pickup_tx=again,
                                                   mint_tx=second).reason)
        delivery = bol.make_delivery(self.bill, "SEAL-TEST-0001")
        self.ledger.pass_on(CARRIER, SHIPPER, token=token_id(serial=2))
        gone = self.ledger.surrender(delivery.root(), receiver=SHIPPER, token=token_id(serial=2))
        self.assertIn("duplicate", self.delivery_check(delivery, gone, SHIPPER, pickup_tx=again,
                                                       mint_tx=second).reason)

    def test_the_original_needs_the_carriers_whole_history(self):
        self.ledger.first = self.steps[0]               # the pickup and all before it are lost
        self.assertIn("early history", self.bill_check().reason)

    def test_unsafe_terms_are_refused(self):
        for token in (token_id(flags="0009"), token_id(flags="0018"), token_id(flags="0000"),
                      token_id(fee="0001"), token_id(issuer=BANK)):
            ledger, self.ledger = self.ledger, PretendLedger()
            pickup = self.ledger.cosign([SHIPPER, DRIVER], self.root, bol.PICKUP)
            verdict = self.bill_check(holder=CARRIER, pickup_tx=pickup,
                                      mint_tx=self.ledger.mint(self.root, token=token))
            self.assertIn("kept a power", verdict.reason)
            self.ledger = ledger
        plain = self.ledger.mint(self.root, URI=bol.bill_uri("CD" * 32))
        self.assertIn("not a mint of an NFT for this bill", self.bill_check(mint_tx=plain).reason)

    def test_a_bill_issued_before_pickup_is_refused(self):
        again = self.ledger.cosign([SHIPPER, DRIVER], self.root, bol.PICKUP)
        self.assertIn("before the pickup", self.bill_check(pickup_tx=again).reason)
        self.ledger.txs[again]["ledger_index"] = self.steps[0]      # the ledger of the mint
        for inner in self.ledger.txs.values():
            if inner["meta"].get("ParentBatchID") == again:
                inner["ledger_index"] = self.steps[0]
        self.assertIn("before the pickup", self.bill_check(pickup_tx=again).reason)

    def delivery_check(self, delivery, delivery_tx, receiver=RECEIVER, **swap):
        proof = dict(bol.make_proof(self.bill, self.pickup, self.mint, delivery, delivery_tx),
                     **swap)
        with self.ledger:
            return bol.verify_order_delivery(None, self.root, proof, **NAMES, ref=REF,
                                             carrier=CARRIER.address, receiver=receiver.address)

    def test_delivery_against_surrender(self):
        delivery = bol.make_delivery(self.bill, "SEAL-TEST-0001")
        root = delivery.root()
        bare = self.ledger.cosign([DRIVER, RECEIVER], root, bol.DELIVERY)
        self.assertIn("2 inner", self.delivery_check(delivery, bare).reason)
        hollow = self.ledger.surrender(root, applied=False)
        self.assertIn("recorded nothing", self.delivery_check(delivery, hollow).reason)
        wrong = self.ledger.surrender(root, token=token_id(serial=2))
        self.assertIn("surrender is not as agreed", self.delivery_check(delivery, wrong).reason)
        noted = self.ledger.surrender(root, applied=False, memos=[
            build_memo("ee" * 32, bol.PICKUP, "job-other")])
        self.assertIn("itself carries Memos", self.delivery_check(delivery, noted).reason)
        good = self.ledger.surrender(root, end=5000)
        verdict = self.delivery_check(delivery, good)
        self.assertTrue(verdict, verdict.reason)
        self.assertFalse(self.delivery_check(delivery, good, receiver=BANK))
        self.assertFalse(self.delivery_check(delivery, "AA" * 32))
        self.assertFalse(self.delivery_check(delivery, self.mint))


class ReleaseTest(unittest.TestCase):

    ROOT = "cd" * 32

    def batch(self, change=lambda inner: None, **outer):
        memo = build_memo(self.ROOT, bol.DELIVERY, REF)
        inner = [AccountSet(account=DRIVER.address, memos=[memo], sequence=2, **INNER).to_dict(),
                 AccountSet(account=RECEIVER.address, memos=[memo], sequence=7, **INNER).to_dict(),
                 NFTokenBurn(account=RECEIVER.address, nftoken_id=token_id(), sequence=8,
                             **INNER).to_dict()]
        for tx in inner:
            tx["last_ledger_sequence"] = 1020
        change(inner)
        return Batch.from_dict(dict({
            "account": DRIVER.address, "flags": int(BatchFlag.TF_ALL_OR_NOTHING), "sequence": 1,
            "fee": "60", "raw_transactions": [{"raw_transaction": tx} for tx in inner]}, **outer))

    def check(self, batch, root=ROOT, token=None, ref=REF, **options):
        return bol.check_release(batch, DRIVER.address, RECEIVER.address, root,
                                 token or token_id(), ref, **options)

    def ending(self, end, *numbers):
        """The agreed Batch, with another end on these inner transactions."""
        return self.batch(lambda inner: [inner[number].update(last_ledger_sequence=end)
                                         for number in numbers])

    def test_the_agreed_batch_passes(self):
        self.assertTrue(self.check(self.batch()))

    def test_an_approval_that_could_be_used_later_is_refused(self):
        with mock.patch.object(net, "validated_ledger", lambda *_: (1000, 0)):
            for end, why in ((1001, None), (1040, None), (1041, "41 from now"),
                             (1000, "expired"), (None, "would never expire")):
                for number in range(3):          # one bad end is enough
                    verdict = self.check(self.ending(end, number), client="client")
                    self.assertEqual(verdict.ok, why is None, verdict.reason)
                    self.assertIn(why or "", verdict.reason)
            far = self.ending(1100, 0, 1, 2)
            self.assertTrue(self.check(far, client="client", max_window=100))
        self.assertFalse(self.check(self.ending(None, 1)))      # refused with no ledger to ask, too
        verdict = self.check(far)
        self.assertEqual((verdict.ok, verdict.details), (True, {
            "last_ledger": 1100, "expiry_checked": False}))
        with mock.patch.object(net, "validated_ledger", side_effect=LookupError("noNetwork")):
            self.assertIn("noNetwork", self.check(far, client="client").reason)

    def test_the_batch_itself_carries_nothing_more(self):
        memo = build_memo("ee" * 32, bol.PICKUP, "job-other").to_dict()
        self.assertIn("Memos", self.check(self.batch(memos=[memo])).reason)
        self.assertIn("Delegate", self.check(self.batch(delegate=BANK.address)).reason)

    def test_the_built_batch_has_an_end(self):
        asked = []
        with mock.patch.object(bol, "fill_batch", lambda client, batch, approvals, window:
                               asked.append((approvals, window))):
            for options in ({}, {"window": 5}):
                bol.build_release(None, DRIVER.address, RECEIVER.address, self.ROOT, token_id(),
                                  REF, **options)
        self.assertEqual(asked, [(1, 20), (1, 5)])

    def test_the_driver_does_not_sign_a_late_batch(self):
        with mock.patch.object(net, "validated_ledger", lambda *_: (900, 0)), \
                mock.patch.object(bol, "send_batch") as sent:
            with self.assertRaisesRegex(ValueError, "120 from now"):
                bol.submit_release("client", self.batch(), DRIVER, RECEIVER.address,
                                   self.ROOT, token_id(), REF)
        sent.assert_not_called()

    def test_anything_else_is_refused(self):
        paid = Payment(account=RECEIVER.address, destination=DRIVER.address, amount="5",
                       sequence=9, **INNER).to_dict()
        bad = [self.batch(lambda inner: inner.append(paid)),
               self.batch(lambda inner: inner.__setitem__(2, paid)),
               self.batch(lambda inner: inner.pop()),
               self.batch(lambda inner: inner.reverse()),
               self.batch(lambda inner: inner[2].update(owner=BANK.address)),
               self.batch(lambda inner: inner[2].update(account=DRIVER.address)),
               self.batch(lambda inner: inner[1].update(domain="ab")),
               self.batch(flags=int(BatchFlag.TF_INDEPENDENT)),
               self.batch(account=RECEIVER.address),
               self.batch(fee="9000000")]                   # the driver would pay it
        for batch in bad:
            self.assertFalse(self.check(batch))
        good = self.batch()
        self.assertFalse(self.check(good, root="ce" * 32))
        self.assertFalse(self.check(good, token=token_id(serial=2)))
        self.assertFalse(self.check(good, ref="job-other"))
        with self.assertRaises(ValueError):
            bol.submit_release(None, bad[0], DRIVER, RECEIVER.address, self.ROOT, token_id(), REF)


class TokenTest(unittest.TestCase):

    def sent(self, action, *args):
        """The transaction a helper would send, as ledger JSON."""
        kept = []

        def send(client, tx, wallet):
            kept.append(tx.to_xrpl())
            return {"hash": "AA" * 32, "tx_json": dict(kept[0], Fee="10"), "validated": True,
                    "ledger_index": 1, "meta": {"TransactionResult": "tesSUCCESS",
                                                "nftoken_id": token_id(), "offer_id": "BB" * 32}}
        with mock.patch.object(bol, "send", send):
            action(None, *args)
        return kept[0]

    def test_the_mint_keeps_no_power_for_the_carrier(self):
        tx = self.sent(bol.issue_order_bill, CARRIER, "ab" * 32, SHIPPER.address, REF, 900)
        self.assertEqual((tx["Flags"], tx["Amount"], tx["Destination"], tx["Expiration"]),
                         (8, "0", SHIPPER.address, 900))
        self.assertEqual(tx["URI"], bol.bill_uri("ab" * 32))
        self.assertNotIn("TransferFee", tx)

    def test_an_endorsement_is_free_named_and_ends(self):
        tx = self.sent(bol.endorse, SHIPPER, token_id(), BANK.address, 900)
        self.assertEqual((tx["Flags"], tx["Amount"], tx["Destination"], tx["Expiration"]),
                         (1, "0", BANK.address, 900))

    def test_only_the_expected_offer_is_accepted(self):
        good = {"LedgerEntryType": "NFTokenOffer", "NFTokenID": token_id(), "Amount": "0",
                "Destination": BANK.address, "Flags": 1, "Owner": SHIPPER.address}

        def accept(**changes):
            with mock.patch.object(bol, "ask_patiently",
                                   lambda *args: {"node": dict(good, **changes)}):
                return self.sent(bol.accept_bill, BANK, token_id(), "BB" * 32)
        self.assertEqual(accept()["NFTokenSellOffer"], "BB" * 32)
        for bad in ({"Amount": "5000000"}, {"NFTokenID": token_id(serial=2)}, {"Flags": 0},
                    {"Destination": RECEIVER.address}, {"LedgerEntryType": "Offer"}):
            with self.assertRaises(ValueError):
                accept(**bad)

    def test_a_disclosure_for_the_roadside_hides_the_names(self):
        bill = bill_of()
        shown = bill.disclose(bol.ROADSIDE_FIELDS)
        self.assertTrue(verify_disclosure(bill.root(), shown))
        for secret in ("Example Shipper", "Example Receiver", "prepaid", "Sample goods"):
            self.assertNotIn(secret, str(shown))


class UsdotLettersTest(unittest.TestCase):
    """Newer USDOT numbers end in letters. The door and the bill may differ in them."""

    def test_only_the_digits_are_compared(self):
        self.assertEqual(bol._plain("usdot", "0000000C"), bol._plain("usdot", "0000000"))
        self.assertNotEqual(bol._plain("usdot", "0000001"), bol._plain("usdot", "0000000"))
        self.assertEqual(bol._plain("usdot", "not a number"), "not a number")
        self.assertEqual(bol._plain("vin", "0000000C"), "0000000C")


if __name__ == "__main__":
    unittest.main()
