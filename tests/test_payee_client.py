"""
Offline tests for the parts of payee.py that ask a server. No network: the
server is a pretend one that answers from a made-up history.

    python -m unittest discover -s tests

tests/test_payee.py plays histories back with no server at all. This file
covers what a payer and a key holder really call: check_payee, read_lock, and
check_proposal with a client.
"""
import hashlib
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.core import addresscodec  # noqa: E402
from xrpl.models.transactions import AccountSet, Batch, Payment  # noqa: E402
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import identity, net, payee, stamp  # noqa: E402

OWNER = Wallet.create()                         # the wallet that makes the lock
LOCK = OWNER.address
HOLDERS = sorted((Wallet.create() for _ in range(4)), key=lambda wallet: wallet.address)
A, B, C, D = (wallet.address for wallet in HOLDERS)
OUTSIDER = Wallet.create().address
WAIT = 100
R1, R2, R3 = "11" * 32, "22" * 32, "33" * 32

MASTER_OFF, DEST_TAG, DEPOSIT_AUTH = 0x00100000, 0x00020000, 0x01000000     # account flags
ACCEPTED = 0x00010000                                                       # credential flag
FIRST = 50                                      # the lock account's first sequence number


def type_hex(which):
    return payee.TYPES[which].encode("ascii").hex().upper()


def credential_id(which):
    """XLS-70: the ledger ID of a credential the lock issued to itself."""
    me = addresscodec.decode_classic_address(LOCK)
    return hashlib.sha512(b"\x00D" + me + me + bytes.fromhex(type_hex(which))
                          ).hexdigest()[:64].upper()


class Server:
    """
    A pretend testnet server that knows one lock account. Ledger n closes at
    second n. Every step changes both the history and the ledger's state, so
    the two agree until a test bends one of them.
    """
    url = net.NETWORKS["testnet"]["url"]

    def __init__(self, now=1000):
        self.now, self.entries, self.sequence = now, [], FIRST
        self.account = {"Account": LOCK, "Flags": 0, "OwnerCount": 0}
        self.credentials, self.objects = {}, []
        self.errors = {}                # request type -> the error code it answers
        self.unvalidated = set()        # request types answered from an open ledger
        self.oldest = 1                 # the first ledger of a range the server says it holds
        self.asked = []
        self.add(5, {"TransactionType": "Payment", "Account": OUTSIDER, "Destination": LOCK})
        self.entries[0]["meta"]["AffectedNodes"] = [{"CreatedNode": {
            "LedgerEntryType": "AccountRoot",
            "NewFields": {"Account": LOCK, "Sequence": FIRST}}}]

    # ------------------------------------------------------- making a history

    def add(self, when, tx, signers=None, parent=None, index=0):
        tx = dict(tx, date=when)
        tx.setdefault("Account", LOCK)
        if tx["Account"] == LOCK:
            tx["Sequence"], self.sequence = self.sequence, self.sequence + 1
        if signers:
            tx["Signers"] = [{"Signer": {"Account": key}} for key in signers]
        meta = {"TransactionResult": "tesSUCCESS", "TransactionIndex": index, "AffectedNodes": []}
        if parent:
            meta["ParentBatchID"], tx["Flags"] = parent, net.TF_INNER_BATCH_TXN
        self.entries.append({"hash": f"{len(self.entries) + 1:064X}", "ledger_index": when,
                             "tx_json": tx, "meta": meta, "validated": True})
        return self.entries[-1]["hash"]

    def create(self, when, which, root, *signed, **how):
        uri = payee.payee_uri(root)
        self.credentials[credential_id(which)] = {"LedgerEntryType": "Credential",
                                                  "Flags": ACCEPTED, "URI": uri}
        return self.add(when, {"TransactionType": "CredentialCreate", "Subject": LOCK,
                               "CredentialType": type_hex(which), "URI": uri}, *signed, **how)

    def delete(self, when, which, *signed, **how):
        self.credentials.pop(credential_id(which), None)
        return self.add(when, {"TransactionType": "CredentialDelete", "Subject": LOCK,
                               "Issuer": LOCK, "CredentialType": type_hex(which)}, *signed, **how)

    def set_keys(self, when, keys, *signed):
        entries = [{"SignerEntry": {"Account": key, "SignerWeight": 1}} for key in keys]
        self.objects = [item for item in self.objects if item["LedgerEntryType"] != "SignerList"]
        self.objects.append({"LedgerEntryType": "SignerList", "SignerQuorum": 2,
                             "SignerEntries": entries})
        self.add(when, {"TransactionType": "SignerListSet", "SignerQuorum": 2,
                        "SignerEntries": entries}, *signed)

    def open(self):
        self.create(10, payee.PAYEE, R1)
        self.set_keys(11, (A, B, C))
        self.account["Flags"] = MASTER_OFF
        self.add(12, {"TransactionType": "AccountSet", "SetFlag": 4})
        return self

    def announce(self, when, root, signers=(A, B)):
        self.create(when, payee.NEXT, root, signers)
        return self

    def swap(self, when, root, signers=(A, B)):
        outer = self.add(when, {"TransactionType": "Batch"}, signers)
        self.delete(when, payee.PAYEE, parent=outer, index=1)
        self.create(when, payee.PAYEE, root, parent=outer, index=2)
        self.delete(when, payee.NEXT, parent=outer, index=3)
        return self

    def objection(self, when, by, root):
        memos = AccountSet(account=by, memos=[stamp.build_memo(root, payee.OBJECTION)]).to_xrpl()
        self.add(when, {"TransactionType": "Payment", "Account": by, "Destination": LOCK,
                        "Amount": "1", "Memos": memos["Memos"]})
        return self

    # ------------------------------------------------------ answering requests

    def request(self, request):
        kind = type(request).__name__
        self.asked.append(request)
        code, result = self.errors.get(kind), {}
        if code is None:
            result = getattr(self, "answer_" + kind)(request)
            code = result.get("error")
        if code is not None:
            return SimpleNamespace(result={"error": code}, is_successful=lambda: False)
        result["validated"] = kind not in self.unvalidated
        return SimpleNamespace(result=result, is_successful=lambda: True)

    def answer_Ledger(self, request):
        index = self.now if request.ledger_index == "validated" else request.ledger_index
        return {"ledger_index": index, "ledger": {"close_time": index}}

    def answer_AccountInfo(self, request):
        return {"account_data": dict(self.account, Sequence=self.sequence)}

    def answer_AccountObjects(self, request):       # one object to a page
        at = request.marker or 0
        page = {"account_objects": self.objects[at:at + 1]}
        return dict(page, marker=at + 1) if at + 1 < len(self.objects) else page

    def answer_LedgerEntry(self, request):
        node = self.credentials.get(request.index)
        return {"error": "entryNotFound"} if node is None else {"node": node}

    def answer_AccountTx(self, request):
        first, last = request.ledger_index_min, request.ledger_index_max
        return {"transactions": [entry for entry in self.entries
                                 if max(first, 1) <= entry["ledger_index"] <= last],
                "ledger_index_min": max(first, self.oldest), "ledger_index_max": last}


class PretendServer(unittest.TestCase):

    def setUp(self):
        self.server, self.clock_off = Server().open(), 0
        for module, name, value in ((net, "LOOKUP_PAUSE", 0), (payee, "autofill", self.fill),
                                    (net, "ripple_now", self.clock),
                                    (identity, "ripple_now", self.clock)):
            patch = mock.patch.object(module, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def clock(self):
        return self.server.now + self.clock_off

    def fill(self, tx, client, signers_count=None):
        """Stands in for xrpl-py's autofill: the sequence number and the fee."""
        d = tx.to_dict()
        d.setdefault("sequence", self.server.sequence)
        return type(tx).from_dict(dict(d, fee=str(10 * (1 + signers_count)), signing_pub_key=""))

    def check(self, root=R1, wait=WAIT, **more):
        return payee.check_payee(self.server, LOCK, root, wait=wait, **more)

    def passes(self, verdict, *words):
        self.assertTrue(verdict.ok, verdict.reason)
        for word in words:
            self.assertIn(word, verdict.reason)

    def refused(self, verdict, *words):
        self.assertFalse(verdict.ok, verdict.reason)
        for word in words:
            self.assertIn(word, verdict.reason)


class PayerTest(PretendServer):
    """check_payee(), as the one who is about to pay runs it."""

    def test_the_details_the_lock_was_set_up_with(self):
        verdict = self.check()
        self.passes(verdict, "since the lock was set up")
        self.assertNotIn("announced", verdict.reason)
        self.assertNotIn("keys were changed", verdict.reason)
        self.assertEqual(verdict.details["keys"], [A, B, C])
        self.assertEqual((verdict.details["ledger_index"], verdict.details["closed"]),
                         (1000, 1000))
        self.assertFalse(verdict.details["keys_changed_in_the_last_wait"])

    def test_other_details_than_the_ones_on_the_ledger(self):
        self.refused(self.check(R3), "not the pay-to details on the ledger")

    def test_new_details_after_the_wait(self):
        self.server.announce(200, R2).swap(300, R2)
        self.passes(self.check(R2), f"announced {net.iso_time(200)} by 2 keys",
                    f"in force since {net.iso_time(300)}")
        self.refused(self.check(R1), "not the pay-to details on the ledger")

    def test_announced_details_are_not_in_force_so_keep_paying_the_old_ones(self):
        self.server.announce(950, R2)
        verdict = self.check(R2)
        self.refused(verdict, "announced, not in force", f"no sooner than {net.iso_time(1050)}",
                     "Keep paying the details on file")
        self.assertEqual(verdict.details["pending"]["root"], R2)

    def test_a_pass_mentions_a_change_that_is_announced(self):
        self.server.announce(950, R2)
        self.passes(self.check(R1),
                    f"A change was announced {net.iso_time(950)} and is not in force")

    def test_an_announcement_that_can_never_count_says_never(self):
        self.server.set_keys(900, (A, B, D), (A, B))
        self.server.announce(950, R2)
        self.refused(self.check(R2), "come into force never", "withdraw it",
                     "Keep paying the details on file")

    def test_a_pass_mentions_keys_changed_in_the_last_wait(self):
        self.server.set_keys(901, (A, B, D), (A, B))
        verdict = self.check()
        self.passes(verdict, f"The keys were changed {net.iso_time(901)}")
        self.assertTrue(verdict.details["keys_changed_in_the_last_wait"])
        self.server.now = 1001                                      # one second later: a full wait
        self.assertNotIn("keys were changed", self.check().reason)

    def test_the_first_keys_are_not_a_change_of_keys(self):
        self.server.now = 20
        self.assertNotIn("keys were changed", self.check().reason)

    def test_details_that_came_into_force_too_early(self):
        self.server.announce(200, R2).swap(299, R2)
        self.refused(self.check(R2), "on the ledger, but", "1 seconds before the wait")
        self.passes(self.check(R2, wait=99))                        # the payer's own rule decides

    def test_details_that_came_into_force_over_an_objection(self):
        self.server.announce(200, R2).objection(250, C, R2).swap(300, R2)
        self.refused(self.check(R2), "after an objection")

    def test_details_that_were_never_announced(self):
        self.server.swap(300, R2)
        self.refused(self.check(R2), "without being announced")

    def test_a_payee_credential_with_an_end_date(self):
        self.server.announce(200, R2).swap(300, R2)
        made, = (entry["tx_json"] for entry in self.server.entries
                 if entry["ledger_index"] == 300 and "URI" in entry["tx_json"])
        made["Expiration"] = 2000                   # it could be gone by the next payment
        self.refused(self.check(R2), "on the ledger, but", "the payee credential has an end date")

    def test_no_details_on_the_ledger_at_all(self):
        self.server.delete(300, payee.PAYEE, (A, B))
        self.refused(self.check(), "not the pay-to details on the ledger")

    def test_a_step_that_ended_the_lock_for_good(self):
        self.server.add(300, {"TransactionType": "AccountSet", "SetFlag": 9}, (A, B))
        self.server.add(301, {"TransactionType": "AccountSet", "ClearFlag": 9}, (A, B))
        self.refused(self.check(), "not a working lock", "a setting of the account was changed")

    def test_one_key_alone_ended_the_lock(self):
        self.server.announce(300, R2, (A,))
        self.refused(self.check(), "not a working lock", "two keys did not sign")

    def test_a_lock_that_cannot_be_read_is_refused_not_raised(self):
        self.server.errors["AccountInfo"] = "actNotFound"
        self.refused(self.check(), "the lock cannot be read", "actNotFound")

    def test_an_earlier_ledger_can_be_named(self):
        self.server.add(990, {"TransactionType": "AccountSet"})
        self.clock_off = 5000                       # a numbered ledger may be any age
        self.server.sequence -= 1                   # as the account stood in that ledger
        verdict = self.check(ledger_index=500)
        self.passes(verdict)
        self.assertEqual(verdict.details["ledger_index"], 500)
        self.assertEqual({request.ledger_index for request in self.server.asked
                          if hasattr(request, "ledger_index")
                          and type(request).__name__ != "AccountTx"}, {500})

    def test_bad_arguments_raise(self):
        for change in ({"root": "xyz"}, {"root": None}, {"wait": 0}, {"wait": "60"},
                       {"wait": True}):
            with self.subTest(change), self.assertRaises(ValueError):
                self.check(**change)
        with self.assertRaisesRegex(ValueError, "not an XRPL address"):
            payee.check_payee(self.server, "nobody", R1, wait=WAIT)


class StateTest(PretendServer):
    """An account that is not a lock now, whatever its history says."""

    def test_the_accounts_own_settings(self):
        for flags, words in ((0, "own master key still works"),
                             (MASTER_OFF | DEST_TAG, "keeps payments out"),
                             (MASTER_OFF | DEPOSIT_AUTH, "keeps payments out")):
            with self.subTest(words, flags=flags):
                self.server.account["Flags"] = flags
                self.refused(self.check(), "not a working lock", words)

    def test_a_regular_key(self):
        self.server.account["RegularKey"] = OUTSIDER
        self.refused(self.check(), f"a regular key, {OUTSIDER}, can act alone")

    def test_a_delegate_even_on_the_last_page(self):
        self.server.objects.append({"LedgerEntryType": "Delegate", "Account": OUTSIDER,
                                    "Authorize": LOCK})
        self.passes(self.check())                   # the lock may act for another account
        self.server.objects.append({"LedgerEntryType": "Delegate", "Account": LOCK,
                                    "Authorize": OUTSIDER})
        self.refused(self.check(), "given another account the right to act for it")

    def test_a_signer_list_that_is_not_three_keys_with_two_needed(self):
        def entries(*weights):
            return [{"SignerEntry": {"Account": key, "SignerWeight": weight}}
                    for key, weight in zip((A, B, C, D), weights)]

        good = dict(self.server.objects[0])
        for name, objects in {
            "no list": [],
            "two lists": [good, good],
            "one needed": [dict(good, SignerQuorum=1)],
            "three needed": [dict(good, SignerQuorum=3)],
            "two keys": [dict(good, SignerEntries=entries(1, 1))],
            "four keys": [dict(good, SignerEntries=entries(1, 1, 1, 1))],
            "one key counts twice": [dict(good, SignerEntries=entries(2, 1, 1))],
        }.items():
            with self.subTest(name):
                self.server.objects = objects
                self.refused(self.check(), "the signer list is not 3 keys with 2 needed")

    def test_a_credential_this_module_does_not_make(self):
        for which in (payee.PAYEE, payee.NEXT):
            for name, change in {"not accepted": {"Flags": 0}, "an end date": {"Expiration": 9},
                                 "another uri": {"URI": "AB"}, "no uri": {"URI": None}}.items():
                with self.subTest(name, which=which):
                    self.server = Server().open().announce(950, R2)
                    self.server.credentials[credential_id(which)].update(change)
                    self.refused(self.check(), "not a working lock",
                                 f"the {which} credential is not one this module makes")


class ReadLockTest(PretendServer):

    def read(self, **more):
        return payee.read_lock(self.server, LOCK, WAIT, **more)

    def fails(self, words):
        with self.assertRaisesRegex(LookupError, words):
            self.read()
        self.refused(self.check(), "the lock cannot be read", words)

    def test_what_it_returns(self):
        self.server.announce(950, R2)
        lock = self.read()
        self.assertEqual((lock["ledger_index"], lock["closed"], lock["opened_at"]),
                         (1000, 1000, 12))
        self.assertEqual((lock["payee"]["root"], lock["pending"]["root"]), (R1, R2))
        self.assertEqual((lock["pending"]["ripe_at"], lock["problem"], lock["state_problem"]),
                         (1050, None, None))

    def test_every_read_is_of_one_numbered_ledger(self):
        self.read()
        named = [request.ledger_index for request in self.server.asked
                 if type(request).__name__ in ("AccountInfo", "AccountObjects", "LedgerEntry")]
        self.assertGreaterEqual(len(named), 4)
        self.assertEqual(set(named), {1000})

    def test_history_and_state_disagree(self):
        def forget(which):
            del self.server.credentials[credential_id(which)]

        def other_root(which):
            self.server.credentials[credential_id(which)]["URI"] = payee.payee_uri(R3)

        def other_keys():
            self.server.objects[0]["SignerEntries"] = [
                {"SignerEntry": {"Account": key, "SignerWeight": 1}} for key in (A, B, D)]

        for name, bend in {
            "no payee": lambda: forget(payee.PAYEE), "no next": lambda: forget(payee.NEXT),
            "another payee": lambda: other_root(payee.PAYEE),
            "another next": lambda: other_root(payee.NEXT), "other keys": other_keys,
        }.items():
            with self.subTest(name):
                self.server = Server().open().announce(950, R2)
                self.read()
                bend()
                self.fails("history and the ledger's state disagree")

    def test_a_server_that_leaves_something_out(self):
        self.server.announce(200, R2).objection(250, C, R2)
        self.server.entries = [entry for entry in self.server.entries
                               if entry["tx_json"]["TransactionType"] != "SignerListSet"]
        self.fails("does not show every transaction")

    def test_a_server_with_no_history(self):
        self.server.entries = []
        self.fails("no history for this account")

    def test_a_server_with_a_hole_since_the_account_was_made(self):
        self.server.oldest = 6              # the account was made in ledger 5
        self.fails("does not hold all of ledgers 5 to 1000")

    def test_answers_that_are_not_validated(self):
        for kind in ("Ledger", "AccountInfo", "AccountObjects", "LedgerEntry", "AccountTx"):
            with self.subTest(kind):
                self.server.unvalidated = {kind}
                self.fails("not validated")

    def test_it_stops_at_the_first_answer_that_is_not_validated(self):
        self.server.unvalidated = {"AccountInfo"}
        self.fails("not validated")
        self.assertEqual({type(request).__name__ for request in self.server.asked},
                         {"Ledger", "AccountInfo"})

    def test_a_stuck_server(self):
        self.clock_off = 61
        self.fails("61 seconds apart")
        self.clock_off = 60
        self.read()

    def test_a_failed_lookup_of_a_credential_is_not_a_missing_one(self):
        self.server.errors["LedgerEntry"] = "noNetwork"
        self.fails("noNetwork")

    def test_bad_arguments(self):
        with self.assertRaisesRegex(ValueError, "at least 1"):
            payee.read_lock(self.server, LOCK, 0)
        with self.assertRaisesRegex(ValueError, "not an XRPL address"):
            payee.read_lock(self.server, "nobody", WAIT)


class OpenLockTest(PretendServer):

    def setUp(self):
        super().setUp()
        self.server = Server()                      # a fresh account
        self.sent = []
        patch = mock.patch.object(payee, "send", lambda client, tx, wallet: self.sent.append(
            (tx.to_xrpl(), wallet)) or {"hash": str(len(self.sent))})
        patch.start()
        self.addCleanup(patch.stop)

    def open(self, keys=(A, B, C)):
        return payee.open_lock(self.server, OWNER, keys, R1)

    def test_the_master_key_goes_off_last(self):
        self.assertEqual([result["hash"] for result in self.open()], ["1", "2", "3"])
        made, listed, locked = (tx for tx, _ in self.sent)
        self.assertEqual((made["TransactionType"], made["Subject"], made["URI"]),
                         ("CredentialCreate", LOCK, payee.payee_uri(R1)))
        self.assertEqual((listed["TransactionType"], listed["SignerQuorum"]), ("SignerListSet", 2))
        self.assertEqual([item["SignerEntry"]["Account"] for item in listed["SignerEntries"]],
                         [A, B, C])
        self.assertEqual((locked["TransactionType"], locked["SetFlag"]), ("AccountSet", 4))
        self.assertEqual({wallet.address for _, wallet in self.sent}, {LOCK})

    def test_only_a_fresh_account(self):
        for name, change in {"owns something": {"OwnerCount": 1},
                             "a regular key": {"RegularKey": OUTSIDER},
                             "deposit authorization": {"Flags": DEPOSIT_AUTH},
                             "a required tag": {"Flags": DEST_TAG}}.items():
            with self.subTest(name):
                self.server = Server()
                self.server.account.update(change)
                with self.assertRaisesRegex(ValueError, "fresh account"):
                    self.open()
                self.assertEqual(self.sent, [])

    def test_three_different_keys_and_not_its_own(self):
        for keys in ((A, B), (A, B, C, D), (A, B, B), (A, B, LOCK)):
            with self.subTest(keys), self.assertRaisesRegex(ValueError, "3 different keys"):
                self.open(keys)
        with self.assertRaisesRegex(ValueError, "not an XRPL address"):
            self.open((A, B, "nobody"))
        self.assertEqual(self.sent, [])


class ProposalTest(PretendServer):
    """What propose_*() builds, and what a key holder with a client is told about it."""

    def look(self, tx, action, **more):
        more.setdefault("client", self.server)
        return payee.check_proposal(tx, LOCK, action, **more)

    def look_at_swap(self, root=R2, wait=WAIT, **more):
        return self.look(payee.propose_swap(self.server, LOCK, root), "swap", new_root=root,
                         wait=wait, **more)

    def test_what_is_proposed_is_what_a_key_holder_accepts(self):
        for signers in (2, 3):
            options = {"signers": signers, "window": 30}
            change = payee.propose_change(self.server, LOCK, R2, **options)
            withdraw = payee.propose_withdraw(self.server, LOCK, **options)
            keys = payee.propose_keys(self.server, LOCK, [A, B, D], **options)
            for verdict in (self.look(change, "change", new_root=R2),
                            self.look(withdraw, "withdraw"),
                            self.look(keys, "keys", keys=[A, B, D])):
                self.passes(verdict, "and nothing else")
                self.assertEqual(verdict.details["ends"], 1030)
            self.assertEqual({tx.fee for tx in (change, withdraw, keys)},
                             {str(10 * (1 + signers))})

    def test_a_withdrawal_takes_back_the_announcement_and_not_the_payee(self):
        tx = payee.propose_withdraw(self.server, LOCK).to_xrpl()
        self.assertEqual((tx["TransactionType"], tx["CredentialType"]),
                         ("CredentialDelete", type_hex(payee.NEXT)))
        self.assertEqual((tx["Account"], tx["Subject"], tx["Issuer"]), (LOCK, LOCK, LOCK))
        self.assertEqual(tx["LastLedgerSequence"], 1000 + payee.WINDOW)

    def test_bad_requests_for_a_proposal(self):
        for options, words in (({"signers": 1}, "2 or 3 keys sign"),
                               ({"signers": 4}, "2 or 3 keys sign"),
                               ({"window": 0}, "from 1 to 400"),
                               ({"window": 401}, "from 1 to 400"),
                               ({"window": 1.5}, "from 1 to 400")):
            for propose in (lambda **o: payee.propose_withdraw(self.server, LOCK, **o),
                            lambda **o: payee.propose_swap(self.server, LOCK, R2, **o)):
                with self.subTest(options), self.assertRaisesRegex(ValueError, words):
                    propose(**options)
        with self.assertRaisesRegex(ValueError, "not an XRPL address"):
            payee.propose_withdraw(self.server, "nobody")

    def test_a_proposal_that_has_ended(self):
        tx = payee.propose_withdraw(self.server, LOCK, window=30)
        self.server.now = 1029
        self.passes(self.look(tx, "withdraw"))
        self.server.now = 1030
        self.refused(self.look(tx, "withdraw"), "expired at ledger 1030")

    def test_a_proposal_that_could_be_sent_much_later(self):
        tx = payee.propose_withdraw(self.server, LOCK, window=30)
        self.passes(self.look(tx, "withdraw", max_window=30))
        self.refused(self.look(tx, "withdraw", max_window=29), "30 ledgers from now")
        longest = payee.propose_withdraw(self.server, LOCK, window=payee.MAX_WINDOW)
        self.passes(self.look(longest, "withdraw"))
        self.server.now -= 1
        self.refused(self.look(longest, "withdraw"), "401 ledgers from now")

    def test_one_inner_end_that_is_not_the_batchs_own(self):
        self.server.announce(200, R2)
        for end, words in ((1000, "expired at ledger 1000"), (1401, "401 ledgers from now")):
            with self.subTest(end):
                d = payee.propose_swap(self.server, LOCK, R2).to_dict()
                d["raw_transactions"][1]["raw_transaction"]["last_ledger_sequence"] = end
                self.refused(self.look(Batch.from_dict(d), "swap", new_root=R2, wait=WAIT), words)

    def test_the_wrong_kind_of_transaction(self):
        withdraw = payee.propose_withdraw(self.server, LOCK)
        self.refused(self.look(withdraw, "change", new_root=R2),
                     "it is a CredentialDelete, not a CredentialCreate")

    def test_what_is_wrong_with_a_bent_swap(self):
        def inner(number, **changed):
            def bend(d):
                d["raw_transactions"][number]["raw_transaction"].update(changed)
            return bend

        def extra(d):
            d["raw_transactions"].append({"raw_transaction": Payment(
                account=LOCK, destination=OUTSIDER, amount="5000000", sequence=99, fee="0",
                signing_pub_key="", flags=net.TF_INNER_BATCH_TXN).to_dict()})

        for words, bend in (
                ("the Batch holds 4 transactions, not 3", extra),
                ("inner sequence numbers", inner(2, sequence=99)),
                ("inner transaction 1 is not a plain inner one", inner(0, fee="1")),
                ("inner transaction 2 is not the one", inner(1, uri=payee.payee_uri(R3))),
                ("it has no end", inner(2, last_ledger_sequence=None)),
                ("the fee is 5001 drops", lambda d: d.update(fee="5001")),
                ("look at Flags", lambda d: d.update(flags=int(BatchFlag.TF_INDEPENDENT)))):
            with self.subTest(words):
                d = payee.propose_swap(self.server, LOCK, R2).to_dict()
                bend(d)
                self.refused(self.look(Batch.from_dict(d), "swap", new_root=R2, client=None),
                             words)

    def test_a_ripe_swap(self):
        self.server.announce(900, R2)               # a wait of 100 is over at 1000, now
        verdict = self.look_at_swap()
        self.passes(verdict, "a swap, and nothing else")
        self.assertNotIn("NOT checked", verdict.reason)

    def test_a_swap_one_second_early(self):
        self.server.announce(901, R2)
        self.refused(self.look_at_swap(), f"too early: the wait is over at {net.iso_time(1001)}")
        self.passes(self.look_at_swap(wait=99))

    def test_an_objection_makes_a_swap_early_again(self):
        self.server.announce(800, R2).objection(950, C, R2)
        self.refused(self.look_at_swap(), f"too early: the wait is over at {net.iso_time(1050)}")

    def test_a_swap_to_details_nobody_announced(self):
        self.refused(self.look_at_swap(), "not the ones announced")
        self.server.announce(200, R3)
        self.refused(self.look_at_swap(), "not the ones announced")

    def test_a_swap_to_an_announcement_that_can_never_count(self):
        self.server.set_keys(300, (A, B, D), (A, B))
        self.server.announce(399, R2)
        self.refused(self.look_at_swap(), "can never count: withdraw it")

    def test_a_swap_when_the_lock_cannot_be_read(self):
        self.server.announce(200, R2)
        tx = payee.propose_swap(self.server, LOCK, R2)
        self.server.errors["AccountTx"] = "noNetwork"
        self.refused(self.look(tx, "swap", new_root=R2, wait=WAIT),
                     "the lock cannot be read: noNetwork")


class SubmitTest(PretendServer):

    def submit(self, tx, **patches):
        signed = [payee.sign_part(holder, tx) for holder in HOLDERS[:2]]
        with mock.patch.object(payee, "send", return_value={"hash": "AB" * 32}) as self.sent, \
                mock.patch.object(payee, "batch_inner", **patches) as self.looked_up:
            return payee.submit(self.server, tx, signed)

    def test_the_signatures_are_put_together_and_sent_once(self):
        result = self.submit(payee.propose_withdraw(self.server, LOCK))
        self.assertEqual(result, {"hash": "AB" * 32})
        self.sent.assert_called_once()
        whole = self.sent.call_args.args[1].to_xrpl()
        self.assertEqual({item["Signer"]["Account"] for item in whole["Signers"]}, {A, B})
        self.looked_up.assert_not_called()

    def test_a_swap_counts_only_once_its_inner_transactions_are_found(self):
        tx = payee.propose_swap(self.server, LOCK, R2)
        self.assertEqual(self.submit(tx, return_value=["one", "two", "three"])["inner"],
                         ["one", "two", "three"])
        with self.assertRaisesRegex(net.BatchNotApplied, "applied nothing: not there") as failed:
            self.submit(tx, side_effect=LookupError("not there"))
        self.assertEqual(failed.exception.result["hash"], "AB" * 32)

    def test_an_objection_is_one_that_counts(self):
        self.server.announce(950, R2)
        sent = []
        with mock.patch.object(payee, "send", lambda client, tx, wallet: sent.append(
                (tx.to_xrpl(), wallet)) or {"hash": "AB" * 32}):
            payee.object_to(self.server, HOLDERS[2], LOCK, R2)
            with self.assertRaisesRegex(ValueError, "not an XRPL address"):
                payee.object_to(self.server, HOLDERS[2], "nobody", R2)
        (tx, wallet), = sent
        self.assertEqual((tx["Account"], tx["Destination"], tx["Amount"], wallet.address),
                         (C, LOCK, "1", C))
        self.server.add(980, tx)                    # the ledger takes it, and the wait starts again
        pending = payee.read_lock(self.server, LOCK, WAIT)["pending"]
        self.assertEqual([item["by"] for item in pending["objections"]], [C])
        self.assertEqual(pending["ripe_at"], 1080)


if __name__ == "__main__":
    unittest.main()
