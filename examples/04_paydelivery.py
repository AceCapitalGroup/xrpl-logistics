"""
Pay on delivery, a fuel advance and a holdback, on an XRPL test network.

A made-up broker pays a made-up carrier 2,000 test dollars a load: 500 for
fuel at pickup, 1,300 at delivery, and 200 held back in case of a claim.

  1. The holdback goes to an account that needs two of three signatures.
  2. Load one. The broker locks the fuel money and the linehaul on two codes.
     One is held by the shipper's dock, one by the receiver's dock. The
     carrier checks both locks before the truck moves.
  3. Pickup: co-signed, and the shipper's dock hands over the fuel code.
  4. Delivery: co-signed, and the receiver's dock hands over the other code.
  5. Load two. One Batch holds both delivery stamps and the payment. With a
     wrong code nothing lands. With the right one all of it does.
  6. Load three. A Batch lands empty and gives the code away. The carrier is
     still paid, but there is no proof of delivery. Kept on purpose.
  7. Load four is never delivered. Everything that must be refused is, and
     the broker gets the money back.
  8. The holdback is released twice: by broker and carrier, then by arbiter
     and carrier. Neither the arbiter alone nor the old key can move it.

The dollar in here is a test token. It is worth nothing. Every name and
number is fake.

Usage:  python examples/04_paydelivery.py            (testnet)
        python examples/04_paydelivery.py devnet
"""
import os
import secrets
import sys
from decimal import Decimal
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.requests import AccountInfo, ServerInfo  # noqa: E402
from xrpl.models.transactions import Batch, EscrowCancel, EscrowFinish, Payment  # noqa: E402
from xrpl.transaction import multisign  # noqa: E402

from xrpl_logistics import handoff, paydelivery as pay  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    BatchNotApplied, Run, ask, ask_patiently, connect, expect_refusal, fetch_tx, ledger_time,
    make_wallets, new_secret, receipt, send_batch, sign_batch_v1_1, wait_until,
)
from xrpl_logistics.record import Packet, Verdict  # noqa: E402
from xrpl_logistics.tokens import (  # noqa: E402
    amount, balance, cancel_token_escrow, finish_token_escrow, issue_test_token, pay_token, trust,
)

LINEHAUL, FUEL = "linehaul-lock", "fuel-lock"
ROLES = ("issuer", "broker", "carrier", "driver", "shipper_dock", "receiver_dock", "arbiter",
         "holdback", "broker_pay", "carrier_pay")


# ------------------------------------------------------------------- helpers

def new_load(number):
    """A made-up load: the root of its record, and a public label that says nothing."""
    packet = Packet({"load": f"LOAD-TEST-{number:04}",
                     "carrier": {"name": "Example Carrier LLC", "usdot": "0000000"},
                     "truck_vin": "TESTVIN0000000000",
                     "rate": {"amount": "2000.00", "currency": "USD"}})
    return SimpleNamespace(root=packet.root(), ref="job-" + secrets.token_hex(6))


def must_land_empty(client, run, name, batch, driver):
    """Submit a Batch the ledger must call tesSUCCESS while applying none of it."""
    try:
        send_batch(client, batch, driver)
    except BatchNotApplied as error:
        run.check(name, Verdict(False, str(error)), expect=False)
        return run.step(name, error.result)
    raise SystemExit(f"FAILED: {name!r} was applied")


def owner_count(client, address, ledger_index):
    """How many ledger objects an account pays a reserve for."""
    request = AccountInfo(account=address, ledger_index=ledger_index)
    return ask_patiently(client, request, "lgrNotFound")["account_data"]["OwnerCount"]


def lock(client, run, w, load, name, value, kind, seconds=3600):
    """
    The dock makes a code and gives out its condition. The broker locks the
    money on it. The carrier, who has the condition from the dock, checks.
    """
    code = new_secret()                                     # stays on the dock's device
    terms = pay.Terms(w.broker.address, w.carrier.address,
                      amount(w.issuer.address, "USD", value), code.condition,
                      load.root, kind, load.ref)
    ends = ledger_time(client) + seconds
    locked = run.step(name, pay.lock_payment(client, w.broker, terms, ends))
    verdict = pay.verify_lock(client, locked["hash"], terms, open_until=ends)
    run.check(f"{name}, checked by the carrier", verdict)
    return SimpleNamespace(code=code, terms=terms, ends=ends, hash=locked["hash"],
                           sequence=verdict.details["sequence"],
                           ledger_index=locked["ledger_index"])


def finish(client, wallet, held, fulfillment):
    """Open a lock with a code."""
    return finish_token_escrow(client, wallet, held.terms.payer, held.sequence,
                               held.terms.condition, fulfillment)


def delivery_batch(client, w, held, fulfillment):
    """The dock builds the Batch and approves it. What comes back is what the driver gets."""
    dock = w.receiver_dock
    batch = pay.build_delivery_batch(client, held.terms, held.sequence, dock.address,
                                     w.driver.address, fulfillment)
    return sign_batch_v1_1(dock, batch)


# --------------------------------------------------------------------- steps

def set_up(client, run, w):
    """A test dollar, and trust lines for the two companies."""
    print("\nSet up the test dollar")
    for name, result in zip(("issuer sets Default Ripple", "issuer allows locking"),
                            issue_test_token(client, w.issuer)):
        run.step(name, result)
    run.step("broker opens a trust line", trust(client, w.broker, w.issuer.address, "USD"))
    run.step("carrier opens a trust line", trust(client, w.carrier, w.issuer.address, "USD"))
    run.step("issuer pays the broker 10000", pay_token(
        client, w.issuer, w.broker.address, w.issuer.address, "USD", "10000"))


def fund_holdback(client, run, w):
    """Step 1: an account nobody controls alone, checked before and after money goes in."""
    print("\n1. The holdback account")
    parties = [w.broker.address, w.carrier.address, w.arbiter.address]
    held = amount(w.issuer.address, "USD", "200")
    for name, result in zip(("holdback opens a trust line", "holdback sets its signer list",
                             "holdback switches off its master key"),
                            pay.open_holdback(client, w.holdback, w.issuer.address, "USD",
                                              parties)):
        run.step(name, result)
    empty = amount(w.issuer.address, "USD", "0")
    run.check("the empty account, checked before anyone pays in", pay.verify_holdback(
        client, w.holdback.address, parties, empty, result["ledger_index"]))
    run.check("the same account, said to hold 200 already", pay.verify_holdback(
        client, w.holdback.address, parties, held, result["ledger_index"]), expect=False)
    paid = run.step("broker pays the holdback 200", pay_token(
        client, w.broker, w.holdback.address, w.issuer.address, "USD", "200"))
    at = paid["ledger_index"]
    run.check("the holdback account, with 200 in it",
              pay.verify_holdback(client, w.holdback.address, parties, held, at))
    run.check("the holdback account, with another arbiter named", pay.verify_holdback(
        client, w.holdback.address, parties[:2] + [w.driver.address], held, at), expect=False)
    run.check("an ordinary account offered as a holdback", pay.verify_holdback(
        client, w.broker.address, parties, held, at), expect=False)


def load_one(client, run, w, load):
    """Steps 2 to 4: two locks, two handoffs, two codes. Returns what was measured."""
    print("\n2. Load one: the broker locks the money")
    before = owner_count(client, w.broker.address, run.steps[-1]["ledger_index"])
    fuel = lock(client, run, w, load, "broker locks 500 for fuel", "500", FUEL)
    haul = lock(client, run, w, load, "broker locks 1300 for linehaul", "1300", LINEHAUL)
    reserved = owner_count(client, w.broker.address, haul.ledger_index) - before
    run.check("the fuel lock, offered as the linehaul lock",
              pay.verify_lock(client, fuel.hash, haul.terms, haul.ends), expect=False)
    swapped = pay.Terms(**dict(vars(haul.terms), condition=new_secret().condition))
    run.check("a lock on a condition the dock did not give out",
              pay.verify_lock(client, haul.hash, swapped, haul.ends), expect=False)
    run.check("a lock that ends before the truck can get there",
              pay.verify_lock(client, haul.hash, haul.terms, haul.ends + 3600), expect=False)

    print("\n3. Pickup: co-signed, and the shipper's dock hands over the fuel code")
    at_dock = [w.shipper_dock, w.driver]
    picked = run.step("pickup co-signed", handoff.cosign_batch(
        client, at_dock, load.root, "pickup", load.ref))
    run.check("pickup, co-signed by dock and driver", handoff.verify_cosign_batch(
        client, picked["hash"], load.root, [wallet.address for wallet in at_dock],
        expected_kind="pickup", expected_ref=load.ref, exact_accounts=True))
    fueled = run.step("driver opens the fuel lock",
                      finish(client, w.driver, fuel, fuel.code.fulfillment))
    run.check("fuel money, paid to the carrier",
              pay.verify_payout(client, fueled["hash"], fuel.terms, fuel.sequence))

    print("\n4. Delivery: co-signed, and the receiver's dock hands over the linehaul code")
    at_door = [w.receiver_dock, w.driver]
    delivered = run.step("delivery co-signed", handoff.cosign_batch(
        client, at_door, load.root, "delivery", load.ref))
    run.check("delivery, co-signed by dock and driver", handoff.verify_cosign_batch(
        client, delivered["hash"], load.root, [wallet.address for wallet in at_door],
        expected_kind="delivery", expected_ref=load.ref, exact_accounts=True))
    paid = run.step("carrier opens the linehaul lock",
                    finish(client, w.carrier, haul, haul.code.fulfillment))
    run.check("linehaul, paid to the carrier",
              pay.verify_payout(client, paid["hash"], haul.terms, haul.sequence))
    run.check("the fuel payment, offered as proof of the linehaul payment",
              pay.verify_payout(client, fueled["hash"], haul.terms, haul.sequence), expect=False)
    other = pay.Terms(**dict(vars(haul.terms), ref=load.ref + "-other"))
    run.check("the linehaul payment, offered for another job",
              pay.verify_payout(client, paid["hash"], other, haul.sequence), expect=False)
    run.check("the linehaul lock, checked again after it was opened",
              pay.verify_lock(client, haul.hash, haul.terms, haul.ends), expect=False)
    return {"objects_reserved_while_locked": reserved,
            "objects_reserved_after": owner_count(client, w.broker.address,
                                                  paid["ledger_index"]) - before,
            "ledger_seconds_from_delivery_to_pay":
                receipt(paid)["close_time"] - delivered["close_time"]}


def load_two(client, run, w, load):
    """Step 5: the delivery stamps and the payment land together or not at all."""
    print("\n5. Load two: proof and payment in one Batch")
    dock, driver = w.receiver_dock.address, w.driver.address
    haul = lock(client, run, w, load, "broker locks 1300, load two", "1300", LINEHAUL)
    facts = (haul.terms, haul.sequence, dock, driver)

    bad = delivery_batch(client, w, haul, new_secret().fulfillment)
    run.check("the driver's look at a Batch with a wrong code",
              pay.check_delivery_batch(bad, *facts), expect=False)
    empty = must_land_empty(client, run, "Batch with a wrong code: no pay, no stamps", bad,
                            w.driver)
    run.check("that Batch, offered as proof of delivery",
              pay.verify_delivery_batch(client, empty["hash"], *facts), expect=False)

    good = delivery_batch(client, w, haul, haul.code.fulfillment)
    sneaky = good.to_dict()
    sneaky["raw_transactions"].append({"raw_transaction": Payment(
        account=driver, destination=dock, amount="1000000").to_dict()})
    run.check("a Batch with a payment by the driver hidden in it",
              pay.check_delivery_batch(Batch.from_dict(sneaky), *facts), expect=False)
    run.check("the driver's look at the real Batch",
              pay.check_delivery_batch(good, *facts, client=client))
    run.check("a Batch whose approval would be good for much longer", pay.check_delivery_batch(
        pay.build_delivery_batch(client, *facts, haul.code.fulfillment, window=1000), *facts,
        client=client), expect=False)
    done = run.step("Batch: two stamps and the linehaul", pay.submit_delivery_batch(
        client, good, w.driver, haul.terms, haul.sequence, dock))
    run.check("delivery and payment, from one hash",
              pay.verify_delivery_batch(client, done["hash"], *facts))
    run.check("the same Batch, said to be signed by the shipper's dock",
              pay.verify_delivery_batch(client, done["hash"], haul.terms, haul.sequence,
                                        w.shipper_dock.address, driver), expect=False)
    other = pay.Terms(**dict(vars(haul.terms), ref=load.ref + "-other"))
    run.check("the same Batch, offered for another job", pay.verify_delivery_batch(
        client, done["hash"], other, haul.sequence, dock, driver), expect=False)


def load_three(client, run, w, load):
    """Step 6: an empty Batch publishes the code. Payment without proof is possible."""
    print("\n6. Load three: what an empty Batch gives away")
    haul = lock(client, run, w, load, "broker locks 1300, load three", "1300", LINEHAUL)
    # The right code, but the dock's stamp names a sequence number the dock
    # has not reached. The ledger takes the fee and applies nothing.
    batch = pay.build_delivery_batch(client, haul.terms, haul.sequence, w.receiver_dock.address,
                                     w.driver.address, haul.code.fulfillment).to_dict()
    batch["raw_transactions"][0]["raw_transaction"]["sequence"] += 5
    batch = sign_batch_v1_1(w.receiver_dock, Batch.from_dict(batch))
    empty = must_land_empty(client, run, "Batch with a bad stamp: no pay, no stamps", batch,
                            w.driver)
    # The arbiter's account stands in for any stranger who reads the ledger.
    public = fetch_tx(client, empty["hash"])["tx_json"]["RawTransactions"][2]["RawTransaction"]
    taken = run.step("a stranger opens the lock with that code",
                     finish(client, w.arbiter, haul, public["Fulfillment"]))
    run.check("the carrier was paid all the same",
              pay.verify_payout(client, taken["hash"], haul.terms, haul.sequence))
    run.check("that payment, offered as proof of delivery", pay.verify_delivery_batch(
        client, taken["hash"], haul.terms, haul.sequence, w.receiver_dock.address,
        w.driver.address), expect=False)


def load_four(client, run, w, load):
    """Step 7: never delivered. The refusals, then the refund."""
    print("\n7. Load four: never delivered")
    haul = lock(client, run, w, load, "broker locks 1300, load four", "1300", LINEHAUL,
                seconds=90)
    owner, sequence = w.broker.address, haul.sequence

    def refused(name, code, wallet, fulfillment=None):
        """Try to open the lock with a code, or to cancel it if there is none."""
        ids = {"account": wallet.address, "owner": owner, "offer_sequence": sequence}
        tx = EscrowCancel(**ids) if fulfillment is None else EscrowFinish(
            condition=haul.terms.condition, fulfillment=fulfillment, **ids)
        run.refused(name, expect_refusal(client, tx, wallet), code)

    refused("carrier tries a wrong code", "tecCRYPTOCONDITION_ERROR", w.carrier,
            new_secret().fulfillment)
    refused("carrier tries to cancel early", "tecNO_PERMISSION", w.carrier)
    refused("broker tries to take it back early", "tecNO_PERMISSION", w.broker)
    print("  waiting for the cancel time to pass on the ledger's clock...")
    wait_until(client, haul.ends)
    run.check("the lock, checked again once its time has passed",
              pay.verify_lock(client, haul.hash, haul.terms, haul.ends), expect=False)
    refused("carrier uses the right code too late", "tecNO_PERMISSION", w.carrier,
            haul.code.fulfillment)
    return run.step("broker takes the money back",
                    cancel_token_escrow(client, w.broker, owner, sequence))


def load_five(client, run, w, load):
    """A lock that does not point at the load, between two accounts that sign nothing else."""
    print("\n8. Load five: a lock a shipper cannot tie to its load")
    payer, payee = w.broker_pay, w.carrier_pay
    run.step("broker's payment account opens a trust line",
             trust(client, payer, w.issuer.address, "USD"))
    run.step("carrier's payment account opens a trust line",
             trust(client, payee, w.issuer.address, "USD"))
    # The issuer stands in for a bank here. The broker's main account never pays this one.
    run.step("the payment account is funded from outside", pay_token(
        client, w.issuer, payer.address, w.issuer.address, "USD", "1300"))
    code = new_secret()
    terms, record = pay.private_terms(payer.address, payee.address,
                                      amount(w.issuer.address, "USD", "1300"), code.condition,
                                      load.root, load.ref)
    ends = ledger_time(client) + 3600
    locked = run.step("a private lock of 1300", pay.lock_payment(client, payer, terms, ends))
    seen = pay.verify_lock(client, locked["hash"], terms, open_until=ends)
    run.check("the private lock, checked by the carrier", seen)
    shown = record.disclose(["load_root", "load_ref", "payer", "carrier"])
    run.check("the payment record ties the lock to this load",
              pay.verify_private_record(terms, shown, load.root, load.ref))
    run.check("the same record, offered for another load",
              pay.verify_private_record(terms, shown, load.root, load.ref + "-other"),
              expect=False)

    # What a shipper has: the load's root and ref, and the accounts on its paperwork.
    tx = fetch_tx(client, locked["hash"])["tx_json"]
    on_ledger = str(tx).lower()
    known = [load.root.lower(), load.ref.encode().hex(), w.broker.address.lower(),
             w.carrier.address.lower(), w.driver.address.lower()]
    run.check("nothing the shipper knows is on the lock", Verdict(
        not any(item in on_ledger for item in known),
        "the lock names two payment accounts, a random label and the payment record's root"))
    plain = pay.Terms(payer.address, payee.address, terms.amount, code.condition,
                      load.root, LINEHAUL, load.ref)
    run.check("the lock, looked up by the load's own root and ref",
              pay.verify_lock(client, locked["hash"], plain, ends), expect=False)

    paid = run.step("the carrier's payment account opens the lock with the code",
                    finish_token_escrow(client, payee, payer.address, seen.details["sequence"],
                                        code.condition, code.fulfillment))
    run.check("1300 paid, on the private terms",
              pay.verify_payout(client, paid["hash"], terms, seen.details["sequence"]))


def release_holdback(client, run, w, load):
    """Step 8: two releases that work, and two attempts that do not."""
    print("\n9. The holdback")
    holdback, carrier = w.holdback.address, w.carrier.address

    def release(name, value, *parties):
        """A payment out of the holdback account, signed by these parties, and its check."""
        money = amount(w.issuer.address, "USD", value)
        payment = pay.propose_release(client, holdback, carrier, money, load.root, load.ref)
        done = run.step(name, pay.submit_release(
            client, payment, [pay.sign_release(party, payment) for party in parties]))
        named = [party.address for party in parties]
        run.check(name, pay.verify_release(client, done["hash"], holdback, carrier, money, named,
                                           load.root, load.ref))
        return done, money

    release("broker and carrier release 150", "150", w.broker, w.carrier)

    grab = pay.propose_release(client, holdback, w.arbiter.address,
                               amount(w.issuer.address, "USD", "50"), load.root, load.ref)
    run.refused("the arbiter alone tries to take the rest", expect_refusal(
        client, multisign(grab, [pay.sign_release(w.arbiter, grab)])), "tefBAD_QUORUM")
    run.refused("whoever made the account tries its old key", expect_refusal(client, Payment(
        account=holdback, destination=w.arbiter.address,
        amount=amount(w.issuer.address, "USD", "50")), w.holdback), "tefMASTER_DISABLED")

    done, money = release("arbiter and carrier release 50", "50", w.arbiter, w.carrier)
    run.check("that release, said to be signed by the broker", pay.verify_release(
        client, done["hash"], holdback, carrier, money, [w.broker.address, carrier],
        load.root, load.ref), expect=False)
    return done


def cost(run, names):
    """How many transactions these steps took, and their fees."""
    fees = {step["step"]: step["fee_drops"] for step in run.steps}
    return {"transactions": len(names), "fees_drops": sum(fees[name] for name in names)}


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making {len(ROLES)} wallets from one faucet call...")
    w = SimpleNamespace(**dict(zip(ROLES, make_wallets(client, len(ROLES), xrp_each=5))))
    wallets = {role: getattr(w, role).address for role in ROLES}
    for role, address in wallets.items():
        print(f"  {role:15} {address}")
    loads = [new_load(number) for number in range(1, 5)]

    set_up(client, run, w)
    fund_holdback(client, run, w)
    measured = load_one(client, run, w, loads[0])
    load_two(client, run, w, loads[1])
    load_three(client, run, w, loads[2])
    load_four(client, run, w, loads[3])
    load_five(client, run, w, new_load(5))
    last = release_holdback(client, run, w, loads[0])

    print("\nWhat it came to")
    at = last["ledger_index"]
    held = {role: balance(client, wallets[role], w.issuer.address, "USD", at)
            for role in ("broker", "carrier", "holdback")}
    paid_out = Decimal(500 + 3 * 1300 + 200)                # fuel, three linehauls, holdback
    run.check("every dollar is with the broker or the carrier", Verdict(
        held == {"broker": 10000 - paid_out, "carrier": paid_out, "holdback": 0},
        ", ".join(f"{role} {value}" for role, value in held.items())))
    before = ["broker pays the holdback 200", "broker locks 500 for fuel",
              "broker locks 1300 for linehaul", "pickup co-signed", "driver opens the fuel lock",
              "broker and carrier release 150"]
    reserve = ask(client, ServerInfo())["info"]["validated_ledger"]["reserve_inc_xrp"]
    measured.update(
        owner_reserve_xrp=reserve,
        objects_the_holdback_account_keeps=owner_count(client, wallets["holdback"], at),
        load_with_separate_steps=cost(run, before + ["delivery co-signed",
                                                     "carrier opens the linehaul lock"]),
        load_with_one_delivery_batch=cost(run, before + ["Batch: two stamps and the linehaul"]),
        holdback_account_set_up=cost(run, [
            "holdback opens a trust line", "holdback sets its signer list",
            "holdback switches off its master key"]))
    for name, value in measured.items():
        print(f"  {name:36} {value}")

    print("\nSteps")
    run.table()
    path = run.save("04_paydelivery" if network == "testnet" else "04_paydelivery_" + network, {
        "note": "The token is a test token, worth nothing. Every name and number is fake.",
        "wallets": wallets, "jobs": [load.ref for load in loads],
        "balances": {role: str(value) for role, value in held.items()}, "measured": measured})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
