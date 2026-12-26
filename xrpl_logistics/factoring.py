"""
Invoice factoring with no double sale.

A carrier delivers a load, bills the payer, and sells the invoice to a
factor for cash today. Two frauds hurt the factor: the same invoice sold to
two factors, and an invoice for a load that never moved.

Here an invoice is a Packet. The payer co-signs its root, and one NFT points
at that root. Whoever owns the NFT is the one to pay.

  Deal                      the accounts and the dollar a checker expects
  build_invoice             the invoice, as a Packet
  verify_before_approval    the payer's check before it co-signs
  mint_invoice, find_mints  one NFT for each invoice, and the look for a second
  verify_invoice_nft        is this the one NFT for this invoice, and who owns it
  verify_for_purchase       the factor's whole check before it bids
  make_bid, make_ask, best_bid, accept_bid, match_offers
                            the sale, direct or through a marketplace
  build_notice, verify_notice
                            the notice of assignment
  verify_payee, pay_owner, verify_payment
                            pay whoever owns the NFT, and prove it
  build_settlement, check_settlement, submit_settlement, verify_settlement
                            pay and burn the NFT in one Batch
  hold_reserve, verify_reserve
                            the part of the price that is paid later
  build_standing, assign_standing, accept_standing, release_standing
                            one assignment for every invoice a carrier bills
  read_standing, verify_standing
                            is one in force, and to which factor

The approval and the notice are co-signed with handoff.cosign_batch(), or
its separate steps, using the kinds KIND_APPROVED and KIND_NOTICE.

Two rules hold this together:

  The first mint counts. A carrier can mint a second NFT for an invoice, and
  the ledger will let it. Only the first plain one ever passes a check here.

  History has to be whole. Mints and owners are read from account histories.
  A server that cannot show all of the history needed is an error or a
  refusal, never a pass.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from xrpl.clients import JsonRpcClient
from xrpl.core.addresscodec import is_valid_classic_address
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.models.requests import AccountInfo, AccountNFTs, LedgerEntry, NFTBuyOffers
from xrpl.models.transactions import (Batch, NFTokenAcceptOffer, NFTokenBurn, NFTokenCreateOffer,
                                      NFTokenMint, Payment)
from xrpl.models.transactions.batch import BatchFlag
from xrpl.models.transactions.nftoken_create_offer import NFTokenCreateOfferFlag
from xrpl.models.transactions.nftoken_mint import NFTokenMintFlag
from xrpl.utils import get_nftoken_id, parse_nftoken_id
from xrpl.wallet import Wallet

from .handoff import TF_INNER_BATCH_TXN, outer_problem, verify_cosign_batch
from .net import (account_history, ask, ask_patiently, batch_inner, expiry_problem, fetch_tx,
                  fill_batch, iso_time, ledger_time, receipt, send, send_batch, validated_ledger)
from .record import Packet, Verdict, hex32, verify_disclosure
from .stamp import build_memo, check_ref, parse_memo, verify_stamp
from .tokens import Value, amount, create_token_escrow, currency_name

KIND_PICKUP = "pickup"
KIND_DELIVERY = "delivery"
KIND_APPROVED = "invoice-approved"
KIND_NOTICE = "notice-of-assignment"
KIND_RESERVE = "invoice-reserve"

URI_PREFIX = "xrpl-logistics/v1/invoice/"
STANDING_PREFIX = "xrpl-logistics/v1/standing/"
STANDING_COVERS = "every invoice the carrier bills, until the factor releases this"

# Part of every invoice, so the payer signs it when it approves one. It is
# what ties the debt to the NFT. Whether a court would hold a payer to these
# words is a question for a lawyer.
PAY_TO = "the account that owns the NFT for this invoice at the time of payment"

DAY = 86400
BATCH_WINDOW = 20               # ledgers, about a minute: how long a settlement can be used
MAX_WINDOW = 40                 # the furthest end, in ledgers from now, that a party should accept


@dataclass(frozen=True)
class Deal:
    """
    What a checker expects before it looks at anything: who the parties are,
    the public label of the job, and which dollar is meant. Get these from
    somewhere other than the person selling the invoice.
    """
    shipper: str
    carrier: str
    receiver: str
    payer: str
    ref: str
    issuer: str             # of the test dollar
    currency: str = "USD"
    # Who signed at the docks, and under which kinds. By default the carrier's
    # own account, with the kinds above. For records made by the bol module,
    # name the driver's account and bol.PICKUP and bol.DELIVERY. The checker
    # must know from elsewhere that this driver signs for this carrier, for
    # example from the carrier's roster in driverkey.
    driver: Optional[str] = None
    pickup_kind: str = KIND_PICKUP
    delivery_kind: str = KIND_DELIVERY

    @property
    def at_the_dock(self) -> str:
        """The account that co-signs pickup and delivery for the carrier."""
        return self.driver or self.carrier


# --------------------------------------------------------------- the invoice

def build_invoice(deal: Deal, number: str, value: Value, due: str,
                  pickup_root: Union[str, bytes], delivery_root: Union[str, bytes]) -> Packet:
    """
    The invoice as a Packet. `due` is a date such as "2027-02-05". The two
    roots are those of the co-signed pickup and delivery records.
    """
    for account in (deal.shipper, deal.carrier, deal.receiver, deal.payer, deal.issuer):
        if not is_valid_classic_address(account):
            raise ValueError(f"{account!r} is not an XRPL address")
    if deal.carrier in (deal.shipper, deal.receiver, deal.payer):
        raise ValueError("the carrier cannot co-sign with itself")
    if check_ref(deal.ref) is None:
        raise ValueError("a deal needs a ref")
    if date.fromisoformat(due).isoformat() != due:
        raise ValueError("due must be written YYYY-MM-DD")
    price = amount(deal.issuer, deal.currency, value)
    if not Decimal(price.value) > 0:
        raise ValueError("an invoice must be for more than zero")
    if len(Decimal(price.value).as_tuple().digits) > 15:
        raise ValueError("the ledger keeps 15 digits of an amount: this one could not be paid")
    return Packet({
        "number": number, "load_ref": deal.ref, "carrier": deal.carrier, "payer": deal.payer,
        "amount": price.to_dict(), "due": due, "pay_to": PAY_TO,
        "pickup_root": hex32(pickup_root), "delivery_root": hex32(delivery_root)})


def _terms_problem(invoice: Packet, deal: Deal) -> Optional[str]:
    """Why an invoice is not one build_invoice() would make for this deal. None if it is."""
    fields = invoice.fields
    try:
        again = build_invoice(deal, fields["number"], fields["amount"]["value"], fields["due"],
                              fields["pickup_root"], fields["delivery_root"])
    except (KeyError, TypeError, ValueError) as error:
        return f"unreadable invoice: {error}"
    expected = again.fields
    wrong = sorted(name for name in set(fields) | set(expected)
                   if name not in fields or name not in expected
                   or fields[name] != expected[name])
    return f"the invoice does not fit this deal: {', '.join(wrong)}" if wrong else None


def invoice_uri(root: Union[str, bytes]) -> str:
    """The URI an invoice's NFT carries, in hex as the ledger stores it."""
    return (URI_PREFIX + hex32(root)).encode("ascii").hex().upper()


# ----------------------------------------------------------- reading history

def _tip(client: JsonRpcClient) -> int:
    """
    The index of the latest validated ledger. One check reads everything as
    of one ledger. LookupError if the server looks stuck: a later sale or
    payment could be missing.
    """
    return validated_ledger(client)[0]


def _history(client: JsonRpcClient, account: str, since: int, until: int) -> List[Dict[str, Any]]:
    """
    Every successful transaction that touched an account, oldest first.
    LookupError when the server does not hold the whole range. A `since` of -1
    means as far back as the server goes.
    """
    if since > until:                   # it can be a ledger behind the one that showed `since`
        raise LookupError(f"the server has no ledger {since} yet")
    done = [entry for entry in account_history(client, account, since, until)
            if entry["meta"]["TransactionResult"] == "tesSUCCESS"]
    return sorted(done, key=_moment)


def _moment(result: Dict[str, Any]) -> Tuple[int, int]:
    """Where a transaction sits in the ledger's one order of events."""
    return result["ledger_index"], result["meta"]["TransactionIndex"]


# ----------------------------------------------- one NFT for each invoice

def find_mints(client: JsonRpcClient, carrier: str, root: Union[str, bytes],
               ledger_index: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Has this carrier already minted an NFT for this invoice root? Every one
    it ever minted, oldest first, burned ones included. An empty list means no.

    `plain` marks a mint the carrier signed itself, of an NFT that can be
    transferred, cannot be changed or burned by the carrier once sold, and
    pays no fee on a resale. The first plain one is the NFT for the invoice.

    The ledger keeps a count of all NFTs issued by an account. LookupError if
    the server's history does not add up to that count, because a missing
    mint could be the one that matters.
    """
    until = _tip(client) if ledger_index is None else ledger_index
    uri = invoice_uri(root)
    return [mint for mint in _mints(client, carrier, until, NFTokenMintFlag.TF_TRANSFERABLE)
            if mint["uri"] == uri]


def _mints(client: JsonRpcClient, carrier: str, until: int,
           plain_flags: int) -> List[Dict[str, Any]]:
    """
    Every NFT the carrier ever issued, oldest first, with its URI in upper
    case. `plain` marks one the carrier signed itself, with exactly
    `plain_flags` and no fee on a resale. LookupError if the server's history
    does not add up to the ledger's own count of the carrier's mints.
    """
    account = ask_patiently(client, AccountInfo(account=carrier, ledger_index=until),
                            "lgrNotFound")["account_data"]
    mints = []
    for entry in _history(client, carrier, -1, until):
        tx = entry["tx_json"]
        nft_id = get_nftoken_id(entry["meta"]) if tx["TransactionType"] == "NFTokenMint" else None
        if nft_id is None or parse_nftoken_id(nft_id)["issuer"] != carrier:
            continue
        facts = parse_nftoken_id(nft_id)
        plain = (facts["flags"] == plain_flags and facts["transfer_fee"] == 0
                 and tx["Account"] == carrier and "Delegate" not in tx)
        mints.append({"nft_id": nft_id, "plain": plain, "hash": entry["hash"],
                      "moment": _moment(entry), "uri": tx.get("URI", "").upper()})
    if len(mints) != account.get("MintedNFTokens", 0):
        raise LookupError(f"the server shows {len(mints)} of the carrier's "
                          f"{account.get('MintedNFTokens', 0)} mints")
    return mints


def mint_invoice(client: JsonRpcClient, carrier: Wallet, invoice: Packet) -> Dict[str, Any]:
    """
    Mint the NFT for an invoice. ValueError if this carrier ever minted one
    for it. That guard only helps an honest carrier: the ledger itself does
    not stop a second mint. The new NFT's ID is in result["nft_id"].
    """
    earlier = find_mints(client, carrier.address, invoice.root())
    if earlier:
        raise ValueError(f"already minted for this invoice: {earlier[0]['nft_id']}")
    result = send(client, NFTokenMint(account=carrier.address, nftoken_taxon=0,
                                      flags=NFTokenMintFlag.TF_TRANSFERABLE,
                                      uri=invoice_uri(invoice.root())), carrier)
    return dict(result, nft_id=get_nftoken_id(result["meta"]))


def _new_owner(entry: Dict[str, Any], nft_id: str) -> Optional[str]:
    """Who got the NFT in this transaction. None if it did not change hands."""
    tx = entry["tx_json"]
    if tx["TransactionType"] != "NFTokenAcceptOffer":
        return None
    offers = [node["DeletedNode"]["FinalFields"] for node in entry["meta"]["AffectedNodes"]
              if node.get("DeletedNode", {}).get("LedgerEntryType") == "NFTokenOffer"]
    offers = [offer for offer in offers if offer["NFTokenID"] == nft_id]
    if not offers:
        return None
    sell = NFTokenCreateOfferFlag.TF_SELL_NFTOKEN
    bidders = [offer["Owner"] for offer in offers if not offer["Flags"] & sell]
    return bidders[0] if bidders else tx["Account"]


def _holds(client: JsonRpcClient, account: str, nft_id: str, ledger_index: int) -> bool:
    """True if the account owns the NFT in that ledger."""
    marker = None
    while True:
        page = ask_patiently(client, AccountNFTs(account=account, ledger_index=ledger_index,
                                                 marker=marker), "lgrNotFound")
        if any(nft["NFTokenID"] == nft_id for nft in page["account_nfts"]):
            return True
        marker = page.get("marker")
        if marker is None:
            return False


def _next_step(client: JsonRpcClient, nft_id: str, last: Dict[str, Any],
               until: int) -> Optional[Dict[str, Any]]:
    """How the NFT left the owner in `last`: sold, or burned. None if it is still there."""
    for entry in _history(client, last["owner"], last["moment"][0], until):
        if _moment(entry) <= last["moment"]:
            continue
        tx, owner = entry["tx_json"], _new_owner(entry, nft_id)
        burned = tx["TransactionType"] == "NFTokenBurn" and tx["NFTokenID"] == nft_id
        if burned or owner is not None:
            return {"owner": owner, "hash": entry["hash"], "moment": _moment(entry)}
    return None


def _chain(client: JsonRpcClient, mint: Dict[str, Any], carrier: str,
           until: int) -> List[Dict[str, Any]]:
    """
    The chain of title: each owner in turn, with the transaction that made it
    the owner. The last entry has the owner None if the NFT was burned.

    Every way out of an account is in that account's own history, so this
    walks from owner to owner. The end of the walk is checked against the
    ledger itself. LookupError if the two disagree.
    """
    chain = [{"owner": carrier, "hash": mint["hash"], "moment": mint["moment"]}]
    while chain[-1]["owner"] is not None:
        step = _next_step(client, mint["nft_id"], chain[-1], until)
        if step is None:
            break
        chain.append(step)
    holder = chain[-1]["owner"]
    if holder is not None and not _holds(client, holder, mint["nft_id"], until):
        raise LookupError("the history and the ledger disagree about who owns the NFT")
    return chain


def _owner_at(chain: List[Dict[str, Any]], moment: Tuple[int, int]) -> Optional[str]:
    """Who owned the NFT just before a given moment. None if nobody did."""
    owners = [step["owner"] for step in chain if step["moment"] < moment]
    return owners[-1] if owners else None


def _trace(client: JsonRpcClient, nft_id: str, carrier: str, root: str) -> Verdict:
    """
    Is this the NFT for this invoice, whatever became of it since?
    details["chain"] is its chain of title.
    """
    try:
        until = _tip(client)
        mints = find_mints(client, carrier, root, until)
        mint = next((found for found in mints if found["nft_id"] == nft_id), None)
        if mint is None:
            return Verdict(False, "this carrier minted no such NFT for this invoice")
        if not mint["plain"]:
            return Verdict(False, "the NFT is not a plain one, minted by the carrier itself")
        first = next(found for found in mints if found["plain"])
        if first is not mint:
            return Verdict(False, f"a second NFT for this invoice: the first is {first['nft_id']}",
                           {"first": first["nft_id"]})
        chain = _chain(client, mint, carrier, until)
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    return Verdict(True, "the first NFT for this invoice", {
        "nft_id": nft_id, "owner": chain[-1]["owner"], "chain": chain,
        "later_mints": [found["nft_id"] for found in mints if found is not mint]})


def verify_invoice_nft(client: JsonRpcClient, nft_id: str, carrier: str, root: Union[str, bytes],
                       owner: str) -> Verdict:
    """
    A pass means: this is the first plain NFT this carrier minted for this
    invoice root, it has not been burned, and `owner` owns it now.

    A second mint for the same invoice is refused, and does no harm to the
    first: otherwise a carrier could spoil an invoice it had already sold.
    After a burn nothing passes, so a paid invoice cannot be minted anew.
    """
    traced = _trace(client, nft_id, carrier, hex32(root))
    if not traced:
        return traced
    holder = traced.details["owner"]
    if holder is None:
        return Verdict(False, "the NFT was burned: this invoice is closed", traced.details)
    if holder != owner:
        return Verdict(False, f"the NFT belongs to {holder}, not to {owner}", traced.details)
    return Verdict(True, f"the first NFT for this invoice, owned by {holder}", traced.details)


# ----------------------------------------------------- the payer's approval

def _payer_record(client: JsonRpcClient, payer: str, ref: str,
                  since: int) -> Tuple[Set[str], Set[str]]:
    """
    What the payer's own transactions say: the invoice roots it has sent a
    payment for, and the roots it has approved for this job. The server must
    hold everything from the ledger `since` on. What it has from before is
    read too: a pickup, a delivery or an approval can be co-signed a second
    time, and must not hide what came before it.
    """
    until, paid, approved = _tip(client), set(), set()
    for entry in (_history(client, payer, -1, since - 1)
                  + _history(client, payer, since, until)):
        tx = entry["tx_json"]
        if tx["Account"] != payer:
            continue
        if tx["TransactionType"] == "Payment" and "InvoiceID" in tx:
            paid.add(tx["InvoiceID"].lower())       # a delegate's payment is a payment too
        try:
            memo = parse_memo(tx)
        except ValueError:
            continue
        # An approval sent by a delegate is not the payer's, and passes no check here.
        if memo["kind"] == KIND_APPROVED and memo.get("ref") == ref and "Delegate" not in tx:
            approved.add(memo["root"])
    return paid, approved


def _exceptions(delivery_root: str, shown: Optional[Dict[str, Any]],
                accept: bool) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """(why the delivery record's exceptions stop the invoice, the exceptions). For bol records."""
    if shown is None:
        return None, None
    opened = verify_disclosure(delivery_root, shown)
    if not opened:
        return f"delivery record: {opened.reason}", None
    found = opened.details["fields"].get("exceptions")
    if not isinstance(found, dict) or type(found.get("clean")) is not bool:
        return "delivery record: its exceptions were not shown", None
    if not found["clean"] and not accept:
        noted = ", ".join(f"{name} {value}" for name, value in sorted(found.items())
                          if name != "clean" and value not in (0, "", True))
        return f"the delivery was signed with exceptions ({noted})", found
    return None, found


def verify_before_approval(client: JsonRpcClient, invoice: Packet, deal: Deal, pickup_tx: str,
                           delivery_tx: str, delivery_shown: Optional[Dict[str, Any]] = None,
                           accept_exceptions: bool = False) -> Verdict:
    """
    What the payer runs before it co-signs an invoice.

    A pass means: the invoice fits the deal, the pickup was co-signed by
    shipper and carrier and the delivery by carrier and receiver (or by the
    driver the deal names, in the carrier's place), by nobody else, in that
    order, over the very records the invoice names, and the
    payer has neither approved another invoice for this job nor sent a payment
    for this one.

    It does not judge the amount or the due date, because a Deal holds
    neither. Compare both, in details["fields"], with what was agreed.

    A co-signed delivery can still be short or damaged. For a delivery record
    made by bol.make_delivery(), give `delivery_shown`: its "exceptions"
    field, disclosed. Then a delivery that is not clean is refused, unless
    accept_exceptions is true, and details["exceptions"] has what was noted.
    Without it the exceptions are not looked at, and details["exceptions"] is
    None.
    """
    problem = _terms_problem(invoice, deal)
    if problem is not None:
        return Verdict(False, problem)
    fields = invoice.fields
    pickup = verify_cosign_batch(client, pickup_tx, fields["pickup_root"],
                                 [deal.shipper, deal.at_the_dock],
                                 expected_kind=deal.pickup_kind,
                                 expected_ref=deal.ref, exact_accounts=True)
    if not pickup:
        return Verdict(False, f"pickup record: {pickup.reason}")
    delivery = verify_cosign_batch(client, delivery_tx, fields["delivery_root"],
                                   [deal.at_the_dock, deal.receiver],
                                   expected_kind=deal.delivery_kind,
                                   expected_ref=deal.ref, exact_accounts=True)
    if not delivery:
        return Verdict(False, f"delivery record: {delivery.reason}")
    if delivery.details["ledger_index"] < pickup.details["ledger_index"]:
        return Verdict(False, "the delivery is on the ledger before the pickup")
    problem, noted = _exceptions(fields["delivery_root"], delivery_shown, accept_exceptions)
    if problem is not None:
        return Verdict(False, problem, {"exceptions": noted})
    try:
        paid, approved = _payer_record(client, deal.payer, deal.ref,
                                       pickup.details["ledger_index"])
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    if invoice.root() in paid:
        return Verdict(False, "the payer has already sent a payment for this invoice")
    if approved - {invoice.root()}:
        return Verdict(False, "the payer has approved a different invoice for this job")
    return Verdict(True, f"picked up at {pickup.details['close_time_iso']}, delivered at "
                         f"{delivery.details['close_time_iso']}",
                   {"fields": fields, "delivery_ledger": delivery.details["ledger_index"],
                    "exceptions": noted})


def _verify_approval(client: JsonRpcClient, invoice: Packet, deal: Deal,
                     approval_tx: str) -> Verdict:
    """The invoice fits the deal, and carrier and payer co-signed it as approved."""
    problem = _terms_problem(invoice, deal)
    if problem is not None:
        return Verdict(False, problem)
    approval = verify_cosign_batch(client, approval_tx, invoice.root(), [deal.carrier, deal.payer],
                                   expected_kind=KIND_APPROVED, expected_ref=deal.ref,
                                   exact_accounts=True)
    return approval if approval else Verdict(False, f"approval: {approval.reason}")


def verify_for_purchase(client: JsonRpcClient, invoice: Packet, deal: Deal, nft_id: str,
                        seller: str, pickup_tx: str, delivery_tx: str,
                        approval_tx: str, delivery_shown: Optional[Dict[str, Any]] = None,
                        accept_exceptions: bool = False, buyer: Optional[str] = None) -> Verdict:
    """
    What a factor runs before it bids. It needs the whole invoice, not a few
    disclosed fields. `buyer` is the factor's own account. While a standing
    assignment is in force, only the factor it names passes.

    A pass means: everything verify_before_approval() checks, the payer
    approved this invoice after the delivery and no other for this job, no
    payment for it has been sent, and `seller` owns the first NFT for it.
    It does not mean the payer will pay. The payer may have approved an
    invoice for a delivery that was short or damaged, and may pay less for
    it: give `delivery_shown` as in verify_before_approval().
    """
    load = verify_before_approval(client, invoice, deal, pickup_tx, delivery_tx, delivery_shown,
                                  accept_exceptions)
    if not load:
        return load
    approval = _verify_approval(client, invoice, deal, approval_tx)
    if not approval:
        return approval
    if approval.details["ledger_index"] < load.details["delivery_ledger"]:
        return Verdict(False, "the invoice was approved before the delivery")
    nft = verify_invoice_nft(client, nft_id, deal.carrier, invoice.root(), seller)
    if not nft:
        return nft
    try:
        standing = read_standing(client, deal.carrier)
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    if standing and standing.details["factor"] != buyer:
        return Verdict(False, f"every invoice of this carrier is assigned to "
                              f"{standing.details['factor']}", standing.details)
    return Verdict(True, f"delivered, approved, unpaid, and {nft.reason}",
                   dict(nft.details, fields=load.details["fields"],
                        exceptions=load.details["exceptions"]))


# ------------------------------------------------------------------ the sale

def make_bid(client: JsonRpcClient, bidder: Wallet, nft_id: str, owner: str,
             price: IssuedCurrencyAmount, destination: str, expires: int) -> Dict[str, Any]:
    """
    Bid for an invoice. The bid's ID is result["meta"]["offer_id"].

    A bid stays open after the NFT is sold to someone else, and the new owner
    could take it. So a bid here always names who may accept it (the seller,
    or the marketplace for a brokered sale) and when it ends, in Ripple
    seconds. The ledger does not set the money aside.

    A bid also outlives the check made before it. The seller could be paid by
    the payer first and take the bid after. Keep it short, and run
    verify_for_purchase() again after the sale, with yourself as the seller.
    """
    return send(client, NFTokenCreateOffer(account=bidder.address, owner=owner, nftoken_id=nft_id,
                                           amount=price, destination=destination,
                                           expiration=expires), bidder)


def make_ask(client: JsonRpcClient, seller: Wallet, nft_id: str, price: IssuedCurrencyAmount,
             destination: str, expires: int) -> Dict[str, Any]:
    """Offer an invoice for sale through one marketplace account, or to one buyer."""
    return send(client, NFTokenCreateOffer(account=seller.address, nftoken_id=nft_id, amount=price,
                                           destination=destination, expiration=expires,
                                           flags=NFTokenCreateOfferFlag.TF_SELL_NFTOKEN), seller)


def best_bid(client: JsonRpcClient, nft_id: str, deal: Deal,
             destination: str) -> Optional[Dict[str, Any]]:
    """
    The highest open bid that `destination` may accept, in the deal's own
    dollar. A bid in someone else's "USD" is left out. None if there is none.
    LookupError if the server has more bids than it lists in one answer.
    """
    try:
        listed = ask(client, NFTBuyOffers(nft_id=nft_id, ledger_index="validated"))
    except LookupError as error:
        if str(error) != "objectNotFound":
            raise
        return None
    if "marker" in listed:
        raise LookupError("the server did not list every bid")
    now, bids = ledger_time(client), []
    for offer in listed["offers"]:
        price = offer["amount"]
        if (isinstance(price, dict) and offer.get("destination") == destination
                and (price.get("issuer"), price.get("currency")) == (deal.issuer, deal.currency)
                and offer.get("expiration", 0) > now):
            bids.append({"offer_id": offer["nft_offer_index"], "bidder": offer["owner"],
                         "value": Decimal(price["value"])})
    return max(bids, key=lambda bid: bid["value"], default=None)


def accept_bid(client: JsonRpcClient, seller: Wallet, offer_id: str) -> Dict[str, Any]:
    """Sell to a bidder. The NFT and the dollars change hands in this one transaction."""
    return send(client, NFTokenAcceptOffer(account=seller.address, nftoken_buy_offer=offer_id),
                seller)


def match_offers(client: JsonRpcClient, marketplace: Wallet, ask_id: str, bid_id: str,
                 fee: IssuedCurrencyAmount) -> Dict[str, Any]:
    """
    Match an ask and a bid. The buyer pays the bid, the marketplace keeps the
    fee, the seller gets the rest. The marketplace never holds the NFT or the
    seller's money. The ledger refuses a fee that leaves the seller less than
    the ask.
    """
    return send(client, NFTokenAcceptOffer(
        account=marketplace.address, nftoken_sell_offer=ask_id, nftoken_buy_offer=bid_id,
        nftoken_broker_fee=fee), marketplace)


# --------------------------------------------------- the notice of assignment

def build_notice(invoice: Packet, deal: Deal, nft_id: str, factor: str) -> Packet:
    """The record a factor and the payer co-sign: this invoice, this NFT, this factor."""
    return Packet({"invoice_root": invoice.root(), "nft_id": nft_id, "factor": factor,
                   "payer": deal.payer, "pay_to": PAY_TO})


def verify_notice(client: JsonRpcClient, tx_hash: str, notice: Packet, invoice: Packet,
                  deal: Deal, nft_id: str, factor: str) -> Verdict:
    """
    A pass means: the factor and the payer co-signed this notice, it names
    this invoice and this NFT, and the factor owned the NFT when they signed.

    It says nothing about who owns it now. Never pay on a notice alone: that
    is what verify_payee() is for.
    """
    if notice.fields != build_notice(invoice, deal, nft_id, factor).fields:
        return Verdict(False, "the notice is for something else")
    signed = verify_cosign_batch(client, tx_hash, notice.root(), [factor, deal.payer],
                                 expected_kind=KIND_NOTICE, expected_ref=deal.ref,
                                 exact_accounts=True)
    if not signed:
        return signed
    traced = _trace(client, nft_id, deal.carrier, invoice.root())
    if not traced:
        return traced
    try:
        owner = _owner_at(traced.details["chain"], _moment(fetch_tx(client, tx_hash)))
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    if owner != factor:
        return Verdict(False, "the factor did not own the NFT when the notice was signed")
    return Verdict(True, f"notice co-signed at {signed.details['close_time_iso']}", signed.details)


# --------------------------------------------------------------- the payment

def verify_payee(client: JsonRpcClient, invoice: Packet, deal: Deal, nft_id: str,
                 approval_tx: str, claimant: str) -> Verdict:
    """
    What the payer runs when someone asks to be paid. A pass means: the payer
    approved this invoice, has sent no payment for it, and the claimant owns
    the one NFT for it as of the latest ledger.
    """
    approval = _verify_approval(client, invoice, deal, approval_tx)
    if not approval:
        return approval
    try:
        paid, _ = _payer_record(client, deal.payer, deal.ref, approval.details["ledger_index"])
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    if invoice.root() in paid:
        return Verdict(False, "the payer has already sent a payment for this invoice")
    traced = _trace(client, nft_id, deal.carrier, invoice.root())
    if not traced or traced.details["owner"] is None:
        return verify_invoice_nft(client, nft_id, deal.carrier, invoice.root(), claimant)
    try:
        payee, problem = _under_standing(client, deal.carrier, traced.details["chain"])
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    if problem is not None:
        return Verdict(False, problem)
    if payee == traced.details["owner"]:
        return verify_invoice_nft(client, nft_id, deal.carrier, invoice.root(), claimant)
    if claimant != payee:
        return Verdict(False, f"every invoice of this carrier is assigned to {payee}: "
                              f"pay {payee}, not {claimant}")
    return Verdict(True, f"assigned to {payee} by the carrier's standing assignment",
                   dict(traced.details, pay_to=payee))


def _invoice_payment(invoice: Packet, deal: Deal, owner: str) -> Payment:
    """The payment that settles an invoice: the full amount, with the root as InvoiceID."""
    # The ledger writes 1850.00 as 1850. Written the same way here, the two can be compared.
    value = format(Decimal(invoice.fields["amount"]["value"]).normalize(), "f")
    return Payment(account=deal.payer, destination=owner, invoice_id=invoice.root().upper(),
                   amount=amount(deal.issuer, deal.currency, value))


def pay_owner(client: JsonRpcClient, payer: Wallet, invoice: Packet, deal: Deal, nft_id: str,
              approval_tx: str) -> Dict[str, Any]:
    """
    Look up who owns the invoice's NFT and pay that account in full. While a
    standing assignment is in force and the carrier still holds the NFT, the
    factor is paid. Raises ValueError, and pays nobody, if verify_payee()
    would refuse.

    The look-up and the payment are two steps. If the NFT is sold in the few
    seconds between them, the money goes to the seller. submit_settlement()
    has no such gap.
    """
    traced = _trace(client, nft_id, deal.carrier, invoice.root())
    if not traced:
        raise ValueError(f"not paying: {traced.reason}")
    owner = traced.details["owner"]
    if owner is not None:
        try:
            owner = _under_standing(client, deal.carrier, traced.details["chain"])[0]
        except LookupError as error:
            raise ValueError(f"not paying: the server could not answer ({error})")
    payee = verify_payee(client, invoice, deal, nft_id, approval_tx, owner)
    if not payee:
        raise ValueError(f"not paying: {payee.reason}")
    return send(client, _invoice_payment(invoice, deal, owner), payer)


def _payment_problem(result: Dict[str, Any], invoice: Packet, deal: Deal,
                     owner: str) -> Optional[str]:
    """Why a payment does not settle this invoice to this owner. None if it does."""
    problem = _terms_problem(invoice, deal)
    if problem is not None:
        return problem
    tx, wanted = result["tx_json"], _invoice_payment(invoice, deal, owner)
    if tx["TransactionType"] != "Payment":
        return "the transaction is not a payment"
    if tx["Account"] != deal.payer or "Delegate" in tx:
        return "the payment was not signed by the payer"
    if tx.get("InvoiceID") != wanted.invoice_id:
        return "the payment does not name this invoice"
    if tx["Destination"] != owner:
        return f"the payment went to {tx['Destination']}, not to {owner}"
    # What arrived, not what was asked for: a partial payment can deliver less.
    if result["meta"].get("delivered_amount") != wanted.amount.to_dict():
        return "the payment did not deliver the invoice amount"
    return None


def verify_payment(client: JsonRpcClient, tx_hash: str, invoice: Packet, deal: Deal,
                   nft_id: str) -> Verdict:
    """
    A pass means: the payer paid this invoice in full, to the account that
    owned its NFT at the moment of the payment. If the carrier still owned it
    and a standing assignment was in force in that ledger, that account is
    the factor.
    """
    try:
        result = fetch_tx(client, tx_hash)
    except LookupError as error:
        return Verdict(False, f"transaction not found ({error})")
    if not result.get("validated") or result["meta"]["TransactionResult"] != "tesSUCCESS":
        return Verdict(False, "the payment is not a validated success")
    traced = _trace(client, nft_id, deal.carrier, invoice.root())
    if not traced:
        return traced
    owner = _owner_at(traced.details["chain"], _moment(result))
    if owner is None:
        return Verdict(False, "nobody owned the NFT at that moment")
    chain = [step for step in traced.details["chain"] if step["moment"] < _moment(result)]
    try:
        payee, problem = _under_standing(client, deal.carrier, chain, result["ledger_index"])
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    problem = problem or _payment_problem(result, invoice, deal, payee)
    if problem is not None:
        return Verdict(False, problem)
    facts = receipt(result)
    whom = "the owner" if payee == owner else "the factor under the standing assignment"
    return Verdict(True, f"paid in full to {whom}, {payee}, at {facts['close_time_iso']}",
                   dict(facts, owner=owner, paid_to=payee))


# --------------------------------------------- pay and burn, all or nothing

def build_settlement(client: JsonRpcClient, invoice: Packet, deal: Deal, nft_id: str,
                     owner: str, *, window: int = BATCH_WINDOW) -> Batch:
    """
    The unsigned Batch that closes an invoice: the payer pays the owner, and
    the owner burns the NFT. Both happen or neither does.

    Run verify_payee() first. The owner then runs check_settlement() and
    approves with net.sign_batch_v1_1(). The payer runs submit_settlement().
    As with a co-sign, that has to be done within `window` ledgers, and
    neither side may send anything else meanwhile. The end is on both inner
    transactions too, so the owner's approval covers it and cannot be kept
    for later.
    """
    return fill_batch(client, Batch(
        account=deal.payer, flags=BatchFlag.TF_ALL_OR_NOTHING,
        raw_transactions=[_invoice_payment(invoice, deal, owner),
                          NFTokenBurn(account=owner, nftoken_id=nft_id)]),
                      approvals=1, window=window)


def _inner_problem(inner: List[Dict[str, Any]], invoice: Packet, deal: Deal, nft_id: str,
                   owner: str) -> Optional[str]:
    """
    Why the inner transactions are not exactly the payment and the burn. None
    if they are. Only their sequence numbers are free, and when they expire,
    if they do.
    """
    problem = _terms_problem(invoice, deal)
    if problem is not None:
        return problem
    wanted = [_invoice_payment(invoice, deal, owner), NFTokenBurn(account=owner, nftoken_id=nft_id)]
    if len(inner) != len(wanted):
        return "the Batch does not hold exactly two transactions"
    for got, tx, name in zip(inner, wanted, ("payment", "burn")):
        free = {key: got[key] for key in ("Sequence", "LastLedgerSequence") if key in got}
        if ("Sequence" not in free or not all(isinstance(value, int) for value in free.values())
                or got != dict(tx.to_xrpl(), Fee="0", SigningPubKey="", Flags=TF_INNER_BATCH_TXN,
                               **free)):
            return f"the {name} in the Batch is not the one agreed"
    return None


def check_settlement(batch: Batch, invoice: Packet, deal: Deal, nft_id: str,
                     owner: str, *, client: Optional[JsonRpcClient] = None,
                     max_window: int = MAX_WINDOW) -> Verdict:
    """
    What each side runs before it signs a settlement Batch. It passes only if
    the Batch holds the agreed payment and the agreed burn and nothing else,
    inside or on the Batch itself.

    Both inner transactions must have an end, so an approval cannot be kept
    for later. Give a client, and an end more than `max_window` ledgers away,
    or already past, is refused too. Without one no network is needed, but
    how far off the end is goes unchecked: details["expiry_checked"] is False,
    and details["last_ledger"] is the last ledger in which the approval can
    be used.
    """
    if batch.account != deal.payer or batch._flags_to_int() != int(BatchFlag.TF_ALL_OR_NOTHING):
        return Verdict(False, "the Batch is not an all-or-nothing Batch sent by the payer")
    problem = (outer_problem(batch.to_xrpl())
               or _inner_problem([tx.to_xrpl() for tx in batch.raw_transactions], invoice, deal,
                                 nft_id, owner)
               or expiry_problem(client, batch, max_window))
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, "the payment in full and the burn, nothing else",
                   {"last_ledger": min(tx.last_ledger_sequence for tx in batch.raw_transactions),
                    "expiry_checked": client is not None})


def submit_settlement(client: JsonRpcClient, batch: Batch, payer: Wallet, invoice: Packet,
                      deal: Deal, nft_id: str, owner: str, *,
                      max_window: int = MAX_WINDOW) -> Dict[str, Any]:
    """
    The payer's last step: check the Batch once more, sign it, send it, and
    confirm both halves were applied. Raises net.BatchNotApplied if the Batch
    landed and did nothing, as it does when the "owner" no longer owns the NFT.

    The owner's approval does not cover the Batch's fee, and nothing here
    looks at it. Compare the Batch that came back with the one sent out.
    """
    verdict = check_settlement(batch, invoice, deal, nft_id, owner, client=client,
                               max_window=max_window)
    if not verdict:
        raise ValueError(f"not signing this Batch: {verdict.reason}")
    return send_batch(client, batch, payer)


def verify_settlement(client: JsonRpcClient, tx_hash: str, invoice: Packet, deal: Deal,
                      nft_id: str, owner: str) -> Verdict:
    """
    A pass means: in one all-or-nothing Batch the payer paid this invoice in
    full to `owner`, and `owner` burned the one NFT for it.
    """
    try:
        outer = fetch_tx(client, tx_hash)
        tx = outer["tx_json"]
        if not outer.get("validated") or outer["meta"]["TransactionResult"] != "tesSUCCESS":
            return Verdict(False, "the Batch is not a validated success")
        if (tx["TransactionType"] != "Batch" or tx["Account"] != deal.payer or "Delegate" in tx
                or tx.get("Flags") != BatchFlag.TF_ALL_OR_NOTHING):
            return Verdict(False, "not an all-or-nothing Batch signed by the payer")
        problem = outer_problem(tx) or _inner_problem(
            [entry["RawTransaction"] for entry in tx["RawTransactions"]], invoice, deal, nft_id,
            owner)
        if problem is None:
            problem = _payment_problem(batch_inner(client, outer)[0], invoice, deal, owner)
    except LookupError as error:
        return Verdict(False, f"nothing was settled: {error}")
    if problem is not None:
        return Verdict(False, problem)
    traced = _trace(client, nft_id, deal.carrier, invoice.root())
    if not traced:
        return traced
    facts = receipt(outer)
    return Verdict(True, f"paid in full and the NFT burned at {facts['close_time_iso']}", facts)


# --------------------------------------------------------------- the reserve

def hold_reserve(client: JsonRpcClient, factor: Wallet, invoice: Packet, deal: Deal, value: Value,
                 opens: int, cancel_after: int) -> Dict[str, Any]:
    """
    Lock the held-back part of the price for the carrier. It opens at `opens`
    and the factor can take it back only after `cancel_after`. Both are Ripple
    seconds. The escrow carries a stamp of the invoice, so one reserve cannot
    be shown for two invoices. Release it with tokens.finish_token_escrow().
    """
    return create_token_escrow(client, factor, deal.carrier, deal.issuer, deal.currency, value,
                               cancel_after, finish_after=opens,
                               memos=[build_memo(invoice.root(), KIND_RESERVE, deal.ref)])


def verify_reserve(client: JsonRpcClient, tx_hash: str, invoice: Packet, deal: Deal, factor: str,
                   value: Value, opens: int, window: int = 3 * DAY) -> Verdict:
    """
    What the carrier runs after a sale. A pass means: the factor locked at
    least `value` for this carrier and this invoice, it opens no later than
    `opens`, it needs no code, and the carrier then has at least `window`
    seconds to collect it before the factor can take it back. It reads the
    lock itself, and does not see whether the carrier has collected since.
    """
    stamped = verify_stamp(client, tx_hash, invoice.root(), factor, expected_kind=KIND_RESERVE,
                           expected_ref=deal.ref, any_type=True)
    if not stamped:
        return stamped
    try:
        tx, now = fetch_tx(client, tx_hash)["tx_json"], ledger_time(client)
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    if tx["TransactionType"] != "EscrowCreate" or tx["Destination"] != deal.carrier:
        return Verdict(False, "not an escrow for the carrier")
    held, agreed = tx["Amount"], amount(deal.issuer, deal.currency, value)
    if (not isinstance(held, dict) or (held.get("issuer"), held.get("currency")) != (
            agreed.issuer, agreed.currency) or Decimal(held["value"]) < Decimal(agreed.value)):
        return Verdict(False, "the escrow does not hold the agreed amount")
    if "Condition" in tx:
        return Verdict(False, "the escrow needs a code, which the factor could withhold")
    if tx.get("FinishAfter", opens + 1) > opens:
        return Verdict(False, "the escrow opens later than agreed")
    if tx["CancelAfter"] < tx["FinishAfter"] + window:
        return Verdict(False, "the carrier would have too little time to collect")
    if now >= tx["CancelAfter"]:
        return Verdict(False, "the factor may already have taken it back")
    name = currency_name(held["currency"])
    return Verdict(True, f"{held['value']} {name} locked for the carrier until "
                         f"{iso_time(tx['FinishAfter'])}", stamped.details)


# ------------------------------------------------- a standing assignment

def standing_uri(root: Union[str, bytes]) -> str:
    """The URI a standing assignment's NFT carries, in hex as the ledger stores it."""
    return (STANDING_PREFIX + hex32(root)).encode("ascii").hex().upper()


def build_standing(carrier: str, factor: str, since: str) -> Packet:
    """
    The record behind a standing assignment: this carrier assigns every
    invoice it bills to this factor, from `since` (a date, YYYY-MM-DD) until
    the factor releases it. The record stays with the two of them.
    """
    if carrier == factor or not all(is_valid_classic_address(who) for who in (carrier, factor)):
        raise ValueError("the carrier and the factor must be two valid accounts")
    date.fromisoformat(since)
    return Packet({"carrier": carrier, "factor": factor, "since": since,
                   "covers": STANDING_COVERS, "pay_to": factor})


def read_standing(client: JsonRpcClient, carrier: str,
                  ledger_index: Optional[int] = None) -> Verdict:
    """
    Has this carrier assigned every invoice to a factor? A pass means one
    standing assignment is in force, as of the latest ledger or the one given.
    details: factor, nft_id, root, and moment, when the factor took it.

    The assignment is an NFT the carrier mints and the factor accepts. It
    cannot be sold on, and the carrier cannot burn it or take it back. It
    ends when the factor burns it or hands it back. So it is in force for as
    long as an account other than the carrier holds it.

    The first one counts. While it is in force, a later one changes nothing:
    details["later"] lists them.

    Raises LookupError if the server cannot show the carrier's whole history.
    "No assignment" is an answer a payer acts on, so it is never guessed.
    """
    until = _tip(client) if ledger_index is None else ledger_index
    prefix = STANDING_PREFIX.encode("ascii").hex().upper()
    held = []
    for mint in _mints(client, carrier, until, 0):
        if not (mint["plain"] and mint["uri"].startswith(prefix)):
            continue
        chain = _chain(client, mint, carrier, until)
        if chain[-1]["owner"] not in (None, carrier):
            held.append({"factor": chain[-1]["owner"], "nft_id": mint["nft_id"],
                         "root": bytes.fromhex(mint["uri"][len(prefix):]).decode("ascii"),
                         "moment": chain[-1]["moment"], "hash": chain[-1]["hash"]})
    if not held:
        return Verdict(False, "no standing assignment is in force", {"pay_to": carrier})
    first = held[0]
    return Verdict(True, f"every invoice of this carrier is assigned to {first['factor']}",
                   dict(first, pay_to=first["factor"],
                        later=[other["nft_id"] for other in held[1:]]))


def _under_standing(client: JsonRpcClient, carrier: str, chain: List[Dict[str, Any]],
                    until: Optional[int] = None) -> Tuple[str, Optional[str]]:
    """
    Who is to be paid for an invoice with this chain of title, and why
    nobody should be, if so. LookupError as read_standing() raises it.

    With no standing assignment it is the NFT's owner. With one in force, the
    factor is paid for an invoice the carrier still holds. An invoice sold to
    someone else before the assignment began stays with its buyer. One sold
    to someone else after it began is paid to nobody until that is sorted out.
    """
    owner = chain[-1]["owner"]
    standing = read_standing(client, carrier, until)
    if not standing:
        return owner, None
    factor = standing.details["factor"]
    if owner in (carrier, factor):
        return factor, None
    if chain[1]["moment"] < standing.details["moment"]:
        return owner, None
    return owner, (f"sold to {owner} while every invoice of this carrier was assigned to "
                   f"{factor}")


def verify_standing(client: JsonRpcClient, standing: Packet, nft_id: str) -> Verdict:
    """
    A pass means: this record is the standing assignment in force for its
    carrier, under this NFT, and the factor it names holds it now.
    """
    try:
        fields = standing.fields
        wanted = build_standing(fields["carrier"], fields["factor"], fields["since"]).fields
    except (KeyError, TypeError, ValueError):
        return Verdict(False, "the record is not a standing assignment")
    if fields != wanted:
        return Verdict(False, "the record is not a standing assignment")
    try:
        found = read_standing(client, fields["carrier"])
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    if not found:
        return found
    facts = found.details
    if facts["nft_id"] != nft_id:
        return Verdict(False, f"another assignment came first: {facts['nft_id']}", facts)
    if (facts["factor"], facts["root"]) != (fields["factor"], standing.root()):
        return Verdict(False, "the assignment in force is not this record", facts)
    return Verdict(True, found.reason, facts)


def assign_standing(client: JsonRpcClient, carrier: Wallet, standing: Packet) -> Dict[str, Any]:
    """
    The carrier's half: mint the assignment and offer it to the factor for
    nothing, in one transaction. It is not in force until the factor accepts.
    ValueError if one is already in force. Returns `nft_id` and `offer_id`.
    """
    if standing.fields.get("carrier") != carrier.address:
        raise ValueError("this wallet is not the carrier in the record")
    earlier = read_standing(client, carrier.address)
    if earlier:
        raise ValueError(f"already assigned to {earlier.details['factor']}")
    result = send(client, NFTokenMint(account=carrier.address, nftoken_taxon=0,
                                      uri=standing_uri(standing.root()), amount="0",
                                      destination=standing.fields["factor"]), carrier)
    return dict(receipt(result), nft_id=result["meta"]["nftoken_id"],
                offer_id=result["meta"]["offer_id"])


def accept_standing(client: JsonRpcClient, factor: Wallet, standing: Packet,
                    offer_id: str) -> Dict[str, Any]:
    """
    The factor's half. The offer is read first: it must be free, from the
    carrier in the record, to this factor, for the NFT that carries this
    record. ValueError otherwise.
    """
    offer = ask_patiently(client, LedgerEntry(index=offer_id, ledger_index="validated"),
                          "entryNotFound")["node"]
    nft = parse_nftoken_id(offer.get("NFTokenID", "0" * 64))
    if (offer.get("Amount") != "0" or offer.get("Owner") != standing.fields.get("carrier")
            or offer.get("Destination") != factor.address
            or standing.fields.get("factor") != factor.address
            or nft["issuer"] != offer.get("Owner") or nft["flags"] or nft["transfer_fee"]):
        raise ValueError("not accepting this offer: it is not this standing assignment")
    return send(client, NFTokenAcceptOffer(account=factor.address,
                                           nftoken_sell_offer=offer_id), factor)


def release_standing(client: JsonRpcClient, factor: Wallet, nft_id: str) -> Dict[str, Any]:
    """The factor ends the assignment by burning its NFT. Only its holder can."""
    return send(client, NFTokenBurn(account=factor.address, nftoken_id=nft_id), factor)
