"""
Offline tests for tokens.py. No network: sending and asking are replaced.

    python -m unittest discover -s tests

The ledger side is proven by examples/01_tokens.py, which runs on testnet.
"""
import os
import sys
import unittest
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.clients import JsonRpcClient  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import net, stamp, tokens  # noqa: E402

ISSUER, HOLDER = Wallet.create(), Wallet.create()


class AmountTest(unittest.TestCase):

    def test_values(self):
        for value, text in (("1850.00", "1850.00"), (5, "5"), (Decimal("1E+3"), "1000"),
                            ("0", "0")):
            made = tokens.amount(ISSUER.address, "USD", value)
            self.assertEqual((made.issuer, made.currency, made.value),
                             (ISSUER.address, "USD", text))

    def test_bad_values_are_refused(self):
        for bad in (1.5, True, None, "-1", "NaN", "Infinity", "ten", ""):
            with self.assertRaises(ValueError):
                tokens.amount(ISSUER.address, "USD", bad)


class SendTest(unittest.TestCase):

    def sent(self, action, *args, **options):
        """The transactions a helper would send, as ledger JSON."""
        with mock.patch.object(tokens, "send", lambda client, tx, wallet: tx.to_xrpl()):
            return action(None, *args, **options)

    def test_issuer_settings(self):
        for options, flags in (({}, [8, 17]), ({"allow_locking": False}, [8]),
                               ({"clawback": True}, [16, 8, 17])):
            sent = self.sent(tokens.issue_test_token, ISSUER, **options)
            self.assertEqual([tx["SetFlag"] for tx in sent], flags)

    def test_trust_and_pay(self):
        line = self.sent(tokens.trust, HOLDER, ISSUER.address, "USD")
        self.assertEqual((line["Account"], line["LimitAmount"]), (HOLDER.address, {
            "issuer": ISSUER.address, "currency": "USD", "value": "1000000"}))
        paid = self.sent(tokens.pay_token, ISSUER, HOLDER.address, ISSUER.address, "USD", "12.50")
        self.assertEqual((paid["Destination"], paid["Amount"]["value"]), (HOLDER.address, "12.50"))

    def test_escrow(self):
        secret = net.new_secret()
        made = self.sent(tokens.create_token_escrow, HOLDER, ISSUER.address, ISSUER.address,
                         "USD", "5", 900000000, condition=secret.condition)
        self.assertEqual((made["Condition"], made["CancelAfter"]), (secret.condition, 900000000))
        self.assertNotIn("FinishAfter", made)
        self.assertNotIn("Memos", made)
        tied = self.sent(tokens.create_token_escrow, HOLDER, ISSUER.address, ISSUER.address,
                         "USD", "5", 900000000, condition=secret.condition,
                         memos=[stamp.build_memo("ab" * 32, "advance", "job-1")])
        self.assertEqual(stamp.parse_memo(tied)["kind"], "advance")
        done = self.sent(tokens.finish_token_escrow, ISSUER, HOLDER.address, 7,
                         secret.condition, secret.fulfillment)
        self.assertEqual((done["Owner"], done["OfferSequence"]), (HOLDER.address, 7))
        with self.assertRaises(ValueError):
            self.sent(tokens.create_token_escrow, HOLDER, ISSUER.address, ISSUER.address,
                      "USD", "5", 900000000)

    def test_only_test_networks(self):
        elsewhere = JsonRpcClient("https://example.invalid")
        with self.assertRaises(SystemExit):
            tokens.trust(elsewhere, HOLDER, ISSUER.address, "USD")
        with self.assertRaises(SystemExit):
            tokens.balance(elsewhere, HOLDER.address, ISSUER.address, "USD")


class BalanceTest(unittest.TestCase):

    def read(self, answer, account=HOLDER.address):
        with mock.patch.object(tokens, "ask_patiently", side_effect=[answer]):
            return tokens.balance(None, account, ISSUER.address, "USD")

    def test_either_side_of_the_line(self):
        for low, high, value in ((HOLDER, ISSUER, "7.5"), (ISSUER, HOLDER, "-7.5")):
            line = {"validated": True, "node": {
                "Balance": {"value": value}, "LowLimit": {"issuer": low.address},
                "HighLimit": {"issuer": high.address}}}
            self.assertEqual(self.read(line), Decimal("7.5"))

    def test_no_line_and_no_answer(self):
        self.assertEqual(self.read(LookupError("entryNotFound")), 0)
        for answer in (LookupError("lgrNotFound"), {"validated": False}):
            with self.assertRaises(LookupError):
                self.read(answer)


class NamesTest(unittest.TestCase):

    def test_currency_names(self):
        self.assertEqual(tokens.currency_name(tokens.RLUSD), "RLUSD")
        self.assertEqual(tokens.currency_name("USD"), "USD")
        for odd in ("00" * 20, "ZZ" * 20, "FF" * 20):
            self.assertEqual(tokens.currency_name(odd), odd)

    def test_the_rlusd_code_is_one_the_library_accepts(self):
        made = tokens.amount(tokens.RLUSD_TESTNET_ISSUER, tokens.RLUSD, "10")
        self.assertEqual(made.currency, tokens.RLUSD)

    def test_issuer_rules(self):
        for flags, rules in ((0, (False, False)), (tokens.LSF_ALLOW_LOCKING, (True, False)),
                             (tokens.LSF_ALLOW_LOCKING | tokens.LSF_ALLOW_CLAWBACK, (True, True))):
            answer = {"account_data": {"Flags": flags}}
            with mock.patch.object(tokens, "ask_patiently", lambda *a, **k: answer):
                got = tokens.issuer_rules(None, ISSUER.address)
            self.assertEqual((got["locking"], got["clawback"]), rules)


if __name__ == "__main__":
    unittest.main()
