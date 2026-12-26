"""
Check a saved run against the ledger yourself. Read-only: it sends nothing
and makes no wallet.

For every step in a file under results/, it asks a public server for the
transaction by its hash, and compares what the server holds with what the
file says: that the transaction is validated, its result, the ledger it is
in, and the fee it paid. Most steps succeeded. A few were refused by the
ledger on purpose, and the file says with which code.

Usage:  python examples/check_run.py                       (every saved run)
        python examples/check_run.py results/13_one_load.json

Test networks are reset now and then. After a reset the old transactions are
gone, and this says "not found" for each. A new run of the example makes a
file that checks again.
"""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl_logistics.net import connect, fetch_tx  # noqa: E402

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def problem(client, step):
    """Why the ledger and the file disagree on this step. None if they agree."""
    try:
        found = fetch_tx(client, step.get("hash"))
    except LookupError:
        return "not found"
    if not found.get("validated"):
        return "not validated"
    result = found["meta"]["TransactionResult"]
    if result != step["result"]:
        return f"the ledger says {result}, the file says {step['result']}"
    if found["ledger_index"] != step["ledger_index"]:
        return f"in ledger {found['ledger_index']}, not {step['ledger_index']}"
    if int(found["tx_json"]["Fee"]) != step["fee_drops"]:
        return f"the fee was {found['tx_json']['Fee']} drops, not {step['fee_drops']}"
    return None


def main():
    paths = sys.argv[1:] or sorted(glob.glob(os.path.join(HERE, "results", "*.json")))
    clients, bad = {}, 0
    for path in paths:
        with open(path) as handle:
            run = json.load(handle)
        network = run["network"]
        if network not in clients:
            clients[network] = connect(network)
        problems = [(step["step"], why) for step in run["steps"]
                    for why in [problem(clients[network], step)] if why]
        bad += len(problems)
        agree = len(run["steps"]) - len(problems)
        print(f"{os.path.basename(path):24} {network:8} {agree} of {len(run['steps'])} steps "
              "agree with the ledger")
        for name, why in problems:
            print(f"    {name}: {why}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
