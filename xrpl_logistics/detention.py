"""
Detention: how long the truck waited at the dock, and who pays.

The terms of an appointment sit in the load record (record.Packet), so every
signature on that record's root is also a signature on the terms.

    Terms, Deposits        what was agreed: times, free time, rate, cap, deposits
    make_packet            the record that holds them
    Appointment            the terms read back out of the record, never from hearsay

The clock
---------
Driver and dock co-sign the arrival and the departure with
handoff.cosign_batch, kinds ARRIVE and DEPART, ref = the appointment. The
times that count are the close times of those two ledgers.

    amount_due             the arithmetic. No network needed
    verify_wait            both co-signs, checked, and what is owed
    stamp_alone            the driver's own stamp, when the dock will not sign
    verify_claim           the same sum with such a stamp. A claim, not a bill

Deposits from both sides
------------------------
An escrow knows a time and a code, nothing else. If nobody acts, the money
goes back to the account that locked it. So each deposit is locked by the
side that should end up with it if nothing happens. See Deposits.

    build_deposit_batch, check_deposit_batch, submit_deposits
    verify_deposits        both locks are there, on the agreed terms
    verify_settlement      how both locks ended, and who is up or down

Capped pay
----------
    write_check            the shipper's Check, at most the cap
    verify_check           the carrier looks at it before the truck moves
    cash_check             the carrier takes the amount that is due
    verify_payment         was it the amount that was due, and the first payment?

Locked pay
----------
A Check locks nothing. Here the cap sits in an account that needs two of three
signatures: payer, carrier, arbiter (see paydelivery.open_holdback).

    Fund                   the account, the arbiter, and when it may go back
    open_fund              turn a fresh account into that fund
    lock_cap               the payer puts the cap in
    verify_fund            the carrier looks at it before the truck waits
    check_fund_payment     what a signer runs before the carrier is paid
    check_fund_refund      what a signer runs before the rest goes back
    verify_fund_settled    anyone checks later where all of it went

To propose, sign and submit a release, use paydelivery.propose_release,
sign_release and submit_release.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from xrpl.clients import JsonRpcClient
from xrpl.core.addresscodec import is_valid_classic_address
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.models.exceptions import XRPLModelException
from xrpl.models.requests import AccountInfo, LedgerEntry
from xrpl.models.transactions import (Batch, CheckCash, CheckCreate, EscrowCreate, Payment)
from xrpl.models.transactions.batch import BatchFlag
from xrpl.wallet import Wallet

from .handoff import MAX_WINDOW, TF_INNER_BATCH_TXN, verify_cosign_batch
from .net import (account_history, ask_patiently, expiry_problem, fetch_tx, fill_batch,
                  full_history, iso_time, ledger_time, outer_problem, read_batch, receipt, send,
                  send_batch, validated_ledger)
from .paydelivery import RELEASE, open_holdback, verify_holdback, verify_release
from .record import Packet, Verdict, hex32, verify_disclosure
from .stamp import build_memo, check_ref, parse_memo, stamp, verify_stamp
from .tokens import amount, balance

ARRIVE, DEPART = "arrive", "depart"     # the kinds of the two co-signs
ALONE = "-alone"                        # added to the kind when only the driver signed
DEPOSIT = "deposit"                     # the kind on every part of a deposit Batch
CHECK = "detention-cap"                 # the kind on the shipper's Check
PAID = "detention-paid"                 # the kind on the cashing of it
FUNDED = "detention-fund"               # the kind on the payment that puts the cap in a fund
TERMS_FIELD, DEPOSITS_FIELD = "detention_terms", "deposit_terms"    # their names in the packet
FUND_FIELD = "fund_terms"
MAX_BATCH_FEE = 5000                    # drops. A deposit Batch costs 60 on testnet
MAX_RELEASE_FEE = 1000                  # drops. A release from a fund costs 30 on testnet
CENT = Decimal("0.01")


# ----------------------------------------------------------------- the terms

def _check_money(name: str, value: Any) -> None:
    if (not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,2})?", value)
            or Decimal(value) <= 0):
        raise ValueError(f"{name} must be a string such as \"75.00\", more than zero")


def _check_whole(name: str, value: Any) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a whole number of seconds")


@dataclass(frozen=True)
class Terms:
    """
    The detention terms of one appointment. Times are Ripple seconds.

    shipper       owes the detention. It may be a broker
    carrier       is paid
    facility      the dock's key. It may belong to a third party, or be the
                  shipper's own account
    driver        the key on the truck. It may be the carrier's own account
    appointment   the clock never starts before this, however early the truck is
    arrive_by     a truck that arrives after this earns no detention
    free_seconds  the time that costs nothing
    hourly_rate   for every hour after that, counted by the second
    cap           the most that detention can come to
    """
    shipper: str
    carrier: str
    facility: str
    driver: str
    issuer: str
    currency: str
    appointment: int
    arrive_by: int
    free_seconds: int
    hourly_rate: str
    cap: str

    def __post_init__(self) -> None:
        for name in ("shipper", "carrier", "facility", "driver", "issuer"):
            address = getattr(self, name)
            if not isinstance(address, str) or not is_valid_classic_address(address):
                raise ValueError(f"{name} must be an XRPL address")
        # Two keys of one side could sign a wait between themselves.
        if {self.shipper, self.facility} & {self.carrier, self.driver}:
            raise ValueError("the dock's side and the truck's side must be different accounts")
        for name in ("appointment", "arrive_by", "free_seconds"):
            _check_whole(name, getattr(self, name))
        if self.arrive_by < self.appointment:
            raise ValueError("arrive_by must not be before the appointment")
        _check_money("hourly_rate", self.hourly_rate)
        _check_money("cap", self.cap)
        if not isinstance(self.currency, str):
            raise ValueError("currency must be a string such as \"USD\"")
        try:
            amount(self.issuer, self.currency, self.cap)
        except XRPLModelException as error:
            raise ValueError(f"not a token this can be paid in: {error}") from None


@dataclass(frozen=True)
class Deposits:
    """
    What each side puts at risk for keeping the appointment.

    carrier_deposit   lost by a carrier that does not show up by arrive_by
    shipper_deposit   lost by a shipper that has not loaded the truck by load_by
    load_by           Ripple seconds
    arrive_condition  of a code the dock makes and hands over at arrival
    depart_condition  of a code the driver makes and hands over once loaded

    Take each condition straight from the one who made the code. If nobody
    has the code, the lock can never open.

    There are two locks, because an escrow left alone goes back to whoever
    locked it:

      the arrive lock  locked by the shipper, opens for the carrier on the
                       dock's code, until arrive_by. Holds BOTH deposits' worth.
      the depart lock  locked by the carrier, opens for the shipper on the
                       driver's code, until load_by. Holds the shipper's deposit.

    A carrier that never shows up gets its depart lock back by default. That
    is why the arrive lock holds the shipper's deposit on top: the two cancel
    out, and the carrier is down by exactly its own deposit.
    """
    carrier_deposit: str
    shipper_deposit: str
    load_by: int
    arrive_condition: str
    depart_condition: str

    def __post_init__(self) -> None:
        _check_money("carrier_deposit", self.carrier_deposit)
        _check_money("shipper_deposit", self.shipper_deposit)
        _check_whole("load_by", self.load_by)
        for condition in (self.arrive_condition, self.depart_condition):
            if not isinstance(condition, str) or not re.fullmatch(
                    r"A0258020[0-9A-F]{64}810120", condition):
                raise ValueError("the condition is not one that net.new_secret() makes")
        if self.arrive_condition == self.depart_condition:
            raise ValueError("the two locks need two codes: opening one publishes its code")


@dataclass(frozen=True)
class Fund:
    """
    Where the cap is locked, for one appointment and no other.

    account       the fund. A fresh account, used for nothing else
    arbiter       the third signer, next to the payer and the carrier
    refund_after  Ripple seconds. If no wait was co-signed by then, all of it
                  may go back. It must leave time for the longest wait that
                  the cap pays for

    The ledger does not know this deadline. Nothing goes back by itself: it
    takes two signatures, and check_fund_refund() is what reads the deadline.
    """
    account: str
    arbiter: str
    refund_after: int

    def __post_init__(self) -> None:
        for name in ("account", "arbiter"):
            address = getattr(self, name)
            if not isinstance(address, str) or not is_valid_classic_address(address):
                raise ValueError(f"{name} must be an XRPL address")
        _check_whole("refund_after", self.refund_after)


def make_packet(terms: Terms, deposits: Optional[Deposits] = None,
                load: Optional[Dict[str, Any]] = None, fund: Optional[Fund] = None) -> Packet:
    """
    The record of an appointment: the terms, the deposit terms, the fund, and
    the load's own fields.
    """
    fields = dict(load or {}, **{TERMS_FIELD: asdict(terms)})
    if deposits is not None:
        fields[DEPOSITS_FIELD] = asdict(deposits)
    if fund is not None:
        fields[FUND_FIELD] = asdict(fund)
    return Packet(fields)


class Appointment:
    """
    One appointment, as every check here wants it: the record's root, its
    public label, and the terms, read out of the record itself.

    `disclosure` is packet.disclose([TERMS_FIELD, DEPOSITS_FIELD]). It must
    match the root, so nobody can bill a signed record on other terms. An
    outsider needs no more of the record than that. Leave the second field out
    if there are no deposits, and add FUND_FIELD if the cap is locked in a
    fund. ValueError if anything is wrong.
    """

    def __init__(self, root: Union[str, bytes], ref: str, disclosure: Dict[str, Any]) -> None:
        verdict = verify_disclosure(root, disclosure)
        if not verdict:
            raise ValueError(f"the terms are not in this record: {verdict.reason}")
        shown = verdict.details["fields"]
        if check_ref(ref) is None:
            raise ValueError("name the ref of the appointment")
        self.root, self.ref = hex32(root), ref
        try:
            self.terms = Terms(**shown[TERMS_FIELD])
            self.deposits = Deposits(**shown[DEPOSITS_FIELD]) if DEPOSITS_FIELD in shown else None
            self.fund = Fund(**shown[FUND_FIELD]) if FUND_FIELD in shown else None
        except (KeyError, TypeError) as error:
            raise ValueError(f"the record does not show whole terms: {error}") from None
        if self.deposits is not None and self.deposits.load_by <= self.terms.arrive_by:
            raise ValueError("load_by must be after arrive_by")
        if self.fund is not None:
            terms = self.terms
            named = {terms.shipper, terms.carrier, terms.facility, terms.driver, terms.issuer}
            if len({self.fund.account, self.fund.arbiter} - named) != 2:
                raise ValueError("the fund and the arbiter must be two accounts of their own")
            longest = terms.free_seconds + Decimal(terms.cap) * 3600 / Decimal(terms.hourly_rate)
            if self.fund.refund_after <= terms.arrive_by + longest:
                raise ValueError("refund_after must be later than the longest wait the cap pays "
                                 "for, by a truck that came at arrive_by")


# ------------------------------------------------------- shared by the checks

def _money(terms: Terms, value: Union[str, Decimal]) -> IssuedCurrencyAmount:
    """An amount of the agreed token, written the way the ledger writes it back."""
    return amount(terms.issuer, terms.currency, format(Decimal(value).normalize(), "f"))


def _same_money(got: Any, wanted: IssuedCurrencyAmount) -> bool:
    """True if an amount in ledger JSON is exactly this much of exactly this token."""
    return (isinstance(got, dict)
            and (got.get("issuer"), got.get("currency")) == (wanted.issuer, wanted.currency)
            and Decimal(got["value"]) == Decimal(wanted.value))


def _fetch_done(client: JsonRpcClient, tx_hash: str, types: Sequence[str]) -> Dict[str, Any]:
    """
    A validated, successful transaction of one of these types, sent by its
    own account and not by a delegate. LookupError says what is wrong otherwise.
    A delegate may close an escrow: who does it does not change where the
    money goes, and a refusal would let the loser spoil the proof.
    """
    try:
        result = fetch_tx(client, tx_hash)
    except LookupError as error:
        raise LookupError(f"transaction not found ({error})") from None
    tx, code = result["tx_json"], result.get("meta", {}).get("TransactionResult")
    if not result.get("validated"):
        raise LookupError("the transaction is not in a validated ledger")
    if tx["TransactionType"] not in types:
        raise LookupError(f"the transaction is of type {tx['TransactionType']}, "
                          f"not {' or '.join(types)}")
    if code != "tesSUCCESS":
        raise LookupError(f"the transaction failed on the ledger ({code})")
    if "Delegate" in tx and tx["TransactionType"] not in ("EscrowFinish", "EscrowCancel"):
        raise LookupError(f"sent by a delegate, {tx['Delegate']}")
    return result


def _memo_problem(tx: Dict[str, Any], appointment: Appointment, kind: str) -> Optional[str]:
    """Why a transaction is not tied to this record, purpose and appointment. None if it is."""
    try:
        memo = parse_memo(tx)
    except ValueError as error:
        return str(error)
    wanted = {"root": appointment.root, "kind": kind, "ref": appointment.ref}
    return None if memo == wanted else f"its memo is for something else: {memo}"


def _gone(result: Dict[str, Any], entry_type: str) -> List[Dict[str, Any]]:
    """The ledger entries of one type that a transaction removed, as they last stood."""
    nodes = [node.get("DeletedNode", {}) for node in result["meta"]["AffectedNodes"]]
    return [node["FinalFields"] for node in nodes if node.get("LedgerEntryType") == entry_type]


# ------------------------------------------------------------------ the clock

def amount_due(terms: Terms, arrived: int, departed: int) -> Dict[str, Any]:
    """
    What a wait comes to. Times are ledger close times, in Ripple seconds.

    The clock starts at the arrival or at the appointment, whichever is
    later. Free time comes off. The rest is billed by the second at the
    hourly rate, rounded down to the cent, up to the cap. A truck that came
    after arrive_by is owed nothing.
    """
    if departed <= arrived:
        raise ValueError("the departure must be after the arrival")
    on_time = arrived <= terms.arrive_by
    after_free = departed - max(arrived, terms.appointment) - terms.free_seconds
    billable = max(0, after_free) if on_time else 0
    full = (Decimal(terms.hourly_rate) * billable / 3600).quantize(CENT, ROUND_DOWN)
    due = min(full, Decimal(terms.cap)).quantize(CENT)
    return {"waited_seconds": departed - arrived, "on_time": on_time,
            "billable_seconds": billable,
            "billable_minutes": str((Decimal(billable) / 60).quantize(CENT)),
            "before_cap": str(full), "amount": str(due), "capped": full > due}


def stamp_alone(client: JsonRpcClient, driver: Wallet, appointment: Appointment,
                event: str) -> Dict[str, Any]:
    """
    The driver's own stamp of an arrival or a departure, for when the dock
    will not sign. Its kind says so on the ledger: "arrive-alone".

    This is weaker. It shows that the driver's key said "I am here" no later
    than this. Nobody else agreed, and a phone can say it from anywhere. What
    it cannot be is written after the fight began and dated back.
    """
    if event not in (ARRIVE, DEPART):
        raise ValueError(f"the event is {ARRIVE!r} or {DEPART!r}")
    if driver.address != appointment.terms.driver:
        raise ValueError("this wallet is not the driver in the terms")
    return stamp(client, driver, appointment.root, event + ALONE, appointment.ref)


def _event(client: JsonRpcClient, appointment: Appointment, event: str, tx_hash: str,
           alone_ok: bool) -> Verdict:
    """One arrival or departure: a co-sign by driver and dock or, if allowed, the driver's own."""
    terms = appointment.terms
    both = verify_cosign_batch(client, tx_hash, appointment.root, [terms.driver, terms.facility],
                               expected_kind=event, expected_ref=appointment.ref,
                               exact_accounts=True)
    if both or not alone_ok:
        return both
    alone = verify_stamp(client, tx_hash, appointment.root, terms.driver,
                         expected_kind=event + ALONE, expected_ref=appointment.ref)
    if alone:
        return alone
    return Verdict(False, f"not co-signed ({both.reason}), and not the driver's own stamp "
                          f"({alone.reason})")


def _dock_said_it_too(client: JsonRpcClient, entry: Dict[str, Any], facility: str) -> bool:
    """
    True if a stamp by the driver came in a Batch in which the dock said the
    same thing. Looser than _event() on purpose: whoever else signed, and
    whatever else was in the Batch, both sides did agree on that time.
    """
    parent = entry["meta"].get("ParentBatchID")
    if parent is None:
        return False
    for item in fetch_tx(client, parent)["tx_json"]["RawTransactions"]:
        inner = item["RawTransaction"]
        try:
            same = parse_memo(inner) == parse_memo(entry["tx_json"])
        except ValueError:
            continue
        if same and inner["Account"] == facility and "Delegate" not in inner:
            return True
    return False


def _earlier_problem(client: JsonRpcClient, appointment: Appointment,
                     found: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """
    Why one of these events is not the first of its kind for the appointment.
    None if both are.

    Without this, a truck that was signed out twice could bill to the second
    time. The driver's whole history is read, with proof that nothing is
    missing, so a repeat cannot be left out. For a stamp by the driver alone,
    an earlier co-sign of the same event counts too.
    """
    terms, latest = appointment.terms, max(facts["ledger_index"] for facts in found.values())
    try:
        history = full_history(client, terms.driver, latest)
        for entry in history:
            try:
                memo = parse_memo(entry["tx_json"])
            except ValueError:
                continue
            if "Delegate" in entry["tx_json"] or entry["meta"]["TransactionResult"] != "tesSUCCESS":
                continue
            for facts in found.values():
                if entry["ledger_index"] >= facts["ledger_index"]:
                    continue
                agreed = dict(facts["memo"], kind=facts["memo"]["kind"].replace(ALONE, ""))
                if (memo == facts["memo"] != agreed
                        or memo == agreed and _dock_said_it_too(client, entry, terms.facility)):
                    return (f"there is an earlier {memo['kind']} for this appointment, in ledger "
                            f"{entry['ledger_index']}. The first one counts")
    except LookupError as error:
        return f"the driver's history cannot be shown to be whole: {error}"
    return None


def _wait(client: JsonRpcClient, appointment: Appointment, arrive_hash: str, depart_hash: str,
          alone_ok: bool) -> Verdict:
    """The shared body of verify_wait and verify_claim."""
    found: Dict[str, Dict[str, Any]] = {}
    for event, tx_hash in ((ARRIVE, arrive_hash), (DEPART, depart_hash)):
        verdict = _event(client, appointment, event, tx_hash, alone_ok)
        if not verdict:
            return Verdict(False, f"{event}: {verdict.reason}")
        found[event] = verdict.details
    arrived, departed = found[ARRIVE]["close_time"], found[DEPART]["close_time"]
    if departed <= arrived:
        return Verdict(False, f"the departure, at {iso_time(departed)}, is not after the arrival, "
                              f"at {iso_time(arrived)}")
    problem = _earlier_problem(client, appointment, found)
    if problem is not None:
        return Verdict(False, problem)
    bill = amount_due(appointment.terms, arrived, departed)
    alone = [event for event in found if found[event]["memo"]["kind"].endswith(ALONE)]
    facts = dict(bill, arrived=arrived, departed=departed, arrive=found[ARRIVE]["hash"],
                 depart=found[DEPART]["hash"], signed_by_the_driver_alone=alone)
    money = f"{bill['amount']} {appointment.terms.currency}"
    waited = f"{bill['waited_seconds']} seconds at the dock, {bill['billable_seconds']} billable"
    if alone:
        return Verdict(True, f"ONE-SIDED CLAIM, the dock did not sign the {' or the '.join(alone)}"
                             f": {waited}, would be {money}", facts)
    return Verdict(True, f"co-signed: {waited}, {money} due"
                         f"{' (the cap)' if bill['capped'] else ''}", facts)


def verify_wait(client: JsonRpcClient, appointment: Appointment, arrive_hash: str,
                depart_hash: str) -> Verdict:
    """
    How long the truck waited and what is owed, from the ledger's own clock.

    It passes only if both events are co-signs by exactly this driver and
    this dock, of this record, with the right kind and this appointment's
    ref, the departure is after the arrival, and each is the first of its
    kind. details["amount"] is what is due. See amount_due() for the rest.

    Only the driver and the dock signed this. It does NOT show that the
    shipper agreed to the terms, so take the root from something the shipper
    signed: its Check, the deposit Batch, or a co-sign of the record.

    A driver whose account ever used Tickets fails it: the ledger cannot
    then show that the history is whole.
    """
    return _wait(client, appointment, arrive_hash, depart_hash, alone_ok=False)


def verify_claim(client: JsonRpcClient, appointment: Appointment, arrive_hash: str,
                 depart_hash: str) -> Verdict:
    """
    The same sum when the dock did not sign the arrival, the departure, or
    either. A pass means the driver said so at these times. It does NOT mean
    the dock agrees, or that the truck was there. No other function here takes
    such a claim, and verify_payment refuses it.

    details["signed_by_the_driver_alone"] names the events the dock did not
    sign. A stamp that comes after a co-sign of the same event is refused. A
    co-sign that came later than the stamp is not looked for.
    """
    return _wait(client, appointment, arrive_hash, depart_hash, alone_ok=True)


# ------------------------------------------------------------------- deposits

def _need_deposits(appointment: Appointment) -> Deposits:
    if appointment.deposits is None:
        raise ValueError("this appointment shows no deposit terms")
    return appointment.deposits


def _deposit_inner(appointment: Appointment) -> List[Any]:
    """
    The three parts of a deposit Batch. The carrier pays its deposit over to
    the shipper. The shipper locks both deposits for the carrier (the arrive
    lock). The carrier locks the shipper's deposit for the shipper (the depart
    lock). The shipper is then down by its own deposit. The carrier is down by
    both, until the arrive lock opens or its own lock comes back.
    """
    terms, deposits = appointment.terms, _need_deposits(appointment)
    both = Decimal(deposits.carrier_deposit) + Decimal(deposits.shipper_deposit)
    memos = [build_memo(appointment.root, DEPOSIT, appointment.ref)]
    return [
        Payment(account=terms.carrier, destination=terms.shipper,
                amount=_money(terms, deposits.carrier_deposit), memos=memos),
        EscrowCreate(account=terms.shipper, destination=terms.carrier, amount=_money(terms, both),
                     condition=deposits.arrive_condition, cancel_after=terms.arrive_by,
                     memos=memos),
        EscrowCreate(account=terms.carrier, destination=terms.shipper,
                     amount=_money(terms, deposits.shipper_deposit),
                     condition=deposits.depart_condition, cancel_after=deposits.load_by,
                     memos=memos)]


def _inner_problem(inner: Sequence[Dict[str, Any]], appointment: Appointment) -> Optional[str]:
    """
    Why the inner transactions are not exactly the agreed deposits. None if
    they are. They are compared field by field with a fresh build. Only the
    sequence numbers and the end, if there is one, are free.
    """
    wanted = _deposit_inner(appointment)
    if len(inner) != len(wanted):
        return f"the Batch holds {len(inner)} transactions, not {len(wanted)}"
    for number, (got, model) in enumerate(zip(inner, wanted), 1):
        want = dict(model.to_xrpl(), Fee="0", SigningPubKey="", Flags=TF_INNER_BATCH_TXN,
                    Sequence=got.get("Sequence"))
        if "LastLedgerSequence" in got:
            want["LastLedgerSequence"] = got["LastLedgerSequence"]
        if got != want or not all(isinstance(want[name], int) for name in
                                  ("Sequence", "LastLedgerSequence") if name in want):
            return f"inner transaction {number} is not the agreed {want['TransactionType']}"
    return None


def build_deposit_batch(client: JsonRpcClient, appointment: Appointment, *,
                        window: int = 20) -> Batch:
    """
    Both deposits in one all-or-nothing Batch, so neither side goes first. The
    shipper submits it and pays the fee. The carrier runs
    check_deposit_batch() and approves it with net.sign_batch_v1_1.

    It names both sides' next sequence numbers and expires after `window`
    ledgers, about a minute. So does the carrier's approval.
    """
    batch = Batch(account=appointment.terms.shipper, flags=BatchFlag.TF_ALL_OR_NOTHING,
                  raw_transactions=_deposit_inner(appointment))
    return fill_batch(client, batch, approvals=1, window=window)


def check_deposit_batch(client: JsonRpcClient, batch: Batch, appointment: Appointment, *,
                        max_window: int = MAX_WINDOW) -> Verdict:
    """
    What the carrier runs before approving a deposit Batch, and the shipper
    before signing it. It passes only if the Batch is all or nothing, comes
    from the shipper, holds exactly the agreed payment and the two agreed
    locks, carries nothing on the outside, and runs out soon.

    It cannot tell whether the dock and the driver really hold the two codes.
    """
    if (batch.account != appointment.terms.shipper
            or batch._flags_to_int() != int(BatchFlag.TF_ALL_OR_NOTHING)):
        return Verdict(False, "it is not an all-or-nothing Batch from the shipper's account")
    problem = (outer_problem(batch.to_xrpl())
               or _inner_problem([tx.to_xrpl() for tx in batch.raw_transactions], appointment)
               or expiry_problem(client, batch, max_window))
    if problem is None and int(batch.fee or 0) > MAX_BATCH_FEE:
        problem = f"the fee is {batch.fee} drops, which is far too much"
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, "the agreed deposits, nothing else",
                   {"last_ledger": min(tx.last_ledger_sequence for tx in batch.raw_transactions)})


def submit_deposits(client: JsonRpcClient, batch: Batch, shipper: Wallet,
                    appointment: Appointment) -> Dict[str, Any]:
    """
    The shipper checks the Batch once more, signs it, submits it, and confirms
    that all three parts were applied. ValueError, and no signature, if it
    does not pass check_deposit_batch(). net.BatchNotApplied if it did nothing,
    for example because one side does not have the money.
    """
    verdict = check_deposit_batch(client, batch, appointment)
    if not verdict:
        raise ValueError(f"not signing this Batch: {verdict.reason}")
    return send_batch(client, batch, shipper)


def verify_deposits(client: JsonRpcClient, tx_hash: str, appointment: Appointment) -> Verdict:
    """
    Check that both deposits were locked for this appointment, on exactly the
    agreed terms, in one Batch. It does not say whether they still are.

    details["locks"] has the owner, the sequence number and the transaction
    hash of the ARRIVE and the DEPART lock, for tokens.finish_token_escrow and
    tokens.cancel_token_escrow.
    """
    _need_deposits(appointment)
    try:
        outer, inner = read_batch(client, tx_hash, with_outer=True)
    except (LookupError, ValueError) as error:
        return Verdict(False, str(error))
    tx = outer["tx_json"]
    problem = _inner_problem([entry["RawTransaction"] for entry in tx["RawTransactions"]],
                             appointment)
    if problem is None and tx["Account"] != appointment.terms.shipper:
        problem = f"the Batch is from {tx['Account']}, not from the shipper"
    if problem is not None:
        return Verdict(False, problem)
    locks = {event: {"owner": made["tx_json"]["Account"], "sequence": made["tx_json"]["Sequence"],
                     "hash": made["hash"]}
             for event, made in zip((ARRIVE, DEPART), inner[1:])}
    facts = dict(receipt(outer), locks=locks)
    return Verdict(True, f"both deposits locked at {facts['close_time_iso']}", facts)


# How the arrive lock and the depart lock can end, and what that means.
OUTCOMES = {
    ("EscrowFinish", "EscrowFinish"): "both deposits went back",
    ("EscrowCancel", "EscrowCancel"): "the carrier lost its deposit",
    ("EscrowFinish", "EscrowCancel"): "the shipper lost its deposit",
    ("EscrowCancel", "EscrowFinish"): "the carrier lost both: the driver's code was given away "
                                      "after a no-show",
}


def _end_problem(result: Dict[str, Any], lock: Dict[str, Any]) -> Optional[str]:
    """Why a transaction did not close this lock. None if it did."""
    tx = result["tx_json"]
    closed = [entry.get("PreviousTxnID") for entry in _gone(result, "Escrow")]
    if (tx["Owner"], tx["OfferSequence"]) != (lock["owner"], lock["sequence"]) or closed != [
            lock["hash"]]:
        return "it closed another escrow"
    return None


def verify_settlement(client: JsonRpcClient, deposit_hash: str, appointment: Appointment,
                      arrive_end: str, depart_end: str) -> Verdict:
    """
    How both locks ended, and who is up or down. `arrive_end` and `depart_end`
    are the hashes of the EscrowFinish or EscrowCancel that closed each lock.

    details: "outcome", and "carrier_net" and "shipper_net", what each has
    gained or lost over the whole deposit arrangement.

    It says where the money went. It does NOT say who was at fault. To the
    ledger, a truck that never came and a dock that would not hand over the
    code are the same thing.
    """
    locked = verify_deposits(client, deposit_hash, appointment)
    if not locked:
        return locked
    ends: List[str] = []
    for event, tx_hash in ((ARRIVE, arrive_end), (DEPART, depart_end)):
        try:
            result = _fetch_done(client, tx_hash, ("EscrowFinish", "EscrowCancel"))
        except LookupError as error:
            return Verdict(False, f"the {event} lock: {error}")
        problem = _end_problem(result, locked.details["locks"][event])
        if problem is not None:
            return Verdict(False, f"the {event} lock: {problem}")
        ends.append(result["tx_json"]["TransactionType"])
    deposits = _need_deposits(appointment)
    mine, theirs = Decimal(deposits.carrier_deposit), Decimal(deposits.shipper_deposit)
    net = -(mine + theirs)                      # what the carrier paid over and locked
    if ends[0] == "EscrowFinish":               # the arrive lock went to the carrier
        net += mine + theirs
    if ends[1] == "EscrowCancel":               # the depart lock came back to it
        net += theirs
    outcome = OUTCOMES[(ends[0], ends[1])]
    return Verdict(True, f"{outcome}. Carrier {net:+}, shipper {-net:+} "
                         f"{appointment.terms.currency}",
                   {"outcome": outcome, "carrier_net": str(net), "shipper_net": str(-net)})


# ----------------------------------------------------------------- capped pay

def write_check(client: JsonRpcClient, shipper: Wallet, appointment: Appointment,
                expires: int) -> Dict[str, Any]:
    """
    The shipper writes the carrier a Check for at most the cap. `expires` is
    in Ripple seconds: leave the carrier time to cash it after the last hour
    the truck could be held. Write one for each appointment, not two.
    """
    terms = appointment.terms
    if shipper.address != terms.shipper:
        raise ValueError("this wallet is not the shipper in the terms")
    return send(client, CheckCreate(
        account=terms.shipper, destination=terms.carrier, send_max=_money(terms, terms.cap),
        expiration=expires, invoice_id=appointment.root.upper(),
        memos=[build_memo(appointment.root, CHECK, appointment.ref)]), shipper)


def _written(client: JsonRpcClient, tx_hash: str,
             appointment: Appointment) -> Tuple[Dict[str, Any], str]:
    """The transaction that wrote this appointment's Check, and the Check's ID, or LookupError."""
    terms = appointment.terms
    result = _fetch_done(client, tx_hash, ("CheckCreate",))
    tx = result["tx_json"]
    if (tx["Account"], tx["Destination"]) != (terms.shipper, terms.carrier):
        raise LookupError(f"it is a Check from {tx['Account']} to {tx['Destination']}")
    if not _same_money(tx["SendMax"], _money(terms, terms.cap)):
        raise LookupError(f"it is for at most {tx['SendMax']}, not for the agreed cap")
    if tx.get("InvoiceID") != appointment.root.upper():
        raise LookupError("its InvoiceID is not this record")
    problem = _memo_problem(tx, appointment, CHECK)
    if problem is not None:
        raise LookupError(problem)
    made = [node["CreatedNode"]["LedgerIndex"] for node in result["meta"]["AffectedNodes"]
            if node.get("CreatedNode", {}).get("LedgerEntryType") == "Check"]
    return result, made[0]


def verify_check(client: JsonRpcClient, tx_hash: str, appointment: Appointment,
                 open_until: int) -> Verdict:
    """
    What the carrier runs before the truck moves. It passes only if the
    shipper wrote this Check to this carrier, for this appointment and exactly
    the agreed cap, it has not been cashed or cancelled, and it does not
    expire before `open_until`.

    A Check is a promise, not a lock. The shipper can cancel it at any moment,
    or have no money when it is cashed. details["shipper_holds"] is what it
    has right now. details["check_id"] is needed to cash it.
    """
    terms = appointment.terms
    try:
        result, check_id = _written(client, tx_hash, appointment)
        found = ask_patiently(client, LedgerEntry(check=check_id, ledger_index="validated"),
                              "entryNotFound")
        now = ledger_time(client)
        held = balance(client, terms.shipper, terms.issuer, terms.currency)
    except LookupError as error:
        gone = str(error) == "entryNotFound"
        return Verdict(False, "the Check is gone: cashed or cancelled" if gone else str(error))
    ends = result["tx_json"].get("Expiration")
    if not found.get("validated"):
        return Verdict(False, "the answer is not from a validated ledger")
    if ends is not None and (ends <= now or ends < open_until):
        return Verdict(False, f"the Check runs out at {iso_time(ends)}, which is too early")
    return Verdict(True, f"a Check for at most {terms.cap} {terms.currency}. A promise, not a "
                         f"lock: the shipper holds {held} now and can cancel it",
                   dict(receipt(result), check_id=check_id, shipper_holds=str(held)))


def cash_check(client: JsonRpcClient, carrier: Wallet, appointment: Appointment, check_id: str,
               value: str) -> Dict[str, Any]:
    """
    The carrier cashes the Check for exactly `value`: details["amount"] from
    verify_wait(). A Check can be cashed once. Whatever is left of the cap
    is gone with it.
    """
    terms = appointment.terms
    if carrier.address != terms.carrier:
        raise ValueError("this wallet is not the carrier in the terms")
    _check_money("the amount", value)
    if Decimal(value) > Decimal(terms.cap):
        raise ValueError(f"{value} is above the cap of {terms.cap}")
    return send(client, CheckCash(
        account=terms.carrier, check_id=check_id, amount=_money(terms, value),
        memos=[build_memo(appointment.root, PAID, appointment.ref)]), carrier)


def _paid_before(client: JsonRpcClient, cash: Dict[str, Any],
                 appointment: Appointment) -> Optional[str]:
    """
    Why this is not the only payment for the appointment. None if it is. The
    shipper may have written two Checks. Only the carrier can cash them, so
    the carrier's whole history shows both.
    """
    terms = appointment.terms
    try:
        history = full_history(client, terms.carrier, cash["ledger_index"])
    except LookupError as error:
        return f"the carrier's history cannot be shown to be whole: {error}"
    for entry in history:
        if entry["tx_json"]["TransactionType"] != "CheckCash" or entry["hash"] == cash["hash"]:
            continue
        for check in _gone(entry, "Check"):
            if (check["Account"], check.get("InvoiceID")) == (terms.shipper,
                                                              appointment.root.upper()):
                return f"another Check for this appointment was already cashed: {entry['hash']}"
    return None


def verify_payment(client: JsonRpcClient, cash_hash: str, check_hash: str,
                   appointment: Appointment, arrive_hash: str, depart_hash: str) -> Verdict:
    """
    Check that the carrier took what it was due and no more. The ledger
    enforces the cap and nothing else: below it, the carrier can cash any
    amount, at any time. This is what catches that, afterwards.

    It passes only if the wait passes verify_wait(), the Check was written for
    this appointment, the carrier cashed that Check, not before the departure,
    for exactly the amount due, and no other Check for the appointment was
    cashed before. It does not look for one that was cashed later.
    """
    wait = verify_wait(client, appointment, arrive_hash, depart_hash)
    if not wait:
        return Verdict(False, f"there is no agreed wait to pay for: {wait.reason}")
    terms, due = appointment.terms, wait.details["amount"]
    try:
        _, check_id = _written(client, check_hash, appointment)
        cash = _fetch_done(client, cash_hash, ("CheckCash",))
    except LookupError as error:
        return Verdict(False, str(error))
    tx, facts = cash["tx_json"], receipt(cash)
    got = cash["meta"].get("delivered_amount")
    if (tx["Account"], tx["CheckID"]) != (terms.carrier, check_id):
        return Verdict(False, "it cashed another Check")
    if not _same_money(got, _money(terms, due)):
        taken = got.get("value") if isinstance(got, dict) else got
        return Verdict(False, f"{taken} was taken, and {due} {terms.currency} was due")
    if facts["close_time"] < wait.details["departed"]:
        return Verdict(False, "it was cashed before the truck left")
    problem = _memo_problem(tx, appointment, PAID) or _paid_before(client, cash, appointment)
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, f"{due} {terms.currency} paid at {facts['close_time_iso']}, exactly "
                         "what was due", dict(facts, amount=due))


# ---------------------------------------------------------------- locked pay

@dataclass(frozen=True)
class _FundView:
    """
    What the ledger shows about a fund, all as of one ledger.

    out     everything it ever sent that could have moved the token, oldest first
    paid_in payments of the agreed token that the shipper made to it
    lodged  True if one of those put in the whole cap for this appointment
    others  who paid in for another appointment, of the three signers
    """
    ledger: int
    now: int
    held: Decimal
    sequence: int
    out: List[Dict[str, Any]]
    paid_in: List[Dict[str, Any]]
    lodged: bool
    others: List[str]


def _need_fund(appointment: Appointment) -> Fund:
    if appointment.fund is None:
        raise ValueError("this appointment shows no fund")
    return appointment.fund


def _fund_parties(appointment: Appointment) -> List[str]:
    """The three signers of the fund."""
    return [appointment.terms.shipper, appointment.terms.carrier, _need_fund(appointment).arbiter]


def _delivered(result: Dict[str, Any], terms: Terms) -> Decimal:
    """How much of the agreed token a transaction delivered. Zero if it was anything else."""
    got = result["meta"].get("delivered_amount")
    if isinstance(got, dict) and (got.get("issuer"), got.get("currency")) == (terms.issuer,
                                                                              terms.currency):
        return Decimal(got["value"])
    return Decimal(0)


def _view_fund(client: JsonRpcClient, appointment: Appointment) -> _FundView:
    """
    Read a fund's balance and its whole history. LookupError if the server
    cannot show all of it.

    What it sent is proven whole by its sequence numbers. What came in is read
    from its first own transaction on, from a server that holds every ledger
    since. No token can have come in before that: it had no trust line.
    """
    terms, account = appointment.terms, _need_fund(appointment).account
    ledger, now = validated_ledger(client)
    state = ask_patiently(client, AccountInfo(account=account, ledger_index=ledger), "lgrNotFound")
    if not state.get("validated"):
        raise LookupError("the answer is not from a validated ledger")
    held = balance(client, account, terms.issuer, terms.currency, ledger)
    sent = full_history(client, account, ledger)
    if not sent:
        raise LookupError("the account was never set up as a fund")
    out = []
    for entry in sent:
        tx = entry["tx_json"]
        if (entry["meta"]["TransactionResult"] != "tesSUCCESS"
                or tx["TransactionType"] in ("TrustSet", "SignerListSet", "AccountSet")):
            continue                    # set-up. verify_holdback() looks at what it left behind
        if (tx["TransactionType"] == "Payment" and "SendMax" not in tx
                and isinstance(entry["meta"].get("delivered_amount"), str)):
            continue                    # plain XRP, not the token
        out.append(entry)
    ours = {"root": appointment.root, "kind": FUNDED, "ref": appointment.ref}
    paid_in, others, lodged = [], [], False
    for entry in account_history(client, account, sent[0]["ledger_index"], ledger):
        tx = entry["tx_json"]
        if (tx["TransactionType"] != "Payment" or tx["Destination"] != account
                or entry["meta"]["TransactionResult"] != "tesSUCCESS"
                or tx["Account"] not in _fund_parties(appointment)):
            continue
        value = _delivered(entry, terms)
        if tx["Account"] == terms.shipper and value:
            paid_in.append(entry)
        try:
            memo = parse_memo(tx)
        except ValueError:
            continue
        if (memo["root"], memo.get("ref")) != (appointment.root, appointment.ref):
            others.append(tx["Account"])
        elif (memo == ours and tx["Account"] == terms.shipper and "Delegate" not in tx
              and value >= Decimal(terms.cap)):
            lodged = True
    return _FundView(ledger, now, held, state["account_data"]["Sequence"], out, paid_in, lodged,
                     others)


def _unready_problem(client: JsonRpcClient, appointment: Appointment,
                     view: _FundView) -> Optional[str]:
    """Why an account is not a sound, unused fund for this appointment. None if it is."""
    fund = _need_fund(appointment)
    sound = verify_holdback(client, fund.account, _fund_parties(appointment),
                            _money(appointment.terms, max(view.held, Decimal(0))), view.ledger)
    if not sound:
        return sound.reason
    if view.out:
        return f"the fund was used before: it sent {view.out[0]['hash']}"
    if view.others:
        return (f"the fund is shared: {view.others[0]} paid in for another appointment. "
                "Use one fund for each")
    if view.now >= fund.refund_after:
        return f"its money may go back since {iso_time(fund.refund_after)}"
    return None


def open_fund(client: JsonRpcClient, account: Wallet,
              appointment: Appointment) -> List[Dict[str, Any]]:
    """
    Turn the fresh account named in the record into the fund: a trust line, a
    list of the three signers, and its own key switched off. Three results.
    Until the last one, whoever made the account controls it.
    """
    if account.address != _need_fund(appointment).account:
        raise ValueError("this wallet is not the fund in the record")
    terms = appointment.terms
    return open_holdback(client, account, terms.issuer, terms.currency,
                         _fund_parties(appointment))


def lock_cap(client: JsonRpcClient, shipper: Wallet, appointment: Appointment) -> Dict[str, Any]:
    """
    The payer puts the whole cap in the fund. From then on it takes two of the
    three to move it. The memo ties the money to this appointment, and is the
    payer's own signature on its terms.

    ValueError, and nothing is sent, unless the fund is sound, unused and not
    paid into yet.
    """
    terms = appointment.terms
    if shipper.address != terms.shipper:
        raise ValueError("this wallet is not the shipper in the terms")
    view = _view_fund(client, appointment)
    problem = _unready_problem(client, appointment, view)
    if problem is None and view.paid_in:
        problem = f"you paid into it before, in {view.paid_in[0]['hash']}"
    if problem is not None:
        raise ValueError(f"not paying into this account: {problem}")
    return send(client, Payment(
        account=terms.shipper, destination=_need_fund(appointment).account,
        amount=_money(terms, terms.cap),
        memos=[build_memo(appointment.root, FUNDED, appointment.ref)]), shipper)


def verify_fund(client: JsonRpcClient, appointment: Appointment) -> Verdict:
    """
    What the carrier runs before the truck waits. It passes only if

      any two of exactly these three can move the money, and no other key can;
      the fund holds at least the cap, in the agreed token, right now;
      the shipper put the cap in for this appointment, in one payment;
      nothing has left it, none of the three paid in for another appointment,
      and its money may not go back yet.

    After that the shipper alone cannot take the money away. The shipper and
    the arbiter together can. A payment in with no memo says nothing about
    what it is for, so this cannot find every use of a shared fund.
    """
    terms = appointment.terms
    try:
        view = _view_fund(client, appointment)
    except LookupError as error:
        return Verdict(False, f"the fund's history cannot be shown to be whole: {error}")
    problem = _unready_problem(client, appointment, view)
    if problem is None and view.held < Decimal(terms.cap):
        problem = f"it holds {view.held} {terms.currency}, and the cap is {terms.cap}"
    if problem is None and not view.lodged:
        problem = "the shipper has not put the cap in for this appointment"
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, f"{view.held} {terms.currency} locked, for a cap of {terms.cap}. It takes "
                         "two of the three to move it", {"holds": str(view.held),
                                                         "ledger_index": view.ledger})


def _release_problem(payment: Payment, appointment: Appointment, view: _FundView, to: str,
                     value: Decimal) -> Optional[str]:
    """
    Why a proposed release is not exactly this payment, next in line and soon
    to expire. None if it is. Every field is compared with a fresh build, so
    nothing can ride along.

    The sequence number is what stops a double payment. It must be the fund's
    next one. So of all the releases an honest signer signs before one of them
    lands, only one can land.
    """
    terms, account = appointment.terms, _need_fund(appointment).account
    want = Payment(account=account, destination=to, amount=_money(terms, value),
                   memos=[build_memo(appointment.root, RELEASE, appointment.ref)]).to_xrpl()
    got = payment.to_xrpl()
    if got.get("Destination") != to:
        return (f"it pays {got.get('Destination')}, not {to}. Money leaves the fund for the "
                "carrier first, then for the shipper, and for nobody else")
    if not _same_money(got["Amount"], _money(terms, value)):
        asked = got["Amount"].get("value") if isinstance(got["Amount"], dict) else "XRP"
        return f"it pays {asked}, and {value} {terms.currency} is right"
    plain = {"SigningPubKey": "", "Flags": 0}
    free = {"Amount", "Fee", "Sequence", "LastLedgerSequence", "Signers"}
    odd = sorted(name for name in {*got, *want} - free
                 if got.get(name, plain.get(name)) != want.get(name, plain.get(name)))
    if odd:
        return f"it is not the agreed payment. Look at: {', '.join(odd)}"
    if got.get("Sequence") != view.sequence:
        return f"its number is {got.get('Sequence')}, and the fund's next one is {view.sequence}"
    last = got.get("LastLedgerSequence")
    if not isinstance(last, int) or not view.ledger < last <= view.ledger + MAX_WINDOW:
        return "it has expired, or it could be used much later"
    if int(got.get("Fee", 0)) > MAX_RELEASE_FEE:
        return f"the fee is {got['Fee']} drops, which is far too much"
    return None


def check_fund_payment(client: JsonRpcClient, payment: Payment, appointment: Appointment,
                       arrive_hash: str, depart_hash: str) -> Verdict:
    """
    What the payer or the arbiter runs before signing the carrier's payment
    out of the fund, and the carrier too. It passes only if

      the arrival and the departure pass verify_wait(), and something is due;
      the shipper put the cap in for this appointment, and nothing left yet;
      the payment goes to the carrier, for exactly what is due, with this
      appointment's memo, and has no other field that matters;
      it carries the fund's next sequence number and runs out soon.

    The ledger checks none of this. It counts signatures. Two signers who skip
    this check can pay out any amount, to anyone.
    """
    _need_fund(appointment)
    wait = verify_wait(client, appointment, arrive_hash, depart_hash)
    if not wait:
        return Verdict(False, f"there is no agreed wait to pay for: {wait.reason}")
    terms, due = appointment.terms, Decimal(wait.details["amount"])
    if not due:
        return Verdict(False, "nothing is due for this wait. All of it goes back to the shipper")
    try:
        view = _view_fund(client, appointment)
    except LookupError as error:
        return Verdict(False, f"the fund's history cannot be shown to be whole: {error}")
    problem = None
    if view.out:
        problem = f"money has left the fund before, in {view.out[0]['hash']}"
    elif not view.lodged:
        problem = "the shipper has not put the cap in for this appointment"
    elif view.held < due:
        problem = f"the fund holds {view.held} {terms.currency}, and {due} is due"
    problem = problem or _release_problem(payment, appointment, view, terms.carrier, due)
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, f"{due} {terms.currency} to the carrier, exactly what is due, and "
                         "nothing else", {"amount": str(due),
                                          "last_ledger": payment.last_ledger_sequence})


def _signed_wait(client: JsonRpcClient, appointment: Appointment,
                 last: int) -> Tuple[Optional[Verdict], List[str]]:
    """
    Look in the driver's whole history, up to ledger `last`, for a co-signed
    arrival and departure. Returns verify_wait() of the first of each, or None
    if one is missing. Then the kinds of all that the driver did sign for this
    appointment. LookupError if the history cannot be shown to be whole.
    """
    batches: Dict[str, str] = {}
    signed: List[str] = []
    for entry in full_history(client, appointment.terms.driver, last):
        tx = entry["tx_json"]
        try:
            memo = parse_memo(tx)
        except ValueError:
            continue
        kind = memo["kind"]
        if (memo != {"root": appointment.root, "kind": kind, "ref": appointment.ref}
                or "Delegate" in tx or entry["meta"]["TransactionResult"] != "tesSUCCESS"):
            continue
        if kind in (ARRIVE, DEPART) and _dock_said_it_too(client, entry,
                                                          appointment.terms.facility):
            batches.setdefault(kind, entry["meta"]["ParentBatchID"])
            signed.append(kind)
        elif kind in (ARRIVE + ALONE, DEPART + ALONE):
            signed.append(kind)
    if len(batches) < 2:
        return None, signed
    return verify_wait(client, appointment, batches[ARRIVE], batches[DEPART]), signed


def _refund_problem(client: JsonRpcClient, appointment: Appointment, last: int, now: int,
                    paid: Decimal) -> Tuple[Optional[str], str, List[str]]:
    """
    Why the rest may not go back at time `now`, when the carrier had been paid
    `paid`. None if it may. Then why it may, in words, and what the driver
    signed for this appointment.
    """
    fund, currency = _need_fund(appointment), appointment.terms.currency
    wait, signed = _signed_wait(client, appointment, last)
    if wait is None:
        if now <= fund.refund_after:
            return ("no wait is co-signed, and without one nothing goes back before "
                    f"{iso_time(fund.refund_after)}"), "", signed
        note = "no wait was co-signed by the deadline"
        if paid:
            note += f", and the carrier was paid {paid} without one"
        if signed:
            note += (f". BUT THE DRIVER SIGNED: {', '.join(signed)}. Hear the carrier before "
                     "you sign")
        return None, note, signed
    if not wait:
        return ("the arrival and the departure are co-signed, but they do not add up: "
                f"{wait.reason}. People have to settle this one"), "", signed
    due = Decimal(wait.details["amount"])
    if paid != due:
        return f"{due} {currency} is due to the carrier, and it was paid {paid}", "", signed
    return None, (f"the carrier was paid the {due} it was due" if due
                  else "nothing was due"), signed


def check_fund_refund(client: JsonRpcClient, payment: Payment,
                      appointment: Appointment) -> Verdict:
    """
    What the arbiter or the carrier runs before signing the refund. It passes
    only if the payment goes to the shipper, for all that the fund holds, with
    this appointment's memo and nothing else, and one of these is true:

      a wait is co-signed, and the carrier has been paid exactly what was due;
      a wait is co-signed, and nothing was due;
      no wait is co-signed, and refund_after has passed.

    It looks for the co-signs itself, in the driver's history, so whoever asks
    for the refund cannot keep quiet about them. If the driver signed something
    but there is no co-signed wait, it can still pass after the deadline. The
    reason then says so in capitals, and details["driver_signed"] names it:
    a dock that would not sign looks like that. An arbiter should ask first.
    """
    terms = appointment.terms
    _need_fund(appointment)
    try:
        view = _view_fund(client, appointment)
        if [entry for entry in view.out if entry["tx_json"].get("Destination") != terms.carrier]:
            return Verdict(False, "money has left the fund before, and not for the carrier")
        if len(view.out) > 1:
            return Verdict(False, "the carrier was paid more than once")
        if terms.shipper in view.others:
            return Verdict(False, "the fund is shared: some of it is for another appointment")
        if not view.lodged:
            return Verdict(False, "the shipper has not put the cap in for this appointment")
        paid = sum((_delivered(entry, terms) for entry in view.out), Decimal(0))
        problem, why, signed = _refund_problem(client, appointment, view.ledger, view.now, paid)
        if problem is None and view.held <= 0:
            problem = "nothing is left in the fund"
        problem = problem or _release_problem(payment, appointment, view, terms.shipper,
                                              view.held)
    except LookupError as error:
        return Verdict(False, f"a history cannot be shown to be whole: {error}")
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, f"{view.held} {terms.currency} back to the shipper, all that is left: "
                         f"{why}", {"amount": str(view.held), "driver_signed": signed,
                                    "last_ledger": payment.last_ledger_sequence})


def _releases_problem(client: JsonRpcClient, appointment: Appointment,
                      view: _FundView) -> Optional[str]:
    """
    Why what left the fund is not a clean set of releases for this appointment,
    each to the carrier or the shipper and signed by two of the three.
    """
    terms, parties = appointment.terms, _fund_parties(appointment)
    for entry in view.out:
        tx = entry["tx_json"]
        if tx.get("Destination") not in (terms.carrier, terms.shipper):
            return (f"{entry['hash']} ({tx['TransactionType']}) did not go to the carrier or back "
                    "to the shipper")
        signers = [each["Signer"]["Account"] for each in tx.get("Signers", [])]
        if len(signers) < 2 or not set(signers) <= set(parties):
            return f"{entry['hash']} is not signed by two of the three"
        good = verify_release(client, entry["hash"], tx["Account"], tx["Destination"],
                              _money(terms, _delivered(entry, terms)), signers, appointment.root,
                              appointment.ref)
        if not good:
            return f"{entry['hash']}: {good.reason}"
    return None


def verify_fund_settled(client: JsonRpcClient, appointment: Appointment) -> Verdict:
    """
    Check later where the cap went. Anyone can run it, with no hashes: the
    fund's own history and the driver's have all of it. It passes only if

      the shipper put the cap in for this appointment;
      all that left the fund went to the carrier or back to the shipper, for
      this appointment, each time signed by two of the three;
      the carrier was paid once, not before the departure, exactly what the
      co-signed times come to, or not at all if nothing was due;
      the shipper got all the rest of what it paid in, and if no wait was
      co-signed, not before refund_after.

    A payment that the arbiter allowed on the driver's word alone is refused:
    the signed times do not add up to it. That is a fact, not a verdict on the
    arbiter. The history is read up to the last release, so what the driver
    signs afterwards changes nothing.
    """
    terms = appointment.terms
    _need_fund(appointment)
    try:
        view = _view_fund(client, appointment)
        if not view.lodged:
            return Verdict(False, "the shipper has not put the cap in for this appointment")
        if not view.out:
            return Verdict(False, f"nothing has left the fund. It holds {view.held} "
                                  f"{terms.currency}")
        problem = _releases_problem(client, appointment, view)
        if problem is not None:
            return Verdict(False, problem)
        to_carrier = [each for each in view.out if each["tx_json"]["Destination"] == terms.carrier]
        back = [each for each in view.out if each["tx_json"]["Destination"] == terms.shipper]
        if len(to_carrier) > 1:
            return Verdict(False, "the carrier was paid more than once: "
                                  + " and ".join(each["hash"] for each in to_carrier))
        last = view.out[-1]["ledger_index"]
        wait, _ = _signed_wait(client, appointment, last)
    except LookupError as error:
        return Verdict(False, f"a history cannot be shown to be whole: {error}")
    paid = sum((_delivered(each, terms) for each in to_carrier), Decimal(0))
    returned = sum((_delivered(each, terms) for each in back), Decimal(0))
    put_in = sum((_delivered(each, terms) for each in view.paid_in
                  if each["ledger_index"] <= last), Decimal(0))
    if wait is not None and not wait:
        return Verdict(False, f"the co-signed times do not add up: {wait.reason}")
    due = Decimal(wait.details["amount"]) if wait else Decimal(0)
    if paid != due:
        basis = "the signed times come to" if wait else "no wait is co-signed, so that would be"
        return Verdict(False, f"the carrier was paid {paid} {terms.currency}, and {basis} {due}")
    if to_carrier and wait and to_carrier[0]["tx_json"]["date"] < wait.details["departed"]:
        return Verdict(False, "the carrier was paid before the truck left")
    if wait is None and back[0]["tx_json"]["date"] <= _need_fund(appointment).refund_after:
        return Verdict(False, "it went back before the deadline, with no wait co-signed")
    if paid + returned < put_in:
        return Verdict(False, f"the shipper paid in {put_in} {terms.currency}, and {returned} "
                              f"came back after the carrier's {paid}")
    return Verdict(True, f"{paid} {terms.currency} to the carrier, exactly what was due, and "
                         f"{returned} back to the shipper",
                   {"paid": str(paid), "returned": str(returned), "still_held": str(view.held),
                    "payment": to_carrier[0]["hash"] if to_carrier else None,
                    "refunds": [each["hash"] for each in back],
                    "signed_wait": wait is not None})
