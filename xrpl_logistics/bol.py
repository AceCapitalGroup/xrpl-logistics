"""
Bills of lading: the straight bill and the order bill.

A bill is a Packet (see record.py). Its root is signed at pickup by the
shipper's dock and the driver. A second Packet, the delivery record, is
signed by the driver and the receiver's dock. It carries the bill's root, so
the two records are chained.

A straight bill names who gets the freight. Nothing has to be handed over.

An order bill goes to whoever holds it. Here it is an NFT that the carrier
mints after pickup. Its URI names the bill's root. An endorsement is a sell
offer for zero to one named account, which that account accepts. At delivery
the holder gives the bill up: the delivery co-sign and the burn of the NFT
sit in ONE all-or-nothing Batch, so both are recorded or neither is.

    make_bill, make_delivery          the two records
    make_proof                        what to hand someone who will check them
    verify_straight_delivery          both co-signs, and the link between them
    verify_roadside                   USDOT number, VIN and seal, nothing else

    issue_order_bill                  the carrier mints the NFT, offered to the shipper
    endorse, accept_bill              pass it on
    verify_order_bill                 is this the original, and who holds it?
    who_held, verify_holder           the holder at any ledger, and the chain up to it
    build_release, check_release,
    submit_release                    delivery and surrender in one Batch
    verify_order_delivery             pickup, original, surrender and delivery

Every verifier wants the accounts and the ref named, and refuses the rest.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from xrpl.clients import JsonRpcClient
from xrpl.core import addresscodec
from xrpl.models.requests import AccountNFTs, LedgerEntry
from xrpl.models.transactions import (AccountSet, Batch, NFTokenAcceptOffer, NFTokenBurn,
                                      NFTokenCreateOffer, NFTokenMint)
from xrpl.models.transactions.batch import BatchFlag
from xrpl.models.transactions.nftoken_create_offer import NFTokenCreateOfferFlag
from xrpl.models.transactions.nftoken_mint import NFTokenMintFlag
from xrpl.wallet import Wallet

from .handoff import TF_INNER_BATCH_TXN, outer_problem, verify_cosign_batch
from .net import (account_history, ask_patiently, batch_inner, expiry_problem, fetch_tx,
                  fill_batch, iso_time, receipt, send, send_batch)
from .record import Packet, Verdict, hex32, verify_disclosure
from .stamp import as_stamp, build_memo, check_ref, parse_memo, verify_stamp

PICKUP, DELIVERY, ISSUE = "bol-pickup", "bol-delivery", "bol-issue"     # the kinds of stamp
STRAIGHT, ORDER = "straight", "order"
TEXT_FIELDS = ("bill_number", "shipper", "consignee", "carrier", "usdot", "vin", "commodity",
               "seal_number", "freight_terms")
# A bill may also carry any of these. Each is text. rate_root is the root of the rate
# confirmation, as 64 hex characters; counted_by says who loaded and counted the freight.
OPTIONAL_FIELDS = ("origin", "destination", "trailer_number", "mc", "po_number", "load_number",
                   "broker", "counted_by", "rate_root")
COUNTED_BY = ("shipper", "driver")
NO_SEAL = "none"                # what to write for a load that leaves unsealed
ROADSIDE_FIELDS = ("usdot", "vin", "seal_number")
URI_PREFIX = "xrpl-logistics:order-bill:"
MAX_FEE_DROPS = 100_000         # a release costs six times the base fee: 60 drops on testnet
BATCH_WINDOW = 20               # ledgers, about a minute: how long a release can be used
MAX_WINDOW = 40                 # the furthest end, in ledgers from now, that a party should accept

Root = Union[str, bytes]


# ----------------------------------------------------------------- the records

def make_bill(fields: Dict[str, Any]) -> Packet:
    """
    The bill as a Packet. Needs: bill_type ("straight" or "order"), pieces
    and weight_lb (whole numbers), document_sha256 (the digest of the scanned
    bill), and the texts in TEXT_FIELDS. It may also carry any of
    OPTIONAL_FIELDS, and nothing else. An unsealed load has seal_number
    NO_SEAL.
    """
    wanted = {"bill_type", "pieces", "weight_lb", "document_sha256", *TEXT_FIELDS}
    extra = set(fields) - wanted
    if wanted - set(fields) or extra - set(OPTIONAL_FIELDS):
        raise ValueError("a bill needs these fields: " + ", ".join(sorted(wanted))
                         + ". It may add: " + ", ".join(OPTIONAL_FIELDS))
    if not all(isinstance(fields[name], str) and fields[name] for name in extra):
        raise ValueError("these fields must be text: " + ", ".join(sorted(extra)))
    if fields.get("counted_by", COUNTED_BY[0]) not in COUNTED_BY:
        raise ValueError("counted_by must be 'shipper' or 'driver'")
    if "rate_root" in fields:
        fields = dict(fields, rate_root=hex32(fields["rate_root"]))
    if fields["bill_type"] not in (STRAIGHT, ORDER):
        raise ValueError("bill_type must be 'straight' or 'order'")
    if not all(isinstance(fields[name], str) and fields[name] for name in TEXT_FIELDS):
        raise ValueError("these fields must be text: " + ", ".join(TEXT_FIELDS))
    if not all(type(fields[name]) is int and fields[name] > 0 for name in ("pieces", "weight_lb")):
        raise ValueError("pieces and weight_lb must be whole numbers above zero")
    return Packet(dict(fields, document_sha256=hex32(fields["document_sha256"])))


def make_delivery(bill: Packet, seal_number: str, shortage: int = 0, damage: int = 0,
                  note: str = "", overage: int = 0, refused: int = 0) -> Packet:
    """
    The delivery record for a bill: its root, the pieces received, the seal
    number found on the doors, and the exceptions. All counts are pieces.
    shortage: on the bill but not on the truck. overage: on the truck but not
    on the bill. refused: on the truck, and the receiver would not take them.
    damage: taken, and damaged. The delivery is clean only if all four are
    zero, the seal is the one on the bill, and there is no note.
    """
    signed = bill.fields
    seal_match = seal_number == signed["seal_number"]
    exceptions = {"shortage": shortage, "damage": damage, "seal_match": seal_match, "note": note}
    if overage or refused:              # a record without them reads as it always did
        exceptions.update(overage=overage, refused=refused)
    exceptions["clean"] = (not shortage and not damage and not overage and not refused
                           and seal_match and not note)
    problem = _exceptions_problem(exceptions)
    received = signed["pieces"] - shortage + overage - refused if problem is None else 0
    if problem is None and (shortage > signed["pieces"] or received < damage):
        problem = "more pieces short, refused and damaged than were on the truck"
    if problem is not None:
        raise ValueError(problem)
    return Packet({"pickup_root": bill.root(), "pieces_received": received,
                   "seal_number": seal_number, "exceptions": exceptions})


def _exceptions_problem(value: Any) -> Optional[str]:
    """Why an exceptions field is malformed or contradicts itself. None if it is fine."""
    basic, more = {"shortage", "damage", "seal_match", "note", "clean"}, {"overage", "refused"}
    if not isinstance(value, dict) or set(value) not in (basic, basic | more):
        return ("exceptions must hold shortage, damage, seal_match, note and clean, and may "
                "add overage and refused together")
    counts = [name for name in ("shortage", "damage", "overage", "refused") if name in value]
    if not all(type(value[name]) is int and value[name] >= 0 for name in counts):
        return "shortage, damage, overage and refused must be whole numbers of pieces"
    if type(value["seal_match"]) is not bool or not isinstance(value["note"], str):
        return "seal_match must be true or false, and note must be text"
    clean = not any(value[name] for name in counts) and value["seal_match"]
    if value["clean"] is not (clean and not value["note"]):
        return "the exceptions contradict the word 'clean'"
    return None


def make_proof(bill: Packet, pickup_tx: str, mint_tx: Optional[str] = None,
               delivery: Optional[Packet] = None,
               delivery_tx: Optional[str] = None) -> Dict[str, Any]:
    """
    What a verifier needs besides the bill's root. It shows the type of the
    bill, the link and the exceptions, and no other field. Safe to hand on.
    """
    proof = {"pickup_tx": pickup_tx, "bill": bill.disclose(["bill_type"])}
    if mint_tx is not None:
        proof["mint_tx"] = mint_tx
    if delivery is not None:
        proof.update(delivery_tx=delivery_tx, delivery_root=delivery.root(),
                     delivery=delivery.disclose(["pickup_root", "exceptions"]))
    return proof


# ------------------------------------------------------- pieces of the verifiers

def _need_names(ref: Any, *accounts: Any) -> None:
    """Stop a caller who left a ref or an account open, or named one account twice."""
    if check_ref(ref) is None:
        raise ValueError("name the ref you expect")
    if not all(isinstance(a, str) and addresscodec.is_valid_classic_address(a) for a in accounts):
        raise ValueError("name every account you expect, as an XRPL address")
    if len(set(accounts)) != len(accounts):
        raise ValueError("the parties must be different accounts")


def _missing(proof: Any, *names: str) -> Optional[Verdict]:
    """A refusal if the proof lacks one of these parts, else None."""
    if not isinstance(proof, dict) or not all(proof.get(name) for name in names):
        return Verdict(False, "the proof needs " + ", ".join(names))
    return None


def _check_pickup(client: JsonRpcClient, bill_root: Root, proof: Dict[str, Any], bill_type: str,
                  shipper: str, driver: str, ref: str) -> Verdict:
    """The bill is of this type, and shipper and driver co-signed it at pickup."""
    shown = verify_disclosure(bill_root, proof["bill"])
    if not shown:
        return Verdict(False, f"the bill: {shown.reason}")
    if shown.details["fields"].get("bill_type") != bill_type:
        return Verdict(False, f"the bill is not shown to be a bill of type {bill_type!r}")
    return _check_cosign(client, "pickup", proof["pickup_tx"], bill_root, [shipper, driver],
                         PICKUP, ref)


def _check_cosign(client: JsonRpcClient, name: str, tx_hash: str, root: Root,
                  accounts: Sequence[str], kind: str, ref: str) -> Verdict:
    """verify_cosign_batch(), and no account signed that was not named."""
    signed = verify_cosign_batch(client, tx_hash, root, accounts, expected_kind=kind,
                                 expected_ref=ref, exact_accounts=True)
    return signed if signed else Verdict(False, f"{name}: {signed.reason}")


def _check_link(bill_root: Root, proof: Dict[str, Any]) -> Verdict:
    """The delivery record carries this bill's root, and says what was wrong with the freight."""
    try:
        shown = verify_disclosure(proof["delivery_root"], proof["delivery"])
    except ValueError as error:                 # delivery_root comes with the proof
        return Verdict(False, f"the delivery record: {error}")
    if not shown:
        return Verdict(False, f"the delivery record: {shown.reason}")
    fields = shown.details["fields"]
    if not {"pickup_root", "exceptions"} <= set(fields):
        return Verdict(False, "the delivery record must show its pickup root and its exceptions")
    if fields["pickup_root"] != hex32(bill_root):
        return Verdict(False, "the delivery record points at a different pickup root")
    problem = _exceptions_problem(fields["exceptions"])
    if problem is not None:
        return Verdict(False, f"the delivery record: {problem}")
    return Verdict(True, "linked", {"exceptions": fields["exceptions"]})


def _delivered(pickup: Verdict, closed: Dict[str, Any], link: Verdict,
               facts: Dict[str, Any]) -> Verdict:
    """The last word of both delivery verifiers. The order in time, then what was received."""
    if closed["ledger_index"] <= pickup.details["ledger_index"]:
        return Verdict(False, "the delivery is not later than the pickup")
    found = link.details["exceptions"]
    more = "".join(f", {word} {found[name]}" for name, word in (("overage", "over"),
                                                                ("refused", "refused"))
                   if found.get(name))
    state = "clean" if found["clean"] else (
        f"with exceptions (short {found['shortage']}, damaged {found['damage']}{more}, seal "
        f"{'matches' if found['seal_match'] else 'DOES NOT MATCH'}"
        f"{', and a note' if found['note'] else ''})")
    return Verdict(True, f"picked up {pickup.details['close_time_iso']}, delivered "
                         f"{closed['close_time_iso']}, {state}",
                   dict(facts, exceptions=found, pickup_time=pickup.details["close_time_iso"],
                        delivery_time=closed["close_time_iso"]))


# --------------------------------------------------------------- straight bill

def verify_straight_delivery(client: JsonRpcClient, bill_root: Root, proof: Dict[str, Any], *,
                             shipper: str, driver: str, receiver: str, ref: str) -> Verdict:
    """
    Check a straight bill from pickup to delivery.

    It passes only if the bill is a straight bill, shipper and driver (and
    nobody else) co-signed it at pickup, driver and receiver (and nobody
    else) co-signed the delivery record later on, and that record shows this
    bill's root and its exceptions. A pass does not mean the freight was
    fine: read details["exceptions"].
    """
    _need_names(ref, shipper, driver)
    _need_names(ref, driver, receiver)  # a shipper may be sending freight to itself
    refusal = _missing(proof, "pickup_tx", "bill", "delivery_tx", "delivery_root", "delivery")
    if refusal is not None:
        return refusal
    pickup = _check_pickup(client, bill_root, proof, STRAIGHT, shipper, driver, ref)
    if not pickup:
        return pickup
    link = _check_link(bill_root, proof)
    if not link:
        return link
    signed = _check_cosign(client, "delivery", proof["delivery_tx"], proof["delivery_root"],
                           [driver, receiver], DELIVERY, ref)
    if not signed:
        return signed
    return _delivered(pickup, signed.details, link, {})


def _plain(name: str, value: Any) -> Any:
    """A USDOT number without the letters newer ones end in. Anything else, as it is."""
    if name == "usdot" and isinstance(value, str):
        found = re.fullmatch(r"([0-9]{1,9})[A-Z]*", value)
        return int(found.group(1)) if found else value
    return value


def verify_roadside(client: JsonRpcClient, pickup_tx: str, shown: Dict[str, Any],
                    seen: Dict[str, str], *, driver: str, ref: str) -> Verdict:
    """
    What a roadside checker runs. `shown` is bill.disclose(ROADSIDE_FIELDS)
    from the driver. `seen` is what the checker reads off the truck: usdot,
    vin and seal_number.

    It passes only if the driver and at least one more account co-signed the
    pickup, `shown` holds those three fields and no other, they match the
    root that was signed, and they equal what is on the truck. The root comes
    from the ledger. The checker learns no name, no consignee and no freight
    terms. So it cannot tell whether the other account is a shipper's.
    """
    _need_names(ref, driver)
    if set(seen) != set(ROADSIDE_FIELDS):
        raise ValueError("say what is on the truck: " + ", ".join(ROADSIDE_FIELDS))
    try:
        entries = fetch_tx(client, pickup_tx)["tx_json"].get("RawTransactions")
        if not entries:
            return Verdict(False, "the pickup is not a Batch")
        root = parse_memo(entries[0]["RawTransaction"])["root"]
    except (LookupError, ValueError) as error:
        return Verdict(False, f"the pickup could not be read: {error}")
    # Not exact_accounts: the checker is not told who the other signer is.
    signed = verify_cosign_batch(client, pickup_tx, root, [driver], expected_kind=PICKUP,
                                 expected_ref=ref)
    if not signed:
        return signed
    matched = verify_disclosure(root, shown)
    if not matched:
        return matched
    fields = matched.details["fields"]
    if set(fields) != set(ROADSIDE_FIELDS):
        return Verdict(False, "the driver must show exactly " + ", ".join(ROADSIDE_FIELDS))
    for name in ROADSIDE_FIELDS:
        if _plain(name, fields[name]) != _plain(name, seen[name]):
            return Verdict(False, f"the {name} on the truck is not the one signed at pickup")
    return Verdict(True, f"USDOT number, VIN and seal are as signed at pickup, "
                         f"{signed.details['close_time_iso']}", {"fields": fields})


# ------------------------------------------------------- order bill: the token

def bill_uri(bill_root: Root) -> str:
    """The URI of an order bill, in hex, as the NFT holds it."""
    return (URI_PREFIX + hex32(bill_root)).encode("ascii").hex().upper()


def issue_order_bill(client: JsonRpcClient, carrier: Wallet, bill_root: Root, shipper: str,
                     ref: str, expires: int) -> Dict[str, Any]:
    """
    The carrier mints the bill and offers it to the shipper for nothing, in
    one transaction. The mint also stamps the root. The token can be passed
    on, and nothing else: the carrier can neither burn it in someone's hands
    nor change its URI.

    Returns the stamp, plus nft_id and offer_id. The offer ends at `expires`
    (Ripple seconds). Mint only after pickup, and only once for each bill.
    """
    result = send(client, NFTokenMint(
        account=carrier.address, nftoken_taxon=0, flags=NFTokenMintFlag.TF_TRANSFERABLE,
        uri=bill_uri(bill_root), memos=[build_memo(bill_root, ISSUE, ref)],
        amount="0", destination=shipper, expiration=expires), carrier)
    return dict(as_stamp(result), nft_id=result["meta"]["nftoken_id"],
                offer_id=result["meta"]["offer_id"])


def endorse(client: JsonRpcClient, holder: Wallet, nft_id: str, to: str,
            expires: int) -> Dict[str, Any]:
    """
    Offer the bill to one named account, for nothing. It changes hands when
    that account accepts. Returns the receipt, plus offer_id.

    Keep `expires` short. An offer nobody took stays on the ledger, and it
    works again if the bill ever comes back to the account that made it.
    """
    result = send(client, NFTokenCreateOffer(
        account=holder.address, nftoken_id=nft_id, amount="0", destination=to, expiration=expires,
        flags=NFTokenCreateOfferFlag.TF_SELL_NFTOKEN), holder)
    return dict(receipt(result), offer_id=result["meta"]["offer_id"])


def accept_bill(client: JsonRpcClient, wallet: Wallet, nft_id: str,
                offer_id: str) -> Dict[str, Any]:
    """
    Take a bill that was offered to this wallet. Accepting an offer pays its
    price, so the offer is read first, and refused with ValueError unless it
    gives this very bill to this very account for nothing.
    """
    offer = ask_patiently(client, LedgerEntry(index=offer_id, ledger_index="validated"),
                          "entryNotFound")["node"]
    wanted = {"LedgerEntryType": "NFTokenOffer", "NFTokenID": nft_id, "Amount": "0",
              "Destination": wallet.address, "Flags": int(NFTokenCreateOfferFlag.TF_SELL_NFTOKEN)}
    wrong = [name for name, value in wanted.items() if offer.get(name) != value]
    if wrong:
        raise ValueError("not accepting this offer: wrong " + ", ".join(wrong))
    return receipt(send(client, NFTokenAcceptOffer(
        account=wallet.address, nftoken_sell_offer=offer_id), wallet))


# ------------------------------------------------- order bill: who holds it

def _holds(client: JsonRpcClient, account: str, nft_id: str, ledger_index: Union[int, str]) -> bool:
    """True if the account holds the NFT in that ledger, read from the ledger's state."""
    marker = None
    while True:
        try:
            page = ask_patiently(client, AccountNFTs(account=account, ledger_index=ledger_index,
                                                     limit=400, marker=marker), "lgrNotFound")
        except LookupError as error:
            if str(error) == "actNotFound":
                return False
            raise
        if not page.get("validated"):
            raise LookupError("ledger not validated")
        if any(nft["NFTokenID"] == nft_id for nft in page["account_nfts"]):
            return True
        marker = page.get("marker")
        if marker is None:
            return False


def _move(entry: Dict[str, Any], nft_id: str) -> Optional[Tuple[str, Optional[str]]]:
    """(from, to) if this transaction moved the NFT, with None for a burn. Else None."""
    tx, meta = entry["tx_json"], entry["meta"]
    if meta["TransactionResult"] != "tesSUCCESS":
        return None
    if tx["TransactionType"] == "NFTokenBurn" and tx["NFTokenID"] == nft_id:
        return tx.get("Owner", tx["Account"]), None
    if tx["TransactionType"] != "NFTokenAcceptOffer":
        return None
    taken = {}                          # the offers this transaction used up, by their ID
    for node in meta["AffectedNodes"]:
        gone = node.get("DeletedNode", {})
        if gone.get("LedgerEntryType") == "NFTokenOffer" and (
                gone["FinalFields"]["NFTokenID"] == nft_id):
            taken[gone["LedgerIndex"]] = gone["FinalFields"]["Owner"]
    seller = taken.get(tx.get("NFTokenSellOffer"))
    buyer = taken.get(tx.get("NFTokenBuyOffer"))
    if seller is None and buyer is None:
        return None
    return seller or tx["Account"], buyer or tx["Account"]


def _step(event: str, giver: Optional[str], taker: Optional[str],
          entry: Dict[str, Any]) -> Dict[str, Any]:
    """One step of the endorsement chain."""
    return {"event": event, "from": giver, "to": taker, "tx": entry["hash"],
            "ledger_index": entry["ledger_index"], "tx_index": entry["meta"]["TransactionIndex"],
            "time": iso_time(entry["tx_json"]["date"])}


def _next_step(client: JsonRpcClient, nft_id: str, last: Dict[str, Any],
               ledger_index: int) -> Optional[Dict[str, Any]]:
    """The next move of the NFT after `last`, up to a ledger. None if it stayed put."""
    for entry in account_history(client, last["to"], last["ledger_index"], ledger_index):
        if (entry["ledger_index"], entry["meta"]["TransactionIndex"]) <= (
                last["ledger_index"], last["tx_index"]):
            continue
        move = _move(entry, nft_id)
        if move is not None:
            return _step("endorsed" if move[1] else "burned", move[0], move[1], entry)
    return None


def who_held(client: JsonRpcClient, mint_tx: str, ledger_index: int) -> Dict[str, Any]:
    """
    Who held a bill when a ledger closed, and every step that led there.

    Returns {"nft_id", "holder", "chain"}. The holder is None if the bill was
    not issued yet, or was burned. The chain is rebuilt from the holders' own
    transactions, one holder at a time, starting with the mint. The answer is
    then compared with the NFTs the last holder has in that ledger.

    Raises ValueError if mint_tx is not a mint, and LookupError if the server
    lacks part of the history or the two answers differ.
    """
    mint = fetch_tx(client, mint_tx)
    nft_id = mint.get("meta", {}).get("nftoken_id")
    if (not mint.get("validated") or mint["tx_json"]["TransactionType"] != "NFTokenMint"
            or mint["meta"]["TransactionResult"] != "tesSUCCESS" or not nft_id):
        raise ValueError("not a validated mint of an NFT")
    if ledger_index < mint["ledger_index"]:
        return {"nft_id": nft_id, "holder": None, "chain": []}
    chain = [_step("issued", None, mint["tx_json"]["Account"], mint)]
    while chain[-1]["to"] is not None:
        following = _next_step(client, nft_id, chain[-1], ledger_index)
        if following is None:
            break
        chain.append(following)
    holder = chain[-1]["to"]
    if _holds(client, holder or chain[-1]["from"], nft_id, ledger_index) != (holder is not None):
        raise LookupError("the transactions and the ledger's state do not agree on the holder")
    return {"nft_id": nft_id, "holder": holder, "chain": chain}


def verify_holder(client: JsonRpcClient, mint_tx: str, ledger_index: int,
                  expected_holder: str) -> Verdict:
    """
    Passes only if this account held the bill when that ledger closed. It
    does not ask whether mint_tx is the original bill, or a bill at all:
    verify_order_bill() does, and takes a ledger_index too.
    """
    _need_names("-", expected_holder)
    try:
        found = who_held(client, mint_tx, ledger_index)
    except (LookupError, ValueError) as error:
        return Verdict(False, f"the holder could not be worked out: {error}")
    if found["holder"] != expected_holder:
        return Verdict(False, f"at ledger {ledger_index} the holder was "
                              f"{found['holder'] or 'nobody'}", found)
    return Verdict(True, f"{expected_holder} held it at ledger {ledger_index}", found)


# ------------------------------------------------- order bill: is it the original?

def _creates(entry: Dict[str, Any], account: str) -> bool:
    """True if this transaction made the account. What the account did starts here."""
    made = [node.get("CreatedNode", {}) for node in entry["meta"]["AffectedNodes"]]
    return any(node.get("LedgerEntryType") == "AccountRoot"
               and node["NewFields"].get("Account") == account for node in made)


def _check_original(client: JsonRpcClient, bill_root: Root, mint_tx: str, pickup: Verdict,
                    carrier: str, ref: str) -> Verdict:
    """
    The mint is the carrier's own, for this bill, on safe terms, after the
    pickup, and the first one: a second bill for the same freight is refused.

    "First" means since the carrier's account was made, not since the pickup.
    Shipper and driver can sign the same pickup again, and a second bill
    issued after that one would look like the first.
    """
    issued = verify_stamp(client, mint_tx, bill_root, carrier, expected_kind=ISSUE,
                          expected_ref=ref, any_type=True)
    if not issued:
        return Verdict(False, f"the order bill: {issued.reason}")
    uri = bill_uri(bill_root)
    try:
        mint = fetch_tx(client, mint_tx)
        if mint["tx_json"]["TransactionType"] != "NFTokenMint" or mint["tx_json"].get("URI") != uri:
            return Verdict(False, "the order bill: not a mint of an NFT for this bill")
        # An NFT's ID starts with its flags, its transfer fee and its issuer.
        nft_id = mint["meta"].get("nftoken_id", "")
        issuer = addresscodec.decode_classic_address(carrier).hex().upper()
        if not nft_id.startswith(f"{int(NFTokenMintFlag.TF_TRANSFERABLE):04X}0000" + issuer):
            return Verdict(False, "the order bill: the NFT is not the carrier's, or the carrier "
                                  "kept a power over it, or it cannot be passed on")
        if mint["ledger_index"] <= pickup.details["ledger_index"]:
            return Verdict(False, "the order bill was issued before the pickup")
        whole, first = False, None
        for entry in account_history(client, carrier, -1, mint["ledger_index"]):
            whole = whole or _creates(entry, carrier)
            if (entry["tx_json"].get("URI") == uri
                    and entry["tx_json"]["TransactionType"] == "NFTokenMint"
                    and entry["meta"]["TransactionResult"] == "tesSUCCESS"):
                first = entry
                break
    except LookupError as error:
        return Verdict(False, f"the order bill: the server could not answer ({error})")
    if not whole:
        return Verdict(False, "the order bill: the server lacks the carrier's early history, so an "
                              "earlier bill cannot be ruled out")
    if first is None:
        return Verdict(False, "the order bill: the mint is missing from the carrier's history")
    if first["hash"] != mint["hash"]:
        return Verdict(False, "the order bill is a duplicate: the carrier issued an earlier one "
                              f"for this freight, {first['hash']}")
    return Verdict(True, "the original order bill", {"nft_id": nft_id})


def verify_order_bill(client: JsonRpcClient, bill_root: Root, proof: Dict[str, Any], *,
                      shipper: str, driver: str, carrier: str, holder: str, ref: str,
                      ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    What to run before taking an order bill, as a bank or a buyer would.

    It passes only if shipper and driver co-signed an order bill with this
    root at pickup, the NFT is the carrier's first for it, on safe terms, and
    `holder` has it in the named ledger (the latest unless told otherwise).
    """
    _need_names(ref, shipper, driver)
    _need_names(ref, carrier)           # a driver may be the carrier, and anyone the holder
    _need_names(ref, holder)
    refusal = _missing(proof, "pickup_tx", "bill", "mint_tx")
    if refusal is not None:
        return refusal
    pickup = _check_pickup(client, bill_root, proof, ORDER, shipper, driver, ref)
    if not pickup:
        return pickup
    original = _check_original(client, bill_root, proof["mint_tx"], pickup, carrier, ref)
    if not original:
        return original
    try:
        held = _holds(client, holder, original.details["nft_id"], ledger_index)
    except LookupError as error:
        return Verdict(False, f"the holder could not be read: {error}")
    if not held:
        return Verdict(False, f"{holder} does not hold this bill")
    return Verdict(True, f"the original order bill, held by {holder}", original.details)


# --------------------------------------- order bill: delivery against surrender

def build_release(client: JsonRpcClient, driver: str, receiver: str, delivery_root: Root,
                  nft_id: str, ref: str, *, window: int = BATCH_WINDOW) -> Batch:
    """
    The unsigned Batch that delivers against surrender. All or nothing:

      1. the driver stamps the delivery record
      2. the receiver stamps the same record
      3. the receiver burns the bill, which only its holder can do

    The driver submits it and pays. It must be approved and sent within
    `window` ledgers. That end is on every inner transaction too, so the
    receiver's approval covers it, and the driver cannot use it later.
    """
    _need_names(ref, driver, receiver)
    memo = build_memo(delivery_root, DELIVERY, ref)
    return fill_batch(client, Batch(
        account=driver, flags=BatchFlag.TF_ALL_OR_NOTHING, raw_transactions=[
            AccountSet(account=driver, memos=[memo]),
            AccountSet(account=receiver, memos=[memo]),
            NFTokenBurn(account=receiver, nftoken_id=nft_id)]), approvals=1, window=window)


def _release_problem(inner: Sequence[Dict[str, Any]], driver: str, receiver: str,
                     delivery_root: Root, nft_id: str, ref: str) -> Optional[str]:
    """
    Why these inner transactions are not exactly a release. None if they are.
    Only their sequence numbers are free, and when they expire, if they do.
    """
    memos = AccountSet(account=driver,
                       memos=[build_memo(delivery_root, DELIVERY, ref)]).to_xrpl()["Memos"]
    common = {"Fee": "0", "SigningPubKey": "", "Flags": TF_INNER_BATCH_TXN}
    wanted: List[Dict[str, Any]] = [
        dict(common, TransactionType="AccountSet", Account=driver, Memos=memos),
        dict(common, TransactionType="AccountSet", Account=receiver, Memos=memos),
        dict(common, TransactionType="NFTokenBurn", Account=receiver, NFTokenID=nft_id)]
    if len(inner) != len(wanted):
        return f"it holds {len(inner)} inner transactions, not {len(wanted)}"
    names = ("the driver's stamp", "the receiver's stamp", "the receiver's surrender")
    for name, got, want in zip(names, inner, wanted):
        free = {key: got[key] for key in ("Sequence", "LastLedgerSequence") if key in got}
        if ("Sequence" not in free or got != dict(want, **free)
                or not all(isinstance(value, int) for value in free.values())):
            return f"{name} is not as agreed"
    return None


def check_release(batch: Batch, driver: str, receiver: str, delivery_root: Root, nft_id: str,
                  ref: str, *, client: Optional[JsonRpcClient] = None,
                  max_window: int = MAX_WINDOW) -> Verdict:
    """
    What each party runs before signing: this delivery, this surrender, and
    nothing else, inside or on the Batch itself.

    Every inner transaction must have an end, so an approval cannot be kept
    for later. Give a client, and an end more than `max_window` ledgers away,
    or already past, is refused too. Without one, how far off it is goes
    unchecked: details["expiry_checked"] is False, and details["last_ledger"]
    is the last ledger in which the approval can be used.
    """
    _need_names(ref, driver, receiver)
    if batch.account != driver or batch._flags_to_int() != int(BatchFlag.TF_ALL_OR_NOTHING):
        return Verdict(False, "not an all-or-nothing Batch from the driver")
    problem = outer_problem(batch.to_xrpl())
    if problem is not None:
        return Verdict(False, problem)
    if int(batch.fee or 0) > MAX_FEE_DROPS:     # the receiver's approval does not cover the fee
        return Verdict(False, f"the fee is {batch.fee} drops, far more than a release costs")
    problem = (_release_problem([tx.to_xrpl() for tx in batch.raw_transactions], driver, receiver,
                                delivery_root, nft_id, ref)
               or expiry_problem(client, batch, max_window))
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, "a delivery co-sign and the surrender of the bill, all or nothing",
                   {"last_ledger": min(tx.last_ledger_sequence for tx in batch.raw_transactions),
                    "expiry_checked": client is not None})


def submit_release(client: JsonRpcClient, batch: Batch, driver: Wallet, receiver: str,
                   delivery_root: Root, nft_id: str, ref: str, *,
                   max_window: int = MAX_WINDOW) -> Dict[str, Any]:
    """
    The driver signs and submits, once the receiver has approved with
    net.sign_batch_v1_1. Returns the receipt, plus `inner`, the hashes of the
    two stamps and the burn.

    Raises ValueError, and signs nothing, if the Batch is not exactly the
    agreed release, or fails check_release() in any other way. Raises
    net.BatchNotApplied if the receiver did not hold
    the bill: then nothing was recorded, and the doors stay shut.
    """
    verdict = check_release(batch, driver.address, receiver, delivery_root, nft_id, ref,
                            client=client, max_window=max_window)
    if not verdict:
        raise ValueError(f"not signing this Batch: {verdict.reason}")
    result = send_batch(client, batch, driver)
    return dict(receipt(result), inner=[inner["hash"] for inner in result["inner"]])


def _check_release(client: JsonRpcClient, proof: Dict[str, Any], nft_id: str, driver: str,
                   receiver: str, ref: str) -> Verdict:
    """The release Batch as the ledger has it: right shape, and every part applied."""
    try:
        outer = fetch_tx(client, proof["delivery_tx"])
    except LookupError as error:
        return Verdict(False, f"release: transaction not found ({error})")
    tx, facts = outer["tx_json"], receipt(outer)
    if (not facts["validated"] or facts["result"] != "tesSUCCESS" or facts["type"] != "Batch"
            or not tx.get("Flags", 0) & BatchFlag.TF_ALL_OR_NOTHING or "Delegate" in tx):
        return Verdict(False, "release: not a validated all-or-nothing Batch")
    problem = outer_problem(tx) or _release_problem(
        [entry["RawTransaction"] for entry in tx["RawTransactions"]], driver, receiver,
        proof["delivery_root"], nft_id, ref)
    if problem is not None:
        return Verdict(False, f"release: {problem}")
    try:
        batch_inner(client, outer)
    except LookupError as error:
        return Verdict(False, f"release: the Batch landed but recorded nothing: {error}")
    return Verdict(True, "released against surrender", facts)


def verify_order_delivery(client: JsonRpcClient, bill_root: Root, proof: Dict[str, Any], *,
                          shipper: str, driver: str, carrier: str, receiver: str,
                          ref: str) -> Verdict:
    """
    Check an order bill from pickup to surrender.

    It passes only if shipper and driver co-signed an order bill at pickup,
    the NFT is the carrier's first for it, and one Batch holds, and really
    applied, the delivery co-sign by driver and receiver and the receiver's
    burn of that NFT. Only a holder can burn it, and only once. So a pass
    means the receiver held the bill, and there is no second delivery like it.
    """
    _need_names(ref, shipper, driver)
    _need_names(ref, driver, receiver)  # the receiver may be the shipper, taking it back
    _need_names(ref, carrier)
    refusal = _missing(proof, "pickup_tx", "bill", "mint_tx", "delivery_tx", "delivery_root",
                       "delivery")
    if refusal is not None:
        return refusal
    pickup = _check_pickup(client, bill_root, proof, ORDER, shipper, driver, ref)
    if not pickup:
        return pickup
    original = _check_original(client, bill_root, proof["mint_tx"], pickup, carrier, ref)
    if not original:
        return original
    link = _check_link(bill_root, proof)
    if not link:
        return link
    released = _check_release(client, proof, original.details["nft_id"], driver, receiver, ref)
    if not released:
        return released
    return _delivered(pickup, released.details, link, original.details)
