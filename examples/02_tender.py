"""
A load tender that cannot be re-brokered, start to finish, on an XRPL test network.

  1. A broker tenders a made-up load to one carrier: an NFT the carrier
     cannot pass on, and a rate confirmation both of them co-sign.
  2. The shipper's dock checks the truck in front of it, and it passes.
  3. Everyone else who tries the same check is refused.
  4. The carrier, an outsider and a helper try to move the tender. The ledger
     refuses each one, and the result codes are recorded.
  5. The one way back: the broker makes an offer and the carrier accepts it.
  6. The broker cancels a tender without asking the carrier.
  7. The carrier drops a load by burning the tender.
  8. The exception: an account the broker has named as its minter can take
     the tender and sell it on. The dock refuses both. But it can also mint a
     cancelled tender again, and that one passes.

Every name, number and document in here is fake.

Usage:  python examples/02_tender.py            (testnet)
        python examples/02_tender.py devnet
"""
import hashlib
import os
import secrets
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.core import addresscodec  # noqa: E402
from xrpl.models.requests import AccountInfo, Ledger, Tx  # noqa: E402
from xrpl.models.transactions import (  # noqa: E402
    AccountSet, AccountSetAsfFlag, NFTokenAcceptOffer, NFTokenBurn, NFTokenCreateOffer,
    NFTokenCreateOfferFlag, NFTokenMint, NFTokenMintFlag,
)
from xrpl.transaction import autofill_and_sign  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import driverkey, handoff, tender  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    Run, ask, ask_patiently, connect, expect_refusal, fetch_tx, make_wallets, network_of,
    receipt, retry_connection, ripple_now, send, wait_until,
)
from xrpl_logistics.record import Packet, Verdict  # noqa: E402

NOT_TRANSFERABLE = "tefNFTOKEN_IS_NOT_TRANSFERABLE"


def rate_confirmation():
    """Made-up rate terms. The packet stays with the broker, the carrier and the shipper."""
    return Packet({
        "load": "LOAD-TEST-0002",
        "broker": {"name": "Example Brokerage LLC", "usdot": "0000001", "docket": "MC 000001"},
        "carrier": {"name": "Example Carrier LLC", "docket": "MC 000000"},
        "usdot": "0000000", "truck_vin": "TESTVIN0000000000", "trailer_number": "TRL-TEST-0002",
        "payment_terms": "Net 30 days. Quick pay in 2 days for a 2% fee.",
        "rate": {"amount": "1850.00", "currency": "USD"},
        "pickup": {"place": "Example Dock A", "window": "2027-01-05T08:00/12:00"},
        "delivery": {"place": "Example Dock B", "window": "2027-01-06T08:00/16:00"},
        "terms": "The carrier hauls this load itself. No re-brokering.",
    })


class Codes:
    """Runs what the ledger must refuse, and keeps the exact result codes."""

    def __init__(self, client, run):
        self.client, self.run, self.seen, self.unlisted = client, run, {}, []

    def at_the_door(self, name, tx, wallet):
        """
        For a tef code. The server turns the transaction away before it
        reaches a ledger, so there is no fee and nothing to look up.
        never_landed() makes sure later.
        """
        signed = retry_connection(lambda: autofill_and_sign(tx, self.client, wallet))
        self.record(name, expect_refusal(self.client, signed), NOT_TRANSFERABLE)
        self.unlisted.append(signed)
        return signed

    def on_the_ledger(self, name, code, tx, wallet):
        """For a tec code. The transaction lands, costs its fee and does nothing."""
        self.record(name, expect_refusal(self.client, tx, wallet), code)

    def record(self, name, refusal, code):
        """Keep a code. The run stops if it is not the expected one."""
        self.run.refused(name, refusal, code)
        self.seen[name] = refusal.code

    def never_landed(self):
        """Wait until the refused transactions can no longer land, then look for each one."""
        last = max(tx.last_ledger_sequence for tx in self.unlisted)
        while ask(self.client, Ledger(ledger_index="validated"))["ledger_index"] <= last:
            time.sleep(3)
        for tx in self.unlisted:
            try:                    # a server can remember what it turned away: not validated
                landed = ask(self.client, Tx(transaction=tx.get_hash())).get("validated")
            except LookupError as error:
                if str(error) != "txnNotFound":
                    raise
                landed = False
            if landed:
                raise SystemExit(f"FAILED: {tx.get_hash()} is on the ledger")
        self.run.check("the attempts turned away at the door never landed",
                       Verdict(True, f"none of the {len(self.unlisted)} is on the ledger, and "
                                     "their last ledger has passed"))


def offer_id(tx):
    """The ID the offer in an NFTokenCreateOffer would have: a hash of its owner and sequence."""
    owner = addresscodec.decode_classic_address(tx.account)
    raw = b"\x00q" + owner + tx.sequence.to_bytes(4, "big")
    return hashlib.sha512(raw).hexdigest()[:64].upper()


def settle(client, result):
    """Wait until every public server should have the ledger that holds this result."""
    wait_until(client, receipt(result)["close_time"] + 10)


def owned(client, wallets, ledger_index):
    """How many reserve-bearing objects each account owns, as of one ledger."""
    return {role: ask_patiently(client, AccountInfo(account=wallet.address,
                                                    ledger_index=ledger_index),
                                "lgrNotFound")["account_data"]["OwnerCount"]
            for role, wallet in wallets.items()}


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    codes = Codes(client, run)
    print(f"Connected to {network}. Making four wallets from one faucet call...")
    broker, carrier, outsider, helper = make_wallets(client, 4, xrp_each=10)
    wallets = {"broker": broker.address, "hired_carrier": carrier.address,
               "outsider": outsider.address, "helper": helper.address}
    for role, address in wallets.items():
        print(f"  {role:15} {address}")
    pair = {"broker": broker, "carrier": carrier}
    reserves = {}

    packet = rate_confirmation()
    root = packet.root()
    ref = "load-" + secrets.token_hex(6)    # a public load id. The load number stays private.
    print(f"\nThe rate confirmation is a packet of {len(packet.fields)} "
          f"fields. All of it is fake.\n  root {root}\n  ref  {ref}")

    def hire(number):
        """Tender the load to the carrier, who accepts. Returns the NFT's ID and the acceptance."""
        offered = run.step(f"tender {number}: broker mints and offers", tender.tender_load(
            client, broker, carrier.address, root, accept_by=ripple_now() + 3600))
        if number == 1:
            reserves["tender offered"] = owned(client, pair, offered["ledger_index"])
            codes.on_the_ledger(
                "an outsider accepts the offer made to the carrier", "tecNO_PERMISSION",
                NFTokenAcceptOffer(account=outsider.address,
                                   nftoken_sell_offer=offered["offer_id"]), outsider)
        taken = run.step(f"tender {number}: carrier accepts", tender.accept_tender(
            client, carrier, offered["offer_id"]))
        return offered["nft_id"], taken

    def at_dock(name, visitor, expect, nft_id, claims=None, **changed):
        """One truck at the dock: a fresh code, the visitor's answer, the check."""
        challenge = tender.new_challenge()
        facts = {"broker": broker.address, "carrier": claims or visitor.address, "ref": ref,
                 "challenge": challenge,
                 "answer": tender.answer_challenge(visitor, root, challenge,
                                                   network=network_of(client))}
        facts.update(changed)
        run.check(name, tender.check_pickup(client, nft_id, signed["hash"], root, **facts),
                  expect=expect)
        return facts

    print("\n1. Tender the load")
    first, taken = hire(1)
    reserves["tender accepted"] = owned(client, pair, taken["ledger_index"])
    signed = run.step("rate confirmation co-signed", handoff.cosign_batch(
        client, [broker, carrier], root, tender.KIND, ref))
    settle(client, fetch_tx(client, signed["hash"]))

    print("\n2. The dock checks the hired carrier")
    passed = at_dock("the hired carrier at the dock", carrier, True, first)

    print("\n2b. The dock checks the driver and the truck as well")
    driver = Wallet.create()                # a key on the driver's phone. It needs no account.
    roster = driverkey.make_roster(carrier.address, [driver.address])
    listed = run.step("carrier publishes its driver list",
                      driverkey.publish_roster(client, carrier, roster))
    settle(client, fetch_tx(client, listed["hash"]))
    door = {"usdot": "0000000", "trailer_number": "TRL-TEST-0002"}     # read off the truck

    def truck(name, expect, seen, key=driver):
        """check_truck: the carrier, the driver's key, and the numbers on the truck."""
        code = tender.new_challenge()
        run.check(name, tender.check_truck(
            client, first, signed["hash"], root, broker=broker.address,
            carrier=carrier.address, ref=ref, challenge=code,
            answer=tender.answer_challenge(carrier, root, code, network=network_of(client)),
            driver=key.address,
            driver_answer=tender.answer_challenge(key, root, code, network=network_of(client)),
            driver_shown=driverkey.show_driver(roster, driver.address), seen=seen,
            shown=packet.disclose(sorted(door))), expect=expect)       # no rate in it
    truck("the hired carrier's driver, in the truck on the rate confirmation", True, door)
    truck("the carrier answers, and the trailer at the door is another one", False,
          dict(door, trailer_number="TRL-OTHER-0001"))
    truck("the carrier answers, and the driver is not on its list", False, door, key=outsider)

    print("\n3. The dock refuses everyone else")
    at_dock("an outsider, under its own account", outsider, False, first)
    borrowed = Wallet(outsider.public_key, outsider.private_key, master_address=carrier.address)
    at_dock("an outsider claiming to be the carrier", borrowed, False, first)
    at_dock("an outsider replaying the carrier's old answer", outsider, False, first,
            claims=carrier.address, answer=passed["answer"])
    at_dock("the hired carrier, for another load", carrier, False, first, ref=ref + "-other")
    at_dock("the hired carrier, for another broker", carrier, False, first,
            broker=helper.address)
    forged = run.step("outsider mints a look-alike", tender.tender_load(
        client, outsider, helper.address, root))
    settle(client, fetch_tx(client, forged["hash"]))
    at_dock("an outsider holding a look-alike tender", outsider, False, forged["nft_id"])

    print("\n4. Trying to move the tender")
    sell, free = NFTokenCreateOfferFlag.TF_SELL_NFTOKEN, {"nftoken_id": first, "amount": "0"}
    codes.at_the_door("the carrier gives it to an outsider", NFTokenCreateOffer(
        account=carrier.address, destination=outsider.address, flags=sell, **free), carrier)
    codes.at_the_door("the carrier sells it to an outsider for 1 XRP", NFTokenCreateOffer(
        account=carrier.address, destination=outsider.address, flags=sell, nftoken_id=first,
        amount="1000000"), carrier)
    codes.at_the_door("the carrier offers it to anyone", NFTokenCreateOffer(
        account=carrier.address, flags=sell, **free), carrier)
    codes.at_the_door("the carrier offers it back to the broker", NFTokenCreateOffer(
        account=carrier.address, destination=broker.address, flags=sell, **free), carrier)
    bid = codes.at_the_door("an outsider makes a buy offer", NFTokenCreateOffer(
        account=outsider.address, owner=carrier.address, nftoken_id=first,
        amount="1000000"), outsider)
    codes.on_the_ledger(
        "the carrier accepts the buy offer that was refused", "tecOBJECT_NOT_FOUND",
        NFTokenAcceptOffer(account=carrier.address, nftoken_buy_offer=offer_id(bid)), carrier)
    # Brokered mode needs a sell offer and a buy offer. Neither can be made.
    ask_side = codes.at_the_door("brokered mode: the carrier's sell offer", NFTokenCreateOffer(
        account=carrier.address, destination=helper.address, flags=sell, **free), carrier)
    bid_side = codes.at_the_door("brokered mode: the outsider's buy offer", NFTokenCreateOffer(
        account=outsider.address, destination=helper.address, owner=carrier.address,
        nftoken_id=first, amount="1000000"), outsider)
    codes.on_the_ledger(
        "brokered mode: the helper matches the two", "tecOBJECT_NOT_FOUND",
        NFTokenAcceptOffer(account=helper.address, nftoken_sell_offer=offer_id(ask_side),
                           nftoken_buy_offer=offer_id(bid_side)), helper)
    codes.on_the_ledger(
        "an outsider burns it", "tecNO_PERMISSION",
        NFTokenBurn(account=outsider.address, nftoken_id=first, owner=carrier.address), outsider)
    at_dock("the hired carrier still holds it after all that", carrier, True, first)

    print("\n5. The one way back")
    wanted = run.step("broker offers 1 drop to take it back", tender.offer_to_take_back(
        client, broker, first, carrier.address))
    back = run.step("carrier accepts, tender goes back", tender.give_back(
        client, carrier, wanted["offer_id"]))
    reserves["tender given back"] = owned(client, pair, back["ledger_index"])
    settle(client, back)
    at_dock("the carrier, after giving the tender back", carrier, False, first)
    run.step("broker burns the returned tender", tender.burn_tender(
        client, broker, first, broker.address))

    print("\n6. The broker cancels")
    second, taken = hire(2)
    settle(client, taken)
    at_dock("the carrier, with a new tender for the same terms", carrier, True, second)
    cancelled = run.step("broker cancels tender 2", tender.burn_tender(
        client, broker, second, carrier.address))
    settle(client, cancelled)
    at_dock("the carrier, after the broker cancelled", carrier, False, second)

    print("\n7. The carrier drops the load")
    third, _ = hire(3)
    dropped = run.step("carrier burns tender 3", tender.burn_tender(
        client, carrier, third, carrier.address))
    reserves["tender burned"] = owned(client, pair, dropped["ledger_index"])

    print("\n8. The exception: the broker's authorized minter")
    run.step("broker names the helper its minter", send(client, AccountSet(
        account=broker.address, set_flag=AccountSetAsfFlag.ASF_AUTHORIZED_NFTOKEN_MINTER,
        nftoken_minter=helper.address), broker))
    fourth, _ = hire(4)
    bought = run.step("minter makes a buy offer", tender.offer_to_take_back(
        client, helper, fourth, carrier.address))
    moved = run.step("carrier accepts, minter takes it", tender.give_back(
        client, carrier, bought["offer_id"]))
    settle(client, moved)
    found, _ = tender.find_tender(client, helper.address, fourth)
    run.check("tender 4 left the carrier for a third account",
              Verdict(found is not None, "the minter holds it: the ledger allowed this one"))
    at_dock("the minter, holding a real tender", helper, False, fourth)
    at_dock("the carrier, who let it go", carrier, False, fourth)
    resale = run.step("minter offers it to the outsider", send(client, NFTokenCreateOffer(
        account=helper.address, destination=outsider.address, flags=sell, nftoken_id=fourth,
        amount="0"), helper))
    resold = run.step("outsider accepts, tender moves again", tender.accept_tender(
        client, outsider, resale["meta"]["offer_id"]))
    settle(client, resold)
    at_dock("the outsider, who got a real tender from the minter", outsider, False, fourth)
    run.step("broker cancels tender 4", tender.burn_tender(
        client, broker, fourth, outsider.address))
    again = run.step("minter mints it again as the broker's", send(client, NFTokenMint(
        account=helper.address, issuer=broker.address, nftoken_taxon=0,
        flags=NFTokenMintFlag.TF_BURNABLE, uri=tender.tender_uri(root), amount="0",
        destination=carrier.address), helper))
    fifth = again["meta"]["nftoken_id"]
    settle(client, run.step("carrier accepts the minter's tender", tender.accept_tender(
        client, carrier, again["meta"]["offer_id"])))
    at_dock("a gap: the carrier, cancelled, with a tender from the minter", carrier, True, fifth)
    run.step("broker burns the minter's tender", tender.burn_tender(
        client, broker, fifth, carrier.address))

    print("\n9. Make sure of the refusals")
    codes.never_landed()

    print("\nSteps")
    run.table()
    path = run.save("02_tender" if network == "testnet" else "02_tender_" + network, {
        "note": "Every name, number and document in this run is fake.",
        "wallets": wallets, "packet_root": root, "ref": ref, "tender_nft": first,
        "result_codes": codes.seen, "objects_owned": reserves})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
