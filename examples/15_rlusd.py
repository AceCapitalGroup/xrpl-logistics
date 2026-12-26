"""
The same locks, paid in RLUSD in place of the made-up test dollar. Testnet only.

    python examples/15_rlusd.py

Every other example issues its own dollar. This one issues nothing. It uses
RLUSD as its testnet issuer made it, to show that the library does not care
whose dollar it is.

  1. Read the issuer's settings from the ledger. Stop if it does not allow
     its token to be locked.
  2. The broker buys a few RLUSD with faucet XRP, from the pool on the
     ledger. One payment, to itself.
  3. The linehaul: the broker locks 10 RLUSD on the dock's code. The carrier
     checks the lock. A wrong code is refused. The right one pays.
  4. An account that needs two of three signatures holds 2 RLUSD, and the
     broker and the carrier release it.

Testnet RLUSD is worth nothing. Step 3 depends on a switch the issuer
controls, and it is read in step 1 for that reason. Step 4 depends on no
switch: it uses ordinary payments. The issuer of RLUSD can freeze a balance
and take it back, in step 4 as well. Every name and number is made up.
"""
import os
import secrets
import sys
from decimal import Decimal
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import EscrowFinish, Payment  # noqa: E402

from xrpl_logistics import paydelivery as pay  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    Run, connect, expect_refusal, ledger_time, make_wallets, new_secret, send,
)
from xrpl_logistics.record import Packet, Verdict  # noqa: E402
from xrpl_logistics.tokens import (  # noqa: E402
    RLUSD, RLUSD_TESTNET_ISSUER, amount, balance, currency_name, finish_token_escrow,
    issuer_rules, trust,
)

ROLES = ("broker", "carrier", "arbiter", "holdback")
ISSUER = RLUSD_TESTNET_ISSUER
BUY, LINEHAUL, HELD = "13", "10", "2"       # RLUSD
MOST_XRP = 60                               # the most faucet XRP the broker will spend on it


def rlusd(value):
    return amount(ISSUER, RLUSD, value)


def held_by(client, wallet, at):
    return balance(client, wallet.address, ISSUER, RLUSD, at)


def buy(client, run, w):
    """One payment to itself: the broker spends XRP and receives RLUSD from the pool."""
    print(f"\n2. The broker buys {BUY} RLUSD with faucet XRP")
    run.step("broker opens a trust line to RLUSD", trust(client, w.broker, ISSUER, RLUSD))
    swapped = run.step(f"broker buys {BUY} RLUSD from the pool", send(client, Payment(
        account=w.broker.address, destination=w.broker.address, amount=rlusd(BUY),
        send_max=str(MOST_XRP * 1_000_000)), w.broker))
    have = held_by(client, w.broker, swapped["ledger_index"])
    run.check("the broker holds the RLUSD", Verdict(
        have == Decimal(BUY), f"{have} {currency_name(RLUSD)}"))


def linehaul(client, run, w, load):
    print(f"\n3. The linehaul: {LINEHAUL} RLUSD locked on the dock's code")
    run.step("carrier opens a trust line to RLUSD", trust(client, w.carrier, ISSUER, RLUSD))
    code = new_secret()                                     # stays on the dock's device
    terms = pay.Terms(w.broker.address, w.carrier.address, rlusd(LINEHAUL), code.condition,
                      load.root, "linehaul-lock", load.ref)
    ends = ledger_time(client) + 3600
    locked = run.step(f"broker locks {LINEHAUL} RLUSD", pay.lock_payment(
        client, w.broker, terms, ends))
    seen = pay.verify_lock(client, locked["hash"], terms, open_until=ends)
    run.check("the lock, checked by the carrier", seen)
    more = pay.Terms(**dict(vars(terms), amount=rlusd("11")))
    run.check("the same lock, said to hold 11",
              pay.verify_lock(client, locked["hash"], more, ends), expect=False)
    sequence = seen.details["sequence"]
    run.refused("carrier tries a wrong code", expect_refusal(client, EscrowFinish(
        account=w.carrier.address, owner=w.broker.address, offer_sequence=sequence,
        condition=code.condition, fulfillment=new_secret().fulfillment), w.carrier),
        "tecCRYPTOCONDITION_ERROR")
    paid = run.step("carrier opens the lock with the dock's code", finish_token_escrow(
        client, w.carrier, w.broker.address, sequence, code.condition, code.fulfillment))
    run.check(f"{LINEHAUL} RLUSD paid to the carrier",
              pay.verify_payout(client, paid["hash"], terms, sequence))
    have = held_by(client, w.carrier, paid["ledger_index"])
    run.check("the carrier holds it", Verdict(have == Decimal(LINEHAUL),
                                              f"{have} {currency_name(RLUSD)}"))


def holdback(client, run, w, load):
    print(f"\n4. Two of three signatures: {HELD} RLUSD held and released")
    parties = [w.broker.address, w.carrier.address, w.arbiter.address]
    for name, result in zip(("holdback opens a trust line to RLUSD",
                             "holdback sets its signer list",
                             "holdback switches off its master key"),
                            pay.open_holdback(client, w.holdback, ISSUER, RLUSD, parties)):
        run.step(name, result)
    paid = run.step(f"broker pays the holdback {HELD} RLUSD", send(client, Payment(
        account=w.broker.address, destination=w.holdback.address, amount=rlusd(HELD)),
        w.broker))
    run.check(f"the holdback account, with {HELD} RLUSD in it", pay.verify_holdback(
        client, w.holdback.address, parties, rlusd(HELD), paid["ledger_index"]))
    payment = pay.propose_release(client, w.holdback.address, w.carrier.address, rlusd(HELD),
                                  load.root, load.ref)
    done = run.step("broker and carrier release it", pay.submit_release(
        client, payment, [pay.sign_release(party, payment) for party in (w.broker, w.carrier)]))
    run.check("the release, signed by the broker and the carrier", pay.verify_release(
        client, done["hash"], w.holdback.address, w.carrier.address, rlusd(HELD),
        parties[:2], load.root, load.ref))


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    if network != "testnet":
        sys.exit("This example knows the RLUSD issuer on testnet only.")
    client = connect(network)
    run = Run(network)

    print("1. What the issuer of RLUSD has switched on, read from the ledger")
    rules = issuer_rules(client, ISSUER)
    print(f"  issuer    {ISSUER}\n  currency  {RLUSD} ({currency_name(RLUSD)})")
    print(f"  locking   {'on' if rules['locking'] else 'off'}")
    print(f"  clawback  {'on: the issuer can take RLUSD back' if rules['clawback'] else 'off'}")
    if not rules["locking"]:
        sys.exit("The issuer does not allow locking today, so a lock would be refused. "
                 "Nothing was sent.")

    print(f"\nMaking {len(ROLES)} wallets from one faucet call...")
    w = SimpleNamespace(**dict(zip(ROLES, make_wallets(client, len(ROLES), xrp_each=5))))
    wallets = {role: getattr(w, role).address for role in ROLES}
    for role, address in wallets.items():
        print(f"  {role:10} {address}")
    packet = Packet({"load": "LOAD-TEST-1501", "rate": {"amount": LINEHAUL, "currency": "RLUSD"}})
    load = SimpleNamespace(root=packet.root(), ref="job-" + secrets.token_hex(6))

    buy(client, run, w)
    linehaul(client, run, w, load)
    holdback(client, run, w, load)

    print("\nSteps")
    run.table()
    path = run.save("15_rlusd", {
        "note": "Testnet RLUSD is worth nothing. Every name and number in this run is fake. "
                "The lock depends on a switch the issuer controls.",
        "wallets": wallets, "issuer": ISSUER, "currency": RLUSD, "issuer_rules": rules})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
