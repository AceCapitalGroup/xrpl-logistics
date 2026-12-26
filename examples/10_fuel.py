"""
A diesel price feed, a fuel surcharge and a fuel advance, on an XRPL test network.

A made-up load runs 620 miles. The surcharge is one cent a mile for every
six cents of diesel above 3.00. The driver gets a 600 dollar fuel advance
that can be spent at one made-up truck stop.

  1. A publisher posts a diesel price for the week.
  2. Broker and carrier co-sign a rate confirmation that holds the surcharge
     schedule. Dock and driver co-sign the pickup.
  3. A dearer week is posted. The surcharge is still worked out from the
     price the ledger held at pickup.
  4. Prices and bills that must be refused, and are: too old, from another
     publisher, from another week, from a second pickup.
  5. The broker makes the fuel token and approves the driver and the truck
     stop. The driver buys fuel. Nobody else can be paid with it.
  6. The card is reported lost: the broker locks the driver's balance.
  7. Settlement: the broker takes back what was not spent, the truck stop
     redeems what it was paid, and the carrier checks the sums.

The prices are SYNTHETIC. The token is worth nothing. Every name is fake.

Usage:  python examples/10_fuel.py            (testnet)
        python examples/10_fuel.py devnet
"""
import os
import secrets
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.requests import AccountInfo  # noqa: E402
from xrpl.models.transactions import (  # noqa: E402
    MPTokenAuthorize, MPTokenAuthorizeFlag, MPTokenIssuanceDestroy, OracleSet,
)
from xrpl.models.transactions.oracle_set import PriceData  # noqa: E402

from xrpl_logistics import fuel, handoff  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    RIPPLE_EPOCH, Run, ask_patiently, connect, expect_refusal, iso_time, ledger_time,
    make_wallets, send, wait_until,
)
from xrpl_logistics.record import Packet, Verdict  # noqa: E402
from xrpl_logistics.stamp import build_memo  # noqa: E402

ROLES = ("publisher", "broker", "carrier", "dock", "driver", "station", "stranger")
FORTNIGHT = 14 * fuel.DAY


# ------------------------------------------------------------------- helpers

def mondays(client):
    """The Monday of last week and of this week, by the ledger's clock."""
    today = datetime.strptime(iso_time(ledger_time(client))[:10], "%Y-%m-%d")
    this = today - timedelta(days=today.weekday())
    return [day.strftime("%Y-%m-%d") for day in (this - timedelta(days=7), this)]


def rate_confirmation(feed):
    """A made-up rate confirmation. The surcharge schedule and the miles are two of its fields."""
    schedule = fuel.Schedule(feed, base="3.000", step="0.060", cents_per_step="1",
                             max_age_days=14)
    return Packet({"load": "LOAD-TEST-0010",
                   "broker": "Example Broker LLC",
                   "carrier": {"name": "Example Carrier LLC", "usdot": "0000000"},
                   "linehaul": {"amount": "1850.00", "currency": "USD"},
                   "miles": 620,
                   "fuel_schedule": schedule.to_field()})


def owner_counts(client, w, names, ledger_index):
    """How many ledger objects each account pays a reserve for."""
    return {name: ask_patiently(client, AccountInfo(
        account=getattr(w, name).address, ledger_index=ledger_index),
        "lgrNotFound")["account_data"]["OwnerCount"] for name in names}


# --------------------------------------------------------------------- steps

def agree_and_pick_up(client, run, w, feed, last_week):
    """Steps 1 and 2: a price, a rate confirmation with a schedule in it, a pickup."""
    print("\n1. The publisher posts last week's price")
    first = run.step("publisher posts 4.230", fuel.post_price(
        client, w.publisher, feed, "4.230", last_week))
    run.check("the price in the feed", fuel.verify_price(
        client, feed, FORTNIGHT, first["ledger_index"]))

    print("\n2. Broker and carrier agree, dock and driver pick up")
    packet = rate_confirmation(feed)
    theirs = Packet.from_private_dict(packet.to_private_dict())     # the carrier rebuilds the root
    terms = theirs.disclose(["fuel_schedule", "miles"])
    run.check("the carrier's look at the terms before it signs",
              fuel.check_rate_confirmation(theirs.root(), terms, feed))
    load = fuel.Load(packet.root(), "job-" + secrets.token_hex(6), w.broker.address,
                     w.carrier.address, w.dock.address, w.driver.address)
    agreed = run.step("rate confirmation co-sign", handoff.cosign_batch(
        client, [w.broker, w.carrier], load.root, fuel.RATE_KIND, load.ref))
    pickup = run.step("pickup co-sign", handoff.cosign_batch(
        client, [w.dock, w.driver], load.root, fuel.PICKUP_KIND, load.ref))
    return SimpleNamespace(load=load, terms=terms, agreed=agreed["hash"], pickup=pickup["hash"],
                           first=first)


def bill(client, run, w, feed, this_week, trip):
    """Steps 3 and 4: the surcharge from the pickup's price, and what must be refused."""
    def check(name, billed, expect, load=trip.load, by=feed, pickup=trip.pickup):
        verdict = fuel.verify_surcharge(client, load, trip.terms, by, trip.agreed, pickup, billed)
        run.check(name, verdict, expect)
        return verdict

    print("\n3. A dearer week, and the surcharge for the load")
    dearer = run.step("publisher posts 4.410", fuel.post_price(
        client, w.publisher, feed, "4.410", this_week))
    run.check("the price in the feed now", fuel.verify_price(
        client, feed, FORTNIGHT, dearer["ledger_index"]))
    good = check("a surcharge of 124.00, from the price at pickup", "124.00", True)

    print("\n4. Prices and bills that must be refused")
    check("a bill worked out from today's price", "142.60", False)
    check("the same bill for another job", "124.00", False,
          load=replace(trip.load, ref=trip.load.ref + "-other"))
    again = run.step("dock and driver sign pickup again", handoff.cosign_batch(
        client, [w.dock, w.driver], trip.load.root, fuel.PICKUP_KIND, trip.load.ref))
    check("a bill on the second pickup, in the dearer week", "142.60", False,
          pickup=again["hash"])

    imposter = replace(feed, publisher=w.stranger.address)
    run.step("stranger posts 5.910, same feed name", fuel.post_price(
        client, w.stranger, imposter, "5.910", this_week))
    swapped = rate_confirmation(imposter)
    run.check("a rate confirmation that names the stranger's feed", fuel.check_rate_confirmation(
        swapped.root(), swapped.disclose(["fuel_schedule", "miles"]), feed), expect=False)
    check("the load's bill, against the stranger's feed", "124.00", False, by=imposter)

    posted = dearer["tx_json"]["LastUpdateTime"] - RIPPLE_EPOCH
    wait_until(client, posted + 40)
    run.check("the latest price, read by someone who wants it 20 seconds fresh",
              fuel.verify_price(client, feed, 20), expect=False)
    run.refused("a price backdated by an hour", expect_refusal(client, OracleSet(
        account=w.publisher.address, oracle_document_id=feed.document,
        last_update_time=ledger_time(client) + RIPPLE_EPOCH - 3600,
        price_data_series=[PriceData(base_asset=feed.asset, quote_asset="USD", asset_price=9990,
                                     scale=3)]), w.publisher), "tecINVALID_UPDATE_TIME")
    return good.details


def spend(client, run, w, advance):
    """Step 5: make the token, approve two holders, buy fuel, and try to pay a stranger."""
    print("\n5. The fuel advance")
    made = run.step("broker makes the fuel token", fuel.issue_advance(client, w.broker, advance))
    token = fuel.issuance_id(made["tx_json"])
    for name in ("station", "driver"):
        run.step(f"{name} opts in", fuel.opt_in(client, getattr(w, name), token))
        ready = run.step(f"broker approves the {name}", fuel.approve_holder(
            client, w.broker, token, getattr(w, name).address))
        run.check(f"the truck stop's look, with the {name} approved", fuel.verify_advance(
            client, made["hash"], advance, ready["ledger_index"]), expect=name == "driver")
    run.check("the same token, for someone who expects another issuer", fuel.verify_advance(
        client, made["hash"], replace(advance, issuer=w.stranger.address),
        ready["ledger_index"]), expect=False)
    run.step("broker pays out 600.00", send(client, fuel.fuel_payment(
        w.broker.address, w.driver.address, token, "600.00"), w.broker))

    invoice = Packet({"seller": "Example Truck Stop 1", "product": "diesel", "gallons": "97.518",
                      "price": "4.230", "amount": "412.50"})
    paid = run.step("driver pays the truck stop 412.50", send(client, fuel.fuel_payment(
        w.driver.address, w.station.address, token, "412.50",
        [build_memo(invoice.root(), fuel.PURCHASE_KIND, advance.ref)]), w.driver))
    run.check("the truck stop's look at the payment", fuel.verify_fuel_payment(
        client, paid["hash"], advance, token, "412.50", invoice.root()))
    run.check("the same payment, for another fuel invoice", fuel.verify_fuel_payment(
        client, paid["hash"], advance, token, "412.50", Packet({"amount": "412.50"}).root()),
        expect=False)

    to_stranger = fuel.fuel_payment(w.driver.address, w.stranger.address, token, "50.00")
    run.refused("driver pays a stranger", expect_refusal(client, to_stranger, w.driver),
                "tecNO_AUTH")
    run.step("stranger opts in by itself", fuel.opt_in(client, w.stranger, token))
    run.refused("driver pays the stranger again", expect_refusal(client, to_stranger, w.driver),
                "tecNO_AUTH")
    return made["hash"], token


def lose_the_card(client, run, w, advance, made, token):
    """Step 6: a locked balance cannot buy fuel. It can still go back to the issuer."""
    print("\n6. The card is reported lost")
    locked = run.step("broker locks the driver", fuel.lock_holder(
        client, w.broker, token, w.driver.address))
    run.check("the truck stop's look at the token now", fuel.verify_advance(
        client, made, advance, locked["ledger_index"]), expect=False)
    run.refused("locked driver pays the truck stop", expect_refusal(client, fuel.fuel_payment(
        w.driver.address, w.station.address, token, "50.00"), w.driver), "tecLOCKED")
    run.step("locked driver returns 10.00: allowed", send(client, fuel.fuel_payment(
        w.driver.address, w.broker.address, token, "10.00"), w.driver))


def settle(client, run, w, advance, made, token):
    """Step 7: the rest goes back, the truck stop redeems, and the carrier checks the sums."""
    print("\n7. Settlement")
    run.check("a settlement before the rest is taken back", fuel.verify_settlement(
        client, made, advance, "412.50", run.steps[-1]["ledger_index"]), expect=False)
    # The broker asks for the whole advance. The ledger takes the 177.50 that is left.
    run.step("broker claws back what is left", fuel.claw_back(
        client, w.broker, token, w.driver.address, "600.00"))
    redeemed = run.step("truck stop redeems 412.50", send(client, fuel.fuel_payment(
        w.station.address, w.broker.address, token, "412.50"), w.station))
    left = fuel.outstanding(client, token, redeemed["ledger_index"])
    run.check("nothing is left in anyone's hands", Verdict(left == 0, f"{left} outstanding"))
    done = fuel.verify_settlement(client, made, advance, "412.50", redeemed["ledger_index"])
    run.check("the carrier's look at the fuel deduction", done)
    run.check("a settlement that deducts the whole advance", fuel.verify_settlement(
        client, made, advance, "600.00", redeemed["ledger_index"]), expect=False)

    holders = ("publisher", "broker", "driver", "station")
    before = owner_counts(client, w, holders, redeemed["ledger_index"])
    run.step("broker destroys the empty token", send(client, MPTokenIssuanceDestroy(
        account=w.broker.address, mptoken_issuance_id=token), w.broker))
    for name in ("driver", "station"):
        last = run.step(f"{name} clears its entry", send(client, MPTokenAuthorize(
            account=getattr(w, name).address, mptoken_issuance_id=token,
            flags=int(MPTokenAuthorizeFlag.TF_MPT_UNAUTHORIZE)), getattr(w, name)))
    return done.details, {"while_open": before,
                          "after": owner_counts(client, w, holders, last["ledger_index"])}


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making {len(ROLES)} wallets from one faucet call...")
    w = SimpleNamespace(**dict(zip(ROLES, make_wallets(client, len(ROLES), xrp_each=10))))
    feed = fuel.Feed(w.publisher.address, document=1, series="DIESEL-US")
    last_week, this_week = mondays(client)

    trip = agree_and_pick_up(client, run, w, feed, last_week)
    billed = bill(client, run, w, feed, this_week, trip)
    advance = fuel.Advance(w.broker.address, w.driver.address, w.station.address, "600.00",
                           trip.load.root, trip.load.ref)
    made, token = spend(client, run, w, advance)
    lose_the_card(client, run, w, advance, made, token)
    sums, reserves = settle(client, run, w, advance, made, token)

    print("\nSteps")
    run.table()
    path = run.save("10_fuel" if network == "testnet" else "10_fuel_" + network, {
        "note": "The diesel prices in this run are synthetic. The token is worth nothing.",
        "wallets": {name: getattr(w, name).address for name in ROLES},
        "surcharge": {"price": str(billed["price"]), "week": billed["week"],
                      "posting": billed["posting"], "pickup_ledger": billed["ledger_index"],
                      "cents_per_mile": str(billed["cents_per_mile"]),
                      "amount": str(billed["amount"])},
        "settlement": {name: str(value) for name, value in sums.items()},
        "objects_with_a_reserve": reserves})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
