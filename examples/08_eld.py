"""
ELD log anchoring, start to finish, on an XRPL test network.

  1. A made-up ELD output file for one driver-day, with the three levels of
     check value the rule asks for. The driver certifies it.
  2. The driver stamps the certified file: only a salted record's root goes
     on the ledger.
  3. The carrier proposes an edit. The driver reads it, accepts it and
     certifies again. Driver and carrier co-sign the new version, which names
     the last one.
  4. The driver makes an edit alone and stamps version 3.
  5. Roadside: the driver shows three fields and the file, and nothing else.
  6. Things that must be refused, and are. The first one is a forged file
     that passes all three check values.
  7. A day stamped under a private key: the public label says "record" and
     no date can be tested against it. On that day the carrier proposes an
     edit and the driver says no. The refusal is certified and stamped.

Every name, number and document in here is fake. This is not a certified ELD.

Usage:  python examples/08_eld.py            (testnet)
        python examples/08_eld.py devnet
"""
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import Batch  # noqa: E402

from xrpl_logistics import eld, handoff  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    RIPPLE_EPOCH, Run, connect, ledger_time, make_wallets, sign_batch_v1_1, wait_until,
)
from xrpl_logistics.record import Packet, Verdict  # noqa: E402
from xrpl_logistics.stamp import stamp  # noqa: E402

USDOT = "0000000"
DOCK_NOTE = "Receiver paperwork ran to 1330"
PRE_TRIP_NOTE = "Pre-trip began at 0545"


def make_record(log, day, id_salt, previous=None, day_key=None):
    """The file for a certified log, and its packet, which names the version before it."""
    data = eld.write_file(log)
    root = None if previous is None else previous["packet"]["root"]
    packet = eld.make_packet(data, day, id_salt, root, day_key)
    return {"file": data, "packet": packet.to_private_dict()}


def forge(data):
    """
    Move the start of driving from 08:30 to 09:20 and hide 50 minutes. The two
    times have the same digit sum, so no check value has to be worked out again.
    """
    return data.replace(b",083000,", b",092000,")


class Day:
    """The accounts and facts that every check in this run names."""

    def __init__(self, client, run, driver, carrier, id_salt):
        self.client, self.run, self.driver, self.carrier = client, run, driver, carrier
        self.id_salt = id_salt

    def stamp(self, name, record, day, wallet=None, day_key=None):
        """One account stamps a record. The driver, unless another wallet is given."""
        kind, ref = eld.stamp_label(self.driver.address, day, day_key)
        done = self.run.step(name, stamp(
            self.client, wallet or self.driver, record["packet"]["root"], kind, ref))
        # Give every public server time to have this ledger before anyone checks.
        wait_until(self.client, done["close_time"] + 10)
        return dict(record, tx=done["hash"])

    def history(self, name, records, day, expect=True, **changed):
        facts = {"driver": self.driver.address, "carrier": self.carrier.address, "day": day,
                 "id_salt": self.id_salt, "usdot": USDOT}
        facts.update(changed)
        self.run.check(name, eld.verify_history(self.client, records, **facts), expect=expect)

    def roadside(self, name, record, day, data, expect=True, fields=eld.ROADSIDE_FIELDS):
        shown = Packet.from_private_dict(record["packet"]).disclose(fields)
        self.run.check(name, eld.verify_roadside(
            self.client, shown, driver=self.driver.address, carrier=self.carrier.address, day=day,
            data=data), expect=expect)


def cosign(day_run, record, previous, day):
    """Driver and carrier co-sign a version, the way two devices would."""
    driver, carrier, run = day_run.driver, day_run.carrier, day_run.run
    facts = {"driver": driver.address, "carrier": carrier.address, "day": day,
             "id_salt": day_run.id_salt, "usdot": USDOT}
    batch = handoff.build_cosign_batch(day_run.client, [driver.address, carrier.address],
                                       record["packet"]["root"], eld.KIND,
                                       eld.day_ref(driver.address, day))
    sent = batch.to_xrpl()
    # The carrier has the file and the packet, works the root out again, then approves.
    run.check("the carrier's look at version 2 before approving", eld.check_before_signing(
        batch, record, previous, **facts))
    swapped = dict(record, file=forge(record["file"]))
    run.check("the same request, with a forged file attached", eld.check_before_signing(
        batch, swapped, previous, **facts), expect=False)
    back = sign_batch_v1_1(carrier, Batch.from_xrpl(sent)).to_xrpl()
    run.check("the driver's look at the Batch that came back", Verdict(
        {key: value for key, value in back.items() if key != "BatchSigners"} == sent,
        "nothing but the carrier's approval was added"))
    done = run.step("version 2: driver + carrier co-sign", handoff.submit_cosign_batch(
        day_run.client, Batch.from_xrpl(back), driver))
    wait_until(day_run.client, done["close_time"] + 10)
    return dict(record, tx=done["hash"])


def three_versions(client, run, days, day):
    """Steps 1 to 4. Returns the three records and the three logs."""
    print("\n1. The driver certifies a made-up day")
    now = ledger_time(client)
    log = eld.certify(eld.sample_log(day, now), day, now)
    first = make_record(log, day, days.id_salt)
    run.check("the file's event, line and file check values", eld.check_file(first["file"]))
    print(f"  file {eld.file_name(log)}, {len(first['file'])} bytes. It stays off the ledger.")

    print("\n2. The driver stamps version 1")
    first = days.stamp("version 1: driver stamps", first, day)
    days.history("version 1, against the ledger", [first], day)

    print("\n3. The carrier proposes an edit, and the driver certifies again")
    asked, proposal = eld.propose_edit(log, "1A", {"time": "133000"}, DOCK_NOTE)
    run.check("the driver's look at the proposal", eld.check_edit(
        first["file"], eld.write_file(asked)))
    greedy, wrong = eld.propose_edit(log, "19", {"time": "110000"}, "Unloading began earlier")
    try:
        eld.accept_edit(greedy, "19", wrong)
    except ValueError as error:
        run.check("a proposal that cuts 30 minutes of driving", Verdict(False, str(error)),
                  expect=False)
    else:
        raise SystemExit("FAILED: driving time was shortened")
    log_2 = eld.certify(eld.accept_edit(asked, "1A", proposal), day, ledger_time(client))
    second = cosign(days, make_record(log_2, day, days.id_salt, first), first, day)
    days.history("versions 1 and 2, against the ledger", [first, second], day)

    print("\n4. The driver corrects an entry alone")
    log_3 = eld.edit_log(log_2, "12", {"time": "054500"}, PRE_TRIP_NOTE)
    log_3 = eld.certify(log_3, day, ledger_time(client))
    third = days.stamp("version 3: driver stamps", make_record(log_3, day, days.id_salt, second),
                       day)
    days.history("all three versions, against the ledger", [first, second, third], day)
    return [first, second, third], [log, log_2, log_3]


def refusals(client, run, days, day, records, logs, outsider):
    """Step 6: every one of these must fail."""
    print("\n6. Things that must be refused")
    first, second, third = records

    typo = first["file"].replace(b",083000,", b",083100,")
    run.check("one digit changed in the file", eld.check_file(typo), expect=False)
    forged = forge(third["file"])
    run.check("NOTE: a forged file, 50 minutes hidden, passes the rule's own checks",
              eld.check_file(forged))
    days.history("that forged file, shown with the real record",
                 [first, second, dict(third, file=forged)], day, expect=False)
    days.roadside("that forged file, at the roadside", third, day, forged, expect=False)

    days.history("version 2 left out", [first, third], day, expect=False)
    days.history("version 3 left out", [first, second], day, expect=False)
    days.history("the records of another day", records, day - timedelta(days=1), expect=False)
    days.history("the records under another driver's account", records, day, expect=False,
                 driver=outsider.address)
    days.history("the co-sign, with another carrier expected", records, day, expect=False,
                 carrier=outsider.address)
    planted = days.stamp("outsider stamps the driver's record", first, day, outsider)
    days.history("a stamp of version 1 by an outsider", [planted, second, third], day,
                 expect=False)

    days.roadside("version 1 at the roadside, after two edits", first, day, first["file"],
                  expect=False)
    days.roadside("a fourth field shown", third, day, None, expect=False,
                  fields=eld.ROADSIDE_FIELDS + ("usdot",))
    later = dict(logs[2], header=dict(logs[2]["header"], now_time="235959"))
    days.roadside("LIMIT: an honest file, exported again later", third, day,
                  eld.write_file(later), expect=False)
    days.roadside("the same fresh export, shown by the day's events instead", third, day,
                  eld.write_file(later), fields=eld.DAY_FIELDS)
    days.roadside("a forged file, shown by the day's events", third, day, forge(third["file"]),
                  expect=False, fields=eld.DAY_FIELDS)

    # An edit with a convenient date. The file says it was certified two hours
    # before the version it replaces was on the ledger.
    other = day - timedelta(days=1)
    now = ledger_time(client)
    log = eld.certify(eld.sample_log(other, now), other, now)
    honest = days.stamp("second day, version 1", make_record(log, other, days.id_salt), other)
    late = eld.edit_log(log, "12", {"time": "054500"}, PRE_TRIP_NOTE)
    late = eld.certify(late, other, now - 7200)
    backdated = days.stamp("second day: a backdated edit",
                           make_record(late, other, days.id_salt, honest), other)
    days.history("an edit that claims to be two hours older", [honest, backdated], other,
                 expect=False)
    days.roadside("the same edit, at the roadside", backdated, other, backdated["file"],
                  expect=False)

    # Two sets of books: two first versions of one day, each good by itself.
    third_day = day - timedelta(days=2)
    now = ledger_time(client)
    log = eld.certify(eld.sample_log(third_day, now), third_day, now)
    real = days.stamp("third day: the real log", make_record(log, third_day, days.id_salt),
                      third_day)
    days.history("the real log, before the other one exists", [real], third_day)
    data = forge(real["file"])
    packet = eld.make_packet(data, third_day, days.id_salt)
    fake = days.stamp("third day: a second set of books",
                      {"file": data, "packet": packet.to_private_dict()}, third_day)
    days.history("the second set of books, shown alone", [fake], third_day, expect=False)
    days.history("the real log, now that there are two", [real], third_day, expect=False)


def private_day(client, run, days, day):
    """Step 7: a day under a private key, and an edit the driver turns down."""
    print("\n7. A day under a private key, and an edit the driver refuses")
    key = secrets.token_bytes(32)                   # the driver keeps this for good
    now = ledger_time(client)
    log = eld.certify(eld.sample_log(day, now), day, now)
    first = days.stamp("private day, version 1", make_record(log, day, days.id_salt, None, key),
                       day, day_key=key)
    kind, ref = eld.stamp_label(days.driver.address, day, key)
    print(f"  on the ledger: kind {kind!r}, ref {ref}")
    days.history("the private day, checked with the key", [first], day, day_key=key)
    days.history("the same day, checked by somebody without the key", [first], day,
                 expect=False)

    asked, proposal = eld.propose_edit(log, "1A", {"time": "133000"}, DOCK_NOTE)
    refused = eld.certify(eld.reject_edit(asked, proposal), day, ledger_time(client))
    second = days.stamp("private day, version 2: the driver said no to an edit",
                        make_record(refused, day, days.id_salt, first, key), day,
                        day_key=key)
    days.history("both versions, with the refusal on record", [first, second], day, day_key=key)
    days.history("the refusal left out", [first], day, expect=False, day_key=key)


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making three wallets from one faucet call...")
    carrier, driver, outsider = make_wallets(client, 3, xrp_each=10)
    wallets = {"driver": driver.address, "carrier": carrier.address, "outsider": outsider.address}
    for role, address in wallets.items():
        print(f"  {role:10} {address}")
    days = Day(client, run, driver, carrier, secrets.token_hex(16))
    now = datetime.fromtimestamp(ledger_time(client) + RIPPLE_EPOCH, timezone.utc)
    day = (now - timedelta(days=2)).date()      # a day that is over in every time zone

    records, logs = three_versions(client, run, days, day)
    print("\n5. Roadside: three fields and the file")
    days.roadside("date, check value and digest alone", records[2], day, None)
    days.roadside("the same, with the file handed over", records[2], day, records[2]["file"])
    refusals(client, run, days, day, records, logs, outsider)
    private_day(client, run, days, day - timedelta(days=3))

    print("\nSteps")
    run.table()
    path = run.save("08_eld" if network == "testnet" else "08_eld_" + network, {
        "note": "Every name, number and document in this run is fake. Not a certified ELD.",
        "wallets": wallets, "ref": eld.day_ref(driver.address, day),
        "file_bytes": len(records[0]["file"]),
        "versions": [{"root": record["packet"]["root"], "tx": record["tx"],
                      "file_check": record["packet"]["fields"]["file_check"],
                      "file_sha256": record["packet"]["fields"]["file_sha256"]}
                     for record in records]})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
