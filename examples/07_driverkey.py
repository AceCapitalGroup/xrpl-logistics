"""
Driver keys: three ways to let a driver's phone sign for a carrier, on testnet.

  1. Delegation: the driver's account sends a stamp in the carrier's name.
  2. What else that right lets the driver's key do, and what it does not.
  3. Roster: drivers sign with their own keys, and are judged by the list the
     carrier had stamped at the time.
  4. Dead zone: stamps signed offline on Tickets, sent later in reverse order.
  5. Lost phones: one transaction each. What was signed before still stands.
  6. Signer list: why not.
  7. What each way costs.

Every name, number and document in here is fake.

Usage:  python examples/07_driverkey.py
"""
import os
import secrets
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.requests import AccountInfo, AccountObjects, Ledger  # noqa: E402
from xrpl.models.requests.account_objects import AccountObjectType  # noqa: E402
from xrpl.models.transactions import (  # noqa: E402
    AccountSet, DelegateSet, Payment, SetRegularKey, SignerEntry, SignerListSet,
)
from xrpl.models.transactions.delegate_set import Permission  # noqa: E402
from xrpl.transaction import autofill, sign  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import driverkey, handoff, stamp  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    BatchNotApplied, Refusal, Run, ask_patiently, connect, expect_refusal, iso_time,
    make_wallets, retry_connection, ripple_now, send, sign_batch_v1_1,
)
from xrpl_logistics.record import Packet  # noqa: E402

SHIFT = 8 * 3600        # seconds. How long a driver may be without signal
NO_RIGHT = "terNO_DELEGATE_PERMISSION"


class Yard:
    """What every section needs: the ledger, the recorder, the wallets, the load."""

    def __init__(self, client, run, wallets):
        self.client, self.run = client, run
        # Ann's account is a delegate. Ben has an account of his own. Cal's phone
        # holds a key and nothing else: no account, no XRP.
        self.carrier, self.dock, self.ann, self.ben = wallets
        self.cal = Wallet.create()
        self.root = Packet({"load": "LOAD-TEST-0007", "carrier": "Example Carrier LLC",
                            "usdot": "0000000", "truck_vin": "TESTVIN0000000007",
                            "pieces": 22}).root()
        self.ref = "job-" + secrets.token_hex(6)
        self.measured = {}

    def owned(self, name, wallet, ledger_index):
        """Read and record how many objects an account pays reserve for."""
        info = ask_patiently(self.client, AccountInfo(
            account=wallet.address, ledger_index=ledger_index), "lgrNotFound")
        self.measured[name] = info["account_data"]["OwnerCount"]
        print(f"  measured  {name}: {self.measured[name]} objects")

    def no_right(self, name, tx, wallet):
        """
        Record a refusal for want of a delegated right. The code is a "ter": the
        server may try again, so it is final only once the transaction has
        expired. A close LastLedgerSequence keeps that short.
        """
        latest = ask_patiently(self.client, Ledger(ledger_index="validated"), "lgrNotFound")
        tx = type(tx).from_dict(dict(tx.to_dict(),
                                     last_ledger_sequence=latest["ledger_index"] + 5))
        try:
            refusal = expect_refusal(self.client, tx, wallet)
        except RuntimeError as error:
            if "was not confirmed" not in str(error) or NO_RIGHT not in str(error):
                raise
            refusal = Refusal(NO_RIGHT, "it expired and is in no ledger")
        self.run.refused(name, refusal, NO_RIGHT)


def delegation(yard):
    """Section 1. Returns Ann's delegated stamp."""
    client, run, carrier, ann = yard.client, yard.run, yard.carrier, yard.ann
    root, ref = yard.root, yard.ref
    print("\n1. Delegation: Ann's account may stamp in the carrier's name")
    right = [Permission(permission_value=driverkey.STAMP_RIGHT)]
    run.refused("a right for a key with no account", expect_refusal(
        client, DelegateSet(account=carrier.address, authorize=yard.cal.address,
                            permissions=right), carrier), "tecNO_TARGET")
    granted = run.step("carrier delegates one right to Ann",
                       driverkey.grant_stamp_right(client, carrier, ann.address))
    yard.owned("carrier with one delegate", carrier, granted["ledger_index"])
    done = run.step("Ann's delegated pickup stamp", driverkey.delegated_stamp(
        client, ann, carrier.address, root, "pickup", ref))

    def check(name, expect=False, tx_hash=done["hash"], expected_root=root, **changed):
        wanted = dict({"carrier": carrier.address, "driver": ann.address, "kind": "pickup",
                       "ref": ref}, **changed)
        run.check(name, driverkey.verify_delegated_stamp(client, tx_hash, expected_root, **wanted),
                  expect=expect)

    check("Ann's stamp for the carrier", expect=True)
    run.check("the same stamp, put to the core as the carrier's own", stamp.verify_stamp(
        client, done["hash"], root, carrier.address, expected_kind="delegated-pickup",
        expected_ref=ref), expect=False)
    check("the same stamp, said to be Ben's", driver=yard.ben.address)
    check("the same stamp, said to be for another carrier", carrier=yard.dock.address)
    check("the same stamp, as proof of delivery", kind="delivery")
    check("the same stamp, for another job", ref=ref + "-other")
    check("the same stamp, for another record", expected_root="00" * 32)
    own = run.step("carrier's own stamp, same memo", stamp.stamp(
        client, carrier, root, "delegated-pickup", ref))
    check("a stamp the carrier made itself, said to be Ann's", tx_hash=own["hash"])
    return done


def reach(yard):
    """Section 2: what else the right lets Ann's key do."""
    client, run, carrier, dock, ann = yard.client, yard.run, yard.carrier, yard.dock, yard.ann
    root, ref = yard.root, yard.ref
    print("\n2. What else Ann's key can do to the carrier's account")
    memo = stamp.build_memo(root, "delegated-pickup", ref)
    changed = run.step("Ann changes a carrier setting", send(client, AccountSet(
        account=carrier.address, delegate=ann.address, tick_size=5, memos=[memo]), ann))
    run.check("a stamp that also changed a setting", driverkey.verify_delegated_stamp(
        client, changed["hash"], root, carrier=carrier.address, driver=ann.address,
        kind="pickup", ref=ref), expect=False)

    made = run.step("carrier makes a Ticket", driverkey.make_tickets(client, carrier, 1))
    yard.owned("carrier with one delegate and one Ticket", carrier, made["ledger_index"])
    used = run.step("Ann uses up the carrier's Ticket", send(client, driverkey.sign_ticket_stamp(
        ann, made["tickets"][0], root, "arrival", ref, driverkey.last_ledger_in(client, 300),
        carrier=carrier.address)))
    yard.owned("carrier after Ann used its Ticket", carrier, used["ledger_index"])
    run.check("the stamp Ann signed on that Ticket", driverkey.verify_delegated_stamp(
        client, used["hash"], root, carrier=carrier.address, driver=ann.address,
        kind="arrival", ref=ref))

    # The carrier and the dock are in the middle of a co-sign. Ann's key sends
    # one stamp, which takes the sequence number the co-sign was waiting for.
    batch = handoff.build_cosign_batch(client, [dock.address, carrier.address], root,
                                       "tender", ref)
    batch = sign_batch_v1_1(carrier, batch)
    run.step("Ann stamps while a co-sign waits", driverkey.delegated_stamp(
        client, ann, carrier.address, root, "arrival", ref))
    try:
        handoff.submit_cosign_batch(client, batch, dock)
    except BatchNotApplied as error:
        run.step("the co-sign lands and is hollow", error.result)
        run.check("the co-sign that Ann's stamp got in front of", handoff.verify_cosign_batch(
            client, error.result["hash"], root, [dock.address, carrier.address],
            expected_kind="tender", expected_ref=ref, exact_accounts=True), expect=False)
    else:
        raise SystemExit("FAILED: the co-sign was applied")

    print("  And what it cannot do")
    yard.no_right("Ann pays out of the carrier's account", Payment(
        account=carrier.address, delegate=ann.address, destination=ann.address, amount="1"), ann)
    yard.no_right("Ann changes a setting she was not given", AccountSet(
        account=carrier.address, delegate=ann.address, domain="example.test".encode().hex()), ann)
    run.refused("Ann sets a new key on the carrier's account", expect_refusal(
        client, SetRegularKey(account=carrier.address, delegate=ann.address,
                              regular_key=ann.address), ann), "temINVALID")


def roster(yard):
    """Section 3. Returns the first roster, its stamp, and two handoffs judged by it."""
    client, run, carrier, dock = yard.client, yard.run, yard.carrier, yard.dock
    ben, cal, root, ref = yard.ben, yard.cal, yard.root, yard.ref
    print("\n3. Roster: Ben and Cal are on the carrier's list. Ann is not")
    first = driverkey.make_roster(carrier.address, [ben.address, cal.address])
    listed = run.step("carrier stamps its roster",
                      driverkey.publish_roster(client, carrier, first))
    shown = driverkey.show_driver(first, ben.address)

    pickup = run.step("dock and Ben co-sign the pickup", handoff.cosign_batch(
        client, [dock, ben], root, "pickup", ref))
    expected = {"carrier": carrier.address, "others": [dock.address], "ref": ref}

    def check(name, expect=False, **changed):
        wanted = dict(expected, driver=ben.address, shown=shown, kind="pickup")
        wanted.update(changed)
        run.check(name, driverkey.verify_driver_handoff(client, pickup["hash"], root, **wanted),
                  expect=expect)

    check("Ben's pickup, and Ben on the roster", expect=True)

    parties = [cal.address, dock.address]
    signatures = [handoff.sign_detached(wallet, root, "delivery", parties, ripple_now() + 3600,
                                        ref) for wallet in (cal, dock)]
    delivery = run.step("dock stamps the offline delivery", handoff.stamp_detached_bundle(
        client, dock, signatures))
    cals = dict(expected, driver=cal.address, shown=driverkey.show_driver(first, cal.address),
                kind="delivery", signatures=signatures)
    run.check("Cal's offline delivery. Cal has no account", driverkey.verify_driver_handoff(
        client, delivery["hash"], root, **cals), expect=True)

    # Ann writes a roster of her own, with herself on it. Once as herself, and
    # once in the carrier's name with the right she was given in section 1.
    hers = driverkey.make_roster(carrier.address, [yard.ann.address])
    forged = run.step("Ann's roster, in the carrier's name", send(client, AccountSet(
        account=carrier.address, delegate=yard.ann.address,
        memos=[stamp.build_memo(hers.root(), driverkey.ROSTER_KIND)]), yard.ann))
    run.check("Ann, by the roster she stamped through delegation", driverkey.verify_on_roster(
        client, carrier.address, yard.ann.address,
        driverkey.show_driver(hers, yard.ann.address), forged["ledger_index"]), expect=False)
    run.check("Ben, with Ann's roster on the ledger after his", driverkey.verify_on_roster(
        client, carrier.address, ben.address, shown, forged["ledger_index"]))
    run.check("Ann, with Ben's proof", driverkey.verify_on_roster(
        client, carrier.address, yard.ann.address, shown, forged["ledger_index"]), expect=False)
    run.check("Ben, one ledger before the roster", driverkey.verify_on_roster(
        client, carrier.address, ben.address, shown, listed["ledger_index"] - 1), expect=False)
    run.check("Ben, by the dock's roster. It has none", driverkey.verify_on_roster(
        client, dock.address, ben.address, shown, listed["ledger_index"]), expect=False)
    check("Ben's pickup, said to be Cal's", driver=cal.address)
    check("Ben's pickup, as proof of delivery", kind="delivery")
    check("Ben's pickup, for another job", ref=ref + "-other")
    return {"roster": first, "listed": listed, "check_pickup": check, "delivery": delivery,
            "cal": cals}


def dead_zone(yard, first):
    """Section 4. Returns two of Ben's stamps: one sent, one still on his phone."""
    client, run, carrier, ben = yard.client, yard.run, yard.carrier, yard.ben
    root, ref = yard.root, yard.ref
    print("\n4. Dead zone: Ben takes Tickets while he has signal")
    made = run.step("Ben makes three Tickets", driverkey.make_tickets(client, ben, 3))
    tickets, now = made["tickets"], made["ledger_index"]
    yard.owned("Ben with three Tickets", ben, now)
    until = driverkey.last_ledger_in(client, SHIFT)
    print(f"  an 8 hour shift is about {until - now} ledgers here")
    too_soon = driverkey.sign_ticket_stamp(ben, tickets[0], root, "arrival", ref, now)
    # From here to the first send, nothing touches the network.
    arrival, departure, late = (
        driverkey.sign_ticket_stamp(ben, ticket, root, kind, ref, until)
        for ticket, kind in zip(tickets, ("arrival", "departure", "delivery")))

    run.refused("a Ticket stamp with too short an end", expect_refusal(client, too_soon),
                "tefMAX_LEDGER")
    second = run.step("Ben's departure, signed 2nd", stamp.as_stamp(send(client, departure)))
    before = run.step("Ben's arrival, signed 1st, sent last", stamp.as_stamp(send(client, arrival)))
    print(f"  signed in one order, on the ledger in the other: departure in ledger "
          f"{second['ledger_index']}, arrival in {before['ledger_index']}")
    shown = driverkey.show_driver(first["roster"], ben.address)
    for kind, sent in (("arrival", before), ("departure", second)):
        run.check(f"Ben's {kind} stamp", driverkey.verify_driver_stamp(
            client, sent["hash"], root, carrier=carrier.address, driver=ben.address,
            shown=shown, kind=kind, ref=ref))
    run.refused("the arrival stamp, sent a second time", expect_refusal(client, arrival),
                "tefNO_TICKET")
    return {"before": before, "held": late, "shift_ledgers": until - now}


def lost_phones(yard, first, delegated, zone):
    """Section 5."""
    client, run, carrier = yard.client, yard.run, yard.carrier
    ann, ben, cal, root, ref = yard.ann, yard.ben, yard.cal, yard.root, yard.ref
    print("\n5. Two phones are lost: Ann's and Ben's")
    revoked = run.step("carrier revokes Ann's right",
                       driverkey.revoke_stamp_right(client, carrier, ann.address))
    yard.owned("carrier with no delegate", carrier, revoked["ledger_index"])
    run.check("Ann's stamp from before", driverkey.verify_delegated_stamp(
        client, delegated["hash"], root, carrier=carrier.address, driver=ann.address,
        kind="pickup", ref=ref))
    yard.no_right("a stamp by Ann's lost phone", AccountSet(
        account=carrier.address, delegate=ann.address,
        memos=[stamp.build_memo(root, "delegated-delivery", ref)]), ann)

    second = driverkey.make_roster(carrier.address, [cal.address])
    cut = run.step("carrier stamps a roster without Ben",
                   driverkey.publish_roster(client, carrier, second))
    bens = {"carrier": carrier.address, "driver": ben.address, "ref": ref,
            "shown": driverkey.show_driver(first["roster"], ben.address)}
    first["check_pickup"]("Ben's pickup from before", expect=True)
    run.check("Ben's arrival stamp from before", driverkey.verify_driver_stamp(
        client, zone["before"]["hash"], root, kind="arrival", **bens))
    after = run.step("a stamp by Ben's lost phone",
                     stamp.stamp(client, ben, root, "delivery", ref))
    run.check("the stamp by Ben's lost phone", driverkey.verify_driver_stamp(
        client, after["hash"], root, kind="delivery", **bens), expect=False)
    held = run.step("Ben's Ticket stamp, signed before", stamp.as_stamp(
        send(client, zone["held"])))
    run.check("the stamp Ben signed before and sent after", driverkey.verify_driver_stamp(
        client, held["hash"], root, kind="delivery", **bens), expect=False)

    old = dict(first["cal"], shown=driverkey.show_driver(first["roster"], cal.address))
    run.check("Cal's delivery from before, with the proof he had then",
              driverkey.verify_driver_handoff(client, first["delivery"]["hash"], root, **old))
    here = held["ledger_index"]
    run.check("Cal now, with the old proof", driverkey.verify_on_roster(
        client, carrier.address, cal.address, old["shown"], here), expect=False)
    run.check("Cal now, with a proof from the new roster", driverkey.verify_on_roster(
        client, carrier.address, cal.address, driverkey.show_driver(second, cal.address)))
    return cut


def signer_list(yard):
    """Section 6."""
    client, run, carrier, dock, cal = yard.client, yard.run, yard.carrier, yard.dock, yard.cal
    print("\n6. Signer list: why not")
    lone = SignerListSet(account=carrier.address, signer_quorum=1,
                         signer_entries=[SignerEntry(account=cal.address, signer_weight=1)])
    listed = run.step("carrier makes Cal's key a signer", send(client, lone, carrier))
    yard.owned("carrier with a signer list", carrier, listed["ledger_index"])

    def by_cal_alone():
        """One drop out of the carrier's account, signed by Cal's key and nobody else."""
        one_drop = Payment(account=carrier.address, destination=dock.address, amount="1")
        filled = retry_connection(lambda: autofill(one_drop, client, signers_count=1))
        return sign(filled, cal, multisign=True)

    paid = run.step("Cal's key pays out the carrier's XRP", send(client, by_cal_alone()))
    print(f"  accepted  one drop left the carrier's account on Cal's signature alone "
          f"({paid['hash'][:16]}...)")

    # With a dispatcher's key needed as well, the driver's key can do nothing alone.
    dispatch = Wallet.create().address
    run.step("carrier asks for dispatch as well", send(client, SignerListSet(
        account=carrier.address, signer_quorum=33, signer_entries=[
            SignerEntry(account=dispatch, signer_weight=32),
            SignerEntry(account=cal.address, signer_weight=1)]), carrier))
    run.refused("the same payment, once dispatch must sign too",
                expect_refusal(client, by_cal_alone()), "tefBAD_QUORUM")


def costs():
    """Section 7. Returns the table that goes in the results file."""
    print("\n7. What each way costs (reserve is locked, not spent)")
    table = []
    print(f"  {'structure':17}{'drivers':>8}{'accounts':>9}{'objects':>8}{'XRP locked':>11}"
          f"{'tx to add':>10}{'tx to cut':>10}")
    for structure in ("delegation", "roster-accounts", "roster-keys", "signer-list"):
        for drivers in (1, 10, 200):
            cost = driverkey.structure_cost(structure, drivers)
            table.append(dict({"structure": structure, "drivers": drivers}, **cost))
            print(f"  {structure:17}{drivers:>8}{cost['accounts']:>9}{cost['objects']:>8}"
                  f"{cost['reserve_drops'] / 1e6:>11g}{cost['add_one']:>10}"
                  f"{cost['remove_one']:>10}")
    return table


def main():
    client = connect("testnet")
    run = Run("testnet")
    print("Connected to testnet. Making four wallets from one faucet call...")
    yard = Yard(client, run, make_wallets(client, 4, xrp_each=8))
    wallets = {"carrier": yard.carrier.address, "dock": yard.dock.address,
               "driver_ann": yard.ann.address, "driver_ben": yard.ben.address,
               "driver_cal_no_account": yard.cal.address}
    for role, address in wallets.items():
        print(f"  {role:22} {address}")

    delegated = delegation(yard)
    # Anyone can list the carrier's delegates. This is all it takes.
    listed = ask_patiently(client, AccountObjects(
        account=yard.carrier.address, type=AccountObjectType.DELEGATE,
        ledger_index="validated"), "lgrNotFound")["account_objects"]
    public = [entry["Authorize"] for entry in listed]
    print(f"  public    the carrier's delegates, as any outsider can list them: {public}")
    reach(yard)
    first = roster(yard)
    zone = dead_zone(yard, first)
    cut = lost_phones(yard, first, delegated, zone)
    signer_list(yard)
    table = costs()

    print("\nSteps")
    run.table()
    path = run.save("07_driverkey", {
        "note": "Every name, number and document in this run is fake.",
        "wallets": wallets, "packet_root": yard.root, "ref": yard.ref,
        "right_granted": driverkey.STAMP_RIGHT.value, "delegates_anyone_can_list": public,
        "first_roster": {"ledger": first["listed"]["ledger_index"],
                         "at": iso_time(first["listed"]["close_time"])},
        "ben_cut_off": {"ledger": cut["ledger_index"], "at": iso_time(cut["close_time"])},
        "ledgers_in_an_8_hour_shift": zone["shift_ledgers"],
        "objects_owned": yard.measured, "cost_table": table})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
