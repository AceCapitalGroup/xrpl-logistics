# factoring: invoice factoring with a check for a double sale

`xrpl_logistics/factoring.py`, `examples/05_factoring.py`,
`tests/test_factoring.py`. Testnet only. Research, not legal advice.

## The trucking problem

A carrier delivers a load and waits weeks to be paid, so it sells the
invoice to a factor for cash today. An honest carrier waits, or gives up part
of the rate, because the factor cannot tell a good invoice from a bad one.
Some carriers sell the same invoice to two factors. Some sell an invoice for
a load that never moved. The factor calls the broker to check, but a forged
paper or a false contact can still get through, and then it is left with
nothing to collect. The payer has its
own version of the problem: it can pay the wrong party and still owe the
right one.

## How it works

An invoice is a packet. The payer co-signs its root, and one NFT points at
that root. In this design the payer agrees to pay whoever owns the NFT. A
notice from a factor on paper can change who must be paid.

| Step | Who | Transaction | Check before or after |
|---|---|---|---|
| 1. The pickup and the delivery are co-signed | shipper, carrier, receiver | two `Batch` co-signs (core) | |
| 2. The carrier builds the invoice: amount, load ref, payer, due date, the two record roots, and the words "pay whoever owns the NFT" | carrier | none | |
| 3. The payer approves it | carrier and payer | `Batch` co-sign, kind `invoice-approved` | `verify_before_approval` |
| 4. The carrier mints the invoice NFT. Its URI is `xrpl-logistics/v1/invoice/<root>` | carrier | `NFTokenMint` | `find_mints` |
| 5. Factors bid in test dollars | each factor | `NFTokenCreateOffer` | `verify_for_purchase` |
| 6. The carrier takes the best bid. NFT and dollars change hands together | carrier | `NFTokenAcceptOffer` | `best_bid` |
| 7. The factor locks the held-back part of the price for the carrier | factor | `EscrowCreate` | `verify_reserve` |
| 8. The factor and the payer co-sign a notice that names the NFT | factor and payer | `Batch` co-sign, kind `notice-of-assignment` | `verify_payee`, then `verify_notice` |
| 9. The factor may sell the invoice on, through a marketplace that keeps a fee | seller, buyer, marketplace | two `NFTokenCreateOffer`, one `NFTokenAcceptOffer` with both offers | `verify_for_purchase` |
| 10. The invoice falls due and the payer settles it | payer and owner | `Batch` of `Payment` and `NFTokenBurn` | `verify_payee`, `check_settlement`, then `verify_settlement` |
| 11. The reserve opens and the carrier collects it | carrier | `EscrowFinish` | |

Two things differ from the trade. In the trade the factor sends the notice
of assignment, and the payer does not sign it. The payer's signature in step
8 is extra. And most reserves protect the factor. The one in step 7 protects
the carrier: it opens on a date, paid or not.

Many factors buy all of a carrier's invoices under one standing agreement,
and do not bid for each one. That is the next section.

### One assignment for every invoice

A standing assignment says: every invoice this carrier bills is paid to this
factor, until the factor releases it. It is the notice of assignment and the
release letter of the trade, as one object a payer can look up.

| Step | Who | Transaction | Function |
|---|---|---|---|
| 1. Write the record | carrier and factor | none | `build_standing` |
| 2. Assign | carrier | `NFTokenMint` with an offer to the factor | `assign_standing` |
| 3. Accept. It is now in force | factor | `NFTokenAcceptOffer` | `accept_standing` |
| 4. Look it up before paying this carrier | any payer | none | `read_standing`, `verify_standing` |
| 5. Release | factor | `NFTokenBurn` | `release_standing` |

The assignment is an NFT the carrier mints with no flags. It cannot be sold
on, and the carrier cannot burn it or take it back. Only the factor can end
it, by burning it or handing it back. That is the point: a carrier cannot
quietly end an assignment and collect an invoice itself.

While one is in force:

- `verify_payee` and `pay_owner` send the money for an invoice the carrier
  still holds to the factor. The carrier is refused.
- `verify_for_purchase` refuses every buyer but that factor. Give it `buyer`.
- An invoice sold to another factor after the assignment began is paid to
  nobody until the two factors sort it out. One sold before it began stays
  with its buyer.
- `verify_payment` judges a past payment by the assignment in force in that
  payment's ledger.
- A second standing assignment changes nothing. The first one counts.

`read_standing` raises `LookupError` if the server cannot show the carrier's
whole history. "No assignment" is an answer a payer acts on, so it is never
guessed.

The pay-and-burn Batch of step 10 still pays the owner of the invoice's NFT.
Under a standing assignment, pay with `pay_owner`, or have the carrier hand
the invoice's NFT to the factor first.

Step 10 can also be a plain `Payment` (`pay_owner`, `verify_payment`). Either
way the payment's `InvoiceID` is the invoice root.

### Has this invoice been minted before?

`find_mints(client, carrier, root)` lists every NFT the carrier ever minted
for that root, burned ones included.

- **The ledger does not stop a second mint.** It only makes it visible. In
  the example the carrier mints two, and the factor's check refuses the
  second.
- **The first mint counts.** The second is refused and the first stays good.
  If any second mint spoiled the first, a carrier could ruin an invoice it
  had already sold.
- **Only a plain NFT counts.** It must be transferable and signed for by the
  carrier itself. One the carrier could burn, rewrite, or take a cut from is
  refused, and it does not get in the way of a good one.
- **Missing history is not a clear answer.** The ledger keeps a count of all
  NFTs an account has issued. If the server shows fewer mints than that
  count, the function raises an error.

### Who owns it?

The checks walk the chain of title from the mint: each sale names the next
owner. Then they ask the ledger whether the last owner really holds the NFT.
If the two answers differ, the check refuses.

The walk is needed because the test server this project uses has no "who
owns this NFT" call. That call exists only on another kind of server (Clio).
The walk has a benefit of its own: it tells who owned the NFT at any past
moment, even between two transactions in one ledger. `verify_payment` and
`verify_notice` use that.

### Pay and burn in one Batch: it works

This was the open question, and testnet says yes. The payer's `Payment` and
the owner's `NFTokenBurn` go in one all-or-nothing `Batch`, signed by both.

| | Plain `Payment` | `Batch`: pay and burn |
|---|---|---|
| Fee | 10 drops | 50 drops |
| Signatures | payer | payer and owner |
| NFT sold between the look-up and the payment | the former owner gets the money | the Batch does nothing |
| Afterwards | the NFT is still there. Someone who skips the checks could buy a paid invoice. | the NFT is gone |

**The owner's approval runs out.** `build_settlement(..., window=20)` puts an
end, about a minute away, on the Batch and on both transactions in it. The
approval covers the inner ends, so the payer cannot keep it for later. Before
signing, each side runs `check_settlement(..., client=client)`. It refuses an
inner transaction with no end, one whose end has passed, and one whose end is
more than `max_window` ledgers away (`MAX_WINDOW`, 40). Leave `client` out and
only a missing end is refused: `details["expiry_checked"]` is then `False`.
`submit_settlement` always checks all of it. If you build with a `window` above
40, pass a larger `max_window` to both.

Tried on testnet, with the approval used after its window and the Batch's own
end moved: with inner ends
[nothing was applied](https://testnet.xrpl.org/transactions/B30B20C95F991BBF10E6ADFCC143C287A7E4B98C59F502CC167B3A74057218F9). Without them
[the payment and the burn went through](https://testnet.xrpl.org/transactions/7CE7AD5E37857ACFE6360AB061EE49E9DD3FABE243E5D8612FABB0B61EE14904).

`check_settlement` and `verify_settlement` also refuse a memo or any other extra
field on the Batch itself. The owner's approval does not cover those.

The example also builds the Batch with a former owner. The ledger took the
50 drop fee and applied neither half. It still reported `tesSUCCESS`, which
is the hollow Batch described in [CORE.md](../CORE.md#notes-for-builders).
`submit_settlement` notices and raises `BatchNotApplied`.

### What is refused

All of these are in the example, against the live ledger, unless marked
offline.

| Attempt | What stops it |
|---|---|
| An invoice whose delivery only the carrier signed | `verify_before_approval` |
| The pickup offered as proof of delivery | `verify_before_approval` |
| A pickup, delivery, approval or notice that someone else co-signed as well | the check that reads it (offline) |
| A second NFT for the same invoice | `verify_for_purchase` |
| The same invoice with new salts, so with a new root | `verify_for_purchase`: the payer approved another invoice for this job |
| The same load billed again, or a paid invoice approved again, on a pickup and a delivery co-signed a second time | `verify_before_approval`, `verify_for_purchase`, `verify_payee` (offline) |
| The carrier offers the sold NFT again | the ledger, `tecNO_ENTRY` |
| The carrier takes the losing bid as well | the ledger, `tecNO_PERMISSION` |
| The carrier asks to be paid after the sale | `verify_payee` |
| A former factor asks to be paid, with a genuine notice | `verify_payee` |
| A former factor in a pay-and-burn Batch | the ledger: nothing is applied |
| The owner asks to be paid twice | `verify_payee` |
| A paid invoice offered for sale | `verify_for_purchase` |
| The burned NFT of a closed invoice | `verify_invoice_nft` |
| A closed invoice minted again | `mint_invoice`. A mint made by hand: `verify_invoice_nft` (offline) |
| The reserve opened early | the ledger, `tecNO_PERMISSION` |
| A partial payment that claims the full amount | `verify_payment` (offline) |
| A payment for an invoice in another currency, or one that names another payer | `verify_payment`, `check_settlement` (offline) |
| A reserve that needs a code only the factor has | `verify_reserve` (offline) |
| A server that hides a mint or a sale | every check that looks at the NFT (offline) |

### Records made by the `bol` module

By default a deal expects the carrier's own account at both docks, under
the kinds `pickup` and `delivery`. The `bol` module has the driver's account
sign, under `bol-pickup` and `bol-delivery`. A deal can say so:

```python
deal = factoring.Deal(shipper, carrier, receiver, payer, ref, issuer,
                      driver=driver, pickup_kind=bol.PICKUP, delivery_kind=bol.DELIVERY)
```

A co-signed delivery can still be short or damaged, and the payer may have
approved the invoice anyway. So give both checks the delivery record's
exceptions:

```python
shown = delivery.disclose(["exceptions"])
factoring.verify_for_purchase(client, invoice, deal, nft_id, seller, pickup_tx,
                              delivery_tx, approval_tx, delivery_shown=shown)
```

A delivery that was not clean is then refused, with what was noted: pieces
short, over, damaged or refused, a seal that did not match. Pass
`accept_exceptions=True` to go on anyway, and read `details["exceptions"]`.
Without `delivery_shown` the exceptions are not looked at.

The invoice then names the bill's root and the delivery record's root. The
check takes the driver's signature in the carrier's place. It does not check
that this driver signs for this carrier. That comes from the carrier's
roster (`driverkey`), or from the payer's own knowledge.

## What the ledger proves and what it does not

It proves:

- the payer's account approved this exact invoice, and when,
- the shipper, carrier and receiver accounts co-signed the pickup and the
  delivery it names,
- which NFT for this invoice came first, and who owned it at any moment,
- that the NFT and the price changed hands in one transaction,
- that the payer's account paid the full amount to the owner of that moment.

It does not prove:

- **that the load was real.** If the shipper, the receiver or the payer is
  in on it, the records are false and every check passes.
- **that the payer will pay.** The ledger cannot make it, and cannot even
  see that it did not. This module has no answer to a payer who will not
  pay.
- **that the sale is a legal "true sale"**, that a payer is bound to "pay
  whoever owns the NFT", or that a co-signed notice counts as legal notice.
  Each of those is a question for a lawyer, and the answer can differ by
  state.
- **that the invoice was not also sold on paper.** A carrier can sign the
  same invoice over to a factor that never looks at the ledger, or have
  pledged all its invoices to a lender years ago.

### Where a plain database would do as well

| Step | Does the ledger add anything? |
|---|---|
| Spotting a second mint | Only that no one runs the list. A shared database that every factor trusts and uses does the same job. |
| The payer checking it has not approved this job twice | No, for the payer. Its own records say so. Yes, for a factor, who cannot see those records. |
| Title and money in one move | Yes. No one has to hold either of them. |
| Paying the owner and closing the invoice together | Yes, for the same reason. |
| The reserve | A little. The factor cannot change its mind. It also ties up the factor's cash. |

## Measured cost

From `results/05_factoring.json`. Testnet base fee 10 drops, 1,000,000 drops
to one XRP.

| Per load | Transactions | Fee in drops |
|---|---|---|
| Pickup and delivery co-signs (the core's own) | 2 | 100 |
| Approval | 1 | 50 |
| Mint | 1 | 10 |
| Winning bid and its acceptance | 2 | 20 |
| Pay and burn in one Batch | 1 | 50 |
| **The shortest path, as for the second load** | **7** | **230** |
| Notice of assignment | 1 | 50 |
| Reserve, locked and released | 2 | 20 |
| Resale through a marketplace | 3 | 30 |
| **With all of it** | **13** | **330** |

Each extra bid is one more transaction and 10 drops. The whole example,
setup and refusals included, is 45 transactions and 930 drops.

A standing assignment costs three transactions and 30 drops over its whole
life: assign, accept, release. Looking it up costs nothing.

Reserves are XRP an account must keep while it owns something on the ledger.
They come back when the thing is gone. Read from the owner counts in the run,
at 0.2 XRP each:

| What | Who | Locked until |
|---|---|---|
| A page of NFTs, 0.2 XRP. One page holds up to 32, so the next mint often adds nothing. | whoever owns the NFTs | the last NFT on the page is sold or burned |
| An open bid or ask, 0.2 XRP | whoever made it | it is taken or cancelled |
| A reserve escrow, 0.2 XRP | the factor | it is released |
| A trust line to the dollar, 0.2 XRP, once | each holder | it is closed |

A losing bid does not go away by itself. After it expires anyone can cancel
it, but someone has to.

## Limits and open questions

- **A pass does not override a notice on paper.** If any factor has sent you
  a notice of assignment for this carrier, stop and sort that out before you
  pay. Paying the NFT's owner may not clear the debt. A missing notice on the
  ledger does not mean there is no assignment.
- **It does not replace a UCC-1 filing.** Whether owning this NFT gives any
  priority over a filed interest, or over one filed earlier, is a question
  for a lawyer. So is whether the NFT is a "controllable account" under the
  2022 changes to the UCC.
- **A standing assignment covers every invoice or none.** It cannot be
  limited to some payers or to some loads, and it has no reserve, rate or
  buy-back terms. Those stay in the factoring agreement on paper.
- **Short-pays, set-offs and chargebacks are not built.** An invoice is paid
  in full or not at all here. A payer that pays less fails `verify_payment`,
  and the balance cannot be claimed. A second invoice for the same job, such
  as detention billed apart, is refused.
- **The carrier can be cut out only on this ledger.** A payer that wires the
  carrier anyway is not seen, and the invoice still looks open.
- **Prices are public.** Bids, sale prices, the reserve and the payment are
  all plain to see, next to the accounts. The invoice stays hidden until it
  is paid, and then its amount shows too. A carrier's customers and rates
  can be pieced together from that. This may be the biggest obstacle to real
  use.
- **The payer still has to read the invoice.** `Deal` holds no amount and no
  due date, so no check here can say they are wrong. Both are in
  `details["fields"]`. Compare them with the rate that was agreed.
- **A bid is not money set aside.** A factor can bid and then spend the
  dollars. The sale then fails and nobody loses anything but time.
- **A bid outlives the check behind it.** While a bid is open the payer can
  pay the seller, and the seller can then take the bid. The factor has bought
  a paid invoice. Keep bids short. After the sale run `verify_for_purchase`
  again, with yourself as the seller. That finds it out. It does not undo it.
  An invoice closed by the Batch cannot be sold this way, because the NFT is
  gone.
- **`best_bid` wants the whole list.** If an NFT has more bids than the server
  lists in one answer, it raises an error. `accept_bid` still works.
- **The sale and the reserve are two transactions.** A factor could buy the
  invoice and never lock the reserve. Putting both in one Batch looks
  possible. It was not tried.
- **The reserve opens by the clock, not by the payment.** If the payer has
  not paid by then, the carrier gets the reserve anyway. Pick a time well
  after the due date. This is not recourse. A carrier that has not collected
  by `cancel_after` can lose it: from then on the factor can take it back.
- **The reserve needs a dollar that can be locked.** The issuer has to allow
  it. If it does not, `EscrowCreate` fails with `tecNO_PERMISSION`, as
  `examples/01_tokens.py` shows.
- **The plain payment has a gap of a few seconds** between the look-up and
  the payment. Use the Batch when the owner can sign. If the money does go to
  a former owner, `verify_payee` and `pay_owner` refuse the new one too,
  because a payment was sent. The parties have to sort that out themselves.
- **The Batch needs the owner within about a minute.** An owner who does not
  answer cannot be paid that way. `pay_owner` still works.
- **The owner's approval does not cover the Batch's fee**, and
  `check_settlement` does not look at it. An owner could raise it, and the
  payer would burn the XRP. The payer should compare the Batch that comes back
  with the one it sent out, as in [CORE.md](../CORE.md#on-the-ledger-one-batch).
- **"Paid" means paid through this ledger, by the payer's own account, with
  the invoice root on the payment.** A bank wire or a payment from another
  account is not seen, and the invoice still looks open.
- **The buyer must know the accounts.** `Deal` names the shipper, receiver,
  carrier, payer and dollar issuer. Take them from someone other than the
  seller. Tying an account to a company is another module's job.
- **Long histories are slow.** `find_mints` reads the carrier's whole
  history, about 200 transactions a request. The checks for approvals and
  payments read the payer's. A large company would need an index kept up to
  date. For mints, the ledger's own count can check it.
- **The payer's history has no such count.** The server must hold everything
  since the pickup, or the approval, that it is shown. What came before is read
  as far back as the server goes, and nothing says how much is missing.
- **A public server can be a ledger behind**, so an answer can be a few
  seconds old.
- **One key per account**, as in the core. A mint sent by a delegate or an
  authorized minter is refused, even an honest one.
- **Corrected invoices.** One job gets one approved invoice. A correction
  needs a new ref, and pickup and delivery records co-signed under it.
- **Not run on devnet.** The example takes `devnet` as an argument, but it
  has only been run on testnet.

## Functions

Every public function not named above. A name ending in `=` has a default.

| Function | What it does |
|---|---|
| `build_invoice(deal, number, value, due, pickup_root, delivery_root)` | The invoice as a Packet. |
| `invoice_uri(root)` | The URI an invoice's NFT carries, in hex as the ledger stores it. |
| `make_ask(client, seller, nft_id, price, destination, expires)` | Offer an invoice for sale through one marketplace account, or to one buyer. |
| `match_offers(client, marketplace, ask_id, bid_id, fee)` | Match an ask and a bid. |
| `build_notice(invoice, deal, nft_id, factor)` | The record a factor and the payer co-sign: this invoice, this NFT, this factor. |
| `hold_reserve(client, factor, invoice, deal, value, opens, cancel_after)` | Lock the held-back part of the price for the carrier. |
| `standing_uri(root)` | The URI a standing assignment's NFT carries, in hex as the ledger stores it. |

## How to run

```
python examples/05_factoring.py              # testnet, about seven minutes
python -m unittest tests.test_factoring      # offline, under a second
```

The example makes eight wallets, a test dollar and two made-up loads. It
prints every check as `verified` or `refused`, then a table of the
transactions, and saves `results/05_factoring.json`.

The factor's side, in short:

```python
from xrpl_logistics import factoring as f
from xrpl_logistics.record import Packet

deal = f.Deal(shipper=..., carrier=..., receiver=..., payer=..., ref=..., issuer=...)
invoice = Packet.from_private_dict(copy_from_the_carrier)      # the whole packet, not a few fields
check = f.verify_for_purchase(client, invoice, deal, nft_id, seller,
                              pickup_tx, delivery_tx, approval_tx)
if check:
    f.make_bid(client, factor, nft_id, seller, price, destination=seller, expires=soon)
```

Always give a bid a destination and an end, as `make_bid` does. A losing bid
without a destination was taken by the NFT's next owner when this was tried
by hand on testnet:
[`5C27952EB4FAFF1B...`](https://testnet.xrpl.org/transactions/5C27952EB4FAFF1B3C359EDA81EE131225A6B410C3458A14FBBDD66F72541DDF).
