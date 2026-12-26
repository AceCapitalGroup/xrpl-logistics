"""
Pay on delivery, a fuel advance, and a holdback with an arbiter.

Nobody in the middle holds the money. It sits in one of two places:

A token escrow that opens on a code
-----------------------------------
A dock makes a code and gives the payer only its condition (net.new_secret).
The payer locks the money on that condition. At the handoff the dock gives
the driver the code, and the code releases the money to the carrier. If the
handoff never happens, the money goes back to the payer after the cancel
time. The linehaul uses the receiver's dock. The fuel advance is the same
thing, smaller, with the shipper's dock.

    Terms                  what the payer and the carrier agreed
    lock_payment           the payer locks the money
    verify_lock            the carrier checks it before the truck moves
    code_opens             does this code fit this condition? No network needed
    verify_payout          anyone checks later that the carrier was paid

To release or take back the money, use tokens.finish_token_escrow and
tokens.cancel_token_escrow.

A lock that does not point at the load
--------------------------------------
A lock shows its amount to everyone. If it also carries the load's label, or
runs between the accounts that sign the load's paperwork, then anyone who
knows the load can read the rate. A shipper's dock knows the load.

    private_terms          terms whose memo names a payment record, not the load
    verify_private_record  that record does belong to this load: for the
                           carrier, and for anyone the parties show it to

Use them with two accounts that sign nothing else. See paydelivery.md.

Proof and payment in one Batch
------------------------------
    build_delivery_batch   the dock builds it: two delivery stamps and the release
    check_delivery_batch   the driver checks it before signing
    submit_delivery_batch  the driver signs, submits and confirms
    verify_delivery_batch  anyone checks the result later

An account that needs two of three signatures
---------------------------------------------
    open_holdback          payer, carrier and arbiter as signers, no other key
    verify_holdback        each of them checks it before any money goes in
    propose_release, sign_release, submit_release
    verify_release         anyone checks later who released what
"""
from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from xrpl.clients import JsonRpcClient
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.models.requests import AccountInfo, AccountObjects, LedgerEntry
from xrpl.models.requests.ledger_entry import Escrow
from xrpl.models.transactions import (AccountSet, AccountSetAsfFlag, Batch, EscrowFinish,
                                      Memo, Payment, SignerEntry, SignerListSet)
from xrpl.models.transactions.batch import BatchFlag
from xrpl.transaction import autofill, multisign, sign
from xrpl.wallet import Wallet

from .handoff import LSF_DISABLE_MASTER, TF_INNER_BATCH_TXN, outer_problem
from .net import (ask_patiently, batch_inner, expiry_problem, fetch_tx, fill_batch, iso_time,
                  ledger_time, network_of, receipt, retry_connection, send, send_batch)
from .record import Packet, Verdict, hex32, verify_disclosure
from .stamp import build_memo, parse_memo
from .tokens import balance, create_token_escrow, currency_name, trust

DELIVERY = "delivery"                   # the kind on both stamps in a delivery Batch
PRIVATE = "payment"                     # the kind on a lock that does not point at the load
RELEASE = "holdback-release"            # the kind on a payment out of a holdback account
QUORUM = 2                              # signatures a holdback account needs, of three
MAX_BATCH_FEE = 5000                    # drops. A delivery Batch costs about 425 on testnet
BATCH_WINDOW = 20                       # ledgers, about a minute: how long a Batch can be used
MAX_WINDOW = 40                         # the furthest end, in ledgers from now, to accept


# --------------------------------------------------------------------- terms

@dataclass(frozen=True)
class Terms:
    """
    One payment, as the payer and the carrier agreed it. Every check here
    takes one, so nothing is left unnamed.

    payer, carrier  addresses. The money can only go to the carrier, or back.
    amount          tokens.amount(issuer, currency, value)
    condition       from the dock, straight to both sides. The carrier must
                    not take the payer's word for it.
    root, kind, ref the load record, what the payment is for, such as
                    "linehaul-lock", and the public label of the job
    """
    payer: str
    carrier: str
    amount: IssuedCurrencyAmount
    condition: str
    root: str
    kind: str
    ref: str

    def __post_init__(self) -> None:
        if self.payer == self.carrier:
            raise ValueError("the payer and the carrier must be different accounts")
        if Decimal(self.amount.value) <= 0:
            raise ValueError("the amount must be more than zero")
        if not re.fullmatch(r"A0258020[0-9A-F]{64}810120", self.condition):
            raise ValueError("the condition is not one that net.new_secret() makes")
        if self.ref is None:
            raise ValueError("name the ref of the job")
        self.memo()                     # raises ValueError for a bad root, kind or ref

    def memo(self) -> Memo:
        """The stamp memo that ties the payment to the load record."""
        return build_memo(self.root, self.kind, self.ref)


def private_terms(payer: str, carrier: str, amount: IssuedCurrencyAmount, condition: str,
                  load_root: Union[str, bytes], load_ref: str,
                  what: str = "linehaul") -> Tuple[Terms, Packet]:
    """
    Terms for a lock that does not point at the load, and the payment record
    that ties the two together off the ledger.

    The lock's memo carries the root of the payment record and a label made
    here at random. It carries neither the load's root nor the load's ref.
    The record holds both, salted, and stays with the payer and the carrier.

    `payer` and `carrier` should be accounts that sign nothing else: not the
    ones on the rate confirmation, the tender or the bill. Fund them from
    outside, and never move money between them and those accounts on the
    ledger. Otherwise the amount can be traced back to the load.

    This hides which load a payment is for. It does not hide the amount.
    """
    if not isinstance(load_ref, str) or not load_ref:
        raise ValueError("name the load's ref")
    record = Packet({"load_root": hex32(load_root), "load_ref": load_ref, "what": what,
                     "payer": payer, "carrier": carrier})
    terms = Terms(payer, carrier, amount, condition, record.root(), PRIVATE,
                  "pay-" + secrets.token_hex(8))
    return terms, record


def verify_private_record(terms: Terms, shown: Dict[str, Any], load_root: Union[str, bytes],
                          load_ref: str) -> Verdict:
    """
    Is the payment record behind these terms about this load? `shown` is the
    record, disclosed (Packet.disclose) with its load_root, load_ref, payer
    and carrier. No network needed.

    The carrier runs it before the truck moves, with verify_lock(). Later the
    parties can show the record to an auditor or a court. Whoever is shown it
    can then find the payment, and its amount.
    """
    opened = verify_disclosure(terms.root, shown)
    if not opened:
        return Verdict(False, f"the payment record: {opened.reason}")
    fields = opened.details["fields"]
    if fields.get("load_root") != hex32(load_root) or fields.get("load_ref") != load_ref:
        return Verdict(False, "the payment record is for another load")
    if (fields.get("payer"), fields.get("carrier")) != (terms.payer, terms.carrier):
        return Verdict(False, "the payment record names other accounts than the lock")
    return Verdict(True, f"the payment record ties this lock to load {load_ref}", fields)


def code_opens(condition: str, fulfillment: str) -> bool:
    """True if this code opens an escrow locked on this condition. Needs no network."""
    if not re.fullmatch(r"A0228020[0-9A-F]{64}", fulfillment):
        return False
    preimage = bytes.fromhex(fulfillment[8:])
    return condition == "A0258020" + hashlib.sha256(preimage).hexdigest().upper() + "810120"


# ------------------------------------------------------- shared by the checks

def _money(held: Any) -> str:
    """An amount from the ledger, in words: "10 RLUSD", or the XRP it is if it is no token."""
    if not isinstance(held, dict):
        return f"{held} drops of XRP"
    return f"{held.get('value')} {currency_name(str(held.get('currency')))}"


def _named(amount: IssuedCurrencyAmount) -> str:
    """An agreed amount in words: "10 RLUSD"."""
    return f"{amount.value} {currency_name(amount.currency)}"


def _same_amount(got: Any, wanted: IssuedCurrencyAmount) -> bool:
    """True if an amount in ledger JSON is exactly this much of exactly this token."""
    return (isinstance(got, dict)
            and (got.get("issuer"), got.get("currency")) == (wanted.issuer, wanted.currency)
            and Decimal(got["value"]) == Decimal(wanted.value))


def _fetch_done(client: JsonRpcClient, tx_hash: str, tx_type: str) -> Dict[str, Any]:
    """
    A validated, successful transaction of one type, sent by its own account
    and not by a delegate. LookupError says what is wrong with it otherwise.
    """
    try:
        result = fetch_tx(client, tx_hash)
    except LookupError as error:
        raise LookupError(f"transaction not found ({error})") from None
    tx, code = result["tx_json"], result.get("meta", {}).get("TransactionResult")
    if not result.get("validated"):
        raise LookupError("the transaction is not in a validated ledger")
    if tx["TransactionType"] != tx_type:
        raise LookupError(f"the transaction is of type {tx['TransactionType']}, not {tx_type}")
    if code != "tesSUCCESS":
        raise LookupError(f"the transaction failed on the ledger ({code})")
    if "Delegate" in tx:
        raise LookupError(f"sent by a delegate, {tx['Delegate']}")
    return result


def _memo_problem(tx: Dict[str, Any], root: str, kind: str, ref: str) -> Optional[str]:
    """Why a transaction is not tied to this record, purpose and job. None if it is."""
    try:
        memo = parse_memo(tx)
    except ValueError as error:
        return str(error)
    wanted = {"root": hex32(root), "kind": kind, "ref": ref}
    return None if memo == wanted else f"its memo is for something else: {memo}"


def _entry_problem(entry: Dict[str, Any], terms: Terms) -> Optional[str]:
    """Why an escrow, as the ledger holds or held it, breaks the terms. None if it keeps them."""
    if entry["Account"] != terms.payer:
        return f"the money is from {entry['Account']}, not from {terms.payer}"
    if entry["Destination"] != terms.carrier:
        return f"the money goes to {entry['Destination']}, not to {terms.carrier}"
    if not _same_amount(entry["Amount"], terms.amount):
        return f"the amount is {_money(entry['Amount'])}, not the agreed one"
    if entry.get("Condition") != terms.condition:
        return "it does not open on the dock's condition"
    if "FinishAfter" in entry:
        return "it cannot be opened before a date that nobody agreed"
    if "TransferRate" in entry:
        return "the token's issuer takes a fee, so the carrier would get less"
    return None


# -------------------------------------------------------- locking and payout

def lock_payment(client: JsonRpcClient, payer: Wallet, terms: Terms,
                 cancel_after: int) -> Dict[str, Any]:
    """
    The payer locks the money: one EscrowCreate, with the load record in its
    memo. `cancel_after` is in Ripple seconds. After it the code no longer
    works and the payer can take the money back, delivered or not. So leave
    room for a late truck.
    """
    if payer.address != terms.payer:
        raise ValueError("this wallet is not the payer in the terms")
    return create_token_escrow(client, payer, terms.carrier, terms.amount.issuer,
                               terms.amount.currency, terms.amount.value, cancel_after,
                               condition=terms.condition, memos=[terms.memo()])


def verify_lock(client: JsonRpcClient, tx_hash: str, terms: Terms, open_until: int) -> Verdict:
    """
    What the carrier runs before the truck moves: is the money really there?

    It passes only if the payer sent this escrow, for this job, on exactly
    these terms, it is still on the ledger, and its cancel time is not
    before `open_until`. That is the latest the carrier might need the code
    to work, in Ripple seconds.

    details["sequence"] is the number that opens the escrow. The other checks
    need it.
    """
    try:
        result = _fetch_done(client, tx_hash, "EscrowCreate")
        tx = result["tx_json"]
        sequence = tx.get("TicketSequence") or tx["Sequence"]
        request = LedgerEntry(ledger_index="validated",
                              escrow=Escrow(owner=tx["Account"], seq=sequence))
        found = ask_patiently(client, request, "entryNotFound")
        now = ledger_time(client)
    except LookupError as error:
        gone = str(error) == "entryNotFound"
        return Verdict(False, "the escrow is no longer open" if gone else str(error))
    entry = found["node"]
    problem = _memo_problem(tx, terms.root, terms.kind, terms.ref) or _entry_problem(entry, terms)
    if problem is None and (not found.get("validated") or entry["PreviousTxnID"] != result["hash"]):
        problem = "the escrow on the ledger is not the one this transaction made"
    ends = entry.get("CancelAfter", 0)
    if problem is None and (ends <= now or ends < open_until):
        problem = f"the code stops working at {iso_time(ends)}, which is too early"
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, f"{_named(terms.amount)} locked until "
                         f"{iso_time(ends)}",
                   dict(receipt(result), sequence=sequence, cancel_after=ends))


def _payout_problem(client: JsonRpcClient, result: Dict[str, Any], terms: Terms,
                    sequence: int) -> Optional[str]:
    """
    Why a successful EscrowFinish did not pay the carrier on these terms. None
    if it did. The record, kind and ref are in the memo of the transaction
    that made the escrow, so that one is read as well.
    """
    tx = result["tx_json"]
    if (tx["Owner"], tx["OfferSequence"]) != (terms.payer, sequence):
        return "it opened a different escrow"
    closed = [node["DeletedNode"]["FinalFields"] for node in result["meta"]["AffectedNodes"]
              if node.get("DeletedNode", {}).get("LedgerEntryType") == "Escrow"]
    if len(closed) != 1:
        return "it closed no escrow"
    problem = _entry_problem(closed[0], terms)
    if problem is not None:
        return problem
    try:
        lock = _fetch_done(client, closed[0].get("PreviousTxnID"), "EscrowCreate")
    except LookupError as error:
        return f"the lock it opened cannot be checked: {error}"
    return _memo_problem(lock["tx_json"], terms.root, terms.kind, terms.ref)


def verify_payout(client: JsonRpcClient, tx_hash: str, terms: Terms, sequence: int) -> Verdict:
    """
    Check later that a code released this escrow to the carrier, and that the
    escrow was made for this job. `sequence` is details["sequence"] from
    verify_lock.

    Anyone may send the finishing transaction. The money can only go to the
    carrier. A pass says the code was used. It does not say that a delivery
    was co-signed: verify that on its own, or use verify_delivery_batch.
    """
    try:
        result = _fetch_done(client, tx_hash, "EscrowFinish")
    except LookupError as error:
        return Verdict(False, str(error))
    problem = _payout_problem(client, result, terms, sequence)
    if problem is not None:
        return Verdict(False, problem)
    facts = receipt(result)
    return Verdict(True, f"{_named(terms.amount)} paid to {terms.carrier} "
                         f"at {facts['close_time_iso']}", facts)


# ---------------------------------------------- proof and payment in one Batch

def _delivery_inner(terms: Terms, sequence: int, dock: str, driver: str,
                    fulfillment: str) -> List[Any]:
    """The three transactions in a delivery Batch: the dock's stamp, the driver's, the release."""
    memo = build_memo(terms.root, DELIVERY, terms.ref)
    return [AccountSet(account=dock, memos=[memo]), AccountSet(account=driver, memos=[memo]),
            EscrowFinish(account=driver, owner=terms.payer, offer_sequence=sequence,
                         condition=terms.condition, fulfillment=fulfillment)]


def _inner_problem(inner: Sequence[Dict[str, Any]], terms: Terms, sequence: int, dock: str,
                   driver: str) -> Optional[str]:
    """
    Why the inner transactions are not exactly a delivery Batch. None if they
    are. They are compared field by field with a fresh build. Only the
    sequence numbers, the code itself and when they expire, if they do, are free.
    """
    if dock == driver:
        return "the dock and the driver must be two accounts"
    if len(inner) != 3:
        return f"the Batch holds {len(inner)} transactions, not 3"
    wanted = _delivery_inner(terms, sequence, dock, driver, inner[2].get("Fulfillment", "00"))
    for number, (got, model) in enumerate(zip(inner, wanted), 1):
        want = dict(model.to_xrpl(), Fee="0", SigningPubKey="", Flags=TF_INNER_BATCH_TXN,
                    Sequence=got.get("Sequence"))
        if "LastLedgerSequence" in got:
            want["LastLedgerSequence"] = got["LastLedgerSequence"]
        if got != want or not all(isinstance(want[name], int) for name in
                                  ("Sequence", "LastLedgerSequence") if name in want):
            return f"inner transaction {number} is not the agreed {want['TransactionType']}"
    return None


def build_delivery_batch(client: JsonRpcClient, terms: Terms, sequence: int, dock: str,
                         driver: str, fulfillment: str, *, window: int = BATCH_WINDOW) -> Batch:
    """
    The dock builds one all-or-nothing Batch: its own delivery stamp, the
    driver's delivery stamp, and the release of the escrow. The driver's
    account submits it and pays the fee. The dock approves it with
    net.sign_batch_v1_1 and hands it over.

    The Batch holds the code. Whoever sees it can open the escrow without
    the Batch. So approve it only when the goods are on the dock.

    The Batch and everything in it expire after `window` ledgers. The dock's
    approval covers the end of the inner ones, so the driver cannot keep the
    approval and use it later. The code has no such end: it opens the escrow
    until the cancel time.
    """
    batch = Batch(account=driver, flags=BatchFlag.TF_ALL_OR_NOTHING,
                  raw_transactions=_delivery_inner(terms, sequence, dock, driver, fulfillment))
    return fill_batch(client, batch, approvals=1, window=window)


def check_delivery_batch(batch: Batch, terms: Terms, sequence: int, dock: str,
                         driver: str, *, client: Optional[JsonRpcClient] = None,
                         max_window: int = MAX_WINDOW) -> Verdict:
    """
    What the driver runs before signing a Batch the dock built. It passes
    only if the Batch is all or nothing, holds the two stamps and the release
    and nothing else, the code fits the condition, and the fee the driver
    would pay is a sane one. A memo on the Batch itself is refused: it would
    be a stamp in the driver's name.

    Every inner transaction must have an end, so an approval cannot be kept
    for later. Give a client, and an end more than `max_window` ledgers away
    is refused too. So is one already past: that Batch would land empty and
    publish the code. Without a client no network is needed, but how far off
    the end is goes unchecked: details["expiry_checked"] is False, and
    details["last_ledger"] is the last ledger in which the Batch can work.
    """
    if batch.account != driver or batch._flags_to_int() != int(BatchFlag.TF_ALL_OR_NOTHING):
        return Verdict(False, "it is not an all-or-nothing Batch from the driver's account")
    inner = [tx.to_xrpl() for tx in batch.raw_transactions]
    problem = (outer_problem(batch.to_xrpl())
               or _inner_problem(inner, terms, sequence, dock, driver)
               or expiry_problem(client, batch, max_window))
    if problem is not None:
        return Verdict(False, problem)
    if not code_opens(terms.condition, inner[2]["Fulfillment"]):
        return Verdict(False, "the code in it does not open the escrow")
    if int(batch.fee or 0) > MAX_BATCH_FEE:
        return Verdict(False, f"the fee is {batch.fee} drops, which is far too much")
    return Verdict(True, "two delivery stamps and the release, nothing else",
                   {"last_ledger": min(tx.last_ledger_sequence for tx in batch.raw_transactions),
                    "expiry_checked": client is not None})


def submit_delivery_batch(client: JsonRpcClient, batch: Batch, driver: Wallet, terms: Terms,
                          sequence: int, dock: str, *,
                          max_window: int = MAX_WINDOW) -> Dict[str, Any]:
    """
    The driver checks the Batch, signs it, submits it, and confirms that all
    three parts were applied. ValueError, and no signature, if it does not
    pass check_delivery_batch(). net.BatchNotApplied if it landed and did
    nothing. In that case the code is public, so the escrow can still be
    opened by hand.
    """
    verdict = check_delivery_batch(batch, terms, sequence, dock, driver.address, client=client,
                                   max_window=max_window)
    if not verdict:
        raise ValueError(f"not signing this Batch: {verdict.reason}")
    return send_batch(client, batch, driver)


def verify_delivery_batch(client: JsonRpcClient, tx_hash: str, terms: Terms, sequence: int,
                          dock: str, driver: str) -> Verdict:
    """
    Check later that one Batch both recorded the delivery and paid for it.

    It passes only if the Batch is validated and all or nothing, it carries
    no memo and no other extra field of its own, all of its inner transactions
    were really applied by it, they are exactly the dock's stamp and the
    driver's stamp of this record as a delivery and the release of this
    escrow, and the money went to the carrier.
    """
    try:
        outer = _fetch_done(client, tx_hash, "Batch")
    except LookupError as error:
        return Verdict(False, str(error))
    tx = outer["tx_json"]
    if not tx.get("Flags", 0) & BatchFlag.TF_ALL_OR_NOTHING:
        return Verdict(False, "the Batch is not all-or-nothing")
    problem = outer_problem(tx)
    if problem is not None:
        return Verdict(False, problem)
    try:
        inner = batch_inner(client, outer)
    except LookupError as error:
        return Verdict(False, f"the ledger says tesSUCCESS but the Batch did nothing: {error}")
    problem = (_inner_problem([entry["RawTransaction"] for entry in tx["RawTransactions"]],
                              terms, sequence, dock, driver)
               or _payout_problem(client, inner[2], terms, sequence))
    if problem is not None:
        return Verdict(False, problem)
    facts = dict(receipt(outer), stamps=[found["hash"] for found in inner[:2]],
                 payout=inner[2]["hash"])
    return Verdict(True, f"delivery co-signed and {_named(terms.amount)} "
                         f"paid in one ledger at {facts['close_time_iso']}", facts)


# ------------------------------------------------ holdback with an arbiter

def open_holdback(client: JsonRpcClient, account: Wallet, issuer: str, currency: str,
                  parties: Sequence[str]) -> List[Dict[str, Any]]:
    """
    Turn a fresh account into one that needs two of three signatures: a
    trust line, a signer list, then its own master key is switched off. The
    parties are the payer, the carrier and the arbiter. Returns three results.

    Until the last step whoever made the account controls it. So nobody
    should pay into it before verify_holdback passes.
    """
    if len(parties) != 3 or len({account.address, *parties}) != 4:
        raise ValueError("a holdback needs three different parties and an account of its own")
    signers = [SignerEntry(account=party, signer_weight=1) for party in parties]
    return [
        trust(client, account, issuer, currency),
        send(client, SignerListSet(account=account.address, signer_quorum=QUORUM,
                                   signer_entries=signers), account),
        send(client, AccountSet(account=account.address,
                                set_flag=AccountSetAsfFlag.ASF_DISABLE_MASTER), account)]


def verify_holdback(client: JsonRpcClient, address: str, parties: Sequence[str],
                    amount: IssuedCurrencyAmount,
                    ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    Check that only two of these three parties together can move the money,
    and that the account holds exactly this much.

    It passes only if the master key is off, there is no regular key, the
    signer list is exactly these three with one vote each and two needed,
    and the account owns nothing but that list and one trust line. The last
    part matters. A Check, an offer or a delegated permission left behind by
    whoever made the account could still take the money out.

    Anyone can put an object such as a Check in the account's directory from
    outside. That is harmless, but this check refuses it too.
    """
    try:
        info = ask_patiently(client, AccountInfo(account=address, ledger_index=ledger_index),
                             "lgrNotFound")
        # The other two answers must be about the same ledger as the first.
        ledger_index = info.get("ledger_index", ledger_index)
        listed = ask_patiently(client, AccountObjects(account=address, ledger_index=ledger_index),
                               "lgrNotFound")
        held = balance(client, address, amount.issuer, amount.currency, ledger_index)
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    if not (info.get("validated") and listed.get("validated")):
        return Verdict(False, "the answer is not from a validated ledger")
    account = info["account_data"]
    if not account.get("Flags", 0) & LSF_DISABLE_MASTER:
        return Verdict(False, "the account's own master key still works")
    if "RegularKey" in account:
        return Verdict(False, f"a regular key, {account['RegularKey']}, can move the money alone")
    owned = {item["LedgerEntryType"]: item for item in listed["account_objects"]}
    if "marker" in listed or len(listed["account_objects"]) != 2 or set(owned) != {
            "SignerList", "RippleState"}:
        return Verdict(False, "the account must own a signer list and one trust line, and "
                              f"nothing else. It has: {', '.join(sorted(owned)) or 'nothing'}")
    signers = owned["SignerList"]
    votes = {entry["SignerEntry"]["Account"]: entry["SignerEntry"]["SignerWeight"]
             for entry in signers["SignerEntries"]}
    if signers["SignerQuorum"] != QUORUM or len(set(parties)) != 3 or votes != dict.fromkeys(
            parties, 1):
        return Verdict(False, "the signer list is not two of exactly these three parties")
    name = currency_name(amount.currency)
    if held != Decimal(amount.value):
        return Verdict(False, f"it holds {held} {name}, not {amount.value}")
    return Verdict(True, f"{held} {name}, and any two of the three can move it",
                   {"balance": str(held), "signers": sorted(votes)})


def propose_release(client: JsonRpcClient, holdback: str, to: str, amount: IssuedCurrencyAmount,
                    root: str, ref: str) -> Payment:
    """
    A payment out of the holdback account, ready for two signatures. It
    names a sequence number and expires after about twenty ledgers, so both
    must sign within a minute or so. The holdback account pays the fee.
    """
    network_of(client)
    payment = Payment(account=holdback, destination=to, amount=amount,
                      memos=[build_memo(root, RELEASE, ref)])
    return retry_connection(lambda: autofill(payment, client, signers_count=QUORUM))


def sign_release(party: Wallet, payment: Payment) -> Payment:
    """One party's signature on a proposed release. Read the payment before calling this."""
    return sign(payment, party, multisign=True)


def submit_release(client: JsonRpcClient, payment: Payment,
                   signed: Sequence[Payment]) -> Dict[str, Any]:
    """Put the signed copies of one release together and submit it."""
    return send(client, multisign(payment, list(signed)))


def verify_release(client: JsonRpcClient, tx_hash: str, holdback: str, to: str,
                   amount: IssuedCurrencyAmount, signers: Sequence[str], root: str,
                   ref: str) -> Verdict:
    """
    Check later who released what: a payment from this holdback account, to
    this account, of exactly this much, for this job, signed by exactly
    these parties.
    """
    try:
        result = _fetch_done(client, tx_hash, "Payment")
    except LookupError as error:
        return Verdict(False, str(error))
    tx = result["tx_json"]
    if (tx["Account"], tx["Destination"]) != (holdback, to):
        return Verdict(False, f"it is a payment from {tx['Account']} to {tx['Destination']}")
    if not _same_amount(result["meta"].get("delivered_amount"), amount):
        return Verdict(False, f"it delivered {result['meta'].get('delivered_amount')}")
    if "SendMax" in tx or "Paths" in tx:
        return Verdict(False, "it may have cost the holdback more than it delivered")
    problem = _memo_problem(tx, root, RELEASE, ref)
    if problem is not None:
        return Verdict(False, problem)
    signed = sorted(entry["Signer"]["Account"] for entry in tx.get("Signers", []))
    if not signed or signed != sorted(signers):
        return Verdict(False, f"signed by {', '.join(signed) or 'one key'}, not by the "
                              "parties named")
    return Verdict(True, f"{_named(amount)} released to {to}, signed by "
                         f"{' and '.join(signed)}", dict(receipt(result), signers=signed))
