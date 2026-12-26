"""
The roadside page: paste a code, see green or red.

    python app/roadside.py --known ADDRESS="Example Shipper dock" \\
                           --known ADDRESS="Example Carrier driver"

Then open http://127.0.0.1:8012/ in a browser on the same machine. A code can
also be opened directly, as /check?p=XL1:...

The accounts after --known are the checker's own list. A record signed by
anyone else is refused. The page answers this machine only, loads nothing
from anywhere, stores nothing and logs no request. It reads the ledger and never
writes to it.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import string
import sys
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Tuple
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl_logistics.net import connect, ripple_now  # noqa: E402
from xrpl_logistics.record import Verdict  # noqa: E402
from xrpl_logistics.roadside import MAX_PAYLOAD, ROADSIDE_FIELDS, check_payload  # noqa: E402

HOST = "127.0.0.1"
MAX_TARGET = MAX_PAYLOAD + 100          # the longest address worth reading
LABELS = {"usdot": "USDOT number", "vin": "VIN", "seal_number": "Seal number"}
HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                               "base-uri 'none'; frame-ancestors 'none'",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "roadside.html"),
          encoding="utf-8") as _file:
    TEMPLATE = string.Template(_file.read())


# ------------------------------------------------------------------- the page

def shown(value: Any) -> str:
    """
    Any value as safe HTML. Text with characters that do not print, such as
    the ones that reverse the reading order, is written out in escapes.
    """
    if not isinstance(value, str) or not value.isprintable():
        value = json.dumps(value)
    return html.escape(value, quote=True)


def age(seconds: int) -> str:
    """How long ago, in the largest unit that fits. A few seconds early is normal."""
    if seconds < -60:
        return "but this machine's clock is behind that, so its age is not known"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'s' if count > 1 else ''} ago"
    return "less than a minute ago"


def _rows(pairs: Any) -> str:
    return "".join(f"<dt>{shown(name)}</dt><dd>{shown(value)}</dd>" for name, value in pairs)


def _verified(facts: Dict[str, Any]) -> str:
    """The green box: what to compare with the truck first, then who signed and when."""
    signers = [("Signed by", f"{s['name']} ({s['address']})") for s in facts["signers"]]
    when = f"{facts['close_time_iso']}, {age(ripple_now() - facts['close_time'])}"
    fields = [(LABELS.get(name, name), value) for name, value in facts["fields"].items()]
    compare = (f'<h3>Now compare these with the truck</h3><dl class="fields">{_rows(fields)}</dl>'
               if fields else "<h3>It shows no fields. It says nothing about this truck.</h3>")
    record = _rows(signers + [("Time on the ledger", when), ("Kind of record", facts["kind"]),
                              ("Job", facts["ref"]), ("Network", facts["network"]),
                              ("Transaction", facts["tx_hash"])])
    return (f'<section class="result verified"><h2>SIGNATURES MATCH</h2>'
            f'<p>This is not a check of authority, insurance or safety.</p>{compare}'
            f"<h3>The record</h3><dl>{record}</dl></section>")


def result_page(verdict: Verdict) -> str:
    """The whole page for one verdict."""
    if verdict.ok:
        return page("Signatures match", _verified(verdict.details))
    if verdict.details.get("no_answer"):
        return page("Not checked", '<section class="result unknown"><h2>NOT CHECKED</h2>'
                                   f"<p>{shown(verdict.reason)}. Try again.</p></section>")
    return page("Refused", '<section class="result refused"><h2>REFUSED</h2>'
                           f"<p>{shown(verdict.reason)}.</p></section>")


def page(title: str, result: str = "") -> str:
    """The template with a result in it. `result` is HTML and must be escaped already."""
    return TEMPLATE.substitute(title=html.escape(title), result=result, limit=MAX_PAYLOAD)


# ----------------------------------------------------------------- the server

def respond(target: str, check: Callable[[str], Verdict]) -> Tuple[int, str]:
    """The status and the page for one address. `check` takes the text of a code."""
    if len(target) > MAX_TARGET:
        return 414, result_page(Verdict(False, "the code is too long"))
    path, _, query = target.partition("?")
    if path == "/" and not query:
        return 200, page("Roadside check")
    if path != "/check":
        return 404, result_page(Verdict(False, "there is no such page"))
    try:
        given = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
    except ValueError:
        given = {}
    if set(given) != {"p"}:
        return 400, result_page(Verdict(False, "the address must hold one code, as p="))
    try:
        return 200, result_page(check(given["p"][0].strip()))
    except Exception:       # a fault in here must never look like an answer
        return 500, result_page(Verdict(False, "something went wrong, so nothing was checked",
                                        {"no_answer": True}))


class Handler(BaseHTTPRequestHandler):
    """Answers GET, for this machine only. make_server() sets `check`."""
    check: Callable[[str], Verdict]
    timeout = 10                        # seconds to wait for a request
    server_version, sys_version = "roadside", ""

    def do_GET(self) -> None:
        # Another site's name can be made to point at this machine. Its pages must not read this.
        port = self.server.server_address[1]
        if self.headers.get("Host") in (f"{HOST}:{port}", f"localhost:{port}"):
            status, body = respond(self.path, self.check)
        else:
            status, body = 403, result_page(Verdict(False, f"open this page at {HOST}"))
        self.send_response(status)
        for name, value in HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, *args: Any) -> None:
        """Log nothing. The address holds the code."""


def make_server(check: Callable[[str], Verdict], port: int = 0) -> ThreadingHTTPServer:
    """A server on 127.0.0.1. Port 0 picks a free one."""
    handler = type("RoadsideHandler", (Handler,), {"check": staticmethod(check)})
    return ThreadingHTTPServer((HOST, port), handler)


def known_account(text: str) -> Tuple[str, str]:
    """ADDRESS=NAME from the command line, as a pair."""
    address, _, name = text.partition("=")
    if not address or not name:
        raise argparse.ArgumentTypeError("write it as ADDRESS=NAME")
    return address, name


def main() -> None:
    parser = argparse.ArgumentParser(description="A local page that checks roadside codes.")
    parser.add_argument("--known", type=known_account, action="append", required=True,
                        metavar="ADDRESS=NAME", help="an account you trust. Repeat for each")
    parser.add_argument("--kind", action="append", metavar="KIND",
                        help="a kind of record to accept (default: bol-pickup). Repeat for more")
    parser.add_argument("--need", action="append", metavar="FIELD",
                        help="a field the code must show (default: usdot, vin, seal_number)")
    parser.add_argument("--network", default="testnet", choices=("testnet", "devnet"))
    parser.add_argument("--port", type=int, default=8012)
    args = parser.parse_args()
    check = partial(check_payload, connect(args.network), known=dict(args.known),
                    kinds=args.kind or ["bol-pickup"], needs=args.need or ROADSIDE_FIELDS)
    try:
        check("")                       # any code will do: this only tries the checker's own list
    except ValueError as error:
        parser.error(str(error))
    server = make_server(check, args.port)
    print(f"Open http://{HOST}:{server.server_address[1]}/ in a browser. Ctrl-C stops it.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
