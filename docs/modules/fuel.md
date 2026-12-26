# fuel

A diesel price feed, a fuel surcharge worked out from it, and a fuel advance
that can only be spent where the issuer allows. Testnet only. The prices are
synthetic and the token is worth nothing.

## The trucking problem

Diesel can move by a dollar in a few months, and a rate is agreed before the
fuel is bought. Many contracts add a fuel surcharge, but the two sides can
work it out from different weeks or different tables, and the carrier, who is
paid later, has to argue for the difference. A fuel advance has the opposite
trouble: the broker sends money early and cannot see what it was spent on. A
lost or copied fuel card costs whoever is behind it. A driver can also be
charged at settlement for more advance than was used.

## How it works

**The price feed**

1. A publisher account posts a price with `OracleSet`, once a week. The week it
   is for goes in the `URI`.
2. Anyone reads it with `verify_price`, naming the publisher, the feed number
   and the series. It refuses a price that is too old. Both dates count: when
   it was posted, and when its week began.
3. Each post replaces the last one. The old price is still in the older ledgers.

**The surcharge**

1. The rate confirmation is a `Packet`. One field is the schedule: the feed, a
   base price, a step, cents a mile for each step, and how old a price may be.
   Another field is the miles.
2. Broker and carrier each run `check_rate_confirmation`, then co-sign the root
   (`Batch` of two `AccountSet` stamps, kind `tender`).
3. Dock and driver co-sign the same root at pickup (`Batch`, kind `pickup`).
4. Later, `verify_surcharge` recomputes the billed amount. It takes the price
   the feed held in the ledger of the pickup co-sign, whatever it says today.

The example, with made-up numbers:

| | |
|---|---|
| Base 3.000, step 0.060, 1 cent a mile for each step | |
| Price in the feed at pickup | 4.230 |
| Full steps above the base | 1.230 / 0.060 = 20.5, so 20 |
| Surcharge for 620 miles | 20 cents x 620 = **124.00** |
| Price posted after pickup | 4.410 |
| A bill made from that later price | 142.60, refused |

A second pickup record is refused too. In the example dock and driver sign again
in the dearer week. The verifier reads everything both accounts ever sent, finds
the first record, and refuses the second. The first one counts whatever its ref
says, because the root already names the load.

**The fuel advance**

1. The broker makes a token for this one load: `MPTokenIssuanceCreate`, with a
   memo that ties it to the load record. Four powers are on: approval required,
   lock, clawback, and transfer between holders.
2. Driver and truck stop opt in, and the broker approves each
   (`MPTokenAuthorize`, four in all). Both can run `verify_advance`.
3. The broker pays the advance to the driver (`Payment`).
4. The driver pays the truck stop (`Payment`). A memo holds the root of the fuel
   invoice. The truck stop runs `verify_fuel_payment`.
5. If the card is reported lost, the broker locks the driver's balance
   (`MPTokenIssuanceSet`).
6. At settlement the broker takes back what was not spent (`Clawback`), and the
   truck stop sends its tokens back to the broker (`Payment`). Real dollars would
   move outside the ledger.
7. The carrier runs `verify_settlement` on the fuel deduction. It also refuses a
   token that was not made as agreed, such as one with a fee. The empty token is then
   destroyed (`MPTokenIssuanceDestroy`).

### Results, as the ledger gave them

| Tried on testnet | Result code |
|---|---|
| A price backdated by an hour | `tecINVALID_UPDATE_TIME` |
| Driver pays the truck stop | `tesSUCCESS` |
| Driver pays an account that never opted in | `tecNO_AUTH` |
| Driver pays an account that opted in but was not approved | `tecNO_AUTH` |
| Broker pays a driver who opted in but was not approved (by hand) | [`tecNO_AUTH`](https://testnet.xrpl.org/transactions/39F7201184BA19A3C36B210B413DD589D0306EF864C18E3E33A2326EDF640AEA) |
| Locked driver pays the truck stop | `tecLOCKED` |
| Truck stop pays a locked driver (by hand) | [`tecLOCKED`](https://testnet.xrpl.org/transactions/B619EEA23E5EEAF7F66B42A136D65B282C4E0C742E62AC442B2FFE80B03F7E90) |
| **Locked driver sends tokens back to the broker** | **`tesSUCCESS`** |
| Clawback of 600.00 from a locked driver who holds 177.50 | `tesSUCCESS`, and 177.50 is taken |
| Clawback from a driver who holds nothing (by hand) | [`tecINSUFFICIENT_FUNDS`](https://testnet.xrpl.org/transactions/60543C0E1EAD132026E3F251ACDF8644BD6888DE69A30CDCF05B8CD55509E687) |
| Truck stop redeems to the broker | `tesSUCCESS` |
| Destroying the token while some is still held (by hand) | [`tecHAS_OBLIGATIONS`](https://testnet.xrpl.org/transactions/866531765F03B22ADFB2E27FAA209E2EE5965D47D66407C9ADEB83BC9F3019D1) |
| **Driver pays a second account the broker approved** (by hand) | [**`tesSUCCESS`**](https://testnet.xrpl.org/transactions/62C42822B2299076077A97AAA0341B53924ED1B4D45EBFEF2076D9A5585CDE76) |
| **Truck stop pays the driver back** (by hand) | [**`tesSUCCESS`**](https://testnet.xrpl.org/transactions/D52A75C8EE82ED2D9BD6351C2BAAFA893687525290C1DAC67D305DB077907D3B) |
| **Broker claws back from the truck stop** (by hand) | [**`tesSUCCESS`**](https://testnet.xrpl.org/transactions/0838F13A769A91E046BC6D0AE7BFD51078E73DEC5F0B88A4E678D8FFDA7A4CF6) |

"By hand" means outside the saved example run.

### Traps the code handles

- **The price comes back in hex.** 4.230 is stored as 4230 with a scale of 3, and
  the ledger shows `"1086"`. Read as an ordinary number that is 1.086, which
  looks like a price.
- **An update without a `URI` keeps the old one.** The new price would sit beside
  last week's date. `post_price` always writes the week, and `verify_price`
  refuses an old one.
- **A clawback can ask for more than there is.** The transaction shows what was
  asked, not what was taken. `verify_settlement` compares the driver's balance
  before and after instead.
- **A balance of zero is left out** of the entry and of the metadata.
- **An update can drop a series.** If a post names other series only, this one
  stays in the feed with no price. The reader refuses it.

## What the ledger proves and what it does not

It proves:

- which account posted a price, what it said and when, and which price was in
  force in the ledger of the pickup;
- that broker and carrier signed one schedule, and when dock and driver signed;
- how much of an advance went to the driver, to the truck stop and back.

It does not prove:

- **that the price is right.** The publisher types it in. The US Energy
  Information Administration (EIA) signs nothing on the ledger;
- that the truck was loaded when the pickup was signed, or drove the miles;
- **that any diesel was pumped.** The token shows a payment to a truck stop. It
  does not see gallons, the product or who stood at the pump;
- that the broker will pay dollars for the tokens it gets back.

**Where the ledger adds little.** EIA publishes its weekly price on its own
site, with the history, for free. For example, the US average for the week of
December 21, 2026 was $4.786, released on December 22
([EIA](https://www.eia.gov/petroleum/gasdiesel/), read 2026-12-24). That is a better
source than any feed copied from it. If both sides trust each other, that page, a
signed contract and a spreadsheet do the same job. What this module adds is one
clock for the price and the pickup, and a sum that a third party, such as a
leased driver or an auditor, can redo alone. The fuel token adds less. Fuel cards
can already limit where and what a driver buys, and the token cannot see the pump.

## Measured cost

From `results/10_fuel.json`, testnet, 2026-12-25 (UTC). Base fee 10 drops. 1,000,000
drops are 1 XRP.

| What | Transactions | Fees in drops | Paid by |
|---|---|---|---|
| A week's price, for every load that uses the feed | 1 | 10 | publisher |
| Rate confirmation and pickup co-signs | 2 | 100 | broker 50, dock 50 |
| Checking a price or a surcharge | 0 | 0 | |
| Fuel advance: make the token, approve two holders, pay out, buy once, claw back, redeem | 9 | 90 | broker 50, driver 20, truck stop 20 |
| Close it: destroy the token, clear two entries | 3 | 30 | each its own |
| Lock a lost card | 1 | 10 | broker |

So a load with a surcharge and an advance takes 14 transactions and 220 drops,
two of which, the co-signs, it may need anyway. A second purchase at the same truck
stop is one more payment. A second truck stop needs an advance of its own, because
each has one truck stop and `verify_settlement` refuses a payment to any other. A
refused attempt costs its fee as well.

| Reserve | Amount | Held until |
|---|---|---|
| The price feed, on the publisher | 0.2 XRP | the feed is deleted |
| The token, on the broker | 0.2 XRP | it is destroyed |
| A token entry, on the driver and on the truck stop | 0.2 XRP each | each clears its own |

A truck stop that serves many loads this way has an entry for each open one.

## Limits and open questions

- **Everyone must trust the publisher.** The check names one, and both sides sign
  its address. The publisher can post a wrong price, or stop. Several publishers
  and a median would help. Not built.
- **The pickup time is when dock and driver sign.** If they agree to sign late, in
  a dearer week, the broker pays more. The ledger cannot see that.
- **Only an on-ledger pickup counts.** The pickup must be a `Batch` over the root
  of the rate confirmation. A pickup signed offline, or over a bill of lading, is
  not accepted here. Nor is an earlier one of that kind noticed, unless dock or
  driver stamped it over this root.
- **Dock and driver are whoever the caller names.** The rate confirmation in the
  example does not hold their addresses. Both sides must agree on them first, or the
  two can run the same check and get different answers.
- **Dock or driver can block a bill.** If either stamps this root as a pickup on its
  own, before the real one, every bill for the load is refused. People must then
  sort it out.
- **The check needs whole histories.** It reads everything dock and driver ever
  sent. That is slow for a busy dock, and refused for an account that ever used
  Tickets. It also needs a server that still has the pickup's ledger. The public
  testnet server had state 500,000 ledgers back on 2026-12-24. Others keep less.
- **An amended rate confirmation is a new record.** This check knows only the one
  it is given. The pickup should be signed over the latest.
- **A posting in the pickup's own ledger counts** as the price at pickup.
- **No surcharge below the base.** Some contracts give money back when diesel is
  cheap. Not built.
- **Approval is a list, not a purpose.** Any approved holder can pay any other. So
  the token is made for one load, with two holders. The broker can still approve
  another account at any time. `verify_settlement` refuses an advance where the
  driver paid anyone else, but only afterwards.
- **A truck stop can hand cash back** to the driver and redeem the full amount.
  Nothing on the ledger shows it.
- **The truck stop carries the broker's risk.** Until it redeems, the broker can
  lock its tokens or claw them back. It should redeem at once, or be paid another
  way.
- **A lock does not stop a return to the issuer.** Whoever holds a lost phone can
  still send tokens to the broker. Never pay cash to a locked driver for them.
- **The cap is on what is out, not on the total ever paid.** After a redemption the
  broker can pay out again. `verify_settlement` refuses that.
- **Amounts are public.** Anyone can see what the advance was and what fuel cost.
- **No law has been checked.** A token that can be cashed for dollars, at one or
  more truck stops, may need a license. That is a question for a lawyer.

### Why there is no automatic diesel price cap

An owner-operator might want a cap: if diesel goes above $5.00, the seller of the
cap pays the difference, with nobody to ask. Plain escrows cannot do that.

- **Nothing on the ledger can act on a price.** An escrow opens at a time, on a
  secret code, or both. It cannot read a price feed. The feed is only an entry
  that people can look at.
- **Somebody must always send a transaction.** The ledger starts nothing by itself.
- **An escrow pays all or nothing,** a fixed amount to a fixed account. A cap owes a
  different amount at each price.

What would be needed:

1. **Someone who says what the price was.** The nearest design today is a ladder: one
   small escrow for each price step, each on its own code. After the price is out, a
   publisher releases the codes for the steps that were reached. That works without
   new ledger features, but it is not automatic. The publisher can lie, go silent or
   leak a code. Holding codes that release other people's money may also have legal
   weight.
2. **Or escrows that run code.** The Smart Escrow draft
   ([XLS-100](https://opensource.ripple.com/docs/xls-100-smart-escrows/references/escrowfinish))
   lets a small program decide whether an escrow may open, and the program can read
   the ledger. The testnet server did not list it among its features on 2026-12-24. It still answers yes or no, so
   the ladder stays, somebody still has to send the transaction, and the publisher
   still has to be trusted.
3. **The full payout, locked up in advance.** At 300 gallons a week for 13 weeks, each
   dollar of cover ties up 3,900 dollars for one truck. A buyer pays for that.
4. **A lawyer.** In the US a cap paid in cash may count as a swap
   ([7 U.S.C. 1a(47)](https://www.law.cornell.edu/uscode/text/7/1a)), and there are
   rules about who may buy or sell one. A surcharge that is part of the freight bill is a
   different thing, but that has not been checked either.

So this module stops at the surcharge.

## How to run

```
python examples/10_fuel.py            # testnet, about four minutes
python -m unittest discover -s tests  # offline
```

A short version, with the names from [CORE.md](../CORE.md):

```python
from xrpl_logistics import fuel, handoff
from xrpl_logistics.record import Packet

feed = fuel.Feed(publisher.address, document=1, series="DIESEL-US")
fuel.post_price(client, publisher, feed, "4.230", "2026-12-21")     # the Monday of that week
fuel.verify_price(client, feed, max_age=14 * fuel.DAY).details["price"]     # Decimal('4.230')

terms = fuel.Schedule(feed, base="3.000", step="0.060", cents_per_step="1", max_age_days=14)
packet = Packet({"load": "LOAD-TEST-0010", "miles": 620, "fuel_schedule": terms.to_field()})
shown = packet.disclose(["fuel_schedule", "miles"])
fuel.check_rate_confirmation(packet.root(), shown, feed)            # before signing

agreed = handoff.cosign_batch(client, [broker, carrier], packet.root(), fuel.RATE_KIND, ref)
pickup = handoff.cosign_batch(client, [dock, driver], packet.root(), fuel.PICKUP_KIND, ref)

load = fuel.Load(packet.root(), ref, broker.address, carrier.address, dock.address, driver.address)
fuel.verify_surcharge(client, load, shown, feed, agreed["hash"], pickup["hash"], "124.00")
```

| Function | What it does |
|---|---|
| `Feed(publisher, document, series)` | One price series, by who posts it. |
| `post_price(client, publisher, feed, price, week)` | Posts a week's price. |
| `read_price(client, feed, ledger_index)` | The price one ledger held. Judges nothing. |
| `verify_price(client, feed, max_age, ledger_index=None)` | The same, refused if older than `max_age` seconds. |
| `Schedule(feed, base, step, cents_per_step, max_age_days)` | The surcharge terms. `to_field()` and `from_field()` write and read the packet field. |
| `cents_per_mile(schedule, price)`, `surcharge(schedule, price, miles)` | The arithmetic, in `Decimal`. |
| `check_rate_confirmation(root, disclosure, feed)` | A look at the terms before signing. No network needed. |
| `Load(root, ref, broker, carrier, dock, driver)` | The load, and who should have signed what. |
| `verify_surcharge(client, load, disclosure, feed, agreed_tx, pickup_tx, billed)` | Recomputes a billed surcharge. |
| `Advance(issuer, driver, station, value, root, ref)` | One fuel advance as agreed. |
| `issue_advance(client, issuer, advance)`, `issuance_id(tx_json)` | Makes the token, and gives its ID. |
| `opt_in(client, holder, token)`, `approve_holder(client, issuer, token, holder)` | The two halves of an approval. |
| `fuel_payment(sender, destination, token, value, memos=None)` | A payment of the token, for `net.send()`. |
| `lock_holder(client, issuer, token, holder)` | Stops a holder from spending. |
| `claw_back(client, issuer, token, holder, value)` | Takes tokens back, or what there is. |
| `held(client, account, token, ledger_index="validated")`, `outstanding(client, token, ledger_index="validated")` | Balances, in dollars. |
| `verify_advance(client, create_tx, advance, ledger_index=None)` | Right issuer, load, cap and powers. Both holders approved, neither locked. |
| `verify_fuel_payment(client, tx_hash, advance, token, value, invoice_root)` | The driver paid this fuel invoice in full, in a token this issuer made. |
| `verify_settlement(client, create_tx, advance, deducted, ledger_index=None)` | The token was made as agreed, the fuel deduction is what the driver spent, and nothing is left. |
| `units(value)` | Dollars such as "412.50" as whole cents, the token's smallest unit. |
