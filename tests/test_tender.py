"""
Offline tests for tender.py. No network: the ledger is a pretend one.

    python -m unittest discover -s tests

The ledger's own refusals are proven by examples/02_tender.py, on testnet.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.clients import JsonRpcClient  # noqa: E402
from xrpl.models.transactions import AccountSet  # noqa: E402
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import handoff, net, stamp, tender  # noqa: E402
from xrpl_logistics.record import Packet, Verdict  # noqa: E402

BROKER, CARRIER, OUTSIDER = Wallet.create(), Wallet.create(), Wallet.create()
DRIVER, DESK = Wallet.create(), Wallet.create()
ROOT, NFT_ID, BATCH, REF = "ab" * 32, "00010000" + "CD" * 28, "EF" * 32, "load-1"
CODE = "dock-1"


class SendTest(unittest.TestCase):

    def sent(self, action, *args, offer=None, **options):
        """The transaction a helper would send, as ledger JSON. `offer` is what it reads first."""
        made = []

        def send(client, tx, wallet):
            made.append(tx.to_xrpl())
            return {"hash": BATCH, "tx_json": dict(made[0], Fee="10"),
                    "meta": {"nftoken_id": NFT_ID, "offer_id": BATCH}}

        with mock.patch.object(tender, "send", send), \
                mock.patch.object(tender, "ask_patiently", lambda *_: {"node": offer}):
            action(None, *args, **options)
        return made[0]

    def test_a_tender_is_burnable_and_not_transferable(self):
        tx = self.sent(tender.tender_load, BROKER, CARRIER.address, ROOT, accept_by=900000000)
        self.assertEqual(tx["Flags"], 1)        # burnable. The transferable flag is 8.
        self.assertEqual((tx["Amount"], tx["Destination"], tx["Expiration"]),
                         ("0", CARRIER.address, 900000000))
        self.assertEqual(bytes.fromhex(tx["URI"]).decode(), "xrpl-logistics/v1/tender/" + ROOT)

    def test_taking_back_and_burning(self):
        bid = self.sent(tender.offer_to_take_back, BROKER, NFT_ID, CARRIER.address)
        self.assertEqual((bid["Owner"], bid["Amount"], bid.get("Flags", 0)),
                         (CARRIER.address, "1", 0))
        self.assertEqual(self.sent(tender.give_back, CARRIER, BATCH, offer={
            "NFTokenID": NFT_ID, "Amount": "1"})["NFTokenBuyOffer"], BATCH)
        cancel = self.sent(tender.burn_tender, BROKER, NFT_ID, CARRIER.address)
        self.assertEqual((cancel["Account"], cancel["Owner"]), (BROKER.address, CARRIER.address))
        self.assertNotIn("Owner", self.sent(tender.burn_tender, CARRIER, NFT_ID, CARRIER.address))

    def test_an_offer_is_read_before_it_is_accepted(self):
        free = {"NFTokenID": NFT_ID, "Amount": "0"}
        self.assertEqual(self.sent(tender.accept_tender, CARRIER, BATCH, offer=free)[
            "NFTokenSellOffer"], BATCH)
        for price in ("5000000", {"currency": "USD", "issuer": BROKER.address, "value": "1"}):
            with self.assertRaisesRegex(ValueError, "price"):
                self.sent(tender.accept_tender, CARRIER, BATCH, offer=dict(free, Amount=price))
        for flags in ("0008", "0009", "0000"):      # some other NFT the holder owns
            with self.assertRaisesRegex(ValueError, "not a tender"):
                self.sent(tender.give_back, CARRIER, BATCH, offer={
                    "NFTokenID": flags + NFT_ID[4:], "Amount": "1"})

    def test_only_test_networks(self):
        elsewhere = JsonRpcClient("https://example.invalid")
        with self.assertRaises(SystemExit):
            tender.tender_load(elsewhere, BROKER, CARRIER.address, ROOT)
        with self.assertRaises(SystemExit):
            tender.find_tender(elsewhere, CARRIER.address, NFT_ID)


class FindTest(unittest.TestCase):

    def find(self, *pages):
        asked = []

        def ask(client, request, not_yet):
            asked.append((request.ledger_index, request.marker))
            return pages[len(asked) - 1]

        with mock.patch.object(tender, "ask_patiently", ask):
            return tender.find_tender(None, CARRIER.address, NFT_ID), asked

    def test_every_page_is_read_from_one_ledger(self):
        nft = {"NFTokenID": NFT_ID}
        first = {"validated": True, "ledger_index": 9, "marker": "M", "account_nfts": [
            {"NFTokenID": "00" * 32}]}
        last = {"validated": True, "ledger_index": 9, "account_nfts": [nft]}
        self.assertEqual(self.find(first, last), ((nft, 9), [("validated", None), (9, "M")]))
        self.assertEqual(self.find(first, dict(last, account_nfts=[]))[0], (None, 9))

    def test_an_open_ledger_is_not_an_answer(self):
        with self.assertRaises(LookupError):
            self.find({"validated": False, "account_nfts": [{"NFTokenID": NFT_ID}]})


class PickupTest(unittest.TestCase):
    """check_pickup, against a pretend ledger where the carrier holds a good tender."""

    def setUp(self):
        self.now = net.ripple_now()
        self.nft = {"NFTokenID": NFT_ID, "Issuer": BROKER.address, "Flags": 1,
                    "URI": tender.tender_uri(ROOT)}
        self.holder = CARRIER.address
        self.ledger = {}
        self.cosign()
        self.facts = {"broker": BROKER.address, "carrier": CARRIER.address, "ref": REF,
                      "challenge": CODE, "answer": tender.answer_challenge(CARRIER, ROOT, CODE)}

    def cosign(self, signers=(BROKER, CARRIER), root=ROOT, kind="tender", ref=REF):
        """Put a co-signed Batch on the pretend ledger."""
        raws = [dict(AccountSet(account=wallet.address, sequence=11, memos=[
            stamp.build_memo(root, kind, ref)]).to_xrpl(), Fee="0", SigningPubKey="",
            Flags=handoff.TF_INNER_BATCH_TXN) for wallet in signers]
        outer = {"TransactionType": "Batch", "Account": signers[0].address, "Fee": "50",
                 "Flags": int(BatchFlag.TF_ALL_OR_NOTHING),
                 "RawTransactions": [{"RawTransaction": raw} for raw in raws]}
        self.ledger = {tx_hash: {
            "hash": tx_hash, "tx_json": dict(tx, date=self.now), "ledger_index": 9,
            "validated": True, "meta": {"TransactionResult": "tesSUCCESS", **meta}}
            for tx_hash, tx, meta in [(BATCH, outer, {})] + [
                (net.tx_id(raw), raw, {"ParentBatchID": BATCH}) for raw in raws]}

    def check(self, root=ROOT, cosign_hash=BATCH, **changed):
        def fetch(client, tx_hash):
            if tx_hash not in self.ledger:
                raise LookupError("txnNotFound")
            return self.ledger[tx_hash]

        def nfts(client, request, not_yet):
            held = [self.nft] if request.account == self.holder else []
            return {"validated": True, "ledger_index": 9, "account_nfts": held}

        def clock(client, ledger_index="validated"):
            return self.now

        with mock.patch.object(net, "fetch_tx", fetch), \
                mock.patch.object(handoff, "fetch_tx", fetch), \
                mock.patch.object(handoff, "ledger_time", clock), \
                mock.patch.object(handoff, "ask_patiently", lambda *_: {"account_data": {}}), \
                mock.patch.object(handoff, "network_of", lambda _: "testnet"), \
                mock.patch.object(tender, "ledger_time", clock), \
                mock.patch.object(tender, "ask_patiently", nfts):
            facts = dict(self.facts, **changed)
            run = facts.pop("run", tender.check_pickup)
            return run("client", NFT_ID, cosign_hash, root, **facts)

    def refused(self, why, **changed):
        verdict = self.check(**changed)
        self.assertFalse(verdict)
        self.assertIn(why, verdict.reason)

    def test_the_hired_carrier_passes(self):
        verdict = self.check()
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["carrier"], CARRIER.address)

    def test_another_account_is_refused(self):
        theirs = tender.answer_challenge(OUTSIDER, ROOT, CODE)
        self.refused("does not hold", carrier=OUTSIDER.address, answer=theirs)
        self.refused("another account", answer=theirs)
        posing = Wallet(OUTSIDER.public_key, OUTSIDER.private_key, master_address=CARRIER.address)
        self.refused("neither", answer=tender.answer_challenge(posing, ROOT, CODE))

    def test_the_answer_is_fresh_and_for_this_load(self):
        self.refused("the ref is", challenge="dock-2")
        self.refused("another load", answer=tender.answer_challenge(CARRIER, "cd" * 32, CODE))
        self.refused("expired", answer=tender.answer_challenge(CARRIER, ROOT, CODE, -5))
        self.refused("signed for network 2", answer=tender.answer_challenge(
            CARRIER, ROOT, CODE, network="devnet"))
        self.refused("the kind is", answer=handoff.sign_detached(
            CARRIER, ROOT, "tender", [CARRIER.address], self.now + 300, CODE))
        self.refused("not answered", answer=None)

    def test_a_tender_that_is_gone_is_refused(self):
        self.holder = None                      # cancelled, burned or given back
        self.refused("does not hold")

    def test_an_nft_that_is_not_this_tender_is_refused(self):
        for change, why in (({"Issuer": OUTSIDER.address}, "issued by"),
                            ({"Flags": 1 | 8}, "not minted as a tender"),       # transferable
                            ({"Flags": 1 | 16}, "not minted as a tender"),      # changeable URI
                            ({"Flags": 0}, "not minted as a tender"),           # no cancelling
                            ({"URI": tender.tender_uri("cd" * 32)}, "different rate"),
                            ({"URI": None}, "different rate")):
            with mock.patch.dict(self.nft, change):
                self.refused(why)

    def test_the_rate_confirmation_is_bound(self):
        for options, why in (({"kind": "pickup"}, "the kind is"), ({"ref": "load-2"}, "the ref is"),
                             ({"root": "cd" * 32}, "different root"),
                             ({"signers": (BROKER, OUTSIDER)}, "not signed by"),
                             ({"signers": (OUTSIDER, CARRIER)}, "not signed by"),
                             ({"signers": (BROKER, CARRIER, OUTSIDER)}, "also signed by")):
            self.cosign(**options)
            self.refused(why)
        self.refused("not found", cosign_hash="12" * 32)
        self.refused("not found", cosign_hash=None)

    def test_an_old_ledger_is_refused(self):
        with mock.patch.object(tender, "ripple_now", lambda: self.now + 61):
            self.refused("61 seconds apart")

    def test_no_answer_from_the_server_is_a_refusal(self):
        with mock.patch.object(tender, "find_tender", side_effect=LookupError("actNotFound")):
            self.refused("actNotFound")

    def test_ref_and_challenge_cannot_be_left_out(self):
        for missing in ("ref", "challenge"):
            with self.assertRaises(ValueError):
                self.check(**{missing: None})
        self.refused("32-byte", root="not a root")


class AgentTest(PickupTest):
    """A dispatcher signed the rate confirmation for the carrier."""

    def setUp(self):
        super().setUp()
        self.cosign(signers=(BROKER, DESK))
        self.listed = Verdict(True, "listed", {"close_time_iso": "then"})
        self.asked = []

        def roster(client, carrier, account, shown, ledger_index=None, kind=None):
            self.asked.append((carrier, account, shown, ledger_index, kind))
            return self.listed
        patch = mock.patch.object(tender, "verify_on_roster", roster)
        patch.start()
        self.addCleanup(patch.stop)
        self.facts.update(agent=DESK.address, agent_shown={"fields": []})

    def test_the_hired_carrier_passes(self):
        verdict = self.check()
        self.assertTrue(verdict, verdict.reason)
        self.assertIn("listed agent", verdict.reason)
        # Judged by the roster in the ledger of the co-sign, for kind "tender".
        self.assertEqual(self.asked, [(CARRIER.address, DESK.address, {"fields": []}, 9, "tender")])

    def test_an_agent_the_carrier_did_not_list_is_refused(self):
        self.listed = Verdict(False, "may not sign a record of kind 'tender'")
        self.refused("had not listed for it")
        self.listed = Verdict(True, "listed", {})
        self.refused("not signed by", agent=OUTSIDER.address)
        self.refused("not signed by", agent=None)       # the carrier itself did not sign

    def test_the_rate_confirmation_is_bound(self):
        self.cosign(signers=(BROKER, DESK, CARRIER))
        self.refused("also signed by")


class TruckTest(PickupTest):
    """check_truck: the carrier, and then the driver and the truck at the door."""

    def setUp(self):
        super().setUp()
        self.packet = Packet({"carrier": "Example Carrier LLC", "usdot": "0000000",
                              "trailer_number": "TRL-0001", "rate": "1850.00"})
        root = self.packet.root()
        self.nft["URI"] = tender.tender_uri(root)
        self.cosign(root=root)
        self.listed = Verdict(True, "listed", {"close_time_iso": "then"})
        patch = mock.patch.object(tender, "verify_on_roster", lambda *_, **__: self.listed)
        patch.start()
        self.addCleanup(patch.stop)
        self.root = root
        self.facts.update(
            run=tender.check_truck, answer=tender.answer_challenge(CARRIER, root, CODE),
            driver=DRIVER.address, driver_answer=tender.answer_challenge(DRIVER, root, CODE),
            driver_shown={"fields": []}, seen={"usdot": "0000000", "trailer_number": "TRL-0001"},
            shown=self.packet.disclose(["usdot", "trailer_number"]))

    def check(self, root=None, cosign_hash=BATCH, **changed):
        return super().check(root or self.root, cosign_hash, **changed)

    def test_the_hired_carrier_passes(self):
        verdict = self.check()
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["matched"], ["trailer_number", "usdot"])
        self.assertNotIn("1850.00", str(self.facts["shown"]))      # the dock never sees the rate

    def test_the_driver_must_answer_the_same_code(self):
        self.refused("did not answer", driver_answer=None)
        self.refused("did not answer",
                     driver_answer=tender.answer_challenge(DRIVER, self.root, "dock-2"))
        self.refused("another key",
                     driver_answer=tender.answer_challenge(OUTSIDER, self.root, CODE))
        self.refused("another key", driver_answer=tender.answer_challenge(DRIVER, "cd" * 32, CODE))

    def test_the_driver_must_be_on_the_carriers_roster(self):
        self.listed = Verdict(False, "not proven to be on the roster")
        self.refused("the driver: not proven")

    def test_the_truck_must_match_the_rate_confirmation(self):
        self.refused("says '0000000'", seen={"usdot": "1111111"})
        self.refused("not shown to name a vin", seen={"vin": "TESTVIN0000000000"})
        self.refused("rate confirmation fields",
                     shown=Packet({"usdot": "0000000"}).disclose(["usdot"]))
        with self.assertRaises(ValueError):
            self.check(seen={})

    def test_letters_after_the_usdot_number_do_not_turn_a_truck_away(self):
        for agreed, door, same in (("0000012C", "0000012", True), ("0000012", "0000012CF", True),
                                   ("0000012C", "0000013", False), ("0000012C", None, False),
                                   ("Example", "Example", True), ("Example", "0000012", False)):
            with self.subTest(agreed=agreed, door=door):
                self.assertEqual(tender._same("usdot", agreed, door), same)
        self.assertFalse(tender._same("trailer_number", "0000012C", "0000012"))
        self.assertTrue(self.check(seen={"usdot": "0000000C"}))

    def test_a_carrier_that_fails_the_first_check_is_not_asked_more(self):
        self.holder = None
        self.refused("does not hold")

    # The parent's cases build their answers for another root. check_pickup covers them.
    test_another_account_is_refused = None
    test_the_answer_is_fresh_and_for_this_load = None
    test_an_nft_that_is_not_this_tender_is_refused = None
    test_the_rate_confirmation_is_bound = None
    test_ref_and_challenge_cannot_be_left_out = None


if __name__ == "__main__":
    unittest.main()
