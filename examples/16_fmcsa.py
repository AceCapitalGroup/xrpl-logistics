"""
What FMCSA's public data said about a USDOT number, next to a booking.

By default nothing is sent. The rows are made up, and five made-up cases show
the three answers: matches, differs and not checked. It uses no ledger, makes
no wallets and saves no run.

With --live it makes one GET request to data.transportation.gov for the
USDOT number you give, and prints what came back.

Usage:  python examples/16_fmcsa.py
        python examples/16_fmcsa.py --live USDOT_NUMBER [carrier|broker]
"""
import argparse
import json
import os
import sys
from email.utils import formatdate

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl_logistics import fmcsa  # noqa: E402

FREIGHT = "Motor Carrier of Property (Except Household Goods)"


def made_up(*rows):
    """Stand in for the data portal: these rows, updated just now."""
    def fetch(_url, _timeout):
        return {"Last-Modified": formatdate(usegmt=True)}, json.dumps(rows).encode()
    return fetch


def no_answer(_url, _timeout):
    raise TimeoutError


def show(title, record, role, **named):
    print(f"\n--- {title}")
    print(fmcsa.report(record, fmcsa.compare(record, role, **named)))


def main(arguments=None):
    parser = argparse.ArgumentParser(description="FMCSA's public data, next to a booking.")
    parser.add_argument("--live", metavar="USDOT_NUMBER", help="make one real GET request")
    parser.add_argument("role", nargs="?", choices=fmcsa.ROLES, default="carrier")
    chosen = parser.parse_args(arguments)
    if chosen.live is not None:
        show(f"live, as a {chosen.role}", fmcsa.lookup(chosen.live), chosen.role)
        return

    active = {"usdot_number": "0", "docket_number": "MC000000", "op_auth_type": FREIGHT,
              "op_auth_status": "Active", "min_cov_amount": "750000", "bipd_file": "750000",
              "cargo_req": "false", "cargo_file": "false", "bond_req": "false",
              "bond_file": "false"}
    ended = dict(active, op_auth_status="Inactive", bipd_file="0")
    print("Made-up rows. Nothing was sent.")
    show("booked as a freight carrier, MC 000000",
         fmcsa.lookup("0000000", fetch=made_up(active)), "carrier",
         authority_type=FREIGHT, docket="MC 000000")
    show("the same company, booked as a broker",
         fmcsa.lookup("0000000", fetch=made_up(active)), "broker")
    show("the authority has ended",
         fmcsa.lookup("0000000", fetch=made_up(ended)), "carrier")
    show("the company is not in the set",
         fmcsa.lookup("0000000", fetch=made_up()), "carrier")
    show("the data portal does not answer",
         fmcsa.lookup("0000000", fetch=no_answer), "carrier")


if __name__ == "__main__":
    main()
