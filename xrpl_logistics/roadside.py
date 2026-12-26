"""
A code that an officer or a dock worker can scan, and the check behind it.

The driver shows a QR code. It names one co-signed record on the ledger and
shows a few of its fields. The checker's own page looks the record up and
says verified or refused.

    encode_payload    the holder makes the text that goes in the QR code
    decode_payload    reads it back, strictly
    check_payload     looks the record up and gives the verdict

The code is hostile input. Anyone can print one. So a pass needs three things
that the code cannot supply for itself:

  - the signers are on the CHECKER'S list of accounts,
  - the record is of a kind the CHECKER asked for,
  - the fields the CHECKER needs are all shown.

And one thing only a person can do: compare the fields with the truck. A
genuine code can be photographed and shown at another truck.

Payload format
--------------
"XL1:" followed by base64url, with no padding, of canonical JSON (see
record.py). At most 2331 characters, which is what one QR code holds.

    n   the XRPL network ID: 1 for testnet, 2 for devnet
    t   the hash of the co-sign Batch: 32 bytes, base64url
    k   the kind of record, as in a stamp memo
    r   the ref, as in a stamp memo
    d   optional: the disclosed fields, as the part of the Merkle tree that
        leads to them. Every node of it is one of
          "<43 characters>"      a hash, 32 bytes in base64url: hidden
          [left, right]          a node with something shown below it
          [name, value, salt]    a shown field. The salt is 16 bytes, base64url

There is one way to write a payload. A reader refuses any other spelling.
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from xrpl.clients import JsonRpcClient
from xrpl.constants import XRPLException
from xrpl.core import addresscodec

from .handoff import verify_cosign_batch
from .net import NETWORKS, connection_dropped, fetch_tx, network_of
from .record import Verdict, canonical, hex32, leaf_hash, node_hash, verify_disclosure
from .stamp import check_kind, check_ref, parse_memo

PREFIX = "XL1:"
MAX_PAYLOAD = 2331              # characters: the most one QR code holds at level M
ROADSIDE_FIELDS = ("usdot", "vin", "seal_number")
NETWORK_NAMES = {network["network_id"]: name for name, network in NETWORKS.items()}


# ----------------------------------------------------------------- the payload

def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: Any, size: Optional[int] = None) -> bytes:
    """The bytes behind base64url text without padding, and exactly `size` of them if given."""
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise ValueError("not base64url")
    raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if size is not None and len(raw) != size:
        raise ValueError(f"expected {size} bytes, found {len(raw)}")
    return raw


def _tree(shown: Sequence[Tuple[Dict[str, Any], List[Dict[str, str]]]]) -> List[Any]:
    """
    The part of the Merkle tree that leads to some fields. `shown` pairs each
    field with what is left of its path, so the last step is the highest one.
    """
    field, path = shown[0]
    if not path:
        if len(shown) > 1:
            raise ValueError("two fields in one place")
        return [field["name"], field["value"], _b64(bytes.fromhex(field["salt"]))]
    sides = []
    for side in ("right", "left"):          # a sibling on the right means the field is on the left
        below = [(item, steps[:-1]) for item, steps in shown if steps and steps[-1]["side"] == side]
        sides.append(_tree(below) if below else _b64(bytes.fromhex(path[-1]["hash"])))
    return sides


def _open(node: Any) -> Tuple[bytes, List[Dict[str, Any]]]:
    """The hash of a node, and the fields shown below it in the form Packet.disclose() gives."""
    if isinstance(node, str):
        return _unb64(node, 32), []
    if not isinstance(node, list) or len(node) not in (2, 3):
        raise ValueError("a malformed list of fields")
    if len(node) == 3:
        name, value, salt = node[0], node[1], _unb64(node[2], 16)
        if not isinstance(name, str) or not name:
            raise ValueError("a field with no name")
        return leaf_hash(name, value, salt), [
            {"name": name, "value": value, "salt": salt.hex(), "path": []}]
    (left, on_left), (right, on_right) = _open(node[0]), _open(node[1])
    for field in on_left:
        field["path"].append({"side": "right", "hash": right.hex()})
    for field in on_right:
        field["path"].append({"side": "left", "hash": left.hex()})
    return node_hash(left, right), on_left + on_right


def _pack(disclosure: Dict[str, Any]) -> List[Any]:
    """A disclosure as a tree. ValueError if its paths do not belong to one tree."""
    fields = disclosure["fields"]
    if not fields:
        raise ValueError("a disclosure shows at least one field")
    tree = _tree([(field, field["path"]) for field in fields])
    by_name = {field["name"]: field for field in fields}
    if len(by_name) != len(fields):
        raise ValueError("a field is there twice")
    if {field["name"]: field for field in _open(tree)[1]} != by_name:
        raise ValueError("the fields do not all come from one record")
    return tree


def encode_payload(network: str, tx_hash: str, kind: str, ref: str,
                   disclosure: Optional[Dict[str, Any]] = None) -> str:
    """
    The text for the QR code. `tx_hash` is the co-sign Batch, `disclosure` is
    what Packet.disclose() returned. Whoever reads the code sees the fields in
    it, so show only what the checker needs.
    """
    if network not in NETWORKS:
        raise ValueError(f"network must be one of {', '.join(NETWORKS)}")
    if check_ref(ref) is None:
        raise ValueError("a code needs a ref")
    body = {"n": NETWORKS[network]["network_id"], "t": _b64(bytes.fromhex(hex32(tx_hash))),
            "k": check_kind(kind), "r": ref}
    if disclosure is not None:
        body["d"] = _pack(disclosure)
    text = PREFIX + _b64(canonical(body))
    if len(text) > MAX_PAYLOAD:
        raise ValueError(f"the code would be {len(text)} characters, and {MAX_PAYLOAD} is the "
                         "most: show fewer fields")
    return text


MAX_DEPTH = 32      # far more than a payload needs


def _too_deep(raw: bytes) -> bool:
    """True if raw opens more than MAX_DEPTH lists and objects inside one another."""
    depth, in_string, escaped = 0, False, False
    for byte in raw:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:          # backslash
                escaped = True
            elif byte == 0x22:          # quote
                in_string = False
        elif byte == 0x22:
            in_string = True
        elif byte in (0x5B, 0x7B):      # [ {
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif byte in (0x5D, 0x7D):      # ] }
            depth -= 1
    return False


def _read_json(raw: bytes) -> Any:
    """json.loads(), with one plain reason in place of the parser's own."""
    # Counted here, since how deep the parser itself will go differs by Python version.
    if _too_deep(raw):
        raise ValueError("it is nested too deeply")
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise ValueError("it was changed, or part of it is missing") from None


def decode_payload(text: str) -> Dict[str, Any]:
    """
    Read a payload: {"network", "tx_hash", "kind", "ref", "disclosure"}.
    `disclosure` is in the form verify_disclosure() takes, or None.

    Raises ValueError for anything but the one exact spelling of a payload.
    That says nothing about whether it is true: see check_payload().
    """
    if not isinstance(text, str) or not text.startswith(PREFIX):
        raise ValueError(f"it does not start with {PREFIX}")
    if len(text) > MAX_PAYLOAD:
        raise ValueError(f"it is longer than {MAX_PAYLOAD} characters")
    try:
        body = _read_json(_unb64(text[len(PREFIX):]))
        if not isinstance(body, dict) or set(body) - {"d"} != {"k", "n", "r", "t"}:
            raise ValueError("it must hold n, t, k and r, and may hold d")
        if type(body["n"]) is not int or body["n"] not in NETWORK_NAMES:
            raise ValueError("it is not for testnet or devnet")
        claim = {"network": NETWORK_NAMES[body["n"]],
                 "tx_hash": _unb64(body["t"], 32).hex().upper(),
                 "kind": body["k"], "ref": body["r"], "disclosure": None}
        if "d" in body:
            claim["disclosure"] = {"fields": _open(body["d"])[1]}
        if encode_payload(**claim) != text:
            raise ValueError("it is not written in the one allowed way")
    except RecursionError:
        raise ValueError("it is nested too deeply") from None
    return claim


# ------------------------------------------------------------------- the check

def _own_rules(known: Mapping[str, str], kinds: Iterable[str],
               needs: Iterable[str]) -> Tuple[List[str], List[str]]:
    """Stop a checker whose own list is empty or malformed. ValueError, not a refusal."""
    if isinstance(kinds, str) or isinstance(needs, str):
        raise ValueError("kinds and needs are lists of names, not one name")
    if not known or not all(addresscodec.is_valid_classic_address(address)
                            and isinstance(name, str) and name for address, name in known.items()):
        raise ValueError("name the accounts you trust: XRPL address and name for each")
    kinds = [check_kind(kind) for kind in kinds]
    if not kinds:
        raise ValueError("name the kinds of record you accept")
    return kinds, list(needs)


def check_payload(client: JsonRpcClient, text: str, known: Mapping[str, str],
                  kinds: Iterable[str], *, needs: Iterable[str] = ROADSIDE_FIELDS,
                  expected_ref: Optional[str] = None) -> Verdict:
    """
    Is this code for a real record, signed by accounts this checker knows?

    known         the checker's own list: XRPL address -> name. Every signer
                  must be on it. Never fill it from the code or its holder.
    kinds         the kinds of record the checker accepts, such as "bol-pickup"
    needs         the fields the code must show. An empty list accepts a code
                  that shows none. Such a code holds public facts only, so
                  anyone could have made it, and it says nothing about a truck.
    expected_ref  the job, for a checker who knows which one to expect

    It passes only if the code is well formed and for this client's network,
    the transaction is a co-sign that verify_cosign_batch() passes with
    exactly these signers and this kind and ref, every signer is known, and
    every field shown is in the signed record. The root comes from the ledger.

    details on a pass: network, tx_hash, kind, ref, signers (name and address
    of each), close_time, close_time_iso, ledger_index, fields.

    A pass does not mean the record is about the truck in front of you:
    compare details["fields"] with what is on it. Nor does it mean that both
    sides signed: two accounts of one carrier pass, if both are on the list.
    Read details["signers"].

    If the ledger gave no answer, nothing was checked: the verdict is a
    refusal, and details is {"no_answer": True}.
    """
    kinds, needs = _own_rules(known, kinds, needs)
    check_ref(expected_ref)
    try:
        claim = decode_payload(text)
    except ValueError as error:
        return Verdict(False, f"not a readable code: {error}")
    if claim["network"] != network_of(client):
        return Verdict(False, f"the code is for {claim['network']}, and this check reads "
                              f"{network_of(client)}")
    if claim["kind"] not in kinds:
        return Verdict(False, f"it is a record of kind {claim['kind']!r}, not "
                              + " or ".join(map(repr, kinds)))
    if expected_ref not in (None, claim["ref"]):
        return Verdict(False, f"it is for job {claim['ref']!r}, not {expected_ref!r}")
    shown = [field["name"] for field in (claim["disclosure"] or {"fields": []})["fields"]]
    missing = [name for name in needs if name not in shown]
    if missing:
        return Verdict(False, "the code does not show " + ", ".join(missing))
    try:
        return _check_on_ledger(client, claim, known)
    except Exception as error:
        # KeyError and IndexError are LookupErrors too, but mean a bug, not the network.
        if isinstance(error, (KeyError, IndexError)) or (
                not isinstance(error, (LookupError, XRPLException))
                and not connection_dropped(error)):
            raise
        return Verdict(False, "the ledger gave no answer, so nothing was checked",
                       {"no_answer": True})


def _check_on_ledger(client: JsonRpcClient, claim: Dict[str, Any],
                     known: Mapping[str, str]) -> Verdict:
    """The part of check_payload() that asks the ledger. LookupError if it cannot answer."""
    try:
        tx = fetch_tx(client, claim["tx_hash"])["tx_json"]
    except LookupError as error:
        if str(error) != "txnNotFound":
            raise
        return Verdict(False, f"the {claim['network']} server has no such transaction")
    inner = [entry["RawTransaction"] for entry in tx.get("RawTransactions", [])]
    if len(inner) < 2:
        return Verdict(False, f"it is a single {tx['TransactionType']}, not a record that two or "
                              "more accounts signed together")
    accounts = [stamp["Account"] for stamp in inner]
    strangers = [account for account in accounts if account not in known]
    if strangers:
        return Verdict(False, f"it names {', '.join(strangers)}, not on this checker's list")
    try:
        root = parse_memo(inner[0])["root"]
    except ValueError as error:
        return Verdict(False, f"the transaction holds no record: {error}")
    signed = verify_cosign_batch(client, claim["tx_hash"], root, accounts,
                                 expected_kind=claim["kind"], expected_ref=claim["ref"],
                                 exact_accounts=True)
    if not signed:
        # The core puts the server's error code in its reason. Only txnNotFound is evidence.
        if re.search(r"not found \((?!txnNotFound\))", signed.reason):
            raise LookupError(signed.reason)
        return Verdict(False, signed.reason)
    fields: Dict[str, Any] = {}
    if claim["disclosure"] is not None:
        matched = verify_disclosure(root, claim["disclosure"])
        if not matched:
            return Verdict(False, matched.reason)
        fields = matched.details["fields"]
    facts = {name: signed.details[name] for name in ("close_time", "close_time_iso",
                                                     "ledger_index")}
    signers = [{"name": known[account], "address": account} for account in accounts]
    return Verdict(True, f"signed by {' and '.join(signer['name'] for signer in signers)} at "
                         f"{facts['close_time_iso']}, shows {', '.join(fields) or 'no fields'}",
                   dict(facts, network=claim["network"], tx_hash=claim["tx_hash"],
                        kind=claim["kind"], ref=claim["ref"], signers=signers, fields=fields))
