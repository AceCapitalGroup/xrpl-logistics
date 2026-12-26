"""
Livestock hauls: how many head got on, how many got off, in what state, and
how long they stood on the truck.

A haul has two records. Each is a Packet (see record.py), and only its root
goes on the ledger.

    load record     signed by the seller's side and the driver at the chute
    unload record   signed by the receiver and the driver, and by the buyer
                    if there is one. It carries the load record's root.

Every stamp of one haul has the same ref: a random public haul id. On the
road the driver stamps the load record's root again, as "rest-start" and
"rest-end". The ledger's clock then says how long the animals stood.

    make_load_record, make_unload_record    the two records
    premises_hash                           a premises ID as a salted hash
    check_load_signing, check_unload_signing    what a party runs before it signs
    shared_numbers                          death loss and shrink, in Decimal
    make_proof                              what to hand someone who will check
    verify_haul                             both records, the link, the numbers
    road_clock, verify_road                 28 hours, and the rest that resets it
    verify_brand                            certificate number and head count only

Every verifier wants the accounts and the ref named. It reads the driver's
account from its first transaction on, and refuses a haul that has two load
records or two unload records. A pass never means that the count was true.
"""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Context, Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from xrpl.clients import JsonRpcClient
from xrpl.core import addresscodec
from xrpl.models.transactions import Batch

from .handoff import check_cosign_batch, verify_cosign_batch
from .net import fetch_tx, full_history, validated_ledger
from .record import Packet, Verdict, digest, hex32, verify_disclosure
from .stamp import as_stamp, check_ref, parse_memo, plain_problem, stamp_problem

LOAD, UNLOAD = "livestock-load", "livestock-unload"         # the kinds of stamp
REST_START, REST_END = "rest-start", "rest-end"
HOUR = 3600
ROAD_LIMIT = 28 * HOUR          # seconds on the truck without a full rest
REST_NEEDED = 5 * HOUR          # seconds off the truck that count as a full rest

LOAD_COUNTS = ("head_count",)
UNLOAD_COUNTS = ("head_received", "dead_on_arrival", "downers")
TEXTS = ("lot_id", "animal_class", "brand_certificate_number", "trailer_id")
DIGESTS = ("brand_certificate_sha256", "vet_certificate_sha256", "origin_premises_hash",
           "destination_premises_hash", "load_root")
LOAD_FIELDS = {*LOAD_COUNTS, *TEXTS, *DIGESTS, "weights"} - {"load_root"}
UNLOAD_FIELDS = {*UNLOAD_COUNTS, "load_root", "weights"}
BRAND_FIELDS = ("brand_certificate_number", "head_count")   # all a brand inspector is shown

EXACT = Context(prec=60, rounding=ROUND_HALF_UP)


# ----------------------------------------------------------------- the records

def premises_hash(premises_id: str, salt: str) -> str:
    """
    A premises ID as a salted hash. `salt` is 16 random bytes in hex, kept by
    whoever may show the ID later. The other parties see only the hash.
    """
    if not isinstance(premises_id, str) or not premises_id:
        raise ValueError("a premises ID is text")
    if not isinstance(salt, str) or not re.fullmatch("[0-9a-f]{32}", salt):
        raise ValueError("a salt is 16 bytes, written as 32 lowercase hex characters")
    return digest({"premises_id": premises_id, "salt": salt})


def make_load_record(fields: Dict[str, Any]) -> Packet:
    """
    What got on the truck. Needs exactly the fields in LOAD_FIELDS.

    head_count  whole number, at least 1
    weights     {"gross_lb", "tare_lb", "net_lb"} off the scale, whole
                pounds, net = gross - tare. None if nobody weighed.
    The texts in TEXTS, and SHA-256 digests: the brand inspection
    certificate, the veterinary certificate, and two premises_hash() values.
    """
    return _make(fields, LOAD_FIELDS)


def make_unload_record(load_root: str, fields: Dict[str, Any]) -> Packet:
    """
    What got off the truck, tied to one load record by its root.

    head_received    animals alive when unloaded, walking or not
    dead_on_arrival  animals found dead on the truck
    downers          how many of head_received could not walk off
    weights          as in the load record, for the animals received alive.
                     None if nobody weighed, or if none arrived alive.
    """
    return _make(dict(fields, load_root=hex32(load_root)), UNLOAD_FIELDS)


def _make(fields: Dict[str, Any], wanted: set) -> Packet:
    """A Packet with exactly these fields, each well formed. ValueError if not."""
    if set(fields) != wanted:
        raise ValueError("this record needs exactly these fields: " + ", ".join(sorted(wanted)))
    problem = _fields_problem(fields)
    if problem is not None:
        raise ValueError(problem)
    return Packet(fields)


def _whole(value: Any, least: int) -> bool:
    return type(value) is int and value >= least


def _weights_ok(value: Any) -> bool:
    """True for a scale ticket that adds up, or None."""
    if value is None:
        return True
    return (isinstance(value, dict) and set(value) == {"gross_lb", "tare_lb", "net_lb"}
            and all(_whole(pounds, 1) for pounds in value.values())
            and value["net_lb"] == value["gross_lb"] - value["tare_lb"])


def _fields_problem(fields: Dict[str, Any]) -> Optional[str]:
    """Why any of these fields, from either record, is malformed. None if they are fine."""
    for name, value in fields.items():
        if name in LOAD_COUNTS and not _whole(value, 1):
            return f"{name} must be a whole number of at least 1"
        if name in UNLOAD_COUNTS and not _whole(value, 0):
            return f"{name} must be a whole number"
        if name in TEXTS and not (isinstance(value, str) and value):
            return f"{name} must be text"
        if name in DIGESTS and not (isinstance(value, str)
                                    and re.fullmatch("[0-9a-f]{64}", value)):
            return f"{name} must be 64 lowercase hex characters"
        if name == "weights" and not _weights_ok(value):
            return "weights must be whole pounds with net = gross - tare, or None"
    if set(UNLOAD_COUNTS) <= set(fields):
        if fields["downers"] > fields["head_received"]:
            return "more downers than animals received alive"
        if not fields["head_received"] and not fields["dead_on_arrival"]:
            return "an unload record needs at least one animal, alive or dead"
        if not fields["head_received"] and fields.get("weights") is not None:
            return "weights are for animals received alive, and there were none"
    return None


# ----------------------------------------------------------------- the numbers

def _percent(part: int, whole: int) -> Decimal:
    """part / whole in percent, to two places. One division, so it is rounded once."""
    return EXACT.quantize(EXACT.divide(Decimal(100 * part), Decimal(whole)), Decimal("0.01"))


def shared_numbers(load: Dict[str, Any], unload: Dict[str, Any]) -> Dict[str, Any]:
    """
    What both sides can work out from the same two records.

    death_loss_percent   dead on arrival, of the head loaded
    head_missing         loaded, less alive, less dead. Below zero if more
                         animals got off than got on.
    shrink_percent       what the average live animal lost in weight
    weight_loss_percent  what the whole load lost in net weight, with the
                         dead and the missing animals in it

    Two weights are needed for the last two. Without them, both are None.
    When every animal arrives alive, they are equal.
    """
    loaded, alive, dead = load["head_count"], unload["head_received"], unload["dead_on_arrival"]
    numbers = {"head_loaded": loaded, "head_received": alive, "dead_on_arrival": dead,
               "downers": unload["downers"], "head_missing": loaded - alive - dead,
               "death_loss_percent": _percent(dead, loaded),
               "shrink_percent": None, "weight_loss_percent": None}
    if load.get("weights") and unload.get("weights"):
        before, after = load["weights"]["net_lb"], unload["weights"]["net_lb"]
        # 1 - (after / alive) / (before / loaded), written as one fraction.
        numbers["shrink_percent"] = _percent(before * alive - after * loaded, before * alive)
        numbers["weight_loss_percent"] = _percent(before - after, before)
    return numbers


def _numbers_text(numbers: Dict[str, Any]) -> str:
    """The numbers in one line."""
    shrink = numbers["shrink_percent"]
    return (f"{numbers['head_loaded']} loaded, {numbers['head_received']} alive "
            f"({numbers['downers']} down), {numbers['dead_on_arrival']} dead, "
            f"{numbers['head_missing']} missing; death loss {numbers['death_loss_percent']}%, "
            + ("shrink not known without two weights" if shrink is None else f"shrink {shrink}%"))


# ------------------------------------------------------- pieces of the verifiers

def _need_names(ref: Any, *accounts: Any) -> None:
    """Stop a caller who left a ref or an account open, or named one account twice."""
    if check_ref(ref) is None:
        raise ValueError("name the ref you expect")
    if not all(isinstance(a, str) and addresscodec.is_valid_classic_address(a) for a in accounts):
        raise ValueError("name every account you expect, as an XRPL address")
    if len(set(accounts)) != len(accounts):
        raise ValueError("the parties to one record must be different accounts")


def make_proof(load: Packet, load_tx: str, unload: Optional[Packet] = None,
               unload_tx: Optional[str] = None, weights: bool = True) -> Dict[str, Any]:
    """
    What a verifier needs: the co-signs, the counts, and the weights unless
    weights=False. No certificate, lot, trailer or premises is shown. For an
    insurer who should see counts only, pass weights=False.
    """
    extra = ("weights",) if weights else ()
    proof = {"load_tx": load_tx, "load": load.disclose(LOAD_COUNTS + extra)}
    if unload is not None:
        proof.update(unload_tx=unload_tx,
                     unload=unload.disclose(("load_root",) + UNLOAD_COUNTS + extra))
    return proof


def _root_on_ledger(client: JsonRpcClient, tx_hash: str) -> str:
    """The root a co-sign claims. Nothing is checked yet. ValueError if it is not a Batch."""
    entries = fetch_tx(client, tx_hash)["tx_json"].get("RawTransactions")
    if not entries:
        raise ValueError("it is not a Batch")
    return parse_memo(entries[0]["RawTransaction"])["root"]


def _read_record(client: JsonRpcClient, proof: Dict[str, Any], name: str, kind: str,
                 accounts: Sequence[str], ref: str, needed: Sequence[str]) -> Verdict:
    """
    One record of the proof: co-signed by exactly these accounts, with this
    kind and ref, and the fields shown belong to it. The root comes from the
    ledger, not from the proof.
    """
    if not proof.get(name) or not proof.get(name + "_tx"):
        return Verdict(False, f"the proof has no {name} record")
    try:
        root = _root_on_ledger(client, proof[name + "_tx"])
    except ValueError as error:
        return Verdict(False, f"{name} record: {error}")
    signed = verify_cosign_batch(client, proof[name + "_tx"], root, accounts, expected_kind=kind,
                                 expected_ref=ref, exact_accounts=True)
    if not signed:
        return Verdict(False, f"{name} record: {signed.reason}")
    matched = verify_disclosure(root, proof[name])
    if not matched:
        return Verdict(False, f"{name} record: {matched.reason}")
    fields = matched.details["fields"]
    missing = [field for field in needed if field not in fields]
    problem = "it must show " + ", ".join(missing) if missing else _fields_problem(fields)
    if problem is not None:
        return Verdict(False, f"{name} record: {problem}")
    return Verdict(True, signed.reason, dict(signed.details, root=root, fields=fields))


def _said(tx_json: Dict[str, Any]) -> Optional[Tuple[str, Optional[str]]]:
    """The (kind, ref) an account stamped itself. None for a delegate's or a relayed stamp."""
    try:
        memo = parse_memo(tx_json)
    except ValueError:
        return None
    return None if "Delegate" in tx_json or "bundle" in memo else (memo["kind"], memo.get("ref"))


def _cosigned(client: JsonRpcClient, history: List[Dict[str, Any]], kind: str, ref: str,
              others: Sequence[str]) -> List[str]:
    """
    Every Batch in which the driver and one of the others both stamped this
    kind and ref. It takes both, so neither can add a second record alone:
    what the driver stamped without them does not count.
    """
    found = []
    for entry in history:
        batch = entry["meta"].get("ParentBatchID")
        if (batch is None or batch in found or _said(entry["tx_json"]) != (kind, ref)
                or entry["meta"]["TransactionResult"] != "tesSUCCESS"):
            continue
        inner = [raw["RawTransaction"] for raw in fetch_tx(client, batch)["tx_json"][
            "RawTransactions"]]
        if any(tx["Account"] in others and _said(tx) == (kind, ref) for tx in inner):
            found.append(batch)
    return found


def _read_haul(client: JsonRpcClient, proof: Any, seller: str, driver: str,
               receiver: Optional[str], buyer: Optional[str], ref: str) -> Verdict:
    """
    Check the load record and, if a receiver is named, the unload record and
    the link between them. Then read every transaction the driver ever sent,
    and refuse if there is a second record of either kind.

    details: "load", "unload" (or None), "history" (what the driver sent) and
    "now" (the close time of the latest ledger).
    """
    if not isinstance(proof, dict):
        return Verdict(False, "the proof is not readable")
    try:
        load = _read_record(client, proof, "load", LOAD, [seller, driver], ref, LOAD_COUNTS)
        if not load:
            return load
        found, unload = [(load, LOAD, [seller])], None
        if receiver is not None:
            others = [receiver] + ([buyer] if buyer is not None else [])
            unload = _read_record(client, proof, "unload", UNLOAD, others + [driver], ref,
                                  ("load_root",) + UNLOAD_COUNTS)
            if not unload:
                return unload
            if unload.details["fields"]["load_root"] != load.details["root"]:
                return Verdict(False, "the unload record points at a different load root")
            if unload.details["ledger_index"] <= load.details["ledger_index"]:
                return Verdict(False, "the unload record is not later than the load record")
            found.append((unload, UNLOAD, others))
        latest, now = validated_ledger(client)
        # A public server can be a ledger behind the one that showed the records.
        latest = max([latest] + [record.details["ledger_index"] for record, _, _ in found])
        history = full_history(client, driver, latest)
        for record, kind, others in found:
            records = _cosigned(client, history, kind, ref, others)
            if records != [record.details["hash"]]:
                return Verdict(False, f"{len(records)} {kind} records exist for this haul, "
                                      "and there must be one")
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    return Verdict(True, "the records stand", {
        "load": load.details, "unload": unload and unload.details, "history": history, "now": now})


# -------------------------------------------------------------- before signing

def _check_signing(client: JsonRpcClient, batch: Batch, copy: Dict[str, Any], kind: str,
                   wanted: set, counts: Sequence[str], counted: Dict[str, int],
                   others: Sequence[str], driver: str, ref: str) -> Verdict:
    """The part both signing checks share."""
    if set(counted) != set(counts):
        raise ValueError("say what you counted yourself: " + ", ".join(counts))
    try:
        packet = Packet.from_private_dict(copy)
        _make(packet.fields, wanted)
    except (KeyError, TypeError, ValueError) as error:
        return Verdict(False, f"the record is not good: {error}")
    for name in counts:
        if packet.fields[name] != counted[name]:
            return Verdict(False, f"the record says {name} {packet.fields[name]}, "
                                  f"and this party counted {counted[name]}")
    asked = check_cosign_batch(batch, packet.root(), kind, ref, client=client)
    if not asked:
        return asked
    if set(asked.details["accounts"]) != {driver, *others}:
        return Verdict(False, "the Batch is not between exactly the parties named")
    try:
        history = full_history(client, driver, validated_ledger(client)[0])
        if _cosigned(client, history, kind, ref, others):
            return Verdict(False, f"this haul already has a {kind} record")
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    return Verdict(True, "the record says what this party counted, and the Batch holds no more. "
                         "The weights and papers were not compared: read them",
                   {"root": packet.root(), "fields": packet.fields,
                    "last_ledger": asked.details["last_ledger"]})


def check_load_signing(client: JsonRpcClient, batch: Batch, copy: Dict[str, Any], *,
                       counted: Dict[str, int], seller: str, driver: str, ref: str) -> Verdict:
    """
    What a party runs before it signs a load record somebody else drew up.

    batch    the co-sign it was asked to approve
    copy     the whole record, as Packet.to_private_dict() gives it
    counted  this party's own count: {"head_count": n}

    It passes only if the record is complete, says what this party counted,
    the Batch is a plain co-sign of its root by exactly seller and driver
    that expires soon, and the haul has no load record yet. The rest of the
    record is in details["fields"], for a person to read.
    """
    _need_names(ref, seller, driver)
    return _check_signing(client, batch, copy, LOAD, LOAD_FIELDS, LOAD_COUNTS, counted,
                          [seller], driver, ref)


def check_unload_signing(client: JsonRpcClient, batch: Batch, copy: Dict[str, Any],
                         proof: Dict[str, Any], *, counted: Dict[str, int], seller: str,
                         driver: str, receiver: str, ref: str,
                         buyer: Optional[str] = None) -> Verdict:
    """
    The same for an unload record. `counted` needs head_received,
    dead_on_arrival and downers. `proof` is make_proof() of the load record:
    it must stand on the ledger, and the unload record must carry its root.
    """
    others = [receiver] + ([buyer] if buyer is not None else [])
    _need_names(ref, seller, driver)
    _need_names(ref, driver, *others)
    load = _read_haul(client, proof, seller, driver, None, None, ref)
    if not load:
        return load
    checked = _check_signing(client, batch, copy, UNLOAD, UNLOAD_FIELDS, UNLOAD_COUNTS, counted,
                             others, driver, ref)
    if checked and checked.details["fields"]["load_root"] != load.details["load"]["root"]:
        return Verdict(False, "the unload record points at a different load root")
    return checked


# ------------------------------------------------------------ the finished haul

def verify_haul(client: JsonRpcClient, proof: Dict[str, Any], *, seller: str, driver: str,
                receiver: str, ref: str, buyer: Optional[str] = None) -> Verdict:
    """
    Check a haul from the chute to the pens. `proof` comes from make_proof().

    It passes only if seller and driver (and nobody else) co-signed the load
    record, receiver and driver (and the buyer, if one is named, and nobody
    else) co-signed the unload record later on, that record carries the load
    record's root, the fields shown belong to the two, and the driver never
    co-signed another load record for this ref with the seller, or another
    unload record with the receiver or the buyer.

    A pass does not mean that all went well: read details["numbers"], which
    shared_numbers() worked out.
    """
    _need_names(ref, seller, driver)
    _need_names(ref, driver, receiver, *([buyer] if buyer is not None else []))
    haul = _read_haul(client, proof, seller, driver, receiver, buyer, ref)
    if not haul:
        return haul
    load, unload = haul.details["load"], haul.details["unload"]
    numbers = shared_numbers(load["fields"], unload["fields"])
    return Verdict(True, _numbers_text(numbers), {
        "numbers": numbers, "load_root": load["root"], "unload_root": unload["root"],
        "loaded": load["close_time_iso"], "unloaded": unload["close_time_iso"],
        "unload_accounts": unload["accounts"]})


def verify_brand(client: JsonRpcClient, load_tx: str, shown: Dict[str, Any],
                 seen: Dict[str, Any], *, seller: str, driver: str, ref: str) -> Verdict:
    """
    What a brand inspector runs on a truck under way. `shown` is
    load.disclose(BRAND_FIELDS), from the driver. `seen` holds the certificate
    number on the paper and the head the inspector counted, under the same two
    names.

    It passes only if seller and driver co-signed the one load record of this
    haul, `shown` holds those two fields and no other, they match its root,
    and they equal what was seen. Once the driver has stamped an unload it
    refuses, or old papers would pass for a new load. A haul that never got an
    unload record still passes: look at the loading time in the reason.
    """
    _need_names(ref, seller, driver)
    if set(seen) != set(BRAND_FIELDS):
        raise ValueError("say what you saw: " + ", ".join(BRAND_FIELDS))
    haul = _read_haul(client, {"load_tx": load_tx, "load": shown}, seller, driver, None, None, ref)
    if not haul:
        return haul
    load = haul.details["load"]
    if set(load["fields"]) != set(BRAND_FIELDS):
        return Verdict(False, "the driver must show exactly " + ", ".join(BRAND_FIELDS))
    if any(_said(entry["tx_json"]) == (UNLOAD, ref) for entry in haul.details["history"]):
        return Verdict(False, "the driver has already stamped the unloading of this haul")
    for name in BRAND_FIELDS:
        if load["fields"][name] != seen[name]:
            return Verdict(False, f"{name}: signed {load['fields'][name]}, seen {seen[name]}")
    return Verdict(True, f"certificate number and head count are as signed at loading, "
                         f"{load['close_time_iso']}", {"fields": load["fields"]})


# ----------------------------------------------------------------- on the road

def _duration(seconds: int) -> str:
    """Seconds as hours, minutes and seconds, such as 28:00:05."""
    return f"{seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def road_clock(loaded: int, rests: Sequence[Tuple[str, int]], end: int, arrived: bool,
               limit: int = ROAD_LIMIT, rest: int = REST_NEEDED) -> Dict[str, Any]:
    """
    How long the animals stood on the truck. Plain arithmetic, no network.

    loaded   when the load record was signed, in Ripple seconds
    rests    ("rest-start" or "rest-end", time) in order of time
    end      when the unload record was signed, or the time now
    arrived  True if `end` is the unloading
    limit    the longest stretch allowed, in seconds
    rest     the shortest rest that counts, in seconds

    A stretch runs from loading, or from the end of a full rest, to the start
    of the next full rest or to `end`. A shorter rest does not break it. With
    two starts in a row, the later one counts. A rest that was never ended
    stops the clock only while the haul is under way: after arrival it is
    worth nothing.
    """
    since, started, longest, full, short = loaded, None, 0, 0, 0
    for event, time in rests:
        if event == REST_START:
            started = time
        elif started is not None:
            if time - started >= rest:
                longest, since, full = max(longest, started - since), time, full + 1
            else:
                short += 1
            started = None
    resting = started is not None and not arrived
    longest = max(longest, (started if resting else end) - since)
    return {"hours_since_loading": EXACT.quantize(
                EXACT.divide(Decimal(end - loaded), Decimal(HOUR)), Decimal("0.01")),
            "longest_stretch_seconds": longest, "full_rests": full, "short_rests": short,
            "resting": resting, "flagged": longest > limit}


def _rests(history: List[Dict[str, Any]], load: Dict[str, Any], ref: str,
           before: Optional[int]) -> List[Tuple[str, int]]:
    """
    The rests the driver stamped for this load, oldest first: after the load
    record and, if a ledger is given, before that one. Only plain stamps by
    the driver count. A relayed set, a delegate's stamp, a memo on a payment
    or one for another load is passed over.
    """
    found = []
    for entry in history:
        if entry["ledger_index"] <= load["ledger_index"] or (
                before is not None and entry["ledger_index"] >= before):
            continue
        if _said(entry["tx_json"]) not in ((REST_START, ref), (REST_END, ref)):
            continue
        stamped = as_stamp(entry)
        if (plain_problem(entry["tx_json"]) is None
                and stamp_problem(stamped, load["root"]) is None):
            found.append((stamped["memo"]["kind"], stamped["close_time"]))
    return found


def verify_road(client: JsonRpcClient, proof: Dict[str, Any], *, seller: str, driver: str,
                ref: str, receiver: Optional[str] = None, buyer: Optional[str] = None,
                limit: int = ROAD_LIMIT, rest: int = REST_NEEDED) -> Verdict:
    """
    Did the animals stand on the truck longer than allowed without a rest?

    Name the receiver for a finished haul: the clock then stops at the unload
    record. Without one the haul is under way, and the clock runs to the
    latest ledger. The rests are looked up in the driver's own account, so
    nobody has to be trusted to hand them all over.

    A refusal is either bad evidence, or a haul that is flagged. Then
    details["flagged"] is True, and road_clock()'s other facts are there too.

    `limit` is 28 hours. Pass 36 hours only if you have seen the owner's
    written request. The ledger knows nothing of it. Both are whole seconds.
    """
    if not _whole(limit, 1) or not _whole(rest, 1):
        raise ValueError("limit and rest are whole seconds, at least 1")
    _need_names(ref, seller, driver)
    if receiver is not None:
        _need_names(ref, driver, receiver, *([buyer] if buyer is not None else []))
    elif buyer is not None:
        raise ValueError("name the receiver too")
    haul = _read_haul(client, proof, seller, driver, receiver, buyer, ref)
    if not haul:
        return haul
    load, unload, history = (haul.details[name] for name in ("load", "unload", "history"))
    if unload is None and any(_said(entry["tx_json"]) == (UNLOAD, ref) for entry in history):
        return Verdict(False, "this haul was unloaded: name the receiver")
    rests = _rests(history, load, ref, unload and unload["ledger_index"])
    end = unload["close_time"] if unload else max(
        [haul.details["now"], load["close_time"]] + [time for _, time in rests])
    clock = road_clock(load["close_time"], rests, end, unload is not None, limit, rest)
    text = (f"{_duration(clock['longest_stretch_seconds'])} on the truck without a rest of "
            f"{_duration(rest)}, and the limit is {_duration(limit)}")
    if clock["resting"]:
        text += ". The driver says the animals are off the truck now"
    if clock["flagged"]:
        return Verdict(False, "CHECK: over the limit on these records. Exceptions were not "
                              "looked at. " + text, clock)
    return Verdict(True, "at most " + text, clock)
