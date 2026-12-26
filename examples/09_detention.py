"""
Detention on an XRPL test network: the clock, the deposits and the pay.

Eight made-up appointments at a made-up dock.

  1. Kept. Both sides put up a deposit and the shipper writes a Check for the
     most that detention can cost. Dock and driver co-sign the arrival and the
     departure. Both deposits go back, and the carrier cashes what is due.
  2. Three more get their deposits, and their deadlines start to run:
       four    the truck never comes
       five    the truck is on time and is not loaded
       six     the truck is on time and the dock will not sign
  3. While they run, two without deposits. In two, the truck leaves within its
     free time and the carrier cashes the Check anyway. In three, the times are
     wrong and the wrong dock signs.
  4. The deadlines pass. Who ends up with the money, and is it the right one?
     In six it is not. That result is kept on purpose.
  5. Two with the cap locked in a fund that needs two of three signatures:
     payer, carrier, arbiter. In seven the truck waits, the carrier is paid
     what is due, and the rest goes back. In eight no truck comes, and all of
     it goes back after a deadline.
  6. What a stop costs.

TIME IS COMPRESSED. A real stop has two hours free and a rate near 75 an
hour. Here 20 seconds are free, and the rate is 1,800 an hour, which is 0.50 a
second. The module does not know or care: it is the same arithmetic.

The dollar in here is a test token. It is worth nothing. Every name and
number is fake.

Usage:  python examples/09_detention.py            (testnet)
        python examples/09_detention.py devnet
"""
import copy
import os
import secrets
import sys
import time
from decimal import Decimal
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.requests import AccountInfo, ServerInfo  # noqa: E402
from xrpl.models.transactions import (  # noqa: E402
    Batch, CheckCancel, CheckCash, EscrowCancel, EscrowFinish, Payment,
)
from xrpl.transaction import multisign  # noqa: E402

from xrpl_logistics import detention as det, handoff, paydelivery as pay  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    Run, ask, ask_patiently, connect, expect_refusal, iso_time, ledger_time, make_wallets,
    new_secret, send, sign_batch_v1_1, validated_ledger, wait_until,
)
from xrpl_logistics.record import Verdict  # noqa: E402
from xrpl_logistics.tokens import (  # noqa: E402
    amount, balance, cancel_token_escrow, finish_token_escrow, issue_test_token, pay_token, trust,
)

ROLES = ("issuer", "shipper", "facility", "carrier", "driver", "other_dock", "arbiter",
         "fund_seven", "fund_eight")
BOTH = [det.TERMS_FIELD, det.DEPOSITS_FIELD]


# ------------------------------------------------------------------- helpers

def book(client, w, number, arrive_in, load_in=None, fund=None, refund_in=None):
    """
    A made-up appointment, booked now. The dock makes the arrival code and the
    driver makes the loaded code. Only the two conditions go in the record.
    `fund` is the account the cap is locked in, if it is.
    """
    now = ledger_time(client)
    dock_code, driver_code = new_secret(), new_secret()
    terms = det.Terms(
        shipper=w.shipper.address, carrier=w.carrier.address, facility=w.facility.address,
        driver=w.driver.address, issuer=w.issuer.address, currency="USD", appointment=now,
        arrive_by=now + arrive_in, free_seconds=20, hourly_rate="1800.00", cap="40.00")
    deposits = None if load_in is None else det.Deposits(
        carrier_deposit="150.00", shipper_deposit="250.00", load_by=now + load_in,
        arrive_condition=dock_code.condition, depart_condition=driver_code.condition)
    packet = det.make_packet(terms, deposits, {
        "load": f"LOAD-TEST-{number:04}", "truck_vin": "TESTVIN0000000000",
        "carrier": {"name": "Example Carrier LLC", "usdot": "0000000"},
        "facility": "Example Dock A"}, None if fund is None else det.Fund(
            fund.address, w.arbiter.address, refund_after=now + refund_in))
    shown = packet.disclose(BOTH if deposits else BOTH[:1] if fund is None
                            else [det.TERMS_FIELD, det.FUND_FIELD])
    ref = "appt-" + secrets.token_hex(6)        # a public label that says nothing
    return SimpleNamespace(name=("one", "two", "three", "four", "five", "six",
                                 "seven", "eight")[number - 1],
                           made=det.Appointment(packet.root(), ref, shown), shown=shown,
                           dock_code=dock_code, driver_code=driver_code)


def cosign(client, run, w, job, event, dock=None, name=None):
    """Driver and dock co-sign one event, the way two devices would. The driver pays the fee."""
    dock, made = dock or w.facility, job.made
    batch = handoff.build_cosign_batch(client, [w.driver.address, dock.address], made.root, event,
                                       made.ref)
    looked = handoff.check_cosign_batch(batch, made.root, event, made.ref, client=client)
    if not looked:
        raise SystemExit(f"FAILED: the dock would not sign: {looked.reason}")
    batch = sign_batch_v1_1(dock, batch)
    return run.step(name or f"{job.name}: {event} co-signed",
                    handoff.submit_cosign_batch(client, batch, w.driver))


def put_down(client, run, w, job):
    """Both deposits, in one Batch. Returns the hash of the Batch and the two locks."""
    batch = det.build_deposit_batch(client, job.made)
    run.check(f"{job.name}: the carrier's look at the deposit Batch",
              det.check_deposit_batch(client, batch, job.made))
    done = run.step(f"{job.name}: both deposits", det.submit_deposits(
        client, sign_batch_v1_1(w.carrier, batch), w.shipper, job.made))
    verdict = det.verify_deposits(client, done["hash"], job.made)
    run.check(f"{job.name}: both deposits, from the ledger", verdict)
    job.deposit, job.locks = done["hash"], verdict.details["locks"]
    job.deposit_ledger = done["ledger_index"]


def open_lock(client, run, wallet, job, event, code):
    """Open one lock with its code."""
    lock = job.locks[event]
    return run.step(f"{job.name}: {event} lock opened with its code", finish_token_escrow(
        client, wallet, lock["owner"], lock["sequence"], code.condition, code.fulfillment))


def take_back(client, run, wallet, job, event):
    """Send one lock back to the account that made it, once its time is up."""
    lock = job.locks[event]
    return run.step(f"{job.name}: {event} lock sent back", cancel_token_escrow(
        client, wallet, lock["owner"], lock["sequence"]))


def too_early(client, run, wallet, job, event, name):
    """Try the same before its time."""
    lock = job.locks[event]
    run.refused(name, expect_refusal(client, EscrowCancel(
        account=wallet.address, owner=lock["owner"], offer_sequence=lock["sequence"]), wallet),
        "tecNO_PERMISSION")


def settled(client, run, job, arrive_end, depart_end, outcome):
    """Check how both locks of one appointment ended."""
    verdict = det.verify_settlement(client, job.deposit, job.made, arrive_end["hash"],
                                    depart_end["hash"])
    if verdict and verdict.details["outcome"] != outcome:
        raise SystemExit(f"FAILED: {job.name}: {verdict.reason}")
    run.check(f"{job.name}: how the deposits ended", verdict)
    return verdict


def owner_count(client, address, ledger_index):
    """How many ledger objects an account pays a reserve for."""
    request = AccountInfo(account=address, ledger_index=ledger_index)
    return ask_patiently(client, request, "lgrNotFound")["account_data"]["OwnerCount"]


# --------------------------------------------------------------------- steps

def set_up(client, run, w):
    """A test dollar, and 5,000 of it for each company."""
    print("\nSet up the test dollar")
    for name, result in zip(("issuer sets Default Ripple", "issuer allows locking"),
                            issue_test_token(client, w.issuer)):
        run.step(name, result)
    for role in ("shipper", "carrier"):
        wallet = getattr(w, role)
        run.step(f"{role} opens a trust line", trust(client, wallet, w.issuer.address, "USD"))
        last = run.step(f"issuer pays the {role} 5000", pay_token(
            client, w.issuer, wallet.address, w.issuer.address, "USD", "5000"))
    return last["ledger_index"]


def kept(client, run, w, start):
    """Step 1: everything goes as agreed, and the truck still waits too long."""
    print("\n1. Appointment one: kept, with a wait")
    job = book(client, w, 1, arrive_in=240, load_in=600)
    made = job.made

    doubled = copy.deepcopy(job.shown)
    for field in doubled["fields"]:
        if field["name"] == det.TERMS_FIELD:
            field["value"]["hourly_rate"] = "3600.00"
    try:
        det.Appointment(made.root, made.ref, doubled)
        raise SystemExit("FAILED: changed terms were taken")
    except ValueError as error:
        run.check("the terms, with the rate doubled afterwards", Verdict(False, str(error)),
                  expect=False)

    sneaky = det.build_deposit_batch(client, made).to_dict()
    sneaky["raw_transactions"].append({"raw_transaction": Payment(
        account=w.carrier.address, destination=w.shipper.address,
        amount="5000000").to_dict()})
    run.check("a deposit Batch with a payment by the carrier hidden in it",
              det.check_deposit_batch(client, Batch.from_dict(sneaky), made), expect=False)

    put_down(client, run, w, job)
    check = run.step("one: shipper writes a Check", det.write_check(
        client, w.shipper, made, made.deposits.load_by + 3600))
    seen = det.verify_check(client, check["hash"], made, open_until=made.deposits.load_by)
    run.check("one: the Check, seen by the carrier", seen)
    reserved = {role: owner_count(client, getattr(w, role).address, check["ledger_index"])
                - owner_count(client, getattr(w, role).address, start)
                for role in ("shipper", "carrier")}

    # The dock hands over its code before the driver signs in. The driver can
    # try it with no network.
    run.check("one: the dock's code, tried on the driver's phone", Verdict(
        pay.code_opens(made.deposits.arrive_condition, job.dock_code.fulfillment),
        "it fits the lock"))
    arrived = cosign(client, run, w, job, det.ARRIVE)
    arrive_end = open_lock(client, run, w.carrier, job, det.ARRIVE, job.dock_code)
    print("  the truck waits...")
    wait_until(client, arrived["close_time"] + 35)
    departed = cosign(client, run, w, job, det.DEPART)
    depart_end = open_lock(client, run, w.shipper, job, det.DEPART, job.driver_code)
    settled(client, run, job, arrive_end, depart_end, "both deposits went back")

    events = (arrived["hash"], departed["hash"])
    wait = det.verify_wait(client, made, *events)
    run.check("one: the wait, and what is due", wait)
    due, check_id = wait.details["amount"], seen.details["check_id"]

    run.refused("one: the carrier tries to cash a cent more than the cap", expect_refusal(
        client, CheckCash(account=w.carrier.address, check_id=check_id,
                          amount=amount(w.issuer.address, "USD", "40.01")), w.carrier),
        "tecPATH_PARTIAL")
    cashed = run.step("one: carrier cashes what is due", det.cash_check(
        client, w.carrier, made, check_id, due))
    run.check("one: the payment", det.verify_payment(client, cashed["hash"], check["hash"], made,
                                                     *events))

    print("\n   The same evidence, bent")
    wrong_ref = det.Appointment(made.root, made.ref + "-other", job.shown)
    run.check("the wait, offered for another appointment",
              det.verify_wait(client, wrong_ref, *events), expect=False)
    run.check("the two events, the wrong way round",
              det.verify_wait(client, made, *reversed(events)), expect=False)
    run.check("the arrival, offered as the departure too",
              det.verify_wait(client, made, events[0], events[0]), expect=False)
    return job, dict(wait.details), reserved


def start_three(client, run, w):
    """Step 2: three appointments whose deadlines run side by side."""
    print("\n2. Appointments four, five and six: deposits down, deadlines running")
    no_show, not_loaded, no_signature = [
        book(client, w, number, arrive_in=210, load_in=270) for number in (4, 5, 6)]
    for job in (no_show, not_loaded, no_signature):
        put_down(client, run, w, job)

    print("  Five: the truck is on time, and the dock signs it in")
    not_loaded.arrived = cosign(client, run, w, not_loaded, det.ARRIVE)
    not_loaded.arrive_end = open_lock(client, run, w.carrier, not_loaded, det.ARRIVE,
                                      not_loaded.dock_code)
    print("  Six: the truck is on time, and the dock will not sign")
    no_signature.arrived = run.step("six: driver stamps the arrival alone", det.stamp_alone(
        client, w.driver, no_signature.made, det.ARRIVE))
    print("  Four: no truck")
    no_show.check = run.step("four: shipper writes a Check", det.write_check(
        client, w.shipper, no_show.made, no_show.made.deposits.load_by + 3600))
    seen = det.verify_check(client, no_show.check["hash"], no_show.made,
                            open_until=no_show.made.deposits.load_by)
    run.check("four: the Check, seen by the carrier", seen)
    no_show.check_id = seen.details["check_id"]
    too_early(client, run, w.shipper, no_show, det.ARRIVE,
              "four: shipper claims the no-show early")
    too_early(client, run, w.carrier, not_loaded, det.DEPART,
              "five: carrier claims the delay early")
    return no_show, not_loaded, no_signature


def clock_only(client, run, w):
    """Step 3: no deposits. An over-charge the ledger allows, and evidence that is no good."""
    print("\n3. Appointment two: gone within the free time")
    job = book(client, w, 2, arrive_in=600)
    made = job.made
    check = run.step("two: shipper writes a Check", det.write_check(
        client, w.shipper, made, made.terms.arrive_by + 3600))
    check_id = det.verify_check(client, check["hash"], made,
                                made.terms.arrive_by).details["check_id"]
    arrived = cosign(client, run, w, job, det.ARRIVE)
    departed = cosign(client, run, w, job, det.DEPART)
    again = cosign(client, run, w, job, det.DEPART, name="two: signed out a second time")
    wait = det.verify_wait(client, made, arrived["hash"], departed["hash"])
    run.check("two: the wait", wait)
    run.check("two: the wait up to the second sign-out",
              det.verify_wait(client, made, arrived["hash"], again["hash"]), expect=False)
    # The ledger knows the cap. It does not know the wait.
    taken = run.step("two: carrier cashes 39 regardless", det.cash_check(
        client, w.carrier, made, check_id, "39.00"))
    run.check("two: that payment", det.verify_payment(
        client, taken["hash"], check["hash"], made, arrived["hash"], departed["hash"]),
        expect=False)
    try:
        det.cash_check(client, w.carrier, made, check_id, "40.01")
        raise SystemExit("FAILED: an amount above the cap was sent")
    except ValueError as error:
        run.check("an amount above the cap, before anything is sent", Verdict(False, str(error)),
                  expect=False)

    print("\n   Appointment three: evidence that is no good")
    job = book(client, w, 3, arrive_in=600)
    stranger = cosign(client, run, w, job, det.ARRIVE, dock=w.other_dock,
                      name="three: arrive, with another dock")
    departed = cosign(client, run, w, job, det.DEPART)
    arrived = cosign(client, run, w, job, det.ARRIVE)
    run.check("three: an arrival signed by a dock nobody agreed on",
              det.verify_wait(client, job.made, stranger["hash"], departed["hash"]), expect=False)
    run.check("three: a departure from before the arrival",
              det.verify_wait(client, job.made, arrived["hash"], departed["hash"]), expect=False)


def settle_three(client, run, w, no_show, not_loaded, no_signature):
    """Step 4: the deadlines pass, and nobody has to be asked."""
    print("\n4. The deadlines pass")
    wait_until(client, no_show.made.terms.arrive_by)
    print("  Six: the dock hands over its code after all, too late")
    lock, code = no_signature.locks[det.ARRIVE], no_signature.dock_code
    run.refused("six: carrier uses the dock's code too late", expect_refusal(client, EscrowFinish(
        account=w.carrier.address, owner=lock["owner"], offer_sequence=lock["sequence"],
        condition=code.condition, fulfillment=code.fulfillment), w.carrier), "tecNO_PERMISSION")
    ends = {job.name: [take_back(client, run, w.shipper, job, det.ARRIVE)]
            for job in (no_show, no_signature)}
    ends[not_loaded.name] = [not_loaded.arrive_end]

    run.step("four: shipper cancels the Check", send(client, CheckCancel(
        account=w.shipper.address, check_id=no_show.check_id), w.shipper))
    run.check("four: the Check, looked at again", det.verify_check(
        client, no_show.check["hash"], no_show.made, no_show.made.deposits.load_by), expect=False)
    run.refused("four: carrier tries to cash it", expect_refusal(client, CheckCash(
        account=w.carrier.address, check_id=no_show.check_id,
        amount=amount(w.issuer.address, "USD", "40")), w.carrier), "tecNO_ENTRY")

    wait_until(client, no_show.made.deposits.load_by)
    for job in (no_show, not_loaded, no_signature):
        ends[job.name].append(take_back(client, run, w.carrier, job, det.DEPART))
        job.left = None if job is no_show else run.step(
            f"{job.name}: driver stamps the departure alone",
            det.stamp_alone(client, w.driver, job.made, det.DEPART))
    lost = "the carrier lost its deposit"
    settled(client, run, no_show, *ends["four"], lost)
    settled(client, run, not_loaded, *ends["five"], "the shipper lost its deposit")
    settled(client, run, no_signature, *ends["six"], lost)

    print("  Five and six: what the driver can still say alone")
    for job in (not_loaded, no_signature):
        events = (job.arrived["hash"], job.left["hash"])
        run.check(f"{job.name}: the driver's claim", det.verify_claim(client, job.made, *events))
        run.check(f"{job.name}: that claim, offered as an agreed wait",
                  det.verify_wait(client, job.made, *events), expect=False)
    return ends["six"][-1]


def seen_by_all(client, result):
    """Wait until the public servers have had time to see a transaction."""
    while validated_ledger(client)[0] < result["ledger_index"] + 3:
        time.sleep(3)


def fill_fund(client, run, w, job, account):
    """Make the fund, look at it empty, put the cap in, and look again."""
    for name, result in zip(("fund opens a trust line", "fund sets its signer list",
                             "fund switches off its own key"),
                            det.open_fund(client, account, job.made)):
        run.step(f"{job.name}: {name}", result)
    seen_by_all(client, result)
    run.check(f"{job.name}: the fund, before the cap is in it",
              det.verify_fund(client, job.made), expect=False)
    paid = run.step(f"{job.name}: shipper locks the cap", det.lock_cap(client, w.shipper, job.made))
    seen_by_all(client, paid)
    run.check(f"{job.name}: the fund, seen by the carrier", det.verify_fund(client, job.made))
    return paid


def propose(client, w, job, to, value):
    """A payment out of the fund, not signed yet."""
    return pay.propose_release(client, job.made.fund.account, to,
                               amount(w.issuer.address, "USD", value), job.made.root, job.made.ref)


def release(client, run, name, payment, *parties):
    """Sign and send a release that passed its check."""
    done = run.step(name, pay.submit_release(
        client, payment, [pay.sign_release(party, payment) for party in parties]))
    seen_by_all(client, done)
    return done


def locked_pay(client, run, w):
    """Step 5: the cap is locked, and leaves only on two signatures out of three."""
    print("\n5. Appointments seven and eight: the cap is locked, not promised")
    empty = book(client, w, 8, arrive_in=60, fund=w.fund_eight, refund_in=170)
    fill_fund(client, run, w, empty, w.fund_eight)
    run.check("eight: the cap back to the shipper, before the deadline", det.check_fund_refund(
        client, propose(client, w, empty, w.shipper.address, "40"), empty.made), expect=False)
    job = book(client, w, 7, arrive_in=240, fund=w.fund_seven, refund_in=900)
    made = job.made
    opened = fill_fund(client, run, w, job, w.fund_seven)
    objects = owner_count(client, w.fund_seven.address, opened["ledger_index"])
    wrong_ref = det.Appointment(made.root, made.ref + "-other", job.shown)
    run.check("seven: the same fund, offered for another appointment",
              det.verify_fund(client, wrong_ref), expect=False)

    arrived = cosign(client, run, w, job, det.ARRIVE)
    print("  the truck waits...")
    wait_until(client, arrived["close_time"] + 35)
    departed = cosign(client, run, w, job, det.DEPART)
    seen_by_all(client, departed)
    events = (arrived["hash"], departed["hash"])
    wait = det.verify_wait(client, made, *events)
    run.check("seven: the wait, and what is due", wait)
    due = wait.details["amount"]

    # The shipper will not sign, so the arbiter does. It signs what adds up.
    run.check("seven: the whole cap for the carrier", det.check_fund_payment(
        client, propose(client, w, job, w.carrier.address, "40"), made, *events), expect=False)
    grab = propose(client, w, job, w.arbiter.address, due)
    run.check("seven: the amount due, for the arbiter",
              det.check_fund_payment(client, grab, made, *events), expect=False)
    run.refused("seven: the arbiter signs that alone", expect_refusal(
        client, multisign(grab, [pay.sign_release(w.arbiter, grab)])), "tefBAD_QUORUM")
    run.check("seven: all of it back to the shipper, before the carrier is paid",
              det.check_fund_refund(client, propose(client, w, job, w.shipper.address, "40"), made),
              expect=False)
    payment = propose(client, w, job, w.carrier.address, due)
    run.check("seven: the amount due, for the carrier",
              det.check_fund_payment(client, payment, made, *events))
    release(client, run, "seven: carrier and arbiter release what is due", payment, w.carrier,
            w.arbiter)
    run.check("seven: the same release, proposed again", det.check_fund_payment(
        client, propose(client, w, job, w.carrier.address, due), made, *events), expect=False)
    rest = str(Decimal(made.terms.cap) - Decimal(due))
    payment = propose(client, w, job, w.shipper.address, rest)
    run.check("seven: the rest, for the shipper", det.check_fund_refund(client, payment, made))
    release(client, run, "seven: shipper and arbiter release the rest", payment, w.shipper,
            w.arbiter)
    run.check("seven: where the cap went", det.verify_fund_settled(client, made))

    print("  Eight: no truck")
    wait_until(client, empty.made.fund.refund_after)
    payment = propose(client, w, empty, w.shipper.address, "40")
    run.check("eight: the cap back to the shipper, after the deadline",
              det.check_fund_refund(client, payment, empty.made))
    last = release(client, run, "eight: shipper and arbiter release all of it", payment, w.shipper,
                   w.arbiter)
    run.check("eight: where the cap went", det.verify_fund_settled(client, empty.made))
    return job, empty, dict(wait.details), objects, last


def cost(run, names):
    """How many transactions these steps took, and their fees."""
    fees = {step["step"]: step["fee_drops"] for step in run.steps}
    return {"transactions": len(names), "fees_drops": sum(fees[name] for name in names)}


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making {len(ROLES)} wallets from the faucet...")
    w = SimpleNamespace(**dict(zip(ROLES, make_wallets(client, len(ROLES), xrp_each=8))))
    wallets = {role: getattr(w, role).address for role in ROLES}
    for role, address in wallets.items():
        print(f"  {role:12} {address}")
    print("Time is compressed: 20 seconds free, then 1,800 an hour, which is 0.50 a second.")

    start = set_up(client, run, w)
    one, wait, reserved = kept(client, run, w, start)
    three = start_three(client, run, w)
    clock_only(client, run, w)
    settle_three(client, run, w, *three)
    seven, eight, wait_seven, fund_objects, last = locked_pay(client, run, w)

    print("\n6. What it came to")
    held = {role: balance(client, wallets[role], w.issuer.address, "USD", last["ledger_index"])
            for role in ("shipper", "carrier")}
    # The bill of one, the over-charge in two, the deposits of four, five and six, the bill of
    # seven.
    gain = Decimal(wait["amount"]) + 39 - 150 + 250 - 150 + Decimal(wait_seven["amount"])
    run.check("every dollar is where the checks above say it is", Verdict(
        held == {"shipper": 5000 - gain, "carrier": 5000 + gain},
        ", ".join(f"{role} {value}" for role, value in held.items())))
    clock = ["one: arrive co-signed", "one: depart co-signed"]
    pay = ["one: shipper writes a Check", "one: carrier cashes what is due"]
    deposits = ["one: both deposits", "one: arrive lock opened with its code",
                "one: depart lock opened with its code"]
    fund = [f"seven: {step}" for step in (
        "fund opens a trust line", "fund sets its signer list", "fund switches off its own key",
        "shipper locks the cap", "arrive co-signed", "depart co-signed",
        "carrier and arbiter release what is due", "shipper and arbiter release the rest")]
    measured = {
        "one_stop_clock_only": cost(run, clock),
        "one_stop_clock_and_check": cost(run, clock + pay),
        "one_stop_clock_check_and_deposits": cost(run, clock + pay + deposits),
        "one_no_show_with_deposits": cost(run, [
            "four: both deposits", "four: arrive lock sent back", "four: depart lock sent back"]),
        "fund_set_up_and_paid_in": cost(run, fund[:4]),
        "one_stop_clock_and_fund": cost(run, fund),
        "objects_the_fund_account_keeps": fund_objects,
        "objects_reserved_while_open": reserved,
        "owner_reserve_xrp":
            ask(client, ServerInfo())["info"]["validated_ledger"]["reserve_inc_xrp"]}
    for name, value in measured.items():
        print(f"  {name:36} {value}")

    print("\nSteps")
    run.table()
    path = run.save("09_detention" if network == "testnet" else "09_detention_" + network, {
        "note": "The token is a test token, worth nothing. Every name and number is fake. Time is "
                "compressed: 20 seconds free, then 1,800 an hour.",
        "wallets": wallets,
        "appointments": {job.name: job.made.ref for job in (one, *three, seven, eight)},
        **{name: dict(found, arrived=iso_time(found["arrived"]),
                      departed=iso_time(found["departed"]))
           for name, found in (("wait_one", wait), ("wait_seven", wait_seven))},
        "balances": {role: str(value) for role, value in held.items()}, "measured": measured})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
