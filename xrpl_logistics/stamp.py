"""
Stamps: a 32-byte root fixed on the ledger, at a time nobody can edit.

A stamp is a transaction that changes nothing (an AccountSet with no
settings) and carries one memo. The close time of the ledger it lands in is
the timestamp. The root is all the ledger learns about the record behind it.

Memo format
-----------
  MemoType    hex of the text  xrpl-logistics/v1/<kind>
  MemoFormat  hex of the text  application/json
  MemoData    hex of canonical JSON (see record.py) with these keys only:

    kind    what the stamp is for, such as "pickup". 1 to 32 characters:
            lowercase letters, digits and "-", not starting with "-".
    root    64 lowercase hex characters: a Packet root or any SHA-256 digest.
    ref     optional. 1 to 64 characters from A-Z a-z 0-9 . _ : -
            A public label that ties the stamps for one job together.
    bundle  optional. 64 lowercase hex characters. Present only on a stamp
            made by handoff.stamp_detached_bundle: the digest of the
            signatures that the stamp fixes in time.

A reader refuses MemoData that is not byte for byte the canonical form, so a
memo can only ever be read one way.

Everything in a memo is public for good. Keep `ref` to a random token or an
earlier transaction hash. Never put a name, a load number, a VIN or anything
else a person could look up in it.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Optional, Union

from xrpl.clients import JsonRpcClient
from xrpl.models.transactions import AccountSet, Memo
from xrpl.wallet import Wallet

from .net import fetch_tx, receipt, send
from .record import Verdict, canonical, hex32

MEMO_TYPE_PREFIX = "xrpl-logistics/v1/"
MEMO_FORMAT = "application/json"
# Every field an AccountSet that changes nothing can have. Any other one is refused.
PLAIN_FIELDS = {"TransactionType", "Account", "Fee", "Sequence", "TicketSequence",
                "LastLedgerSequence", "AccountTxnID", "NetworkID", "SourceTag", "Flags", "Memos",
                "SigningPubKey", "TxnSignature", "Signers"}
# The two flags that set nothing: "fully canonical signature" and "inside a Batch".
PLAIN_FLAGS = 0x80000000 | 0x40000000


def _hex(text: str) -> str:
    return text.encode("utf-8").hex().upper()


def _text(hex_text: str) -> str:
    return bytes.fromhex(hex_text).decode("utf-8")


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def check_kind(kind: Any) -> str:
    """Return kind if it is a valid stamp kind. Raise ValueError if not."""
    if not isinstance(kind, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", kind):
        raise ValueError("kind must be 1 to 32 lowercase letters, digits or '-'")
    return kind


def check_ref(ref: Any) -> Optional[str]:
    """Return ref if it is None or a valid public label. Raise ValueError if not."""
    if ref is not None and (not isinstance(ref, str)
                            or not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", ref)):
        raise ValueError("ref must be 1 to 64 characters from A-Z a-z 0-9 . _ : -")
    return ref


def build_memo(root: Union[str, bytes], kind: str, ref: Optional[str] = None,
               bundle: Union[str, bytes, None] = None) -> Memo:
    """The one memo a stamp carries."""
    body = {"kind": check_kind(kind), "root": hex32(root)}
    if check_ref(ref) is not None:
        body["ref"] = ref
    if bundle is not None:
        body["bundle"] = hex32(bundle)
    return Memo(memo_type=_hex(MEMO_TYPE_PREFIX + kind), memo_format=_hex(MEMO_FORMAT),
                memo_data=canonical(body).hex().upper())


def parse_memo(tx_json: Dict[str, Any]) -> Dict[str, str]:
    """
    Read the stamp memo off a transaction: a dict with kind and root, plus
    ref and bundle when present. Raises ValueError unless the transaction
    carries exactly one xrpl-logistics memo and it is well formed.
    """
    ours = []
    for entry in tx_json.get("Memos", []):
        memo = entry.get("Memo", {})
        try:
            if _text(memo.get("MemoType", "")).startswith(MEMO_TYPE_PREFIX):
                ours.append(memo)
        except ValueError:
            continue                        # some other memo whose type is not text
    if len(ours) != 1:
        raise ValueError(f"expected one xrpl-logistics memo, found {len(ours)}")
    try:
        raw = bytes.fromhex(ours[0].get("MemoData", ""))
        body = json.loads(raw.decode("utf-8"))
        if not isinstance(body, dict) or canonical(body) != raw:
            raise ValueError("MemoData is not a canonical JSON object")
        if _text(ours[0].get("MemoFormat", "")) != MEMO_FORMAT:
            raise ValueError("MemoFormat is not " + MEMO_FORMAT)
        if not set(body) <= {"kind", "root", "ref", "bundle"}:
            raise ValueError("unknown keys")
        if _text(ours[0]["MemoType"]) != MEMO_TYPE_PREFIX + check_kind(body.get("kind")):
            raise ValueError("MemoType and kind disagree")
        if not _is_digest(body.get("root")):
            raise ValueError("root must be 64 lowercase hex characters")
        if "bundle" in body and not _is_digest(body["bundle"]):
            raise ValueError("bundle must be 64 lowercase hex characters")
        if "ref" in body and check_ref(body["ref"]) is None:
            raise ValueError("ref must not be null")
    except (ValueError, RecursionError) as error:
        raise ValueError(f"malformed xrpl-logistics memo: {error}") from None
    return body


def stamp(client: JsonRpcClient, wallet: Wallet, root: Union[str, bytes], kind: str,
          ref: Optional[str] = None, bundle: Union[str, bytes, None] = None) -> Dict[str, Any]:
    """
    Fix a root on the ledger with a transaction that changes nothing else.

    Returns what as_stamp() returns: hash, account, ledger_index, close_time
    (Ripple seconds), close_time_iso, fee_drops and the memo as written.
    """
    memo = build_memo(root, kind, ref, bundle)
    return as_stamp(send(client, AccountSet(account=wallet.address, memos=[memo]), wallet))


def as_stamp(result: Dict[str, Any]) -> Dict[str, Any]:
    """
    Describe a transaction result as a stamp: the receipt() facts, plus

      memo          the parsed memo
      delegate      the account that sent it in the signer's name, or None
      parent_batch  the hash of the Batch it was part of, or None

    Raises ValueError if the transaction is not a stamp.
    """
    return dict(receipt(result), memo=parse_memo(result["tx_json"]),
                delegate=result["tx_json"].get("Delegate"),
                parent_batch=result.get("meta", {}).get("ParentBatchID"))


def read_stamp(client: JsonRpcClient, tx_hash: str) -> Dict[str, Any]:
    """
    Read whatever carries a stamp memo. THIS CHECKS NOTHING. It also returns
    a payment with a memo, a failed or unvalidated transaction, one sent by a
    delegate, and a relayed set of other people's signatures ("bundle" in the
    memo). To learn what an account itself said, use verify_stamp().

    The answer is what as_stamp() describes: the memo, the account, the
    validated flag, the result, ledger_index and the close time in Ripple
    seconds and ISO UTC.

    Raises LookupError if the server does not have the transaction, and
    ValueError if it is not a stamp.
    """
    return as_stamp(fetch_tx(client, tx_hash))


def stamp_problem(found: Dict[str, Any], expected_root: Union[str, bytes]) -> Optional[str]:
    """
    Why a stamp from as_stamp() does not prove expected_root. None if it does.

    It does not ask what type of transaction it was, or whether the account
    only relayed a set of offline signatures. verify_stamp() does.
    """
    if not found["validated"]:
        return "the transaction is not in a validated ledger"
    if found["result"] != "tesSUCCESS":
        return f"the transaction failed on the ledger ({found['result']})"
    if found["delegate"] is not None:
        # With permission delegation, another account can send a no-op
        # AccountSet in this account's name. The account did not sign it.
        return f"sent by a delegate, {found['delegate']}, and not signed by {found['account']}"
    if found["memo"]["root"] != hex32(expected_root):
        return "the stamp carries a different root"
    return None


def plain_problem(tx_json: Dict[str, Any]) -> Optional[str]:
    """Why a transaction is not an AccountSet that changes nothing. None if it is one."""
    if tx_json.get("TransactionType") != "AccountSet":
        return f"a {tx_json.get('TransactionType')} is not a stamp"
    # Ledger fields start with a capital. The rest, such as "date", the server adds.
    extra = sorted(name for name in tx_json if name[:1].isupper() and name not in PLAIN_FIELDS)
    if extra:
        return "not a plain stamp: it also carries " + ", ".join(extra)
    if tx_json.get("Flags", 0) & ~PLAIN_FLAGS:
        return "not a plain stamp: its flags change a setting"
    return None


def label_problem(labels: Dict[str, Any], expected_kind: Optional[str],
                   expected_ref: Optional[str]) -> Optional[str]:
    """Why a memo or a detached body has the wrong kind or ref. None if it is fine."""
    for name, wanted in (("kind", expected_kind), ("ref", expected_ref)):
        if wanted is not None and labels.get(name) != wanted:
            return f"the {name} is {labels.get(name)!r}, not {wanted!r}"
    return None


def verify_stamp(client: JsonRpcClient, tx_hash: str, expected_root: Union[str, bytes],
                 expected_account: Optional[str] = None, *, expected_kind: Optional[str] = None,
                 expected_ref: Optional[str] = None, allow_bundle: bool = False,
                 any_type: bool = False) -> Verdict:
    """
    Check that an account itself stamped expected_root, in a validated and
    successful transaction. If expected_account is given, it must be that
    account. A kind or ref that is given must match the memo. One left out is
    not checked.

    Only a plain stamp passes: an AccountSet that changes nothing, with one
    xrpl-logistics memo, not sent by a delegate. Two things are refused
    unless the caller asks for them:

    allow_bundle  a stamp with a "bundle" in its memo. The account only
                  relayed a set of other people's offline signatures, and
                  the kind came from them. It said nothing itself. Read such
                  a stamp with handoff.verify_detached_bundle().
    any_type      a memo on another type of transaction, such as a mint or
                  an escrow, or on an AccountSet that changes a setting.
                  Check details["type"], and what that transaction does.

    A pass means the root existed when that ledger closed and has not changed
    since. It does not mean the record behind the root was true. The answer
    is only as good as the server that was asked: use one you run or trust.
    """
    try:
        result = fetch_tx(client, tx_hash)
        found = as_stamp(result)
    except LookupError as error:
        return Verdict(False, f"transaction not found ({error})")
    except ValueError as error:
        return Verdict(False, str(error))
    problem = stamp_problem(found, expected_root)
    if problem is None and expected_account not in (None, found["account"]):
        problem = f"stamped by {found['account']}, not by {expected_account}"
    if problem is None and not any_type:
        problem = plain_problem(result["tx_json"])
    if problem is None and not allow_bundle and "bundle" in found["memo"]:
        problem = (f"{found['account']} only relayed a set of offline signatures: "
                   "use verify_detached_bundle")
    if problem is None:
        problem = label_problem(found["memo"], expected_kind, expected_ref)
    if problem is not None:
        return Verdict(False, problem, found)
    return Verdict(True, f"stamped by {found['account']} at {found['close_time_iso']}", found)
