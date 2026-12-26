"""
Offline tests for eld.py. No network: the ledger is a pretend one.

    python -m unittest discover -s tests

The check values in the first class were worked out by hand from the rule.
"""
import copy
import hashlib
import os
import sys
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import AccountSet, Batch, Payment  # noqa: E402
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import eld, handoff, net, stamp  # noqa: E402
from xrpl_logistics.record import Packet  # noqa: E402

KEY, OTHER_KEY = b"\x01" * 32, b"\x02" * 32
DRIVER, CARRIER, OUTSIDER = Wallet.create(), Wallet.create(), Wallet.create()
DAY, SALT, USDOT = date(2027, 1, 6), "11" * 16, "0000000"
MORNING = eld._ripple("010727", "060000", "06")     # the next day, when the driver certifies
FACTS = {"day": DAY, "id_salt": SALT, "usdot": USDOT}


def logs(at=MORNING):
    """The same day three times: certified, edited by the carrier, edited by the driver."""
    first = eld.certify(eld.sample_log(DAY, at), DAY, at)
    asked, proposal = eld.propose_edit(first, "1A", {"time": "133000"}, "Dock papers ran to 1330")
    second = eld.certify(eld.accept_edit(asked, "1A", proposal), DAY, at + 600)
    own = eld.edit_log(second, "12", {"time": "054500"}, "Pre-trip began at 0545")
    return [first, second, eld.certify(own, DAY, at + 1200)]


def make_records(some_logs, key=None):
    """Files and packets, each packet naming the one before it."""
    records, root = [], None
    for log in some_logs:
        data = eld.write_file(log)
        packet = eld.make_packet(data, DAY, SALT, root, key)
        records.append({"file": data, "packet": packet.to_private_dict()})
        root = packet.root()
    return records


def exported_again(log):
    """The same day in a file made later, with the day before in it and the lists renumbered."""
    log = copy.deepcopy(log)
    log["header"].update(now_date="010827", now_time="101500", comment="officer code",
                         shipping="LOAD-TEST-0009", trailers="TRL0002")
    log["users"].append({"number": "3", "account_type": "S", "last_name": "New",
                         "first_name": "Clerk"})
    log["cmvs"] = [{"number": "1", "unit": "102", "vin": ""}, dict(log["cmvs"][0], number="2")]
    for row in log["events"] + log["certifications"]:
        row["cmv"] = "2"
    log["events"] += [dict(log["events"][0], seq="1", date="010527"),
                      dict(log["events"][0], seq="FF", date="010727", time="070000")]
    log["logins"].append(dict(log["logins"][0], seq="FE", date="010827"))
    return eld.write_file(log)


def forged(data):
    """Driving starts at 0920, not 0830. Both times have the digit sum 11, so no check moves."""
    return data.replace(b",083000,", b",092000,")


class CheckValueTest(unittest.TestCase):

    def test_table_3(self):
        self.assertEqual([eld.character_sum(c) for c in "19AZaz"], [1, 9, 17, 42, 49, 74])
        self.assertEqual(eld.character_sum("0.-, ;_\u00e9\u0661"), 0)

    def test_event_check(self):
        # 1+3+16+11+0+0+4+1+2+226 = 264 = 108 hex. 08 turned left three times is 40. 40^C3 = 83.
        event = {"type": "1", "code": "3", "date": "010627", "time": "083000", "miles": "0",
                 "hours": "0.0", "lat": "40.00", "lon": "-100.00"}
        self.assertEqual(eld.event_check(event, "101", "jdoe"), "83")

    def test_line_check(self):
        self.assertEqual(eld.line_check("AB,1"), "B7")      # 36 = 24 hex, turned is 21, ^96

    def test_file_check(self):
        self.assertEqual(eld.file_check(["B7", "B7"]), "9EEF")  # 016E, turned is 0873, ^969C


class FileTest(unittest.TestCase):

    def setUp(self):
        self.log = logs()[0]
        self.data = eld.write_file(self.log)

    def mismatches(self, data):
        verdict = eld.check_file(data)
        self.assertFalse(verdict)
        return verdict.details["mismatches"]

    def refused(self, data, why):
        verdict = eld.check_file(data)
        self.assertFalse(verdict)
        self.assertIn(why, verdict.reason)

    def test_a_good_file(self):
        verdict = eld.check_file(self.data)
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(eld.write_file(verdict.details["log"]), self.data)
        titles = [line for line in self.data.decode().split("\r") if line.endswith(":")]
        self.assertEqual(len(titles), 11)
        self.assertEqual(titles[-1], "End of File:")
        self.assertNotIn(b"\n", self.data)

    def test_newest_event_first(self):
        times = [row["time"] for row in eld.check_file(self.data).details["log"]["events"]]
        self.assertEqual(times, sorted(times, reverse=True))

    def test_each_level_is_reported(self):
        event = next(line for line in self.data.split(b"\r") if b",083000," in line)
        moved = event.replace(b",083000,", b",083100,")
        found = self.mismatches(self.data.replace(event, moved))
        self.assertEqual([text.split(":")[0] for text in found], ["event 16", "line 19"])
        fixed = moved[:-2] + eld.line_check(moved[:-3].decode()).encode()
        found = self.mismatches(self.data.replace(event, fixed))
        self.assertTrue(found[0].startswith("event 16") and found[1].startswith("file check"))
        self.assertEqual(len(found), 2)

    def test_the_checks_have_no_key(self):
        bad = forged(self.data)
        self.assertNotEqual(bad, self.data)
        self.assertTrue(eld.check_file(bad))        # passes: this is why the file is stamped

    def test_malformed_files_are_refused(self):
        self.refused(b"", "titles")
        self.refused(None, "not a readable")
        self.refused(self.data[:-1], "carriage return")
        self.refused(self.data.replace(b"\r", b"\r\n"), "carriage return")
        self.refused(self.data.replace(b"CMV List:\r", b""), "titles")
        self.refused(self.data.replace(b"User List:\r", b"User List:\rUser List:\r"), "titles")
        self.refused(self.data + b"AAAA\r", "one")
        self.refused(self.data.replace(b",083000,", b",083000,,"), "does not hold 17 values")
        self.refused(self.data.replace(b",083000,", b",250000,"), "not a valid time")
        self.refused(self.data.replace(b"Sample", b"Sampl\xc3"), "ascii")

    def test_a_comma_in_a_value_becomes_a_semicolon(self):
        self.log["header"]["carrier_name"] = "Example Carrier, LLC"
        found = eld.check_file(eld.write_file(self.log)).details["log"]
        self.assertEqual(found["header"]["carrier_name"], "Example Carrier; LLC")

    def test_a_sequence_number_used_twice(self):
        self.log["events"][0]["seq"] = self.log["events"][1]["seq"]
        with self.assertRaisesRegex(ValueError, "same sequence ID"):
            eld.write_file(self.log)

    def test_file_name(self):
        self.assertEqual(eld.file_name(self.log), "Drive2306010727-000000000")
        self.log["header"].update(last_name="Lee", license_number="99999999999912")
        self.assertEqual(eld.file_name(self.log), "Lee__1211010727-000000000")  # 111 is cut to 11


class EditTest(unittest.TestCase):

    def setUp(self):
        self.log = logs()[0]
        self.data = eld.write_file(self.log)

    def refused(self, why, change):
        """check_edit() on a log changed by hand, the way a crooked back office would."""
        log = copy.deepcopy(self.log)
        change(log)
        verdict = eld.check_edit(self.data, eld.write_file(log))
        self.assertFalse(verdict)
        self.assertIn(why, verdict.reason)

    def test_a_proposal_changes_nothing_yet(self):
        log, proposal = eld.propose_edit(self.log, "1A", {"time": "133000"}, "Dock papers")
        verdict = eld.check_edit(self.data, eld.write_file(log))
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["replaced"], [])
        added, = verdict.details["added"]
        self.assertEqual((added["seq"], added["status"], added["origin"], added["time"]),
                         (proposal, "3", "3", "133000"))
        self.assertEqual([row["note"] for row in verdict.details["other_lines"].pop("notes")],
                         ["Dock papers"])
        self.assertEqual(verdict.details["other_lines"], {})

    def test_accepting_keeps_the_original(self):
        log, proposal = eld.propose_edit(self.log, "1A", {"time": "133000"}, "Dock papers")
        verdict = eld.check_edit(self.data, eld.write_file(eld.accept_edit(log, "1A", proposal)))
        self.assertEqual(verdict.details["replaced"], ["1A"])
        self.assertEqual(verdict.details["added"][0]["status"], "1")
        with self.assertRaises(ValueError):
            eld.accept_edit(self.log, "1A", "19")           # not a proposal

    def test_recorded_driving_is_not_shortened(self):
        log, proposal = eld.propose_edit(self.log, "19", {"time": "110000"}, "Stopped earlier")
        with self.assertRaisesRegex(ValueError, "shortened"):
            eld.accept_edit(log, "19", proposal)
        with self.assertRaisesRegex(ValueError, "may not be replaced"):
            eld.edit_log(self.log, "16", {"time": "092000"}, "Started later")

    def test_an_edit_needs_an_annotation(self):
        for note in ("", "abc", "x" * 61):
            with self.assertRaisesRegex(ValueError, "annotation"):
                eld.edit_log(self.log, "12", {"time": "054500"}, note)

    def test_a_driver_can_say_no(self):
        asked, proposal = eld.propose_edit(self.log, "1A", {"time": "133000"}, "Dock papers")
        said_no = eld.reject_edit(asked, proposal)
        status = {row["seq"]: row["status"] for row in said_no["events"]}
        self.assertEqual((status[proposal], status["1A"]), ("4", "1"))
        records = make_records([self.log, eld.certify(said_no, DAY, MORNING + 600)])
        verdict = eld.check_record(records[1], records[0], **FACTS)
        self.assertTrue(verdict, verdict.reason)
        for wrong in (said_no, self.log):
            with self.assertRaisesRegex(ValueError, "reject a requested change|no event"):
                eld.reject_edit(wrong, proposal)

    def outcome(self, change, first=None):
        first = first or self.log
        log = copy.deepcopy(first)
        change(log)
        verdict = eld.check_edit(eld.write_file(first), eld.write_file(log))
        self.assertFalse(verdict)
        self.assertEqual(verdict.reason.startswith("not checked: "),
                         verdict.details["outcome"] == "not_supported")
        return verdict.details["outcome"]

    def test_a_lawful_change_it_cannot_judge_is_not_called_a_mismatch(self):
        def add(log, **changed):
            log["events"].append(dict(log["events"][0], seq="1E", **changed))
            log["notes"].append({"seq": "1E", "username": "sampledriver", "note": "Late entry",
                                 "date": "010627", "time": "055500", "place": ""})

        def takes_over(log):
            log["unidentified"][0]["status"] = "2"
            add(log, origin="4", code="3", time="055500")
            log["notes"].pop()

        for name in ("shipping", "trailers", "unit", "co_username", "day_start"):
            self.assertEqual(self.outcome(lambda log: log["header"].update({name: "010000"})),
                             "not_supported", name)
        self.assertEqual(self.outcome(lambda log: log["cmvs"].append(
            {"number": "2", "unit": "102", "vin": ""})), "not_supported")
        self.assertEqual(self.outcome(lambda log: log["users"].append(
            {"number": "3", "account_type": "S", "last_name": "A", "first_name": "B"})),
            "not_supported")
        self.assertEqual(self.outcome(lambda log: add(log, type="3", code="1")), "not_supported")
        found = copy.deepcopy(self.log)
        found["unidentified"].append({
            "seq": "1", "status": "1", "origin": "1", "type": "1", "code": "3", "date": "010627",
            "time": "055500", "miles": "0", "hours": "0.1", "lat": "40.00", "lon": "-100.00",
            "distance": "0", "cmv": "1", "malfunction": "0"})
        self.assertEqual(self.outcome(takes_over, found), "not_supported")
        self.assertEqual(self.outcome(lambda log: log["unidentified"].clear(), found), "mismatch")

    def test_team_drivers_may_correct_who_drove(self):
        def shorten(log):
            event = next(row for row in log["events"] if row["seq"] == "19")
            log["events"].append(dict(event, seq="1E", time="110000"))
            event["status"] = "2"
            log["notes"].append({"seq": "1E", "username": "sampledriver", "note": "Other driver",
                                 "date": "010627", "time": "110000", "place": ""})

        def with_a_new_partner(log):
            shorten(log)
            log["header"]["co_username"] = "partner"

        team = copy.deepcopy(self.log)
        team["header"]["co_username"] = "partner"
        self.assertEqual(self.outcome(shorten, team), "not_supported")
        self.assertEqual(self.outcome(shorten), "mismatch")
        self.assertEqual(self.outcome(with_a_new_partner), "mismatch")

    def test_a_lawful_change_does_not_cover_a_crooked_one(self):
        def both(log):
            log["header"]["shipping"] = "LOAD-TEST-0009"
            log["events"].remove(next(row for row in log["events"] if row["seq"] == "14"))

        self.assertEqual(self.outcome(both), "mismatch")

    def test_what_a_crooked_edit_looks_like(self):
        def event(log, seq):
            return next(row for row in log["events"] if row["seq"] == seq)

        def erase(log):
            log["events"].remove(event(log, "14"))

        def slip_in(log):
            log["events"].append(dict(event(log, "19"), seq="1E"))

        self.refused("erased", erase)
        self.refused("changed in place", lambda log: event(log, "16").update(time="092000"))
        self.refused("status 1 to 4", lambda log: event(log, "19").update(status="4"))
        self.refused("no annotation", slip_in)
        self.refused("license_number", lambda log: log["header"].update(license_number="TEST9"))
        self.refused("CMV list", lambda log: log["cmvs"].append(
            {"number": "2", "unit": "102", "vin": ""}))
        self.refused("is gone", lambda log: log["logins"].pop())
        self.refused("is gone", lambda log: log["certifications"].clear())

    def test_an_edit_that_hides_what_it_does(self):
        def event(log, seq):
            return next(row for row in log["events"] if row["seq"] == seq)

        def add(log, note="Late entry", **changed):
            log["events"].append(dict(event(log, "12"), **dict({"seq": "1E", "time": "055500"},
                                                               **changed)))
            log["notes"].append({"seq": "1E", "username": "sampledriver", "note": note,
                                 "date": "010627", "time": "055500", "place": ""})

        def hourly(log):
            add(log, lon="-90.00")
            event(log, "17")["status"] = "2"

        self.refused("nothing in its place", lambda log: event(log, "12").update(status="2"))
        for note in ("", "    ", "x" * 61):
            self.refused("no annotation", lambda log: add(log, note))
        self.refused("a person entered", lambda log: add(log, origin="1"))
        self.refused("a person entered", lambda log: add(log, type="3", code="1", time="083000"))
        self.refused("hourly record", hourly)

    def test_a_line_only_the_eld_writes(self):
        def add(log, key, **changed):
            log[key].append(dict(log[key][-1], seq="1E", **changed))

        for key in ("logins", "engine"):
            self.refused("already certified", lambda log: add(log, key, time="090000"))
        self.refused("already certified", lambda log: log["malfunctions"].append(
            {"seq": "1E", "code": "1", "fault": "P", "date": "010627", "time": "090000",
             "miles": "0", "hours": "0", "cmv": "1"}))
        log = copy.deepcopy(self.log)                   # a logout after certifying is no edit
        add(log, "logins", date="010727", time="060100")
        verdict = eld.check_edit(self.data, eld.write_file(log))
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(list(verdict.details["other_lines"]), ["logins"])

    def test_a_first_file_with_no_events(self):
        empty = {key: [] for key in self.log if key not in ("header", "users", "cmvs")}
        verdict = eld.check_edit(eld.write_file(dict(self.log, **empty)), self.data)
        self.assertFalse(verdict)

    def test_a_new_event_does_not_reuse_a_number(self):
        def reuse(log):
            log["events"].append(dict(log["events"][0], seq="F"))
            log["notes"].append({"seq": "F", "username": "sampledriver", "note": "Late entry",
                                 "date": "010627", "time": "060000", "place": ""})
        self.refused("reuses", reuse)


class RecordTest(unittest.TestCase):

    def setUp(self):
        self.logs = logs()
        self.records = make_records(self.logs)

    def check(self, record, previous=None, **changed):
        return eld.check_record(record, previous, **dict(FACTS, **changed))

    def refused(self, why, *args, **changed):
        verdict = self.check(*args, **changed)
        self.assertFalse(verdict)
        self.assertIn(why, verdict.reason)

    def test_the_packet_is_read_off_the_file(self):
        fields = eld.make_packet(self.records[0]["file"], DAY, SALT).fields
        self.assertEqual(set(fields), {"driver_id_hash", "date", "file_sha256", "file_check",
                                       "day_sha256", "eld_registration_id", "usdot",
                                       "previous_root"})
        self.assertEqual((fields["date"], fields["usdot"], fields["eld_registration_id"]),
                         ("2027-01-06", USDOT, "TEST"))
        self.assertNotIn("TESTONLY", str(fields))

    def test_the_driver_hash_needs_the_salt(self):
        one = eld.driver_id_hash("NE", "TEST1", SALT)
        self.assertNotEqual(one, eld.driver_id_hash("NE", "TEST1", "22" * 16))
        self.assertNotEqual(one, eld.driver_id_hash("NE", "TEST2", SALT))
        for bad in ("", None, "11", "zz" * 16):
            with self.assertRaises(ValueError):
                eld.driver_id_hash("NE", "TEST1", bad)

    def test_every_version_passes(self):
        for number, record in enumerate(self.records):
            previous = self.records[number - 1] if number else None
            verdict = self.check(record, previous)
            self.assertTrue(verdict, verdict.reason)
            self.assertEqual(verdict.details["claimed"], MORNING + 600 * number)

    def test_an_uncertified_file_makes_no_packet(self):
        plain = eld.write_file(eld.sample_log(DAY, MORNING))
        with self.assertRaisesRegex(ValueError, "has not certified"):
            eld.make_packet(plain, DAY, SALT)
        late = eld.edit_log(self.logs[0], "12", {"time": "054500"}, "Pre-trip at 0545")
        with self.assertRaisesRegex(ValueError, "after the driver last certified"):
            eld.make_packet(eld.write_file(late), DAY, SALT)
        asked, _ = eld.propose_edit(self.logs[0], "1A", {"time": "133000"}, "Dock papers")
        with self.assertRaisesRegex(ValueError, "still open"):
            eld.make_packet(eld.write_file(eld.certify(asked, DAY, MORNING)), DAY, SALT)
        noon = eld._ripple("010627", "125959", "06")
        early = eld.certify(eld.sample_log(DAY, MORNING), DAY, noon)
        with self.assertRaisesRegex(ValueError, "later than the time the driver certified"):
            eld.make_packet(eld.write_file(early), DAY, SALT)       # the last event is at 1300

    def test_a_day_that_starts_at_noon(self):
        log = eld.sample_log(DAY, MORNING)
        log["header"]["day_start"] = "120000"
        with self.assertRaisesRegex(eld.NotSupported, "events of another day"):
            eld.make_packet(eld.write_file(eld.certify(log, DAY, MORNING)), DAY, SALT)
        for row in log["events"]:
            row["date"] = "010727" if row["time"] < "120000" else "010627"
        record, = make_records([eld.certify(log, DAY, MORNING + 7 * 3600)])
        verdict = self.check(record)
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["outcome"], "match")

    def test_outcomes(self):
        other = copy.deepcopy(self.logs[0])
        other["header"]["shipping"] = "LOAD-TEST-0009"
        records = make_records([self.logs[0], eld.certify(other, DAY, MORNING + 60)])
        verdict = self.check(records[1], records[0])
        self.assertIn("the edit was not checked: the header's shipping", verdict.reason)
        self.assertEqual(verdict.details["outcome"], "not_supported")
        more = exported_again(self.logs[0])
        packet = Packet({"file_sha256": hashlib.sha256(more).hexdigest(), "previous_root": None})
        verdict = self.check({"file": more, "packet": packet.to_private_dict()})
        self.assertEqual(verdict.details["outcome"], "not_supported")
        self.assertEqual(eld.check_file(b"junk").details["outcome"], "not_supported")
        self.assertEqual(eld.check_file(self.records[0]["file"].replace(
            b",083000,", b",083100,")).details["outcome"], "mismatch")
        with self.assertRaises(eld.NotSupported):
            eld.make_packet(b"junk", DAY, SALT)

    def test_the_day_digest(self):
        first, log = eld.day_digest(self.records[0]["file"], DAY), self.logs[0]
        self.assertEqual(eld.day_digest(exported_again(log), DAY), first)
        self.assertNotEqual(eld.day_digest(self.records[1]["file"], DAY), first)
        self.assertNotEqual(eld.day_digest(forged(self.records[0]["file"]), DAY), first)
        for key, change in (("events", {"status": "2"}), ("events", {"lat": "41.00"}),
                            ("certifications", {"time": "060001"}), ("cmvs", {"unit": "102"}),
                            ("users", {"last_name": "Other"})):
            changed = copy.deepcopy(log)
            for row in changed[key]:
                row.update(change)
            self.assertNotEqual(eld.day_digest(eld.write_file(changed), DAY), first, key)
        noted = copy.deepcopy(self.logs[1])
        noted["notes"][0]["note"] = "Another reason"
        self.assertNotEqual(eld.day_digest(eld.write_file(noted), DAY),
                            eld.day_digest(self.records[1]["file"], DAY))
        named = copy.deepcopy(log)
        named["header"]["license_number"] = "TEST9"
        self.assertNotEqual(eld.day_digest(eld.write_file(named), DAY), first)

    def test_the_day_digest_refuses_unclear_numbers(self):
        twice, missing = copy.deepcopy(self.logs[0]), copy.deepcopy(self.logs[0])
        twice["users"].append(dict(twice["users"][0]))
        missing["users"].pop()
        for log, why in ((twice, "same number"), (missing, "not listed")):
            with self.assertRaisesRegex(ValueError, why):
                eld.day_digest(eld.write_file(log), DAY)

    def test_a_packet_from_before_the_day_digest(self):
        fields = eld.make_packet(self.records[0]["file"], DAY, SALT).fields
        del fields["day_sha256"]
        old = dict(self.records[0], packet=Packet(fields).to_private_dict())
        self.assertTrue(self.check(old))
        fields["day_sha256"] = "00" * 32
        self.refused("does not say", dict(old, packet=Packet(fields).to_private_dict()))

    def test_the_label_with_a_day_key(self):
        plain, keyed = (eld.stamp_label(DRIVER.address, DAY, key) for key in (None, KEY))
        self.assertEqual((plain[0], plain[1][:4]), ("eld-cert", "eld-"))
        self.assertEqual((keyed[0], keyed[1][:2], len(keyed[1])), ("record", "r-", 34))
        self.assertNotEqual(keyed, eld.stamp_label(DRIVER.address, DAY, OTHER_KEY))
        self.assertNotEqual(keyed, eld.stamp_label(DRIVER.address, date(2027, 1, 7), KEY))
        for bad in (b"", b"short", "11" * 16, "x" * 32):
            with self.assertRaises(ValueError):
                eld.day_ref(DRIVER.address, DAY, bad)

    def test_a_changed_file_is_refused(self):
        bad = dict(self.records[0], file=forged(self.records[0]["file"]))
        self.refused("SHA-256 differs", bad)

    def test_a_link_must_fit(self):
        first, second, third = self.records
        self.refused("a link is missing", third, first)
        self.refused("a link is missing", second)
        self.refused("a link is missing", first, first)

    def test_another_day_driver_or_carrier_is_refused(self):
        self.refused("has not certified", self.records[0], day=date(2027, 1, 5))
        self.refused("does not say", self.records[0], id_salt="22" * 16)
        self.refused("USDOT", self.records[0], usdot="0000001")

    def test_a_packet_that_disagrees_with_its_file(self):
        fields = eld.make_packet(self.records[0]["file"], DAY, SALT).fields
        for change in ({"usdot": "0000001"}, {"file_check": "0000"}, {"date": "2027-01-05"},
                       {"extra": 1}):
            packet = Packet(dict(fields, **change)).to_private_dict()
            self.refused("does not say", dict(self.records[0], packet=packet))

    def test_an_edit_has_to_be_certified_again(self):
        log = copy.deepcopy(self.logs[1])
        log["certifications"].pop()
        with self.assertRaises(ValueError):
            eld.make_packet(eld.write_file(log), DAY, SALT)
        again = make_records([self.logs[0], self.logs[0]])
        self.refused("did not certify again", again[1], again[0])

    def test_a_bad_edit_is_refused(self):
        log = copy.deepcopy(self.logs[1])
        next(row for row in log["events"] if row["seq"] == "16")["time"] = "092000"
        bad = make_records([self.logs[0], log])
        self.refused("changed in place", bad[1], bad[0])

    def test_nonsense_is_refused_not_raised(self):
        for record in ({}, {"file": None, "packet": self.records[0]["packet"]},
                       {"file": b"x", "packet": None}, {"file": b"x", "packet": {}}, None):
            self.assertFalse(self.check(record))


class PretendLedger:
    """Accounts, stamps and co-signs, with the few answers eld.py asks a server for."""

    def __init__(self, *wallets):
        self.index, self.now, self.next, self.history, self.first = 100, MORNING, {}, [], {}
        for wallet in wallets:
            self.next[wallet.address] = self.first[wallet.address] = 100
            made = {"CreatedNode": {"LedgerEntryType": "AccountRoot", "NewFields": {
                "Account": wallet.address, "Sequence": 100}}}
            self.add({"TransactionType": "Payment", "Account": "rrrrrrrrrrrrrrrrrrrrrhoLvTp",
                      "Fee": "10", "Sequence": 1}, {wallet.address}, AffectedNodes=[made])

    def add(self, tx, touched, place=0, **meta):
        entry = {"hash": net.tx_id({k: v for k, v in tx.items() if k != "date"}),
                 "tx_json": dict(tx, date=self.now), "ledger_index": self.index, "validated": True,
                 "meta": dict({"TransactionResult": "tesSUCCESS", "TransactionIndex": place,
                               "AffectedNodes": []}, **meta)}
        self.history.append((touched, entry))
        return entry["hash"]

    def close(self, seconds):
        self.index, self.now = self.index + 1, self.now + seconds

    def memo(self, root, ref=None, kind=None, day=DAY, driver=DRIVER, key=None):
        label = eld.stamp_label(driver.address, day, key)
        return stamp.build_memo(root, kind or label[0], ref or label[1])

    def stamp(self, wallet, root, after=5, extra=None, **label):
        self.close(after)
        tx = dict(AccountSet(account=wallet.address, sequence=self.next[wallet.address], fee="10",
                             memos=[self.memo(root, **label)]).to_xrpl(), **(extra or {}))
        self.next[wallet.address] += 1
        return self.add(tx, {wallet.address})

    def cosign(self, wallets, root, after=5, **label):
        self.close(after)
        payer = wallets[0].address
        outer_sequence, self.next[payer] = self.next[payer], self.next[payer] + 1
        raws = []
        for wallet in wallets:
            raws.append(dict(AccountSet(account=wallet.address, sequence=self.next[wallet.address],
                                        memos=[self.memo(root, **label)]).to_xrpl(),
                             Fee="0", SigningPubKey="", Flags=net.TF_INNER_BATCH_TXN))
            self.next[wallet.address] += 1
        tx = {"TransactionType": "Batch", "Account": payer, "Fee": "50",
              "Sequence": outer_sequence, "Flags": int(BatchFlag.TF_ALL_OR_NOTHING),
              "RawTransactions": [{"RawTransaction": raw} for raw in raws]}
        tx_hash = self.add(tx, {payer})
        for place, raw in enumerate(raws, 1):
            self.add(raw, {raw["Account"]}, place, ParentBatchID=tx_hash)
        return tx_hash

    def fetch(self, client, tx_hash):
        for _, entry in self.history:
            if entry["hash"] == tx_hash:
                return entry
        raise LookupError("txnNotFound")

    def account_history(self, client, account, first, last):
        return [entry for touched, entry in self.history
                if account in touched and entry["ledger_index"] <= last]

    def ask(self, client, request, not_yet):
        if hasattr(request, "account"):
            return {"account_data": {"Sequence": self.next[request.account]}}
        return {"ledger_index": self.index, "validated": True,
                "ledger": {"close_time": self.now}}

    def run(self, action, *args, device_clock=None, **options):
        with mock.patch.object(eld, "fetch_tx", self.fetch), \
                mock.patch.object(net, "fetch_tx", self.fetch), \
                mock.patch.object(stamp, "fetch_tx", self.fetch), \
                mock.patch.object(handoff, "fetch_tx", self.fetch), \
                mock.patch.object(eld, "account_history", self.account_history), \
                mock.patch.object(eld, "ask_patiently", self.ask), \
                mock.patch.object(net, "ask_patiently", self.ask), \
                mock.patch.object(net, "ripple_now", lambda: device_clock or self.now + 5):
            return action("client", *args, **options)


class OnLedger(unittest.TestCase):
    """Three versions of a day on a pretend ledger. The second one is a co-sign."""

    def setUp(self):
        self.logs = logs()
        self.records = make_records(self.logs)
        self.ledger = PretendLedger(DRIVER, CARRIER, OUTSIDER)
        first, second, third = self.records
        first["tx"] = self.ledger.stamp(DRIVER, first["packet"]["root"])
        second["tx"] = self.ledger.cosign([DRIVER, CARRIER], second["packet"]["root"], 600)
        third["tx"] = self.ledger.stamp(DRIVER, third["packet"]["root"], 600)

    def alone(self, some_logs, ledger=None, waits=(5, 600, 600)):
        """Records for these logs, all stamped by the driver, on a fresh ledger."""
        ledger = ledger or PretendLedger(DRIVER, CARRIER, OUTSIDER)
        records = make_records(some_logs)
        for record, wait in zip(records, waits):
            record["tx"] = ledger.stamp(DRIVER, record["packet"]["root"], wait)
        return records, ledger


class HistoryTest(OnLedger):

    def verify(self, records=None, ledger=None, **changed):
        facts = dict(FACTS, driver=DRIVER.address, carrier=CARRIER.address)
        facts.update(changed)
        return (ledger or self.ledger).run(eld.verify_history, self.records if records is None
                                           else records, **facts)

    def refused(self, why, *args, **changed):
        verdict = self.verify(*args, **changed)
        self.assertFalse(verdict)
        self.assertIn(why, verdict.reason)

    def test_the_whole_history_passes(self):
        verdict = self.verify()
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual([version["signers"] for version in verdict.details["versions"]],
                         [["driver"], ["driver", "carrier"], ["driver"]])

    def test_a_file_changed_without_a_new_record(self):
        for number in range(3):
            records = copy.deepcopy(self.records)
            records[number]["file"] = forged(records[number]["file"])
            self.refused(f"version {number + 1}: this is not the file", records)

    def test_a_missing_link(self):
        first, second, third = self.records
        self.refused("version 2: a link is missing", [first, third])
        self.refused("version 1: a link is missing", [second, third])

    def test_a_version_left_out_at_the_end(self):
        self.refused("signed 3 record(s) for this day", self.records[:2])
        self.refused("signed 3 record(s) for this day", self.records[:1])
        self.refused("no records", [])

    def test_a_second_set_of_books(self):
        other = eld.sample_log(DAY, MORNING)
        next(row for row in other["events"] if row["seq"] == "16")["time"] = "092000"
        books, ledger = self.alone([self.logs[0]])
        more, _ = self.alone([eld.certify(other, DAY, MORNING)], ledger)
        for records in (books, more):
            self.refused("signed 2 record(s) for this day", records, ledger)

    def test_a_time_before_the_version_it_replaces(self):
        late = eld.edit_log(self.logs[0], "12", {"time": "054500"}, "Pre-trip at 0545")
        records, ledger = self.alone([self.logs[0], eld.certify(late, DAY, MORNING - 7200)])
        self.refused("version 2: it claims to be certified at 2027-01-07T10:00:00Z, but the "
                     "version it replaces was stamped only at", records, ledger)

    def test_a_time_long_before_the_stamp(self):
        records, ledger = self.alone([self.logs[0]], waits=(3601,))
        self.refused("the ledger first saw it 3601 seconds later", records, ledger)
        self.assertTrue(self.verify(records, ledger, max_delay=7200))

    def test_a_time_after_the_stamp(self):
        records, ledger = self.alone([eld.certify(eld.sample_log(DAY, MORNING), DAY,
                                                  MORNING + 300)])
        self.refused("after its own stamp", records, ledger)

    def test_a_day_stamped_before_it_happened(self):
        early = MORNING - 48 * 3600
        data = eld.write_file(eld.certify(eld.sample_log(DAY, early), DAY, early))
        fields = eld.make_packet(self.records[0]["file"], DAY, SALT).fields
        packet = Packet(dict(fields, file_sha256=hashlib.sha256(data).hexdigest(),
                             file_check=eld.check_file(data).details["file_check"]))
        ledger = PretendLedger(DRIVER, CARRIER)
        ledger.now = early
        record = {"file": data, "packet": packet.to_private_dict(),
                  "tx": ledger.stamp(DRIVER, packet.root())}
        self.refused("later than the time the driver certified", [record], ledger)
        verdict = ledger.run(eld.verify_roadside, packet.disclose(eld.ROADSIDE_FIELDS), data=data,
                             driver=DRIVER.address, carrier=CARRIER.address, day=DAY)
        self.assertFalse(verdict)
        self.assertIn("later than the time the driver certified", verdict.reason)

    def test_the_wrong_signer(self):
        self.refused("version 2: not signed by", carrier=OUTSIDER.address)
        self.refused("version 1: stamped by", driver=OUTSIDER.address, records=[
            dict(self.records[0], tx=self.ledger.stamp(DRIVER, self.records[0]["packet"]["root"]))])
        self.records[0]["tx"] = self.ledger.stamp(OUTSIDER, self.records[0]["packet"]["root"])
        self.refused("version 1: stamped by")

    def test_the_wrong_kind_or_label(self):
        for label, why in (({"kind": "load"}, "the kind is"), ({"ref": "job-1"}, "the ref is"),
                           ({"day": date(2027, 1, 5)}, "the ref is"),
                           ({"driver": OUTSIDER}, "the ref is")):
            ledger, records = PretendLedger(DRIVER, CARRIER), make_records(self.logs[:1])
            records[0]["tx"] = ledger.stamp(DRIVER, records[0]["packet"]["root"], **label)
            self.refused(why, records, ledger)
            records[0]["tx"] = ledger.cosign((DRIVER, CARRIER), records[0]["packet"]["root"],
                                             **label)
            self.refused(why, records, ledger)

    def test_a_third_signer_or_the_wrong_pair(self):
        for wallets, why in (((DRIVER, CARRIER, OUTSIDER), "also signed by"),
                             ((DRIVER, OUTSIDER), "not signed by"),
                             ((CARRIER, OUTSIDER), "not signed by")):
            ledger, records = PretendLedger(DRIVER, CARRIER, OUTSIDER), make_records(self.logs[:1])
            records[0]["tx"] = ledger.cosign(wallets, records[0]["packet"]["root"])
            self.refused(why, records, ledger)
            if DRIVER in wallets:           # the driver's own part, offered as a lone stamp
                records[0]["tx"] = next(entry["hash"] for _, entry in ledger.history if entry[
                    "meta"].get("ParentBatchID") and entry["tx_json"]["Account"] == DRIVER.address)
                self.refused("name the Batch", records, ledger)

    def test_a_delegate_does_not_speak_for_the_driver(self):
        ledger, records = PretendLedger(DRIVER, CARRIER, OUTSIDER), make_records(self.logs[:1])
        root = records[0]["packet"]["root"]
        records[0]["tx"] = ledger.stamp(DRIVER, root, extra={"Delegate": OUTSIDER.address})
        self.refused("delegate", records, ledger)
        records[0]["tx"] = ledger.stamp(DRIVER, root)
        self.assertTrue(self.verify(records, ledger))   # and it does not spoil the real one

    def test_a_server_that_hides_a_transaction(self):
        self.ledger.stamp(DRIVER, "ab" * 32, kind="load", ref="job-1")
        self.assertTrue(self.verify())                  # other stamps do not matter
        whole = self.ledger.history
        batch = next(entry for entry in whole if entry[1]["tx_json"]["TransactionType"] == "Batch")
        for hidden in (whole[-1], whole[0], batch):
            self.ledger.history = [entry for entry in whole if entry is not hidden]
            with self.assertRaisesRegex(LookupError, "every transaction"):
                self.ledger.run(eld.ledger_records, DRIVER.address, DAY, self.ledger.index)
        self.ledger.history = whole[:-1]
        self.refused("every transaction")

    def test_a_server_that_is_behind(self):
        facts = dict(FACTS, driver=DRIVER.address, carrier=CARRIER.address)
        verdict = self.ledger.run(eld.verify_history, self.records,
                                  device_clock=self.ledger.now + 61, **facts)
        self.assertFalse(verdict)
        self.assertIn("61 seconds apart", verdict.reason)

    def test_outcomes(self):
        self.assertEqual(self.verify().details["outcome"], "match")
        self.assertEqual(self.verify(self.records[:2]).details["outcome"], "mismatch")
        gone = [dict(self.records[0], tx="12" * 32)]
        self.assertEqual(self.verify(gone).details["outcome"], "no_answer")
        self.ledger.history.pop()
        self.assertEqual(self.verify().details["outcome"], "no_answer")

    def keyed(self):
        """The same three versions under a private day key. The second is a co-sign."""
        ledger, records = PretendLedger(DRIVER, CARRIER), make_records(self.logs, KEY)
        for number, record in enumerate(records):
            root = record["packet"]["root"]
            record["tx"] = (ledger.cosign([DRIVER, CARRIER], root, 600, key=KEY) if number == 1
                            else ledger.stamp(DRIVER, root, 600 if number else 5, key=KEY))
        return records, ledger

    def test_a_private_day_key(self):
        records, ledger = self.keyed()
        ledger.stamp(DRIVER, "ab" * 32, day=date(2026, 12, 1), key=KEY)     # another day
        verdict = self.verify(records, ledger, day_key=KEY)
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["ref"], eld.day_ref(DRIVER.address, DAY, KEY))
        self.assertEqual(records[0]["packet"]["fields"]["kind"], "eld-cert")
        self.assertNotIn(eld.KIND.encode().hex().upper(), str(ledger.history).upper())
        self.refused("signed 3 record(s)", records[:2], ledger, day_key=KEY)
        verdict = self.verify(records, ledger)
        self.assertIn("under a private day key", verdict.reason)
        self.assertEqual(verdict.details["outcome"], "not_supported")
        self.refused("the ref is", records, ledger, day_key=OTHER_KEY)

    def test_a_second_key_does_not_hide_a_second_set_of_books(self):
        records, ledger = self.keyed()
        ledger.stamp(DRIVER, "ab" * 32, key=OTHER_KEY)
        self.refused("1 stamp(s) of this account do not fit this day key", records, ledger,
                     day_key=KEY)
        records, ledger = self.keyed()
        ledger.stamp(DRIVER, "ab" * 32)                 # the same day under the plain label
        self.refused("signed 4 record(s)", records, ledger, day_key=KEY)
        self.ledger.stamp(DRIVER, "ab" * 32, key=KEY)   # and the other way round
        self.refused("also stamps under a private day key")
        self.refused("signed 4 record(s)", day_key=KEY)

    def test_a_plain_day_from_before_the_key(self):
        self.ledger.stamp(DRIVER, "ab" * 32, day=date(2027, 1, 7), key=KEY)
        verdict = self.verify(day_key=KEY)
        self.assertTrue(verdict, verdict.reason)
        verdict = self.ledger.run(eld.verify_roadside, Packet.from_private_dict(
            self.records[2]["packet"]).disclose(eld.ROADSIDE_FIELDS), driver=DRIVER.address,
            carrier=CARRIER.address, day=DAY, data=self.records[2]["file"], day_key=KEY)
        self.assertTrue(verdict, verdict.reason)

    def test_accounts_must_be_named(self):
        for driver, carrier in ((None, CARRIER.address), (DRIVER.address, ""),
                                (DRIVER.address, DRIVER.address)):
            with self.assertRaises(ValueError):
                eld.verify_history(None, self.records, driver=driver, carrier=carrier, **FACTS)
            with self.assertRaises(ValueError):
                eld.verify_roadside(None, {}, driver=driver, carrier=carrier, day=DAY, data=None)

    def test_no_transaction_named(self):
        for tx in (None, "", "12" * 32):
            self.refused("not found", [dict(self.records[0], tx=tx)])


class RoadsideTest(OnLedger):
    """The same three versions, seen by a checker who gets three fields and a file."""

    def shown(self, number=2, names=eld.ROADSIDE_FIELDS):
        return Packet.from_private_dict(self.records[number]["packet"]).disclose(names)

    def look(self, shown=None, data=None, ledger=None, **changed):
        facts = dict({"driver": DRIVER.address, "carrier": CARRIER.address, "day": DAY}, **changed)
        return (ledger or self.ledger).run(eld.verify_roadside, shown or self.shown(), data=data,
                                           **facts)

    def turned_away(self, why, *args, **changed):
        verdict = self.look(*args, **changed)
        self.assertFalse(verdict)
        self.assertIn(why, verdict.reason)

    def test_the_latest_version_passes(self):
        verdict = self.look(data=self.records[2]["file"])
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["records"], 3)
        self.assertEqual(set(verdict.details["fields"]), set(eld.ROADSIDE_FIELDS))
        self.assertIn("the fields as signed", self.look().reason)

    def test_an_old_version_is_refused(self):
        self.turned_away("not from the latest of 3", self.shown(0), self.records[0]["file"])

    def test_another_file_is_refused(self):
        good = self.records[2]["file"]
        self.turned_away("not the one that was certified", data=forged(good))
        self.turned_away("not the one that was certified", data=self.records[1]["file"])
        self.turned_away("the file:", data=good.replace(b",083000,", b",083100,"))

    def test_a_fresh_export_passes_by_its_day(self):
        again, shown = exported_again(self.logs[2]), self.shown(names=eld.DAY_FIELDS)
        self.turned_away("not the one that was certified", data=again)      # by its SHA-256
        verdict = self.look(shown, again)
        self.assertTrue(verdict, verdict.reason)
        self.assertIn("the day's events as signed", verdict.reason)
        self.assertTrue(self.look(shown))
        for bad in (forged(again), exported_again(self.logs[1])):
            self.turned_away("not the ones that were certified", shown, bad)
        self.turned_away("not from the latest", self.shown(0, eld.DAY_FIELDS), again)

    def test_a_private_day_key(self):
        ledger, (record,) = PretendLedger(DRIVER, CARRIER), make_records(self.logs[:1], KEY)
        ledger.stamp(DRIVER, record["packet"]["root"], key=KEY)
        shown = Packet.from_private_dict(record["packet"]).disclose(eld.ROADSIDE_FIELDS)
        self.assertTrue(self.look(shown, record["file"], ledger, day_key=KEY))
        verdict = self.look(shown, record["file"], ledger)
        self.assertEqual((verdict.ok, verdict.details["outcome"]), (False, "not_supported"))

    def test_only_the_three_fields(self):
        self.turned_away("exactly", self.shown(names=eld.ROADSIDE_FIELDS + ("usdot",)))
        self.turned_away("exactly", self.shown(names=("date", "file_check")))
        self.turned_away("exactly", self.shown(names=eld.ROADSIDE_FIELDS + ("day_sha256",)))
        changed = self.shown()
        changed["fields"][0]["value"] = "2027-01-05"
        self.turned_away("does not match the root", changed)
        self.turned_away("unreadable", {"fields": None})

    def test_another_day_or_driver(self):
        self.turned_away("signed no record", day=date(2027, 1, 5))
        self.turned_away("signed no record", driver=OUTSIDER.address)
        self.turned_away("not signed by", self.shown(1), carrier=OUTSIDER.address, ledger=(
            self.up_to_the_cosign()))

    def test_a_record_of_another_date_under_this_day(self):
        fields = dict(eld.make_packet(self.records[0]["file"], DAY, SALT).fields)
        other, ledger = Packet(dict(fields, date="2027-01-05")), PretendLedger(DRIVER, CARRIER)
        ledger.stamp(DRIVER, other.root())
        self.turned_away("the record is for 2027-01-05", other.disclose(eld.ROADSIDE_FIELDS),
                         ledger=ledger)

    def up_to_the_cosign(self):
        ledger, records = PretendLedger(DRIVER, CARRIER, OUTSIDER), self.records
        ledger.stamp(DRIVER, records[0]["packet"]["root"])
        ledger.cosign([DRIVER, CARRIER], records[1]["packet"]["root"], 600)
        return ledger

    def test_a_backdated_file_is_refused(self):
        late = eld.edit_log(self.logs[0], "12", {"time": "054500"}, "Pre-trip at 0545")
        self.records, ledger = self.alone([self.logs[0], eld.certify(late, DAY, MORNING - 7200)])
        self.turned_away("was stamped only at", self.shown(1), self.records[1]["file"], ledger)


class BeforeSigningTest(unittest.TestCase):

    def setUp(self):
        self.records = make_records(logs())
        self.root = self.records[1]["packet"]["root"]

    def batch(self, wallets=(DRIVER, CARRIER), root=None, last=900, extra=(), key=None):
        memo = stamp.build_memo(root or self.root, *eld.stamp_label(DRIVER.address, DAY, key))
        inner = [AccountSet(account=wallet.address, sequence=5, fee="0", signing_pub_key="",
                            flags=net.TF_INNER_BATCH_TXN, last_ledger_sequence=last, memos=[memo])
                 for wallet in wallets]
        return Batch(account=wallets[0].address, sequence=4, fee="50",
                     flags=BatchFlag.TF_ALL_OR_NOTHING, raw_transactions=inner + list(extra))

    def check(self, batch, record=1, **options):
        previous = self.records[record - 1] if record else None
        return eld.check_before_signing(batch, self.records[record], previous,
                                        driver=DRIVER.address, carrier=CARRIER.address,
                                        **FACTS, **options)

    def refused(self, why, *args):
        verdict = self.check(*args)
        self.assertFalse(verdict)
        self.assertIn(why, verdict.reason)

    def test_an_honest_request(self):
        verdict = self.check(self.batch())
        self.assertTrue(verdict, verdict.reason)
        self.assertEqual(verdict.details["last_ledger"], 900)

    def test_a_request_under_a_day_key(self):
        self.records = make_records(logs(), KEY)
        self.root = self.records[1]["packet"]["root"]
        self.assertTrue(self.check(self.batch(key=KEY), day_key=KEY))
        self.assertFalse(self.check(self.batch(), day_key=KEY))
        self.refused("private day key", self.batch(key=KEY))

    def test_a_request_for_something_else(self):
        self.refused("not a plain stamp", self.batch(root="ab" * 32))
        self.refused("not a plain stamp", self.batch(extra=[Payment(
            account=CARRIER.address, destination=DRIVER.address, amount="5000000", sequence=6,
            fee="0", signing_pub_key="", flags=net.TF_INNER_BATCH_TXN)]))
        self.refused("not between", self.batch((DRIVER, OUTSIDER)))
        self.refused("not between", self.batch((DRIVER, CARRIER, OUTSIDER)))
        self.refused("never expire", self.batch(last=None))
        self.records[1]["file"] = forged(self.records[1]["file"])
        self.refused("SHA-256 differs", self.batch())


if __name__ == "__main__":
    unittest.main()
