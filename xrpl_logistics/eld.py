"""
Anchoring for ELD records: a driver's certified log, fixed on a neutral clock.

An ELD (electronic logging device) keeps a truck driver's hours. The rule,
49 CFR Part 395, Subpart B, Appendix A, says what its output file looks like
and gives it three levels of check value. Those are sums without a key. They
catch a damaged file, not a forged one: anyone can work them out again, and
some changes do not even move them.

Here the driver, or the driver and the carrier together, sign a hash of the
file on the ledger when the driver certifies the day. After that a changed
file no longer matches, and an edit needs a new record that names the last one.

    sample_log, write_file, check_file      a made-up log, the file, the three checks
    certify                                 the driver certifies the day
    propose_edit, accept_edit, reject_edit  the carrier asks, the driver says yes or no
    edit_log                                the driver's own edit
    check_edit                              what changed between two files
    make_packet, stamp_label                the record that gets stamped, and its label
    day_digest                              one day's events, the same in every export
    check_record, check_before_signing      what a party runs before it signs
    verify_history                          every version of a day, against the ledger
    verify_roadside                         three fields and a file, at the roadside

A log is a plain dict: "header" is one dict, and every other list of the file
is a list of dicts. All values are text, as in the file.

Every check here puts an "outcome" in its details:

    match           it passed
    mismatch        something is not as it was signed, or not as it was asked for
    not_supported   NOT CHECKED. The log may be lawful. This module cannot judge it
    no_answer       NOT CHECKED. The ledger server did not answer, or does not
                    have the transaction

Only the first is a pass. Only the second says anything against a record.

A stamp proves that a file existed, that it has not changed and who signed.
It does not prove that the log is true. A device that lies is stamped too.
Not a certified ELD. docs/modules/eld.md says what follows the rule and what
is simplified.
"""
from __future__ import annotations

import copy
import functools
import hashlib
import hmac
import re
from datetime import date as Date
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from xrpl.clients import JsonRpcClient
from xrpl.core import addresscodec
from xrpl.models.requests import AccountInfo
from xrpl.models.transactions import Batch

from .handoff import check_cosign_batch, verify_cosign_batch
from .net import (RIPPLE_EPOCH, account_history, ask_patiently, fetch_tx, iso_time,
                  validated_ledger)
from .record import Packet, Verdict, canonical, digest, leaf_hash, verify_disclosure
from .stamp import as_stamp, verify_stamp

KIND = "eld-cert"
NEUTRAL_KIND = "record"         # the public kind when the driver uses a private day key
ROADSIDE_FIELDS = ("date", "file_check", "file_sha256")
DAY_FIELDS = ("date", "day_sha256")     # the other choice: it survives a fresh export
MATCH, MISMATCH, NOT_SUPPORTED, NO_ANSWER = "match", "mismatch", "not_supported", "no_answer"
MAX_DELAY = 3600                # seconds allowed from certifying to the stamp, by default
CLOCK_SLACK = 60                # seconds a device's clock may be off from the ledger's

# ---------------------------------------------------- the file, as Appendix A lays it out (4.8.2.1)

HEADER_TITLE, END_TITLE = "ELD File Header Segment:", "End of File:"
HEADER = (
    ("last_name", "first_name", "username", "license_state", "license_number"),
    ("co_last_name", "co_first_name", "co_username"),
    ("unit", "vin", "trailers"),
    ("usdot", "carrier_name", "multiday", "day_start", "utc_offset"),
    ("shipping", "exempt"),
    ("now_date", "now_time", "now_lat", "now_lon", "now_miles", "now_hours"),
    ("registration_id", "eld_id", "authentication", "comment"),
)
EXPORT_FIELDS = HEADER[5] + ("authentication", "comment")   # these change with every export
LISTS = (
    ("users", "User List:", ("number", "account_type", "last_name", "first_name")),
    ("cmvs", "CMV List:", ("number", "unit", "vin")),
    ("events", "ELD Event List:",
     ("seq", "status", "origin", "type", "code", "date", "time", "miles", "hours", "lat", "lon",
      "distance", "cmv", "user", "malfunction", "diagnostic", "event_check")),
    ("notes", "ELD Event Annotations or Comments:",
     ("seq", "username", "note", "date", "time", "place")),
    ("certifications", "Driver's Certification/Recertification Actions:",
     ("seq", "code", "date", "time", "record_date", "cmv")),
    ("malfunctions", "Malfunctions and Data Diagnostic Events:",
     ("seq", "code", "fault", "date", "time", "miles", "hours", "cmv")),
    ("logins", "ELD Login/Logout Report:",
     ("seq", "code", "username", "date", "time", "miles", "hours")),
    ("engine", "CMV Engine Power-Up and Shut Down Activity:",
     ("seq", "code", "date", "time", "miles", "hours", "lat", "lon", "unit", "vin", "trailers",
      "shipping")),
    ("unidentified", "Unidentified Driver Profile Records:",
     ("seq", "status", "origin", "type", "code", "date", "time", "miles", "hours", "lat", "lon",
      "distance", "cmv", "malfunction", "event_check")),
)
# A few shapes from the rule's data dictionary (7.x). Everything else is taken as text.
_DATE = r"(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\d\d"
_TIME = r"([01]\d|2[0-3])[0-5]\d[0-5]\d"
SHAPES = {
    "seq": r"[0-9A-F]{1,4}", "status": "[1-4]", "origin": "[1-4]", "type": "[1-3]", "code": r"\d",
    "date": _DATE, "record_date": _DATE, "now_date": _DATE, "time": _TIME, "now_time": _TIME,
    "day_start": _TIME,
    "event_check": "[0-9A-F]{2}", "utc_offset": "0[4-9]|1[01]", "usdot": r"\d{1,9}",
    "registration_id": "[A-Z0-9]{4}", "eld_id": "[A-Z0-9]{6}",
    "license_state": "[A-Z]{2}", "license_number": "[A-Za-z0-9]{1,20}",
}
ACTIVE, CHANGED, REQUESTED, REJECTED = "1", "2", "3", "4"           # record status (Table 8)
STATUS_MOVES = {(ACTIVE, CHANGED), (REQUESTED, ACTIVE), (REQUESTED, REJECTED)}
BY_ELD, BY_DRIVER, BY_OTHER, ASSUMED = "1", "2", "3", "4"           # record origin (Table 7)
DUTY, DRIVING = "1", "3"        # event type 1 is a change of duty status. Code 3 is driving
HOURLY = "2"                    # event type 2 is the ELD's own record, once an hour of driving
SPECIAL = "3"                   # event type 3 is personal use or a yard move
# Who the log is about. A change to any other header line can be lawful, and is not judged here.
IDENTITY = ("last_name", "first_name", "username", "license_state", "license_number", "usdot",
            "carrier_name")

Log = Dict[str, Any]
Record = Dict[str, Any]         # one version of a day: {"tx", "file", "packet"}


class NotSupported(ValueError):
    """This module cannot judge the log. That says nothing against it."""


def _not_checked(why: str) -> Verdict:
    return Verdict(False, f"not checked: {why}", {"outcome": NOT_SUPPORTED})


def _no_answer(error: LookupError) -> Verdict:
    return Verdict(False, f"the server could not answer ({error})", {"outcome": NO_ANSWER})


def _with_outcome(check: Callable[..., Verdict]) -> Callable[..., Verdict]:
    """Put details["outcome"] in every answer of a check that did not set one itself."""
    @functools.wraps(check)
    def run(*args: Any, **options: Any) -> Verdict:
        verdict = check(*args, **options)
        outcome = MATCH if verdict else verdict.details.get("outcome", MISMATCH)
        return Verdict(verdict.ok, verdict.reason, dict(verdict.details, outcome=outcome))
    return run


# ------------------------------------------------------------ the three check values (4.4.5)

def character_sum(text: str) -> int:
    """Table 3: 1-9 count 1 to 9, A-Z count 17 to 42, a-z count 49 to 74, all else counts 0."""
    return sum(ord(c) - 48 for c in text if re.fullmatch("[1-9A-Za-z]", c))


def _rotate(byte: int) -> int:
    """Eight bits, turned left three times."""
    return (byte << 3 | byte >> 5) & 0xFF


def event_check(event: Dict[str, str], unit: str, username: str) -> str:
    """
    The event data check value (4.4.5.1): the sum over type, code, date, time,
    miles, engine hours, latitude, longitude, truck number and ELD username.
    The low byte of it is turned left three times and XORed with C3.
    """
    names = ("type", "code", "date", "time", "miles", "hours", "lat", "lon")
    total = character_sum("".join(event[name] for name in names) + unit + username)
    return f"{_rotate(total & 0xFF) ^ 0xC3:02X}"


def line_check(line: str) -> str:
    """The line data check value (4.4.5.2), over a line without its own check value."""
    return f"{_rotate(character_sum(line) & 0xFF) ^ 0x96:02X}"


def file_check(line_checks: Sequence[str]) -> str:
    """
    The file data check value (4.4.5.3): the line check values added up as
    numbers. Each of the two low bytes is turned left three times, and the
    result is XORed with 969C.
    """
    total = sum(int(value, 16) for value in line_checks) & 0xFFFF
    return f"{(_rotate(total >> 8) << 8 | _rotate(total & 0xFF)) ^ 0x969C:04X}"


# --------------------------------------------------------------------- write and read a file

def _when(row: Dict[str, str]) -> str:
    """The date and time of a line, written so that a later one sorts after an earlier one."""
    return row["date"][4:] + row["date"][:4] + row["time"]


def _newest_first(rows: List[Dict[str, str]]) -> List[Dict[str, str]]:
    return sorted(rows, reverse=True, key=lambda row: (_when(row), int(row["seq"], 16)))


def _line(row: Dict[str, str], names: Sequence[str]) -> str:
    """One line of the file without its check value. A comma or a line end becomes ';'."""
    return ",".join(re.sub("[,\r\n]", ";", row[name]) for name in names)


def write_file(log: Log) -> bytes:
    """
    The output file for a log, with all three levels of check value worked
    out. ASCII, each line ended by a carriage return. ValueError if the
    result would not pass check_file().
    """
    log = copy.deepcopy(log)
    header, units = log["header"], {row["number"]: row["unit"] for row in log["cmvs"]}
    # A real one is made with the ELD provider's private key. This one is only a hash.
    header["authentication"] = digest({name: value for name, value in header.items()
                                       if name != "authentication"})[:32].upper()
    for key, username in (("events", header["username"]), ("unidentified", "")):
        for row in log[key]:
            row["event_check"] = event_check(row, units[row["cmv"]], username)
    text, checks = HEADER_TITLE + "\r", []

    def add(row: Dict[str, str], names: Sequence[str]) -> str:
        body = _line(row, names)
        checks.append(line_check(body))
        return f"{body},{checks[-1]}\r"

    text += "".join(add(header, names) for names in HEADER)
    for key, title, names in LISTS:
        rows = log[key] if key in ("users", "cmvs") else _newest_first(log[key])
        text += title + "\r" + "".join(add(row, names) for row in rows)
    data = f"{text}{END_TITLE}\r{file_check(checks)}\r".encode("ascii")
    verdict = check_file(data)
    if not verdict:
        raise ValueError(verdict.reason)
    return data


def _row(number: int, line: str,
         names: Sequence[str]) -> Tuple[Dict[str, str], Tuple[int, str, str]]:
    """One data line as a dict, plus (line number, the line without its check, the check)."""
    body, _, check = line.rpartition(",")
    values = body.split(",")
    if len(values) != len(names) or not re.fullmatch("[0-9A-F]{2}", check):
        raise ValueError(f"line {number} does not hold {len(names)} values and a check value")
    row = dict(zip(names, values))
    for name, value in row.items():
        if name in SHAPES and not re.fullmatch(SHAPES[name], value):
            raise ValueError(f"line {number}: {value!r} is not a valid {name}")
    return row, (number, body, check)


def _parse(data: bytes) -> Tuple[Log, List[Tuple[int, str, str]], str]:
    """Take a file apart. Returns (log, its data lines, its file check). ValueError if it cannot."""
    lines = data.decode("ascii").split("\r")
    titles = [HEADER_TITLE] + [title for _, title, _ in LISTS] + [END_TITLE]
    if lines.pop() != "":
        raise ValueError("the last line is not ended by a carriage return")
    if [line for line in lines if line in titles] != titles or lines[0] != HEADER_TITLE:
        raise ValueError("the segment titles are not all there, once each and in order")
    at = [lines.index(title) for title in titles]
    if at[1] != len(HEADER) + 1 or at[-1] != len(lines) - 2:
        raise ValueError("the header has seven lines, and the end of the file has one")
    if not re.fullmatch("[0-9A-F]{4}", lines[-1]):
        raise ValueError("the last line is not a file check value")
    log: Log = {"header": {}}
    seen = []
    for number, names in enumerate(HEADER, 1):
        row, line = _row(number + 1, lines[number], names)
        log["header"].update(row)
        seen.append(line)
    for (key, _, names), start, end in zip(LISTS, at[1:], at[2:]):
        found = [_row(i + 1, lines[i], names) for i in range(start + 1, end)]
        log[key] = [row for row, _ in found]
        seen += [line for _, line in found]
    return log, seen, lines[-1]


@_with_outcome
def check_file(data: bytes) -> Verdict:
    """
    Work out all three levels of check value again and report every mismatch.

    details["mismatches"] lists them in plain words, details["file_check"] is
    the value at the end of the file and details["log"] is what it says. A
    pass means the file is well formed and was not damaged. It does not mean
    nobody changed it: see the top of this module.
    """
    try:
        log, lines, last = _parse(data)
    except (AttributeError, ValueError) as error:
        return Verdict(False, f"not a readable ELD output file: {error}",
                       {"mismatches": [], "outcome": NOT_SUPPORTED})
    wrong = []
    units = {row["number"]: row["unit"] for row in log["cmvs"]}
    for key, username in (("events", log["header"]["username"]), ("unidentified", "")):
        for row in log[key]:
            if row["cmv"] not in units:
                wrong.append(f"event {row['seq']} names a truck that is not in the CMV list")
                continue
            want = event_check(row, units[row["cmv"]], username)
            if row["event_check"] != want:
                wrong.append(f"event {row['seq']}: event check {row['event_check']}, "
                             f"worked out {want}")
    for number, body, check in lines:
        if check != line_check(body):
            wrong.append(f"line {number}: line check {check}, worked out {line_check(body)}")
    want = file_check([check for _, _, check in lines])
    if last != want:
        wrong.append(f"file check {last}, worked out {want}")
    used = _sequence(log)
    if len(set(used)) != len(used):
        wrong.append("two events have the same sequence ID")
    facts = {"mismatches": wrong, "file_check": last, "log": log}
    if wrong:
        return Verdict(False, "; ".join(wrong), facts)
    return Verdict(True, f"{len(lines)} lines, all three levels of check value agree", facts)


def file_name(log: Log, suffix: str = "000000000") -> str:
    """The 25-character name the rule gives an output file (4.8.2.2). It names the driver."""
    header = log["header"]
    digits = [int(c) for c in header["license_number"] if c.isdigit()]
    return (header["last_name"][:5].ljust(5, "_") + header["license_number"][-2:]
            + f"{sum(digits) % 100:02d}" + header["now_date"] + "-" + suffix)


# ------------------------------------------------------------------------- time and sequence

def _local(ripple_time: int, offset: str) -> Tuple[str, str]:
    """A ledger time as the date and time in a file, at the driver's home terminal."""
    moment = datetime.fromtimestamp(ripple_time + RIPPLE_EPOCH - int(offset) * 3600, timezone.utc)
    return moment.strftime("%m%d%y"), moment.strftime("%H%M%S")


def _ripple(date: str, time: str, offset: str) -> int:
    """The other way round."""
    moment = datetime.strptime(date + time, "%m%d%y%H%M%S").replace(tzinfo=timezone.utc)
    return int(moment.timestamp()) - RIPPLE_EPOCH + int(offset) * 3600


def _sequence(log: Log) -> List[int]:
    """The sequence ID of every event in the file."""
    return [int(row["seq"], 16) for key in ("events", "certifications", "malfunctions", "logins",
                                            "engine", "unidentified") for row in log[key]]


def _next_seq(log: Log) -> str:
    return f"{max(_sequence(log)) + 1:X}"


# ------------------------------------------------------------------------ a made-up driver-day

SAMPLE_DAY = (      # type, code, origin, time, miles, engine hours, latitude, longitude
    ("5", "1", BY_ELD, "054500", 0, "0.0", "40.00", "-100.00"),        # login
    ("6", "1", BY_ELD, "055000", 0, "0.0", "40.00", "-100.00"),        # engine on
    ("1", "4", BY_DRIVER, "060000", 0, "0.2", "40.00", "-100.00"),     # on duty: pre-trip
    ("1", "3", BY_ELD, "063000", 0, "0.7", "40.00", "-100.00"),        # driving
    ("2", "1", BY_ELD, "073000", 58, "1.7", "40.00", "-99.00"),        # hourly record
    ("1", "4", BY_DRIVER, "080000", 85, "2.2", "40.00", "-98.50"),     # on duty: fuel
    ("1", "3", BY_ELD, "083000", 85, "2.7", "40.00", "-98.50"),        # driving
    ("2", "1", BY_ELD, "093000", 143, "3.7", "40.00", "-97.50"),
    ("2", "1", BY_ELD, "103000", 201, "4.7", "40.00", "-96.50"),
    ("1", "4", BY_DRIVER, "113000", 259, "5.7", "40.00", "-95.50"),    # on duty: unloading
    ("1", "1", BY_DRIVER, "130000", 259, "7.2", "40.00", "-95.50"),    # off duty
    ("6", "3", BY_ELD, "130500", 259, "7.3", "40.00", "-95.50"),       # engine off
    ("5", "2", BY_ELD, "131000", 259, "7.3", "40.00", "-95.50"),       # logout
)


def sample_log(day: Date, now: int) -> Log:
    """
    One made-up driver-day, 5.5 hours at the wheel, not yet certified. `now` is the
    moment of export in Ripple seconds. Every name and number in it is fake.
    """
    date, offset = day.strftime("%m%d%y"), "06"
    truck = {"unit": "101", "vin": "-TESTVIN0000000000", "trailers": "TRL0001"}
    now_date, now_time = _local(now, offset)
    log: Log = {key: [] for key, _, _ in LISTS}
    log["header"] = dict(
        truck, last_name="Driver", first_name="Sample", username="sampledriver",
        license_state="NE", license_number="TESTONLY000123", co_last_name="", co_first_name="",
        co_username="", usdot="0000000", carrier_name="Example Carrier LLC", multiday="8",
        day_start="000000", utc_offset=offset, shipping="LOAD-TEST-0008", exempt="0",
        now_date=now_date, now_time=now_time, now_lat="40.00", now_lon="-95.50",
        now_miles="100259", now_hours="5007.3", registration_id="TEST", eld_id="TEST01",
        authentication="", comment="")
    log["users"] = [
        {"number": "2", "account_type": "S", "last_name": "Clerk", "first_name": "Example"},
        {"number": "1", "account_type": "D", "last_name": "Driver", "first_name": "Sample"}]
    log["cmvs"] = [{"number": "1", "unit": truck["unit"], "vin": truck["vin"]}]
    for seq, (kind, code, origin, time, miles, hours, lat, lon) in enumerate(SAMPLE_DAY, 0x10):
        row = {"seq": f"{seq:X}", "code": code, "date": date, "time": time,
               "miles": str(miles), "hours": hours}
        total = dict(row, miles=str(100000 + miles), hours=f"{5000 + float(hours):.1f}")
        if kind == "5":
            log["logins"].append(dict(total, username="sampledriver"))
        elif kind == "6":
            log["engine"].append(dict(total, lat=lat, lon=lon, shipping="LOAD-TEST-0008",
                                      **truck))
        else:
            log["events"].append(dict(row, type=kind, origin=origin, status=ACTIVE, lat=lat,
                                      lon=lon, distance="0", cmv="1", user="1", malfunction="0",
                                      diagnostic="0"))
    return log


def certify(log: Log, day: Date, at: int) -> Log:
    """
    The driver certifies a day, at a moment in Ripple seconds. Code 1 is the
    first time, 2 the second and so on, up to 9. Returns a new log.
    """
    log = copy.deepcopy(log)
    header, record_date = log["header"], day.strftime("%m%d%y")
    date, time = _local(at, header["utc_offset"])
    earlier = [row for row in log["certifications"] if row["record_date"] == record_date]
    log["certifications"].append({
        "seq": _next_seq(log), "code": str(min(len(earlier) + 1, 9)), "date": date, "time": time,
        "record_date": record_date, "cmv": "1"})
    header.update(now_date=date, now_time=time)
    return log


# ------------------------------------------------------------------------------------- edits

def _event(log: Log, seq: str) -> Dict[str, str]:
    found = [row for row in log["events"] if row["seq"] == seq]
    if not found:
        raise ValueError(f"there is no event {seq}")
    return found[0]


def _new_version(log: Log, seq: str, changes: Dict[str, str], note: str, status: str, origin: str,
                 user: str, username: str) -> Tuple[Log, Dict[str, str]]:
    """A copy of the log with one new event, made from event `seq`, and its annotation."""
    if not 4 <= len(note) <= 60:
        raise ValueError("an edit needs an annotation of 4 to 60 characters")
    log = copy.deepcopy(log)
    new = dict(_event(log, seq), **changes)
    new.update(seq=_next_seq(log), status=status, origin=origin, user=user)
    log["events"].append(new)
    log["notes"].append({"seq": new["seq"], "username": username, "note": note,
                         "date": new["date"], "time": new["time"], "place": ""})
    return log, new


def propose_edit(log: Log, seq: str, changes: Dict[str, str], note: str) -> Tuple[Log, str]:
    """
    The carrier asks for a change to one event. The event stays as it is. The
    proposal is a new event with status 3 and origin 3. Returns the new log
    and the sequence ID of the proposal.
    """
    log, new = _new_version(log, seq, changes, note, REQUESTED, BY_OTHER, "2", "exampleclerk")
    return log, new["seq"]


def _checked(before: Log, after: Log) -> Log:
    verdict = check_edit(write_file(before), write_file(after))
    if verdict.details["outcome"] == NOT_SUPPORTED:
        raise NotSupported(verdict.reason)
    if not verdict:
        raise ValueError(f"edit refused: {verdict.reason}")
    return after


def accept_edit(log: Log, seq: str, proposal: str) -> Log:
    """
    The driver accepts a proposal: the old event becomes inactive (status 2)
    and the proposal active. ValueError if check_edit() refuses the result.
    The driver still has to certify the day again.
    """
    after = copy.deepcopy(log)
    if _event(after, proposal)["status"] != REQUESTED or _event(after, seq)["status"] != ACTIVE:
        raise ValueError("accept a requested change, to an active event")
    _event(after, proposal)["status"], _event(after, seq)["status"] = ACTIVE, CHANGED
    return _checked(log, after)


def reject_edit(log: Log, proposal: str) -> Log:
    """
    The driver says no to a proposal (395.30(d)). It stays in the file with
    status 4, and the event it was about stays active. Once the driver has
    certified again and stamped, the refusal has a date nobody can move.
    """
    after = copy.deepcopy(log)
    if _event(after, proposal)["status"] != REQUESTED:
        raise ValueError("reject a requested change")
    _event(after, proposal)["status"] = REJECTED
    return _checked(log, after)


def edit_log(log: Log, seq: str, changes: Dict[str, str], note: str) -> Log:
    """The driver's own edit (origin 2). Nothing is overwritten. Refused as accept_edit() is."""
    after, _ = _new_version(log, seq, changes, note, ACTIVE, BY_DRIVER, "1",
                            log["header"]["username"])
    _event(after, seq)["status"] = CHANGED
    return _checked(log, after)


def _driving_ends(log: Log) -> Dict[str, str]:
    """For each active stretch of driving the ELD recorded itself: when it ended."""
    duty = _newest_first([row for row in log["events"]
                          if row["type"] == DUTY and row["status"] == ACTIVE])[::-1]
    ends = [_when(row) for row in duty[1:]] + ["still going"]
    return {row["seq"]: end for row, end in zip(duty, ends)
            if row["code"] == DRIVING and row["origin"] == BY_ELD}


def _unsupported_edit(old: Log, new: Log) -> Optional[str]:
    """
    A change the rule can allow and this module does not judge. None if there
    is none. Only asked once _edit_problem() has found nothing else wrong.
    """
    for name, value in old["header"].items():
        if name not in EXPORT_FIELDS and new["header"][name] != value:
            return f"the header's {name} was changed, and the rule allows some such changes"
    if old["users"] != new["users"] or old["cmvs"] != new["cmvs"]:
        return "the user list or the CMV list was changed, and a new line can be lawful"
    known = {row["seq"] for row in old["events"]}
    fresh = [row for row in new["events"] if row["seq"] not in known]
    if any(row["origin"] == ASSUMED for row in fresh):
        return "driving was taken over from the unidentified driver records"
    if any(row["type"] == SPECIAL for row in fresh):
        return ("a new event is personal use or a yard move, not a duty status that a person "
                "entered")
    if old["header"]["co_username"] and _driving_problem(old, new):
        return f"team drivers may correct who drove, and here {_driving_problem(old, new)}"
    return None


def _driving_problem(old: Log, new: Log) -> Optional[str]:
    """Whether driving that the ELD recorded itself was replaced or shortened."""
    after = {row["seq"]: row for row in new["events"]}
    for row in old["events"]:
        if row["seq"] in _driving_ends(old) and after[row["seq"]]["status"] != ACTIVE:
            return f"event {row['seq']} is driving the ELD recorded itself, and may not be replaced"
    ends = _driving_ends(new)
    if any(ends[seq] < end for seq, end in _driving_ends(old).items()):
        return "driving time that the ELD recorded itself was shortened"
    return None


def _edit_problem(old: Log, new: Log) -> Optional[str]:
    """Why `new` is not an allowed next version of `old`. None if nothing speaks against it."""
    for name in IDENTITY:
        if new["header"][name] != old["header"][name]:
            return f"the header's {name} was changed"
    if any(row not in new[key] for key in ("users", "cmvs") for row in old[key]):
        return "a line of the user list or the CMV list is gone or was changed"
    known = {row["seq"] for row in old["events"]}
    assumed = any(row["origin"] == ASSUMED for row in new["events"] if row["seq"] not in known)
    certified = max((_when(row) for row in old["certifications"]), default="")
    for key, title, _ in LISTS:
        if key == "unidentified" and assumed:
            continue                    # those lines change when a driver takes them over
        if key != "events" and any(row not in new[key] for row in old[key]):
            return f"a line of the original is gone or was changed ({title[:-1]})"
        # Only the ELD writes these lists. It can add what happened since, and nothing older.
        if key not in ("users", "cmvs", "events", "notes", "certifications") and any(
                row not in old[key] and _when(row) < certified for row in new[key]):
            return f"a line was added for a time already certified ({title[:-1]})"
    after = {row["seq"]: row for row in new["events"]}
    for row in old["events"]:
        now = after.get(row["seq"])
        if now is None:
            return f"event {row['seq']} was erased"
        if dict(now, status=row["status"]) != row:
            return f"event {row['seq']} was changed in place"
        if now["status"] != row["status"] and (row["status"], now["status"]) not in STATUS_MOVES:
            return f"event {row['seq']} went from status {row['status']} to {now['status']}"
        if (row["type"], row["origin"]) == (HOURLY, BY_ELD) and now["status"] != row["status"]:
            return f"event {row['seq']} is the ELD's own hourly record, and may not be replaced"
    fresh = set(after) - {row["seq"] for row in old["events"]}
    if any(int(seq, 16) <= max(_sequence(old), default=0) for seq in fresh):
        return "a new event reuses an old sequence number"
    noted = {seq for seq in fresh if after[seq]["origin"] != ASSUMED}
    if not noted <= {row["seq"] for row in new["notes"] if 4 <= len(row["note"].strip()) <= 60}:
        return "a new event has no annotation of 4 to 60 characters"
    if any(after[seq]["type"] not in (DUTY, SPECIAL) or after[seq]["origin"] == BY_ELD
           for seq in fresh):
        return "a new event is not a duty status that a person entered"
    before = {row["seq"]: row["status"] for row in old["events"]}
    turned_on = [seq for seq, row in after.items()
                 if row["status"] == ACTIVE and before.get(seq) != ACTIVE]
    if len(turned_on) < sum(status == ACTIVE and after[seq]["status"] == CHANGED
                            for seq, status in before.items()):
        return "an event was made inactive with nothing in its place"
    return None if old["header"]["co_username"] else _driving_problem(old, new)


@_with_outcome
def check_edit(before: bytes, after: bytes) -> Verdict:
    """
    Compare two versions of a file. A driver runs this on what the carrier
    sends, and verify_history() runs it on every pair of versions.

    It passes only if both files pass check_file(), every line of the first
    is still in the second, no event was changed except in its status, every
    new event is a duty status that a person entered, with a new sequence ID
    and an annotation, no event was made inactive without a new one, and
    nothing that the ELD recorded itself was replaced, shortened or added for
    a time already certified.

    A change that the rule can allow and this module does not judge gives the
    outcome "not_supported": the shipping, trailer or other header lines, a
    new line in the user or CMV list, team drivers' corrections, driving taken
    over from the unidentified records, personal use and yard moves.

    details["added"] and details["replaced"] say what the edit does to the
    events. details["other_lines"] holds every new line in the other lists,
    such as an annotation or a certification.
    """
    files = [check_file(before), check_file(after)]
    for name, verdict in zip(("first", "second"), files):
        if not verdict:
            return Verdict(False, f"the {name} file: {verdict.reason}",
                           {"outcome": verdict.details["outcome"]})
    old, new = (verdict.details["log"] for verdict in files)
    problem = _edit_problem(old, new)
    if problem is not None:
        return Verdict(False, problem)
    unknown = _unsupported_edit(old, new)
    if unknown is not None:
        return _not_checked(unknown)
    known = {row["seq"]: row["status"] for row in old["events"]}
    added = [row for row in new["events"] if row["seq"] not in known]
    replaced = [row["seq"] for row in new["events"]
                if row["status"] == CHANGED and known.get(row["seq"]) != CHANGED]
    others = {key: [row for row in new[key] if row not in old[key]] for key, _, _ in LISTS
              if key != "events"}
    return Verdict(True, f"nothing erased; {len(added)} event(s) added, {len(replaced)} replaced, "
                         f"{sum(map(len, others.values()))} new line(s) in other lists",
                   {"added": added, "replaced": replaced,
                    "other_lines": {key: rows for key, rows in others.items() if rows}})


# -------------------------------------------------------------- the record that gets stamped

def day_ref(driver: str, day: Date, day_key: Optional[bytes] = None) -> str:
    """
    The public label of a driver-day, worked out from the driver's account and
    the date. A verifier works it out too, so nobody can offer a label of
    their own choosing, and one account has one set of records for a day.

    Without `day_key` anyone who knows the account can test any date. With
    one, 32 random bytes that the driver keeps for good, only somebody who
    was given the key can.
    """
    facts = {"driver": driver, "date": day.isoformat()}
    if day_key is None:
        return "eld-" + digest(facts)[:32]
    if not isinstance(day_key, bytes) or len(day_key) != 32:
        raise ValueError("day_key is 32 random bytes")
    return "r-" + hmac.new(day_key, canonical(facts), hashlib.sha256).hexdigest()[:32]


def stamp_label(driver: str, day: Date, day_key: Optional[bytes] = None) -> Tuple[str, str]:
    """
    The public (kind, ref) to stamp a driver-day with. With a `day_key` the
    kind is the plain word "record", and the packet says what it really is.
    The account and the time of the stamp stay public either way.
    """
    return KIND if day_key is None else NEUTRAL_KIND, day_ref(driver, day, day_key)


def driver_id_hash(state: str, number: str, id_salt: str) -> str:
    """The driver's license as a salted hash. Keep the 16-byte salt (hex) private."""
    return leaf_hash("driver_license", [state, number], _salt(id_salt)).hex()


def _salt(id_salt: str) -> bytes:
    if not isinstance(id_salt, str) or not re.fullmatch("[0-9a-f]{32}", id_salt):
        raise ValueError("id_salt is 16 bytes, written as 32 lowercase hex characters")
    return bytes.fromhex(id_salt)


def _in_day(log: Log, day: Date, row: Dict[str, str]) -> bool:
    """
    Whether a line falls in the 24 hours that begin on this date at the time
    the carrier picked (395.8(f)(8)). That a day is named after the date it
    begins on is our reading.
    """
    start, end = (moment.strftime("%y%m%d") + log["header"]["day_start"]
                  for moment in (day, day + timedelta(days=1)))
    return start <= _when(row) < end


def _certified(log: Log, day: Date) -> Dict[str, str]:
    """
    The line in which the driver last certified this day. ValueError if there
    is no good one, NotSupported if the file covers more than this day.
    """
    rows = [row for row in log["certifications"] if row["record_date"] == day.strftime("%m%d%y")]
    if not rows:
        raise ValueError(f"the driver has not certified {day.isoformat()}")
    if not all(_in_day(log, day, row) for row in log["events"]):
        raise NotSupported("the file holds events of another day, and this reads one day in a file")
    last = max(rows, key=lambda row: int(row["seq"], 16))
    if any(int(row["seq"], 16) > int(last["seq"], 16) for row in log["events"]):
        raise ValueError("an event was added after the driver last certified")
    if any(row["status"] == REQUESTED for row in log["events"]):
        raise ValueError("a requested change is still open")
    if any(_when(row) > _when(last) for row in log["events"]):
        raise ValueError("an event is later than the time the driver certified it")
    return last


def claimed_time(log: Log, day: Date) -> int:
    """When the driver last certified this day by the file's own clock, in Ripple seconds."""
    last = _certified(log, day)
    return _ripple(last["date"], last["time"], log["header"]["utc_offset"])


def _only(log: Log, day: Date) -> Log:
    """The log with the events, notes and certifications of one day, out of a file with more."""
    events = [row for row in log["events"] if _in_day(log, day, row)]
    numbers = {row["seq"] for row in events}
    return dict(log, events=events, notes=[row for row in log["notes"] if row["seq"] in numbers],
                certifications=[row for row in log["certifications"]
                                if row["record_date"] == day.strftime("%m%d%y")])


def day_digest(data: bytes, day: Date) -> str:
    """
    SHA-256 of one day's events, with their record status, annotations and
    certifications, and of who the log is about. It leaves out what changes
    from one export to the next, so a fresh export of the same day gives the
    same value, and so does a file that covers other days too.

    Users and trucks are written out, because their numbers in the file can
    change. NOT covered: logins, engine and malfunction lines, unidentified
    driving, the shipping and trailer numbers. ValueError if it cannot be read.
    """
    log = _only(_parse(data)[0], day)
    lists = {}
    for key in ("users", "cmvs"):
        lists[key] = {row["number"]: {name: value for name, value in row.items()
                                      if name != "number"} for row in log[key]}
        if len(lists[key]) != len(log[key]):
            raise ValueError("two lines of the user list or the CMV list have the same number")

    def rows(key: str) -> List[Dict[str, Any]]:
        written = []
        for row in sorted(log[key], key=lambda row: (int(row["seq"], 16), canonical(row))):
            line: Dict[str, Any] = {name: value for name, value in row.items()
                                    if name != "event_check"}
            for name, table in (("user", "users"), ("cmv", "cmvs")):
                if name in line:
                    if line[name] not in lists[table]:
                        raise ValueError(f"line {row['seq']} names a {name} that is not listed")
                    line[name] = lists[table][line[name]]
            written.append(line)
        return written

    header = {name: log["header"][name] for name in IDENTITY + ("day_start", "utc_offset")}
    return digest({"date": day.isoformat(), "header": header, "events": rows("events"),
                   "notes": rows("notes"), "certifications": rows("certifications")})


def make_packet(data: bytes, day: Date, id_salt: str, previous_root: Optional[str] = None,
                day_key: Optional[bytes] = None) -> Packet:
    """
    The record for one version of a day. Everything in it is read off the
    file, so the two cannot disagree. `previous_root` is the root of the
    version this one replaces, and None for the first. Give `day_key` if the
    record will be stamped under one: the packet then holds the real kind.
    ValueError if the file fails check_file() or the driver has not certified
    it as it stands.
    """
    checked = check_file(data)
    if not checked:
        unread = checked.details["outcome"] == NOT_SUPPORTED
        raise (NotSupported if unread else ValueError)(checked.reason)
    log = checked.details["log"]
    _certified(log, day)
    header = log["header"]
    return Packet({
        **({} if day_key is None else {"kind": KIND}),
        "driver_id_hash": driver_id_hash(header["license_state"], header["license_number"],
                                         id_salt),
        "date": day.isoformat(),
        "file_sha256": hashlib.sha256(data).hexdigest(),
        "file_check": checked.details["file_check"],
        "day_sha256": day_digest(data, day),
        "eld_registration_id": header["registration_id"],
        "usdot": header["usdot"],
        "previous_root": previous_root,
    })


def _key_of(record: Record, day_key: Optional[bytes]) -> Optional[bytes]:
    """The day key if this record uses it. A record without "kind" has the plain label."""
    return day_key if "kind" in record["packet"]["fields"] else None


@_with_outcome
def check_record(record: Record, previous: Optional[Record] = None, *, day: Date, id_salt: str,
                 usdot: str, day_key: Optional[bytes] = None) -> Verdict:
    """
    One version of a day, checked without the ledger. `record` holds "file"
    (bytes) and "packet" (from Packet.to_private_dict()). `previous` is the
    version before it, or None for the first.

    It passes only if the packet says exactly what the file says, for this
    day, driver and USDOT number, it names the previous version's root, and
    the change from that version passes check_edit() and was certified again.
    details holds "root" and "claimed", the time the driver certified
    according to the file, in Ripple seconds. A packet from before
    "day_sha256" was added still passes without it.
    """
    try:
        packet, data = Packet.from_private_dict(record["packet"]), record["file"]
        fields = packet.fields
        if fields.get("file_sha256") != hashlib.sha256(data).hexdigest():
            return Verdict(False, "this is not the file that was certified: its SHA-256 differs")
        earlier = None if previous is None else Packet.from_private_dict(previous["packet"]).root()
        if fields.get("previous_root") != earlier:
            return Verdict(False, "a link is missing: this version names another previous record "
                                  "than the one shown before it")
        if "kind" in fields and day_key is None:
            raise NotSupported("this record is stamped under a private day key. Ask for it")
        wanted = make_packet(data, day, id_salt, earlier, _key_of(record, day_key)).fields
        if "day_sha256" not in fields:
            del wanted["day_sha256"]
        if fields != wanted:
            return Verdict(False, "the packet does not say what the file says")
        if fields["usdot"] != usdot:
            return Verdict(False, f"the file is for USDOT number {fields['usdot']}, not {usdot}")
        log = _parse(data)[0]
        claimed = claimed_time(log, day)
        if previous is not None:
            edited = check_edit(previous["file"], data)
            if not edited:
                if edited.details["outcome"] == NOT_SUPPORTED:
                    return Verdict(False, f"the edit was {edited.reason}", edited.details)
                return Verdict(False, f"the edit is not allowed: {edited.reason}")
            if _certified(log, day) == _certified(_parse(previous["file"])[0], day):
                return Verdict(False, "the driver did not certify again after the edit")
    except NotSupported as error:
        return _not_checked(str(error))
    except KeyError as error:
        return Verdict(False, f"unreadable record: {error} is missing")
    except (TypeError, ValueError, AttributeError) as error:
        return Verdict(False, f"the record does not hold up: {error}")
    return Verdict(True, f"certified at {iso_time(claimed)} by the file's own clock",
                   {"root": packet.root(), "claimed": claimed})


@_with_outcome
def check_before_signing(batch: Batch, record: Record, previous: Optional[Record] = None, *,
                         driver: str, carrier: str, day: Date, id_salt: str, usdot: str,
                         day_key: Optional[bytes] = None) -> Verdict:
    """
    What a party runs before it approves a co-sign that the other side built.
    It passes only if check_record() does, the Batch holds one plain stamp of
    this record from the driver and one from the carrier and nothing else,
    and the approval expires. details["last_ledger"] says when. Look at it:
    this has no network, so it cannot tell that the end is far off.
    """
    checked = check_record(record, previous, day=day, id_salt=id_salt, usdot=usdot,
                           day_key=day_key)
    if not checked:
        return checked
    asked = check_cosign_batch(batch, checked.details["root"],
                               *stamp_label(driver, day, _key_of(record, day_key)))
    if not asked:
        return asked
    if set(asked.details["accounts"]) != {driver, carrier}:
        return Verdict(False, "the Batch is not between this driver and this carrier")
    if asked.details["last_ledger"] is None:
        return Verdict(False, "the approval would never expire")
    return Verdict(True, "a co-sign of this record by driver and carrier, and no more",
                   dict(checked.details, last_ledger=asked.details["last_ledger"]))


# ------------------------------------------------------------------------- against the ledger

def _need_names(driver: str, carrier: str) -> None:
    """Stop a caller who left an account open."""
    if driver == carrier or not all(isinstance(name, str) and addresscodec.is_valid_classic_address(
            name) for name in (driver, carrier)):
        raise ValueError("name the driver's and the carrier's account, two XRPL addresses")


def _tip(client: JsonRpcClient) -> int:
    """The latest validated ledger. LookupError if it is old: a later record could be missing."""
    return validated_ledger(client, CLOCK_SLACK)[0]


def _first_sequence(entry: Dict[str, Any], account: str) -> Optional[int]:
    """The sequence number an account started with, if this transaction created it."""
    for node in entry["meta"]["AffectedNodes"]:
        made = node.get("CreatedNode", {})
        if (made.get("LedgerEntryType") == "AccountRoot"
                and made["NewFields"]["Account"] == account):
            return made["NewFields"]["Sequence"]
    return None


def _key_problem(driver: str, times: List[int], refs: List[str],
                 day_key: Optional[bytes]) -> Optional[str]:
    """
    Whether the account's neutral stamps could hide a second set of books. With
    the key, each must be the label of some day: from a year before the first
    of them to the day after the last. One that is not was made with another key.
    """
    if not refs:
        return None
    if day_key is None:
        return "this account also stamps under a private day key. Ask the driver for it"
    first, last = (datetime.fromtimestamp(time + RIPPLE_EPOCH, timezone.utc).date()
                   for time in (min(times), max(times)))
    known = {day_ref(driver, first + timedelta(days=n), day_key)
             for n in range(-366, (last - first).days + 2)}
    strange = sum(ref not in known for ref in refs)
    return (f"{strange} stamp(s) of this account do not fit this day key. There may be another key"
            if strange else None)


def ledger_records(client: JsonRpcClient, driver: str, day: Date, until: int,
                   day_key: Optional[bytes] = None) -> List[Dict[str, Any]]:
    """
    Every record of this day that the driver's account ever stamped, up to ledger
    `until`, oldest first: {"tx", "root", "kind", "ref", "close_time",
    "ledger_index"}. "tx" is the stamp, or the Batch it was in.

    An account's transactions are numbered without a gap, from its creation
    on. LookupError unless the server shows every one of them, because a
    missing one could be a version nobody mentioned.

    With a `day_key` it finds records under the keyed and the plain label.
    NotSupported if the account has stamps of kind "record" and no key was
    given, or the key does not explain all of them.
    """
    history = account_history(client, driver, -1, until)
    account = ask_patiently(client, AccountInfo(account=driver, ledger_index=until),
                            "lgrNotFound")["account_data"]
    own = [entry for entry in history if entry["tx_json"]["Account"] == driver]
    first = _first_sequence(history[0], driver) if history else None
    if first is None or sorted(entry["tx_json"].get("Sequence", 0) for entry in own) != list(
            range(first, account["Sequence"])):
        raise LookupError("it does not show every transaction the driver ever sent")
    found, times, refs = [], [], []
    labels = {stamp_label(driver, day), stamp_label(driver, day, day_key)}
    for entry in own:
        try:
            stamped = as_stamp(entry)
        except ValueError:
            continue                    # not a stamp at all
        if stamped["result"] != "tesSUCCESS" or stamped["delegate"] is not None:
            continue
        kind, ref = stamped["memo"]["kind"], stamped["memo"].get("ref")
        if kind == NEUTRAL_KIND:
            times.append(stamped["close_time"])
            refs.append(ref)
        if (kind, ref) in labels:
            found.append((entry["meta"]["TransactionIndex"], {
                "tx": stamped["parent_batch"] or stamped["hash"], "root": stamped["memo"]["root"],
                "kind": kind, "ref": ref,
                "close_time": stamped["close_time"], "ledger_index": stamped["ledger_index"]}))
    problem = _key_problem(driver, times, refs, day_key)
    if problem is not None:
        raise NotSupported(problem)
    found.sort(key=lambda item: (item[1]["ledger_index"], item[0]))
    return [facts for _, facts in found]


def _signed(client: JsonRpcClient, tx_hash: str, root: str, driver: str, carrier: str,
            label: Tuple[str, str]) -> Verdict:
    """
    Signed by the driver alone in a stamp, or by exactly the driver and the
    carrier in a Batch. details["signers"] says which.
    """
    try:
        batch = fetch_tx(client, tx_hash)["tx_json"]["TransactionType"] == "Batch"
    except LookupError as error:
        return Verdict(False, f"transaction not found ({error})", {"outcome": NO_ANSWER})
    kind, ref = label
    if batch:
        signed = verify_cosign_batch(client, tx_hash, root, [driver, carrier], expected_kind=kind,
                                     expected_ref=ref, exact_accounts=True)
    else:
        signed = verify_stamp(client, tx_hash, root, driver, expected_kind=kind, expected_ref=ref)
    if not signed:
        return signed
    if not batch and (signed.details["type"] != "AccountSet"
                      or signed.details["parent_batch"] is not None):
        return Verdict(False, "not a plain stamp: name the Batch it was part of")
    return Verdict(True, signed.reason, dict(
        signed.details, signers=["driver", "carrier"] if batch else ["driver"]))


def _clock_problem(claimed: int, stamped: int, before: Optional[int],
                   max_delay: int) -> Optional[str]:
    """Why the time a driver claims does not fit the ledger's clock. None if it does."""
    if before is not None and claimed < before - CLOCK_SLACK:
        return (f"it claims to be certified at {iso_time(claimed)}, but the version it replaces "
                f"was stamped only at {iso_time(before)}")
    if claimed > stamped + CLOCK_SLACK:
        return (f"it claims to be certified at {iso_time(claimed)}, after its own stamp at "
                f"{iso_time(stamped)}")
    if stamped - claimed > max_delay:
        return (f"it claims to be certified at {iso_time(claimed)}, but the ledger first saw it "
                f"{stamped - claimed} seconds later, at {iso_time(stamped)}")
    return None


@_with_outcome
def verify_history(client: JsonRpcClient, records: Sequence[Record], *, driver: str, carrier: str,
                   day: Date, id_salt: str, usdot: str, max_delay: int = MAX_DELAY,
                   day_key: Optional[bytes] = None) -> Verdict:
    """
    Check every version of a driver-day, oldest first, against the ledger.
    Each record holds "tx" (the stamp or the co-sign), "file" and "packet".

    It passes only if
      1. every version passes check_record() against the one before it,
      2. every version was signed by the driver alone, or by exactly the
         driver and the carrier, with the kind and ref of stamp_label(),
      3. the time each file claims fits the ledger's clock: not before the
         version it replaces was stamped, and not more than `max_delay`
         seconds before its own stamp,
      4. the driver's account never stamped another record for this day. The
         search covers that account from its first transaction on.

    details["versions"] says who signed each version and when. A pass says
    nothing about whether the log is true, and nothing about records under
    another account.
    """
    _need_names(driver, carrier)
    if not records:
        return Verdict(False, "no records were shown")
    versions: List[Dict[str, Any]] = []
    for number, record in enumerate(records, 1):
        previous = records[number - 2] if number > 1 else None
        checked = check_record(record, previous, day=day, id_salt=id_salt, usdot=usdot,
                               day_key=day_key)
        if not checked:
            return Verdict(False, f"version {number}: {checked.reason}",
                           {"outcome": checked.details["outcome"]})
        root, claimed = checked.details["root"], checked.details["claimed"]
        label = stamp_label(driver, day, _key_of(record, day_key))
        try:
            signed = _signed(client, record.get("tx"), root, driver, carrier, label)
        except LookupError as error:
            return _no_answer(error)
        if not signed:
            return Verdict(False, f"version {number}: {signed.reason}", signed.details)
        facts = signed.details
        before = versions[-1]["close_time"] if versions else None
        problem = _clock_problem(claimed, facts["close_time"], before, max_delay)
        if problem is not None:
            return Verdict(False, f"version {number}: {problem}")
        versions.append({"tx": facts["hash"], "root": root, "signers": facts["signers"],
                         "claimed": iso_time(claimed), "close_time": facts["close_time"],
                         "stamped": facts["close_time_iso"], "ledger_index": facts["ledger_index"]})
    try:
        until = max(_tip(client), versions[-1]["ledger_index"])
        on_ledger = ledger_records(client, driver, day, until, day_key)
    except LookupError as error:
        return _no_answer(error)
    except NotSupported as error:
        return _not_checked(str(error))
    if [(found["tx"], found["root"]) for found in on_ledger] != [
            (version["tx"], version["root"]) for version in versions]:
        return Verdict(False, f"the driver signed {len(on_ledger)} record(s) for this day, and the "
                              f"{len(versions)} shown are not all of them in order")
    return Verdict(True, f"{len(versions)} version(s), the last one stamped "
                         f"{versions[-1]['stamped']}, and no other for this day",
                   {"ref": label[1], "root": versions[-1]["root"], "versions": versions})


@_with_outcome
def verify_roadside(client: JsonRpcClient, shown: Dict[str, Any], *, driver: str, carrier: str,
                    day: Date, data: Optional[bytes], max_delay: int = MAX_DELAY,
                    day_key: Optional[bytes] = None) -> Verdict:
    """
    What a roadside checker runs. `shown` is packet.disclose(ROADSIDE_FIELDS)
    or packet.disclose(DAY_FIELDS) for the latest version. `data` is the file
    the checker was handed, or None to check the fields alone.

    With ROADSIDE_FIELDS it has to be the very file that was stamped. With
    DAY_FIELDS a fresh export will do, and only what day_digest() covers is
    compared.

    The checker names the driver, the carrier and the day. The record itself
    is looked up on the ledger, and it is the latest one the driver signed for
    that day, so an old version is refused. It passes only if `shown` holds
    exactly one of those two sets of fields, they match that record, and the
    file, if there is one, matches them and claims a time that fits the
    ledger's clock, as in verify_history().

    details["records"] is how many records the ledger holds for the day. More
    than one means the log was edited. The reasons take the whole history.
    """
    _need_names(driver, carrier)
    try:
        on_ledger = ledger_records(client, driver, day, _tip(client), day_key)
        if not on_ledger:
            return Verdict(False, "the driver has signed no record for this day")
        latest = on_ledger[-1]
        signed = _signed(client, latest["tx"], latest["root"], driver, carrier,
                         (latest["kind"], latest["ref"]))
    except LookupError as error:
        return _no_answer(error)
    except NotSupported as error:
        return _not_checked(str(error))
    if not signed:
        return signed
    matched = verify_disclosure(latest["root"], shown)
    if not matched:
        return Verdict(False, f"not from the latest of {len(on_ledger)} record(s) for this day: "
                              f"{matched.reason}")
    fields = matched.details["fields"]
    if set(fields) not in (set(ROADSIDE_FIELDS), set(DAY_FIELDS)):
        return Verdict(False, "the driver must show exactly " + ", ".join(ROADSIDE_FIELDS)
                       + ", or " + " and ".join(DAY_FIELDS))
    if fields["date"] != day.isoformat():
        return Verdict(False, f"the record is for {fields['date']}, not {day.isoformat()}")
    by_day = "day_sha256" in fields
    if data is not None:
        checked = check_file(data)
        if not checked:
            return Verdict(False, f"the file: {checked.reason}",
                           {"outcome": checked.details["outcome"]})
        log = checked.details["log"]
        try:
            if by_day:
                if day_digest(data, day) != fields["day_sha256"]:
                    return Verdict(False, "the events of this day in the file are not the ones "
                                          "that were certified")
                log = _only(log, day)
        except ValueError as error:
            return Verdict(False, f"the file: {error}")
        if not by_day and (hashlib.sha256(data).hexdigest(), checked.details["file_check"]) != (
                fields["file_sha256"], fields["file_check"]):
            return Verdict(False, "the file handed over is not the one that was certified")
        try:
            claimed = claimed_time(log, day)
        except NotSupported as error:
            return _not_checked(str(error))
        except ValueError as error:
            return Verdict(False, f"the file: {error}")
        before = on_ledger[-2]["close_time"] if len(on_ledger) > 1 else None
        problem = _clock_problem(claimed, latest["close_time"], before, max_delay)
        if problem is not None:
            return Verdict(False, problem)
    what = "the fields" if data is None else "the day's events" if by_day else "the file"
    return Verdict(True, f"{what} as signed by "
                         f"{' and '.join(signed.details['signers'])} at "
                         f"{signed.details['close_time_iso']}, the latest of {len(on_ledger)}",
                   {"fields": fields, "records": len(on_ledger), "tx": latest["tx"],
                    "signers": signed.details["signers"]})
