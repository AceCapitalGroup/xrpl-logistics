"""
Test tokens on trust lines, for feature modules that need a stand-in dollar.

A token here is a number one test account owes another. It is worth nothing.
The issuer is any wallet. A holder opens a trust line to it, and the issuer
pays tokens out over that line.

  issue_test_token     get an issuer ready, before any trust line exists
  trust, pay_token     open a line, send tokens
  amount, balance      write an amount, read a balance
  create_token_escrow, finish_token_escrow, cancel_token_escrow
                       lock tokens until a time or a code

Values are strings, integers or Decimals. Floats are refused, as in record.py.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Sequence, Union

from xrpl.clients import JsonRpcClient
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.models.requests import AccountInfo, LedgerEntry
from xrpl.models.requests.ledger_entry import RippleState
from xrpl.models.transactions import (AccountSet, AccountSetAsfFlag, EscrowCancel, EscrowCreate,
                                      EscrowFinish, Memo, Payment, TrustSet)
from xrpl.wallet import Wallet

from .net import ask_patiently, send

Value = Union[str, int, Decimal]

# RLUSD on testnet, as read on 2026-12-26. A code longer than three letters is
# written as 40 hex characters: this one is "RLUSD" and zeros. Check the
# issuer's address against its own published list before you use it.
RLUSD = "524C555344000000000000000000000000000000"
RLUSD_TESTNET_ISSUER = "rpcFL7MzZvGYFCihoUx9nrhhgAp4nSDdvG"
LSF_ALLOW_LOCKING = 0x40000000          # the issuer lets its token be held in an escrow
LSF_ALLOW_CLAWBACK = 0x80000000         # the issuer can take its token back from a holder


def currency_name(currency: str) -> str:
    """A currency code as people write it: "USD" as it is, the 40-character form as its text."""
    if len(currency) != 40:
        return currency
    try:
        text = bytes.fromhex(currency).rstrip(b"\x00").decode("ascii")
    except ValueError:
        return currency
    return text if text.isalnum() else currency


def issuer_rules(client: JsonRpcClient, issuer_address: str) -> Dict[str, bool]:
    """
    What an issuer has switched on, read from the ledger: `locking`, without
    which a lock (an escrow) of its token is refused, and `clawback`, with
    which it can take the token back from a holder. Read it before you lock:
    an issuer can turn locking on at any time, and you find out the hard way
    otherwise.
    """
    flags = ask_patiently(client, AccountInfo(account=issuer_address, ledger_index="validated"),
                          "actNotFound")["account_data"].get("Flags", 0)
    return {"locking": bool(flags & LSF_ALLOW_LOCKING),
            "clawback": bool(flags & LSF_ALLOW_CLAWBACK)}


def amount(issuer_address: str, currency: str, value: Value) -> IssuedCurrencyAmount:
    """An amount of a token, as xrpl-py wants it. ValueError for a float or a negative value."""
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("a token value is a string, an integer or a Decimal, never a float")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{value!r} is not a number") from None
    if not number.is_finite() or number < 0:
        raise ValueError("a token value must be zero or more")
    return IssuedCurrencyAmount(issuer=issuer_address, currency=currency,
                                value=format(number, "f"))


def issue_test_token(client: JsonRpcClient, issuer: Wallet, allow_locking: bool = True,
                     clawback: bool = False) -> List[Dict[str, Any]]:
    """
    Get an account ready to issue a token. Call it before any trust line exists.

    Always sets Default Ripple, so holders can pay each other.
    allow_locking  sets Allow Trust Line Locking. Without it the token cannot
                   be put in an escrow.
    clawback       sets Allow Clawback. The ledger refuses it once the account
                   owns anything, a trust line included, and it cannot be undone.

    Returns the results, one for each setting. Each is one transaction.
    """
    flags = [AccountSetAsfFlag.ASF_ALLOW_TRUSTLINE_CLAWBACK] if clawback else []
    flags.append(AccountSetAsfFlag.ASF_DEFAULT_RIPPLE)
    if allow_locking:
        flags.append(AccountSetAsfFlag.ASF_ALLOW_TRUSTLINE_LOCKING)
    return [send(client, AccountSet(account=issuer.address, set_flag=flag), issuer)
            for flag in flags]


def trust(client: JsonRpcClient, holder: Wallet, issuer_address: str, currency: str,
          limit: Value = "1000000") -> Dict[str, Any]:
    """Open a trust line, so the holder can hold up to `limit` of the token."""
    return send(client, TrustSet(account=holder.address,
                                 limit_amount=amount(issuer_address, currency, limit)), holder)


def pay_token(client: JsonRpcClient, sender: Wallet, destination: str, issuer_address: str,
              currency: str, value: Value) -> Dict[str, Any]:
    """Send tokens. When the sender is the issuer, this is what creates them."""
    return send(client, Payment(account=sender.address, destination=destination,
                                amount=amount(issuer_address, currency, value)), sender)


def balance(client: JsonRpcClient, account: str, issuer_address: str, currency: str,
            ledger_index: Union[int, str] = "validated") -> Decimal:
    """
    What an account holds of a token. Zero if it has no trust line. Tokens
    locked in an escrow are not counted.

    A public server can be a ledger behind. To see the effect of a
    transaction for certain, pass its ledger_index.
    """
    request = LedgerEntry(ledger_index=ledger_index, ripple_state=RippleState(
        accounts=[account, issuer_address], currency=currency))
    try:
        result = ask_patiently(client, request, "lgrNotFound")
    except LookupError as error:
        if str(error) != "entryNotFound":
            raise
        return Decimal(0)
    if not result.get("validated"):
        raise LookupError("ledger not validated")
    line = result["node"]               # its balance is written from the low account's side
    held = Decimal(line["Balance"]["value"])
    return held if line["LowLimit"]["issuer"] == account else -held


def create_token_escrow(client: JsonRpcClient, sender: Wallet, destination: str,
                        issuer_address: str, currency: str, value: Value, cancel_after: int,
                        condition: Optional[str] = None,
                        finish_after: Optional[int] = None,
                        memos: Optional[Sequence[Memo]] = None) -> Dict[str, Any]:
    """
    Lock tokens for a destination. Times are Ripple seconds.

    It opens with the fulfillment of `condition` (see net.new_secret), or once
    `finish_after` has passed, or needs both if both are given. The ledger
    wants a `cancel_after` on every token escrow. The issuer cannot be the
    sender. Keep result["tx_json"]["Sequence"]: finish and cancel need it.

    `memos` go on the same transaction. One from stamp.build_memo() ties the
    money to a record.
    """
    if condition is None and finish_after is None:
        raise ValueError("an escrow needs a condition, a finish_after, or both")
    return send(client, EscrowCreate(
        account=sender.address, destination=destination,
        amount=amount(issuer_address, currency, value), cancel_after=cancel_after,
        condition=condition, finish_after=finish_after,
        memos=list(memos) if memos else None), sender)


def finish_token_escrow(client: JsonRpcClient, wallet: Wallet, owner: str, sequence: int,
                        condition: Optional[str] = None,
                        fulfillment: Optional[str] = None) -> Dict[str, Any]:
    """Release an escrow to its destination. One with a condition needs both optional values."""
    return send(client, EscrowFinish(account=wallet.address, owner=owner, offer_sequence=sequence,
                                     condition=condition, fulfillment=fulfillment), wallet)


def cancel_token_escrow(client: JsonRpcClient, wallet: Wallet, owner: str,
                        sequence: int) -> Dict[str, Any]:
    """Return the tokens to their owner. Anyone may, once cancel_after has passed."""
    return send(client, EscrowCancel(account=wallet.address, owner=owner,
                                     offer_sequence=sequence), wallet)
