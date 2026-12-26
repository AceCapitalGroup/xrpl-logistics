"""
Ledger plumbing for the XRPL test networks.

TESTNET AND DEVNET ONLY. connect() refuses every other network, mainnet
included, and every helper here refuses a client that did not come from
connect() or connect_own(). Wallets are made fresh, funded by a faucet and held in memory.
No seed or private key is ever printed or written to disk.

What is in here
---------------
  connect, network_of        the network guard
  connect_own                read-only checks through a server on this machine
  send, ask, ask_patiently,
  fetch_tx, retry_connection one way to write, one way to read
  expect_refusal             one way to show that the ledger refuses something
  account_history,
  full_history               an account's transactions: in a range, or all it ever sent
  validated_ledger           the latest ledger, from a server that is not stuck
  receipt, tx_id             the few facts worth keeping about a transaction
  fill_batch, sign_batch_v1_1,
  send_batch, batch_inner,
  read_batch, outer_problem,
  expiry_problem             multi-account Batch transactions, checked properly
  sign_with_credentials      a way around an xrpl-py bug with credential IDs
  make_wallets               funded test wallets for one faucet call
  new_secret                 a crypto-condition pair, for escrows
  Run, save_result           a small recorder for example runs
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from xrpl.clients import JsonRpcClient
from xrpl.constants import XRPLException
from xrpl.core import addresscodec, keypairs
from xrpl.core.binarycodec import encode
from xrpl.models.requests import AccountInfo, AccountTx, Ledger, Request, ServerInfo, Tx
from xrpl.models.transactions import Batch, Payment
from xrpl.models.transactions.batch import BatchFlag, BatchSigner
from xrpl.models.transactions.transaction import Transaction
from xrpl.transaction import autofill, autofill_and_sign, sign, submit
from xrpl.utils import xrp_to_drops
from xrpl.wallet import Wallet, generate_faucet_wallet

NETWORKS: Dict[str, Dict[str, Any]] = {
    "testnet": {"url": "https://s.altnet.rippletest.net:51234", "network_id": 1,
                "explorer": "https://testnet.xrpl.org/transactions/"},
    "devnet": {"url": "https://s.devnet.rippletest.net:51234", "network_id": 2,
               "explorer": "https://devnet.xrpl.org/transactions/"},
}
RIPPLE_EPOCH = 946684800        # Ripple time counts seconds from 2000-01-01 UTC
LOOKUP_TRIES = 3                # how often ask_patiently() asks, and how many
LOOKUP_PAUSE = 2                # seconds it waits in between
DROP_PAUSES = (1, 3, 9)         # seconds to wait before trying a dropped connection again
TF_INNER_BATCH_TXN = 0x40000000         # the flag on every inner transaction of a Batch
TURNED_AWAY = ("tef", "tem", "tel")     # results that keep a transaction out of every ledger
# These also come back for a transaction that was applied and is submitted a second time.
MAYBE_APPLIED = ("tefPAST_SEQ", "tefALREADY", "tefNO_TICKET")
# Every field a plain co-sign has on the Batch itself. outer_problem() refuses any other.
OUTER_FIELDS = {"TransactionType", "Account", "Flags", "Sequence", "Fee", "LastLedgerSequence",
                "RawTransactions", "BatchSigners", "SigningPubKey", "TxnSignature"}


# A server on this machine: no name that DNS could point somewhere else, and no user or path.
OWN_SERVER = re.compile(r"http://(localhost|127\.0\.0\.1|\[::1\]):[0-9]{1,5}/?")
# All that connect_own() lets through. No verifier here asks anything else.
READ_METHODS = {"account_info", "account_nfts", "account_objects", "account_tx", "ledger",
                "ledger_entry", "nft_buy_offers", "server_info", "tx"}


# ---------------------------------------------------------------- connection

def _check_network_id(client: JsonRpcClient, network: str) -> None:
    """Ask the server which network it is on. SystemExit unless it is this one."""
    info = retry_connection(lambda: client.request(ServerInfo())).result["info"]
    network_id = info.get("network_id")
    if network_id != NETWORKS[network]["network_id"]:
        raise SystemExit(f"Refusing to run: network_id is {network_id!r}, not {network} "
                         f"({NETWORKS[network]['network_id']}).")


def connect(network: str = "testnet") -> JsonRpcClient:
    """Connect to "testnet" or "devnet", and refuse anything else."""
    if network not in NETWORKS:
        raise SystemExit(f"Refusing to run: {network!r} is not allowed. "
                         "This project runs on testnet and devnet only.")
    client = JsonRpcClient(NETWORKS[network]["url"])
    _check_network_id(client, network)
    return client


class _OwnServer(JsonRpcClient):
    """A client for a server on this machine. It can ask, and cannot send."""

    network: Optional[str] = None       # set by connect_own(), once the server has said it

    async def _request_impl(self, request: Request, **options: Any) -> Any:
        # Every request goes through here, xrpl-py's own helpers included.
        if request.method not in READ_METHODS:
            # .value, since newer Pythons print the enum's name in an f-string.
            method = getattr(request.method, "value", request.method)
            raise SystemExit(f"Refusing to run: {method} is not a read. A client from "
                             "connect_own() is for checks only.")
        return await super()._request_impl(request, **options)


def connect_own(url: str, network: str = "testnet") -> JsonRpcClient:
    """
    A read-only client for a testnet or devnet server that runs on this
    machine, such as "http://localhost:5005". With it a check does not rest
    on a public server's word. For a server elsewhere, use an SSH tunnel.

    Any other address is refused before anything is asked. So is a server
    that reports another network ID, a main network server included. Nothing
    can be sent through this client, and make_wallets() refuses it.
    """
    if network not in NETWORKS:
        raise SystemExit(f"Refusing to run: {network!r} is not allowed. "
                         "This project runs on testnet and devnet only.")
    if not isinstance(url, str) or not OWN_SERVER.fullmatch(url):
        raise SystemExit(f"Refusing to run: {url!r} is not a server on this machine, such as "
                         "http://localhost:5005.")
    client = _OwnServer(url)
    _check_network_id(client, network)
    client.network = network
    return client


def network_of(client: JsonRpcClient) -> str:
    """
    The network a client is on. Refuses a client that did not come from
    connect() or connect_own().
    """
    if isinstance(client, _OwnServer) and client.network is not None:
        return client.network
    for name, network in NETWORKS.items():
        if client.url == network["url"]:
            return name
    raise SystemExit("Refusing to run: this client is not on testnet or devnet. Use connect().")


def _may_send(client: JsonRpcClient) -> None:
    """network_of(), and a refusal of the read-only client from connect_own()."""
    network_of(client)
    if isinstance(client, _OwnServer):
        raise SystemExit("Refusing to run: a client from connect_own() is for checks only. "
                         "Use connect() to send.")


def explorer_url(tx_hash: str, network: str = "testnet") -> str:
    """A link to a transaction on the public explorer for that network."""
    return NETWORKS[network]["explorer"] + tx_hash


# ---------------------------------------------------------------------- time

def ledger_time(client: JsonRpcClient, ledger_index: Union[int, str] = "validated") -> int:
    """
    Close time of a validated ledger, in Ripple-epoch seconds. The latest
    one unless ledger_index names another. This is the clock nobody can edit.
    """
    result = ask_patiently(client, Ledger(ledger_index=ledger_index), "lgrNotFound")
    if not result.get("validated"):
        raise LookupError("ledger not validated")
    return result["ledger"]["close_time"]


def validated_ledger(client: JsonRpcClient, max_age: int = 60) -> Tuple[int, int]:
    """
    The latest validated ledger: its index and its close time in Ripple
    seconds. LookupError if that time is more than max_age seconds from this
    machine's clock. A server that is stuck would go on showing an old state,
    and an approval that has expired would still look good.
    """
    result = ask_patiently(client, Ledger(ledger_index="validated"), "lgrNotFound")
    if not result.get("validated"):
        raise LookupError("ledger not validated")
    closed = result["ledger"]["close_time"]
    gap = abs(ripple_now() - closed)
    if gap > max_age:
        raise LookupError(f"the server's latest ledger and this machine's clock are {gap} "
                          "seconds apart")
    return result["ledger_index"], closed


def wait_until(client: JsonRpcClient, ripple_time: int) -> None:
    """Block until the ledger's own clock has passed ripple_time."""
    while ledger_time(client) <= ripple_time:
        time.sleep(3)


def ripple_now() -> int:
    """This machine's clock in Ripple-epoch seconds, for when the ledger cannot be reached."""
    return int(time.time()) - RIPPLE_EPOCH


def iso_time(ripple_time: int) -> str:
    """A Ripple-epoch time as ISO 8601 UTC, such as 2026-12-24T11:00:00Z."""
    moment = datetime.fromtimestamp(ripple_time + RIPPLE_EPOCH, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------ read and write

def connection_dropped(error: Exception) -> bool:
    """True if a request got no answer. xrpl-py lets its HTTP library's errors through."""
    return type(error).__module__.split(".")[0] in ("httpx", "httpcore")


def retry_connection(action: Callable[[], Any]) -> Any:
    """
    Run action(), and run it again if the connection drops before an answer
    comes back. xrpl-py opens a new connection for every request, so one
    blink of the network, or a laptop that dozes off, would end a run.

    Only for something that is safe to repeat: a read, or submitting a
    transaction that is already signed.
    """
    for pause in DROP_PAUSES:
        try:
            return action()
        except Exception as error:
            if not connection_dropped(error):
                raise
            time.sleep(pause)
    return action()


def _landed(client: JsonRpcClient, tx: Transaction) -> Optional[Dict[str, Any]]:
    """The validated result of a signed transaction, or None if the ledger does not have it."""
    try:
        result = fetch_tx(client, tx.get_hash()) if tx.is_signed() else {}
    except LookupError:
        return None
    return result if result.get("validated") else None


def _submit(client: JsonRpcClient, tx: Transaction) -> Tuple[Dict[str, Any], bool]:
    """
    Submit a signed transaction. Returns the server's first answer, and True
    if it took one try, so no earlier try can have been the one that counted.
    """
    if not tx.is_signed():
        raise XRPLException("the transaction is not signed: pass the wallet")
    if tx.last_ledger_sequence is None:
        raise XRPLException("the transaction has no LastLedgerSequence, so it would never expire")
    tries = []

    def once() -> Dict[str, Any]:
        tries.append(1)
        return submit(tx, client).result

    # Sending the same signed transaction twice is safe. It can only apply once.
    return retry_connection(once), len(tries) == 1


def _outcome(client: JsonRpcClient, tx: Transaction) -> Optional[Dict[str, Any]]:
    """Wait for a submitted transaction. Its validated result, or None once it has expired."""
    while True:
        # Read before the lookup, so a transaction in the very last ledger is not missed.
        latest = ask_patiently(client, Ledger(ledger_index="validated"), "lgrNotFound")
        result = _landed(client, tx)
        if result is not None or latest["ledger_index"] >= tx.last_ledger_sequence:
            return result


def send(client: JsonRpcClient, tx: Transaction,
         wallet: Optional[Wallet] = None) -> Dict[str, Any]:
    """
    Submit, wait for validation, and fail loudly on anything but success:
    RuntimeError unless the transaction is validated as tesSUCCESS.

    An error that does not name a result code can mean "not confirmed", not
    "did not happen". Look the hash up before sending the same thing again.

    A transaction the server turns away with a tef, tem or tel code fails at
    once: it never reaches a ledger. The one exception is a transaction that
    may have been submitted before, by you or by a retry here. For that one,
    a code such as tefPAST_SEQ can mean it already landed, so send() waits.

    Pass the wallet to have the transaction filled in and signed here. Leave
    it out for a transaction that is already signed.
    """
    _may_send(client)
    kind = tx.transaction_type.value
    try:
        if wallet is not None:
            tx = retry_connection(lambda: autofill_and_sign(tx, client, wallet))
        answer, one_try = _submit(client, tx)
        code = answer["engine_result"]
        first_time = one_try and (wallet is not None or code not in MAYBE_APPLIED)
        if code.startswith(TURNED_AWAY) and first_time:
            raise RuntimeError(f"{kind} was turned away: {code}: "
                               f"{answer.get('engine_result_message')} ({tx.get_hash()})")
        result = _outcome(client, tx)
        if result is None:
            raise XRPLException(f"it expired; the first answer was {code}")
    except (XRPLException, LookupError) as error:
        # The ledger decides, not the wait. A transaction can be validated
        # while nobody was looking, and the wait then gives up on it.
        result = _landed(client, tx)
        if result is None:
            sent = f" ({tx.get_hash()})" if tx.is_signed() else ""
            raise RuntimeError(f"{kind} failed or was not confirmed: {error}{sent}") from None
    code = result["meta"]["TransactionResult"]
    if code != "tesSUCCESS":
        raise RuntimeError(f"{kind} failed: {code} ({result['hash']})")
    return result


@dataclass(frozen=True)
class Refusal:
    """
    How the ledger refused a transaction. `result` is the validated result
    for a tec code, which lands in a ledger and costs its fee. It is None for
    a tef, tem, tel or ter code, which leaves nothing to look up.
    """
    code: str
    message: str
    result: Optional[Dict[str, Any]] = None


def _in_no_ledger(client: JsonRpcClient, tx: Transaction, first: int) -> bool:
    """
    True if a transaction that has expired is in no ledger from `first` on.
    It reads the account's history, because a server can remember the hash of
    a transaction it never applied. LookupError if the server cannot say.
    """
    for tries_left in reversed(range(LOOKUP_TRIES)):
        try:
            history = account_history(client, tx.account, first, tx.last_ledger_sequence)
            return all(entry["hash"] != tx.get_hash() for entry in history)
        except LookupError as error:
            if str(error) == "actNotFound":     # no such account, so it never sent anything
                return True
            if not tries_left:
                raise
        time.sleep(LOOKUP_PAUSE)                # this server can be a ledger behind the last one
    raise AssertionError("not reached")


def expect_refusal(client: JsonRpcClient, tx: Transaction,
                   wallet: Optional[Wallet] = None) -> Refusal:
    """
    Submit something the ledger should refuse, once, and say how it did.

    A tef, tem or tel answer comes back at once. For a tec answer this waits
    the few seconds until the transaction is validated, because the first
    answer is not final. A ter answer means the server may try again. So this
    waits until the transaction has expired, about a minute unless it has a
    closer LastLedgerSequence, and makes sure that no ledger holds it.

    RuntimeError if the transaction succeeded, or if its outcome is not
    known, with a message of its own when the server could not be reached.
    Pass the wallet as for send().

    A Batch that applies nothing is not a refusal: the ledger calls it
    tesSUCCESS. Use send_batch() and BatchNotApplied for that.
    """
    _may_send(client)
    if wallet is not None:
        signed = retry_connection(lambda: autofill_and_sign(tx, client, wallet))
    else:
        signed = tx
    kind = signed.transaction_type.value
    try:
        answer, _ = _submit(client, signed)
    except XRPLException as error:
        raise RuntimeError(f"{kind} was not submitted: {error}") from None
    code, message = answer["engine_result"], answer.get("engine_result_message", "")
    if code.startswith(TURNED_AWAY):
        return Refusal(code, message)
    waiting = code.startswith("ter")
    try:
        if waiting:         # it cannot be in a ledger from well before it was submitted
            latest = ask_patiently(client, Ledger(ledger_index="validated"), "lgrNotFound")
            first = max(1, min(latest["ledger_index"], signed.last_ledger_sequence) - 20)
        result = _outcome(client, signed)
        if result is None and waiting and _in_no_ledger(client, signed, first):
            return Refusal(code, message)
    except Exception as error:
        # KeyError and IndexError are LookupErrors too, but mean a bug, not the network.
        if isinstance(error, (KeyError, IndexError)) or (
                not isinstance(error, LookupError) and not connection_dropped(error)):
            raise
        raise RuntimeError(f"the server could not be reached to learn what became of the {kind}: "
                           f"{error or type(error).__name__}; the first answer was {code} "
                           f"({signed.get_hash()})") from None
    if result is None:
        raise RuntimeError(f"{kind} was not confirmed: the first answer was {code} "
                           f"({signed.get_hash()})")
    final = result["meta"]["TransactionResult"]
    if final == "tesSUCCESS":
        raise RuntimeError(f"{kind} was accepted, not refused ({result['hash']})")
    return Refusal(final, message if final == code else "", result)


def ask(client: JsonRpcClient, request: Request) -> Dict[str, Any]:
    """Send one read request. Raises LookupError with the server's error code if it fails."""
    network_of(client)
    response = retry_connection(lambda: client.request(request))
    if not response.is_successful():
        raise LookupError(response.result.get("error", "request failed"))
    return response.result


def ask_patiently(client: JsonRpcClient, request: Request, not_yet: str) -> Dict[str, Any]:
    """
    ask(), for a question about validated data that may not have reached
    this server yet. A public server can be a ledger behind the one that
    took a transaction. So the error code `not_yet`, and an answer that is
    not marked validated, are each asked again a few times before they are
    believed. The last answer is returned as it is: check its "validated".
    """
    for _ in range(LOOKUP_TRIES - 1):
        try:
            result = ask(client, request)
            if result.get("validated"):
                return result
        except LookupError as error:
            if str(error) != not_yet:
                raise
        time.sleep(LOOKUP_PAUSE)
    return ask(client, request)


def fetch_tx(client: JsonRpcClient, tx_hash: str) -> Dict[str, Any]:
    """
    Look a transaction up by its hash. Raises LookupError if the server does
    not have it. The result may still say "validated": false. Check it.
    """
    if not isinstance(tx_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", tx_hash):
        raise LookupError("not a transaction hash")
    return ask_patiently(client, Tx(transaction=tx_hash), "txnNotFound")


class LedgerOrderError(LookupError, ValueError):
    """
    A range of ledgers that ends before it starts. That can be a mistake of
    the caller. It can also be a server that is a ledger behind the one that
    gave the start. So it is both a ValueError and a LookupError.
    """


def account_history(client: JsonRpcClient, account: str, first: int, last: int, *,
                    newest_first: bool = False,
                    stop: Optional[Callable[[Dict[str, Any]], bool]] = None
                    ) -> List[Dict[str, Any]]:
    """
    Every validated transaction that touched an account in ledgers `first` to
    `last`, both included, oldest first. Failed ones (tec) are in it too.
    Each has the shape send() returns.

    newest_first  the other way round
    stop          a function of one entry. Reading ends at the first entry for
                  which it returns True, and that entry is the last in the
                  list. With newest_first, a way to find the latest match
                  without reading everything. If none matches, the list is
                  whole and its last entry is not a match, so check it.

    Raises LookupError if the server does not hold the whole range, so a
    short answer is never taken for a full one. `first` may be -1, for as far
    back as the server goes. Then nothing says what is missing, and you need
    another way to know the history is whole: see full_history().

    Raises LedgerOrderError, a LookupError and a ValueError, if `first` comes
    after `last`.
    """
    if type(first) is not int or type(last) is not int or last < 1 or not (
            first == -1 or first >= 1):
        raise ValueError("give a first and a last ledger index")
    if first > last:
        raise LedgerOrderError(f"ledger {first} comes after ledger {last}. A server that is a "
                               "ledger behind can cause this")
    missing = f"the server does not hold all of ledgers {first} to {last}"
    found: List[Dict[str, Any]] = []
    marker = None
    while True:
        try:
            page = ask_patiently(client, AccountTx(
                account=account, ledger_index_min=first, ledger_index_max=last,
                forward=not newest_first, marker=marker), "lgrIdxMalformed")
        except LookupError as error:
            if str(error) in ("lgrIdxMalformed", "lgrIdxsInvalid"):
                raise LookupError(f"{missing} ({error})") from None
            raise
        if (first != -1 and first < page["ledger_index_min"]) or page["ledger_index_max"] < last:
            raise LookupError(missing)
        if not page.get("validated") or not all(
                entry.get("validated") for entry in page["transactions"]):
            raise LookupError("account history not validated")
        for entry in page["transactions"]:
            found.append(entry)
            if stop is not None and stop(entry):
                return found
        marker = page.get("marker")
        if marker is None:
            return found


def _first_sequence(entry: Dict[str, Any], account: str) -> Optional[int]:
    """The sequence number an account started with, if this transaction created it."""
    for node in entry["meta"]["AffectedNodes"]:
        made = node.get("CreatedNode", {})
        if (made.get("LedgerEntryType") == "AccountRoot"
                and made["NewFields"].get("Account") == account):
            return made["NewFields"].get("Sequence")
    return None


def full_history(client: JsonRpcClient, account: str, last: int) -> List[Dict[str, Any]]:
    """
    Every transaction an account ever sent, up to ledger `last`, oldest
    first, with proof that none is missing. Failed ones (tec) are in it. So
    are those a delegate sent in the account's name: look for "Delegate".

    The proof: the first entry of the history created the account, and the
    sequence numbers of what it sent run without a gap from there to the
    account's next number in ledger `last`. LookupError if they do not.

    Two honest accounts fail this. One that ever made a Ticket, because
    Tickets use numbers out of turn. And one that was deleted, or deleted and
    made again. For those the answer is LookupError, never a short list.

    It shows a gap in what the server has. It is no defence against a server
    that lies about the account's next number as well.
    """
    if type(last) is not int:
        raise ValueError("last must be a ledger index: the proof is as of one ledger")
    history = account_history(client, account, -1, last)
    state = ask_patiently(client, AccountInfo(account=account, ledger_index=last), "lgrNotFound")
    if not state.get("validated"):
        raise LookupError("ledger not validated")
    sent = [entry for entry in history if entry["tx_json"]["Account"] == account]
    first = _first_sequence(history[0], account) if history else None
    if first is None:
        raise LookupError("the server does not show how the account began")
    numbers = sorted(entry["tx_json"].get("Sequence", 0) for entry in sent)
    if numbers != list(range(first, state["account_data"]["Sequence"])):
        raise LookupError("the server does not show every transaction the account sent, "
                          "or the account has used Tickets")
    return sent


def receipt(result: Dict[str, Any]) -> Dict[str, Any]:
    """The facts worth keeping from a transaction result. No keys, no signatures."""
    tx, closed = result["tx_json"], result["tx_json"].get("date")
    return {
        "hash": result["hash"],
        "account": tx["Account"],
        "type": tx["TransactionType"],
        "result": result.get("meta", {}).get("TransactionResult"),
        "validated": bool(result.get("validated")),
        "ledger_index": result.get("ledger_index"),
        "close_time": closed,
        "close_time_iso": None if closed is None else iso_time(closed),
        "fee_drops": int(tx["Fee"]),
    }


def tx_id(tx_json: Dict[str, Any]) -> str:
    """The ID the ledger gives a transaction: SHA-512Half of "TXN" 0x00 and its binary form."""
    blob = bytes.fromhex("54584E00" + encode(tx_json))
    return hashlib.sha512(blob).digest()[:32].hex().upper()


# --------------------------------------------------------------------- batch

class BatchNotApplied(RuntimeError):
    """
    A Batch was validated as tesSUCCESS but its inner transactions were not
    applied. `result` is the outer transaction's result, hash and all.
    """

    def __init__(self, message: str, result: Dict[str, Any]) -> None:
        super().__init__(message)
        self.result = result


def fill_batch(client: JsonRpcClient, batch: Batch, approvals: int, *,
               window: Optional[int] = None) -> Batch:
    """
    Fill in the fee and the sequence numbers of a Batch. `approvals` is how
    many accounts other than the Batch's own will approve it with
    sign_batch_v1_1(). The fee depends on that number.

    `window` makes the approvals expire: the Batch and every transaction in
    it get a LastLedgerSequence that many ledgers from now. Without it only
    the Batch itself has one. An approval does not cover that one, so the
    Batch's own account could change it and use the approval much later.
    """
    network_of(client)
    if window is None:
        return retry_connection(lambda: autofill(batch, client, signers_count=approvals))
    if type(window) is not int or window < 1:
        raise ValueError("window is a number of ledgers, at least 1")
    latest = ask_patiently(client, Ledger(ledger_index="validated"), "lgrNotFound")
    d = batch.to_dict()
    d["last_ledger_sequence"] = last = latest["ledger_index"] + window
    d = retry_connection(lambda: autofill(Batch.from_dict(d), client,
                                          signers_count=approvals)).to_dict()
    # xrpl-py will not fill in a Batch whose inner transactions have this field
    # already. The ledger takes it, so it goes in afterwards.
    for entry in d["raw_transactions"]:
        entry["raw_transaction"]["last_ledger_sequence"] = last
    return Batch.from_dict(d)


def sign_batch_v1_1(wallet: Wallet, batch: Batch) -> Batch:
    """
    Add one account's approval to a multi-account Batch (BatchV1_1 rules).

    xrpl-py 4.5.0 signs the older Batch payload, which the live amendment
    rejects. XLS-56 section 2.2.1.2.2 defines what is signed now:
      "BCH\\0" + outer Account + outer Sequence + outer Flags
      + number of inner transactions + each inner transaction ID
      + the signing account's own AccountID

    The approval covers every inner transaction in the Batch, so look at all
    of them before calling this. Single-key accounts only.

    The approval covers neither the fee nor the LastLedgerSequence of the
    Batch itself. It expires only if an inner transaction has a
    LastLedgerSequence of its own: see `window` in fill_batch().
    """
    seq = batch.sequence or batch.ticket_sequence or 0
    payload = bytes.fromhex("42434800")
    payload += addresscodec.decode_classic_address(batch.account)
    payload += int(seq).to_bytes(4, "big")
    payload += int(batch._flags_to_int() or 0).to_bytes(4, "big")
    payload += len(batch.raw_transactions).to_bytes(4, "big")
    for tx in batch.raw_transactions:
        payload += bytes.fromhex(tx.get_hash())
    payload += addresscodec.decode_classic_address(wallet.address)
    signer = BatchSigner(account=wallet.address, signing_pub_key=wallet.public_key,
                         txn_signature=keypairs.sign(payload, wallet.private_key))
    d = batch.to_dict()
    d["batch_signers"] = sorted(
        (batch.batch_signers or []) + [signer],
        key=lambda b: addresscodec.decode_classic_address(b.account))
    return Batch.from_dict(d)


def batch_inner(client: JsonRpcClient, outer: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    The inner transactions of a validated Batch, as the ledger recorded them.

    A Batch is reported as tesSUCCESS once the outer transaction has paid its
    fee, even if none of its inner transactions were applied. An inner
    transaction that was applied sits in the same ledger as a transaction of
    its own, and its metadata names the Batch in ParentBatchID.

    `outer` is the validated Batch result. Each inner transaction is looked
    up by the ID worked out from the Batch itself. LookupError is raised
    unless it is validated, successful, in the Batch's own ledger, and names
    this Batch as its parent. The parent check matters: an inner transaction
    can be byte for byte the same as one an earlier Batch applied, and a
    lookup by ID then finds the old one.
    """
    found = []
    for entry in outer["tx_json"]["RawTransactions"]:
        inner_id = tx_id(entry["RawTransaction"])
        try:
            inner = fetch_tx(client, inner_id)
        except LookupError as error:
            raise LookupError(f"inner transaction {inner_id} was not found ({error})") from None
        meta = inner.get("meta", {})
        if (not inner.get("validated") or meta.get("ParentBatchID") != outer["hash"]
                or inner.get("ledger_index") != outer["ledger_index"]):
            raise LookupError(f"inner transaction {inner_id} was not applied by this Batch")
        if meta.get("TransactionResult") != "tesSUCCESS":
            raise LookupError(f"inner transaction {inner_id} failed: "
                              f"{meta.get('TransactionResult')}")
        found.append(inner)
    return found


def batch_problem(outer: Dict[str, Any]) -> Optional[str]:
    """Why a result is not a good all-or-nothing Batch, seen from outside. None if it is."""
    tx, code = outer["tx_json"], outer.get("meta", {}).get("TransactionResult")
    if not outer.get("validated"):
        return "the transaction is not in a validated ledger"
    if tx["TransactionType"] != "Batch" or not tx.get("Flags", 0) & BatchFlag.TF_ALL_OR_NOTHING:
        return "the transaction is not an all-or-nothing Batch"
    if "Delegate" in tx:                # the ledger refuses a delegated Batch today; keep it so
        return "the Batch was sent by a delegate"
    if "Memos" in tx:                   # no party's approval covers a memo out here
        return "the Batch itself carries a memo"
    if code != "tesSUCCESS":
        return f"the Batch failed on the ledger ({code})"
    return None


def outer_problem(tx: Dict[str, Any]) -> Optional[str]:
    """
    Why the Batch itself, as ledger JSON, holds more than a plain co-sign
    needs. None if it does not. No party's approval covers what is out here.
    """
    # Ledger fields start with a capital. The rest, such as "date", the server adds.
    extra = sorted(name for name in tx if name[:1].isupper() and name not in OUTER_FIELDS)
    return "the Batch itself carries " + ", ".join(extra) if extra else None


def expiry_problem(client: Optional[JsonRpcClient], batch: Batch,
                   max_window: int) -> Optional[str]:
    """
    Why an approval of this Batch could be used too late. None if it could
    not. For a party to ask before sign_batch_v1_1().

    An approval covers the inner transactions, not the end of the Batch
    itself. So each inner transaction needs a LastLedgerSequence of its own.
    It must not have passed, or be more than `max_window` ledgers away. A
    server that is stuck or cannot answer is a reason too. With None for the
    client, only a missing end is found.
    """
    if type(max_window) is not int or max_window < 1:
        raise ValueError("max_window is a number of ledgers, at least 1")
    ends = [tx.last_ledger_sequence for tx in batch.raw_transactions]
    if None in ends:
        return (f"inner transaction {ends.index(None) + 1} has no LastLedgerSequence, so an "
                "approval would never expire")
    if client is None:
        return None
    try:
        latest, _ = validated_ledger(client)
    except LookupError as error:
        return f"the server could not say which ledger is the latest ({error})"
    if min(ends) <= latest:
        return f"it expired at ledger {min(ends)}, and the latest is {latest}"
    if max(ends) > latest + max_window:
        return (f"it expires at ledger {max(ends)}, {max(ends) - latest} from now, and "
                f"{max_window} is the most allowed")
    return None


def read_batch(client: JsonRpcClient, tx_hash: str, *, with_outer: bool = False
               ) -> Union[List[Dict[str, Any]], Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
    """
    The inner transactions of an all-or-nothing Batch, read back by its hash,
    each one checked by batch_inner(). For Batches that mix stamps with other
    transactions. What the inner transactions say is for the caller to check.

    Returns the list of inner transactions. With with_outer=True it returns
    two things, the Batch's own result and that list.

    Raises LookupError if the server does not have the Batch, or if the Batch
    applied nothing. Raises ValueError if it is not validated, not an
    all-or-nothing Batch, not tesSUCCESS, was sent by a delegate, or carries
    a memo or any other field of its own that outer_problem() refuses.
    """
    outer = fetch_tx(client, tx_hash)
    problem = batch_problem(outer) or outer_problem(outer["tx_json"])
    if problem is not None:
        raise ValueError(problem)
    inner = batch_inner(client, outer)
    return (outer, inner) if with_outer else inner


def send_batch(client: JsonRpcClient, batch: Batch, wallet: Wallet) -> Dict[str, Any]:
    """
    send() for an all-or-nothing Batch. The outer account signs, the Batch is
    submitted, and success is claimed only after every inner transaction has
    been found on the ledger under this Batch.

    Every other account in the Batch must already have added its approval
    with sign_batch_v1_1(). Returns the outer result, with the inner results
    under "inner". Raises BatchNotApplied if the Batch landed and did nothing.
    """
    if not batch.has_flag(BatchFlag.TF_ALL_OR_NOTHING):
        raise ValueError("send_batch() handles all-or-nothing Batches only")
    if wallet.address != batch.account:
        raise ValueError("the Batch must be signed by its own account, the one that pays the fee")
    result = send(client, sign(batch, wallet))
    try:
        result["inner"] = batch_inner(client, result)
    except LookupError as error:
        raise BatchNotApplied(f"Batch {result['hash']} was validated but applied nothing: "
                              f"{error}", result) from None
    return result


# --------------------------------------------------------------- credentials

def _with_ledger_names(tx: Transaction) -> Transaction:
    """The same transaction, of a class that writes CredentialIDs as the ledger spells it."""
    kind = type(tx)

    class Showing(kind):  # type: ignore[valid-type, misc]
        def to_xrpl(self) -> Dict[str, Any]:
            data = super().to_xrpl()
            if "CredentialIds" in data:
                data["CredentialIDs"] = data.pop("CredentialIds")
            return data

    return Showing(**{field.name: getattr(tx, field.name) for field in fields(tx) if field.init})


def sign_with_credentials(client: JsonRpcClient, tx: Transaction, wallet: Wallet) -> Transaction:
    """
    Fill in and sign a transaction that shows credentials: a Payment,
    EscrowFinish, PaymentChannelClaim or AccountDelete with credential_ids.
    Pass the answer to send() or expect_refusal() without a wallet.

    xrpl-py 4.5.0 writes the field as CredentialIds. The ledger's name is
    CredentialIDs, so signing one the usual way raises KeyError. Not for a
    transaction inside a Batch, or one with several signers.
    """
    network_of(client)
    filled = retry_connection(lambda: autofill(tx, client))
    # sign() hands back a plain transaction, so it needs the same treatment again.
    return _with_ledger_names(sign(_with_ledger_names(filled), wallet))


# ------------------------------------------------------------------- wallets

def _faucet_wallet(client: JsonRpcClient, tries: int = 5) -> Wallet:
    """One wallet funded by the faucet. The faucet is rate-limited, so back off and retry."""
    pause = 3.0
    for _ in range(tries - 1):
        try:
            return generate_faucet_wallet(client)
        except Exception:               # rate limits, timeouts and faucet errors all differ
            time.sleep(pause + random.uniform(0, pause))
            pause *= 2
    return generate_faucet_wallet(client)


def make_wallets(client: JsonRpcClient, n: int, xrp_each: float = 20) -> List[Wallet]:
    """
    n funded wallets for the price of one faucet call.

    The faucet is asked for one wallet, and that wallet pays `xrp_each` XRP
    to each of the others. If one faucet wallet cannot cover them all, a
    second is taken, and so on. A faucet wallet keeps what is left of the
    faucet's XRP, so it holds more than the rest. The first wallet in the
    list is always one of those.
    """
    _may_send(client)
    each = int(xrp_to_drops(xrp_each))
    if n < 1 or each < 2_000_000:
        raise ValueError("ask for at least one wallet and at least 2 XRP each")
    wallets: List[Wallet] = []
    while len(wallets) < n:
        funder = _faucet_wallet(client)
        wallets.append(funder)
        info = ask_patiently(client, AccountInfo(account=funder.address, ledger_index="validated"),
                             "actNotFound")
        balance = int(info["account_data"]["Balance"])
        if balance < each:
            raise ValueError(f"the faucet gives {balance / 1e6:g} XRP; xrp_each is too high")
        spare = balance - each - 1_000_000          # the funder keeps its own share and a margin
        for _ in range(min(n - len(wallets), spare // each)):
            wallet = Wallet.create()
            send(client, Payment(account=funder.address, destination=wallet.address,
                                 amount=str(each)), funder)
            wallets.append(wallet)
    return wallets


# ------------------------------------------------------------------- secrets

@dataclass
class Secret:
    """A PREIMAGE-SHA-256 crypto-condition pair. Whoever may release keeps `fulfillment`."""
    condition: str
    fulfillment: str


def new_secret() -> Secret:
    """A fresh condition for an escrow, and the fulfillment that releases it."""
    preimage = os.urandom(32)
    fulfillment = "A0228020" + preimage.hex().upper()
    condition = "A0258020" + hashlib.sha256(preimage).hexdigest().upper() + "810120"
    return Secret(condition=condition, fulfillment=fulfillment)


def fulfillment_from_ledger(client: JsonRpcClient, finish_tx_hash: str) -> str:
    """Read the fulfillment that an EscrowFinish made public."""
    return fetch_tx(client, finish_tx_hash)["tx_json"]["Fulfillment"]


# ------------------------------------------------------------------- results

def _is_seed(text: str) -> bool:
    try:
        addresscodec.decode_seed(text)
    except Exception:
        return False
    return True


def _refuse_secrets(data: Any, name: str = "") -> None:
    """
    Stop a results file from carrying a wallet, a seed or a private key. A
    last line of defence only: it knows seeds by their encoding, and private
    keys by their shape or by the name they are stored under. An Ed25519
    public key has the same shape, so it must be stored under a name such as
    "public_key".
    """
    if isinstance(data, Wallet):
        raise ValueError("a results file must not hold a wallet")
    if isinstance(data, dict):
        for key, value in data.items():
            _refuse_secrets(str(key))
            plain = re.sub(r"[^a-z]", "", str(key).lower())
            if plain.endswith(("seed", "secret", "privatekey", "secretkey", "mnemonic")):
                raise ValueError(f"a results file must not hold {key!r}")
            _refuse_secrets(value, plain)
    elif isinstance(data, (list, tuple)):
        for item in data:
            _refuse_secrets(item, name)
    elif isinstance(data, str):
        for word in re.findall(r"[0-9A-Za-z]+", data):
            if _is_seed(word):
                raise ValueError("a results file must not hold a seed")
            if re.fullmatch(r"(00|ED)[0-9A-F]{64}", word.upper()) and not (
                    word.upper().startswith("ED") and name.endswith(("publickey", "pubkey"))):
                raise ValueError("a results file must not hold a private key")


def save_result(name: str, data: Dict[str, Any]) -> str:
    """Write results/<name>.json at the top of the project and return its path."""
    _refuse_secrets(data)
    text = json.dumps(data, indent=2) + "\n"
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    folder = os.path.join(here, "results")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name + ".json")
    with open(path, "w") as f:
        f.write(text)
    return path


class Run:
    """
    A small recorder for an example run: what was sent, what was checked, and
    where to look it up. It keeps addresses and transaction hashes only.
    """

    def __init__(self, network: str = "testnet") -> None:
        self.network = network
        self.steps: List[Dict[str, Any]] = []
        self.checks: List[Dict[str, Any]] = []

    def step(self, name: str, result: Dict[str, Any]) -> Dict[str, Any]:
        """
        Record one validated transaction, with the result the ledger gave it.
        Takes a send() result or a receipt, and returns it.
        """
        r = result if "fee_drops" in result else receipt(result)
        self.steps.append({"step": name, "hash": r["hash"], "result": r["result"],
                           "fee_drops": r["fee_drops"], "ledger_index": r["ledger_index"]})
        return result

    def check(self, name: str, verdict: Any, expect: bool = True) -> None:
        """
        Record one verification and print it. `expect` says how it must come
        out: True for a pass, False for a refusal. Anything else stops the run.
        """
        if bool(verdict.ok) != expect:
            wanted = "pass" if expect else "be refused"
            raise SystemExit(f"FAILED: {name!r} should {wanted}, but: {verdict.reason}")
        print(f"  {'verified' if expect else 'refused '}  {name}: {verdict.reason}")
        self.checks.append({"check": name, "outcome": "verified" if expect else "refused",
                            "reason": verdict.reason})

    def refused(self, name: str, refusal: Refusal, code: str) -> None:
        """
        Record what expect_refusal() returned. Stops the run unless the code is
        exactly `code`. A tec refusal is recorded as a step too: it is on the
        ledger and cost its fee. The others left nothing to record.
        """
        if refusal.code != code:
            raise SystemExit(f"FAILED: {name!r} gave {refusal.code}, not {code}")
        if refusal.result is not None:
            self.step(name, refusal.result)
        where = "in no ledger, no fee" if refusal.result is None else "in a ledger, fee charged"
        print(f"  refused   {name}: {code} ({where})")
        self.checks.append({"check": name, "outcome": "refused", "reason": f"{code} ({where})"})

    def table(self) -> None:
        """Print the steps as a short table, and count the checks."""
        print(f"  {'step':36} {'fee':>5} {'ledger':>9}  transaction")
        for s in self.steps:
            print(f"  {s['step'][:36]:36} {s['fee_drops']:>5} {s['ledger_index']:>9}  {s['hash']}")
        fees = sum(s["fee_drops"] for s in self.steps)
        refused = sum(1 for c in self.checks if c["outcome"] == "refused")
        print(f"  {len(self.steps)} transactions, {fees} drops in fees; "
              f"{len(self.checks) - refused} checks verified, {refused} refused as they should be")

    def save(self, name: str, extra: Optional[Dict[str, Any]] = None) -> str:
        """Write results/<name>.json: the steps with explorer links, the checks, and `extra`."""
        extra = extra or {}
        if set(extra) & {"name", "network", "steps", "checks"}:
            raise ValueError("extra must not reuse the keys name, network, steps or checks")
        steps = [dict(s, link=explorer_url(s["hash"], self.network)) for s in self.steps]
        return save_result(name, {"name": name, "network": self.network, **extra,
                                  "steps": steps, "checks": self.checks})
