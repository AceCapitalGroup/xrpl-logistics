"""
The payee-change lock, start to finish, on an XRPL test network.

A made-up carrier keeps its pay-to details behind a lock: three keys, two
needed. The owner has one, the office has one, and the carrier's factor has
the third. A payer checks the lock before it pays. The wait in this run is
45 seconds. A real one would be days.

  1. The carrier opens the lock. The payer checks the details it has on file.
  2. A stolen mailbox. A thief emails "our new bank details". The payer's
     check refuses them. Nothing on the ledger has changed.
  3. One stolen key. The thief cannot announce anything alone.
  4. A real change. Owner and office announce new details. They do not count
     until the wait is over. Then two keys swap them in.
  5. All three keys sign a change. Nobody is left to object, so no wait.
  6. Two stolen keys. The thief announces details, the factor objects, and
     the thief swaps them in at once. The ledger allows it. The payer's
     check refuses them, and holds the payment.
  7. The limit, kept on purpose. With two keys and patience, the thief
     replaces the keys, waits, announces, waits, and gets through.

Every name and number in here is fake. No real bank details are used.

Usage:  python examples/14_payee_lock.py            (testnet)
        python examples/14_payee_lock.py devnet
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import AccountSet  # noqa: E402
from xrpl.transaction import multisign  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import payee  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    Run, connect, expect_refusal, iso_time, make_wallets, receipt, wait_until,
)
from xrpl_logistics.record import Verdict  # noqa: E402

WAIT = 45       # seconds. Far too short for real use: it keeps the run to a few minutes.


def details(number, bank):
    """Made-up pay-to details. Only their root goes on the ledger."""
    return payee.make_details({
        "pay_to": "Example Carrier LLC", "bank": bank, "routing_number": "000000000",
        "account_number": f"00000000{number:02}", "remit_email": "pay@carrier.example"})


class Desk:
    """The payer's side: one check, always as of the ledger of the last step."""

    def __init__(self, client, run, lock):
        self.client, self.run, self.lock, self.at = client, run, lock, None

    def step(self, name, result):
        self.at = (result if "ledger_index" in result else receipt(result))["ledger_index"]
        return self.run.step(name, result)

    def check(self, name, packet, expect=True, account=None):
        verdict = payee.check_payee(self.client, account or self.lock, packet.root(), wait=WAIT,
                                    ledger_index=self.at)
        self.run.check(name, verdict, expect)
        return verdict

    def closed(self, result):
        return (result if "close_time" in result else receipt(result))["close_time"]


def two_sign(client, run, desk, name, lock, action, proposal, signing, thief=False, **named):
    """Each key holder checks the proposal, then signs. The signed whole is sent."""
    # A thief does not ask whether the wait is over. Honest key holders do.
    ask = {} if thief else {"client": client, "wait": WAIT if action == "swap" else None}
    looked = payee.check_proposal(proposal, lock, action, **ask, **named)
    if not looked:
        raise SystemExit(f"FAILED: a key holder would not sign {name!r}: {looked.reason}")
    return desk.step(name, payee.submit(client, proposal,
                                        [payee.sign_part(key, proposal) for key in signing]))


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making two wallets from one faucet call...")
    factor, lock = make_wallets(client, 2, xrp_each=5)
    # Keys that only sign need no account on the ledger. They are made here and never sent XRP.
    owner, office, thief_key = Wallet.create(), Wallet.create(), Wallet.create()
    who = {"lock": lock.address, "owner_key": owner.address, "office_key": office.address,
           "factor_key": factor.address, "thief_third_key": thief_key.address}
    for role, address in who.items():
        print(f"  {role:16} {address}")
    desk = Desk(client, run, lock.address)
    on_file = details(1, "Example Bank")
    emailed = details(66, "Other Bank")
    moved = details(2, "Example Credit Union")
    agreed = details(3, "Example Bank")
    stolen = details(77, "Other Bank")
    patient = details(88, "Other Bank")
    L = lock.address

    print("\n1. The carrier opens the lock")
    names = ("lock: payee credential", "lock: three keys, two needed", "lock: master key off")
    opened = [desk.step(name, result) for name, result in zip(names, payee.open_lock(
        client, lock, [owner.address, office.address, factor.address], on_file.root()))]
    desk.check("the details the payer has on file", on_file)
    desk.check("an ordinary account, offered as a lock", on_file, False, account=factor.address)

    print("\n2. A stolen mailbox: \"our new bank details\"")
    desk.check("the emailed details", emailed, False)
    desk.check("the details on file, still good", on_file)

    print("\n3. One stolen key")
    alone = payee.propose_change(client, L, emailed.root())
    run.refused("the thief announces with the office key alone", expect_refusal(
        client, multisign(alone, [payee.sign_part(office, alone)])), "tefBAD_QUORUM")
    run.refused("whoever made the lock tries its old key", expect_refusal(
        client, AccountSet(account=L), lock), "tefMASTER_DISABLED")

    print("\n4. A real change: announce, wait, swap")
    wait_until(client, desk.closed(opened[1]) + WAIT)       # new keys announce nothing at first
    proposal = payee.propose_change(client, L, moved.root())
    run.check("the office, asked to sign other details than it was told",
              payee.check_proposal(proposal, L, "change", new_root=emailed.root()), expect=False)
    announced = two_sign(client, run, desk, "owner and office announce new details", L, "change",
                         proposal, [owner, office], new_root=moved.root())
    desk.check("the new details, during the wait", moved, False)
    desk.check("the old details, during the wait", on_file)
    watch = payee.read_lock(client, L, WAIT, desk.at)["pending"]
    run.check("what a key holder watching the lock sees", Verdict(
        watch["root"] == moved.root() and watch["ripe_at"] == desk.closed(announced) + WAIT,
        f"a change announced by {len(watch['signed_by'])} keys, may be swapped in from "
        f"{iso_time(watch['ripe_at'])}"))
    run.check("a key holder, asked to swap before the wait is over", payee.check_proposal(
        payee.propose_swap(client, L, moved.root()), L, "swap", new_root=moved.root(),
        client=client, wait=WAIT), expect=False)
    print("  waiting for the wait to pass on the ledger's clock...")
    wait_until(client, watch["ripe_at"] + 5)
    two_sign(client, run, desk, "owner and factor swap them in", L, "swap",
             payee.propose_swap(client, L, moved.root()), [owner, factor],
             new_root=moved.root())
    desk.check("the new details, after the wait", moved)
    desk.check("the old details, after the swap", on_file, False)

    print("\n5. All three keys: no wait")
    two_sign(client, run, desk, "all three keys announce", L, "change",
             payee.propose_change(client, L, agreed.root(), signers=3), [owner, office, factor],
             new_root=agreed.root())
    two_sign(client, run, desk, "two keys swap at once", L, "swap",
             payee.propose_swap(client, L, agreed.root()), [office, factor],
             new_root=agreed.root())
    desk.check("details all three keys agreed, with no wait", agreed)

    print("\n6. Two stolen keys: the factor objects, the thief swaps anyway")
    two_sign(client, run, desk, "thief announces with two keys", L, "change",
             payee.propose_change(client, L, stolen.root()), [owner, office],
             new_root=stolen.root())
    desk.step("factor objects", payee.object_to(client, factor, L, stolen.root()))
    seen = payee.read_lock(client, L, WAIT, desk.at)["pending"]
    run.check("the objection, seen by anyone reading the lock", Verdict(
        len(seen["objections"]) == 1 and seen["objections"][0]["by"] == factor.address,
        f"1 objection, so not before {iso_time(seen['ripe_at'])}"))
    two_sign(client, run, desk, "thief swaps at once", L, "swap",
             payee.propose_swap(client, L, stolen.root()), [owner, office], thief=True,
             new_root=stolen.root())
    desk.check("the thief's details, on the ledger too early", stolen, False)
    desk.check("the true details, now gone from the ledger", agreed, False)

    print("\n7. The limit: two keys and patience")
    rekeyed = two_sign(client, run, desk, "thief replaces the factor's key", L, "keys",
                       payee.propose_keys(client, L, [owner.address, office.address,
                                                      thief_key.address]),
                       [owner, office], keys=[owner.address, office.address, thief_key.address])
    desk.check("the thief's earlier details, still refused", stolen, False)
    print("  the thief waits...")
    wait_until(client, desk.closed(rekeyed) + WAIT)
    again = two_sign(client, run, desk, "thief announces again", L, "change",
                     payee.propose_change(client, L, patient.root()), [owner, thief_key],
                     new_root=patient.root())
    desk.step("factor objects, with a key that is off the list",
              payee.object_to(client, factor, L, patient.root()))
    late = payee.read_lock(client, L, WAIT, desk.at)
    run.check("that objection no longer counts", Verdict(
        late["pending"]["objections"] == [], "the factor's key was taken off the list at "
        f"{iso_time(late['keys_since'])}. Anyone reading the lock can see that"))
    run.check("the thief's three keys are not \"all three\"", Verdict(
        not late["pending"]["unanimous"] and late["pending"]["ripe_at"] ==
        desk.closed(again) + WAIT,
        "keys that replaced the first three never skip the wait"))
    print("  the thief waits again...")
    wait_until(client, desk.closed(again) + WAIT + 5)
    two_sign(client, run, desk, "thief swaps after the wait", L, "swap",
             payee.propose_swap(client, L, patient.root()), [office, thief_key],
             new_root=patient.root())
    through = desk.check("GETS THROUGH: the patient thief's details", patient)
    took = through.details["payee"]["since"] - desk.closed(rekeyed)

    fees = {step["step"]: step["fee_drops"] for step in run.steps}
    measured = {
        "wait_seconds": WAIT,
        "open_the_lock": {"transactions": 3, "fees_drops": sum(fees[name] for name in names)},
        "one_change": {"transactions": 2, "fees_drops": (
            fees["owner and office announce new details"] + fees["owner and factor swap them in"])},
        "objects_the_lock_keeps": "a signer list and one credential, two while a change is out",
        "seconds_the_patient_thief_needed": took,
        "times_the_wait": round(took / WAIT, 2),
    }
    print("\nWhat it came to")
    for name, value in measured.items():
        print(f"  {name:34} {value}")
    print("\nSteps")
    run.table()
    path = run.save("14_payee_lock" if network == "testnet" else "14_payee_lock_" + network, {
        "note": "Every name and number in this run is fake. No real bank details are used.",
        "wallets": who, "measured": measured,
        "roots": {"on_file": on_file.root(), "emailed": emailed.root(), "moved": moved.root(),
                  "agreed": agreed.root(), "stolen": stolen.root(), "patient": patient.root()}})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
