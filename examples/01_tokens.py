"""
Test tokens, start to finish, on an XRPL test network.

  1. An issuer gets ready, two accounts open trust lines, and one is paid.
  2. Some of it is locked in an escrow that opens on a code. A wrong code is
     refused, the right one releases the tokens.
  3. An escrow nobody opens is cancelled, and the tokens go back.
  4. A token whose issuer did not allow locking cannot be put in an escrow.

The dollar in here is a test token. It is worth nothing.

Usage:  python examples/01_tokens.py            (testnet)
        python examples/01_tokens.py devnet
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import EscrowCreate, EscrowFinish  # noqa: E402

from xrpl_logistics.net import (  # noqa: E402
    Run, connect, expect_refusal, ledger_time, make_wallets, new_secret, wait_until,
)
from xrpl_logistics.record import Verdict  # noqa: E402
from xrpl_logistics.tokens import (  # noqa: E402
    amount, balance, cancel_token_escrow, create_token_escrow, finish_token_escrow,
    issue_test_token, pay_token, trust,
)


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making four wallets from one faucet call...")
    issuer, broker, carrier, strict = make_wallets(client, 4, xrp_each=10)
    seen = {}

    def balances(when, result, want_broker, want_carrier):
        """Read both balances in the ledger that holds `result`, and check them."""
        got = [balance(client, wallet.address, issuer.address, "USD", result["ledger_index"])
               for wallet in (broker, carrier)]
        seen[when] = {"broker": str(got[0]), "carrier": str(got[1])}
        run.check(f"balances {when}", Verdict(got == [want_broker, want_carrier],
                                              f"broker {got[0]}, carrier {got[1]}"))

    print("\n1. Issue a test dollar")
    for name, result in zip(("issuer sets Default Ripple", "issuer allows locking"),
                            issue_test_token(client, issuer)):
        run.step(name, result)
    run.step("broker opens a trust line", trust(client, broker, issuer.address, "USD"))
    run.step("carrier opens a trust line", trust(client, carrier, issuer.address, "USD"))
    paid = run.step("issuer pays the broker 1000", pay_token(
        client, issuer, broker.address, issuer.address, "USD", "1000"))
    balances("before the escrow", paid, 1000, 0)

    print("\n2. Lock 250 on a code")
    secret = new_secret()
    locked = run.step("broker locks 250 on a code", create_token_escrow(
        client, broker, carrier.address, issuer.address, "USD", "250",
        ledger_time(client) + 3600, condition=secret.condition))
    balances("while it is locked", locked, 750, 0)
    sequence = locked["tx_json"]["Sequence"]
    run.refused("a wrong code", expect_refusal(client, EscrowFinish(
        account=carrier.address, owner=broker.address, offer_sequence=sequence,
        condition=secret.condition, fulfillment=new_secret().fulfillment), carrier),
        "tecCRYPTOCONDITION_ERROR")
    opened = run.step("carrier opens it with the code", finish_token_escrow(
        client, carrier, broker.address, sequence, secret.condition, secret.fulfillment))
    balances("after the escrow", opened, 750, 250)

    print("\n3. Cancel an escrow nobody opened")
    deadline = ledger_time(client) + 30
    idle = run.step("broker locks 100 for a moment", create_token_escrow(
        client, broker, carrier.address, issuer.address, "USD", "100", deadline,
        condition=new_secret().condition))
    balances("while the second is locked", idle, 650, 250)
    wait_until(client, deadline)
    undone = run.step("broker cancels it", cancel_token_escrow(
        client, broker, broker.address, idle["tx_json"]["Sequence"]))
    balances("after the cancel", undone, 750, 250)

    print("\n4. A token that may not be locked")
    run.step("second issuer sets Default Ripple only",
             issue_test_token(client, strict, allow_locking=False)[0])
    run.step("broker opens a line to it", trust(client, broker, strict.address, "USD"))
    run.step("second issuer pays the broker 50", pay_token(
        client, strict, broker.address, strict.address, "USD", "50"))
    run.refused("an escrow of a token without locking", expect_refusal(client, EscrowCreate(
        account=broker.address, destination=carrier.address,
        amount=amount(strict.address, "USD", "10"), cancel_after=ledger_time(client) + 3600,
        condition=new_secret().condition), broker), "tecNO_PERMISSION")

    print("\nSteps")
    run.table()
    path = run.save("01_tokens" if network == "testnet" else "01_tokens_" + network, {
        "note": "The token in this run is a test token. It is worth nothing.",
        "wallets": {"issuer": issuer.address, "broker": broker.address,
                    "carrier": carrier.address, "issuer_without_locking": strict.address},
        "balances": seen})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
