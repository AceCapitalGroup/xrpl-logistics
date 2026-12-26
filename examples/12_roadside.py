"""
A roadside check from a QR code, on an XRPL test network.

  1. A shipper's dock and a driver co-sign a bill at pickup.
  2. The driver's code: which transaction, and three fields of the bill. The
     QR code goes to results/12_roadside_qr.svg.
  3. The checker reads the code. It is the same function the web page uses.
  4. Changed and made-up codes, all refused.
  5. Real transactions that prove too little, all refused.
  6. A genuine code, copied and shown at another truck. Only the checker's own
     eyes catch that one.

Every name, number and document in here is fake.

Usage:  python examples/12_roadside.py            (testnet)
        python examples/12_roadside.py devnet
"""
import os
import secrets
import sys
import time

TOP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TOP)

from xrpl.models.transactions import Batch  # noqa: E402

from xrpl_logistics import bol, handoff, qr, stamp  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    BatchNotApplied, Run, connect, make_wallets, sign_batch_v1_1,
)
from xrpl_logistics.record import Packet, Verdict, digest  # noqa: E402
from xrpl_logistics.roadside import (  # noqa: E402
    ROADSIDE_FIELDS, check_payload, encode_payload,
)

ON_THE_TRUCK = {"usdot": "0000000", "vin": "TESTVIN0000000000", "seal_number": "SEAL-TEST-0001"}


def sample_bill():
    """A made-up bill. The document behind it is made up too."""
    return bol.make_bill(dict(
        ON_THE_TRUCK, bill_type="straight", bill_number="BOL-TEST-0012",
        shipper="Example Shipper Inc", consignee="Example Receiver Co",
        carrier="Example Carrier LLC", pieces=22, weight_lb=38500,
        commodity="Sample goods on pallets", freight_terms="prepaid",
        document_sha256=digest("SAMPLE BILL OF LADING. NOT A REAL DOCUMENT.")))


def compare(verdict, truck):
    """What the checker does by eye: the fields from the code against the truck."""
    wrong = [name for name in ROADSIDE_FIELDS if verdict.details["fields"][name] != truck[name]]
    return Verdict(not wrong, "the code and the truck disagree on " + ", ".join(wrong) if wrong
                   else "the code and the truck agree on " + ", ".join(ROADSIDE_FIELDS))


def hollow_batch(client, run, shipper, driver, root, ref):
    """A co-sign the ledger calls tesSUCCESS and that recorded nothing. Returns its hash."""
    batch = handoff.build_cosign_batch(client, [shipper.address, driver.address], root,
                                       bol.PICKUP, ref).to_dict()
    batch["raw_transactions"][1]["raw_transaction"]["sequence"] += 5
    try:
        handoff.submit_cosign_batch(client, sign_batch_v1_1(driver, Batch.from_dict(batch)),
                                    shipper)
    except BatchNotApplied as error:
        return run.step("hollow co-sign: recorded nothing", error.result)["hash"]
    raise SystemExit("FAILED: a hollow Batch was taken for a co-sign")


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    name = "12_roadside" if network == "testnet" else "12_roadside_" + network
    print(f"Connected to {network}. Making three wallets from one faucet call...")
    shipper, driver, stranger = make_wallets(client, 3)
    # The checker's own list. In real use it comes from somewhere the checker trusts.
    known = {shipper.address: "Example Shipper dock", driver.address: "Example Carrier driver"}
    for address, who in known.items():
        print(f"  {who:24} {address}")
    print(f"  {'a stranger':24} {stranger.address}")

    def check(name, text, expect=False, **more):
        verdict = check_payload(client, text, known, [bol.PICKUP], **more)
        run.check(name, verdict, expect)
        return verdict

    print("\n1. Pickup: dock and driver co-sign the bill")
    bill = sample_bill()
    root, ref = bill.root(), "job-" + secrets.token_hex(6)
    pickup = run.step("pickup co-sign", handoff.cosign_batch(
        client, [shipper, driver], root, bol.PICKUP, ref))

    print("\n2. The driver's code")
    shown = bill.disclose(ROADSIDE_FIELDS)
    code = encode_payload(network, pickup["hash"], bol.PICKUP, ref, shown)
    modules = qr.symbol(code)
    picture = os.path.join("results", name + "_qr.svg")
    with open(os.path.join(TOP, picture), "w") as f:
        f.write(qr.svg(modules))
    print(f"  {code}\n\n  {len(code)} characters, QR version {(len(modules) - 17) // 4}, "
          f"{len(modules)} modules wide. Saved {picture}\n")
    print(qr.text(modules))

    print("3. The checker reads it")
    started = time.monotonic()
    verdict = check("the driver's code", code, expect=True)
    seconds = round(time.monotonic() - started, 1)
    facts = verdict.details
    for field, value in facts["fields"].items():
        print(f"            {field:12} {value}")
    print(f"            answered in {seconds} seconds")
    run.check("the truck, compared by eye", compare(verdict, ON_THE_TRUCK))

    print("\n4. Changed and made-up codes")
    at = len(code) // 2
    check("one character of the code changed",
          code[:at] + ("A" if code[at] != "A" else "B") + code[at + 1:])
    resealed = Packet(dict(bill.fields, seal_number="SEAL-TEST-0777"),
                      bill.to_private_dict()["salts"]).disclose(ROADSIDE_FIELDS)
    check("a code rewritten to match a new seal",
          encode_payload(network, pickup["hash"], bol.PICKUP, ref, resealed))
    check("a code that leaves the seal out", encode_payload(
        network, pickup["hash"], bol.PICKUP, ref, bill.disclose(["usdot", "vin"])))
    check("a code with no fields, made from public facts alone",
          encode_payload(network, pickup["hash"], bol.PICKUP, ref))
    check("the pickup, passed off as another job",
          encode_payload(network, pickup["hash"], bol.PICKUP, "job-000000000000", shown))
    check("the pickup, passed off as a delivery",
          encode_payload(network, pickup["hash"], bol.DELIVERY, ref, shown))
    check("a transaction that does not exist",
          encode_payload(network, secrets.token_hex(32), bol.PICKUP, ref, shown))
    other = "devnet" if network == "testnet" else "testnet"
    check(f"a code for {other}", encode_payload(other, pickup["hash"], bol.PICKUP, ref, shown))
    check("a code of 5,000 characters", "XL1:" + "A" * 5000)
    check("a web page instead of a code", "<script>alert(1)</script>")

    print("\n5. Real transactions that prove too little")
    forged = run.step("co-sign by the driver and a stranger", handoff.cosign_batch(
        client, [driver, stranger], root, bol.PICKUP, ref))
    check("a bill the driver signed with a friend",
          encode_payload(network, forged["hash"], bol.PICKUP, ref, shown))
    alone = run.step("stamp by the driver alone",
                     stamp.stamp(client, driver, root, bol.PICKUP, ref))
    check("a bill only the driver signed",
          encode_payload(network, alone["hash"], bol.PICKUP, ref, shown))
    hollow = hollow_batch(client, run, shipper, driver, root, ref)
    check("a co-sign that recorded nothing",
          encode_payload(network, hollow, bol.PICKUP, ref, shown))

    print("\n6. A genuine code, photographed and shown at another truck")
    copied = check("the copied code, which is a real record", code, expect=True)
    run.check("the other truck, compared by eye",
              compare(copied, dict(ON_THE_TRUCK, vin="TESTVIN0000000009")), expect=False)

    print("\nSteps")
    run.table()
    path = run.save(name, {
        "note": "Every name, number and document in this run is fake.",
        "known_signers": known, "stranger": stranger.address, "ref": ref, "bill_root": root,
        "code": code, "code_characters": len(code), "qr_version": (len(modules) - 17) // 4,
        "fields_shown": list(facts["fields"]), "check_seconds": seconds})
    print("\nSaved", os.path.relpath(path))
    accounts = " ".join(f'--known {address}="{who}"' for address, who in known.items())
    print(f"\nTo see it as a page:\n  python app/roadside.py --network {network} {accounts}\n"
          "Then open http://127.0.0.1:8012/ and paste the code.")


if __name__ == "__main__":
    main()
