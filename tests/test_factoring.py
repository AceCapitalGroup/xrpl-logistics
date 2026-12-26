"""
Offline tests for factoring.py. No network: a small made-up ledger answers.

    python -m unittest discover -s tests

The real ledger's side is proven by examples/05_factoring.py, on testnet.
"""
import os
import sys
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.core.addresscodec import decode_classic_address  # noqa: E402
from xrpl.models.requests import AccountInfo, AccountNFTs, AccountTx, Ledger  # noqa: E402
from xrpl.models.transactions import AccountSet, Batch, NFTokenBurn, Payment  # noqa: E402
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import bol, factoring as f, net, tokens  # noqa: E402
from xrpl_logistics.record import Packet, Verdict  # noqa: E402
from xrpl_logistics.stamp import build_memo  # noqa: E402
from xrpl_logistics.tokens import amount  # noqa: E402

(SHIPPER, CARRIER, RECEIVER, PAYER, ISSUER, FACTOR_A, FACTOR_B, MARKET) = (
    Wallet.create().address for _ in range(8))
DEAL = f.Deal(SHIPPER, CARRIER, RECEIVER, PAYER, "job-0a1b2c3d4e5f", ISSUER)
PICKUP, DELIVERY = "11" * 32, "22" * 32


def make_invoice(value="1850.00"):
    return f.build_invoice(DEAL, "INV-TEST-0001", value, "2027-02-05", PICKUP, DELIVERY)


def usd(value, issuer=ISSUER):
    return {"currency": "USD", "issuer": issuer, "value": value}


class FakeLedger:
    """Just enough of a ledger: a list of transactions, and who owns which NFT."""

    def __init__(self):
        self.entries, self.touched, self.owners, self.cosigns = [], [], {}, {}
        self.minted, self.tip, self.serial, self.mint_ledgers, self.moves = 0, 100, 0, [], []
        self.no_history_for, self.validated = None, True

    def add(self, accounts, tx, nodes=(), code="tesSUCCESS", new_ledger=True, **meta):
        """Record a transaction. new_ledger=False puts it in the same ledger as the last one."""
        self.tip += 1 if new_ledger else 0
        index = 0 if new_ledger else self.entries[-1]["meta"]["TransactionIndex"] + 1
        entry = {"hash": f"{len(self.entries):064X}", "ledger_index": self.tip, "validated": True,
                 "tx_json": dict({"Fee": "10", "date": self.tip}, **tx),
                 "meta": dict({"TransactionResult": code, "TransactionIndex": index,
                               "AffectedNodes": list(nodes)}, **meta)}
        self.entries.append(entry)
        self.touched.append(set(accounts))
        return entry

    def mint(self, root, flags=8, fee=0, sender=CARRIER, issuer=CARRIER, **extra):
        self.serial += 1
        nft_id = (f"{flags:04X}{fee:04X}" + decode_classic_address(issuer).hex()
                  + f"{0:08X}{self.serial:08X}").upper()
        page = {"CreatedNode": {"LedgerEntryType": "NFTokenPage", "NewFields": {
            "NFTokens": [{"NFToken": {"NFTokenID": nft_id}}]}}}
        self.add({sender, issuer}, dict({"TransactionType": "NFTokenMint", "Account": sender,
                                         "URI": f.invoice_uri(root)}, **extra), [page])
        self.minted += issuer == CARRIER
        self.mint_ledgers += [self.tip] * (issuer == CARRIER)
        self.owners[nft_id] = sender
        self.moves.append((self.tip, nft_id, sender))
        return nft_id

    def sell(self, nft_id, buyer, how="bid", **place):
        """Move an NFT: the seller takes a bid, the buyer takes an ask, or a marketplace matches."""
        seller = self.owners[nft_id]
        offers = {"bid": [(buyer, 0)], "ask": [(seller, 1)], "match": [(buyer, 0), (seller, 1)]}
        nodes = [{"DeletedNode": {"LedgerEntryType": "NFTokenOffer", "FinalFields": {
            "Owner": owner, "Flags": flags, "NFTokenID": nft_id}}} for owner, flags in offers[how]]
        sender = {"bid": seller, "ask": buyer, "match": MARKET}[how]
        self.owners[nft_id] = buyer
        entry = self.add({seller, buyer, sender}, {
            "TransactionType": "NFTokenAcceptOffer", "Account": sender}, nodes, **place)
        if place.get("code", "tesSUCCESS") == "tesSUCCESS":
            self.moves.append((self.tip, nft_id, buyer))
        return entry

    def burn(self, nft_id):
        owner = self.owners.pop(nft_id)
        entry = self.add({owner}, {"TransactionType": "NFTokenBurn", "Account": owner,
                                   "NFTokenID": nft_id})
        self.moves.append((self.tip, nft_id, None))
        return entry

    def owners_at(self, ledger_index):
        """Who owned what in an older ledger. The latest one is self.owners."""
        if not isinstance(ledger_index, int) or ledger_index >= self.tip:
            return self.owners
        then = {}
        for ledger, nft_id, owner in self.moves:
            if ledger <= ledger_index:
                then[nft_id] = owner
        return then

    def pay(self, invoice, to, delivered=None, code="tesSUCCESS", **extra):
        tx = {"TransactionType": "Payment", "Account": PAYER, "Destination": to,
              "InvoiceID": invoice.root().upper()}
        return self.add({PAYER, to}, dict(tx, **extra), code=code,
                        delivered_amount=delivered or usd("1850"))

    def cosign(self, root, accounts, kind, ref=DEAL.ref):
        """A co-signed record, and each party's own stamp in its history."""
        memo = build_memo(root, kind, ref)
        for account in accounts:
            entry = self.add({account}, AccountSet(account=account, memos=[memo]).to_xrpl())
        self.cosigns[entry["hash"]] = (root, set(accounts), kind, ref, entry["ledger_index"])
        return entry["hash"]

    def verify_cosign(self, client, tx_hash, root, accounts, *, expected_kind, expected_ref,
                      exact_accounts=False):
        """Stands in for handoff.verify_cosign_batch, which has its own tests."""
        if tx_hash not in self.cosigns:
            return Verdict(False, "not a co-sign")
        got_root, got_accounts, kind, ref, ledger = self.cosigns[tx_hash]
        ok = (got_root, kind, ref) == (root, expected_kind, expected_ref) and (
            set(accounts) <= got_accounts and bool(accounts)) and (
            not exact_accounts or set(accounts) == got_accounts)
        return Verdict(ok, "co-signed" if ok else "a different co-sign",
                       {"ledger_index": ledger, "close_time_iso": "then", "hash": tx_hash})

    def fetch(self, client, tx_hash):
        for entry in self.entries:
            if entry["hash"] == tx_hash:
                return entry
        raise LookupError("txnNotFound")

    def answer(self, client, request, not_yet):
        if isinstance(request, Ledger):
            return {"ledger_index": self.tip, "validated": True,
                    "ledger": {"close_time": net.ripple_now()}}
        if isinstance(request, AccountInfo):
            later = sum(1 for ledger in self.mint_ledgers if isinstance(request.ledger_index, int)
                        and ledger > request.ledger_index)
            return {"validated": True, "account_data": {"MintedNFTokens": self.minted - later}}
        if isinstance(request, AccountNFTs):
            return {"validated": True, "account_nfts": [
                {"NFTokenID": nft} for nft, owner in self.owners_at(request.ledger_index).items()
                if owner == request.account]}
        assert isinstance(request, AccountTx)
        if request.account == self.no_history_for:
            raise LookupError(not_yet)
        found = [entry for entry, accounts in zip(self.entries, self.touched)
                 if request.account in accounts
                 and request.ledger_index_min <= entry["ledger_index"] <= request.ledger_index_max]
        start = request.marker or 0                 # two at a time, so paging is tested too
        page = {"validated": self.validated, "transactions": found[start:start + 2],
                "ledger_index_min": max(1, request.ledger_index_min),
                "ledger_index_max": request.ledger_index_max}
        return dict(page, marker=start + 2) if start + 2 < len(found) else page


class LedgerTest(unittest.TestCase):

    def setUp(self):
        self.ledger = FakeLedger()
        for module, name, stand_in in ((f, "ask_patiently", self.ledger.answer),
                                       (net, "ask_patiently", self.ledger.answer),
                                       (f, "fetch_tx", self.ledger.fetch),
                                       (f, "verify_cosign_batch", self.ledger.verify_cosign),
                                       (f, "ledger_time", lambda client: 1000)):
            patch = mock.patch.object(module, name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)
        self.invoice = make_invoice()
        self.root = self.invoice.root()

    def refused(self, verdict, words):
        self.assertFalse(verdict.ok, verdict.reason)
        self.assertIn(words, verdict.reason)

    def passed(self, verdict):
        self.assertTrue(verdict.ok, verdict.reason)

    def nft(self, nft_id, owner):
        return f.verify_invoice_nft(None, nft_id, CARRIER, self.root, owner)

    def ready(self):
        """A delivered, approved load with one NFT."""
        self.pickup = self.ledger.cosign(PICKUP, [SHIPPER, CARRIER], "pickup")
        self.delivery = self.ledger.cosign(DELIVERY, [RECEIVER, CARRIER], "delivery")
        self.approval = self.ledger.cosign(self.root, [CARRIER, PAYER], "invoice-approved")
        self.nft_id = self.ledger.mint(self.root)

    def purchase(self, seller=CARRIER, invoice=None, **proofs):
        return f.verify_for_purchase(
            None, invoice or self.invoice, DEAL, self.nft_id, seller,
            proofs.get("pickup", self.pickup), proofs.get("delivery", self.delivery),
            proofs.get("approval", self.approval))

    def payee(self, who):
        return f.verify_payee(None, self.invoice, DEAL, self.nft_id, self.approval, who)


class BillOfLadingRecordsTest(LedgerTest):
    """Records made by the bol module: the driver signs at the dock, under bol's kinds."""

    def setUp(self):
        super().setUp()
        self.driver = Wallet.create().address
        self.deal = f.Deal(SHIPPER, CARRIER, RECEIVER, PAYER, DEAL.ref, ISSUER,
                           driver=self.driver, pickup_kind=bol.PICKUP,
                           delivery_kind=bol.DELIVERY)
        self.pickup = self.ledger.cosign(PICKUP, [SHIPPER, self.driver], bol.PICKUP)
        self.delivery = self.ledger.cosign(DELIVERY, [RECEIVER, self.driver], bol.DELIVERY)

    def approve(self, deal):
        return f.verify_before_approval(None, self.invoice, deal, self.pickup, self.delivery)

    def test_a_deal_that_names_the_driver_and_the_kinds_takes_them(self):
        self.passed(self.approve(self.deal))

    def test_a_plain_deal_does_not(self):
        self.refused(self.approve(DEAL), "pickup record")

    def test_the_right_kinds_and_the_wrong_driver(self):
        other = replace(self.deal, driver=Wallet.create().address)
        self.refused(self.approve(other), "pickup record")

    def test_the_right_driver_and_the_wrong_kind_at_delivery(self):
        other = replace(self.deal, delivery_kind="delivery")
        self.refused(self.approve(other), "delivery record")

    def test_a_short_delivery_is_shown_to_whoever_approves_or_buys(self):
        bill = bol.make_bill({
            "bill_type": "straight", "bill_number": "BOL-TEST-0001", "shipper": "Example Shipper",
            "consignee": "Example Receiver", "carrier": "Example Carrier", "usdot": "0000000",
            "vin": "TESTVIN0000000000", "pieces": 24, "weight_lb": 100, "commodity": "Sample",
            "seal_number": "S-1", "freight_terms": "prepaid", "document_sha256": "AB" * 32})

        def approve(record, shown=True, **options):
            invoice = f.build_invoice(self.deal, "INV-TEST-0001", "1850.00", "2027-02-05",
                                      PICKUP, record.root())
            delivery = self.ledger.cosign(record.root(), [RECEIVER, self.driver], bol.DELIVERY)
            return f.verify_before_approval(
                None, invoice, self.deal, self.pickup, delivery,
                record.disclose(["exceptions"]) if shown is True else shown, **options)
        short = bol.make_delivery(bill, "S-2", shortage=20)
        verdict = approve(short)
        self.refused(verdict, "signed with exceptions (shortage 20)")
        self.assertEqual(verdict.details["exceptions"]["shortage"], 20)
        taken = approve(short, accept_exceptions=True)
        self.passed(taken)
        self.assertFalse(taken.details["exceptions"]["seal_match"])
        self.assertIsNone(approve(short, shown=None).details["exceptions"])     # not looked at
        self.assertTrue(approve(bol.make_delivery(bill, "S-1")).details["exceptions"]["clean"])
        self.refused(approve(short, shown=bill.disclose(["pieces"])), "delivery record")
        self.refused(approve(short, shown=short.disclose(["seal_number"])), "were not shown")


class InvoiceTest(unittest.TestCase):

    def test_fields_and_uri(self):
        invoice = make_invoice()
        fields = invoice.fields
        self.assertEqual((fields["amount"], fields["pay_to"]), (usd("1850.00"), f.PAY_TO))
        self.assertEqual(bytes.fromhex(f.invoice_uri(invoice.root())).decode(),
                         "xrpl-logistics/v1/invoice/" + invoice.root())
        self.assertIsNone(f._terms_problem(invoice, DEAL))

    def test_bad_input_is_refused(self):
        good = dict(number="1", value="5", due="2027-02-05", pickup_root=PICKUP,
                    delivery_root=DELIVERY)
        for change in ({"value": "0"}, {"value": 1.5}, {"value": "-1"}, {"due": "2027-02-30"},
                       {"value": "1850.00000000000001"},        # more digits than can be paid
                       {"due": "soon"}, {"pickup_root": "11"}):
            with self.assertRaises(ValueError):
                f.build_invoice(DEAL, **dict(good, **change))
        for deal in (f.Deal(SHIPPER, "rNope", RECEIVER, PAYER, "job-1", ISSUER),
                     replace(DEAL, shipper=CARRIER), replace(DEAL, receiver=CARRIER),
                     replace(DEAL, payer=CARRIER),
                     f.Deal(SHIPPER, CARRIER, RECEIVER, PAYER, None, ISSUER)):
            with self.assertRaises(ValueError):
                f.build_invoice(deal, **good)

    def test_an_invoice_for_another_deal(self):
        fields = make_invoice().fields
        for change in ({"payer": FACTOR_A}, {"carrier": FACTOR_A}, {"load_ref": "job-other"},
                       {"pay_to": CARRIER}, {"extra": None}, {"due": 7}, {"amount": "1850.00"},
                       {"amount": usd("1850.00", FACTOR_A)}, {"pickup_root": "x"}):
            self.assertIsNotNone(f._terms_problem(Packet(dict(fields, **change)), DEAL), change)
        for name in fields:
            less = {key: value for key, value in fields.items() if key != name}
            self.assertIsNotNone(f._terms_problem(Packet(less), DEAL), name)


class RegistryTest(LedgerTest):

    def test_find_mints(self):
        self.assertEqual(f.find_mints(None, CARRIER, self.root), [])
        self.ledger.mint("33" * 32)
        first, second = self.ledger.mint(self.root), self.ledger.mint(self.root)
        self.ledger.mint(self.root, sender=CARRIER, issuer=FACTOR_A)    # not the carrier's NFT
        self.ledger.burn(first)
        found = f.find_mints(None, CARRIER, self.root)
        self.assertEqual([mint["nft_id"] for mint in found], [first, second])
        self.assertTrue(all(mint["plain"] for mint in found))

    def test_missing_history_is_never_a_clear_answer(self):
        nft_id = self.ledger.mint(self.root)
        self.ledger.minted += 1
        with self.assertRaises(LookupError):
            f.find_mints(None, CARRIER, self.root)
        self.refused(self.nft(nft_id, CARRIER), "1 of the carrier's 2 mints")
        self.ledger.minted -= 1
        self.passed(self.nft(nft_id, CARRIER))
        self.ledger.validated = False
        self.refused(self.nft(nft_id, CARRIER), "not validated")

    def test_an_honest_carrier_cannot_mint_twice(self):
        self.ledger.burn(self.ledger.mint(self.root))
        with mock.patch.object(f, "send", side_effect=AssertionError("nothing may be sent")):
            with self.assertRaises(ValueError):
                f.mint_invoice(None, mock.Mock(address=CARRIER), self.invoice)

    def test_the_first_mint_counts(self):
        first, second = self.ledger.mint(self.root), self.ledger.mint(self.root)
        self.passed(self.nft(first, CARRIER))
        self.assertEqual(self.nft(first, CARRIER).details["later_mints"], [second])
        self.refused(self.nft(second, CARRIER), "a second NFT for this invoice")
        self.refused(self.nft("00" * 32, CARRIER), "no such NFT")
        self.ledger.burn(first)
        self.refused(self.nft(first, CARRIER), "burned")
        self.refused(self.nft(second, CARRIER), "a second NFT for this invoice")

    def test_only_a_plain_nft_passes_and_others_do_not_get_in_its_way(self):
        odd = [self.ledger.mint(self.root, flags=8 | 1),            # the carrier could burn it
               self.ledger.mint(self.root, flags=8 | 16),           # or point it elsewhere
               self.ledger.mint(self.root, flags=0),                # not transferable
               self.ledger.mint(self.root, fee=500),                # a cut of every resale
               self.ledger.mint(self.root, Delegate=FACTOR_A),      # not signed by the carrier
               self.ledger.mint(self.root, sender=FACTOR_A)]        # by an authorized minter
        good = self.ledger.mint(self.root)
        for nft_id in odd:
            self.refused(self.nft(nft_id, self.ledger.owners[nft_id]), "not a plain one")
        self.passed(self.nft(good, CARRIER))


class TitleTest(LedgerTest):

    def test_every_way_to_change_hands(self):
        nft_id = self.ledger.mint(self.root)
        for how, buyer in (("bid", FACTOR_A), ("ask", FACTOR_B), ("match", CARRIER),
                           ("bid", FACTOR_B)):
            seller = self.ledger.owners[nft_id]
            self.ledger.sell(nft_id, buyer, how)
            self.passed(self.nft(nft_id, buyer))
            self.refused(self.nft(nft_id, seller), f"belongs to {buyer}")
        chain = self.nft(nft_id, FACTOR_B).details["chain"]
        self.assertEqual([step["owner"] for step in chain],
                         [CARRIER, FACTOR_A, FACTOR_B, CARRIER, FACTOR_B])

    def test_two_sales_in_one_ledger(self):
        nft_id = self.ledger.mint(self.root)
        self.ledger.sell(nft_id, FACTOR_A)
        self.ledger.sell(nft_id, CARRIER, new_ledger=False)
        self.ledger.sell(nft_id, FACTOR_B, new_ledger=False)
        self.passed(self.nft(nft_id, FACTOR_B))

    def test_failed_sales_and_other_nfts_do_not_count(self):
        nft_id, other = self.ledger.mint(self.root), self.ledger.mint("33" * 32)
        self.ledger.sell(nft_id, FACTOR_A, code="tecINSUFFICIENT_FUNDS")
        self.ledger.owners[nft_id] = CARRIER
        self.ledger.sell(other, FACTOR_A)
        self.passed(self.nft(nft_id, CARRIER))

    def test_history_and_ledger_must_agree(self):
        nft_id = self.ledger.mint(self.root)
        self.ledger.owners[nft_id] = FACTOR_A       # the server did not show how it got there
        self.refused(self.nft(nft_id, CARRIER), "disagree")


class PurchaseTest(LedgerTest):

    def setUp(self):
        super().setUp()
        self.ready()

    def test_a_good_invoice(self):
        self.passed(self.purchase())
        self.passed(f.verify_before_approval(None, self.invoice, DEAL, self.pickup, self.delivery))

    def test_the_proofs_must_be_the_right_ones(self):
        self.refused(self.purchase(delivery=self.pickup), "delivery record")
        self.refused(self.purchase(pickup=self.delivery), "pickup record")
        self.refused(self.purchase(approval=self.delivery), "approval")
        self.refused(self.purchase(seller=FACTOR_A), "belongs to")

    def test_wrong_co_signers(self):
        alone = self.ledger.cosign(DELIVERY, [CARRIER, FACTOR_A], "delivery")
        self.refused(self.purchase(delivery=alone), "delivery record")
        friend = self.ledger.cosign(self.root, [CARRIER, FACTOR_A], "invoice-approved")
        self.refused(self.purchase(approval=friend), "approval")

    def test_an_extra_co_signer_is_refused(self):
        for name, root, signers, kind in (
                ("pickup", PICKUP, [SHIPPER, CARRIER, FACTOR_B], "pickup"),
                ("delivery", DELIVERY, [RECEIVER, CARRIER, FACTOR_B], "delivery"),
                ("approval", self.root, [CARRIER, PAYER, FACTOR_B], "invoice-approved")):
            self.refused(self.purchase(**{name: self.ledger.cosign(root, signers, kind)}), name)
        self.refused(f.verify_payee(None, self.invoice, DEAL, self.nft_id, self.ledger.cosign(
            self.root, [CARRIER, PAYER, FACTOR_B], "invoice-approved"), CARRIER), "approval")
        notice = f.build_notice(self.invoice, DEAL, self.nft_id, CARRIER)
        crowd = self.ledger.cosign(notice.root(), [CARRIER, PAYER, FACTOR_B], f.KIND_NOTICE)
        self.refused(f.verify_notice(None, crowd, notice, self.invoice, DEAL, self.nft_id,
                                     CARRIER), "a different co-sign")

    def test_order_of_events(self):
        late = self.ledger.cosign(PICKUP, [SHIPPER, CARRIER], "pickup")
        self.refused(self.purchase(pickup=late), "before the pickup")
        after = self.ledger.cosign(DELIVERY, [RECEIVER, CARRIER], "delivery")
        self.refused(self.purchase(delivery=after), "approved before the delivery")

    def test_two_invoices_for_one_job(self):
        copy = make_invoice()                       # the same facts, new salts, a new root
        self.refused(self.purchase(invoice=copy), "a different invoice for this job")
        self.ledger.cosign(copy.root(), [CARRIER, PAYER], "invoice-approved")
        self.refused(self.purchase(), "a different invoice for this job")

    def test_records_signed_a_second_time_do_not_hide_the_past(self):
        self.ledger.sell(self.nft_id, FACTOR_A)
        pickup = self.ledger.cosign(PICKUP, [SHIPPER, CARRIER], "pickup")
        delivery = self.ledger.cosign(DELIVERY, [RECEIVER, CARRIER], "delivery")
        copy = make_invoice()
        self.refused(f.verify_before_approval(None, copy, DEAL, pickup, delivery),
                     "a different invoice for this job")
        approval = self.ledger.cosign(copy.root(), [CARRIER, PAYER], "invoice-approved")
        self.nft_id = self.ledger.mint(copy.root())
        self.refused(self.purchase(invoice=copy, pickup=pickup, delivery=delivery,
                                   approval=approval), "a different invoice for this job")

    def test_an_invoice_approved_again_after_it_was_paid(self):
        self.ledger.pay(self.invoice, CARRIER)
        pickup = self.ledger.cosign(PICKUP, [SHIPPER, CARRIER], "pickup")
        delivery = self.ledger.cosign(DELIVERY, [RECEIVER, CARRIER], "delivery")
        self.refused(f.verify_before_approval(None, self.invoice, DEAL, pickup, delivery),
                     "already sent a payment")
        self.approval = self.ledger.cosign(self.root, [CARRIER, PAYER], "invoice-approved")
        self.refused(self.payee(CARRIER), "already sent a payment")

    def test_another_deal_than_the_one_expected(self):
        other = replace(DEAL, payer=FACTOR_A)
        self.refused(f.verify_before_approval(None, self.invoice, other, self.pickup,
                                              self.delivery), "does not fit this deal: payer")
        self.refused(f.verify_payee(None, self.invoice, other, self.nft_id, self.approval,
                                    CARRIER), "does not fit this deal: payer")

    def test_no_answer_about_the_payer(self):
        with mock.patch.object(f, "_tip", lambda client: 1):       # a server that is behind
            self.refused(self.payee(CARRIER), "could not answer")
        self.ledger.no_history_for = PAYER
        self.refused(self.purchase(), "could not answer")
        self.refused(self.payee(CARRIER), "could not answer")

    def test_an_approval_for_another_job_does_no_harm(self):
        self.ledger.cosign("44" * 32, [CARRIER, PAYER], "invoice-approved", ref="job-other")
        self.passed(self.purchase())

    def test_a_paid_invoice(self):
        self.ledger.pay(self.invoice, CARRIER, Delegate=FACTOR_B)
        self.refused(self.purchase(), "already sent a payment")


class NoticeTest(LedgerTest):

    def test_notice(self):
        self.ready()
        early = f.build_notice(self.invoice, DEAL, self.nft_id, FACTOR_A)
        too_soon = self.ledger.cosign(early.root(), [FACTOR_A, PAYER], f.KIND_NOTICE)
        self.ledger.sell(self.nft_id, FACTOR_A)
        notice = f.build_notice(self.invoice, DEAL, self.nft_id, FACTOR_A)
        signed = self.ledger.cosign(notice.root(), [FACTOR_A, PAYER], f.KIND_NOTICE)

        def check(tx_hash, record, nft_id=self.nft_id, factor=FACTOR_A):
            return f.verify_notice(None, tx_hash, record, self.invoice, DEAL, nft_id, factor)

        self.passed(check(signed, notice))
        self.refused(check(too_soon, early), "did not own the NFT")
        self.refused(check(signed, notice, factor=FACTOR_B), "something else")
        self.refused(check(signed, notice, nft_id="00" * 32), "something else")
        self.refused(check(self.approval, notice), "a different co-sign")
        second = self.ledger.mint(self.root)
        record = f.build_notice(self.invoice, DEAL, second, CARRIER)
        about_it = self.ledger.cosign(record.root(), [CARRIER, PAYER], f.KIND_NOTICE)
        self.refused(check(about_it, record, second, CARRIER), "a second NFT")
        # Sold on since. The notice stays genuine, and is no reason to pay.
        self.ledger.sell(self.nft_id, FACTOR_B)
        self.passed(check(signed, notice))
        self.refused(self.payee(FACTOR_A), "belongs to")


class PaymentTest(LedgerTest):

    def setUp(self):
        super().setUp()
        self.ready()
        self.ledger.sell(self.nft_id, FACTOR_A)

    def check(self, entry):
        return f.verify_payment(None, entry["hash"], self.invoice, DEAL, self.nft_id)

    def test_payee(self):
        self.passed(self.payee(FACTOR_A))
        self.refused(self.payee(CARRIER), "belongs to")
        self.refused(f.verify_payee(None, self.invoice, DEAL, self.nft_id, self.delivery, FACTOR_A),
                     "approval: a different co-sign")
        self.ledger.pay(self.invoice, FACTOR_A)
        self.refused(self.payee(FACTOR_A), "already sent a payment")

    def test_pay_owner_pays_the_owner_once(self):
        with mock.patch.object(f, "send", lambda client, tx, wallet: tx.to_xrpl()):
            tx = f.pay_owner(None, mock.Mock(address=PAYER), self.invoice, DEAL, self.nft_id,
                             self.approval)
            self.assertEqual((tx["Destination"], tx["InvoiceID"], tx["Amount"]),
                             (FACTOR_A, self.root.upper(), usd("1850")))
            self.ledger.pay(self.invoice, FACTOR_A)
            with self.assertRaises(ValueError):
                f.pay_owner(None, mock.Mock(address=PAYER), self.invoice, DEAL, self.nft_id,
                            self.approval)
            with self.assertRaises(ValueError):
                f.pay_owner(None, mock.Mock(address=PAYER), self.invoice, DEAL,
                            self.ledger.mint(self.root), self.approval)

    def test_a_good_payment_stays_good(self):
        paid = self.ledger.pay(self.invoice, FACTOR_A)
        self.ledger.sell(self.nft_id, FACTOR_B)
        self.passed(self.check(paid))

    def test_bad_payments(self):
        for entry, words in (
                (self.ledger.pay(self.invoice, CARRIER), "went to"),
                (self.ledger.pay(self.invoice, FACTOR_A, usd("18.50")), "did not deliver"),
                (self.ledger.pay(self.invoice, FACTOR_A, usd("1850", FACTOR_B)), "did not deliver"),
                (self.ledger.pay(self.invoice, FACTOR_A, "1850"), "did not deliver"),
                (self.ledger.pay(self.invoice, FACTOR_A, Delegate=FACTOR_B), "not signed"),
                (self.ledger.pay(self.invoice, FACTOR_A, Account=FACTOR_B), "not signed"),
                (self.ledger.pay(self.invoice, FACTOR_A, InvoiceID="AB" * 32), "does not name"),
                (self.ledger.pay(self.invoice, FACTOR_A, TransactionType="AccountSet"),
                 "not a payment")):
            self.refused(self.check(entry), words)
        self.refused(self.check({"hash": "FF" * 32}), "not found")
        failed = self.ledger.pay(self.invoice, FACTOR_A, code="tecPATH_PARTIAL")
        self.refused(self.check(failed), "not a validated success")

    def test_a_payment_for_an_invoice_that_does_not_fit_the_deal(self):
        fields = self.invoice.fields
        for change in ({"amount": dict(usd("1850.00"), currency="EUR")}, {"payer": FACTOR_B},
                       {"pay_to": FACTOR_B}, {"amount": None}):
            odd = Packet(dict(fields, **change))
            nft_id, paid = self.ledger.mint(odd.root()), self.ledger.pay(odd, CARRIER)
            self.refused(f.verify_payment(None, paid["hash"], odd, DEAL, nft_id), "invoice")

    def test_payments_for_the_wrong_nft(self):
        paid = self.ledger.pay(self.invoice, FACTOR_A)
        second = self.ledger.mint(self.root)
        self.refused(f.verify_payment(None, paid["hash"], self.invoice, DEAL, second),
                     "a second NFT")
        self.ledger.burn(self.nft_id)
        self.passed(self.check(paid))
        self.refused(self.check(self.ledger.pay(self.invoice, FACTOR_A)), "nobody owned the NFT")

    def test_paid_to_a_former_owner_in_the_ledger_of_the_sale(self):
        self.ledger.sell(self.nft_id, FACTOR_B)
        late = self.ledger.pay(self.invoice, FACTOR_A)
        late["ledger_index"] -= 1                   # right after the sale, in the same ledger
        late["meta"]["TransactionIndex"] = 1
        self.refused(self.check(late), "went to")


class StandingTest(LedgerTest):
    """One assignment for every invoice a carrier bills."""

    def setUp(self):
        super().setUp()
        self.ready()
        self.record = f.build_standing(CARRIER, FACTOR_A, "2027-01-04")

    def assign(self, factor=FACTOR_A, record=None, **how):
        record = record or self.record
        nft_id = self.ledger.mint(record.root(), **dict(
            {"flags": 0, "URI": f.standing_uri(record.root())}, **how))
        self.ledger.sell(nft_id, factor, "ask")
        return nft_id

    def read(self, **at):
        return f.read_standing(None, CARRIER, **at)

    def test_build(self):
        self.assertEqual(self.record.fields["pay_to"], FACTOR_A)
        for bad in ((CARRIER, CARRIER, "2027-01-04"), (CARRIER, "x", "2027-01-04"),
                    (CARRIER, FACTOR_A, "soon")):
            with self.assertRaises(ValueError):
                f.build_standing(*bad)

    def test_in_force_from_acceptance_to_release(self):
        self.refused(self.read(), "no standing assignment")
        self.assertEqual(self.read().details["pay_to"], CARRIER)
        offered = self.ledger.mint(self.record.root(), flags=0,
                                   URI=f.standing_uri(self.record.root()))
        self.refused(self.read(), "no standing assignment")         # offered, not accepted
        before = self.ledger.tip
        self.ledger.sell(offered, FACTOR_A, "ask")
        found = self.read()
        self.passed(found)
        self.assertEqual((found.details["factor"], found.details["nft_id"],
                          found.details["root"]), (FACTOR_A, offered, self.record.root()))
        self.refused(self.read(ledger_index=before), "no standing assignment")
        self.passed(f.verify_standing(None, self.record, offered))
        self.ledger.burn(offered)
        self.refused(self.read(), "no standing assignment")
        self.refused(f.verify_standing(None, self.record, offered), "no standing assignment")

    def test_handing_it_back_ends_it(self):
        nft_id = self.assign()
        self.ledger.sell(nft_id, CARRIER, "ask")
        self.refused(self.read(), "no standing assignment")

    def test_the_first_one_counts(self):
        first = self.assign()
        other = f.build_standing(CARRIER, FACTOR_B, "2027-01-05")
        second = self.assign(FACTOR_B, other)
        found = self.read()
        self.assertEqual((found.details["factor"], found.details["later"]), (FACTOR_A, [second]))
        self.refused(f.verify_standing(None, other, second), "another assignment came first")
        self.refused(f.verify_standing(None, other, first), "not this record")
        self.ledger.burn(first)
        self.assertEqual(self.read().details["factor"], FACTOR_B)

    def test_one_the_carrier_could_burn_or_one_that_is_not_its_own_does_not_count(self):
        self.assign(flags=1)                        # burnable by the carrier
        self.assign(flags=8)                        # can be sold on
        self.assign(fee=10)
        self.assign(Delegate=FACTOR_B)
        nft_id = self.ledger.mint(self.root, flags=0)       # an invoice URI, not a standing one
        self.ledger.sell(nft_id, FACTOR_A, "ask")
        self.refused(self.read(), "no standing assignment")
        record = self.record.fields
        self.refused(f.verify_standing(None, Packet(dict(record, pay_to=CARRIER)), "00" * 32),
                     "not a standing assignment")

    def test_missing_history_is_an_error(self):
        self.assign()
        self.ledger.minted += 1
        with self.assertRaises(LookupError):
            self.read()
        self.refused(f.verify_standing(None, self.record, "00" * 32), "could not answer")
        self.refused(self.payee(CARRIER), "could not answer")

    def test_the_factor_is_paid_for_an_invoice_the_carrier_holds(self):
        self.passed(self.payee(CARRIER))
        self.assign()
        self.refused(self.payee(CARRIER), f"pay {FACTOR_A}, not {CARRIER}")
        self.refused(self.payee(FACTOR_B), f"pay {FACTOR_A}")
        paid_to = self.payee(FACTOR_A)
        self.passed(paid_to)
        self.assertEqual(paid_to.details["pay_to"], FACTOR_A)
        with mock.patch.object(f, "send", lambda client, tx, wallet: tx.to_xrpl()):
            sent = f.pay_owner(None, None, self.invoice, DEAL, self.nft_id, self.approval)
        self.assertEqual(sent["Destination"], FACTOR_A)

    def test_a_payment_is_judged_by_the_assignment_in_force_then(self):
        check = lambda entry: f.verify_payment(None, entry["hash"], self.invoice, DEAL,
                                               self.nft_id)
        early = self.ledger.pay(self.invoice, CARRIER)
        standing = self.assign()
        to_carrier = self.ledger.pay(self.invoice, CARRIER)
        to_factor = self.ledger.pay(self.invoice, FACTOR_A)
        self.ledger.burn(standing)
        late = self.ledger.pay(self.invoice, FACTOR_A)
        self.passed(check(early))
        self.refused(check(to_carrier), f"not to {FACTOR_A}")
        paid = check(to_factor)
        self.passed(paid)
        self.assertEqual((paid.details["owner"], paid.details["paid_to"]), (CARRIER, FACTOR_A))
        self.refused(check(late), f"not to {CARRIER}")

    def test_a_sale_to_someone_else(self):
        self.assign()
        self.refused(self.purchase(), f"assigned to {FACTOR_A}")
        self.passed(f.verify_for_purchase(None, self.invoice, DEAL, self.nft_id, CARRIER,
                                          self.pickup, self.delivery, self.approval,
                                          buyer=FACTOR_A))
        self.ledger.sell(self.nft_id, FACTOR_B)             # sold anyway, after the assignment
        self.refused(self.payee(FACTOR_B), "while every invoice of this carrier was assigned")
        self.refused(self.payee(FACTOR_A), "while every invoice")

    def test_a_sale_before_the_assignment_stays_with_its_buyer(self):
        self.ledger.sell(self.nft_id, FACTOR_B)
        self.assign()
        self.passed(self.payee(FACTOR_B))
        self.refused(self.payee(FACTOR_A), "belongs to")

    def test_the_two_halves(self):
        carrier, factor = Wallet.create(), Wallet.create()
        record = f.build_standing(carrier.address, factor.address, "2027-01-04")
        with mock.patch.object(f, "read_standing", lambda client, who: Verdict(False, "none")), \
                mock.patch.object(f, "send", lambda client, tx, wallet: {
                    "tx_json": tx.to_xrpl(), "hash": "AB" * 32, "ledger_index": 5,
                    "meta": {"nftoken_id": "N", "offer_id": "O", "TransactionResult": "tesSUCCESS"},
                    "close_time_iso": "then", "validated": True}), \
                mock.patch.object(f, "receipt", lambda result: {"tx": result["tx_json"]}):
            made = f.assign_standing(None, carrier, record)
            with self.assertRaises(ValueError):
                f.assign_standing(None, factor, record)
        self.assertEqual((made["nft_id"], made["offer_id"]), ("N", "O"))
        tx = made["tx"]
        self.assertEqual((tx["Destination"], tx["Amount"], tx.get("Flags", 0), tx["URI"]),
                         (factor.address, "0", 0, f.standing_uri(record.root())))
        with mock.patch.object(f, "read_standing", lambda client, who: Verdict(
                True, "assigned", {"factor": FACTOR_B})):
            with self.assertRaises(ValueError):
                f.assign_standing(None, carrier, record)

        nft_id = "0000" + "0000" + decode_classic_address(carrier.address).hex().upper() + "0" * 16
        good = {"Amount": "0", "Owner": carrier.address, "Destination": factor.address,
                "NFTokenID": nft_id}
        sent = []
        for change in ({}, {"Amount": "1"}, {"Owner": FACTOR_B}, {"Destination": FACTOR_B},
                       {"NFTokenID": "0008" + nft_id[4:]}):
            offer = dict(good, **change)
            with mock.patch.object(f, "ask_patiently", lambda *_: {"node": offer}), \
                    mock.patch.object(f, "send", lambda client, tx, wallet: sent.append(tx)):
                if change:
                    with self.assertRaises(ValueError, msg=str(change)):
                        f.accept_standing(None, factor, record, "AB" * 32)
                else:
                    f.accept_standing(None, factor, record, "AB" * 32)
        self.assertEqual(len(sent), 1)
        with mock.patch.object(f, "send", lambda client, tx, wallet: tx.to_xrpl()):
            burned = f.release_standing(None, factor, nft_id)
        self.assertEqual((burned["TransactionType"], burned["Account"]),
                         ("NFTokenBurn", factor.address))


class SettlementTest(LedgerTest):

    def setUp(self):
        super().setUp()
        self.ready()
        self.ledger.sell(self.nft_id, FACTOR_A)

    def batch(self, *more, value="1850", nft_id=None, flags=BatchFlag.TF_ALL_OR_NOTHING,
              ends=(1020, 1020), **outer):
        inner = [Payment(account=PAYER, destination=FACTOR_A, invoice_id=self.root.upper(),
                         amount=amount(ISSUER, "USD", value), sequence=8, fee="0",
                         last_ledger_sequence=ends[0]),
                 NFTokenBurn(account=FACTOR_A, nftoken_id=nft_id or self.nft_id, sequence=3,
                             fee="0", last_ledger_sequence=ends[1])]
        return Batch(account=PAYER, flags=flags, sequence=7, fee="50",
                     raw_transactions=inner + list(more), **outer)

    def check(self, batch, owner=FACTOR_A, **options):
        return f.check_settlement(batch, self.invoice, DEAL, self.nft_id, owner, **options)

    def test_an_approval_that_could_be_used_later_is_refused(self):
        with mock.patch.object(net, "validated_ledger", lambda *_: (1000, 0)):
            for end, why in ((1001, None), (1040, None), (1041, "41 from now"),
                             (1000, "expired"), (None, "would never expire")):
                for number in range(2):          # one bad end is enough
                    verdict = self.check(self.batch(ends=[(end, 1020), (1020, end)][number]),
                                         client="client")
                    self.assertEqual(verdict.ok, why is None, verdict.reason)
                    self.assertIn(why or "", verdict.reason)
            far = self.batch(ends=(1100, 1100))
            self.assertTrue(self.check(far, client="client", max_window=100))
        self.assertFalse(self.check(self.batch(ends=(1020, None))))  # with no ledger to ask, too
        verdict = self.check(far)
        self.assertEqual((verdict.ok, verdict.details), (True, {
            "last_ledger": 1100, "expiry_checked": False}))
        with mock.patch.object(net, "validated_ledger", side_effect=LookupError("noNetwork")):
            self.assertIn("noNetwork", self.check(far, client="client").reason)

    def test_the_built_batch_has_an_end(self):
        asked = []
        with mock.patch.object(f, "fill_batch", lambda client, batch, approvals, window:
                               asked.append((approvals, window))):
            for options in ({}, {"window": 5}):
                f.build_settlement(None, self.invoice, DEAL, self.nft_id, FACTOR_A, **options)
        self.assertEqual(asked, [(1, 20), (1, 5)])

    def test_the_payer_does_not_sign_a_late_batch(self):
        with mock.patch.object(net, "validated_ledger", lambda *_: (900, 0)), \
                mock.patch.object(f, "send_batch") as sent:
            with self.assertRaisesRegex(ValueError, "120 from now"):
                f.submit_settlement("client", self.batch(), None, self.invoice, DEAL, self.nft_id,
                                    FACTOR_A)
        sent.assert_not_called()

    def test_the_batch_itself_carries_nothing_more(self):
        memo = build_memo("ee" * 32, "pickup", "job-other")
        self.refused(self.check(self.batch(memos=[memo])), "Memos")
        self.refused(self.check(self.batch(delegate=FACTOR_B)), "Delegate")
        self.ledger.burn(self.nft_id)
        memos = self.batch(memos=[memo]).to_xrpl()["Memos"]
        self.refused(self.verify(self.settled(Memos=memos)), "itself carries Memos")
        old = self.batch(ends=(None, None)).to_xrpl()       # an older Batch, with no end inside
        self.passed(self.verify(self.settled(RawTransactions=old["RawTransactions"])))

    def test_check_before_signing(self):
        self.passed(self.check(self.batch()))
        extra = Payment(account=FACTOR_A, destination=PAYER, amount="1", sequence=4, fee="0")
        self.refused(self.check(self.batch(extra)), "exactly two")
        self.refused(self.check(self.batch(value="1849.99")), "the payment in the Batch")
        self.refused(self.check(self.batch(nft_id="00" * 32)), "the burn in the Batch")
        self.refused(self.check(self.batch(), owner=FACTOR_B), "the payment in the Batch")
        self.refused(self.check(self.batch(flags=BatchFlag.TF_INDEPENDENT)), "all-or-nothing")
        euros = dict(usd("1850.00"), currency="EUR")
        odd = Packet(dict(self.invoice.fields, amount=euros))
        self.refused(f.check_settlement(self.batch(), odd, DEAL, self.nft_id, FACTOR_A),
                     "does not fit this deal: amount")
        with self.assertRaises(ValueError):
            f.submit_settlement(None, self.batch(extra), None, self.invoice, DEAL, self.nft_id,
                                FACTOR_A)

    def settled(self, **change):
        raw = self.batch().to_xrpl()
        entry = self.ledger.add({PAYER}, dict(
            {"TransactionType": "Batch", "Account": PAYER, "Flags": 0x00010000,
             "RawTransactions": raw["RawTransactions"]}, **change))
        return entry

    def verify(self, entry, delivered="1850", owner=FACTOR_A):
        paid = self.ledger.pay(self.invoice, FACTOR_A, usd(delivered))
        with mock.patch.object(f, "batch_inner", lambda client, outer: [paid]):
            return f.verify_settlement(None, entry["hash"], self.invoice, DEAL, self.nft_id, owner)

    def test_verify_afterwards(self):
        self.ledger.burn(self.nft_id)
        good = self.settled()
        self.passed(self.verify(good))
        self.refused(self.verify(good, owner=FACTOR_B), "the payment in the Batch")
        self.refused(self.verify(good, delivered="18.5"), "did not deliver")
        self.refused(self.verify(self.settled(Flags=0x00080000)), "all-or-nothing")
        self.refused(self.verify(self.settled(Account=FACTOR_A)), "signed by the payer")

    def test_a_hollow_batch(self):
        entry = self.settled()
        failed = self.settled()
        failed["meta"]["TransactionResult"] = "tecINTERNAL"
        self.refused(self.verify(failed), "not a validated success")
        with mock.patch.object(f, "batch_inner", side_effect=LookupError("not applied")):
            self.refused(f.verify_settlement(None, entry["hash"], self.invoice, DEAL, self.nft_id,
                                             FACTOR_A), "nothing was settled")

    def test_settling_a_second_nft(self):
        self.nft_id = self.ledger.mint(self.root)
        self.refused(self.verify(self.settled()), "a second NFT")


class BidTest(unittest.TestCase):

    def test_best_bid_leaves_out_what_cannot_be_used(self):
        def bid(name, value, issuer=ISSUER, destination=CARRIER, expiration=2000):
            return {"nft_offer_index": name, "owner": FACTOR_A, "amount": usd(value, issuer),
                    "destination": destination, "expiration": expiration}
        offers = [bid("low", "900"), bid("best", "1000.50"), bid("fake dollar", "9999", FACTOR_B),
                  bid("for someone else", "2000", destination=MARKET),
                  bid("expired", "3000", expiration=1000), dict(bid("in XRP", "1"), amount="99999")]
        for listed, best in ((offers, "best"), (offers[2:], None)):
            with mock.patch.object(f, "ask", lambda client, request: {"offers": listed}), \
                    mock.patch.object(f, "ledger_time", lambda client: 1000):
                found = f.best_bid(None, "00" * 32, DEAL, CARRIER)
            self.assertEqual(found and found["offer_id"], best)
        self.assertIsNone(found)

    def test_a_list_of_bids_that_is_not_whole(self):
        with mock.patch.object(f, "ask", lambda client, request: {"offers": [], "marker": "x"}):
            with self.assertRaises(LookupError):
                f.best_bid(None, "00" * 32, DEAL, CARRIER)

    def test_no_bids_at_all(self):
        with mock.patch.object(f, "ask", side_effect=LookupError("objectNotFound")):
            self.assertIsNone(f.best_bid(None, "00" * 32, DEAL, CARRIER))
        with mock.patch.object(f, "ask", side_effect=LookupError("noNetwork")):
            with self.assertRaises(LookupError):
                f.best_bid(None, "00" * 32, DEAL, CARRIER)


class ReserveTest(LedgerTest):

    def check(self, value="129.50", factor=FACTOR_B, invoice=None, **change):
        """Verify a reserve that opens at 5000, when that was agreed, with some fields changed."""
        with mock.patch.object(tokens, "send", lambda client, tx, wallet: tx.to_xrpl()):
            tx = f.hold_reserve(None, mock.Mock(address=FACTOR_B), self.invoice, DEAL, "129.50",
                                5000, 5000 + 7 * f.DAY)
        tx = {key: got for key, got in dict(tx, **change).items() if got is not None}
        entry = self.ledger.add({FACTOR_B, CARRIER}, tx)
        with mock.patch("xrpl_logistics.stamp.fetch_tx", self.ledger.fetch):
            return f.verify_reserve(None, entry["hash"], invoice or self.invoice, DEAL, factor,
                                    value, 5000)

    def test_reserve(self):
        self.passed(self.check())
        self.passed(self.check(value=Decimal("100")))
        for options, words in (
                ({"value": "129.51"}, "agreed amount"),
                ({"Amount": usd("129.50", FACTOR_B)}, "agreed amount"),
                ({"Amount": "12950"}, "agreed amount"),
                ({"factor": FACTOR_A}, "stamped by"),
                ({"invoice": make_invoice()}, "different root"),
                ({"Destination": FACTOR_A}, "not an escrow for the carrier"),
                ({"Condition": "A0258020"}, "needs a code"),
                ({"FinishAfter": 5001}, "opens later"),
                ({"FinishAfter": None}, "opens later"),
                ({"CancelAfter": 5000 + f.DAY}, "too little time"),
                ({"TransactionType": "Payment"}, "not an escrow")):
            self.refused(self.check(**options), words)
        with mock.patch.object(f, "ledger_time", lambda client: 5000 + 7 * f.DAY):
            self.refused(self.check(), "taken it back")


if __name__ == "__main__":
    unittest.main()
