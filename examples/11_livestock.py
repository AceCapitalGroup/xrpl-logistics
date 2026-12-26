"""
Three made-up cattle hauls, chute to pens, on an XRPL test network.

  1. Haul A is loaded: seller and driver co-sign the head count, the class,
     the weights and the papers.
  2. On the road: driver A rests the cattle, and a brand inspector sees two
     fields. Driver B, on haul B, cuts the rest short.
  3. Haul A is unloaded: feedlot and driver co-sign what got off. Death loss
     and shrink are worked out from the two records.
  4. Haul B is unloaded at a sale barn, and the buyer signs too.
  5. The clock. Nobody can wait 28 hours in an example. So the same check is
     run with the real limits, and again with a limit of 90 seconds and a
     rest of 30.
  6. An insurer sees counts only.
  7. Things that must be refused, and are. Haul C is signed with the wrong
     load record behind it.

Every name, number and document in here is fake.

Usage:  python examples/11_livestock.py            (testnet)
        python examples/11_livestock.py devnet
"""
import copy
import os
import secrets
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import Batch  # noqa: E402

from xrpl_logistics import handoff, livestock  # noqa: E402
from xrpl_logistics.livestock import LOAD, REST_END, REST_START, UNLOAD  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    Run, connect, make_wallets, sign_batch_v1_1, wait_until,
)
from xrpl_logistics.record import Verdict, file_digest  # noqa: E402
from xrpl_logistics.stamp import stamp  # noqa: E402

DRILL = {"limit": 90, "rest": 30}       # seconds. They stand in for 28 hours and 5 hours.


def ticket(gross, tare):
    """A made-up scale ticket."""
    return {"gross_lb": gross, "tare_lb": tare, "net_lb": gross - tare}


def paper(folder, name):
    """The digest of a made-up document. The document itself goes nowhere."""
    path = os.path.join(folder, name + ".txt")
    with open(path, "w") as f:
        f.write(f"SAMPLE {name.upper()}. NOT A REAL DOCUMENT. Test data only.\n")
    return file_digest(path)


def load_record(folder, letter, head, weights):
    """A made-up load. The salts behind the premises hashes stay with the seller."""
    return livestock.make_load_record({
        "lot_id": f"LOT-TEST-{letter}", "animal_class": "feeder steers", "head_count": head,
        "weights": weights, "brand_certificate_number": f"BRAND-TEST-{letter}",
        "brand_certificate_sha256": paper(folder, f"brand certificate {letter}"),
        "vet_certificate_sha256": paper(folder, f"veterinary certificate {letter}"),
        "origin_premises_hash": livestock.premises_hash("PREMISES-TEST-1", secrets.token_hex(16)),
        "destination_premises_hash": livestock.premises_hash("PREMISES-TEST-2",
                                                             secrets.token_hex(16)),
        "trailer_id": f"TRAILER-TEST-{letter}"})


def unload_record(load_root, alive, dead, down, weights):
    return livestock.make_unload_record(load_root, {
        "head_received": alive, "dead_on_arrival": dead, "downers": down, "weights": weights})


def on_two_devices(client, run, name, packet, kind, ref, builder, driver, look, right, wrong):
    """
    The builder draws up the co-sign. The driver compares the whole record with
    their own count, then approves. The builder checks that the Batch came back
    unchanged, signs and submits.
    """
    batch = handoff.build_cosign_batch(client, [builder.address, driver.address], packet.root(),
                                       kind, ref)
    sent = batch.to_xrpl()
    run.check(f"{name}: a driver who counted differently", look(batch, wrong), expect=False)
    run.check(f"{name}: the driver's look before approving", look(batch, right))
    back = sign_batch_v1_1(driver, batch).to_xrpl()
    run.check(f"{name}: the Batch that came back", Verdict(
        {key: value for key, value in back.items() if key != "BatchSigners"} == sent,
        "nothing but the driver's approval was added"))
    return run.step(name, handoff.submit_cosign_batch(client, Batch.from_xrpl(back), builder))


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making five wallets from one faucet call...")
    seller, driver_a, driver_b, receiver, buyer = make_wallets(client, 5, xrp_each=5)
    wallets = {"seller": seller.address, "driver_a": driver_a.address,
               "driver_b": driver_b.address, "receiver": receiver.address,
               "buyer": buyer.address}
    for role, address in wallets.items():
        print(f"  {role:10} {address}")
    ref_a, ref_b, ref_c = ("haul-" + secrets.token_hex(6) for _ in range(3))
    names_a = {"seller": seller.address, "driver": driver_a.address, "ref": ref_a}
    names_b = {"seller": seller.address, "driver": driver_b.address, "ref": ref_b}
    names_c = dict(names_a, ref=ref_c)
    ends_a = dict(names_a, receiver=receiver.address)
    ends_b = dict(names_b, receiver=receiver.address, buyer=buyer.address)
    ends_c = dict(names_c, receiver=receiver.address)
    with tempfile.TemporaryDirectory() as folder:
        load_a = load_record(folder, "A", 62, ticket(79800, 32990))
        load_b = load_record(folder, "B", 60, ticket(78400, 33100))
        load_c = load_record(folder, "C", 58, ticket(77000, 33000))

    print("\n1. Loading")
    loaded_a = on_two_devices(
        client, run, "haul A load: seller + driver", load_a, LOAD, ref_a, seller, driver_a,
        lambda batch, counted: livestock.check_load_signing(
            client, batch, load_a.to_private_dict(), counted=counted, **names_a),
        right={"head_count": 62}, wrong={"head_count": 61})

    print("\n2. On the road")
    rest = run.step("haul A rest starts", stamp(client, driver_a, load_a.root(), REST_START, ref_a))
    loaded_b = run.step("haul B load: seller + driver", handoff.cosign_batch(
        client, [seller, driver_b], load_b.root(), LOAD, ref_b))
    run.step("haul B rest starts", stamp(client, driver_b, load_b.root(), REST_START, ref_b))
    run.step("haul B rest ends too soon", stamp(client, driver_b, load_b.root(), REST_END, ref_b))
    wait_until(client, rest["close_time"] + DRILL["rest"])
    run.check("haul A under way, real limits", livestock.verify_road(
        client, livestock.make_proof(load_a, loaded_a["hash"]), **names_a))
    shown = load_a.disclose(livestock.BRAND_FIELDS)
    seen = {"brand_certificate_number": "BRAND-TEST-A", "head_count": 62}
    run.check("brand inspector: certificate number and head count",
              livestock.verify_brand(client, loaded_a["hash"], shown, seen, **names_a))
    run.check("brand inspector: another number on the paper",
              livestock.verify_brand(client, loaded_a["hash"], shown, dict(
                  seen, brand_certificate_number="BRAND-TEST-X"), **names_a), expect=False)
    run.check("brand inspector: two more head on the truck",
              livestock.verify_brand(client, loaded_a["hash"], shown, dict(seen, head_count=64),
                                     **names_a), expect=False)
    run.step("haul A rest ends", stamp(client, driver_a, load_a.root(), REST_END, ref_a))

    print("\n3. Haul A at the feedlot")
    unload_a = unload_record(load_a.root(), 61, 1, 1, ticket(76900, 33000))
    counted = {"head_received": 61, "dead_on_arrival": 1, "downers": 1}
    unloaded_a = on_two_devices(
        client, run, "haul A unload: feedlot + driver", unload_a, UNLOAD, ref_a, receiver, driver_a,
        lambda batch, counted: livestock.check_unload_signing(
            client, batch, unload_a.to_private_dict(),
            livestock.make_proof(load_a, loaded_a["hash"]), counted=counted, **ends_a),
        right=counted, wrong=dict(counted, downers=0))
    proof_a = livestock.make_proof(load_a, loaded_a["hash"], unload_a, unloaded_a["hash"])
    haul_a = livestock.verify_haul(client, proof_a, **ends_a)
    run.check("haul A, both records", haul_a)

    print("\n4. Haul B at the sale barn, with the buyer")
    wait_until(client, loaded_b["close_time"] + DRILL["limit"])
    unload_b = unload_record(load_b.root(), 60, 0, 0, ticket(76700, 33100))
    unloaded_b = run.step("haul B unload: barn, driver, buyer", handoff.cosign_batch(
        client, [receiver, driver_b, buyer], unload_b.root(), UNLOAD, ref_b))
    proof_b = livestock.make_proof(load_b, loaded_b["hash"], unload_b, unloaded_b["hash"])
    haul_b = livestock.verify_haul(client, proof_b, **ends_b)
    run.check("haul B, signed by three", haul_b)

    print("\n5. The clock")
    run.check("haul A, real limits", livestock.verify_road(client, proof_a, **ends_a))
    run.check("haul B, real limits", livestock.verify_road(client, proof_b, **ends_b))
    run.check("haul A, drill limits: a full rest",
              livestock.verify_road(client, proof_a, **ends_a, **DRILL))
    run.check("haul B, drill limits: the rest was cut short",
              livestock.verify_road(client, proof_b, **ends_b, **DRILL), expect=False)

    print("\n6. What the insurer sees")
    counts = livestock.make_proof(load_a, loaded_a["hash"], unload_a, unloaded_a["hash"],
                                  weights=False)
    run.check("insurer: counts only", livestock.verify_haul(client, counts, **ends_a))
    print("  the insurer was shown:",
          ", ".join(item["name"] for part in ("load", "unload") for item in counts[part]["fields"]))

    print("\n7. Things that must be refused")
    changed = copy.deepcopy(proof_a)
    changed["load"]["fields"][0]["value"] = 64
    run.check("a head count changed after signing",
              livestock.verify_haul(client, changed, **ends_a), expect=False)
    changed = copy.deepcopy(proof_a)
    changed["unload"]["fields"][2]["value"] = 0
    run.check("the dead animal taken out after signing",
              livestock.verify_haul(client, changed, **ends_a), expect=False)
    run.check("haul A's records under haul B's ref",
              livestock.verify_haul(client, proof_a, **dict(ends_a, ref=ref_b)), expect=False)
    run.check("haul A, where the buyer should have signed",
              livestock.verify_haul(client, proof_a, buyer=buyer.address, **ends_a), expect=False)
    run.check("haul B, with the buyer not named",
              livestock.verify_haul(client, proof_b, **{
                  key: value for key, value in ends_b.items() if key != "buyer"}), expect=False)
    run.check("haul A's load record, offered as the unload record",
              livestock.verify_haul(client, dict(
                  proof_a, unload_tx=loaded_a["hash"], unload=proof_a["load"]), **ends_a),
              expect=False)
    run.check("brand inspector: haul A's papers again, for another load",
              livestock.verify_brand(client, loaded_a["hash"], shown, seen, **names_a),
              expect=False)

    # Haul C. The crew at the pens picks up haul A's load record by mistake.
    loaded_c = run.step("haul C load: seller + driver", handoff.cosign_batch(
        client, [seller, driver_a], load_c.root(), LOAD, ref_c))
    start_c = livestock.make_proof(load_c, loaded_c["hash"])
    mixed_up = unload_record(load_a.root(), 58, 0, 0, None)
    batch = handoff.build_cosign_batch(client, [receiver.address, driver_a.address],
                                       mixed_up.root(), UNLOAD, ref_c)
    counted = {"head_received": 58, "dead_on_arrival": 0, "downers": 0}
    run.check("haul C: asked to sign for the wrong load", livestock.check_unload_signing(
        client, batch, mixed_up.to_private_dict(), start_c, counted=counted, **ends_c),
              expect=False)
    signed = run.step("haul C unload: signed anyway", handoff.submit_cosign_batch(
        client, sign_batch_v1_1(driver_a, batch), receiver))
    run.check("haul C: an unload record with the wrong load root", livestock.verify_haul(
        client, livestock.make_proof(load_c, loaded_c["hash"], mixed_up, signed["hash"]),
        **ends_c), expect=False)

    # They try to put it right with a second record. That is refused as well.
    wait_until(client, signed["close_time"] + 10)       # let every public server catch up
    mended = unload_record(load_c.root(), 58, 0, 0, None)
    batch = handoff.build_cosign_batch(client, [receiver.address, driver_a.address],
                                       mended.root(), UNLOAD, ref_c)
    run.check("haul C: asked to sign a second unload record", livestock.check_unload_signing(
        client, batch, mended.to_private_dict(), start_c, counted=counted, **ends_c),
              expect=False)
    signed = run.step("haul C second unload: signed anyway", handoff.submit_cosign_batch(
        client, sign_batch_v1_1(driver_a, batch), receiver))
    run.check("haul C: two unload records for one haul", livestock.verify_haul(
        client, livestock.make_proof(load_c, loaded_c["hash"], mended, signed["hash"]),
        **ends_c), expect=False)

    print("\nSteps")
    run.table()
    path = run.save("11_livestock" if network == "testnet" else "11_livestock_" + network, {
        "note": "Every name, number and document in this run is fake.",
        "wallets": wallets, "drill_seconds": DRILL,
        "hauls": [{"ref": ref, "load_root": haul.details["load_root"],
                   "unload_root": haul.details["unload_root"],
                   "numbers": {name: None if value is None else str(value)
                               for name, value in haul.details["numbers"].items()}}
                  for ref, haul in ((ref_a, haul_a), (ref_b, haul_b))]})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
