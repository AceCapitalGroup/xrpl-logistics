"""
Offline tests for fmcsa.py. Every row is made up, and nothing is sent.

    python -m unittest discover -s tests
"""
import contextlib
import glob
import importlib.util
import io
import json
import os
import re
import socket
import sys
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from xrpl_logistics import fmcsa  # noqa: E402
from xrpl_logistics.record import digest  # noqa: E402

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
UPDATED = "Fri, 25 Dec 2026 06:10:38 GMT"
FREIGHT = "Motor Carrier of Property (Except Household Goods)"
PASSENGERS = "Motor Carrier of Passengers"
BROKER = "Broker of Property (Except Household Goods)"
FORWARDER = "Freight Forwarder of Property (Except Household Goods)"


def row(**changes):
    """A row as the portal gives it. A field set to None is left out, as the portal does."""
    facts = dict({
        "usdot_number": "0", "docket_number": "MC000000", "op_auth_type": FREIGHT,
        "op_auth_status": "Active", "min_cov_amount": "750000.000000000000000000",
        "bipd_file": "750000.000000000000000000", "cargo_req": "false", "cargo_file": "false",
        "bond_req": "false", "bond_file": "false"}, **changes)
    return {name: value for name, value in facts.items() if value is not None}


def gives(rows, **headers):
    """A fetch that answers with these rows."""
    body = rows if isinstance(rows, bytes) else json.dumps(rows).encode()
    shown = {"Last-Modified": UPDATED, "X-SODA2-Data-Out-Of-Date": "false"}
    shown.update({name.replace("_", "-"): value for name, value in headers.items()})
    return lambda _url, _timeout: ({k: v for k, v in shown.items() if v is not None}, body)


def fails(error):
    def fetch(_url, _timeout):
        raise error
    return fetch


class FmcsaTest(unittest.TestCase):

    def setUp(self):
        for patch in (mock.patch.object(fmcsa, "_now", lambda: NOW),
                      mock.patch.object(socket.socket, "connect",
                                        side_effect=AssertionError("a test used the network"))):
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, fetch, role="carrier", **named):
        return fmcsa.compare(fmcsa.lookup("0000000", fetch=fetch), role, **named)

    def unchecked(self, answer, words):
        self.assertEqual(answer.answer, "not checked")
        self.assertFalse(answer)
        self.assertIn(words, answer.reason)

    def differs(self, answer, words):
        self.assertEqual(answer.answer, "differs")
        self.assertFalse(answer)
        self.assertIn(words, answer.reason)

    # ------------------------------------------------------------ the request

    def test_one_request_for_the_named_columns_only(self):
        asked = []

        def fetch(url, timeout):
            asked.append((url, timeout))
            return gives([row()])(url, timeout)
        fmcsa.lookup("0001234B", fetch=fetch, timeout=3)
        (url, timeout), = asked
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(timeout, 3)
        self.assertEqual(urlsplit(url).netloc, "data.transportation.gov")
        self.assertIn("b7hi-urve", url)
        self.assertEqual(query["$where"], ["usdot_number='1234'"])
        for private in ("telno", "street", "city", "zip", "name", "mail"):
            self.assertNotIn(private, query["$select"][0])

    def test_the_real_request_names_nobody_and_follows_no_redirect(self):
        answer = mock.MagicMock(status=200, headers={"Last-Modified": UPDATED})
        answer.read.return_value = b"[]"
        with mock.patch.object(fmcsa.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value = answer
            fmcsa.lookup("0")
        opener.assert_called_once_with(fmcsa._NoRedirect)
        request = opener.return_value.open.call_args[0][0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(dict(request.header_items()),
                         {"User-agent": "python-client", "Accept": "application/json"})
        self.assertIsNone(fmcsa._NoRedirect().redirect_request(None, None, 302, "", {}, "x"))

    def test_bad_arguments_are_the_callers_error(self):
        for bad in ("", "MC 000000", "0' OR '1'='1", 1234, None):
            with self.subTest(usdot=bad), self.assertRaises(ValueError):
                fmcsa.lookup(bad, fetch=fails(AssertionError("asked")))
        record = fmcsa.lookup("0", fetch=gives([row()]))
        for named in ({"role": "shipper"}, {"role": "carrier", "authority_type": BROKER},
                      {"role": "carrier", "authority_type": "Trucks"},
                      {"role": "carrier", "docket": "000000"}):
            with self.subTest(named=named), self.assertRaises(ValueError):
                fmcsa.compare(record, **named)

    # ------------------------------------------------------------- the record

    def test_what_a_record_holds(self):
        record = fmcsa.lookup("0", fetch=gives([row(bus_telno="0000000000", docket_number=None)]))
        self.assertEqual(record["authorities"], [{
            "docket": None, "type": FREIGHT, "status": "Active",
            "liability_required": 750000, "liability_on_file": 750000,
            "cargo_required": False, "cargo_on_file": False,
            "bond_required": False, "bond_on_file": False}])
        self.assertEqual((record["dataset"], record["updated"], record["looked_up"]),
                         ("b7hi-urve", "2026-12-25T06:10:38Z", "2026-12-26T12:00:00Z"))
        self.assertEqual(record["rows_digest"], digest(record["authorities"]))
        self.assertEqual(json.loads(json.dumps(record)), record)

    def test_the_order_of_the_rows_does_not_change_the_digest(self):
        rows = [row(), row(op_auth_type=BROKER, docket_number="MC000001")]
        one, two = (fmcsa.lookup("0", fetch=gives(r)) for r in (rows, rows[::-1]))
        self.assertEqual(one["rows_digest"], two["rows_digest"])

    # ---------------------------------------------------------------- matches

    def test_matches(self):
        both = gives([row(), row(op_auth_type=BROKER, docket_number="MC0000000001")])
        for named in ({}, {"authority_type": FREIGHT}, {"docket": "MC 000000"},
                      {"authority_type": FREIGHT, "docket": "MC-0"},
                      {"role": "broker", "docket": "MC 000001"}):
            with self.subTest(named=named):
                answer = self.ask(both, **named)
                self.assertEqual(answer.answer, "matches", answer.reason)
                self.assertTrue(answer)

    def test_a_match_names_the_type_it_found(self):
        self.assertIn(PASSENGERS, self.ask(gives([row(op_auth_type=PASSENGERS)])).reason)

    def test_an_old_ended_authority_beside_an_active_one(self):
        rows = [row(), row(docket_number="MC000009", op_auth_status="Inactive")]
        self.assertTrue(self.ask(gives(rows)))
        self.differs(self.ask(gives(rows), docket="MC 000009"), "Inactive")

    # ---------------------------------------------------------------- differs

    def test_differs_says_which(self):
        self.differs(self.ask(gives([row()]), role="broker"), "no broker authority")
        self.differs(self.ask(gives([row(op_auth_type=FORWARDER)])), "no carrier authority")
        self.differs(self.ask(gives([row(op_auth_type=PASSENGERS)]), authority_type=FREIGHT),
                     "the type is not")
        self.differs(self.ask(gives([row()]), docket="MC 000001"), "the docket number is not")
        self.differs(self.ask(gives([row()]), docket="FF 000000"), "the docket number is not")
        for status in ("Inactive", "Pending", "Withdrawn"):
            with self.subTest(status=status):
                self.differs(self.ask(gives([row(op_auth_status=status)])), status)

    def test_type_and_docket_must_be_in_one_row(self):
        rows = [row(), row(op_auth_type=PASSENGERS, docket_number="MC000001")]
        self.differs(self.ask(gives(rows), authority_type=FREIGHT, docket="MC 000001"),
                     "the docket number is not")

    # ------------------------------------------------------------ not checked

    def test_not_checked_no_row(self):
        self.unchecked(self.ask(gives([])), "not in the set")

    def test_not_checked_error(self):
        error = urllib.error.HTTPError("https://example.test", 503, "no", {}, io.BytesIO())
        self.addCleanup(error.close)
        self.unchecked(self.ask(fails(error)), "HTTP error 503")
        self.unchecked(self.ask(fails(urllib.error.URLError("no route"))), "no answer")
        self.unchecked(self.ask(fails(RuntimeError("anything"))), "no answer")

    def test_not_checked_time_out(self):
        for error in (TimeoutError(), socket.timeout("timed out"),
                      urllib.error.URLError(socket.timeout("timed out"))):
            with self.subTest(error=repr(error)):
                self.unchecked(self.ask(fails(error)), "did not answer in time")

    def test_not_checked_unknown_layout(self):
        cases = {
            "not JSON": b"<html>", "not text": b"\xff\xfe", "empty": b"",
            "not a list": {"message": "x"}, "not rows": ["x"],
            "a column is gone": [row(op_auth_status=None)],
            "an unknown status": [row(op_auth_status="A")],
            "an unknown flag": [row(bond_req="maybe")],
            "a flag that is not text": [row(bond_req=1)],
            "an amount in words": [row(bipd_file="lots")],
            "an amount with no end": [row(bipd_file="Infinity")],
            "another company": [row(), row(usdot_number="1")],
            "too many rows": [row()] * fmcsa.MAX_ROWS,
            "too long": b" " * (fmcsa.MAX_BYTES + 1),
            "nested too deeply": b"[" * 200_000,
        }
        for name, rows in cases.items():
            with self.subTest(name):
                self.unchecked(self.ask(gives(rows)), "unknown layout")

    def test_not_checked_no_update_time(self):
        for value in (None, "yesterday"):
            with self.subTest(value=value):
                self.unchecked(self.ask(gives([row()], Last_Modified=value)), "unknown layout")

    def test_not_checked_old_copy(self):
        old = gives([row()], Last_Modified="Mon, 21 Dec 2026 06:10:38 GMT")
        self.unchecked(self.ask(old), "an old copy")
        self.unchecked(self.ask(gives([row()], **{"X-SODA2-Data-Out-Of-Date": "true"})),
                       "out of date")
        ahead = gives([row()], Last_Modified="Sun, 27 Dec 2026 06:10:38 GMT")
        self.unchecked(self.ask(ahead), "ahead of")

    def test_not_checked_a_saved_record_grows_old(self):
        record = fmcsa.lookup("0", fetch=gives([row()]))
        self.assertTrue(fmcsa.compare(record, "carrier"))
        with mock.patch.object(fmcsa, "_now", lambda: NOW + timedelta(days=30)):
            self.unchecked(fmcsa.compare(record, "carrier"), "an old copy")

    def test_not_checked_a_type_with_no_known_role(self):
        for kind in ("Emergency Temporary Authority", "Some New Authority"):
            with self.subTest(kind=kind):
                self.unchecked(self.ask(gives([row(op_auth_type=kind)])), kind)
                self.assertTrue(self.ask(gives([row(), row(op_auth_type=kind)])))

    def test_not_checked_docket_cannot_be_read(self):
        self.unchecked(self.ask(gives([row(docket_number=None)]), docket="MC 000000"),
                       "no docket number")

    def test_not_checked_rows_that_contradict(self):
        rows = [row(), row(op_auth_status="Inactive")]
        self.unchecked(self.ask(gives(rows)), "both as active and as not active")

    def test_not_checked_a_record_that_is_not_one(self):
        good = fmcsa.lookup("0", fetch=gives([row()]))
        for bad in (None, {}, [], "x", dict(good, authorities=[{}]), dict(good, authorities=3),
                    dict(good, updated="soon"), dict(good, updated=None)):
            with self.subTest(bad=bad):
                self.unchecked(fmcsa.compare(bad, "carrier"), "not in the form")
        self.unchecked(fmcsa.compare(dict(good, dataset="inys-ebih"), "carrier"), "another set")

    # --------------------------------------------------------------- the text

    def test_the_first_line_of_every_text(self):
        tail = ("Not an FMCSA determination. It does not show who you are dealing with.")
        for fetch, when in ((gives([row()]), "2026-12-25T06:10:38Z"),
                            (gives([]), "2026-12-25T06:10:38Z"),
                            (fails(TimeoutError()), "an unknown time")):
            record = fmcsa.lookup("0", fetch=fetch)
            answer = fmcsa.compare(record, "carrier")
            for text in (str(answer), fmcsa.report(record), fmcsa.report(record, answer)):
                with self.subTest(text=text):
                    self.assertEqual(text.splitlines()[0],
                                     f"Public FMCSA data as of {when}. {tail}")
                    self.assertNotRegex(text.lower(), r"verified|\bsafe\b|score")
                    if answer.answer == "not checked":
                        self.assertIn("not checked", text)

    # ------------------------------------------------------- the project around it

    def test_no_other_module_imports_it(self):
        for path in (glob.glob(os.path.join(HERE, "xrpl_logistics", "*.py"))
                     + glob.glob(os.path.join(HERE, "app", "*.py"))):
            if os.path.basename(path) == "fmcsa.py":
                continue
            with self.subTest(path=path), open(path) as handle:
                self.assertIsNone(re.search(r"^\s*(from|import)\b.*\bfmcsa\b", handle.read(),
                                            re.MULTILINE))

    def test_page_and_rows_exist(self):
        with open(os.path.join(HERE, "docs", "modules", "fmcsa.md")) as handle:
            page = handle.read()
        for name in ("lookup", "compare", "report", fmcsa.DATASET):
            self.assertIn(name, page)
        with open(os.path.join(HERE, "README.md")) as handle:
            self.assertIn("(docs/modules/fmcsa.md)", handle.read())

    def test_the_example_sends_nothing_by_default(self):
        spec = importlib.util.spec_from_file_location(
            "example_fmcsa", os.path.join(HERE, "examples", "16_fmcsa.py"))
        example = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(example)
        said = io.StringIO()
        with contextlib.redirect_stdout(said), mock.patch.object(
                fmcsa, "_get", side_effect=AssertionError("the example used the network")):
            example.main([])
        for answer in ("matches", "differs", "not checked"):
            self.assertIn("\n" + answer + ": ", said.getvalue())


if __name__ == "__main__":
    unittest.main()
