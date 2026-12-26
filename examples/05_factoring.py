"""
Invoice factoring, start to finish, on an XRPL test network.

A made-up carrier delivers two loads, bills the payer and sells the invoices.

  1. A test dollar for everyone.
  2. The first load. The carrier bills before it delivers, and is refused.
     Then it delivers, bills, and the payer co-signs the invoice.
  3. One NFT for the invoice. A second one is minted, and found out.
  4. Two factors bid. The better bid wins. The carrier tries to sell twice.
  5. The factor locks a reserve for the carrier.
  6. The factor and the payer co-sign a notice of assignment.
  7. The factor sells the invoice on, through a marketplace that keeps a fee.
  8. The invoice falls due. Two former owners ask to be paid and are refused.
     The payer pays the owner of the NFT.
  9. The second load: the payer pays and the owner burns the NFT, in one
     all-or-nothing Batch.
 10. The reserve opens and the carrier collects it.

Every name, number and dollar in here is fake.

Usage:  python examples/05_factoring.py            (testnet)
        python examples/05_factoring.py devnet
"""
import os
import secrets
import sys
from dataclasses import dataclass, replace
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.models.transactions import (  # noqa: E402
    EscrowFinish, NFTokenAcceptOffer, NFTokenCreateOffer, NFTokenMint,
)
from xrpl.models.transactions.nftoken_create_offer import NFTokenCreateOfferFlag  # noqa: E402
from xrpl.models.transactions.nftoken_mint import NFTokenMintFlag  # noqa: E402
from xrpl.utils import get_nftoken_id  # noqa: E402

from xrpl_logistics import factoring as f  # noqa: E402
from xrpl_logistics.handoff import cosign_batch  # noqa: E402
from xrpl_logistics.net import (  # noqa: E402
    BatchNotApplied, Run, connect, expect_refusal, ledger_time, make_wallets, send,
    receipt, sign_batch_v1_1, wait_until,
)
from xrpl_logistics.record import Packet, Verdict  # noqa: E402
from xrpl_logistics.stamp import stamp  # noqa: E402
from xrpl_logistics.tokens import (  # noqa: E402
    amount, balance, finish_token_escrow, issue_test_token, pay_token, trust,
)

ROLES = ("issuer", "shipper", "carrier", "receiver", "payer", "factor_a", "factor_b", "marketplace")


@dataclass(frozen=True)
class Job:
    """What the carrier hands a factor: the deal, the whole invoice, and where the proofs are."""
    deal: f.Deal
    invoice: Packet
    pickup: str
    delivery: str
    approval: str = ""
    nft_id: str = ""


def moved(client, deal, result, **expected):
    """Compare what a transaction did to some balances with what it should have done."""
    ledger = result["ledger_index"]
    got = {role: balance(client, address, deal.issuer, "USD", ledger)
           - balance(client, address, deal.issuer, "USD", ledger - 1)
           for role, (address, _) in expected.items()}
    return Verdict(all(got[role] == change for role, (_, change) in expected.items()),
                   ", ".join(f"{role} {change.normalize():+f}" for role, change in got.items()))


def usd(deal, value):
    return amount(deal.issuer, "USD", value)


def offered(client, job, seller, nft_id=None):
    """A factor's whole check of an invoice that `seller` offers it."""
    return f.verify_for_purchase(client, job.invoice, job.deal, nft_id or job.nft_id, seller,
                                 job.pickup, job.delivery, job.approval)


def settle(client, result):
    """Wait until every public server should have the ledger that holds this result."""
    facts = result if "close_time" in result else receipt(result)
    wait_until(client, facts["close_time"] + 10)


def new_deal(w):
    """The parties to one load, under a fresh public label."""
    return f.Deal(shipper=w["shipper"].address, carrier=w["carrier"].address,
                  receiver=w["receiver"].address, payer=w["payer"].address,
                  issuer=w["issuer"].address, ref="job-" + secrets.token_hex(6))


def pick_up(client, run, w, deal, load):
    """Shipper and carrier co-sign the pickup record."""
    record = Packet({"load": load, "carrier": "Example Carrier LLC", "usdot": "0000000",
                     "pallets": 22, "seal": "TEST-SEAL-1"})
    done = run.step(f"{load[-1]}: pickup co-sign", cosign_batch(
        client, [w["shipper"], w["carrier"]], record.root(), f.KIND_PICKUP, deal.ref))
    return record, done["hash"]


def deliver(client, run, w, deal, load):
    """Carrier and receiver co-sign the delivery record."""
    record = Packet({"load": load, "pallets": 22, "damage": "none", "seal_intact": True})
    done = run.step(f"{load[-1]}: delivery co-sign", cosign_batch(
        client, [w["receiver"], w["carrier"]], record.root(), f.KIND_DELIVERY, deal.ref))
    return record, done["hash"]


def approve(client, run, w, job, label):
    """The payer checks the invoice, then co-signs it."""
    run.check(f"load {label}: the payer's check before it approves", f.verify_before_approval(
        client, job.invoice, job.deal, job.pickup, job.delivery))
    done = run.step(f"{label}: payer approves the invoice", cosign_batch(
        client, [w["carrier"], w["payer"]], job.invoice.root(), f.KIND_APPROVED, job.deal.ref))
    return replace(job, approval=done["hash"])


def setup_dollar(client, run, w):
    print("\n1. A test dollar")
    issuer = w["issuer"]
    for name, result in zip(("issuer sets Default Ripple", "issuer allows locking"),
                            issue_test_token(client, issuer)):
        run.step(name, result)
    for role in ("carrier", "payer", "factor_a", "factor_b", "marketplace"):
        run.step(f"{role} opens a trust line", trust(client, w[role], issuer.address, "USD"))
    for role in ("payer", "factor_a", "factor_b"):
        run.step(f"issuer funds {role} with 5000", pay_token(
            client, issuer, w[role].address, issuer.address, "USD", "5000"))


def first_load(client, run, w):
    print("\n2. The first load, its invoice, and the payer's approval")
    deal, load = new_deal(w), "LOAD-TEST-0501"
    pickup_record, pickup = pick_up(client, run, w, deal, load)

    # The truck has not arrived. The carrier writes a delivery record on its own.
    invented = Packet({"load": load, "pallets": 22, "damage": "none", "seal_intact": True})
    alone = run.step("carrier stamps a delivery, alone", stamp(
        client, w["carrier"], invented.root(), f.KIND_DELIVERY, deal.ref))
    early = f.build_invoice(deal, "INV-TEST-0501", "1850.00", "2027-02-05",
                            pickup_record.root(), invented.root())
    run.check("an invoice whose delivery only the carrier signed",
              f.verify_before_approval(client, early, deal, pickup, alone["hash"]), expect=False)
    run.check("the same invoice, with the pickup offered as proof of delivery",
              f.verify_before_approval(client, early, deal, pickup, pickup), expect=False)

    delivery_record, delivery = deliver(client, run, w, deal, load)
    invoice = f.build_invoice(deal, "INV-TEST-0501", "1850.00", "2027-02-05",
                              pickup_record.root(), delivery_record.root())
    return approve(client, run, w, Job(deal, invoice, pickup, delivery), "1")


def one_nft(client, run, w, job):
    print("\n3. One NFT for the invoice")
    carrier, root = w["carrier"], job.invoice.root()
    run.check("no NFT for this invoice yet", Verdict(
        f.find_mints(client, carrier.address, root) == [], "the carrier never minted one"))
    minted = run.step("1: carrier mints the invoice NFT",
                      f.mint_invoice(client, carrier, job.invoice))
    job = replace(job, nft_id=minted["nft_id"])

    # Nothing on the ledger stops the carrier from minting another by hand.
    second = run.step("carrier mints a second NFT for it", send(client, NFTokenMint(
        account=carrier.address, nftoken_taxon=0, flags=NFTokenMintFlag.TF_TRANSFERABLE,
        uri=f.invoice_uri(root)), carrier))
    second_id = get_nftoken_id(second["meta"])
    found = f.find_mints(client, carrier.address, root)
    run.check("the registry shows both, in order", Verdict(
        [mint["nft_id"] for mint in found] == [job.nft_id, second_id], f"{len(found)} mints found"))
    run.check("factor A is offered the second NFT",
              offered(client, job, carrier.address, second_id), expect=False)

    resalted = replace(job, invoice=Packet(job.invoice.fields))
    run.check("factor A is offered the same invoice with new salts, so with a new root",
              offered(client, resalted, carrier.address), expect=False)
    return job


def first_sale(client, run, w, job):
    print("\n4. Two bids and one sale")
    carrier, a, b, deal = w["carrier"], w["factor_a"], w["factor_b"], job.deal
    run.check("factor A's check before it bids", offered(client, job, carrier.address))
    run.check("factor B's check before it bids", offered(client, job, carrier.address))
    ends = ledger_time(client) + 3600
    bid_a = run.step("factor A bids 1646.50", f.make_bid(
        client, a, job.nft_id, carrier.address, usd(deal, "1646.50"), carrier.address, ends))
    bid_b = run.step("factor B bids 1665.00", f.make_bid(
        client, b, job.nft_id, carrier.address, usd(deal, "1665.00"), carrier.address, ends))
    best = f.best_bid(client, job.nft_id, deal, carrier.address)
    run.check("the best bid is factor B's", Verdict(
        best["offer_id"] == bid_b["meta"]["offer_id"], f"{best['value']} from {best['bidder']}"))
    sold = run.step("carrier accepts factor B's bid",
                    f.accept_bid(client, carrier, best["offer_id"]))
    run.check("the dollars moved in the sale", moved(
        client, deal, sold, carrier=(carrier.address, 1665), factor_b=(b.address, -1665)))
    owned = f.verify_invoice_nft(client, job.nft_id, carrier.address, job.invoice.root(), b.address)
    run.check("and the NFT moved in the same transaction", Verdict(
        owned.ok and owned.details["chain"][-1]["hash"] == sold["hash"], owned.reason))

    run.refused("carrier offers the sold NFT again", expect_refusal(client, NFTokenCreateOffer(
        account=carrier.address, nftoken_id=job.nft_id, amount=usd(deal, "1600.00"),
        destination=a.address, expiration=ends, flags=NFTokenCreateOfferFlag.TF_SELL_NFTOKEN),
        carrier), "tecNO_ENTRY")
    run.refused("carrier takes factor A's bid as well", expect_refusal(client, NFTokenAcceptOffer(
        account=carrier.address, nftoken_buy_offer=bid_a["meta"]["offer_id"]), carrier),
        "tecNO_PERMISSION")
    run.check("factor A is offered the sold invoice by the carrier",
              offered(client, job, carrier.address), expect=False)


def reserve(client, run, w, job):
    print("\n5. The reserve")
    carrier, b, deal = w["carrier"], w["factor_b"], job.deal
    opens = ledger_time(client) + 60            # after the due date, in real use
    held = run.step("factor B locks a 129.50 reserve", f.hold_reserve(
        client, b, job.invoice, deal, "129.50", opens, opens + 7 * f.DAY))
    run.check("the carrier's check of the reserve", f.verify_reserve(
        client, held["hash"], job.invoice, deal, b.address, "129.50", opens))
    run.check("the same reserve, when 200 was agreed", f.verify_reserve(
        client, held["hash"], job.invoice, deal, b.address, "200", opens), expect=False)
    sequence = held["tx_json"]["Sequence"]
    run.refused("carrier opens the reserve early", expect_refusal(client, EscrowFinish(
        account=carrier.address, owner=b.address, offer_sequence=sequence), carrier),
        "tecNO_PERMISSION")
    return sequence, opens


def notice(client, run, w, job):
    print("\n6. The notice of assignment")
    b, payer = w["factor_b"], w["payer"]
    run.check("the payer's check before it signs the notice", f.verify_payee(
        client, job.invoice, job.deal, job.nft_id, job.approval, b.address))
    record = f.build_notice(job.invoice, job.deal, job.nft_id, b.address)
    done = run.step("notice co-signed, factor B and payer", cosign_batch(
        client, [b, payer], record.root(), f.KIND_NOTICE, job.deal.ref))
    run.check("the notice", f.verify_notice(
        client, done["hash"], record, job.invoice, job.deal, job.nft_id, b.address))
    run.check("the payer's approval, offered as a notice", f.verify_notice(
        client, job.approval, record, job.invoice, job.deal, job.nft_id, b.address), expect=False)
    return record, done["hash"]


def resale(client, run, w, job):
    print("\n7. Sold on, through a marketplace")
    a, b, market, deal = w["factor_a"], w["factor_b"], w["marketplace"], job.deal
    run.check("factor A's check of factor B's offer", offered(client, job, b.address))
    ends = ledger_time(client) + 3600
    asked = run.step("factor B asks 1800", f.make_ask(
        client, b, job.nft_id, usd(deal, "1800"), market.address, ends))
    bid = run.step("factor A bids 1810", f.make_bid(
        client, a, job.nft_id, b.address, usd(deal, "1810"), market.address, ends))
    matched = run.step("marketplace matches them, fee 10", f.match_offers(
        client, market, asked["meta"]["offer_id"], bid["meta"]["offer_id"], usd(deal, "10")))
    run.check("the dollars moved in the match", moved(
        client, deal, matched, factor_a=(a.address, -1810), factor_b=(b.address, 1800),
        marketplace=(market.address, 10)))
    run.check("factor A owns the NFT now", f.verify_invoice_nft(
        client, job.nft_id, deal.carrier, job.invoice.root(), a.address))


def pay_plain(client, run, w, job, signed_notice):
    print("\n8. The invoice falls due")
    a, b, payer, deal = w["factor_a"], w["factor_b"], w["payer"], job.deal

    def claim(who):
        return f.verify_payee(client, job.invoice, deal, job.nft_id, job.approval, who.address)

    run.check("the carrier asks to be paid", claim(w["carrier"]), expect=False)
    record, notice_tx = signed_notice
    run.check("factor B's notice is genuine", f.verify_notice(
        client, notice_tx, record, job.invoice, deal, job.nft_id, b.address))
    run.check("factor B asks to be paid, and shows that notice", claim(b), expect=False)

    # Suppose the payer skips that check and settles with factor B anyway.
    batch = sign_batch_v1_1(b, f.build_settlement(client, job.invoice, deal, job.nft_id, b.address))
    try:
        f.submit_settlement(client, batch, payer, job.invoice, deal, job.nft_id, b.address)
    except BatchNotApplied as error:
        hollow = run.step("pay-and-burn with a former owner", error.result)
        run.check("paying factor B in a Batch that also burns the NFT",
                  Verdict(False, "factor B has no NFT to burn, so the ledger applied neither half"),
                  expect=False)
        run.check("no dollars moved", moved(
            client, deal, hollow, payer=(payer.address, 0), factor_b=(b.address, 0)))
        run.check("that Batch, offered as proof of payment", f.verify_settlement(
            client, hollow["hash"], job.invoice, deal, job.nft_id, b.address), expect=False)
    else:
        raise SystemExit("FAILED: a former owner was paid")

    run.check("factor A asks to be paid", claim(a))
    paid = run.step("payer looks up the owner and pays", f.pay_owner(
        client, payer, job.invoice, deal, job.nft_id, job.approval))
    run.check("the payment", f.verify_payment(client, paid["hash"], job.invoice, deal, job.nft_id))
    run.check("factor A asks to be paid again", claim(a), expect=False)
    # A plain payment leaves the NFT alive. Only the look at the payer's history stops this.
    run.check("factor A offers the paid invoice to factor B",
              offered(client, job, a.address), expect=False)


def second_load(client, run, w):
    print("\n9. The second load: pay and burn in one Batch")
    carrier, a, payer = w["carrier"], w["factor_a"], w["payer"]
    deal, load = new_deal(w), "LOAD-TEST-0502"
    pickup_record, pickup = pick_up(client, run, w, deal, load)
    delivery_record, delivery = deliver(client, run, w, deal, load)
    invoice = f.build_invoice(deal, "INV-TEST-0502", "920.00", "2027-02-12",
                              pickup_record.root(), delivery_record.root())
    job = approve(client, run, w, Job(deal, invoice, pickup, delivery), "2")
    minted = run.step("2: carrier mints the invoice NFT", f.mint_invoice(client, carrier, invoice))
    job = replace(job, nft_id=minted["nft_id"])
    run.check("factor A's check before it bids", offered(client, job, carrier.address))
    bid = run.step("factor A bids 892.40", f.make_bid(
        client, a, job.nft_id, carrier.address, usd(deal, "892.40"), carrier.address,
        ledger_time(client) + 3600))
    run.step("carrier accepts factor A's bid",
             f.accept_bid(client, carrier, bid["meta"]["offer_id"]))

    run.check("the payer's check of factor A", f.verify_payee(
        client, invoice, deal, job.nft_id, job.approval, a.address))
    batch = f.build_settlement(client, invoice, deal, job.nft_id, a.address)
    run.check("factor A's look at the Batch before it approves", f.check_settlement(
        batch, invoice, deal, job.nft_id, a.address, client=client))
    run.check("a Batch whose approval would be good for much longer", f.check_settlement(
        f.build_settlement(client, invoice, deal, job.nft_id, a.address, window=1000),
        invoice, deal, job.nft_id, a.address, client=client), expect=False)
    batch = sign_batch_v1_1(a, batch)
    settled = run.step("payer pays, factor A burns: Batch", f.submit_settlement(
        client, batch, payer, invoice, deal, job.nft_id, a.address))
    run.check("the settlement", f.verify_settlement(
        client, settled["hash"], invoice, deal, job.nft_id, a.address))
    run.check("the dollars moved in the Batch", moved(
        client, deal, settled, payer=(payer.address, -920), factor_a=(a.address, 920)))
    run.check("the same Batch, offered as payment to factor B", f.verify_settlement(
        client, settled["hash"], invoice, deal, job.nft_id, w["factor_b"].address), expect=False)
    run.check("the NFT of the closed invoice, still claimed by factor A",
              f.verify_invoice_nft(client, job.nft_id, deal.carrier, invoice.root(), a.address),
              expect=False)
    try:
        f.mint_invoice(client, carrier, invoice)
    except ValueError as error:
        run.check("minting the closed invoice again", Verdict(False, str(error)), expect=False)
    else:
        raise SystemExit("FAILED: a closed invoice was minted again")
    return job


def third_load(client, run, w):
    print("\n11. A standing assignment: every invoice goes to factor A")
    carrier, a, b, payer = w["carrier"], w["factor_a"], w["factor_b"], w["payer"]
    record = f.build_standing(carrier.address, a.address, "2027-01-04")
    run.check("before: is a standing assignment in force?",
              f.read_standing(client, carrier.address), expect=False)
    made = run.step("carrier assigns every invoice to factor A", f.assign_standing(
        client, carrier, record))
    settle(client, made)
    run.check("offered, and not yet accepted",
              f.read_standing(client, carrier.address), expect=False)
    taken = run.step("factor A accepts", f.accept_standing(
        client, a, record, made["offer_id"]))
    settle(client, taken)
    run.check("the standing assignment, checked by a payer",
              f.verify_standing(client, record, made["nft_id"]))
    try:
        f.assign_standing(client, carrier, f.build_standing(
            carrier.address, b.address, "2027-01-05"))
        again = Verdict(True, "a second assignment was made")
    except ValueError as error:
        again = Verdict(False, str(error))
    run.check("the carrier assigns everything to factor B as well", again, expect=False)

    deal, load = new_deal(w), "LOAD-TEST-0503"
    pickup_record, pickup = pick_up(client, run, w, deal, load)
    delivery_record, delivery = deliver(client, run, w, deal, load)
    invoice = f.build_invoice(deal, "INV-TEST-0503", "640.00", "2027-02-19",
                              pickup_record.root(), delivery_record.root())
    job = approve(client, run, w, Job(deal, invoice, pickup, delivery), "3")
    minted = run.step("3: carrier mints the invoice NFT, and keeps it",
                      f.mint_invoice(client, carrier, invoice))
    job = replace(job, nft_id=minted["nft_id"])
    settle(client, minted)

    def claim(who):
        return f.verify_payee(client, invoice, deal, job.nft_id, job.approval, who.address)

    run.check("the carrier asks to be paid for its own invoice", claim(carrier), expect=False)
    run.check("factor B's check before it bids", f.verify_for_purchase(
        client, invoice, deal, job.nft_id, carrier.address, pickup, delivery, job.approval,
        buyer=b.address), expect=False)
    run.check("factor A asks to be paid", claim(a))
    paid = run.step("3: payer pays whoever is to be paid", f.pay_owner(
        client, payer, invoice, deal, job.nft_id, job.approval))
    settle(client, paid)
    run.check("the payment went to factor A, under the assignment",
              f.verify_payment(client, paid["hash"], invoice, deal, job.nft_id))

    freed = run.step("factor A releases the carrier", f.release_standing(
        client, a, made["nft_id"]))
    settle(client, freed)
    run.check("after the release: is a standing assignment in force?",
              f.read_standing(client, carrier.address), expect=False)
    return job


def collect_reserve(client, run, w, job, sequence, opens):
    print("\n10. The reserve opens")
    carrier, b = w["carrier"], w["factor_b"]
    wait_until(client, opens)
    done = run.step("carrier collects the reserve", finish_token_escrow(
        client, carrier, b.address, sequence))
    run.check("the reserve reached the carrier", moved(
        client, job.deal, done, carrier=(carrier.address, Decimal("129.50"))))


def main():
    network = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    client = connect(network)
    run = Run(network)
    print(f"Connected to {network}. Making {len(ROLES)} wallets from one faucet call...")
    w = dict(zip(ROLES, make_wallets(client, len(ROLES), xrp_each=10)))
    for role in ROLES:
        print(f"  {role:12} {w[role].address}")

    setup_dollar(client, run, w)
    one = one_nft(client, run, w, first_load(client, run, w))
    first_sale(client, run, w, one)
    sequence, opens = reserve(client, run, w, one)
    signed_notice = notice(client, run, w, one)
    resale(client, run, w, one)
    pay_plain(client, run, w, one, signed_notice)
    two = second_load(client, run, w)
    collect_reserve(client, run, w, one, sequence, opens)
    three = third_load(client, run, w)

    print("\nSteps")
    run.table()
    path = run.save("05_factoring" if network == "testnet" else "05_factoring_" + network, {
        "note": "Every name, number and dollar in this run is fake.",
        "wallets": {role: w[role].address for role in ROLES},
        "invoices": [{"ref": job.deal.ref, "invoice_root": job.invoice.root(), "nft_id": job.nft_id}
                     for job in (one, two, three)]})
    print("\nSaved", os.path.relpath(path))


if __name__ == "__main__":
    main()
