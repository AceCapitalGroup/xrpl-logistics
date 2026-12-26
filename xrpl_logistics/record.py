"""
Records, digests and selective disclosure.

Pure Python: no network, no ledger, nothing from xrpl-py. Everything in this
file can be reproduced in another language from the rules written here.

Canonical JSON
--------------
canonical(obj) turns a record into one exact string of bytes, so two systems
that hold the same facts always get the same digest. The form is RFC 8785
(JSON Canonicalization Scheme) with floats left out:

  - Types allowed: object with string keys, array, string, integer, true,
    false, null. Floats are refused. Write a decimal amount as a string,
    such as "1850.00".
  - Integers must fit in +/-(2**53 - 1). They are written in plain decimal.
  - Object keys are sorted by their UTF-16 code units. For ASCII keys that
    is plain byte order.
  - No spaces anywhere. The separators are "," and ":".
  - Output is UTF-8. In strings only the quote, the backslash and the
    control characters below U+0020 are escaped: \\" \\\\ \\b \\f \\n \\r \\t,
    and \\u00xx in lowercase hex for the rest.
  - Strings are used exactly as given. Nothing is normalised or trimmed.

Packets
-------
A Packet is a record split into named fields, so that one field can be shown
to someone without showing the others.

  leaf = SHA-256( 0x00 || salt || canonical({"name": name, "value": value}) )
  node = SHA-256( 0x01 || left || right )

  - salt is 16 random bytes, new for every field. It stops anyone from
    guessing a hidden value by hashing likely answers.
  - Leaves are ordered by field name, in the same key order as above.
  - Each level pairs its nodes left to right. When a level has an odd count,
    the last node moves up to the next level unchanged. It is never paired
    with a copy of itself.
  - The root is the one node left at the top. A packet with a single field
    has that field's leaf as its root.
  - The 0x00 and 0x01 prefixes mean a leaf can never be passed off as a node.

All digests are SHA-256, written as 64 lowercase hex characters.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Union

MAX_INT = 2 ** 53 - 1
SALT_BYTES = 16
LEAF_PREFIX = b"\x00"
NODE_PREFIX = b"\x01"


# ------------------------------------------------------------------ verdicts

@dataclass(frozen=True)
class Verdict:
    """
    The answer from every verify function in this project.

    `ok` is True or False and `reason` says why in plain words. A Verdict is
    truthy only when the check passed, so `if verify_x(...):` reads the way it
    behaves. `details` holds whatever facts the check learned along the way.
    """
    ok: bool
    reason: str
    details: Dict[str, Any] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.ok


# ------------------------------------------------------------ canonical JSON

def _key_order(key: str) -> bytes:
    """Sort key that orders strings by their UTF-16 code units."""
    return key.encode("utf-16-be")


def _plain(obj: Any) -> Any:
    """Check obj against the canonical rules; return it with keys in order."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        if abs(obj) > MAX_INT:
            raise ValueError("integers must fit in +/-(2**53 - 1); write larger numbers as strings")
        return obj
    if isinstance(obj, float):
        raise ValueError("floats are not allowed; write decimal amounts as strings")
    if isinstance(obj, (list, tuple)):
        return [_plain(item) for item in obj]
    if isinstance(obj, dict):
        if not all(isinstance(key, str) for key in obj):
            raise ValueError("object keys must be strings")
        return {key: _plain(obj[key]) for key in sorted(obj, key=_key_order)}
    raise ValueError(f"a {type(obj).__name__} cannot go in a record")


def canonical(obj: Any) -> bytes:
    """The one byte string that stands for obj. The rules are at the top of this file."""
    try:
        text = json.dumps(_plain(obj), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except RecursionError:
        raise ValueError("the record is nested too deeply") from None
    return text.encode("utf-8")


def _copy(obj: Any) -> Any:
    """A plain copy of obj that shares nothing with it."""
    return json.loads(canonical(obj))


def digest(obj: Any) -> str:
    """SHA-256 of canonical(obj), as 64 lowercase hex characters."""
    return hashlib.sha256(canonical(obj)).hexdigest()


def file_digest(path: str) -> str:
    """SHA-256 of a file's bytes, read in pieces so a large scan does not fill memory."""
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha.update(chunk)
    return sha.hexdigest()


def hex32(value: Union[str, bytes]) -> str:
    """A 32-byte value as 64 lowercase hex characters. Takes bytes, or hex in either case."""
    if isinstance(value, (bytes, bytearray)) and len(value) == 32:
        return bytes(value).hex()
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value):
        return value.lower()
    raise ValueError("expected a 32-byte value: 32 bytes or 64 hex characters")


# ------------------------------------------------------------------- packets

def _salt(salt_hex: str) -> bytes:
    if not isinstance(salt_hex, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", salt_hex):
        raise ValueError("a salt is 16 bytes, written as 32 hex characters")
    return bytes.fromhex(salt_hex)


def leaf_hash(name: str, value: Any, salt: bytes) -> bytes:
    """The leaf for one field."""
    return hashlib.sha256(LEAF_PREFIX + salt + canonical({"name": name, "value": value})).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    """The parent of two nodes."""
    return hashlib.sha256(NODE_PREFIX + left + right).digest()


def _levels(leaves: List[bytes]) -> List[List[bytes]]:
    """Every level of the tree: leaves first, the root alone in the last one."""
    levels = [leaves]
    while len(levels[-1]) > 1:
        row = levels[-1]
        above = [node_hash(row[i], row[i + 1]) for i in range(0, len(row) - 1, 2)]
        if len(row) % 2:
            above.append(row[-1])           # the odd one out moves up unchanged
        levels.append(above)
    return levels


def _path(levels: List[List[bytes]], index: int) -> List[Dict[str, str]]:
    """The sibling hashes that lead from leaf `index` up to the root."""
    path = []
    for row in levels[:-1]:
        sibling = index ^ 1
        if sibling < len(row):              # no sibling: this node moved up unchanged
            side = "left" if sibling < index else "right"
            path.append({"side": side, "hash": row[sibling].hex()})
        index //= 2
    return path


class Packet:
    """
    A record split into named fields, committed to by one Merkle root.

    The root is the only part meant for the ledger. The values and salts stay
    with the holder, who can later show any field to anyone, with proof that
    it was in the packet the root stands for.

    Leave `salts` out to get fresh random ones. Pass them only to rebuild a
    packet that already exists.
    """

    def __init__(self, fields: Dict[str, Any], salts: Optional[Dict[str, str]] = None) -> None:
        if not isinstance(fields, dict) or not fields:
            raise ValueError("a packet needs at least one named field")
        if not all(isinstance(name, str) and name for name in fields):
            raise ValueError("field names must be non-empty strings")
        self._names = sorted(fields, key=_key_order)
        # Copied, so later changes to the caller's data cannot change the packet.
        self._fields = {name: _copy(fields[name]) for name in self._names}
        if salts is None:
            salts = {name: secrets.token_bytes(SALT_BYTES).hex() for name in self._names}
        if set(salts) != set(self._names):
            raise ValueError("there must be exactly one salt for each field")
        self._salts = {name: _salt(salts[name]).hex() for name in self._names}

    @property
    def fields(self) -> Dict[str, Any]:
        """Every field by name, as a copy: changing it does not change the packet. No salts."""
        return _copy(self._fields)

    def _tree(self) -> List[List[bytes]]:
        return _levels([leaf_hash(name, self._fields[name], bytes.fromhex(self._salts[name]))
                        for name in self._names])

    def root(self) -> str:
        """The Merkle root, as 64 lowercase hex characters."""
        return self._tree()[-1][0].hex()

    def disclose(self, names: Iterable[str]) -> Dict[str, Any]:
        """
        The chosen fields, each with its salt and Merkle path.

        Hand the result to anyone. With the root from the ledger they can run
        verify_disclosure() and learn those fields and nothing else.
        """
        levels = self._tree()
        shown = []
        for name in dict.fromkeys([names] if isinstance(names, str) else names):
            if name not in self._fields:
                raise KeyError(f"no field named {name!r}")
            shown.append({"name": name, "value": _copy(self._fields[name]),
                          "salt": self._salts[name],
                          "path": _path(levels, self._names.index(name))})
        return {"fields": shown}

    def to_private_dict(self) -> Dict[str, Any]:
        """The holder's own copy: every value and every salt. Keep it private."""
        return {"root": self.root(), "fields": _copy(self._fields), "salts": dict(self._salts)}

    @classmethod
    def from_private_dict(cls, data: Dict[str, Any]) -> "Packet":
        """Rebuild a packet from to_private_dict(). Refuses a copy that does not match its root."""
        packet = cls(data["fields"], data["salts"])
        if hex32(data["root"]) != packet.root():
            raise ValueError("this copy does not match its root: a value or a salt was changed")
        return packet


def verify_disclosure(root: Union[str, bytes], disclosure: Dict[str, Any]) -> Verdict:
    """
    Check disclosed fields against a root. Needs nothing else: no packet, no
    network. Take the root from the ledger, not from whoever sent the fields.

    A pass proves each field was in the packet behind the root. It does not
    prove the packet has no second field of the same name: a packet made by
    this library never does, but anyone signing a root should rebuild it from
    the whole packet first (Packet.from_private_dict does that).
    """
    want = bytes.fromhex(hex32(root))
    try:
        fields = disclosure["fields"]
        names = [item["name"] for item in fields]
        if (not fields or len(set(names)) != len(names)
                or not all(isinstance(name, str) for name in names)):
            return Verdict(False, "a disclosure holds at least one named field, and no name twice")
        for item in fields:
            node = leaf_hash(item["name"], item["value"], _salt(item["salt"]))
            for step in item["path"]:
                sibling = bytes.fromhex(hex32(step["hash"]))
                if step["side"] not in ("left", "right"):
                    return Verdict(False, f"field {item['name']!r} has a malformed path")
                left = step["side"] == "left"
                node = node_hash(sibling, node) if left else node_hash(node, sibling)
            if node != want:
                return Verdict(False, f"field {item['name']!r} does not match the root")
    except KeyError as error:
        return Verdict(False, f"unreadable disclosure: {error} is missing")
    except (TypeError, ValueError) as error:
        return Verdict(False, f"unreadable disclosure: {error}")
    return Verdict(True, f"{len(fields)} field(s) match the root",
                   {"fields": {item["name"]: item["value"] for item in fields}})
