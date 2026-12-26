"""
A diesel price feed, a fuel surcharge worked out from it, and a fuel advance
that can only be spent where the issuer allows.

The price feed
--------------
A publisher account posts a weekly price with OracleSet. The ledger keeps the
latest price in one object, and every older one in its history.

    Feed                     which publisher, which object, which price series
    post_price               the publisher posts a week's price
    read_price               the price as one ledger held it. Judges nothing
    verify_price             the same, and refuses one that is too old

The surcharge
-------------
Broker and carrier agree a schedule: so many cents a mile for every so many
cents of diesel above a base price. It is one field of the rate confirmation
packet, and it names the feed. The price that counts is the one the ledger
held when dock and driver co-signed the pickup, so neither side picks it.

    Schedule                 the terms, and the field they are written in
    cents_per_mile, surcharge   the arithmetic, in Decimal
    check_rate_confirmation  each side's look before it co-signs
    Load, verify_surcharge   recompute a billed surcharge from shared facts

The fuel advance
----------------
A token (an MPT) made for one load. The issuer must approve every holder, can
lock a balance and can take it back. It is a test token, worth nothing.

    Advance                  what was agreed: who, where, how much, which load
    issue_advance, opt_in, approve_holder, fuel_payment, lock_holder, claw_back
    held, outstanding        balances
    verify_advance           the driver's and the truck stop's look at the token
    verify_fuel_payment      the truck stop's check that it was paid
    verify_settlement        what was spent, what came back, nothing left over

Amounts and prices are strings such as "412.50". Floats are refused.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from xrpl.clients import JsonRpcClient
from xrpl.core.addresscodec import decode_classic_address, is_valid_classic_address
from xrpl.models.amounts import MPTAmount
from xrpl.models.requests import LedgerEntry
from xrpl.models.requests.ledger_entry import MPToken, Oracle
from xrpl.models.transactions import (Clawback, Memo, MPTokenAuthorize, MPTokenIssuanceCreate,
                                      MPTokenIssuanceCreateFlag, MPTokenIssuanceSet,
                                      MPTokenIssuanceSetFlag, OracleSet, Payment)
from xrpl.models.transactions.oracle_set import PriceData
from xrpl.utils import str_to_hex
from xrpl.wallet import Wallet

from .handoff import verify_cosign_batch
from .net import (RIPPLE_EPOCH, account_history, ask_patiently, fetch_tx, full_history,
                  ledger_time, send, validated_ledger)
from .record import Verdict, hex32, verify_disclosure
from .stamp import (PLAIN_FIELDS, PLAIN_FLAGS, build_memo, check_ref, parse_memo,
                    verify_stamp)

DAY = 86400
RATE_KIND = "tender"            # the co-signed rate confirmation, the same kind as in tender.py
PICKUP_KIND = "pickup"
ADVANCE_KIND = "fuel-advance"   # the memo on the token's own creation
PURCHASE_KIND = "fuel-purchase"         # the memo on a payment to the truck stop

PROVIDER = "SYNTHETIC TEST PRICES"      # on the ledger, for whoever finds the feed
URI_PREFIX = "urn:example:synthetic-diesel:"
PRICE_PLACES = 3                # diesel is quoted to a tenth of a cent
MAX_PRICE = 100                 # dollars a gallon. Above this the feed is broken
MONEY = Context(prec=28, rounding=ROUND_HALF_UP)        # never the caller's own settings

# How a schedule is read, in words. It is part of the field both sides sign.
RULE = ("whole steps above the base, rounded down; nothing at or below the base; "
        "the price the feed held in the ledger of the pickup co-sign; "
        "the total rounded half up to a cent")

ADVANCE_FLAGS = int(MPTokenIssuanceCreateFlag.TF_MPT_CAN_LOCK
                    | MPTokenIssuanceCreateFlag.TF_MPT_REQUIRE_AUTH
                    | MPTokenIssuanceCreateFlag.TF_MPT_CAN_TRANSFER
                    | MPTokenIssuanceCreateFlag.TF_MPT_CAN_CLAWBACK)
LOCKED, APPROVED = 0x1, 0x2     # flags on a holder's balance. LOCKED is also one on the token
# Everything a plain advance has on the ledger. Any other field, such as a fee, is refused.
ISSUANCE_FIELDS = {"LedgerEntryType", "Flags", "Issuer", "Sequence", "AssetScale", "MaximumAmount",
                   "OutstandingAmount", "OwnerNode", "PreviousTxnID", "PreviousTxnLgrSeq"}


def _decimal(text: Any, places: int, name: str) -> Decimal:
    """A plain decimal string as a Decimal. ValueError for a float, a sign or more places."""
    if not isinstance(text, str) or not re.fullmatch(
            r"[0-9]{1,6}(\.[0-9]{1,%d})?" % places, text):
        raise ValueError(f"{name} must be a string such as \"4.25\", with at most {places} "
                         "decimal places")
    return Decimal(text)


def _need_address(value: Any, name: str) -> None:
    if not isinstance(value, str) or not is_valid_classic_address(value):
        raise ValueError(f"{name} is not an address")


def _entry(client: JsonRpcClient, ledger_index: Union[int, str],
           **which: Any) -> Optional[Dict[str, Any]]:
    """One entry of a validated ledger, or None if there is none."""
    try:
        result = ask_patiently(client, LedgerEntry(ledger_index=ledger_index, **which),
                               "lgrNotFound")
    except LookupError as error:
        if str(error) != "entryNotFound":
            raise
        return None
    if not result.get("validated"):
        raise LookupError("ledger not validated")
    return result["node"]


# ------------------------------------------------------------ the price feed

@dataclass(frozen=True)
class Feed:
    """
    One price series: the account that posts it, the number of its feed
    object, and the name of the series, such as "DIESEL-US". A region is a
    series of its own. The price is in US dollars a gallon.
    """
    publisher: str
    document: int
    series: str

    def __post_init__(self) -> None:
        _need_address(self.publisher, "publisher")
        if type(self.document) is not int or not 0 <= self.document < 2 ** 32:
            raise ValueError("document is a whole number from 0 to 2**32 - 1")
        if not isinstance(self.series, str) or not re.fullmatch(r"[A-Z0-9-]{4,20}", self.series):
            raise ValueError("series is 4 to 20 characters from A-Z 0-9 -")

    @property
    def asset(self) -> str:
        """The series as the ledger writes it: 20 bytes, in hex."""
        return str_to_hex(self.series).upper().ljust(40, "0")


def _week_start(week: Any) -> int:
    """A date such as "2026-12-21" as Ripple seconds, at 00:00 UTC."""
    if not isinstance(week, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", week):
        raise ValueError("a week is written as the date it starts, such as 2026-12-21")
    start = datetime.strptime(week, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(start.timestamp()) - RIPPLE_EPOCH


def post_price(client: JsonRpcClient, publisher: Wallet, feed: Feed, price: str,
               week: str) -> Dict[str, Any]:
    """
    Post the price for the week that starts on `week`, such as "2026-12-21".

    The ledger takes only a time within 300 seconds of its own, so a price
    cannot be backdated. The week goes in the URI, every time: an update
    without one would leave last week's date beside this week's price.
    """
    if publisher.address != feed.publisher:
        raise ValueError("only the feed's publisher can post to it")
    _week_start(week)
    scaled = int(_decimal(price, PRICE_PLACES, "price") * 10 ** PRICE_PLACES)
    return send(client, OracleSet(
        account=feed.publisher, oracle_document_id=feed.document,
        provider=str_to_hex(PROVIDER), asset_class=str_to_hex("fuel"),
        uri=str_to_hex(URI_PREFIX + feed.series + ":" + week),
        last_update_time=ledger_time(client) + RIPPLE_EPOCH,
        price_data_series=[PriceData(base_asset=feed.asset, quote_asset="USD",
                                     asset_price=scaled, scale=PRICE_PLACES)]), publisher)


def read_price(client: JsonRpcClient, feed: Feed, ledger_index: int) -> Dict[str, Any]:
    """
    The price as the feed held it at the end of one ledger. It may be old:
    use verify_price() to judge that. Returns

      price     a Decimal, dollars a gallon
      week      the date its week starts, as the publisher labelled it
      posted    when it was posted, in Ripple seconds
      posting   the hash of the transaction that posted it

    LookupError if the publisher had no such feed then, or the server does
    not hold that ledger. ValueError if the feed cannot be read as a price.
    """
    node = _entry(client, ledger_index, oracle=Oracle(
        account=feed.publisher, oracle_document_id=feed.document))
    if node is None:
        raise LookupError(f"{feed.publisher} had no feed {feed.document} in ledger "
                          f"{ledger_index}")
    if node["Owner"] != feed.publisher:
        raise ValueError(f"the feed belongs to {node['Owner']}")
    found = [entry["PriceData"] for entry in node["PriceDataSeries"]
             if (entry["PriceData"]["BaseAsset"], entry["PriceData"]["QuoteAsset"])
             == (feed.asset, "USD")]
    # An update that leaves a series out keeps its name and drops its price.
    if not found or "AssetPrice" not in found[0]:
        raise ValueError(f"the feed has no current price for {feed.series}")
    # The ledger writes the price in hex: "1086" at scale 3 is 4.230, not 1.086.
    price = Decimal(int(found[0]["AssetPrice"], 16)).scaleb(-found[0].get("Scale", 0), MONEY)
    if not 0 < price < MAX_PRICE:
        raise ValueError(f"{price} is not a price for a gallon of diesel")
    label = bytes.fromhex(node.get("URI", "")).decode("utf-8")
    named = URI_PREFIX + feed.series + ":"
    if not label.startswith(named):
        raise ValueError("the feed does not say which week the price is for")
    week = label[len(named):]                   # the date and nothing else
    _week_start(week)
    return {"price": price, "week": week, "posted": node["LastUpdateTime"] - RIPPLE_EPOCH,
            "posting": node["PreviousTxnID"]}


def _age_problem(found: Dict[str, Any], closed: int, max_age: int) -> Optional[str]:
    """Why a price is too old, or oddly dated, for a ledger that closed then. None if it is fine."""
    age, week_age = closed - found["posted"], closed - _week_start(found["week"])
    if age > max_age:
        return f"stale: posted {age} seconds before that ledger, and {max_age} is the most allowed"
    if week_age > max_age:
        return (f"stale: the price is for the week of {found['week']}, which began {week_age} "
                f"seconds before that ledger, and {max_age} is the most allowed")
    if _week_start(found["week"]) > found["posted"]:
        return f"the week of {found['week']} had not begun when the price was posted"
    return None


def verify_price(client: JsonRpcClient, feed: Feed, max_age: int,
                 ledger_index: Optional[int] = None) -> Verdict:
    """
    The price in the feed named, refused if it is more than `max_age` seconds
    old. Both the posting and the start of the week it is for must be that
    recent, judged by the ledger's clock.

    ledger_index  the ledger to look in. The latest one if left out, and then
                  a server that is stuck is refused too.

    `details` holds what read_price() returns, plus `ledger_index`. A pass
    means this publisher said so then. It does not mean the price is right.
    """
    if type(max_age) is not int or max_age < 1:
        raise ValueError("max_age is a number of seconds, at least 1")
    try:
        if ledger_index is None:
            ledger_index, closed = validated_ledger(client)
        else:
            closed = ledger_time(client, ledger_index)
        found = dict(read_price(client, feed, ledger_index), ledger_index=ledger_index)
    except (LookupError, ValueError) as error:
        return Verdict(False, f"no usable price: {error}")
    problem = _age_problem(found, closed, max_age)
    if problem is not None:
        return Verdict(False, problem, found)
    return Verdict(True, f"{feed.series} was {found['price']} USD a gallon in ledger "
                         f"{ledger_index}, for the week of {found['week']}", found)


# ------------------------------------------------------------- the surcharge

@dataclass(frozen=True)
class Schedule:
    """
    Surcharge terms. Every full `step` of diesel above `base` adds
    `cents_per_step` cents to each mile. All three are strings. RULE has the
    fine print. A price more than `max_age_days` old does not count.
    """
    feed: Feed
    base: str
    step: str
    cents_per_step: str
    max_age_days: int

    def __post_init__(self) -> None:
        if not isinstance(self.feed, Feed):
            raise ValueError("feed must be a Feed")
        _decimal(self.base, PRICE_PLACES, "base")
        if not _decimal(self.step, PRICE_PLACES, "step") or not _decimal(
                self.cents_per_step, PRICE_PLACES, "cents_per_step"):
            raise ValueError("step and cents_per_step must be more than zero")
        if type(self.max_age_days) is not int or not 1 <= self.max_age_days <= 366:
            raise ValueError("max_age_days is a whole number from 1 to 366")

    def to_field(self) -> Dict[str, Any]:
        """The schedule as one field of a rate confirmation packet."""
        return dict(asdict(self), rule=RULE)

    @classmethod
    def from_field(cls, value: Any) -> "Schedule":
        """Read that field back. ValueError unless it is exactly what to_field() writes."""
        names = {item.name for item in fields(cls)} | {"rule"}
        if not isinstance(value, dict) or set(value) != names:
            raise ValueError("a schedule has exactly these parts: " + ", ".join(sorted(names)))
        if value["rule"] != RULE:
            raise ValueError("the schedule is to be read by another rule than this module's")
        feed = value["feed"]
        if not isinstance(feed, dict) or set(feed) != {item.name for item in fields(Feed)}:
            raise ValueError("a feed has a publisher, a document and a series")
        terms = {name: value[name] for name in names - {"feed", "rule"}}
        return cls(feed=Feed(**feed), **terms)


def cents_per_mile(schedule: Schedule, price: Decimal) -> Decimal:
    """The surcharge for one mile, in cents, at a diesel price in dollars a gallon."""
    if not isinstance(price, Decimal) or not price.is_finite() or not 0 < price < MAX_PRICE:
        raise ValueError("the price must be a Decimal, in dollars a gallon")
    with localcontext(MONEY):
        above = price - Decimal(schedule.base)
        if above <= 0:
            return Decimal(0)
        return above // Decimal(schedule.step) * Decimal(schedule.cents_per_step)


def _check_miles(miles: Any) -> int:
    if type(miles) is not int or not 1 <= miles <= 99999:
        raise ValueError("miles must be a whole number, at least 1")
    return miles


def surcharge(schedule: Schedule, price: Decimal, miles: int) -> Decimal:
    """The surcharge for a load, in dollars, to the cent."""
    _check_miles(miles)
    with localcontext(MONEY):
        return (cents_per_mile(schedule, price) * miles / 100).quantize(Decimal("0.01"))


def check_rate_confirmation(root: Union[str, bytes], disclosure: Dict[str, Any],
                            feed: Feed) -> Verdict:
    """
    Look at the fields `fuel_schedule` and `miles` of a rate confirmation:
    shown against its root, readable, and naming the feed you expect.

    For broker and carrier before they co-sign. Each should also rebuild the
    root from the whole packet first. It needs no network. `details` holds
    the `schedule` and the `miles`.
    """
    shown = verify_disclosure(root, disclosure)
    if not shown:
        return shown
    values = shown.details["fields"]
    try:
        schedule = Schedule.from_field(values.get("fuel_schedule"))
        miles = _check_miles(values.get("miles"))
    except ValueError as error:
        return Verdict(False, f"unreadable terms: {error}")
    if schedule.feed != feed:
        return Verdict(False, f"the schedule uses {schedule.feed.series}, feed "
                              f"{schedule.feed.document} of {schedule.feed.publisher}, "
                              f"not {feed.series}, feed {feed.document} of {feed.publisher}")
    return Verdict(True, f"{schedule.cents_per_step} cents a mile for each {schedule.step} above "
                         f"{schedule.base}, {miles} miles", {"schedule": schedule, "miles": miles})


@dataclass(frozen=True)
class Load:
    """One load: the root of its rate confirmation, its public label, and who signs."""
    root: str
    ref: str
    broker: str
    carrier: str
    dock: str
    driver: str

    def __post_init__(self) -> None:
        hex32(self.root)
        if check_ref(self.ref) is None:
            raise ValueError("a load needs a ref")
        for name in ("broker", "carrier", "dock", "driver"):
            _need_address(getattr(self, name), name)


def _cosigned(client: JsonRpcClient, load: Load, tx_hash: str, kind: str,
              accounts: Sequence[str]) -> int:
    """The ledger of a co-sign of this load by exactly these accounts. ValueError if it is not."""
    signed = verify_cosign_batch(client, tx_hash, load.root, accounts, expected_kind=kind,
                                 expected_ref=load.ref, exact_accounts=True)
    if not signed:
        raise ValueError(f"the {kind} co-sign: {signed.reason}")
    return signed.details["ledger_index"]


def _earlier_pickup(client: JsonRpcClient, load: Load, pickup_tx: str, last: int) -> Optional[str]:
    """
    Another pickup record of this load, up to ledger `last`, that the dock or
    the driver sent. Both are searched, because the same dock could have
    signed first with another driver. The root alone says it is this load: a
    first record with another ref, or none, counts. It reads everything each
    account ever sent, or raises LookupError. Anything sent by a delegate, or
    that failed, is not the account's word.
    """
    for account in (load.dock, load.driver):
        for entry in full_history(client, account, last):
            tx, meta = entry["tx_json"], entry["meta"]
            if ("Delegate" in tx or meta["TransactionResult"] != "tesSUCCESS"
                    or meta.get("ParentBatchID") == pickup_tx.upper()):
                continue
            try:
                memo = parse_memo(tx)
            except ValueError:
                continue
            if (memo["kind"], memo["root"]) == (PICKUP_KIND, hex32(load.root)):
                return f"{account} had already signed this pickup, in {entry['hash']}"
    return None


def verify_surcharge(client: JsonRpcClient, load: Load, disclosure: Dict[str, Any], feed: Feed,
                     agreed_tx: str, pickup_tx: str, billed: str) -> Verdict:
    """
    Recompute a billed fuel surcharge from facts both sides already have.

    disclosure  the fields `fuel_schedule` and `miles` of the packet behind load.root
    feed        the feed you expect the schedule to name
    agreed_tx   broker and carrier co-signed the rate confirmation (kind "tender")
    pickup_tx   dock and driver co-signed the pickup of the same record
    billed      the amount on the invoice, in dollars, such as "124.00"

    The price is the one the feed held in the pickup's ledger, whatever it
    says today. A second pickup record is refused if there is an earlier one:
    signing again in a dearer week must not change the price. The server must
    hold the pickup's ledger and the whole history of dock and driver.

    `details` holds what verify_price() found, plus `cents_per_mile` and `amount`.
    """
    terms = check_rate_confirmation(load.root, disclosure, feed)
    if not terms:
        return terms
    schedule, miles = terms.details["schedule"], terms.details["miles"]
    try:
        claimed = _decimal(billed, 2, "the billed amount")
        agreed = _cosigned(client, load, agreed_tx, RATE_KIND, [load.broker, load.carrier])
        ledger = _cosigned(client, load, pickup_tx, PICKUP_KIND, [load.dock, load.driver])
        if agreed > ledger:
            return Verdict(False, "the rate confirmation was co-signed after the pickup")
        earlier = _earlier_pickup(client, load, pickup_tx, ledger)
    except (LookupError, ValueError) as error:
        return Verdict(False, str(error))
    if earlier is not None:
        return Verdict(False, earlier)
    price = verify_price(client, feed, schedule.max_age_days * DAY, ledger)
    if not price:
        return price
    found = price.details["price"]
    amount = surcharge(schedule, found, miles)
    facts = dict(price.details, amount=amount, cents_per_mile=cents_per_mile(schedule, found))
    working = f"{facts['cents_per_mile']} cents x {miles} miles at {found} a gallon is {amount}"
    if amount != claimed:
        return Verdict(False, f"billed {billed}, but {working}", facts)
    return Verdict(True, working, facts)


# ---------------------------------------------------------- the fuel advance

def units(value: str) -> int:
    """Dollars such as "412.50" as whole cents, the token's smallest unit. More than zero."""
    cents = int(_decimal(value, 2, "an amount") * 100)
    if not cents:
        raise ValueError("an amount must be more than zero")
    return cents


def _dollars(cents: int) -> Decimal:
    return Decimal(cents).scaleb(-2, MONEY)


@dataclass(frozen=True)
class Advance:
    """
    One fuel advance as agreed: who issues it, which driver may spend it, at
    which truck stop, how much in dollars, and the load it is for.
    """
    issuer: str
    driver: str
    station: str
    value: str
    root: str
    ref: str

    def __post_init__(self) -> None:
        for name in ("issuer", "driver", "station"):
            _need_address(getattr(self, name), name)
        if len({self.issuer, self.driver, self.station}) != 3:
            raise ValueError("issuer, driver and station are three different accounts")
        units(self.value)
        hex32(self.root)
        if check_ref(self.ref) is None:
            raise ValueError("an advance needs a ref")


def issuance_id(tx_json: Dict[str, Any]) -> str:
    """The ID of the token that a MPTokenIssuanceCreate made: its sequence number and issuer."""
    number = tx_json.get("Sequence") or tx_json["TicketSequence"]
    return f"{number:08X}" + decode_classic_address(tx_json["Account"]).hex().upper()


def issue_advance(client: JsonRpcClient, issuer: Wallet, advance: Advance) -> Dict[str, Any]:
    """
    Make the token for one advance. One token for each load, so that approval
    for one load is never approval for another. The memo ties it to the load.
    Nobody holds any of it yet. issuance_id(result["tx_json"]) is its ID.
    """
    return send(client, MPTokenIssuanceCreate(
        account=issuer.address, asset_scale=2, maximum_amount=str(units(advance.value)),
        flags=ADVANCE_FLAGS, memos=[build_memo(advance.root, ADVANCE_KIND, advance.ref)]), issuer)


def opt_in(client: JsonRpcClient, holder: Wallet, token: str) -> Dict[str, Any]:
    """The holder agrees to hold the token. It still needs the issuer's approval."""
    return send(client, MPTokenAuthorize(account=holder.address, mptoken_issuance_id=token),
                holder)


def approve_holder(client: JsonRpcClient, issuer: Wallet, token: str,
                   holder: str) -> Dict[str, Any]:
    """The issuer lets an account that opted in hold the token."""
    return send(client, MPTokenAuthorize(account=issuer.address, mptoken_issuance_id=token,
                                         holder=holder), issuer)


def fuel_payment(sender: str, destination: str, token: str, value: str,
                 memos: Optional[Sequence[Memo]] = None) -> Payment:
    """
    A payment of the token, for net.send(). From the issuer it pays out the
    advance, from the driver it buys fuel, and to the issuer it redeems. A
    purchase carries build_memo(fuel invoice root, PURCHASE_KIND, ref).
    """
    return Payment(account=sender, destination=destination, memos=list(memos) if memos else None,
                   amount=MPTAmount(mpt_issuance_id=token, value=str(units(value))))


def lock_holder(client: JsonRpcClient, issuer: Wallet, token: str, holder: str) -> Dict[str, Any]:
    """
    Stop one holder from paying or being paid by other holders, as when a
    card is reported lost. The holder can still send the token back to the
    issuer, so never pay cash to a locked holder for tokens it returns.
    """
    return send(client, MPTokenIssuanceSet(
        account=issuer.address, mptoken_issuance_id=token, holder=holder,
        flags=int(MPTokenIssuanceSetFlag.TF_MPT_LOCK)), issuer)


def claw_back(client: JsonRpcClient, issuer: Wallet, token: str, holder: str,
              value: str) -> Dict[str, Any]:
    """
    Take tokens back from a holder. If it holds less than `value`, the ledger
    takes what there is and calls it a success. The amount in the transaction
    is what was asked for, not what was taken: see verify_settlement().
    """
    return send(client, Clawback(account=issuer.address, holder=holder, amount=MPTAmount(
        mpt_issuance_id=token, value=str(units(value)))), issuer)


def held(client: JsonRpcClient, account: str, token: str,
         ledger_index: Union[int, str] = "validated") -> Decimal:
    """What an account holds of the token, in dollars. Zero if it never opted in."""
    node = _entry(client, ledger_index, mptoken=MPToken(mpt_issuance_id=token, account=account))
    return _dollars(int((node or {}).get("MPTAmount", 0)))


def outstanding(client: JsonRpcClient, token: str,
                ledger_index: Union[int, str] = "validated") -> Decimal:
    """How much of the token is held by anyone but the issuer. LookupError if it is destroyed."""
    node = _entry(client, ledger_index, mpt_issuance=token)
    if node is None:
        raise LookupError("there is no such token in that ledger")
    return _dollars(int(node["OutstandingAmount"]))


def _created(client: JsonRpcClient, create_tx: str, advance: Advance) -> Tuple[str, int]:
    """
    The token ID and the ledger of the transaction that made this advance.
    ValueError unless the issuer itself made it, for this load, as a plain
    advance of this size. That is read from the transaction, because at
    settlement the token may be gone.
    """
    made = verify_stamp(client, create_tx, advance.root, advance.issuer,
                        expected_kind=ADVANCE_KIND, expected_ref=advance.ref, any_type=True)
    if not made:
        raise ValueError(f"the token: {made.reason}")
    if made.details["type"] != "MPTokenIssuanceCreate":
        raise ValueError(f"a {made.details['type']} does not make a token")
    tx = fetch_tx(client, create_tx)["tx_json"]
    asked = {name: tx[name] for name in set(tx) - PLAIN_FIELDS}
    problem = _token_problem(dict(asked, Flags=tx.get("Flags", 0) & ~PLAIN_FLAGS), advance)
    if problem is not None:
        raise ValueError(problem)
    return issuance_id(tx), made.details["ledger_index"]


def _token_problem(node: Optional[Dict[str, Any]], advance: Advance) -> Optional[str]:
    """Why a token, as the ledger holds it, is not a plain advance of this size. None if it is."""
    if node is None:
        return "the token is gone"
    # Ledger fields start with a capital. The rest the server adds.
    extra = sorted(name for name in node if name[:1].isupper() and name not in ISSUANCE_FIELDS)
    if extra:
        return "the token also has " + ", ".join(extra)
    if node["Flags"] == ADVANCE_FLAGS | LOCKED:
        return "the issuer has locked the whole token"
    if node["Flags"] != ADVANCE_FLAGS:
        return f"the token's flags are {node['Flags']}, not {ADVANCE_FLAGS}"
    if (node.get("AssetScale"), node.get("MaximumAmount")) != (2, str(units(advance.value))):
        return f"the token is not capped at {advance.value} dollars"
    return None


def verify_advance(client: JsonRpcClient, create_tx: str, advance: Advance,
                   ledger_index: Optional[int] = None) -> Verdict:
    """
    For the driver before the trip, and for the truck stop before it pumps.
    `create_tx` is the transaction that made the token.

    A pass means: this issuer made the token for this load, capped at this
    much, with the four agreed powers and no fee, and both driver and truck
    stop are approved and not locked. That is as of the latest ledger, unless
    `ledger_index` names one. `details` holds the `token` ID, what the
    `driver_holds` and the `ledger_index`.

    The issuer can still lock or claw back a moment later, from the truck
    stop too. Nothing here says the issuer will pay dollars for the token.
    """
    try:
        token, _ = _created(client, create_tx, advance)
        if ledger_index is None:
            ledger_index, _ = validated_ledger(client)
        problem = _token_problem(_entry(client, ledger_index, mpt_issuance=token), advance)
        if problem is not None:
            return Verdict(False, problem)
        for name in ("driver", "station"):
            node = _entry(client, ledger_index, mptoken=MPToken(
                mpt_issuance_id=token, account=getattr(advance, name)))
            if node is None or not node["Flags"] & APPROVED:
                return Verdict(False, f"the {name} is not approved to hold the token")
            if node["Flags"] & LOCKED:
                return Verdict(False, f"the {name}'s balance is locked")
        holds = held(client, advance.driver, token, ledger_index)
    except (LookupError, ValueError) as error:
        return Verdict(False, str(error))
    return Verdict(True, f"a fuel advance of {advance.value} from {advance.issuer}; "
                         f"the driver holds {holds}",
                   {"token": token, "driver_holds": holds, "ledger_index": ledger_index})


def verify_fuel_payment(client: JsonRpcClient, tx_hash: str, advance: Advance, token: str,
                        value: str, invoice_root: Union[str, bytes]) -> Verdict:
    """
    For the truck stop: did the driver pay this fuel invoice, in full, from
    this advance? `token` comes from verify_advance(). `invoice_root` is the
    root of the fuel invoice's packet, so one payment cannot serve two. A
    token that another account made is refused.

    It says nothing about gallons, or about who stood at the pump.
    """
    wanted = {"mpt_issuance_id": token, "value": str(units(value))}
    if str(token)[8:] != decode_classic_address(advance.issuer).hex().upper():
        return Verdict(False, "the token was not made by the issuer of this advance")
    paid = verify_stamp(client, tx_hash, invoice_root, advance.driver,
                        expected_kind=PURCHASE_KIND, expected_ref=advance.ref, any_type=True)
    if not paid:
        return paid
    result = fetch_tx(client, tx_hash)
    if paid.details["type"] != "Payment":
        return Verdict(False, f"a {paid.details['type']} pays nobody")
    if result["tx_json"]["Destination"] != advance.station:
        return Verdict(False, "the payment went to another account")
    if result["meta"].get("delivered_amount") != wanted:
        return Verdict(False, "the payment did not deliver this amount of this token")
    return Verdict(True, f"the driver paid {value} at {paid.details['close_time_iso']}",
                   paid.details)


def _new_balance(entry: Dict[str, Any], token: str, account: str) -> Optional[int]:
    """What an account held of a token after a transaction. None if its entry was not touched."""
    for change in entry["meta"]["AffectedNodes"]:
        (how, node), = change.items()
        after = node.get("NewFields") or node.get("FinalFields") or {}
        if (node["LedgerEntryType"], after.get("MPTokenIssuanceID"), after.get("Account")) == (
                "MPToken", token, account):
            # The ledger leaves a balance of zero out.
            return 0 if how == "DeletedNode" else int(after.get("MPTAmount", 0))
    return None


def _movement(tx: Dict[str, Any], advance: Advance) -> str:
    """What moved the driver's balance: a name in the settlement. ValueError for anything else."""
    kind, sender, to = tx["TransactionType"], tx["Account"], tx.get("Destination")
    if kind == "Clawback":
        return "clawed_back"
    if kind == "Payment" and (sender, to) == (advance.issuer, advance.driver):
        return "issued"
    if kind == "Payment" and {sender, to} == {advance.driver, advance.station}:
        return "spent"                      # a refund by the truck stop counts against it
    if kind == "Payment" and (sender, to) == (advance.driver, advance.issuer):
        return "returned"
    raise ValueError(f"the driver's balance was moved by a {kind} from {sender} to {to}, who "
                     "has no part in this advance")


def _sums(history: List[Dict[str, Any]], token: str, advance: Advance) -> Dict[str, int]:
    """
    Add up how the driver's balance moved, in cents, from the token's first
    ledger on. The balance after each transaction is compared with the one
    before. That way a clawback counts for what it took, not what it asked.
    """
    sums = dict.fromkeys(("issued", "spent", "returned", "clawed_back", "left"), 0)
    for entry in history:
        after = _new_balance(entry, token, advance.driver)
        if after is None or after == sums["left"]:
            continue
        what = _movement(entry["tx_json"], advance)
        change = after - sums["left"]
        sums[what] += change if what == "issued" else -change
        sums["left"] = after
    return sums


def verify_settlement(client: JsonRpcClient, create_tx: str, advance: Advance, deducted: str,
                      ledger_index: Optional[int] = None) -> Verdict:
    """
    For the carrier when the load is settled. `deducted` is what the broker
    takes off the pay for fuel, such as "412.50".

    A pass means: the token was made as agreed, the full advance went to the
    driver, the driver spent exactly `deducted` at the truck stop, the rest
    went back to the issuer, and the driver holds none. It is read from every
    transaction that touched the driver's account since the token was made, up
    to `ledger_index`, or the latest ledger. `details` holds the sums in
    dollars.
    """
    try:
        token, first = _created(client, create_tx, advance)
        if ledger_index is None:
            ledger_index, _ = validated_ledger(client)
        sums = _sums(account_history(client, advance.driver, first, ledger_index), token, advance)
        now = held(client, advance.driver, token, ledger_index)
        claimed = _decimal(deducted, 2, "the deduction")
    except (LookupError, ValueError) as error:
        return Verdict(False, str(error))
    facts = {name: _dollars(cents) for name, cents in sums.items()}
    if facts["left"] != now:
        return Verdict(False, f"the history adds up to {facts['left']}, but the driver holds "
                              f"{now}", facts)
    if facts["issued"] != Decimal(advance.value):
        return Verdict(False, f"{facts['issued']} was paid out, not {advance.value}", facts)
    if facts["left"]:
        return Verdict(False, f"not settled: the driver still holds {facts['left']}", facts)
    if facts["spent"] != claimed:
        return Verdict(False, f"{deducted} was deducted, but the driver spent {facts['spent']}",
                       facts)
    return Verdict(True, f"of {advance.value}, {facts['spent']} was spent and "
                         f"{facts['returned'] + facts['clawed_back']} went back", facts)
