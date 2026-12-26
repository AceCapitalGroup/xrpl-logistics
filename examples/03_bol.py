"""
Bills of lading, start to finish, on an XRPL test network.

  1. A straight bill. Shipper and driver co-sign it at pickup. Driver and
     receiver co-sign a delivery record that notes two pieces short.
  2. At the roadside, a checker sees the USDOT number, the VIN and the seal.
  3. An order bill. The carrier mints it as an NFT. It goes from the shipper
     to a bank to the receiver.
  4. Who held it, and when.
  5. What must be refused while the order bill is out.
  6. Delivery against surrender, in one all-or-nothing Batch.

Every name, number and document in here is fake. None of it is a real bill.

Usage:  python examples/03_bol.py            (testnet)
        python examples/03_bol.py devnet
"""
import os
import secrets
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.requests import AccountInfo  # noqa: E402
from xrpl.models.transactions import (  # noqa: E402
    Batch, NFTokenAcceptOffer, NFTokenCreateOffer, Payment,
)
from xrpl.models.transactions.nftoken_create_offer import NFTokenCreateOfferFlag  # noqa: E402

from xrpl_logistics import bol, handoff  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    BatchNotApplied, Run, ask_patiently, connect, expect_refusal, ledger_time, make_wallets,
    sign_batch_v1_1,
)
from xrpl_logistics.record import Packet, Verdict, file_digest  # noqa: E402
from xrpl_logistics.stamp import build_memo  # noqa: E402


def sample_bill(folder, bill_type, number, consignee):
    """A made-up bill, with the digest of a made-up document image."""
    path = os.path.join(folder, number + ".txt")
    with open(path, "w") as f:
        f.write(f"SAMPLE BILL OF LADING {number}. TEST ONLY. NOT A REAL DOCUMENT.\n")
    return bol.make_bill({
        "bill_type": bill_type, "bill_number": number, "shipper": "Example Shipper Inc",
        "consignee": consignee, "carrier": "Example Carrier LLC", "usdot": "0000000",
        "vin": "TESTVIN0000000000", "pieces": 22, "weight_lb": 38500,
        "commodity": "Sample goods on pallets", "seal_number": "SEAL-TEST-0001",
        "freight_terms": "prepaid", "document_sha256": file_digest(path)})


def new_ref():
    """A public label for one load. It says nothing about the load."""
    return "job-" + secrets.token_hex(6)


def changed(packet, **values):
    """The same packet, same salts, with some values changed after the fact."""
    return Packet(dict(packet.fields, **values), packet.to_private_dict()["salts"])


def reserve_items(client, wallet, result):
    """How many items an account pays reserve for, in the ledger that holds `result`."""
    return ask_patiently(client, AccountInfo(account=wallet.address,
                                             ledger_index=result["ledger_index"]),
                         "lgrNotFound")["account_data"]["OwnerCount"]


def straight_bill(client, run, folder, who):
    """Steps 1 and 2, with their refusals."""
    shipper, driver, receiver = who["shipper"], who["driver"], who["receiver"]
    names = {"shipper": shipper.address, "driver": driver.address, "receiver": receiver.address}
    ref = new_ref()
    bill = sample_bill(folder, "straight", "BOL-TEST-0001", "Example Receiver Co")
    root = bill.root()

    print("\n1. Straight bill: pickup, then delivery two pieces short")
    pickup = run.step("straight: pickup co-sign", handoff.cosign_batch(
        client, [shipper, driver], root, bol.PICKUP, ref))
    delivery = bol.make_delivery(bill, "SEAL-TEST-0001", shortage=2, damage=1,
                                 note="1 pallet crushed at one corner")
    delivered = run.step("straight: delivery co-sign", handoff.cosign_batch(
        client, [driver, receiver], delivery.root(), bol.DELIVERY, ref))
    proof = bol.make_proof(bill, pickup["hash"], delivery=delivery, delivery_tx=delivered["hash"])

    def check(name, bill_root=root, expect=False, **swap):
        verdict = bol.verify_straight_delivery(client, bill_root, dict(proof, **swap),
                                               **names, ref=ref)
        run.check(name, verdict, expect)

    check("pickup, delivery and the link between them", expect=True)
    check("the weight on the bill, changed after signing",
          changed(bill, weight_lb=41000).root(),
          bill=changed(bill, weight_lb=41000).disclose(["bill_type"]))
    check("a delivery that does not show its exceptions",
          delivery=delivery.disclose(["pickup_root"]))
    check("the pickup co-sign, offered as the delivery", delivery_tx=pickup["hash"])

    # A real co-sign by the right two accounts, for the right job. But the
    # record they signed belongs to some other bill.
    other = bol.make_delivery(sample_bill(folder, "straight", "BOL-TEST-0009",
                                          "Example Receiver Co"), "SEAL-TEST-0001")
    crossed = run.step("delivery signed for another bill", handoff.cosign_batch(
        client, [driver, receiver], other.root(), bol.DELIVERY, ref))
    check("a delivery record that points at the wrong pickup root", delivery_tx=crossed["hash"],
          delivery_root=other.root(), delivery=other.disclose(["pickup_root", "exceptions"]))
    run.check("a delivery signed by someone else than the receiver named",
              bol.verify_straight_delivery(client, root, proof, ref=ref,
                                           **dict(names, receiver=who["bank"].address)),
              expect=False)

    print("\n2. Roadside: three fields, and nothing about who is shipping what")
    truck = {"usdot": "0000000", "vin": "TESTVIN0000000000", "seal_number": "SEAL-TEST-0001"}
    shown = bill.disclose(bol.ROADSIDE_FIELDS)

    def roadside(name, shown, seen, expect=False):
        run.check(name, bol.verify_roadside(client, pickup["hash"], shown, seen,
                                            driver=driver.address, ref=ref), expect)

    roadside("USDOT number, VIN and seal, against the signed root", shown, truck, expect=True)
    roadside("a different seal on the doors", shown, dict(truck, seal_number="SEAL-TEST-0777"))
    roadside("a bill rewritten to match that seal",
             changed(bill, seal_number="SEAL-TEST-0777").disclose(bol.ROADSIDE_FIELDS),
             dict(truck, seal_number="SEAL-TEST-0777"))
    return {"ref": ref, "bill_root": root, "delivery_root": delivery.root(),
            "fees_drops": pickup["fee_drops"] + delivered["fee_drops"],
            "roadside_saw": [item["name"] for item in shown["fields"]]}


def order_bill(client, run, folder, who):
    """Steps 3 to 6, with their refusals."""
    shipper, driver, receiver = who["shipper"], who["driver"], who["receiver"]
    carrier, bank, stranger = who["carrier"], who["bank"], who["stranger"]
    signers = {"shipper": shipper.address, "driver": driver.address, "carrier": carrier.address}
    ref = new_ref()
    bill = sample_bill(folder, "order", "BOL-TEST-0002", "To the order of Example Bank")
    root = bill.root()
    expires = ledger_time(client) + 3600
    paid = []                           # what this one load costs, without the refusals

    def step(name, result):
        paid.append(result["fee_drops"])
        return run.step(name, result)

    print("\n3. Order bill: pickup, issue, and two endorsements")
    pickup = step("order: pickup co-sign", handoff.cosign_batch(
        client, [shipper, driver], root, bol.PICKUP, ref))
    issued = step("order: carrier mints the bill", bol.issue_order_bill(
        client, carrier, root, shipper.address, ref, expires))
    nft_id, proof = issued["nft_id"], bol.make_proof(bill, pickup["hash"], issued["hash"])
    to_shipper = step("order: shipper takes it", bol.accept_bill(
        client, shipper, nft_id, issued["offer_id"]))
    # The bank looks before it takes the bill.
    run.check("the bank's look at the bill the shipper holds", bol.verify_order_bill(
        client, root, proof, **signers, holder=shipper.address, ref=ref,
        ledger_index=to_shipper["ledger_index"]))
    offer = step("order: shipper endorses to bank", bol.endorse(
        client, shipper, nft_id, bank.address, expires))
    to_bank = step("order: bank takes it", bol.accept_bill(client, bank, nft_id, offer["offer_id"]))
    offer = step("order: bank endorses to receiver", bol.endorse(
        client, bank, nft_id, receiver.address, expires))
    run.refused("a stranger takes the bank's offer", expect_refusal(client, NFTokenAcceptOffer(
        account=stranger.address, nftoken_sell_offer=offer["offer_id"]), stranger),
        "tecNO_PERMISSION")
    to_receiver = step("order: receiver takes it", bol.accept_bill(
        client, receiver, nft_id, offer["offer_id"]))

    print("\n4. Who held it, and when")
    for role, taken in (("shipper", to_shipper), ("bank", to_bank), ("receiver", to_receiver)):
        run.check(f"the holder at ledger {taken['ledger_index']} was the {role}",
                  bol.verify_holder(client, issued["hash"], taken["ledger_index"],
                                    who[role].address))
    run.check("the shipper, said to hold it after passing it on", bol.verify_holder(
        client, issued["hash"], to_bank["ledger_index"], shipper.address), expect=False)

    print("\n5. Things that must be refused while the bill is out")
    refusals_while_out(client, run, who, signers, bill, proof, nft_id, ref, expires)

    print("\n6. Delivery against surrender, in one Batch")
    delivery = bol.make_delivery(bill, "SEAL-TEST-0001")
    deal = (receiver.address, delivery.root(), nft_id, ref)
    batch = bol.build_release(client, driver.address, *deal)
    run.check("the receiver's look at the Batch before approving it",
              bol.check_release(batch, driver.address, *deal, client=client))
    sneaky = batch.to_dict()
    sneaky["raw_transactions"].append({"raw_transaction": Payment(
        account=receiver.address, destination=driver.address, amount="5000000").to_dict()})
    run.check("the same Batch with a payment hidden in it",
              bol.check_release(Batch.from_dict(sneaky), driver.address, *deal), expect=False)
    noted = dict(batch.to_dict(), memos=[build_memo(root, bol.PICKUP, ref).to_dict()])
    run.check("the same Batch with a memo of its own, outside the stamps",
              bol.check_release(Batch.from_dict(noted), driver.address, *deal), expect=False)
    run.check("a Batch whose approval would be good for much longer", bol.check_release(
        bol.build_release(client, driver.address, *deal, window=1000), driver.address, *deal,
        client=client), expect=False)
    sent = batch.to_xrpl()
    batch = sign_batch_v1_1(receiver, batch)
    back = {key: value for key, value in batch.to_xrpl().items() if key != "BatchSigners"}
    run.check("the driver's look at the Batch that came back",
              Verdict(back == sent, "nothing but the receiver's approval was added"))
    released = step("order: delivery and surrender",
                    bol.submit_release(client, batch, driver, *deal))
    proof = bol.make_proof(bill, pickup["hash"], issued["hash"], delivery, released["hash"])
    run.check("order bill, from pickup to surrender", bol.verify_order_delivery(
        client, root, proof, **signers, receiver=receiver.address, ref=ref))
    run.check("the bill, said to be still out after the surrender", bol.verify_holder(
        client, issued["hash"], released["ledger_index"], receiver.address), expect=False)

    after = bol.who_held(client, issued["hash"], released["ledger_index"])
    print("\n  The endorsement chain, rebuilt from the holders' own transactions")
    names = {wallet.address: role for role, wallet in who.items()}
    for link in after["chain"]:
        print(f"    ledger {link['ledger_index']}  {link['time']}  {link['event']:9} "
              f"{names.get(link['from'], '-'):9} -> {names.get(link['to'], '-')}")
    reserve = {"carrier, bill offered": reserve_items(client, carrier, issued),
               "carrier, bill taken": reserve_items(client, carrier, to_shipper),
               "receiver, holding the bill": reserve_items(client, receiver, to_receiver),
               "receiver, bill surrendered": reserve_items(client, receiver, released)}
    run.check("reserve items locked along the way", Verdict(
        list(reserve.values()) == [2, 0, 1, 0],
        ", ".join(f"{when}: {count}" for when, count in reserve.items())))
    return {"ref": ref, "bill_root": root, "delivery_root": delivery.root(), "nft_id": nft_id,
            "chain": after["chain"], "reserve_items": reserve, "fees_drops": sum(paid),
            "transactions": len(paid)}


def refusals_while_out(client, run, who, signers, bill, proof, nft_id, ref, expires):
    """Step 5. The receiver holds the bill, and other people try things."""
    shipper, driver, receiver = who["shipper"], who["driver"], who["receiver"]
    carrier, stranger, root = who["carrier"], who["stranger"], bill.root()

    run.refused("a past holder endorses it again", expect_refusal(client, NFTokenCreateOffer(
        account=shipper.address, nftoken_id=nft_id, amount="0", destination=stranger.address,
        expiration=expires, flags=NFTokenCreateOfferFlag.TF_SELL_NFTOKEN), shipper), "tecNO_ENTRY")

    # The ledger lets a carrier mint twice for the same freight. The verifier
    # does not, even if shipper and driver sign the pickup again to match.
    again = run.step("the same pickup, signed again", handoff.cosign_batch(
        client, [shipper, driver], root, bol.PICKUP, ref))
    second = run.step("carrier mints a second bill", bol.issue_order_bill(
        client, carrier, root, stranger.address, ref, expires))
    run.check("a second bill for the same freight", bol.verify_order_bill(
        client, root, dict(proof, pickup_tx=again["hash"], mint_tx=second["hash"]), **signers,
        holder=carrier.address, ref=ref, ledger_index=second["ledger_index"]), expect=False)

    # A stranger at the dock. The driver goes along with it. The stranger does
    # not hold the bill, so the burn fails, and it takes both stamps with it.
    wrong = bol.make_delivery(bill, "SEAL-TEST-0001")
    deal = (stranger.address, wrong.root(), nft_id, ref)
    batch = sign_batch_v1_1(stranger, bol.build_release(client, driver.address, *deal))
    try:
        bol.submit_release(client, batch, driver, *deal)
    except BatchNotApplied as error:
        run.step("release to a stranger: nothing kept", error.result)
        run.check("delivery to someone who does not hold the bill", Verdict(False, str(error)),
                  expect=False)
        run.check("checking that delivery afterwards", bol.verify_order_delivery(
            client, root, bol.make_proof(bill, proof["pickup_tx"], proof["mint_tx"], wrong,
                                         error.result["hash"]),
            **signers, receiver=stranger.address, ref=ref), expect=False)
    else:
        raise SystemExit("FAILED: the bill was surrendered by someone who does not hold it")

    # The holder, but no surrender: a plain delivery co-sign of an order bill.
    loose = bol.make_delivery(bill, "SEAL-TEST-0001")
    kept = run.step("order bill delivered, not taken up", handoff.cosign_batch(
        client, [driver, receiver], loose.root(), bol.DELIVERY, ref))
    unsurrendered = bol.make_proof(bill, proof["pickup_tx"], proof["mint_tx"], loose, kept["hash"])
    run.check("delivery of an order bill without its surrender", bol.verify_order_delivery(
        client, root, unsurrendered, **signers, receiver=receiver.address, ref=ref), expect=False)
    run.check("the same delivery, passed off as a straight bill", bol.verify_straight_delivery(
        client, root, unsurrendered, shipper=shipper.address, driver=driver.address,
        receiver=receiver.address, ref=ref), expect=False)


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    roles = ("shipper", "driver", "receiver", "carrier", "bank", "stranger")
    print(f"Connected to {network}. Making six wallets from one faucet call...")
    who = dict(zip(roles, make_wallets(client, len(roles), xrp_each=10)))
    for role, wallet in who.items():
        print(f"  {role:9} {wallet.address}")

    with tempfile.TemporaryDirectory() as folder:
        straight = straight_bill(client, run, folder, who)
        order = order_bill(client, run, folder, who)

    print("\nSteps")
    run.table()
    print(f"  one straight bill: 2 transactions, {straight['fees_drops']} drops. One order bill "
          f"with two endorsements: {order['transactions']} transactions, "
          f"{order['fees_drops']} drops.")
    path = run.save("03_bol" if network == "testnet" else "03_bol_" + network, {
        "note": "Every name, number and document in this run is fake. None of it is a real bill.",
        "wallets": {role: wallet.address for role, wallet in who.items()},
        "straight_bill": straight, "order_bill": order})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
