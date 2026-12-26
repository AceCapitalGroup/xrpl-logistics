"""
The core, start to finish, on an XRPL test network.

A made-up load moves from a shipper's dock to a receiver's dock. Nothing
about the load goes on the ledger except hashes.

  1. Build the load record as a Packet and stamp its root.
  2. Tender: shipper, carrier and receiver co-sign in one Batch.
  3. Pickup: the dock and the driver co-sign in one Batch, step by step,
     the way two devices would.
  4. Delivery: the driver and the receiver sign offline, as in a dead zone.
     The signatures go on the ledger's clock once someone has coverage.
  5. Two fields of the record are shown to an outsider, who checks them
     against the root on the ledger.
  6. Things that must be refused, and are.
  7. Two helper checks: a regular key, and an escrow that opens on a code.

Every name, number and document in here is fake.

Usage:  python examples/00_core.py            (testnet)
        python examples/00_core.py devnet
"""
import copy
import os
import secrets
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import (  # noqa: E402
    AccountSet, Batch, DelegateSet, EscrowCreate, EscrowFinish, Payment, SetRegularKey,
)
from xrpl.models.transactions.delegate_set import GranularPermission, Permission  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import handoff, stamp  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    BatchNotApplied, Run, connect, fulfillment_from_ledger, ledger_time, make_wallets,
    network_of, new_secret, ripple_now, send, sign_batch_v1_1, wait_until,
)
from xrpl_logistics.record import Packet, Verdict, file_digest, verify_disclosure  # noqa: E402


def sample_packet(folder):
    """A made-up load record, with the digest of a made-up document attached."""
    path = os.path.join(folder, "rate-confirmation.txt")
    with open(path, "w") as f:
        f.write("SAMPLE RATE CONFIRMATION. NOT A REAL DOCUMENT.\n"
                "Load LOAD-TEST-0001. Example Carrier LLC, USDOT 0000000.\n"
                "Linehaul 1850.00 USD. Test data only.\n")
    return Packet({
        "load": "LOAD-TEST-0001",
        "carrier": {"name": "Example Carrier LLC", "usdot": "0000000"},
        "truck_vin": "TESTVIN0000000000",
        "commodity": "22 pallets of sample goods",
        "rate": {"amount": "1850.00", "currency": "USD"},
        "pickup": {"place": "Example Dock A", "window": "2027-01-05T08:00/12:00"},
        "delivery": {"place": "Example Dock B", "window": "2027-01-06T08:00/16:00"},
        "rate_confirmation_sha256": file_digest(path),
    })


def handoffs(client, run, packet, ref, shipper, driver, receiver):
    """Steps 1 to 5: the record, the three handoffs, and a disclosure."""
    root = packet.root()

    print("\n1. Stamp the packet root")
    stamped = run.step("stamp packet root", stamp.stamp(client, shipper, root, "load", ref))
    run.check("packet root, stamped by the shipper",
              stamp.verify_stamp(client, stamped["hash"], root, shipper.address,
                                 expected_kind="load", expected_ref=ref))

    print("\n2. Tender: three parties co-sign in one Batch")
    everyone = [shipper, driver, receiver]
    tender = run.step("tender co-sign, 3 parties",
                      handoff.cosign_batch(client, everyone, root, "tender", ref))
    run.check("tender, co-signed by all three",
              handoff.verify_cosign_batch(client, tender["hash"], root,
                                          [wallet.address for wallet in everyone],
                                          expected_kind="tender", expected_ref=ref,
                                          exact_accounts=True))

    print("\n3. Pickup: dock and driver co-sign in one Batch, step by step")
    at_dock = [shipper.address, driver.address]
    # The dock builds the Batch. The driver looks at it, then approves it.
    # The dock makes sure it came back unchanged, signs it and sends it in.
    batch = handoff.build_cosign_batch(client, at_dock, root, "pickup", ref)
    run.check("the driver's look at the Batch before approving it",
              handoff.check_cosign_batch(batch, root, "pickup", ref, client=client))
    sent = batch.to_xrpl()
    batch = sign_batch_v1_1(driver, batch)
    back = {key: value for key, value in batch.to_xrpl().items() if key != "BatchSigners"}
    run.check("the dock's look at the Batch that came back",
              Verdict(back == sent, "nothing but the driver's approval was added"))
    pickup = run.step("pickup co-sign, 2 parties",
                      handoff.submit_cosign_batch(client, batch, shipper))
    run.check("pickup, co-signed by dock and driver",
              handoff.verify_cosign_batch(client, pickup["hash"], root, at_dock,
                                          expected_kind="pickup", expected_ref=ref,
                                          exact_accounts=True))

    print("\n4. Delivery: driver and receiver sign offline, stamped later")
    at_door = [driver.address, receiver.address]
    expires = ripple_now() + 3600       # no ledger in a dead zone, so the device's own clock
    signatures = [handoff.sign_detached(wallet, root, "delivery", at_door, expires, ref,
                                        network=network_of(client))
                  for wallet in (driver, receiver)]
    for who, signature in zip(("driver", "receiver"), signatures):
        run.check(f"the {who}'s offline signature", handoff.verify_detached(
            signature, expected_kind="delivery", expected_ref=ref))
    delivered = run.step("delivery signatures stamped",
                         handoff.stamp_detached_bundle(client, driver, signatures))
    run.check("delivery, signed offline by driver and receiver",
              handoff.verify_detached_bundle(client, delivered["hash"], signatures, root, at_door,
                                             expected_kind="delivery", expected_ref=ref))

    print("\n5. Show two fields to an outsider")
    disclosure = packet.disclose(["load", "rate"])
    # The outsider takes the root from the ledger, not from whoever sent the fields.
    ledger_root = stamp.read_stamp(client, stamped["hash"])["memo"]["root"]
    run.check("load and rate, against the root on the ledger",
              verify_disclosure(ledger_root, disclosure))
    return {"stamped": stamped, "tender": tender, "pickup": pickup, "delivered": delivered,
            "signatures": signatures, "disclosure": disclosure}


def refusals(client, run, packet, ref, done, shipper, driver, receiver):
    """Step 6: every one of these must fail verification."""
    print("\n6. Things that must be refused")
    root, signatures, disclosure = packet.root(), done["signatures"], done["disclosure"]

    changed = copy.deepcopy(disclosure)
    changed["fields"][1]["value"]["amount"] = "2850.00"
    run.check("a changed field value", verify_disclosure(root, changed), expect=False)

    resalted = copy.deepcopy(disclosure)
    resalted["fields"][0]["salt"] = secrets.token_hex(16)
    run.check("a wrong salt", verify_disclosure(root, resalted), expect=False)

    run.check("a wrong expected account on the stamp",
              stamp.verify_stamp(client, done["stamped"]["hash"], root, driver.address,
                                 expected_kind="load", expected_ref=ref), expect=False)
    run.check("a wrong expected account on the pickup",
              handoff.verify_cosign_batch(client, done["pickup"]["hash"], root,
                                          [shipper.address, receiver.address],
                                          expected_kind="pickup", expected_ref=ref), expect=False)
    # Same root, same accounts, a real co-sign. Only the kind tells them apart.
    run.check("the tender co-sign, offered as proof of pickup",
              handoff.verify_cosign_batch(client, done["tender"]["hash"], root,
                                          [shipper.address, driver.address],
                                          expected_kind="pickup", expected_ref=ref), expect=False)
    run.check("the pickup co-sign, offered for another job",
              handoff.verify_cosign_batch(client, done["pickup"]["hash"], root,
                                          [shipper.address, driver.address],
                                          expected_kind="pickup", expected_ref=ref + "-other"),
              expect=False)
    run.check("a different root",
              stamp.verify_stamp(client, done["stamped"]["hash"],
                                 Packet({"load": "LOAD-TEST-0002"}).root(),
                                 expected_kind="load", expected_ref=ref), expect=False)

    raw = bytearray(bytes.fromhex(signatures[0]["signature"]))
    raw[10] ^= 0x01
    flipped = dict(signatures[0], signature=raw.hex().upper())
    run.check("a detached signature with one byte flipped",
              handoff.verify_detached(flipped, client, expected_kind="delivery",
                                      expected_ref=ref), expect=False)

    brief = handoff.sign_detached(driver, root, "delivery", [driver.address],
                                  ledger_time(client) + 4, ref, network=network_of(client))
    run.check("a short-lived signature, read with no clock",
              handoff.verify_detached(brief, expected_kind="delivery", expected_ref=ref))
    wait_until(client, brief["body"]["expires"])
    run.check("the same signature, once the ledger's clock has passed it",
              handoff.verify_detached(brief, client, expected_kind="delivery",
                                      expected_ref=ref), expect=False)

    one_short = signatures[:1]
    at_door = [driver.address, receiver.address]
    run.check("a delivery bundle with a signature missing",
              handoff.verify_detached_bundle(client, done["delivered"]["hash"], one_short, root,
                                             at_door, expected_kind="delivery", expected_ref=ref),
              expect=False)
    run.check("the delivery signatures, against a stamp that does not name them",
              handoff.verify_detached_bundle(client, done["stamped"]["hash"], signatures, root,
                                             at_door, expected_kind="load", expected_ref=ref),
              expect=False)

    # The driver's account sent the delivery signatures to the ledger. That
    # makes it a relay. Any account could have done it, for any set.
    run.check("the relayed delivery set, taken for the driver's own stamp",
              stamp.verify_stamp(client, done["delivered"]["hash"], root, driver.address,
                                 expected_kind="delivery", expected_ref=ref), expect=False)

    # A Batch approves everything inside it. Here one more inner transaction
    # has been slipped in: a payment out of the driver's account.
    at_dock = [shipper.address, driver.address]
    honest = handoff.build_cosign_batch(client, at_dock, root, "pickup", ref)
    sneaky = honest.to_dict()
    sneaky["raw_transactions"].append({"raw_transaction": Payment(
        account=driver.address, destination=shipper.address, amount="5000000").to_dict()})
    run.check("a Batch with a payment hidden in it",
              handoff.check_cosign_batch(Batch.from_dict(sneaky), root, "pickup", ref),
              expect=False)
    noted = dict(honest.to_dict(), memos=[stamp.build_memo(root, "delivery", ref).to_dict()])
    run.check("a Batch with a memo of its own, outside the stamps",
              handoff.check_cosign_batch(Batch.from_dict(noted), root, "pickup", ref),
              expect=False)

    endless = honest.to_dict()
    for entry in endless["raw_transactions"]:
        del entry["raw_transaction"]["last_ledger_sequence"]
    run.check("a Batch whose approvals would never expire",
              handoff.check_cosign_batch(Batch.from_dict(endless), root, "pickup", ref),
              expect=False)

    # The ledger calls a Batch tesSUCCESS once its fee is paid, even if it
    # applied nothing. This one names a sequence number the driver has not
    # reached, so the ledger takes the fee and records no stamps at all.
    hollow = honest.to_dict()
    hollow["raw_transactions"][1]["raw_transaction"]["sequence"] += 5
    hollow = sign_batch_v1_1(driver, Batch.from_dict(hollow))
    try:
        handoff.submit_cosign_batch(client, hollow, shipper)
    except BatchNotApplied as error:
        run.step("hollow Batch: tesSUCCESS, no stamps", error.result)
        run.check("submitting a Batch that lands but records nothing",
                  Verdict(False, str(error)), expect=False)
        run.check("checking that Batch afterwards",
                  handoff.verify_cosign_batch(client, error.result["hash"], root, at_dock,
                                              expected_kind="pickup", expected_ref=ref),
                  expect=False)
    else:
        raise SystemExit("FAILED: a hollow Batch was taken for a co-sign")

    # Permission delegation lets one account send some transactions in
    # another's name. The receiver once let the driver's account change its
    # Domain setting. That is enough for the driver to send a stamp that says
    # Account = receiver. The receiver never signed it.
    one_setting = Permission(permission_value=GranularPermission.ACCOUNT_DOMAIN_SET)
    run.step("receiver delegates one small setting", send(client, DelegateSet(
        account=receiver.address, authorize=driver.address, permissions=[one_setting]), receiver))
    forged = run.step("stamp sent by the delegate", send(client, AccountSet(
        account=receiver.address, delegate=driver.address,
        memos=[stamp.build_memo(root, "delivery", ref)]), driver))
    run.check("a stamp in the receiver's name, sent by a delegate",
              stamp.verify_stamp(client, forged["hash"], root, receiver.address,
                                 expected_kind="delivery", expected_ref=ref), expect=False)


def helper_checks(client, run, root, ref, shipper, driver, receiver):
    """Step 7: two helpers that feature modules will lean on."""
    print("\n7. Helper checks")
    regular = Wallet.create()
    run.step("receiver sets a regular key", send(client, SetRegularKey(
        account=receiver.address, regular_key=regular.address), receiver))
    office = Wallet(regular.public_key, regular.private_key, master_address=receiver.address)
    signature = handoff.sign_detached(office, root, "delivery", [receiver.address],
                                      ripple_now() + 3600, ref, network=network_of(client))
    run.check("a signature by the receiver's regular key, with the ledger to ask",
              handoff.verify_detached(signature, client, expected_kind="delivery",
                                      expected_ref=ref))
    run.check("the same signature with no ledger to ask",
              handoff.verify_detached(signature, expected_kind="delivery", expected_ref=ref),
              expect=False)

    secret = new_secret()
    locked = run.step("escrow locked on a code", send(client, EscrowCreate(
        account=shipper.address, destination=driver.address, amount="1000000",
        condition=secret.condition, cancel_after=ledger_time(client) + 3600), shipper))
    opened = run.step("escrow opened with the code", send(client, EscrowFinish(
        account=driver.address, owner=shipper.address,
        offer_sequence=locked["tx_json"]["Sequence"], condition=secret.condition,
        fulfillment=secret.fulfillment), driver))
    published = fulfillment_from_ledger(client, opened["hash"])
    run.check("the code, read back from the ledger",
              Verdict(published == secret.fulfillment, "it is the code that opened the escrow"))


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making three wallets from one faucet call...")
    shipper, driver, receiver = make_wallets(client, 3)
    wallets = {"shipper_dock": shipper.address, "carrier_driver": driver.address,
               "receiver_dock": receiver.address}
    for role, address in wallets.items():
        print(f"  {role:15} {address}")

    with tempfile.TemporaryDirectory() as folder:
        packet = sample_packet(folder)
    ref = "job-" + secrets.token_hex(6)     # a public label. The load number stays private.
    print(f"\nThe load record is a packet of {len(packet.to_private_dict()['fields'])} fields. "
          f"All of it is fake.\n  root {packet.root()}\n  ref  {ref}")

    done = handoffs(client, run, packet, ref, shipper, driver, receiver)
    refusals(client, run, packet, ref, done, shipper, driver, receiver)
    helper_checks(client, run, packet.root(), ref, shipper, driver, receiver)

    print("\nSteps")
    run.table()
    path = run.save("00_core" if network == "testnet" else "00_core_" + network, {
        "note": "Every name, number and document in this run is fake.",
        "wallets": wallets, "packet_root": packet.root(), "ref": ref,
        "disclosed_fields": [item["name"] for item in done["disclosure"]["fields"]],
        "delivery_bundle_digest": done["delivered"]["memo"]["bundle"]})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
