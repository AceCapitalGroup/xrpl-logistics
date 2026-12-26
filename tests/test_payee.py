"""
Offline tests for the payee-change lock. No network: histories are made up
here, in the shape net.account_history() returns, and played back.
"""
import unittest

from xrpl.models.transactions import AccountSet, Batch, Memo, Payment
from xrpl.wallet import Wallet

from xrpl_logistics import payee
from xrpl_logistics.handoff import TF_INNER_BATCH_TXN
from xrpl_logistics.stamp import build_memo

LOCK = Wallet.create().address
A, B, C, D = sorted(Wallet.create().address for _ in range(4))
OUTSIDER = Wallet.create().address
WAIT = 100
R1, R2, R3 = "11" * 32, "22" * 32, "33" * 32


def memos(root):
    """An objection's memo, as ledger JSON."""
    return AccountSet(account=LOCK, memos=[build_memo(root, payee.OBJECTION)]).to_xrpl()["Memos"]


class History:
    """A made-up history of one lock account. Times are seconds, one ledger a second."""

    def __init__(self):
        self.entries, self.count = [], 0

    def add(self, when, tx, signers=None, parent=None, result="tesSUCCESS", index=0):
        self.count += 1
        tx = dict(tx, date=when)
        tx.setdefault("Account", LOCK)
        if signers:
            tx["Signers"] = [{"Signer": {"Account": key}} for key in signers]
            tx["SigningPubKey"] = ""
        meta = {"TransactionResult": result, "TransactionIndex": index}
        if parent:
            meta["ParentBatchID"] = parent
            tx["Flags"] = TF_INNER_BATCH_TXN
        entry = {"hash": f"{self.count:064X}", "ledger_index": when, "tx_json": tx, "meta": meta,
                 "validated": True}
        self.entries.append(entry)
        return entry["hash"]

    def cred(self, kind, which, root=None):
        tx = {"TransactionType": kind, "Subject": LOCK,
              "CredentialType": payee._hex(payee.TYPES[which])}
        if kind == "CredentialCreate":
            tx["URI"] = payee.payee_uri(root)
        else:
            tx["Issuer"] = LOCK
        return tx

    def keys(self, when, keys, signers=None, quorum=2):
        return self.add(when, {"TransactionType": "SignerListSet", "SignerQuorum": quorum,
                               "SignerEntries": [{"SignerEntry": {"Account": key,
                                                                  "SignerWeight": 1}}
                                                 for key in keys]}, signers)

    def open(self, when=10, root=R1, keys=(A, B, C)):
        self.add(when, self.cred("CredentialCreate", payee.PAYEE, root))
        self.keys(when + 1, keys)
        self.add(when + 2, {"TransactionType": "AccountSet", "SetFlag": 4})
        return self

    def announce(self, when, root, signers=(A, B)):
        return self.add(when, self.cred("CredentialCreate", payee.NEXT, root), signers)

    def swap(self, when, root, signers=(A, B)):
        outer = self.add(when, {"TransactionType": "Batch"}, signers)
        self.add(when, self.cred("CredentialDelete", payee.PAYEE), parent=outer, index=1)
        self.add(when, self.cred("CredentialCreate", payee.PAYEE, root), parent=outer, index=2)
        self.add(when, self.cred("CredentialDelete", payee.NEXT), parent=outer, index=3)

    def objection(self, when, by, root, **changed):
        tx = {"TransactionType": "Payment", "Account": by, "Destination": LOCK, "Amount": "1",
              "Memos": memos(root)}
        tx.update(changed)
        return self.add(when, tx)

    def play(self, wait=WAIT):
        return payee.replay(self.entries, LOCK, wait)


class Replay(unittest.TestCase):
    def test_set_up(self):
        state = History().open().play()
        self.assertEqual(state["opened_at"], 12)
        self.assertEqual(state["keys"], [A, B, C])
        self.assertEqual((state["payee"]["root"], state["payee"]["how"]), (R1, "set up"))
        self.assertIsNone(state["payee"]["problem"])
        self.assertIsNone(state["problem"])
        self.assertIsNone(state["pending"])

    def test_details_replaced_before_the_lock_is_opened_are_set_up_too(self):
        h = History()
        h.add(5, h.cred("CredentialCreate", payee.PAYEE, R2))
        h.add(6, h.cred("CredentialDelete", payee.PAYEE))
        state = h.open().play()
        self.assertEqual((state["payee"]["root"], state["payee"]["problem"]), (R1, None))

    def test_change_after_the_wait(self):
        h = History().open()
        h.announce(200, R2)
        pending = h.play()["pending"]
        self.assertEqual((pending["root"], pending["ripe_at"], pending["unanimous"]),
                         (R2, 300, False))
        h.swap(300, R2)
        state = h.play()
        self.assertEqual((state["payee"]["root"], state["payee"]["how"]), (R2, "changed"))
        self.assertIsNone(state["payee"]["problem"])
        self.assertEqual(state["payee"]["signed_by"], [A, B])
        self.assertIsNone(state["pending"])

    def test_swap_one_second_early(self):
        h = History().open()
        h.announce(200, R2)
        h.swap(299, R2)
        self.assertIn("1 seconds before the wait", h.play()["payee"]["problem"])

    def test_a_longer_wait_refuses_what_a_shorter_one_takes(self):
        h = History().open()
        h.announce(200, R2)
        h.swap(300, R2)
        self.assertIsNone(h.play(100)["payee"]["problem"])
        self.assertIsNotNone(h.play(101)["payee"]["problem"])

    def test_swap_without_an_announcement(self):
        h = History().open()
        h.swap(500, R2)
        self.assertIn("without being announced", h.play()["payee"]["problem"])

    def test_swap_to_other_details_than_announced(self):
        h = History().open()
        h.announce(200, R2)
        h.swap(400, R3)
        self.assertIn("without being announced", h.play()["payee"]["problem"])

    def test_plain_delete_and_create_by_two_keys(self):
        h = History().open()
        h.add(400, h.cred("CredentialDelete", payee.PAYEE), (A, B))
        self.assertIsNone(h.play()["payee"])
        h.add(401, h.cred("CredentialCreate", payee.PAYEE, R2), (A, B))
        self.assertIn("without being announced", h.play()["payee"]["problem"])

    def test_announcement_deleted_before_the_new_payee_is_made(self):
        h = History().open()
        h.announce(200, R2)
        h.add(400, h.cred("CredentialDelete", payee.NEXT), (A, B))
        h.add(401, h.cred("CredentialDelete", payee.PAYEE), (A, B))
        h.add(402, h.cred("CredentialCreate", payee.PAYEE, R2), (A, B))
        self.assertIsNotNone(h.play()["payee"]["problem"])

    def test_objection_starts_the_wait_again(self):
        h = History().open()
        h.announce(200, R2)
        h.objection(250, C, R2)
        self.assertEqual(h.play()["pending"]["ripe_at"], 350)
        early, late = History().open(), History().open()
        for other, when in ((early, 349), (late, 350)):
            other.announce(200, R2)
            other.objection(250, C, R2)
            other.swap(when, R2)
        self.assertIn("after an objection", early.play()["payee"]["problem"])
        self.assertIsNone(late.play()["payee"]["problem"])
        self.assertEqual(late.play()["payee"]["objections"], 1)

    def test_objections_that_do_not_count(self):
        for name, make in {
            "an outsider": lambda h: h.objection(250, OUTSIDER, R2),
            "another root": lambda h: h.objection(250, C, R3),
            "a delegate": lambda h: h.objection(250, C, R2, Delegate=OUTSIDER),
            "a failed payment": lambda h: h.add(250, {
                "TransactionType": "Payment", "Account": C, "Destination": LOCK,
                "Memos": memos(R2)}, result="tecUNFUNDED"),
            "before the announcement": lambda h: None,
        }.items():
            with self.subTest(name):
                h = History().open()
                if name == "before the announcement":
                    h.objection(150, C, R2)
                h.announce(200, R2)
                make(h)
                self.assertEqual(h.play()["pending"]["objections"], [])

    def test_all_three_keys_skip_the_wait(self):
        h = History().open()
        h.announce(200, R2, (A, B, C))
        self.assertTrue(h.play()["pending"]["unanimous"])
        self.assertEqual(h.play()["pending"]["ripe_at"], 200)
        h.swap(201, R2)
        self.assertIsNone(h.play()["payee"]["problem"])

    def test_all_three_keys_and_an_objection_after_all(self):
        h = History().open()
        h.announce(200, R2, (A, B, C))
        h.objection(210, C, R2)
        h.swap(220, R2)
        self.assertIn("after an objection", h.play()["payee"]["problem"])

    def test_new_keys_cannot_announce_for_one_wait(self):
        h = History().open()
        h.keys(500, (A, B, D), (A, B))
        h.announce(599, R2, (A, B, D))          # even all three of the new keys
        self.assertIsNone(h.play()["pending"]["ripe_at"])
        h.swap(900, R2)
        self.assertIn("after the keys were changed", h.play()["payee"]["problem"])

    def test_new_keys_after_one_wait(self):
        h = History().open()
        h.keys(500, (A, B, D), (A, B))
        h.announce(600, R2)
        h.swap(700, R2)
        state = h.play()
        self.assertIsNone(state["payee"]["problem"])
        self.assertEqual((state["keys"], state["keys_since"]), ([A, B, D], 500))

    def test_keys_changed_after_the_announcement(self):
        h = History().open()
        h.announce(200, R2)
        h.keys(250, (A, B, D), (A, B))
        h.swap(400, R2)
        self.assertIsNotNone(h.play()["payee"]["problem"])

    def test_a_key_taken_off_the_list_can_no_longer_object(self):
        h = History().open()
        h.keys(500, (A, B, D), (A, B))
        h.announce(600, R2)
        h.objection(650, C, R2)
        self.assertEqual(h.play()["pending"]["objections"], [])
        h.objection(660, D, R2)
        self.assertEqual(len(h.play()["pending"]["objections"]), 1)

    def test_the_first_announcement_needs_a_wait_after_set_up(self):
        h = History().open()
        h.announce(50, R2)
        self.assertIsNone(h.play()["pending"]["ripe_at"])

    def test_things_that_break_the_lock_for_good(self):
        cases = {
            "master key back on": {"TransactionType": "AccountSet", "ClearFlag": 4},
            "regular key": {"TransactionType": "SetRegularKey", "RegularKey": OUTSIDER},
            "delegate": {"TransactionType": "DelegateSet", "Authorize": OUTSIDER},
        }
        for name, tx in cases.items():
            with self.subTest(name):
                h = History().open()
                h.add(300, tx, (A, B))
                self.assertIsNotNone(h.play()["problem"])

    def test_one_key_alone_after_the_lock_is_opened(self):
        h = History().open()
        h.add(300, h.cred("CredentialCreate", payee.NEXT, R2))
        self.assertIn("two keys did not sign", h.play()["problem"])

    def test_a_delegate_or_another_accounts_batch(self):
        h = History().open()
        h.add(300, dict(h.cred("CredentialCreate", payee.NEXT, R2), Delegate=OUTSIDER), (A, B))
        self.assertIsNotNone(h.play()["problem"])
        h = History().open()
        outer = h.add(300, {"TransactionType": "Batch", "Account": OUTSIDER}, (A, B))
        h.add(300, h.cred("CredentialCreate", payee.NEXT, R2), parent=outer, index=1)
        self.assertIsNotNone(h.play()["problem"])

    def test_inner_transaction_that_names_a_batch_in_another_ledger(self):
        h = History().open()
        outer = h.add(300, {"TransactionType": "Batch"}, (A, B))
        h.add(301, h.cred("CredentialCreate", payee.NEXT, R2), parent=outer)
        self.assertIsNotNone(h.play()["problem"])

    def test_what_has_nothing_to_do_with_the_lock_is_ignored(self):
        h = History().open()
        h.add(300, {"TransactionType": "AccountSet"})                   # a plain stamp
        h.add(301, {"TransactionType": "Payment", "Destination": OUTSIDER})
        h.add(302, {"TransactionType": "CredentialCreate", "Account": OUTSIDER, "Subject": LOCK,
                    "CredentialType": payee._hex(payee.TYPES[payee.PAYEE]),
                    "URI": payee.payee_uri(R3)})
        h.add(303, dict(h.cred("CredentialCreate", payee.NEXT, R3)), result="tecDUPLICATE")
        state = h.play()
        self.assertIsNone(state["problem"])
        self.assertEqual(state["payee"]["root"], R1)
        self.assertIsNone(state["pending"])

    def test_a_signer_list_that_is_not_two_of_three(self):
        h = History().open()
        h.keys(300, (A, B, D), (A, B), quorum=1)
        state = h.play()
        self.assertIsNone(state["keys"])
        self.assertIsNotNone(state["problem"])

    def test_order_within_a_ledger_follows_the_transaction_index(self):
        h = History().open()
        h.announce(200, R2)
        h.swap(300, R2)
        h.entries.reverse()
        self.assertIsNone(h.play()["payee"]["problem"])

    def test_settings_that_keep_an_objection_out_end_the_lock(self):
        cases = {
            "deposit authorization on": {"SetFlag": 9},
            "deposit authorization off again": {"ClearFlag": 9},
            "destination tag required": {"SetFlag": 1},
            "the same, as a transaction flag": {"Flags": 0x00010000},
        }
        for name, change in cases.items():
            with self.subTest(name):
                h = History().open()
                h.add(300, dict({"TransactionType": "AccountSet"}, **change), (A, B))
                self.assertIn("a setting of the account was changed", h.play()["problem"])

    def test_the_whole_route_with_objections_shut_out(self):
        h = History().open()
        h.add(150, {"TransactionType": "AccountSet", "SetFlag": 9}, (A, B))
        h.announce(200, R2)
        h.swap(300, R2)
        h.add(301, {"TransactionType": "AccountSet", "ClearFlag": 9}, (A, B))
        self.assertIsNotNone(h.play()["problem"])

    def test_settings_before_the_lock_is_opened_are_left_to_the_state_check(self):
        h = History()
        h.add(5, {"TransactionType": "AccountSet", "SetFlag": 9})
        self.assertIsNone(h.open().play()["problem"])

    def test_replaced_keys_are_never_all_three(self):
        early, late = History().open(), History().open()
        for other, when in ((early, 601), (late, 700)):
            other.keys(500, (A, B, D), (A, B))
            other.announce(600, R2, (A, B, D))
            other.swap(when, R2, (A, D))
        self.assertFalse(early.play()["payee"]["problem"] is None)
        self.assertIsNone(late.play()["payee"]["problem"])
        h = History().open()
        h.keys(500, (A, B, C), (A, B))              # even the same three, set again
        h.announce(600, R2, (A, B, C))
        self.assertFalse(h.play()["pending"]["unanimous"])

    def test_an_announcement_with_an_end_date_never_counts(self):
        h = History().open()
        h.add(200, dict(h.cred("CredentialCreate", payee.NEXT, R2), Expiration=212), (A, B))
        pending = h.play()["pending"]
        self.assertEqual((pending["root"], pending["ripe_at"]), (None, 200 + WAIT))
        h.swap(400, R2)
        self.assertIn("without being announced", h.play()["payee"]["problem"])

    def test_an_outsider_deletes_an_expired_credential(self):
        for which, name in ((payee.NEXT, "pending"), (payee.PAYEE, "payee")):
            with self.subTest(which):
                h = History().open()
                h.announce(200, R2)
                h.add(250, dict(h.cred("CredentialDelete", which), Account=OUTSIDER))
                self.assertIsNone(h.play()[name])
        h = History().open()
        h.announce(200, R2)
        h.add(250, dict(h.cred("CredentialDelete", payee.NEXT), Account=OUTSIDER))
        h.add(300, h.cred("CredentialDelete", payee.PAYEE), (A, B))
        h.add(301, h.cred("CredentialCreate", payee.PAYEE, R2), (A, B))
        self.assertIn("without being announced", h.play()["payee"]["problem"])

    def test_one_needed_of_three_ends_the_lock(self):
        h = History().open()
        h.keys(300, (A, B, C), (A, B), quorum=1)
        self.assertIn("other than 3 with 2 needed", h.play()["problem"])
        h.keys(900, (A, B, C), (A,))
        self.assertIsNotNone(h.play()["problem"])

    def test_one_signature_on_a_list_is_not_two_keys(self):
        h = History().open()
        h.announce(300, R2, (A,))
        self.assertIn("two keys did not sign", h.play()["problem"])

    def test_withdrawn(self):
        h = History().open()
        h.announce(200, R2)
        h.add(220, h.cred("CredentialDelete", payee.NEXT), (A, B))
        state = h.play()
        self.assertIsNone(state["pending"])
        self.assertEqual(state["payee"]["root"], R1)

    def test_bad_arguments(self):
        for wait in (0, -5, 1.5, "60", True):
            with self.assertRaises(ValueError):
                payee.replay([], LOCK, wait)
        with self.assertRaises(ValueError):
            payee.replay([], "not an address", WAIT)


class Small(unittest.TestCase):
    def test_uri_round_trip(self):
        self.assertEqual(payee.uri_root(payee.payee_uri(R1)), R1)
        self.assertEqual(payee.uri_root(payee.payee_uri(bytes.fromhex(R1))), R1)
        for bad in (None, "", "zz", payee._hex("xrpl-logistics/v1/payee/" + "g" * 64),
                    payee._hex("xrpl-logistics/v1/payee/" + R1 + "00"),
                    payee._hex("xrpl-logistics/v1/evidence/" + R1)):
            self.assertIsNone(payee.uri_root(bad))

    def test_details(self):
        fields = {"pay_to": "Example Carrier LLC", "bank": "Example Bank",
                  "routing_number": "000000000", "account_number": "0000000000"}
        one, two = payee.make_details(fields), payee.make_details(fields)
        self.assertNotEqual(one.root(), two.root())                     # fresh salts
        for bad in ({}, {"pay_to": ""}, {"pay_to": 5}, {"bank": "x"}, None):
            with self.assertRaises(ValueError):
                payee.make_details(bad)

    def test_keys(self):
        with self.assertRaises(ValueError):
            payee._check_keys(LOCK, [A, B])
        with self.assertRaises(ValueError):
            payee._check_keys(LOCK, [A, B, B])
        with self.assertRaises(ValueError):
            payee._check_keys(LOCK, [A, B, LOCK])
        self.assertEqual(payee._check_keys(LOCK, [A, B, C]), [A, B, C])


def filled(tx, sequence=50, fee="30", last=1000):
    """A proposal as propose_*() would hand it over, without asking a server."""
    d = tx.to_dict()
    d.update(sequence=sequence, fee=fee, last_ledger_sequence=last, signing_pub_key="")
    return type(tx).from_dict(d)


def swap(root=R2, sequence=50, last=1000, **outer):
    d = Batch(account=LOCK, flags=payee.BatchFlag.TF_ALL_OR_NOTHING, sequence=sequence,
              raw_transactions=payee._swap_inner(LOCK, root, sequence + 1, last)).to_dict()
    d.update(fee="70", last_ledger_sequence=last, signing_pub_key="", **outer)
    return d


class Proposals(unittest.TestCase):
    def check(self, tx, action, **more):
        return payee.check_proposal(tx, LOCK, action, **more)

    def test_each_action_passes_as_itself(self):
        self.assertTrue(self.check(filled(payee._create(LOCK, payee.NEXT, R2)), "change",
                                   new_root=R2))
        self.assertTrue(self.check(filled(payee._delete(LOCK, payee.NEXT)), "withdraw"))
        self.assertTrue(self.check(filled(payee._signer_list(LOCK, [A, B, D])), "keys",
                                   keys=[A, B, D]))
        self.assertTrue(self.check(Batch.from_dict(swap()), "swap", new_root=R2))

    def test_keys_in_any_order(self):
        self.assertTrue(self.check(filled(payee._signer_list(LOCK, [D, A, B])), "keys",
                                   keys=[B, D, A]))

    def test_the_verdict_says_what_was_not_checked(self):
        self.assertIn("no wait", self.check(filled(payee._create(LOCK, payee.NEXT, R2)),
                                            "change", new_root=R2).reason)
        self.assertIn("NOT checked", self.check(Batch.from_dict(swap()), "swap",
                                                new_root=R2).reason)
        with self.assertRaises(ValueError):         # a client, and no wait named
            payee.check_proposal(Batch.from_dict(swap()), LOCK, "swap", new_root=R2,
                                 client=object())

    def test_and_as_nothing_else(self):
        change = filled(payee._create(LOCK, payee.NEXT, R2))
        self.assertFalse(self.check(change, "change", new_root=R3))
        self.assertFalse(self.check(change, "withdraw"))
        self.assertFalse(self.check(filled(payee._create(LOCK, payee.PAYEE, R2)), "change",
                                    new_root=R2))
        self.assertFalse(self.check(filled(payee._delete(LOCK, payee.PAYEE)), "withdraw"))
        self.assertFalse(self.check(filled(payee._signer_list(LOCK, [A, B, D])), "keys",
                                    keys=[A, B, C]))
        self.assertFalse(self.check(filled(payee._create(OUTSIDER, payee.NEXT, R2)), "change",
                                    new_root=R2))

    def test_extras(self):
        base = payee._create(LOCK, payee.NEXT, R2).to_dict()
        memo = Memo(memo_data="AB")
        self.assertFalse(self.check(filled(type(payee._create(LOCK, payee.NEXT, R2)).from_dict(
            dict(base, memos=[memo]))), "change", new_root=R2))
        self.assertFalse(self.check(filled(type(payee._create(LOCK, payee.NEXT, R2)).from_dict(
            dict(base, expiration=900000000))), "change", new_root=R2))
        self.assertFalse(self.check(filled(payee._create(LOCK, payee.NEXT, R2), fee="5001"),
                                    "change", new_root=R2))
        no_end = payee._create(LOCK, payee.NEXT, R2).to_dict()
        no_end.update(sequence=5, fee="30")
        self.assertFalse(self.check(type(payee._create(LOCK, payee.NEXT, R2)).from_dict(no_end),
                                    "change", new_root=R2))

    def test_swap_bent(self):
        self.assertFalse(self.check(Batch.from_dict(swap()), "swap", new_root=R3))
        hidden = swap()
        hidden["raw_transactions"].append({"raw_transaction": Payment(
            account=LOCK, destination=OUTSIDER, amount="5000000", sequence=54, fee="0",
            signing_pub_key="", flags=TF_INNER_BATCH_TXN, last_ledger_sequence=1000).to_dict()})
        self.assertFalse(self.check(Batch.from_dict(hidden), "swap", new_root=R2))
        gap = swap()
        gap["raw_transactions"][2]["raw_transaction"]["sequence"] += 1
        self.assertFalse(self.check(Batch.from_dict(gap), "swap", new_root=R2))
        endless = swap()
        del endless["raw_transactions"][1]["raw_transaction"]["last_ledger_sequence"]
        self.assertFalse(self.check(Batch.from_dict(endless), "swap", new_root=R2))
        independent = swap()
        independent["flags"] = payee.BatchFlag.TF_INDEPENDENT
        self.assertFalse(self.check(Batch.from_dict(independent), "swap", new_root=R2))
        self.assertFalse(self.check(Batch.from_dict(swap(memos=[Memo(memo_data="AB")])), "swap",
                                    new_root=R2))

    def test_say_what_was_asked(self):
        change = filled(payee._create(LOCK, payee.NEXT, R2))
        for action, more in (("change", {}), ("keys", {}), ("swap", {}), ("pay", {}),
                             ("keys", {"keys": [A, B]})):
            with self.assertRaises(ValueError):
                self.check(change, action, **more)


if __name__ == "__main__":
    unittest.main()
