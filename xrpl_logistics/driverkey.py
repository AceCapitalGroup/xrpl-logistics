"""
Driver keys: a phone that signs handoffs for a carrier and nothing else.

A carrier wants each driver's phone to sign, and wants to cut off a lost
phone at once. Three ways to set that up were built and compared:

  Delegation   The carrier's account lets a driver's account send a no-op
               AccountSet in the carrier's name. The ledger enforces the cut-off.
               The right is broader than it looks: see STAMP_RIGHT.
  Roster       Each driver signs with their own key. The carrier stamps the
               root of a list of its drivers. A handoff is judged by the list
               in force in the handoff's own ledger. This is the one to use.
  Signer list  Rejected. A key on the carrier's signer list can do anything the
               account can do. examples/07_driverkey.py shows it, and there is
               no code for it here.

    grant_stamp_right, revoke_stamp_right, delegated_rights
    delegated_stamp          a stamp in the carrier's name, sent by the driver
    verify_delegated_stamp   the only check in the project that accepts one

    make_roster, publish_roster, show_driver
    roster_at                the roster in force in a given ledger
    verify_on_roster         was this driver on it?
    verify_driver_stamp      a stamp by a driver alone, judged by the roster
    verify_driver_handoff    a co-signed handoff, judged by the roster

    make_tickets, last_ledger_in, sign_ticket_stamp
                             stamps signed in a dead zone and sent later

    structure_cost           what each way costs for a number of drivers

A delegated stamp is a record type of its own. The core refuses every stamp
that has a Delegate field, on purpose, because the account it names did not
sign it. So a delegated stamp says what it is in its memo too: its kind starts
with "delegated-". Neither kind of stamp can pass for the other.

No driver's name, licence or phone number goes on the ledger. A roster is a
Packet, so each driver is a salted hash on it. docs/modules/driverkey.md says
what an outsider can still see.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

from xrpl.clients import JsonRpcClient
from xrpl.core import addresscodec
from xrpl.models.requests import Ledger, LedgerEntry
from xrpl.models.requests.ledger_entry import Delegate
from xrpl.models.transactions import AccountSet, DelegateSet, TicketCreate
from xrpl.models.transactions.delegate_set import GranularPermission, Permission
from xrpl.transaction import sign
from xrpl.wallet import Wallet

from .handoff import verify_cosign_batch, verify_detached_bundle
from .net import (account_history, ask_patiently, fetch_tx, iso_time, ledger_time, receipt, send,
                  validated_ledger)
from .record import Packet, Verdict, hex32, verify_disclosure
from .stamp import (MEMO_TYPE_PREFIX, as_stamp, build_memo, check_kind, check_ref, stamp,
                    verify_stamp)

DELEGATED_PREFIX = "delegated-"     # the kind of every delegated stamp starts with this
ROSTER_KIND = "driver-roster"
MAX_CLOCK_GAP = 60                  # seconds the latest ledger may be from this machine's clock
SIGNERS_PER_LIST = 32               # the ledger's limit for one signer list

# An AccountSet cannot be delegated as a whole. Each of these lets a delegate
# change one setting, and so also lets it send an AccountSet that changes
# nothing and carries any memo.
ACCOUNT_SET_RIGHTS = {right.value for right in (
    GranularPermission.ACCOUNT_DOMAIN_SET, GranularPermission.ACCOUNT_EMAIL_HASH_SET,
    GranularPermission.ACCOUNT_MESSAGE_KEY_SET, GranularPermission.ACCOUNT_TICK_SIZE_SET,
    GranularPermission.ACCOUNT_TRANSFER_RATE_SET)}
# The least harmful of the five for a carrier. TickSize rounds the prices of
# tokens this account issues, and a carrier issues none.
STAMP_RIGHT = GranularPermission.ACCOUNT_TICK_SIZE_SET

# Every field a delegated stamp has. A setting, a second signer or a tag is refused.
DELEGATED_FIELDS = {"TransactionType", "Account", "Delegate", "Fee", "Sequence", "TicketSequence",
                    "LastLedgerSequence", "Flags", "Memos", "SigningPubKey", "TxnSignature"}
FULLY_CANONICAL = 0x80000000        # a flag some wallets add. It changes nothing


# ------------------------------------------------------------ small helpers

def _address(value: Any) -> str:
    """Return a classic address, or raise ValueError. For values the caller supplies."""
    if not isinstance(value, str) or not addresscodec.is_valid_classic_address(value):
        raise ValueError(f"{value!r} is not an account address")
    return value


def _labels(kind: str, ref: str) -> None:
    """Raise ValueError unless both are given. In the core, None means "not checked"."""
    check_kind(kind)
    if check_ref(ref) is None:
        raise ValueError("name the ref you expect")


# ---------------------------------------------------------------- delegation

def grant_stamp_right(client: JsonRpcClient, carrier: Wallet, driver: str) -> Dict[str, Any]:
    """
    Let a driver's account send stamps in the carrier's name. The driver's
    account must exist on the ledger, and it pays the fees.

    This gives the driver more than stamping. It can also change the TickSize
    setting, write any memo in the carrier's name, and use up the carrier's
    sequence numbers and Tickets.
    """
    return _set_rights(client, carrier, driver, [Permission(permission_value=STAMP_RIGHT)])


def revoke_stamp_right(client: JsonRpcClient, carrier: Wallet, driver: str) -> Dict[str, Any]:
    """Take every right back from a driver's account, in one transaction."""
    return _set_rights(client, carrier, driver, [])


def _set_rights(client: JsonRpcClient, carrier: Wallet, driver: str,
                permissions: List[Permission]) -> Dict[str, Any]:
    return send(client, DelegateSet(account=carrier.address, authorize=_address(driver),
                                    permissions=permissions), carrier)


def delegated_rights(client: JsonRpcClient, carrier: str, driver: str,
                     ledger_index: Union[int, str] = "validated") -> List[str]:
    """
    The rights the carrier has delegated to the driver's account, as one
    ledger holds them. An empty list if there are none. LookupError if the
    server does not have that ledger.
    """
    which = Delegate(account=_address(carrier), authorize=_address(driver))
    try:
        found = ask_patiently(client, LedgerEntry(delegate=which, ledger_index=ledger_index),
                              "lgrNotFound")
    except LookupError as error:
        if str(error) != "entryNotFound":
            raise
        return []
    if not found.get("validated"):
        raise LookupError("ledger not validated")
    return [entry["Permission"]["PermissionValue"] for entry in found["node"]["Permissions"]]


def _delegated(driver: Wallet, carrier: str, root: Union[str, bytes], kind: str, ref: str,
               **more: Any) -> AccountSet:
    """The unsigned delegated stamp."""
    _labels(kind, ref)
    return AccountSet(account=_address(carrier), delegate=driver.address,
                      memos=[build_memo(root, DELEGATED_PREFIX + kind, ref)], **more)


def delegated_stamp(client: JsonRpcClient, driver: Wallet, carrier: str,
                    root: Union[str, bytes], kind: str, ref: str) -> Dict[str, Any]:
    """
    A stamp in the carrier's name, sent and paid for by the driver's account.
    Returns what stamp.as_stamp() returns. The kind on the ledger is
    "delegated-" followed by `kind`.

    It uses the carrier's next sequence number. Two drivers who send at the
    same moment collide, and one of them has to send again.
    """
    return as_stamp(send(client, _delegated(driver, carrier, root, kind, ref), driver))


def _delegated_problem(tx: Dict[str, Any], found: Dict[str, Any], root: str, carrier: str,
                       driver: str, kind: str, ref: str) -> Optional[str]:
    """Why a transaction is not this delegated stamp. None if it is."""
    if not found["validated"]:
        return "the transaction is not in a validated ledger"
    if found["result"] != "tesSUCCESS":
        return f"the transaction failed on the ledger ({found['result']})"
    if found["type"] != "AccountSet":
        return f"the transaction is a {found['type']}, not an AccountSet"
    if found["delegate"] is None:
        return f"signed by {found['account']} itself, not by a delegate"
    if found["account"] != carrier:
        return f"in the name of {found['account']}, not of {carrier}"
    if found["delegate"] != driver:
        return f"sent by the delegate {found['delegate']}, not by {driver}"
    # Ledger fields start with a capital. The rest, such as "date", the server adds.
    extra = sorted(name for name in tx if name[:1].isupper() and name not in DELEGATED_FIELDS)
    if extra:
        return "not a plain stamp: it also carries " + ", ".join(extra)
    if tx.get("Flags", 0) not in (0, FULLY_CANONICAL) or len(tx["Memos"]) != 1:
        return "not a plain stamp: it has flags or a second memo"
    expected = {"kind": DELEGATED_PREFIX + kind, "ref": ref, "root": root}
    wrong = [name for name in ("kind", "ref", "root") if found["memo"].get(name) != expected[name]]
    if wrong or found["memo"] != expected:
        return "the memo has a different " + (" and ".join(wrong) or "shape")
    return None


def verify_delegated_stamp(client: JsonRpcClient, tx_hash: str, expected_root: Union[str, bytes],
                           *, carrier: str, driver: str, kind: str, ref: str) -> Verdict:
    """
    Check a stamp that a driver's account sent in the carrier's name.

    It passes only if a validated, successful AccountSet names `carrier` as its
    Account and `driver` as its Delegate, changes nothing, carries this root
    with the kind "delegated-<kind>" and this ref, and the ledger that holds it
    also holds a delegation from that carrier to that driver.

    A pass means the driver's key said this, with a right the carrier had given
    it and not yet taken back. It does not mean the carrier signed anything.

    A delegation that was taken back in the very ledger of the stamp counts as
    gone, although the ledger let the stamp in.
    """
    _labels(kind, ref)
    root, carrier, driver = hex32(expected_root), _address(carrier), _address(driver)
    try:
        result = fetch_tx(client, tx_hash)
        found = as_stamp(result)
    except LookupError as error:
        return Verdict(False, f"transaction not found ({error})")
    except ValueError as error:
        return Verdict(False, str(error))
    problem = _delegated_problem(result["tx_json"], found, root, carrier, driver, kind, ref)
    if problem is not None:
        return Verdict(False, problem, found)
    try:
        rights = delegated_rights(client, carrier, driver, found["ledger_index"])
    except LookupError as error:
        return Verdict(False, f"the server could not say what was delegated ({error})", found)
    if not ACCOUNT_SET_RIGHTS & set(rights):
        return Verdict(False, f"ledger {found['ledger_index']} holds no delegation of this right "
                              f"from {carrier} to {driver}", found)
    return Verdict(True, f"stamped for {carrier} by its delegate {driver} at "
                         f"{found['close_time_iso']}", dict(found, rights=rights))


# -------------------------------------------------------------------- roster

def _entry(driver: str) -> str:
    """The name of a driver's field in a roster."""
    return "driver:" + _address(driver)


def limited(role: str, kinds: Iterable[str], until: Optional[int] = None) -> Dict[str, Any]:
    """
    A roster entry for someone who may sign only some kinds of record, such as
    a dispatcher who books loads: limited("dispatcher", ["tender"]).

    role    a word for the checker to read, such as "dispatcher"
    kinds   the kinds of record this key may sign for the carrier. Any other
            kind is refused.
    until   Ripple seconds. From then on the entry counts for nothing. None
            means it lasts until the carrier publishes a roster without it.
    """
    kinds = sorted(set(kinds))
    if not isinstance(role, str) or not role or not kinds:
        raise ValueError("a limited entry needs a role and at least one kind")
    for kind in kinds:
        _labels(kind, "x")
    if until is not None and (type(until) is not int or until <= 0):
        raise ValueError("until must be a time in Ripple seconds")
    return {"role": role, "kinds": kinds, "until": until}


def _limits_problem(entry: Any, kind: Optional[str], closed: Optional[int]) -> Optional[str]:
    """Why a limited roster entry does not cover this kind at this time. None if it does."""
    if (not isinstance(entry, dict) or set(entry) != {"role", "kinds", "until"}
            or not isinstance(entry["kinds"], list)):
        return "its entry on the roster is malformed"
    if kind is None:
        return f"it is listed as a {entry['role']} for some kinds of record only: name the kind"
    if kind not in entry["kinds"]:
        return f"it is listed as a {entry['role']}, and may not sign a record of kind {kind!r}"
    if entry["until"] is not None and closed is None:
        return "its entry has an end, and the time of that ledger could not be read"
    if entry["until"] is not None and closed >= entry["until"]:
        return f"its entry ended at {iso_time(entry['until'])}"
    return None


def make_roster(carrier: str, drivers: Iterable[str],
                others: Optional[Dict[str, Dict[str, Any]]] = None) -> Packet:
    """
    The carrier's list of the accounts that may sign for it, as a Packet: one
    field for each, and one that names the carrier. Every field is hashed with
    its own salt, so the root gives no account away.

    drivers   accounts that may sign any kind of record
    others    account -> limited(...), for a dispatcher or anyone else who may
              sign only some kinds, or only until a date

    An empty list is allowed. It cuts everyone off.
    """
    fields: Dict[str, Any] = {"carrier": _address(carrier)}
    fields.update((_entry(driver), True) for driver in drivers)
    for account, entry in (others or {}).items():
        if _entry(account) in fields:
            raise ValueError(f"{account} is on the roster twice")
        fields[_entry(account)] = limited(entry.get("role"), entry.get("kinds") or [],
                                          entry.get("until"))
    return Packet(fields)


def publish_roster(client: JsonRpcClient, carrier: Wallet, roster: Packet) -> Dict[str, Any]:
    """
    Stamp a roster. From that ledger on it replaces the one before, so a driver
    who is not on it is cut off. Any number of drivers can change at once.

    Keep every roster (Packet.to_private_dict). Without it nobody can show that
    a driver was on it.
    """
    if roster.fields.get("carrier") != carrier.address:
        raise ValueError("this roster names another carrier")
    return stamp(client, carrier, roster.root(), ROSTER_KIND)


def show_driver(roster: Packet, driver: str) -> Dict[str, Any]:
    """Proof that one driver is on a roster. It names no other driver. KeyError if not on it."""
    return roster.disclose(["carrier", _entry(driver)])


def _last_roster(history: List[Dict[str, Any]], carrier: str) -> Optional[Dict[str, Any]]:
    """The last roster stamp the carrier itself signed, in a history. None if there is none."""
    memo_type = (MEMO_TYPE_PREFIX + ROSTER_KIND).encode().hex().upper()
    rosters = [
        entry for entry in history
        if entry["tx_json"].get("Account") == carrier
        and "Delegate" not in entry["tx_json"]      # a delegate can write this memo too
        and entry["meta"]["TransactionResult"] == "tesSUCCESS"
        and any(memo.get("Memo", {}).get("MemoType", "").upper() == memo_type
                for memo in entry["tx_json"].get("Memos", []))]
    return max(rosters, default=None,
               key=lambda entry: (entry["ledger_index"], entry["meta"]["TransactionIndex"]))


def roster_at(client: JsonRpcClient, carrier: str, ledger_index: int) -> Dict[str, Any]:
    """
    The roster stamp in force in a ledger: the last one the carrier signed in
    that ledger or before it. Found by reading the carrier's own history, so
    nobody has to be asked which one it is.

    Raises LookupError if there is none, or if the server does not hold every
    ledger since that roster. Raises ValueError if the last one is malformed:
    the carrier meant to change something, and nobody can say what. The same
    goes for one that stamps a set of offline signatures. Anyone can sign such a
    set and ask the carrier to stamp it, so it is not the carrier's word.
    """
    found = _last_roster(account_history(client, _address(carrier), -1, ledger_index), carrier)
    if found is None:
        raise LookupError(f"{carrier} had stamped no roster by ledger {ledger_index}")
    # A history that starts at -1 may have gaps, and a later roster could be in
    # one. This second reading fails unless the server holds the whole range.
    found = _last_roster(account_history(client, carrier, found["ledger_index"], ledger_index),
                         carrier)
    if found is None:
        raise LookupError("the server gave two different histories")
    roster = as_stamp(found)
    if "bundle" in roster["memo"]:
        raise ValueError("the last roster only stamps a set of offline signatures")
    return roster


def _latest_ledger(client: JsonRpcClient) -> int:
    """The latest validated ledger. LookupError if the server looks stuck or unsure."""
    return validated_ledger(client, MAX_CLOCK_GAP)[0]


def verify_on_roster(client: JsonRpcClient, carrier: str, driver: str, shown: Dict[str, Any],
                     ledger_index: Optional[int] = None, kind: Optional[str] = None) -> Verdict:
    """
    Was this account on the carrier's roster in this ledger? With no ledger
    given: is it on the roster now?

    `kind` is the kind of record it signed. An account listed with limited()
    passes only for a kind its entry names, and only before its entry ends,
    by the close time of the ledger it is judged in. A driver's entry has no
    limits, and `kind` is not looked at.

    `shown` is from show_driver(). It may come from the driver: it is checked
    against the root of the roster in force, which is read from the ledger. A
    proof from an older roster does not match, even for a driver who is still
    on the new one.

    This does not say that the driver is the one asking. Have the driver sign:
    see verify_driver_handoff().
    """
    _address(carrier)
    name = _entry(driver)
    try:
        at = _latest_ledger(client) if ledger_index is None else ledger_index
        roster = roster_at(client, carrier, at)
    except (LookupError, ValueError) as error:
        return Verdict(False, f"no roster to judge by: {error}")
    proof = verify_disclosure(roster["memo"]["root"], shown)
    since = f"the roster of {roster['close_time_iso']}, in force in ledger {at}"
    if not proof:
        return Verdict(False, f"not proven to be on {since}: {proof.reason}", roster)
    if proof.details["fields"].get("carrier") != carrier:
        return Verdict(False, "the proof does not show that the roster is this carrier's", roster)
    entry = proof.details["fields"].get(name)
    if entry is None or entry is False:
        return Verdict(False, f"the proof is not for {driver}", roster)
    if entry is not True:
        closed = None
        if isinstance(entry, dict) and entry.get("until") is not None:
            try:
                closed = ledger_time(client, at)
            except LookupError:
                pass
        problem = _limits_problem(entry, kind, closed)
        if problem is not None:
            return Verdict(False, f"{driver} is on {since}, but {problem}", roster)
    return Verdict(True, f"{driver} is on {since}",
                   dict(roster, judged_in_ledger=at, entry=entry))


def _judge(client: JsonRpcClient, signed: Verdict, carrier: str, driver: str,
           shown: Dict[str, Any], kind: str) -> Verdict:
    """A signature that checked out, judged by the roster in force in its own ledger."""
    if not signed:
        return signed
    listed = verify_on_roster(client, carrier, driver, shown, signed.details["ledger_index"],
                              kind)
    if not listed:
        return Verdict(False, f"signed, but {listed.reason}", signed.details)
    since = listed.details["close_time_iso"]
    return Verdict(True, f"{signed.reason}, and on the roster of {since}",
                   dict(signed.details, roster=listed.details))


def verify_driver_stamp(client: JsonRpcClient, tx_hash: str, expected_root: Union[str, bytes], *,
                        carrier: str, driver: str, shown: Dict[str, Any], kind: str,
                        ref: str) -> Verdict:
    """
    Check a stamp that a driver signed alone, from the driver's own account,
    and that the driver was on the carrier's roster in the stamp's ledger. A
    stamp of a set of offline signatures is refused: any account may send one,
    for a handoff that is not its own.
    """
    _labels(kind, ref)
    _address(carrier)
    signed = verify_stamp(client, tx_hash, expected_root, _address(driver), expected_kind=kind,
                          expected_ref=ref)
    if signed and signed.details["type"] != "AccountSet":
        return Verdict(False, f"the transaction is a {signed.details['type']}, not a stamp")
    if signed and "bundle" in signed.details["memo"]:
        return Verdict(False, "it stamps a set of offline signatures: use verify_driver_handoff",
                       signed.details)
    return _judge(client, signed, carrier, driver, shown, kind)


def verify_driver_handoff(client: JsonRpcClient, tx_hash: str, expected_root: Union[str, bytes],
                          *, carrier: str, driver: str, others: Sequence[str],
                          shown: Dict[str, Any], kind: str, ref: str,
                          signatures: Optional[Sequence[Dict[str, Any]]] = None) -> Verdict:
    """
    Check a handoff that a driver co-signed, and that the driver was on the
    carrier's roster in the handoff's own ledger.

    others      the other accounts that must have signed, such as the dock.
                The signers must be the driver and exactly these.
    shown       from show_driver(), for the roster in force then
    signatures  the detached signatures, for a handoff signed offline. Leave it
                out for one made with a Batch.

    A pass does not say the driver was working for this carrier. A roster needs
    no consent, so any carrier can list any address. Put the carrier in the
    record that is signed.

    An offline handoff is judged by the ledger of its stamp. If the driver was
    cut off between the signing and the stamp, it is refused. The ledger cannot
    know that the signature came first.
    """
    _labels(kind, ref)
    _address(carrier)
    parties = {_address(driver), *(_address(other) for other in others)}
    if len(parties) < 2:
        return Verdict(False, "name the other party: a handoff has two sides")
    if signatures is None:
        signed = verify_cosign_batch(client, tx_hash, expected_root, sorted(parties),
                                     expected_kind=kind, expected_ref=ref, exact_accounts=True)
    else:
        signed = verify_detached_bundle(client, tx_hash, signatures, expected_root,
                                        sorted(parties), expected_kind=kind, expected_ref=ref)
        if signed and set(signed.details["parties"]) != parties:
            return Verdict(False, "signed by other parties as well")
    return _judge(client, signed, carrier, driver, shown, kind)


# ---------------------------------------------------------------- dead zones

def make_tickets(client: JsonRpcClient, wallet: Wallet, count: int) -> Dict[str, Any]:
    """
    Set aside sequence numbers for transactions to be signed offline. Needs
    signal. Each Ticket locks one owner reserve until it is used. 250 at most.
    Returns the receipt() facts plus `tickets`, a list of numbers.
    """
    made = send(client, TicketCreate(account=wallet.address, ticket_count=count), wallet)
    created = [node.get("CreatedNode", {}) for node in made["meta"]["AffectedNodes"]]
    return dict(receipt(made), tickets=sorted(
        node["NewFields"]["TicketSequence"] for node in created
        if node.get("LedgerEntryType") == "Ticket"))


def last_ledger_in(client: JsonRpcClient, seconds: int) -> int:
    """
    The ledger index to expect `seconds` from now, from the pace of the last
    thousand ledgers. Work it out while there is signal. It is an estimate:
    ledgers do not close at a fixed rate.
    """
    now = ask_patiently(client, Ledger(ledger_index="validated"), "lgrNotFound")
    then = ask_patiently(client, Ledger(ledger_index=now["ledger_index"] - 1000), "lgrNotFound")
    took = now["ledger"]["close_time"] - then["ledger"]["close_time"]
    return now["ledger_index"] + max(1, seconds * 1000 // took)


def sign_ticket_stamp(wallet: Wallet, ticket: int, root: Union[str, bytes], kind: str, ref: str,
                      last_ledger: int, *, carrier: Optional[str] = None,
                      fee: int = 10) -> AccountSet:
    """
    Sign a stamp with no network at all. Send it later with net.send(client, tx).

    ticket       from make_tickets(). Stamps on different Tickets can be sent in
                 any order. A Ticket works once.
    last_ledger  after this ledger the stamp is void: see last_ledger_in(). Too
                 soon, and it dies in the dead zone. Too late, and whoever holds
                 the signed stamp can send it for that long.
    carrier      leave out for a stamp by the wallet's own account. Name the
                 carrier for a delegated stamp. The Ticket is then the carrier's.
    fee          in drops. It is fixed now, so allow for a busy ledger.

    The time on record will be when it was sent, not when it was signed.
    """
    if type(last_ledger) is not int:
        raise ValueError("last_ledger is a ledger index: without one the stamp never expires")
    fixed = {"sequence": 0, "ticket_sequence": ticket, "last_ledger_sequence": last_ledger,
             "fee": str(fee)}
    if carrier is not None:
        return sign(_delegated(wallet, carrier, root, kind, ref, **fixed), wallet)
    _labels(kind, ref)
    return sign(AccountSet(account=wallet.address, memos=[build_memo(root, kind, ref)], **fixed),
                wallet)


# ---------------------------------------------------------------------- cost

def structure_cost(structure: str, drivers: int, base_reserve: int = 1_000_000,
                   owner_reserve: int = 200_000) -> Dict[str, int]:
    """
    What one way of setting up driver keys costs. Reserves are in drops and are
    locked, not spent. `add_one` and `remove_one` are transactions for one more
    driver and one less. The structures:

      delegation       a funded account and a Delegate object for each driver
      roster-accounts  a funded account for each driver, and one roster
      roster-keys      drivers hold a key with no account, and sign offline only
      signer-list      32 keys on each account, so more drivers need more accounts
    """
    if type(drivers) is not int or drivers < 1:
        raise ValueError("drivers is a whole number, at least 1")
    lists = -(-drivers // SIGNERS_PER_LIST)
    full = drivers % SIGNERS_PER_LIST == 0              # one more driver needs one more account
    accounts, objects, add_one = {
        "delegation": (1 + drivers, drivers, 2),        # open the account, then DelegateSet
        "roster-accounts": (1 + drivers, 0, 2),         # open the account, then a new roster
        "roster-keys": (1, 0, 1),
        "signer-list": (lists, lists, 2 if full else 1),
    }[structure]
    return {"accounts": accounts, "objects": objects,
            "reserve_drops": accounts * base_reserve + objects * owner_reserve,
            "add_one": add_one, "remove_one": 1}
