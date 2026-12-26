"""
What FMCSA's public data said about a USDOT number. Optional and read-only.

FMCSA is the US agency that registers carriers and brokers. It publishes a
file of operating authorities on data.transportation.gov. This module asks
that site one question and compares the answer with what a booking says.

    lookup      one GET request: the authorities listed for a USDOT number
    compare     matches, differs, or not checked. No network
    report      a record, and an answer if there is one, as text

There are three answers and no others:

  matches       the data was read, and it shows active authority as named
  differs       the data was read, the company is in it, and something is
                not as named
  not checked   everything else: no answer, an error, a time-out, a layout
                this code does not know, an old copy, or no row for the
                company. It is not a pass, and it is not a mismatch

A match is about a company, not about who is asking. Anyone can give the
number of a real carrier. This module does not touch the ledger, and no other
module here imports it. docs/modules/fmcsa.md has the limits.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlencode

from .identity import usdot_number
from .record import digest

# ---------------------------------------------------------------- the layout
# Read from the set's own metadata on 2026-12-26 (UTC):
#     https://data.transportation.gov/api/views/b7hi-urve.json
# If FMCSA changes the set, this is the part to change.

HOST = "https://data.transportation.gov"
DATASET = "b7hi-urve"           # "Motus Complete Carrier - All With History"

# Our name for each field: the column it comes from, and how to read it.
COLUMNS = {
    "usdot": ("usdot_number", "text"),
    "docket": ("docket_number", "text"),
    "type": ("op_auth_type", "text"),
    "status": ("op_auth_status", "text"),
    "liability_required": ("min_cov_amount", "amount"),
    "liability_on_file": ("bipd_file", "amount"),
    "cargo_required": ("cargo_req", "flag"),
    "cargo_on_file": ("cargo_file", "flag"),
    "bond_required": ("bond_req", "flag"),
    "bond_on_file": ("bond_file", "flag"),
}
ALWAYS_SHOWN = ("usdot", "type", "status")      # the portal leaves empty fields out of a row
FLAGS = {"true": True, "false": False}
STATUSES = ("Active", "Inactive", "Pending", "Withdrawn")

# Every type of authority in the set, and the role it speaks to. None: it does not say.
AUTHORITY_TYPES = {
    "Motor Carrier of Property (Except Household Goods)": "carrier",
    "Motor Carrier of Household Goods": "carrier",
    "Motor Carrier of Passengers": "carrier",
    "Enterprise Motor Carrier of Property (Except Household Goods)": "carrier",
    "Enterprise Motor Carrier of Household Goods": "carrier",
    "Mexico Domiciled Motor Carrier of Property (Except Household Goods)": "carrier",
    "Mexico Domiciled Motor Carrier of Household Goods": "carrier",
    "Mexico Domiciled Private Motor Carrier of Property (Except Household Goods)": "carrier",
    "Broker of Property (Except Household Goods)": "broker",
    "Broker of Household Goods": "broker",
    "Freight Forwarder of Property (Except Household Goods)": "freight forwarder",
    "Freight Forwarder of Household Goods": "freight forwarder",
    "Emergency Temporary Authority": None,
}
# ----------------------------------------------------------- end of the layout

ROLES = ("carrier", "broker")
MATCHES, DIFFERS, NOT_CHECKED = "matches", "differs", "not checked"
MAX_AGE = timedelta(days=3)     # the set is meant to be updated daily
MAX_AHEAD = timedelta(hours=1)  # how far the set's time may be ahead of this machine's clock
MAX_ROWS = 200                  # the most rows for one number was 8 on 2026-12-26
MAX_BYTES = 1_000_000

# fetch(url, timeout) gives back the response headers and the body.
Fetch = Callable[[str, float], Tuple[Mapping[str, str], bytes]]


@dataclass(frozen=True)
class Answer:
    """
    One of three answers, and why. Truthy only for "matches", like a Verdict.
    Read `answer` to tell "differs" from "not checked": they are not the same.
    """
    answer: str
    reason: str
    details: Dict[str, Any] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.answer == MATCHES

    def __str__(self) -> str:
        return f"{_first_line(self.details.get('updated'))}\n{self.answer}: {self.reason}"


# ------------------------------------------------------------ small helpers

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_line(updated: Optional[str]) -> str:
    return (f"Public FMCSA data as of {updated or 'an unknown time'}. Not an FMCSA determination. "
            "It does not show who you are dealing with.")


def _docket(value: Any) -> Optional[Tuple[str, int]]:
    """"MC 000000" as (prefix, integer), or None. FMCSA pads some numbers with zeros."""
    found = (re.fullmatch(r"(MC|FF|MX)[ -]?([0-9]{1,10})", value) if isinstance(value, str)
             else None)
    return (found.group(1), int(found.group(2))) if found else None


def _read_value(value: Any, how: str) -> Any:
    """One value from a row. None if the row does not show it. ValueError if it is not readable."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("a value is not text")
    if how == "flag":
        if value not in FLAGS:
            raise ValueError("a yes-or-no value is neither")
        return FLAGS[value]
    if how == "amount":
        try:
            amount = Decimal(value)
        except InvalidOperation:
            raise ValueError("an amount is not a number") from None
        if not amount.is_finite() or not 0 <= amount < 10 ** 12 or amount != int(amount):
            raise ValueError("an amount is not a whole number")
        return int(amount)
    return value


def _read_rows(body: bytes, usdot: int) -> List[Dict[str, Any]]:
    """The rows as our own fields, in a fixed order. ValueError if the layout is not known."""
    rows = json.loads(body.decode("utf-8"))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("the answer is not a list of rows")
    if len(rows) >= MAX_ROWS:
        raise ValueError("too many rows for one company")
    found = []
    for row in rows:
        entry = {name: _read_value(row.get(column), how)
                 for name, (column, how) in COLUMNS.items()}
        if any(entry[name] is None for name in ALWAYS_SHOWN):
            raise ValueError("a row has no number, type or status")
        if usdot_number(entry.pop("usdot")) != usdot:
            raise ValueError("a row is about another USDOT number")
        if entry["status"] not in STATUSES:
            raise ValueError("a status is not one this code knows")
        found.append(entry)
    return sorted(found, key=lambda entry: json.dumps(entry, sort_keys=True))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would be a second request, perhaps to another site. It becomes an error."""

    def redirect_request(self, *_args: Any, **_named: Any) -> None:
        return None


def _get(url: str, timeout: float) -> Tuple[Mapping[str, str], bytes]:
    """The one GET request. No key, no cookie, and a header that names nobody."""
    request = urllib.request.Request(url, headers={"User-Agent": "python-client",
                                                   "Accept": "application/json"})
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as answer:
        if answer.status != 200:
            raise OSError(f"HTTP {answer.status}")
        return answer.headers, answer.read(MAX_BYTES + 1)


def _why(error: Exception) -> str:
    """A failed request in plain words."""
    if isinstance(error, urllib.error.HTTPError):
        return f"the data portal answered with HTTP error {error.code}"
    cause = getattr(error, "reason", error)
    if isinstance(cause, TimeoutError) or "timed out" in str(cause):
        return "the data portal did not answer in time"
    return f"no answer from the data portal ({type(error).__name__})"


# ------------------------------------------------------------------- the two

def lookup(usdot: str, fetch: Optional[Fetch] = None, timeout: float = 10) -> Dict[str, Any]:
    """
    Ask the public data for one USDOT number. One GET request, no retry.

    Gives back a plain record that can be saved as JSON:

      problem       None, or why nothing could be read. It never raises for this
      authorities   a list. For each one: docket, type, status, and what is
                    required and on file for liability, cargo and bond. None
                    means that the row did not show it
      dataset, source, updated, looked_up     where it is from, and when
      rows_digest   digest() of `authorities`, for an attester's packet

    No phone, email, address or officer is asked for, so none is returned.
    A record alone says nothing about a booking. compare() does that.

    ValueError if `usdot` is not a USDOT number. Letters after it are ignored.
    """
    number = usdot_number(usdot)
    if number is None:
        raise ValueError(f"{usdot!r} is not a USDOT number, such as '0000000' or '0000000B'")
    source = f"{HOST}/resource/{DATASET}.json"
    record: Dict[str, Any] = {
        "usdot": str(number), "dataset": DATASET, "source": source, "updated": None,
        "looked_up": _iso(_now()), "authorities": [], "rows_digest": None, "problem": None}
    url = source + "?" + urlencode({
        "$select": ",".join(column for column, _how in COLUMNS.values()),
        "$where": f"usdot_number='{number}'", "$limit": MAX_ROWS})
    try:
        headers, body = (fetch or _get)(url, timeout)
    except Exception as error:          # whatever went wrong, nothing was read
        record["problem"] = _why(error)
        return record
    try:
        if len(body) > MAX_BYTES:
            raise ValueError("the answer is too long")
        shown = {name.lower(): value for name, value in headers.items()}
        rows = _read_rows(body, number)
        if "last-modified" not in shown:
            raise ValueError("the answer does not say when the data was updated")
        updated = _iso(parsedate_to_datetime(shown["last-modified"]))
        stale = shown.get("x-soda2-data-out-of-date", "false").lower() != "false"
    except (AttributeError, TypeError, ValueError, RecursionError) as error:
        # A JSON error quotes nothing useful, so only our own words are passed on.
        why = str(error) if type(error) is ValueError else "it could not be read"
        record["problem"] = f"unknown layout: {why}"
        return record
    record["updated"] = updated
    if stale:
        record["problem"] = "the data portal says that its copy is out of date"
        return record
    record.update(authorities=rows, rows_digest=digest(rows))
    return record


def _age_problem(updated: str) -> Optional[str]:
    """Why the data is too old to use, or None. Judged now, so a saved record grows old too."""
    moment = datetime.strptime(updated, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    age = _now() - moment
    if age > MAX_AGE:
        return f"an old copy: the data is from {updated}, more than {MAX_AGE.days} days ago"
    if age < -MAX_AHEAD:
        return f"the data is dated {updated}, which is ahead of this machine's clock"
    return None


def _named(rows: List[Dict[str, Any]], what: str) -> str:
    """The different values of one field, for a reason."""
    return ", ".join(sorted({str(row[what]) for row in rows}))


def _judge(rows: List[Dict[str, Any]], role: str, authority_type: Optional[str],
           docket: Optional[str]) -> Tuple[str, str]:
    """The answer for a company that is in the set."""
    fits = [row for row in rows if AUTHORITY_TYPES.get(row["type"]) == role]
    # A type that is new, or that names no role, could be the authority in question.
    unclear = [row for row in rows if AUTHORITY_TYPES.get(row["type"]) is None]
    if authority_type is None and unclear and not any(row["status"] == "Active" for row in fits):
        return NOT_CHECKED, ("it is not known which role this type is for: "
                             + _named(unclear, "type"))
    if not fits:
        return DIFFERS, f"no {role} authority is shown, only: {_named(rows, 'type')}"
    if authority_type is not None:
        typed = [row for row in fits if row["type"] == authority_type]
        if not typed:
            return DIFFERS, f"the type is not {authority_type}, but: {_named(fits, 'type')}"
        fits = typed
    if docket is not None:
        numbered = [row for row in fits if _docket(row["docket"]) == _docket(docket)]
        if not numbered and any(_docket(row["docket"]) is None for row in fits):
            return NOT_CHECKED, "a row shows no docket number that can be read"
        if not numbered:
            return DIFFERS, f"the docket number is not {docket}, but: {_named(fits, 'docket')}"
        fits = numbered
    active = [row for row in fits if row["status"] == "Active"]
    if not active:
        return DIFFERS, f"the {role} authority is not active: {_named(fits, 'status')}"
    ended = {(row["type"], _docket(row["docket"])) for row in fits if row["status"] != "Active"}
    clear = [row for row in active if (row["type"], _docket(row["docket"])) not in ended]
    if not clear:
        return NOT_CHECKED, "the same authority is shown both as active and as not active"
    return MATCHES, (f"active {role} authority is shown: {_named(clear, 'type')}, "
                     f"docket {_named(clear, 'docket')}")


def compare(record: Dict[str, Any], role: str, authority_type: Optional[str] = None,
            docket: Optional[str] = None) -> Answer:
    """
    Compare a record from lookup() with what a booking says. No network.

    `role` is "carrier" or "broker". `authority_type` is one of
    AUTHORITY_TYPES, word for word. Name it if the kind of freight matters:
    without it, authority to carry passengers matches "carrier". `docket` is a
    number such as "MC 000000". All that is named must be in one active row.

    Insurance and bond are in the record. They are not part of the answer.

    ValueError if the caller names a role, a type or a docket number that
    cannot be one. A record that cannot be read is "not checked".
    """
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}, not {role!r}")
    if authority_type is not None and AUTHORITY_TYPES.get(authority_type) != role:
        raise ValueError(f"{authority_type!r} is not a type of {role} authority in this data")
    if docket is not None and _docket(docket) is None:
        raise ValueError(f"{docket!r} is not a docket number, such as 'MC 000000'")
    details: Dict[str, Any] = {}
    try:
        details = {name: record[name] for name in ("usdot", "dataset", "updated", "looked_up")}
        if record["problem"] is not None:
            return Answer(NOT_CHECKED, str(record["problem"]), details)
        if record["dataset"] != DATASET:
            return Answer(NOT_CHECKED, "the record is from another set", details)
        problem = _age_problem(record["updated"])
        if problem is not None:
            return Answer(NOT_CHECKED, problem, details)
        if not record["authorities"]:
            return Answer(NOT_CHECKED, "the company is not in the set", details)
        answer, reason = _judge(record["authorities"], role, authority_type, docket)
    except (AttributeError, KeyError, TypeError, ValueError):
        return Answer(NOT_CHECKED, "the record is not in the form that lookup() makes", details)
    return Answer(answer, reason, details)


def report(record: Dict[str, Any], answer: Optional[Answer] = None) -> str:
    """A record from lookup() as text, and the answer from compare() if you give it."""
    def say(value: Any) -> str:
        if value is None:
            return "not shown"
        return {True: "yes", False: "no"}[value] if isinstance(value, bool) else str(value)

    lines = [_first_line(record["updated"]),
             f"USDOT number {record['usdot']}, set {record['dataset']}, "
             f"looked up {record['looked_up']}"]
    if answer is not None:
        lines.append(f"{answer.answer}: {answer.reason}")
    elif record["problem"] is not None:
        lines.append(f"{NOT_CHECKED}: {record['problem']}")
    elif not record["authorities"]:
        lines.append(f"{NOT_CHECKED}: the company is not in the set")
    for row in record["authorities"]:
        lines.append(f"  {say(row['docket'])}  {row['type']}: {row['status']}")
        for what in ("liability", "cargo", "bond"):
            lines.append(f"      {what}: required {say(row[what + '_required'])}, "
                         f"on file {say(row[what + '_on_file'])}")
    return "\n".join(lines)
