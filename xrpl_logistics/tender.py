"""
A load tender the dock can check.

The problem is often called double brokering: a broker hires one carrier, and
that carrier, or a thief posing as it, quietly hands the load to someone else.
Two things on the ledger say who was hired:

  1. The rate confirmation, co-signed by broker and carrier in one Batch
     (handoff.cosign_batch, kind "tender", ref = the public load id). It says
     what was agreed, by whom and when. It never changes.
  2. The tender NFT. The broker issues it to the hired carrier, and its URI
     names the root of that rate confirmation. It says whether the tender
     still stands. It is minted without the transferable flag, so the carrier
     cannot sell it or give it away, and burnable, so the broker can cancel.

Neither is enough alone. check_pickup() is what the shipper's dock runs, and
it wants both, plus a fresh signature from whoever is standing there.

    tender_load          the broker mints the tender and offers it to one carrier
    accept_tender        the carrier takes it
    offer_to_take_back   the broker offers one drop for it, the only way back
    give_back            the carrier accepts that offer
    burn_tender          the broker cancels it, or the holder drops it
    find_tender          look for a tender in an account
    new_challenge        the dock makes a one-time code
    answer_challenge     the carrier signs the code, and so does the driver
    check_pickup         the dock's check of the carrier
    check_truck          the same, plus the driver and the truck at the door

The ledger cannot see freight move. A carrier that signs the dock's code for
another truck still passes. docs/modules/tender.md lists what gets through.
"""
from __future__ import annotations

import secrets
from typing import Any, Dict, Mapping, Optional, Tuple, Union

from xrpl.clients import JsonRpcClient
from xrpl.models.requests import AccountNFTs, LedgerEntry
from xrpl.models.transactions import (NFTokenAcceptOffer, NFTokenBurn, NFTokenCreateOffer,
                                      NFTokenMint, NFTokenMintFlag)
from xrpl.utils import str_to_hex
from xrpl.wallet import Wallet

from .handoff import sign_detached, verify_cosign_batch, verify_detached
from .net import ask_patiently, iso_time, ledger_time, receipt, ripple_now, send
from .driverkey import verify_on_roster
from .identity import usdot_number
from .record import Verdict, hex32, verify_disclosure
from .stamp import check_ref

KIND = "tender"                 # the kind of the co-signed rate confirmation
CHALLENGE_KIND = "dock-check"   # the kind of the carrier's answer at the dock
URI_PREFIX = "xrpl-logistics/v1/tender/"
MAX_CLOCK_GAP = 60              # seconds the ledger that was read may be from the dock's clock


# ---------------------------------------------------------------- the tender

def tender_uri(root: Union[str, bytes]) -> str:
    """The URI of a tender NFT, as the hex the ledger stores. It holds the packet root, no more."""
    return str_to_hex(URI_PREFIX + hex32(root)).upper()


def tender_load(client: JsonRpcClient, broker: Wallet, carrier_address: str,
                root: Union[str, bytes], accept_by: Optional[int] = None) -> Dict[str, Any]:
    """
    Mint a tender and offer it to one carrier for nothing, in one transaction.

    root       the root of the rate confirmation packet
    accept_by  Ripple seconds. After that the carrier can no longer take it.

    Returns the receipt() facts plus `nft_id` and `offer_id`.
    """
    result = send(client, NFTokenMint(
        account=broker.address, nftoken_taxon=0, flags=NFTokenMintFlag.TF_BURNABLE,
        uri=tender_uri(root), amount="0", destination=carrier_address,
        expiration=accept_by), broker)
    return dict(receipt(result), nft_id=result["meta"]["nftoken_id"],
                offer_id=result["meta"]["offer_id"])


def _offer(client: JsonRpcClient, offer_id: str) -> Dict[str, Any]:
    """An NFT offer as the ledger holds it. Raises LookupError if there is none."""
    return ask_patiently(client, LedgerEntry(index=offer_id, ledger_index="validated"),
                         "entryNotFound")["node"]


def accept_tender(client: JsonRpcClient, carrier: Wallet, offer_id: str) -> Dict[str, Any]:
    """
    The carrier takes the tender. Only the account named in the offer can.

    Accepting an offer pays its price, so the offer is read first, and one
    that is not free is refused with ValueError.
    """
    if _offer(client, offer_id).get("Amount") != "0":
        raise ValueError("not accepting this offer: a tender is free, and this has a price")
    return send(client, NFTokenAcceptOffer(account=carrier.address,
                                           nftoken_sell_offer=offer_id), carrier)


def offer_to_take_back(client: JsonRpcClient, broker: Wallet, nft_id: str,
                       holder_address: str) -> Dict[str, Any]:
    """
    The broker offers to take a tender back. The holder cannot start this:
    the ledger refuses any offer it makes, even one to the broker. The price
    is one drop, because a buy offer may not be zero.

    Returns the receipt() facts plus `offer_id`, which the holder needs.
    """
    result = send(client, NFTokenCreateOffer(account=broker.address, nftoken_id=nft_id,
                                             owner=holder_address, amount="1"), broker)
    return dict(receipt(result), offer_id=result["meta"]["offer_id"])


def give_back(client: JsonRpcClient, holder: Wallet, offer_id: str) -> Dict[str, Any]:
    """
    The holder accepts the broker's offer, and the tender goes back to the broker.

    The offer is read first. One for an NFT that was not minted as a tender is
    refused with ValueError: it would sell something else for a drop.
    """
    flags = int(_offer(client, offer_id)["NFTokenID"][:4], 16)      # an NFT's ID starts with them
    if flags != NFTokenMintFlag.TF_BURNABLE:
        raise ValueError("not accepting this offer: it is for an NFT that is not a tender")
    return send(client, NFTokenAcceptOffer(account=holder.address,
                                           nftoken_buy_offer=offer_id), holder)


def burn_tender(client: JsonRpcClient, wallet: Wallet, nft_id: str,
                holder_address: str) -> Dict[str, Any]:
    """
    Destroy a tender. The broker does this to cancel, wherever the tender is
    and without asking the holder. The holder does it to drop the load.
    """
    owner = None if holder_address == wallet.address else holder_address
    return send(client, NFTokenBurn(account=wallet.address, nftoken_id=nft_id, owner=owner),
                wallet)


def find_tender(client: JsonRpcClient, account: str,
                nft_id: str) -> Tuple[Optional[Dict[str, Any]], int]:
    """
    Look for an NFT among those an account holds in the latest validated
    ledger. Returns (the NFT as the ledger describes it, or None if it is not
    there, and the index of the ledger that was read). Every page is read
    from that one ledger.
    """
    ledger_index: Union[int, str] = "validated"
    marker = None
    while True:
        page = ask_patiently(client, AccountNFTs(account=account, ledger_index=ledger_index,
                                                 marker=marker), "lgrNotFound")
        if not page.get("validated"):
            raise LookupError("ledger not validated")
        ledger_index, marker = page["ledger_index"], page.get("marker")
        for nft in page["account_nfts"]:
            if nft["NFTokenID"] == nft_id:
                return nft, ledger_index
        if marker is None:
            return None, ledger_index


# --------------------------------------------------------------- at the dock

def new_challenge() -> str:
    """A one-time code. The dock makes a new one for every truck and never uses it twice."""
    return "dock-" + secrets.token_hex(16)


def answer_challenge(carrier: Wallet, root: Union[str, bytes], challenge: str,
                     good_for: int = 300, *, network: str = "testnet") -> Dict[str, Any]:
    """
    The carrier's answer to the dock's code: a signature over the code and
    the rate confirmation root. Needs no network. `good_for` is in seconds.
    For check_truck() the driver's key signs the same code in the same way.
    `network` is where the load is: the answer is refused on the other one.
    """
    return sign_detached(carrier, root, CHALLENGE_KIND, [carrier.address],
                         ripple_now() + good_for, challenge, network=network)


def _nft_problem(nft: Optional[Dict[str, Any]], root: Union[str, bytes],
                 broker: str) -> Optional[str]:
    """Why an NFT found in the carrier's account is not this load's tender. None if it is."""
    if nft is None:
        return "this account does not hold the tender"
    if nft["Issuer"] != broker:
        return f"the tender was issued by {nft['Issuer']}, not by {broker}"
    if nft["Flags"] != NFTokenMintFlag.TF_BURNABLE:
        return "the NFT was not minted as a tender: burnable, and nothing else"
    if nft.get("URI") != tender_uri(root):
        return "the tender is for a different rate confirmation"
    return None


def check_pickup(client: JsonRpcClient, nft_id: str, cosign_hash: str, root: Union[str, bytes],
                 *, broker: str, carrier: str, ref: str, challenge: str,
                 answer: Dict[str, Any], agent: Optional[str] = None,
                 agent_shown: Optional[Dict[str, Any]] = None) -> Verdict:
    """
    What the shipper's dock runs before it loads a truck.

    The visitor may supply these. The check does not trust them:
      nft_id, cosign_hash, root   the tender, the co-sign, the packet root
      carrier                     the account the visitor says it is
      answer                      from answer_challenge()

    The dock must have these for itself, and never take them from the visitor:
      broker      the broker's account, from the shipper's own order
      ref         the public load id, from the same order
      challenge   from new_challenge(), made for this truck a moment ago

    It passes only if all of this holds:
      1. The answer is a good signature over this challenge and this root, by
         a key that speaks for `carrier` now.
      2. `carrier` holds the NFT in the latest validated ledger, and that
         ledger is within MAX_CLOCK_GAP seconds of this device's clock.
      3. The NFT was issued by `broker`, was minted as a tender, and names
         this root. An NFT minted by the broker's authorized minter counts as
         the broker's own: the NFT does not show the difference.
      4. The rate confirmation with this root was co-signed by exactly
         `broker` and `carrier`, with kind "tender" and this ref.

    A dispatcher may have signed the rate confirmation for the carrier. Then
    name its account as `agent` and give `agent_shown`, its proof from the
    carrier's roster (driverkey.show_driver). Point 4 becomes: co-signed by
    exactly `broker` and `agent`, and the carrier's roster in that ledger
    lists `agent` for records of kind "tender". Points 1 to 3 do not change:
    the carrier itself holds the tender and answers the code.
    """
    if check_ref(ref) is None or check_ref(challenge) is None:
        raise ValueError("name the load's ref and the challenge")
    try:
        root = hex32(root)
    except ValueError as error:
        return Verdict(False, str(error))
    answered = verify_detached(answer, client, expected_kind=CHALLENGE_KIND,
                               expected_ref=challenge)
    if not answered:
        return Verdict(False, f"the dock's code was not answered: {answered.reason}")
    if answer["signer"] != carrier or answer["body"]["root"] != root:
        return Verdict(False, "the answer is from another account or for another load")

    try:
        nft, ledger_index = find_tender(client, carrier, nft_id)
        as_of = ledger_time(client, ledger_index)
    except LookupError as error:
        return Verdict(False, f"the server could not say what {carrier} holds ({error})")
    gap = abs(ripple_now() - as_of)
    if gap > MAX_CLOCK_GAP:
        return Verdict(False, f"the server's ledger and this device's clock are {gap} seconds "
                              "apart, so the answer may be old")
    problem = _nft_problem(nft, root, broker)
    if problem is not None:
        return Verdict(False, problem)

    signed = verify_cosign_batch(client, cosign_hash, root, [broker, agent or carrier],
                                 expected_kind=KIND, expected_ref=ref, exact_accounts=True)
    if not signed:
        return Verdict(False, f"the rate confirmation was refused: {signed.reason}")
    by = "co-signed with the broker"
    if agent is not None:
        listed = verify_on_roster(client, carrier, agent, agent_shown or {},
                                  signed.details["ledger_index"], KIND)
        if not listed:
            return Verdict(False, "the rate confirmation was signed by an account the carrier "
                                  f"had not listed for it: {listed.reason}")
        by = "co-signed by the broker and the carrier's listed agent"
    return Verdict(True, f"{carrier} holds the tender as of {iso_time(as_of)}, {by} "
                         f"at {signed.details['close_time_iso']}",
                   {"nft_id": nft_id, "broker": broker, "carrier": carrier, "ref": ref,
                    "root": root, "ledger_index": ledger_index, "agent": agent,
                    "as_of": iso_time(as_of), "cosigned_at": signed.details["close_time_iso"]})


def _same(name: str, agreed: Any, seen: Any) -> bool:
    """Equal values. For a USDOT number, equal digits: the letters after it are not on the door."""
    if name == "usdot" and usdot_number(agreed) is not None:
        return usdot_number(agreed) == usdot_number(seen)
    return agreed == seen


def check_truck(client: JsonRpcClient, nft_id: str, cosign_hash: str, root: Union[str, bytes],
                *, driver: str, driver_answer: Dict[str, Any], driver_shown: Dict[str, Any],
                seen: Mapping[str, Any], shown: Dict[str, Any], **pickup: Any) -> Verdict:
    """
    check_pickup(), and then the driver and the truck at the door. check_pickup
    alone shows that the hired carrier answered. It can answer from its office
    for a truck that is not its own.

    The visitor may supply these:
      driver          the account of the key on the driver's phone
      driver_answer   answer_challenge() by that key, over the same code
      driver_shown    the driver's proof from the carrier's roster
      shown           fields of the rate confirmation, disclosed by the carrier
                      (Packet.disclose). It need not show the rate.

    The dock supplies `seen`: what the clerk read off the truck with their own
    eyes, such as {"usdot": ..., "trailer_number": ..., "vin": ...}. Never
    copy it from the visitor's screen.

    Everything else is passed to check_pickup(). On top of that check, it
    passes only if all of this holds:
      5. The driver's key signed this code for this root.
      6. The carrier's roster lists that key now.
      7. `shown` is part of this rate confirmation, and every field in `seen`
         is in it with the same value. Of `usdot` only the digits count: a
         rate confirmation may say 0000000C where the door says 0000000.

    A carrier that lists a second trucker's key on its own roster still
    passes. That leaves its own dated statement that the trucker was its
    driver. Someone still has to look at the driver's photo ID.
    """
    if not seen:
        raise ValueError("name what was read off the truck, such as the USDOT number")
    hired = check_pickup(client, nft_id, cosign_hash, root, **pickup)
    if not hired:
        return hired
    carrier, challenge = pickup["carrier"], pickup["challenge"]
    answered = verify_detached(driver_answer, client, expected_kind=CHALLENGE_KIND,
                               expected_ref=challenge)
    if not answered:
        return Verdict(False, f"the driver did not answer the dock's code: {answered.reason}")
    if driver_answer["signer"] != driver or driver_answer["body"]["root"] != hired.details["root"]:
        return Verdict(False, "the driver's answer is from another key or for another load")
    listed = verify_on_roster(client, carrier, driver, driver_shown, kind=CHALLENGE_KIND)
    if not listed:
        return Verdict(False, f"the driver: {listed.reason}")
    packet = verify_disclosure(hired.details["root"], shown)
    if not packet:
        return Verdict(False, f"the rate confirmation fields: {packet.reason}")
    agreed = packet.details["fields"]
    for name, value in seen.items():
        if name not in agreed:
            return Verdict(False, f"the rate confirmation was not shown to name a {name}")
        if not _same(name, agreed[name], value):
            return Verdict(False, f"the {name} on the truck is {value!r}, and the rate "
                                  f"confirmation says {agreed[name]!r}")
    return Verdict(True, f"{hired.reason}. The driver's key is on the carrier's roster, and the "
                         f"truck matches the rate confirmation on {', '.join(sorted(seen))}",
                   dict(hired.details, driver=driver, matched=sorted(seen),
                        roster=listed.details))
