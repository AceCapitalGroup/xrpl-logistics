"""
The payee-change lock: new pay-to details need two keys and a wait.

The fraud: a thief gets into a carrier's mailbox and sends "our new bank
details". The payer updates its records and pays the thief.

The lock is an account the carrier sets up once and then cannot use alone:

  Keys      Three keys, any two needed, and the account's own key switched
            off. One key should sit outside the company: a factor, an
            insurer, a bank.
  Payee     A credential the account issues to itself. It holds the root of
            the pay-to details (record.Packet), so the details stay private.
  Change    Two keys announce new details in a second credential. After the
            wait, two keys swap it in, in one all-or-nothing Batch.
  Objection Any one key holder can object during the wait, with a payment
            of one drop that names the announced details. The wait starts
            again.
  No wait   If all three keys sign the announcement and nobody objects,
            there is nobody left to ask, and the swap may follow at once.
            Only for the three keys the lock was opened with.

The ledger enforces the keys. It does NOT enforce the wait: two keys can swap
at any moment. The wait is enforced by whoever checks. check_payee() reads
the account's whole history and refuses details that came into force too
early, over an objection, or soon after the keys themselves were changed.

    make_details            the pay-to details as a Packet
    open_lock               payee, signer list, master key off
    propose_change, propose_withdraw, propose_swap, propose_keys
                            a transaction for two keys to sign
    check_proposal          what each key holder runs before signing
    sign_part, submit       one signature, and sending the signed whole
    object_to               one key holder objects to an announced change
    read_lock               the lock as the ledger and its history show it
    check_payee             what a payer runs before it pays or updates details

A payer that types in details from an email is not protected. A payer that
runs check_payee() and holds the payment on a refusal is. docs/modules/payee.md
lists what gets through.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Union

from xrpl.clients import JsonRpcClient
from xrpl.core import addresscodec
from xrpl.models.requests import AccountInfo, AccountObjects, Ledger
from xrpl.models.transactions import (AccountSet, AccountSetAsfFlag, Batch, CredentialCreate,
                                      CredentialDelete, Payment, SignerEntry, SignerListSet)
from xrpl.models.transactions.batch import BatchFlag
from xrpl.models.transactions.transaction import Transaction
from xrpl.transaction import autofill, multisign, sign
from xrpl.wallet import Wallet

from .handoff import LSF_DISABLE_MASTER, TF_INNER_BATCH_TXN
from .identity import LSF_ACCEPTED, credential_id_hex, ledger_object, moment_at
from .net import (BatchNotApplied, account_history, ask_patiently, batch_inner, full_history,
                  iso_time, network_of, retry_connection, send)
from .record import Packet, Verdict, hex32
from .stamp import build_memo, parse_memo

PAYEE, NEXT = "payee", "payee-next"
TYPES = {PAYEE: "payee.current.v1", NEXT: "payee.next.v1"}     # the credential types
URI_PREFIX = "xrpl-logistics/v1/payee/"
OBJECTION = "payee-objection"   # the kind on an objection's memo
QUORUM, KEYS = 2, 3             # signatures needed, and keys on the list
WINDOW = 20                     # ledgers, about a minute: how long a proposal can be signed
MAX_WINDOW = 400                # the furthest end, in ledgers from now, a key holder should accept
MAX_FEE_DROPS = 5000            # a swap signed by three keys costs 90 drops on testnet
ASF_DISABLE_MASTER = int(AccountSetAsfFlag.ASF_DISABLE_MASTER)
LSF_REQUIRE_DEST_TAG, LSF_DEPOSIT_AUTH = 0x00020000, 0x01000000    # they keep payments out
TF_ACCOUNT_SET = 0x00FF0000     # the flags an AccountSet can carry that change a setting

Root = Union[str, bytes]
Entry = Dict[str, Any]


# ------------------------------------------------------------ small helpers

def _hex(text: str) -> str:
    return text.encode("ascii").hex().upper()


def _address(value: Any) -> str:
    if not isinstance(value, str) or not addresscodec.is_valid_classic_address(value):
        raise ValueError("not an XRPL address")
    return value


def _check_wait(wait: Any) -> int:
    if type(wait) is not int or wait < 1:
        raise ValueError("wait is a whole number of seconds, at least 1")
    return wait


def _check_keys(account: str, keys: Sequence[str]) -> List[str]:
    keys = [_address(key) for key in keys]
    if len(keys) != KEYS or len({account, *keys}) != KEYS + 1:
        raise ValueError(f"a lock needs {KEYS} different keys, none of them the account's own")
    return keys


def make_details(fields: Dict[str, Any]) -> Packet:
    """
    The pay-to details as a Packet. Any fields, but `pay_to` must name who is
    paid. Every field is hashed with its own salt, so the root on the ledger
    gives nothing away. Send the payer Packet.to_private_dict(): it needs the
    salts to work out the same root.
    """
    if not isinstance(fields, dict) or not isinstance(fields.get("pay_to"), str) or not fields[
            "pay_to"].strip():
        raise ValueError("pay-to details need a pay_to field that names who is paid")
    return Packet(fields)


def payee_uri(root: Root) -> str:
    """The URI of a payee credential, as the hex the ledger stores. It holds a root, no more."""
    return _hex(URI_PREFIX + hex32(root))


def uri_root(uri: Any) -> Optional[str]:
    """The root in a credential's URI, or None if the URI is not in this module's form."""
    try:
        text = bytes.fromhex(uri).decode("ascii")
    except (TypeError, ValueError):
        return None
    found = re.fullmatch(re.escape(URI_PREFIX) + r"([0-9a-f]{64})", text)
    return found.group(1) if found else None


def _type_of(type_hex: Any) -> Optional[str]:
    """PAYEE or NEXT for one of this module's credential types, else None."""
    for name, text in TYPES.items():
        if isinstance(type_hex, str) and type_hex.upper() == _hex(text):
            return name
    return None


def _create(account: str, which: str, root: Root, **more: Any) -> CredentialCreate:
    return CredentialCreate(account=account, subject=account, credential_type=_hex(TYPES[which]),
                            uri=payee_uri(root), **more)


def _delete(account: str, which: str, **more: Any) -> CredentialDelete:
    return CredentialDelete(account=account, subject=account, issuer=account,
                            credential_type=_hex(TYPES[which]), **more)


def _signer_list(account: str, keys: Sequence[str], **more: Any) -> SignerListSet:
    return SignerListSet(account=account, signer_quorum=QUORUM, signer_entries=[
        SignerEntry(account=key, signer_weight=1) for key in sorted(keys)], **more)


# ------------------------------------------------------------------ the lock

def open_lock(client: JsonRpcClient, account: Wallet, keys: Sequence[str],
              details_root: Root) -> List[Dict[str, Any]]:
    """
    Turn a fresh account into a lock: the payee credential, the signer list,
    then its own master key is switched off. Returns three results.

    Until the last step whoever made the account controls it. Use an account
    made for this and nothing else, and tell payers about it in person, or in
    the carrier packet they already have, never by email alone. ValueError
    for an account that owns anything, has a regular key, or keeps payments
    out: an objection is a payment, so it must be able to arrive.
    """
    keys = _check_keys(account.address, keys)
    network_of(client)
    info = ask_patiently(client, AccountInfo(account=account.address, ledger_index="validated"),
                         "actNotFound")["account_data"]
    if (info.get("OwnerCount") or "RegularKey" in info
            or info.get("Flags", 0) & (LSF_REQUIRE_DEST_TAG | LSF_DEPOSIT_AUTH)):
        # Whatever is left behind would have to be undone by two keys later,
        # and check_payee() counts that as the end of the lock.
        raise ValueError("open a lock on a fresh account: this one owns something, has a "
                         "regular key, or keeps payments out")
    return [
        send(client, _create(account.address, PAYEE, details_root), account),
        send(client, _signer_list(account.address, keys), account),
        send(client, AccountSet(account=account.address,
                                set_flag=AccountSetAsfFlag.ASF_DISABLE_MASTER), account)]


# ----------------------------------------------- proposals: two keys must sign

def _fill(client: JsonRpcClient, tx: Transaction, signers: int, window: int) -> Transaction:
    """Fee, sequence number and an end, for a transaction that `signers` keys will sign."""
    network_of(client)
    if signers not in (QUORUM, KEYS):
        raise ValueError(f"{QUORUM} or {KEYS} keys sign")
    if type(window) is not int or not 1 <= window <= MAX_WINDOW:
        raise ValueError(f"window is a number of ledgers, from 1 to {MAX_WINDOW}")
    latest = ask_patiently(client, Ledger(ledger_index="validated"), "lgrNotFound")
    d = tx.to_dict()
    d["last_ledger_sequence"] = latest["ledger_index"] + window
    return retry_connection(lambda: autofill(type(tx).from_dict(d), client,
                                             signers_count=signers))


def propose_change(client: JsonRpcClient, account: str, new_root: Root, *,
                   signers: int = QUORUM, window: int = WINDOW) -> CredentialCreate:
    """
    Announce new pay-to details. The wait starts when this lands. Only one
    change can be announced at a time: withdraw the old one first.

    signers  how many keys will sign, 2 or 3. The fee depends on it. With
             all three, and no objection, no wait is needed.
    window   ledgers until the proposal can no longer be sent. Key holders
             on different phones need more than the default minute.
    """
    return _fill(client, _create(_address(account), NEXT, new_root), signers, window)


def propose_withdraw(client: JsonRpcClient, account: str, *, signers: int = QUORUM,
                     window: int = WINDOW) -> CredentialDelete:
    """Take an announced change back. The pay-to details in force stay as they are."""
    return _fill(client, _delete(_address(account), NEXT), signers, window)


def propose_keys(client: JsonRpcClient, account: str, keys: Sequence[str], *,
                 signers: int = QUORUM, window: int = WINDOW) -> SignerListSet:
    """
    Replace the three keys, for a lost phone or a key holder who left. A
    change of keys is as serious as a change of details: check_payee() takes
    no change of details that was announced sooner than the wait after it.
    """
    return _fill(client, _signer_list(_address(account), _check_keys(account, keys)), signers,
                 window)


def _swap_inner(account: str, new_root: Root, first: int = 0,
                last_ledger: Optional[int] = None) -> List[Transaction]:
    """The three transactions of a swap, in the order check_payee() expects."""
    common = {"flags": TF_INNER_BATCH_TXN, "fee": "0", "signing_pub_key": "",
              "last_ledger_sequence": last_ledger}
    return [_delete(account, PAYEE, sequence=first, **common),
            _create(account, PAYEE, new_root, sequence=first + 1, **common),
            _delete(account, NEXT, sequence=first + 2, **common)]


def propose_swap(client: JsonRpcClient, account: str, new_root: Root, *, signers: int = QUORUM,
                 window: int = WINDOW) -> Batch:
    """
    Put announced details in force, in one all-or-nothing Batch: the old
    payee credential goes, the new one is made, the announcement goes.

    The ledger takes this at any time. check_payee() takes the result only
    if the wait was over, so read_lock() first: details swapped in too early
    are refused from then on, and have to be announced and waited for again.
    """
    network_of(client)
    account = _address(account)
    info = ask_patiently(client, AccountInfo(account=account, ledger_index="current"),
                         "actNotFound")
    sequence = info["account_data"]["Sequence"]
    batch = Batch(account=account, flags=BatchFlag.TF_ALL_OR_NOTHING, sequence=sequence,
                  raw_transactions=_swap_inner(account, new_root, sequence + 1))
    filled = _fill(client, batch, signers, window).to_dict()
    # xrpl-py will not fill in a Batch whose inner transactions have an end
    # already. The ledger takes it, so it goes in afterwards.
    for entry in filled["raw_transactions"]:
        entry["raw_transaction"]["last_ledger_sequence"] = filled["last_ledger_sequence"]
    return Batch.from_dict(filled)


FREE = ("Sequence", "Fee", "LastLedgerSequence", "SigningPubKey", "Signers", "TxnSignature",
        "NetworkID")


def _fixed(tx_xrpl: Dict[str, Any]) -> Dict[str, Any]:
    """A transaction without the fields a proposal may set freely."""
    return {name: value for name, value in tx_xrpl.items() if name not in FREE}


def check_proposal(tx: Transaction, account: str, action: str, *, new_root: Optional[Root] = None,
                   keys: Optional[Sequence[str]] = None,
                   client: Optional[JsonRpcClient] = None, wait: Optional[int] = None,
                   max_window: int = MAX_WINDOW) -> Verdict:
    """
    What each key holder runs before sign_part(). `action` is what the key
    holder was asked to sign: "change", "withdraw", "swap" or "keys". Name
    the new root for a change or a swap, and the three new keys for "keys".

    It passes only if the transaction is from this account, does exactly
    that and nothing else, carries no memo or other extra field, has a sane
    fee, and has an end, so a signature cannot be kept for later. Give a
    client, and an end already past, or more than `max_window` ledgers away,
    is refused too.

    A swap is the one step that can do harm by coming too early: details
    swapped in before the wait is over are refused by every payer from then
    on. So for a swap with a client, give `wait` as well, in seconds. The
    lock is read, and the swap is refused unless these details are the ones
    announced and their wait is over. With no client that is NOT checked,
    and the verdict says so.
    """
    account = _address(account)
    if action == "swap" and client is not None:
        _check_wait(wait)
    try:
        if action == "change":
            model: Transaction = _create(account, NEXT, new_root)
        elif action == "withdraw":
            model = _delete(account, NEXT)
        elif action == "keys":
            model = _signer_list(account, _check_keys(account, keys or ()))
        elif action == "swap":
            model = Batch(account=account, flags=BatchFlag.TF_ALL_OR_NOTHING,
                          raw_transactions=_swap_inner(account, new_root))
        else:
            raise ValueError("action is change, withdraw, swap or keys")
    except (TypeError, ValueError) as error:
        raise ValueError(f"say what you were asked to sign: {error}") from None
    got, wanted = tx.to_xrpl(), model.to_xrpl()
    if got.get("TransactionType") != wanted["TransactionType"]:
        return Verdict(False, f"it is a {got.get('TransactionType')}, not a "
                              f"{wanted['TransactionType']}")
    ends = [got.get("LastLedgerSequence")]
    if action == "swap":
        inner = [entry["RawTransaction"] for entry in got.get("RawTransactions", [])]
        model_inner = [entry["RawTransaction"] for entry in wanted["RawTransactions"]]
        if len(inner) != len(model_inner):
            return Verdict(False, f"the Batch holds {len(inner)} transactions, not 3")
        numbers = [part.get("Sequence") for part in inner]
        if numbers != [got.get("Sequence", 0) + step for step in (1, 2, 3)]:
            return Verdict(False, "the inner sequence numbers do not follow the Batch's own")
        for number, (part, model_part) in enumerate(zip(inner, model_inner), 1):
            if part.get("Fee") != "0" or part.get("SigningPubKey") != "" or "Signers" in part:
                return Verdict(False, f"inner transaction {number} is not a plain inner one")
            if _fixed(part) != _fixed(model_part):
                return Verdict(False, f"inner transaction {number} is not the one a swap to "
                                      "these details has")
            ends.append(part.get("LastLedgerSequence"))
        got = dict(got, RawTransactions=None)
        wanted = dict(wanted, RawTransactions=None)
    if _fixed(got) != _fixed(wanted):
        odd = sorted(name for name in set(got) | set(wanted)
                     if name not in FREE and got.get(name) != wanted.get(name))
        return Verdict(False, "it is not exactly what was asked: look at " + ", ".join(odd))
    if not str(got.get("Fee", "")).isdigit() or int(got["Fee"]) > MAX_FEE_DROPS:
        return Verdict(False, f"the fee is {got.get('Fee')} drops")
    if None in ends:
        return Verdict(False, "it has no end, so a signature could be used at any later time")
    if client is not None:
        latest = ask_patiently(client, Ledger(ledger_index="validated"),
                               "lgrNotFound")["ledger_index"]
        if min(ends) <= latest:
            return Verdict(False, f"it expired at ledger {min(ends)}")
        if max(ends) > latest + max_window:
            return Verdict(False, f"it could still be sent {max(ends) - latest} ledgers from now")
    note = ""
    if action == "change":
        note = f". If all {KEYS} keys sign it, it may count with no wait"
    elif action == "swap" and client is None:
        note = ". Whether the wait is over was NOT checked"
    elif action == "swap":
        try:
            lock = read_lock(client, account, wait)
        except LookupError as error:
            return Verdict(False, f"the lock cannot be read: {error}")
        pending = lock["pending"]
        if pending is None or pending["root"] != hex32(new_root):
            return Verdict(False, "these details are not the ones announced")
        if pending["ripe_at"] is None:
            return Verdict(False, "this announcement can never count: withdraw it and "
                                  "announce it again")
        if pending["ripe_at"] > lock["closed"]:
            return Verdict(False, f"too early: the wait is over at {iso_time(pending['ripe_at'])}")
    return Verdict(True, f"a {action}, and nothing else{note}",
                   {"action": action, "ends": max(ends)})


def sign_part(key: Wallet, tx: Transaction) -> Transaction:
    """One key's signature on a proposal. Run check_proposal() before calling this."""
    return sign(tx, key, multisign=True)


def submit(client: JsonRpcClient, tx: Transaction, signed: Sequence[Transaction]) -> Dict[str, Any]:
    """
    Put the signed copies of one proposal together and send it. For a swap,
    success is claimed only after all three inner transactions were found on
    the ledger under the Batch: net.BatchNotApplied otherwise.
    """
    result = send(client, multisign(tx, list(signed)))
    if isinstance(tx, Batch):
        try:
            result["inner"] = batch_inner(client, result)
        except LookupError as error:
            raise BatchNotApplied(f"Batch {result['hash']} was validated but applied nothing: "
                                  f"{error}", result) from None
    return result


def object_to(client: JsonRpcClient, key: Wallet, account: str, next_root: Root) -> Dict[str, Any]:
    """
    One key holder objects to an announced change: a payment of one drop to
    the lock, from the key's own account, with the announced root in its
    memo. The wait starts again. It needs no second signature, and the key's
    account needs a few XRP of its own.

    An objection stops nothing on the ledger. It makes check_payee() refuse
    the announced details until a full wait has passed with no new objection.
    """
    return send(client, Payment(account=key.address, destination=_address(account), amount="1",
                                memos=[build_memo(next_root, OBJECTION)]), key)


# --------------------------------------------------- the history, played back

def _ours(tx: Dict[str, Any], account: str) -> Optional[str]:
    """PAYEE or NEXT if this transaction makes or deletes one of the lock's own credentials."""
    if tx.get("TransactionType") not in ("CredentialCreate", "CredentialDelete"):
        return None
    sender = tx.get("Account")
    if (tx.get("Subject", sender), tx.get("Issuer", sender)) != (account, account):
        return None
    return _type_of(tx.get("CredentialType"))


def _signed_by(entry: Entry, by_hash: Dict[str, Entry], account: str) -> Optional[List[str]]:
    """
    The keys that signed a transaction of the lock: the list on a
    multi-signed one, or on the lock's own multi-signed Batch for an inner
    one. None for anything else: one key alone, a delegate, another
    account's Batch.
    """
    tx = entry["tx_json"]
    if "Delegate" in tx:
        return None
    if tx.get("Flags", 0) & TF_INNER_BATCH_TXN:
        outer = by_hash.get(entry["meta"].get("ParentBatchID", ""))
        if (outer is None or outer["tx_json"].get("TransactionType") != "Batch"
                or outer["tx_json"].get("Account") != account
                or outer["ledger_index"] != entry["ledger_index"]):
            return None
        tx = outer["tx_json"]
        if "Delegate" in tx:
            return None
    signers = sorted(item["Signer"]["Account"] for item in tx.get("Signers", []))
    return signers or None


def _keys_in(tx: Dict[str, Any]) -> Optional[List[str]]:
    """The keys a SignerListSet puts in place, or None if it is not three keys, two needed."""
    entries = [item["SignerEntry"] for item in tx.get("SignerEntries", [])]
    good = (tx.get("SignerQuorum") == QUORUM and len(entries) == KEYS
            and all(item.get("SignerWeight") == 1 and "WalletLocator" not in item
                    for item in entries))
    return sorted(item["Account"] for item in entries) if good else None


def ripe_at(pending: Dict[str, Any], keys_since: Optional[int], wait: int) -> Optional[int]:
    """
    The earliest ledger time at which an announced change may be swapped in.
    None if it never may: the keys were changed less than the wait before it
    was announced, so it has to be withdrawn and announced again.
    """
    if keys_since is None or keys_since > pending["at"] - wait:
        return None
    objections = [item["at"] for item in pending["objections"]]
    if pending["unanimous"] and not objections:
        return pending["at"]
    return max([pending["at"], *objections]) + wait


def replay(history: Sequence[Entry], account: str, wait: int) -> Dict[str, Any]:
    """
    Play an account's history back and say how its lock got to where it is.
    Needs no network. `history` is every validated transaction that touched
    the account, in the shape net.account_history() returns. `wait` is in
    seconds.

    Returns a dict:
      opened_at   ledger time the master key went off with three keys in place.
                  From then on any change of an account setting, a regular
                  key, a delegate, a key list that is not three with two
                  needed, or a step two keys did not sign, ends the lock
      keys, keys_since    the three keys, and when they were last set
      payee       None, or root, since, how ("set up" or "changed"), and
                  `problem`: None if the details came into force by the rules
      pending     None, or root, at, signed_by, unanimous, objections, ripe_at
      problem     None, or why the lock as a whole cannot be trusted any more
    """
    _address(account)
    _check_wait(wait)
    entries = sorted(history, key=lambda e: (e["ledger_index"], e["meta"]["TransactionIndex"]))
    by_hash = {entry["hash"]: entry for entry in entries}
    state: Dict[str, Any] = {"opened_at": None, "keys": None, "keys_since": None, "payee": None,
                             "pending": None, "problem": None}
    master_off, rekeyed = False, False

    def broken(reason: str, entry: Entry) -> None:
        if state["problem"] is None:
            state["problem"] = f"{reason}, in ledger {entry['ledger_index']}"

    for entry in entries:
        tx, when = entry["tx_json"], entry["tx_json"].get("date")
        if entry["meta"].get("TransactionResult") != "tesSUCCESS":
            continue
        pending = state["pending"]
        if tx.get("Account") != account:
            # Anyone may delete a credential once it has expired. The lock makes
            # none that expire, but two keys could, so it is followed here.
            gone = _ours(tx, account) if tx.get("TransactionType") == "CredentialDelete" else None
            if gone == NEXT:
                state["pending"] = None
            elif gone == PAYEE:
                state["payee"] = None
            # An objection: one drop or more, from one of the keys, naming what is announced.
            try:
                memo = parse_memo(tx)
            except ValueError:
                continue
            if (tx.get("TransactionType") == "Payment" and tx.get("Destination") == account
                    and "Delegate" not in tx and memo.get("kind") == OBJECTION
                    and pending is not None and memo.get("root") == pending["root"]
                    and tx["Account"] in (state["keys"] or [])):
                pending["objections"].append({"by": tx["Account"], "at": when,
                                              "tx": entry["hash"]})
            continue

        kind, which = tx.get("TransactionType"), _ours(tx, account)
        switch = ASF_DISABLE_MASTER in (tx.get("SetFlag"), tx.get("ClearFlag"))
        setting = (kind == "AccountSet" and ("SetFlag" in tx or "ClearFlag" in tx
                                             or tx.get("Flags", 0) & TF_ACCOUNT_SET))
        if not (which or setting or kind in ("SignerListSet", "SetRegularKey", "DelegateSet")):
            continue                            # nothing to do with the lock
        signed_by = _signed_by(entry, by_hash, account)
        is_open = state["opened_at"] is not None
        if is_open and len(signed_by or []) < QUORUM:
            broken(f"a {kind} that two keys did not sign", entry)

        if kind == "SignerListSet":
            state["keys"], state["keys_since"] = _keys_in(tx), when
            rekeyed = rekeyed or is_open
            if is_open and state["keys"] is None:
                broken(f"the keys were set to something other than {KEYS} with {QUORUM} "
                       "needed", entry)
        elif kind == "AccountSet":
            if is_open:
                # Once open, the lock's settings are final. DepositAuth or a
                # required tag would keep an objection from arriving.
                broken("the account's own master key was switched back on"
                       if tx.get("ClearFlag") == ASF_DISABLE_MASTER
                       else "a setting of the account was changed", entry)
            elif switch:
                master_off = tx.get("SetFlag") == ASF_DISABLE_MASTER
        elif kind in ("SetRegularKey", "DelegateSet"):
            if state["opened_at"] is not None:
                broken(f"a {kind} after the lock was opened", entry)
        elif kind == "CredentialCreate" and which == NEXT:
            # All three keys skip the wait only if they are the keys the lock
            # was opened with. Otherwise two keys could replace the third with
            # one of their own and be "all three". An announcement with an end
            # date could vanish before the wait is over, so it never counts.
            state["pending"] = {
                "root": None if "Expiration" in tx else uri_root(tx.get("URI")),
                "at": when, "tx": entry["hash"], "signed_by": signed_by or [], "objections": [],
                "unanimous": (bool(state["keys"]) and not rekeyed
                              and set(signed_by or []) >= set(state["keys"]))}
        elif kind == "CredentialDelete" and which == NEXT:
            state["pending"] = None
        elif kind == "CredentialDelete" and which == PAYEE:
            state["payee"] = None
        elif kind == "CredentialCreate" and which == PAYEE:
            root, problem, how = uri_root(tx.get("URI")), None, "changed"
            if "Expiration" in tx:
                problem = "the payee credential has an end date"
            elif state["opened_at"] is None:
                how = "set up"
            elif pending is None or pending["root"] is None or pending["root"] != root:
                problem = "they came into force without being announced first"
            else:
                ripe = ripe_at(pending, state["keys_since"], wait)
                if ripe is None:
                    problem = ("they were announced less than the wait after the keys "
                               "were changed")
                elif when < ripe:
                    over = "an objection" if pending["objections"] else "the announcement"
                    problem = (f"they came into force {ripe - when} seconds before the wait "
                               f"after {over} was over")
            state["payee"] = {"root": root, "since": when, "how": how, "problem": problem,
                              "tx": entry["hash"], "announced_at": pending and pending["at"],
                              "signed_by": pending["signed_by"] if pending else [],
                              "objections": len(pending["objections"]) if pending else 0}
        if (not is_open and master_off and state["keys"]
                and kind in ("AccountSet", "SignerListSet")):
            state["opened_at"] = when

    if state["pending"] is not None:
        state["pending"]["ripe_at"] = ripe_at(state["pending"], state["keys_since"], wait)
    return state


# --------------------------------------------------------- reading the ledger

def _state_problem(client: JsonRpcClient, account: str, ledger_index: int) -> Dict[str, Any]:
    """
    The lock as one ledger holds it: {"problem", "keys", "payee", "next"}.
    `problem` says why it is not a lock at all, or is None.
    """
    info = ask_patiently(client, AccountInfo(account=account, ledger_index=ledger_index),
                         "lgrNotFound")
    if not info.get("validated"):
        raise LookupError("ledger not validated")
    data, owned, marker = info["account_data"], [], None
    while True:
        page = ask_patiently(client, AccountObjects(account=account, ledger_index=ledger_index,
                                                    marker=marker), "lgrNotFound")
        if not page.get("validated"):
            raise LookupError("ledger not validated")
        owned += page["account_objects"]
        marker = page.get("marker")
        if marker is None:
            break
    found: Dict[str, Any] = {"problem": None, "keys": None}
    for which in (PAYEE, NEXT):
        node = ledger_object(client, ledger_index,
                      index=credential_id_hex(account, account, _hex(TYPES[which])))
        found[which] = None if node is None else uri_root(node.get("URI"))
        if node is not None and (not node["Flags"] & LSF_ACCEPTED or "Expiration" in node
                                 or found[which] is None):
            found["problem"] = f"the {which} credential is not one this module makes"
    lists = [item for item in owned if item["LedgerEntryType"] == "SignerList"]
    votes = {item["SignerEntry"]["Account"]: item["SignerEntry"]["SignerWeight"]
             for item in (lists[0]["SignerEntries"] if lists else [])}
    if not data.get("Flags", 0) & LSF_DISABLE_MASTER:
        found["problem"] = "the account's own master key still works"
    elif "RegularKey" in data:
        found["problem"] = f"a regular key, {data['RegularKey']}, can act alone"
    elif data.get("Flags", 0) & (LSF_REQUIRE_DEST_TAG | LSF_DEPOSIT_AUTH):
        found["problem"] = "the account keeps payments out, so an objection cannot arrive"
    elif any(item["LedgerEntryType"] == "Delegate" and item.get("Account") == account
             for item in owned):
        found["problem"] = "the account has given another account the right to act for it"
    elif (len(lists) != 1 or lists[0]["SignerQuorum"] != QUORUM or len(votes) != KEYS
          or set(votes.values()) != {1}):
        found["problem"] = f"the signer list is not {KEYS} keys with {QUORUM} needed"
    else:
        found["keys"] = sorted(votes)
    return found


def read_lock(client: JsonRpcClient, account: str, wait: int,
              ledger_index: Union[int, str] = "validated") -> Dict[str, Any]:
    """
    The lock as the ledger and the account's whole history show it: what
    replay() returns, plus `ledger_index`, `closed` and `state_problem`. For
    key holders who watch for announcements, and for anyone about to swap.

    Raises LookupError if the server cannot show the whole history, or if
    the history and the ledger's own state disagree. An account that ever
    used Tickets fails for that reason: the ledger cannot then show that
    nothing is left out.
    """
    account = _address(account)
    _check_wait(wait)
    moment = moment_at(client, ledger_index)
    now = _state_problem(client, account, moment.index)
    reach = account_history(client, account, -1, moment.index)
    if not reach:
        raise LookupError("the server has no history for this account")
    full_history(client, account, moment.index)     # nothing the account sent is missing
    # A history that starts at -1 may have gaps. This reading fails unless the
    # server holds every ledger since the account was made.
    history = account_history(client, account, reach[0]["ledger_index"], moment.index)
    state = replay(history, account, wait)
    seen = {PAYEE: state["payee"] and state["payee"]["root"],
            NEXT: state["pending"] and state["pending"]["root"]}
    if now["problem"] is None and (seen[PAYEE] != now[PAYEE] or seen[NEXT] != now[NEXT]
                                   or state["keys"] != now["keys"]):
        raise LookupError("the account's history and the ledger's state disagree")
    return dict(state, ledger_index=moment.index, closed=moment.closed,
                state_problem=now["problem"], on_ledger=now)


def check_payee(client: JsonRpcClient, account: str, details_root: Root, *, wait: int,
                ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    What a payer runs before it pays, and before it changes the details it
    has on file. `details_root` is the root of the details in hand. `wait` is
    the payer's own rule, in seconds: how long new details must have been
    announced before they count.

    It passes only if all of this holds, in one ledger:
      1. The account is a lock now: master key off, no regular key, no
         delegate, three keys with two needed.
      2. Its payee credential holds exactly this root.
      3. Its history is whole, and every step of the lock since it was
         opened was signed by two keys.
      4. These details were there when the lock was opened, or they were
         announced, the wait passed with no objection in it, and the keys
         were not changed in the wait before the announcement. The three
         keys the lock was opened with may together skip the wait.

    The wait is measured between the announcement and the swap, not up to
    today. Details swapped in after three days fail a payer whose wait is
    five, and go on failing: the third key holder may have counted on five.
    So a carrier should tell its payers how long it waits, and wait that long.

    On a refusal, hold the payment and call the carrier on a number you
    already had. details["pending"] tells of a change that is announced and
    not yet in force: keep paying the old details until this passes for the
    new ones.

    Take the account's address from somewhere a thief could not have
    written it. A lock the thief opened passes for the thief's details.
    """
    account = _address(account)
    try:
        root = hex32(details_root)
        lock = read_lock(client, account, wait, ledger_index)
    except (LookupError, ValueError) as error:
        if isinstance(error, ValueError) and not isinstance(error, LookupError):
            raise
        return Verdict(False, f"the lock cannot be read: {error}")
    payee, pending, closed = lock["payee"], lock["pending"], lock["closed"]
    facts = {name: lock[name] for name in ("ledger_index", "closed", "keys", "keys_since",
                                           "opened_at", "payee", "pending")}
    facts["keys_changed_in_the_last_wait"] = bool(
        lock["keys_since"] and lock["opened_at"] and lock["keys_since"] > lock["opened_at"]
        and lock["keys_since"] > closed - wait)
    for problem in (lock["state_problem"], lock["problem"]):
        if problem is not None:
            return Verdict(False, f"this is not a working lock: {problem}", facts)
    if payee is None or payee["root"] != root:
        if pending is not None and pending["root"] == root:
            ripe = pending["ripe_at"]
            when = ("never: withdraw it and announce it again" if ripe is None
                    else f"no sooner than {iso_time(ripe)}")
            return Verdict(False, f"these details are announced, not in force. They may come "
                                  f"into force {when}. Keep paying the details on file", facts)
        return Verdict(False, "these are not the pay-to details on the ledger", facts)
    if payee["problem"] is not None:
        return Verdict(False, f"these details are on the ledger, but {payee['problem']}", facts)
    how = "since the lock was set up" if payee["how"] == "set up" else (
        f"announced {iso_time(payee['announced_at'])} by {len(payee['signed_by'])} keys, "
        f"in force since {iso_time(payee['since'])}")
    notes = ""
    if pending is not None:
        notes += f". A change was announced {iso_time(pending['at'])} and is not in force"
    if facts["keys_changed_in_the_last_wait"]:
        notes += f". The keys were changed {iso_time(lock['keys_since'])}"
    return Verdict(True, f"the pay-to details on the ledger, {how}{notes}", facts)
