"""
One load, from tender to payment, on an XRPL test network.

The other examples run one module each. This one runs a single made-up load
through five of them, with one public label (the ref) on every transaction:

  1. Tender. Broker and carrier co-sign the rate confirmation. It holds the
     detention terms, so that signature covers them too. The carrier gets a
     tender it cannot pass on.                                    (tender)
  2. Before the truck moves. The carrier publishes its driver list. The
     broker locks the linehaul on a code the receiver's dock holds, and
     writes a Check for detention up to the cap. The carrier checks both.
                                          (driverkey, paydelivery, detention)
  3. Pickup. The shipper's dock checks the tender and the driver, then
     dock and driver co-sign the bill of lading.           (tender, bol)
  4. On the road. A roadside checker sees the USDOT number, the VIN and
     the seal, and nothing else.                                     (bol)
  5. Delivery. Driver and receiver's dock co-sign the arrival, the delivery
     record (one piece short) and the departure. The truck waits past its
     free time.                                         (detention, bol)
  6. Payment. One Batch stamps the delivery and releases the linehaul. The
     carrier cashes the Check for exactly the detention due.
                                               (paydelivery, detention)
  7. The audit. Someone who was not there gets the load file: hashes and a
     few shown fields. Every check is run again from the ledger alone.
  8. The same file, bent, must be refused.

What this run shows about the modules as one load is printed at the end and
saved with the results. The dollar is a test token, worth nothing. Every
name, number and document in here is fake.

Usage:  python examples/13_one_load.py            (testnet)
        python examples/13_one_load.py devnet
"""
import os
import secrets
import sys
import tempfile
from decimal import Decimal
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl_logistics import (  # noqa: E402
    bol, detention as det, driverkey, handoff, paydelivery as pay, tender,
)
from xrpl_logistics.net import (  # noqa: E402
    Run, connect, fetch_tx, ledger_time, make_wallets, network_of, new_secret, receipt,
    ripple_now, sign_batch_v1_1, wait_until,
)
from xrpl_logistics.record import Verdict, file_digest  # noqa: E402
from xrpl_logistics.tokens import (  # noqa: E402
    amount, balance, issue_test_token, pay_token, trust,
)

ROLES = ("issuer", "broker", "carrier", "driver", "shipper_dock", "receiver_dock", "stranger")
LINEHAUL = "linehaul-lock"
RATE, FUNDED = "1850.00", "5000"
TRUCK = {"usdot": "0000000", "vin": "TESTVIN0000000000", "seal_number": "SEAL-TEST-0013"}
TRAILER = "TRL-TEST-0013"
# What the clerk at the pickup dock reads off the truck, and the fields of the rate
# confirmation the carrier shows the dock to compare them with. The rate is not among them.
AT_THE_DOOR = {"usdot": TRUCK["usdot"], "truck_vin": TRUCK["vin"], "trailer_number": TRAILER}

# What running the modules as one load brought out. Printed and saved.
FINDINGS = [
    "One ref ties the load together, and the bill of lading carries the rate "
    "confirmation's root. The shipper's dock is no party to the rate confirmation, so it "
    "signs for that root as a number the carrier gave it.",
    "Delivery takes two Batches, not one: the co-signed delivery record (bol), then the "
    "stamps that release the linehaul (paydelivery). A dock could sign the first and "
    "hold back the second.",
    "The linehaul is locked on the rate confirmation, before pickup. It cannot depend on "
    "what the delivery record says, such as a shortage. A claim is settled outside it.",
    "At the pickup dock the carrier's key and the driver's key both sign the dock's code, "
    "and the clerk compares the truck with the rate confirmation. The driver is still tied "
    "to the carrier only by the carrier's own published driver list.",
    "The linehaul lock is public, with its amount. Anyone who knows the carrier's account "
    "can read what the broker pays for this load. That includes the shipper's dock.",
    "Detention is paid from a Check, which is a promise. The linehaul is paid from a "
    "lock, which is not. One load carries both kinds of money.",
]


# ------------------------------------------------------------------- helpers

def settle(client, result):
    """Wait until every public server should have the ledger that holds this result."""
    facts = result if "close_time" in result else receipt(result)
    wait_until(client, facts["close_time"] + 10)


def book(client, w):
    """
    The made-up load. The rate confirmation is one record: the load's own
    fields and the detention terms for the delivery appointment.
    """
    now = ledger_time(client)
    terms = det.Terms(
        shipper=w.broker.address, carrier=w.carrier.address, facility=w.receiver_dock.address,
        driver=w.driver.address, issuer=w.issuer.address, currency="USD", appointment=now,
        arrive_by=now + 3600, free_seconds=20, hourly_rate="1800.00", cap="40.00")
    packet = det.make_packet(terms, load={
        "load": "LOAD-TEST-0013",
        "broker": {"name": "Example Brokerage LLC", "usdot": "0000001", "docket": "MC 000001"},
        "carrier": {"name": "Example Carrier LLC", "docket": "MC 000000"},
        "usdot": TRUCK["usdot"], "truck_vin": TRUCK["vin"], "trailer_number": TRAILER,
        "rate": {"amount": RATE, "currency": "USD"},
        "payment_terms": "Linehaul from the lock at delivery. Detention by Check.",
        "pickup": "Example Dock A", "delivery": "Example Dock B",
        "terms": "The carrier hauls this load itself. No re-brokering."})
    return SimpleNamespace(
        ref="load-" + secrets.token_hex(6),         # a public label that says nothing
        packet=packet, root=packet.root(), terms_shown=packet.disclose([det.TERMS_FIELD]),
        truck_shown=packet.disclose(sorted(AT_THE_DOOR)))


def sample_bill(folder, load):
    """A made-up straight bill, with the digest of a made-up document image."""
    path = os.path.join(folder, "BOL-TEST-0013.txt")
    with open(path, "w") as f:
        f.write("SAMPLE BILL OF LADING BOL-TEST-0013. TEST ONLY. NOT A REAL DOCUMENT.\n")
    return bol.make_bill({
        "bill_type": "straight", "bill_number": "BOL-TEST-0013",
        "shipper": "Example Shipper Inc", "consignee": "Example Receiver Co",
        "carrier": "Example Carrier LLC", "usdot": TRUCK["usdot"], "vin": TRUCK["vin"],
        "pieces": 22, "weight_lb": 38500, "commodity": "Sample goods on pallets",
        "seal_number": TRUCK["seal_number"], "freight_terms": "prepaid",
        "origin": "Example Dock A", "destination": "Example Dock B", "mc": "MC 000000",
        "trailer_number": TRAILER, "counted_by": "shipper", "rate_root": load.root,
        "document_sha256": file_digest(path)})


# --------------------------------------------------------------------- steps

def set_up(client, run, w):
    """A test dollar, and trust lines for the two companies."""
    print("\nSet up the test dollar")
    for name, result in zip(("issuer sets Default Ripple", "issuer allows locking"),
                            issue_test_token(client, w.issuer)):
        run.step(name, result)
    run.step("broker opens a trust line", trust(client, w.broker, w.issuer.address, "USD"))
    run.step("carrier opens a trust line", trust(client, w.carrier, w.issuer.address, "USD"))
    run.step(f"issuer pays the broker {FUNDED}", pay_token(
        client, w.issuer, w.broker.address, w.issuer.address, "USD", FUNDED))


def tender_the_load(client, run, w, load, file):
    print("\n1. Tender: the rate confirmation and the tender NFT")
    offered = run.step("broker mints and offers the tender", tender.tender_load(
        client, w.broker, w.carrier.address, load.root, accept_by=ripple_now() + 3600))
    run.step("carrier accepts the tender", tender.accept_tender(
        client, w.carrier, offered["offer_id"]))
    signed = run.step("rate confirmation co-signed", handoff.cosign_batch(
        client, [w.broker, w.carrier], load.root, tender.KIND, load.ref))
    file.update(tender_nft=offered["nft_id"], tender_tx=signed["hash"])


def before_the_truck_moves(client, run, w, load, file):
    print("\n2. Before the truck moves: driver list, linehaul lock, detention Check")
    roster = driverkey.make_roster(w.carrier.address, [w.driver.address])
    listed = run.step("carrier publishes its driver list",
                      driverkey.publish_roster(client, w.carrier, roster))
    file["driver_shown"] = driverkey.show_driver(roster, w.driver.address)

    code = new_secret()                             # stays on the receiver dock's device
    terms = pay.Terms(w.broker.address, w.carrier.address,
                      amount(w.issuer.address, "USD", RATE), code.condition,
                      load.root, LINEHAUL, load.ref)
    ends = ledger_time(client) + 3600
    locked = run.step(f"broker locks {RATE} for the linehaul",
                      pay.lock_payment(client, w.broker, terms, ends))
    seen = pay.verify_lock(client, locked["hash"], terms, open_until=ends)
    run.check("the linehaul lock, checked by the carrier", seen)

    appointment = det.Appointment(load.root, load.ref, load.terms_shown)
    check = run.step("broker writes the detention Check",
                     det.write_check(client, w.broker, appointment, ends))
    promised = det.verify_check(client, check["hash"], appointment, open_until=ends)
    run.check("the detention Check, checked by the carrier", promised)
    settle(client, listed)
    file.update(lock_tx=locked["hash"], lock_sequence=seen.details["sequence"],
                check_tx=check["hash"])
    return SimpleNamespace(code=code, terms=terms, sequence=seen.details["sequence"],
                           appointment=appointment, check_id=promised.details["check_id"])


def pickup(client, run, w, load, bill, file):
    print("\n3. Pickup: the dock checks the carrier, the driver and the truck, then both "
          "sign the bill")
    challenge = tender.new_challenge()

    def at_the_door(seen, driver=w.driver):
        return tender.check_truck(
            client, file["tender_nft"], file["tender_tx"], load.root, broker=w.broker.address,
            carrier=w.carrier.address, ref=load.ref, challenge=challenge,
            answer=tender.answer_challenge(w.carrier, load.root, challenge,
                                           network=network_of(client)),
            driver=driver.address,
            driver_answer=tender.answer_challenge(driver, load.root, challenge,
                                                  network=network_of(client)),
            driver_shown=file["driver_shown"], seen=seen, shown=load.truck_shown)
    run.check("the carrier, the driver and the truck, checked by the shipper's dock",
              at_the_door(AT_THE_DOOR))
    run.check("the same answer, with another trailer at the door",
              at_the_door(dict(AT_THE_DOOR, trailer_number="TRL-OTHER-0001")), expect=False)
    run.check("the carrier's answer, with a stranger driving",
              at_the_door(AT_THE_DOOR, driver=w.stranger), expect=False)
    run.check("a stranger, offered as the carrier's driver", driverkey.verify_on_roster(
        client, w.carrier.address, w.stranger.address, file["driver_shown"]), expect=False)
    signed = run.step("pickup: bill of lading co-signed", handoff.cosign_batch(
        client, [w.shipper_dock, w.driver], bill.root(), bol.PICKUP, load.ref))
    file.update(bill_root=bill.root(), pickup_tx=signed["hash"],
                roadside_shown=bill.disclose(bol.ROADSIDE_FIELDS))


def roadside(client, run, w, load, file):
    print("\n4. On the road: a roadside check")
    run.check("USDOT number, VIN and seal, against the signed bill", bol.verify_roadside(
        client, file["pickup_tx"], file["roadside_shown"], TRUCK, driver=w.driver.address,
        ref=load.ref))


def deliver(client, run, w, load, bill, file):
    print("\n5. Delivery: arrival, the delivery record, a wait, departure")
    at_dock = [w.driver, w.receiver_dock]
    arrived = run.step("arrival co-signed", handoff.cosign_batch(
        client, at_dock, load.root, det.ARRIVE, load.ref))
    delivery = bol.make_delivery(bill, TRUCK["seal_number"], shortage=1,
                                 note="1 carton missing from pallet 7")
    delivered = run.step("delivery record co-signed", handoff.cosign_batch(
        client, at_dock, delivery.root(), bol.DELIVERY, load.ref))
    print("  the truck waits...")
    wait_until(client, arrived["close_time"] + 50)
    departed = run.step("departure co-signed", handoff.cosign_batch(
        client, at_dock, load.root, det.DEPART, load.ref))
    file.update(arrive_tx=arrived["hash"], depart_tx=departed["hash"],
                bol_proof=bol.make_proof(bill, file["pickup_tx"], delivery=delivery,
                                         delivery_tx=delivered["hash"]))


def get_paid(client, run, w, load, money, file):
    print("\n6. Payment: the linehaul from the lock, the detention from the Check")
    dock, driver = w.receiver_dock.address, w.driver.address
    facts = (money.terms, money.sequence, dock, driver)
    batch = sign_batch_v1_1(w.receiver_dock, pay.build_delivery_batch(
        client, *facts, money.code.fulfillment))
    run.check("the driver's look at the delivery Batch",
              pay.check_delivery_batch(batch, *facts, client=client))
    paid = run.step("Batch: two delivery stamps and the linehaul", pay.submit_delivery_batch(
        client, batch, w.driver, money.terms, money.sequence, dock))

    wait = det.verify_wait(client, money.appointment, file["arrive_tx"], file["depart_tx"])
    run.check("the wait, and what is due", wait)
    due = wait.details["amount"]
    cashed = run.step(f"carrier cashes {due} of the Check", det.cash_check(
        client, w.carrier, money.appointment, money.check_id, due))
    settle(client, cashed)
    file.update(pay_tx=paid["hash"], cash_tx=cashed["hash"])
    return due, cashed["ledger_index"]


def audit(client, run, load, file, who, expect=True, only=None):
    """
    Every check of the load, run from the load file and the ledger alone.
    `who` holds addresses only. With `only`, runs just those checks and
    expects each to be refused unless `expect` says otherwise.
    """
    appointment = det.Appointment(file["root"], file["ref"], file["terms_shown"])
    terms = pay.Terms(who["broker"], who["carrier"],
                      amount(who["issuer"], "USD", file["rate"]), file["condition"],
                      file["root"], LINEHAUL, file["ref"])
    ref, proof = file["ref"], file["bol_proof"]
    checks = {
        "rate confirmation, co-signed by broker and carrier": lambda: handoff.verify_cosign_batch(
            client, file["tender_tx"], file["root"], [who["broker"], who["carrier"]],
            expected_kind=tender.KIND, expected_ref=ref, exact_accounts=True),
        "pickup, by a driver on the carrier's list": lambda: driverkey.verify_driver_handoff(
            client, file["pickup_tx"], file["bill_root"], carrier=who["carrier"],
            driver=who["driver"], others=[who["shipper_dock"]], shown=file["driver_shown"],
            kind=bol.PICKUP, ref=ref),
        "bill of lading, from pickup to delivery": lambda: bol.verify_straight_delivery(
            client, file["bill_root"], proof, shipper=who["shipper_dock"],
            driver=who["driver"], receiver=who["receiver_dock"], ref=ref),
        "delivery, by a driver on the carrier's list": lambda: driverkey.verify_driver_handoff(
            client, proof["delivery_tx"], proof["delivery_root"], carrier=who["carrier"],
            driver=who["driver"], others=[who["receiver_dock"]], shown=file["driver_shown"],
            kind=bol.DELIVERY, ref=ref),
        "delivery stamped and linehaul paid, in one Batch": lambda: pay.verify_delivery_batch(
            client, file["pay_tx"], terms, file["lock_sequence"], who["receiver_dock"],
            who["driver"]),
        "the wait at the receiver's dock": lambda: det.verify_wait(
            client, appointment, file["arrive_tx"], file["depart_tx"]),
        "detention, paid for exactly what was due": lambda: det.verify_payment(
            client, file["cash_tx"], file["check_tx"], appointment, file["arrive_tx"],
            file["depart_tx"]),
    }
    results = {}
    for name, check in checks.items():
        if only is None or name in only:
            verdict = check()
            run.check(name if only is None else only[name], verdict, expect)
            results[name] = verdict
    return results


def bent(client, run, load, file, who):
    """Step 8: the same load file with one thing changed each time."""
    print("\n8. The same file, bent")

    def refuse(label, check, **changes):
        audit(client, run, load, dict(file, **changes), who, expect=False, only={check: label})

    swapped = dict(who, driver=who["stranger"])
    audit(client, run, load, file, swapped, expect=False, only={
        "pickup, by a driver on the carrier's list": "the pickup, said to be a stranger's"})
    refuse("the whole load, offered under another ref",
           "rate confirmation, co-signed by broker and carrier", ref=file["ref"] + "-other")
    refuse("the pickup co-sign, offered as the delivery",
           "bill of lading, from pickup to delivery",
           bol_proof=dict(file["bol_proof"], delivery_tx=file["pickup_tx"]))
    refuse("the linehaul, said to be 100 more",
           "delivery stamped and linehaul paid, in one Batch",
           rate=str(Decimal(file["rate"]) + 100))
    refuse("the arrival, offered as the departure too", "the wait at the receiver's dock",
           depart_tx=file["arrive_tx"])
    refuse("the rate confirmation co-sign, offered as the pickup",
           "pickup, by a driver on the carrier's list", pickup_tx=file["tender_tx"])


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making {len(ROLES)} wallets from one faucet call...")
    w = SimpleNamespace(**dict(zip(ROLES, make_wallets(client, len(ROLES), xrp_each=8))))
    who = {role: getattr(w, role).address for role in ROLES}
    for role, address in who.items():
        print(f"  {role:14} {address}")

    set_up(client, run, w)
    first = len(run.steps)                          # the load itself starts here
    load = book(client, w)
    file = {"ref": load.ref, "root": load.root, "rate": RATE, "terms_shown": load.terms_shown}
    print(f"\nThe load: ref {load.ref}\n  rate confirmation root {load.root}")

    with tempfile.TemporaryDirectory() as folder:
        bill = sample_bill(folder, load)
    tender_the_load(client, run, w, load, file)
    money = before_the_truck_moves(client, run, w, load, file)
    file["condition"] = money.terms.condition
    pickup(client, run, w, load, bill, file)
    roadside(client, run, w, load, file)
    deliver(client, run, w, load, bill, file)
    due, last = get_paid(client, run, w, load, money, file)

    print("\n7. The audit: the load file and the ledger, nothing else")
    verdicts = audit(client, run, load, file, who)
    found = verdicts["bill of lading, from pickup to delivery"].details["exceptions"]
    held = {role: balance(client, who[role], who["issuer"], "USD", last)
            for role in ("broker", "carrier")}
    earned = Decimal(RATE) + Decimal(due)
    run.check("every dollar is with the broker or the carrier", Verdict(
        held == {"broker": Decimal(FUNDED) - earned, "carrier": earned},
        ", ".join(f"{role} {value}" for role, value in held.items())))
    bent(client, run, load, file, who)

    steps = run.steps[first:]
    times = [fetch_tx(client, steps[i]["hash"])["tx_json"]["date"] for i in (0, -1)]
    measured = {
        "transactions_for_the_load": len(steps),
        "fees_drops_for_the_load": sum(step["fee_drops"] for step in steps),
        "ledger_seconds_tender_to_last_payment": times[1] - times[0],
        "linehaul_paid": RATE, "detention_paid": due,
        "delivery_exceptions": {name: found[name] for name in ("shortage", "damage", "clean")},
        "modules_used": ["tender", "driverkey", "paydelivery", "detention", "bol"],
        "modules_not_in_this_run": ["factoring", "identity", "eld", "fuel", "livestock",
                                    "roadside", "payee"],
    }
    print("\nWhat it came to")
    for name, value in measured.items():
        print(f"  {name:38} {value}")
    print("\nWhat running the modules as one load brought out")
    for number, finding in enumerate(FINDINGS, 1):
        print(f"  {number}. {finding}")

    print("\nSteps")
    run.table()
    path = run.save("13_one_load" if network == "testnet" else "13_one_load_" + network, {
        "note": "The token is a test token, worth nothing. Every name, number and document "
                "in this run is fake.",
        "wallets": who, "load_file": file, "measured": measured, "findings": FINDINGS})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
