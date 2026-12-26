# Examples

Each example runs on the XRPL test network with fresh faucet wallets that
live in memory. Every name, number and document in them is fake, and every
dollar is a test token worth nothing. Each one prints what it verified and
what it refused, and saves its run in `results/`.

Run one from the top of the project:

```
python examples/00_core.py            # testnet
python examples/00_core.py devnet
```

| Example | What it shows | Saved run | Module page |
|---|---|---|---|
| `00_core.py` | The whole core: stamp a record, co-sign it on the ledger and offline, show two fields to an outsider | `results/00_core.json` | [CORE](../docs/CORE.md) |
| `01_tokens.py` | A test dollar, trust lines, and escrows that hold tokens | `results/01_tokens.json` | [CORE](../docs/CORE.md) |
| `02_tender.py` | A load tender, and the dock's check that the truck is from the hired carrier | `results/02_tender.json` | [tender](../docs/modules/tender.md) |
| `03_bol.py` | A straight bill, a roadside look, and an order bill given up at delivery | `results/03_bol.json` | [bol](../docs/modules/bol.md) |
| `04_paydelivery.py` | Pay on delivery, a fuel advance, and a holdback with an arbiter | `results/04_paydelivery.json` | [paydelivery](../docs/modules/paydelivery.md) |
| `05_factoring.py` | Selling an invoice once, the notice to the payer, and payment to the right holder | `results/05_factoring.json` | [factoring](../docs/modules/factoring.md) |
| `06_identity.py` | Who a carrier or a broker is: credentials from others, which they can take back | `results/06_identity.json` | [identity](../docs/modules/identity.md) |
| `07_driverkey.py` | Three ways to let a driver's phone sign for a carrier, and to cut it off | `results/07_driverkey.json` | [driverkey](../docs/modules/driverkey.md) |
| `08_eld.py` | A driver's log on the ledger's clock: a left-out version and a backdated edit show, a day stamped under a private key, and an edit the driver refuses | `results/08_eld.json` | [eld](../docs/modules/eld.md) |
| `09_detention.py` | The detention clock, deposits from both sides, a capped payment, and a cap locked in a two-of-three fund | `results/09_detention.json` | [detention](../docs/modules/detention.md) |
| `10_fuel.py` | A diesel price feed, a fuel surcharge and a fuel advance | `results/10_fuel.json` | [fuel](../docs/modules/fuel.md) |
| `11_livestock.py` | Three cattle hauls: head count, dead and downers, rest stops | `results/11_livestock.json` | [livestock](../docs/modules/livestock.md) |
| `12_roadside.py` | A QR code for one record, and the page that checks it | `results/12_roadside.json`, `results/12_roadside_qr.svg` | [roadside](../docs/modules/roadside.md) |
| `13_one_load.py` | One load from tender to payment, through five modules, then an audit from the ledger alone | `results/13_one_load.json` | [README](../README.md#one-load-from-tender-to-payment) |
| `14_payee_lock.py` | The payee-change lock: a stolen mailbox, one stolen key, a real change, two stolen keys, and the limit | `results/14_payee_lock.json` | [payee](../docs/modules/payee.md) |
| `15_rlusd.py` | The linehaul lock and a two-of-three holdback, paid in testnet RLUSD in place of the made-up dollar | `results/15_rlusd.json` | [paydelivery](../docs/modules/paydelivery.md#which-money-works-where) |
| `16_fmcsa.py` | FMCSA's public data next to a booking: matches, differs, not checked. Made-up rows, no ledger, nothing sent unless you add `--live` | none | [fmcsa](../docs/modules/fmcsa.md) |

`check_run.py` is not an example. It reads the saved runs and checks every
transaction in them against the ledger. It sends nothing.

Start with `00_core.py`, then `13_one_load.py`. The others go deep on one
module each, mostly on what must be refused.

Test networks are reset now and then. When that happens the transaction
links in `results/` stop working, and a new run makes new ones.
