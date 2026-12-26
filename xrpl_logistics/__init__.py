"""
xrpl-logistics: co-signed handoff records on a neutral clock.

TESTNET AND DEVNET ONLY. Early research, not a product.

    record    canonical JSON, digests, packets and selective disclosure
    stamp     put a root on the ledger and read it back
    handoff   two or more parties sign the same root at one moment
    tokens    test tokens on trust lines, and escrows that hold them
    net       the network guard, sending, Batch plumbing, test wallets

Feature modules, built on those. Each has a page in docs/modules/:

    tender       a load tender the dock can check
                 (docs/modules/tender.md)
    bol          bills of lading: the straight bill and the order bill
                 (docs/modules/bol.md)
    paydelivery  pay on delivery, a fuel advance, a holdback with an arbiter, and a
                 lock that does not point at the load
                 (docs/modules/paydelivery.md)
    factoring    invoice factoring with a check for a double sale, and one
                 assignment for every invoice a carrier bills
                 (docs/modules/factoring.md)
    identity     who a carrier or a broker is, vouched for by those who know
                 (docs/modules/identity.md)
    driverkey    who may sign for a carrier: drivers, dispatchers, lost phones
                 (docs/modules/driverkey.md)
    eld          a driver's certified log, with every later edit in the open
                 (docs/modules/eld.md)
    detention    how long the truck waited at the dock, and who pays
                 (docs/modules/detention.md)
    fuel         a diesel price feed, a fuel surcharge and a fuel advance
                 (docs/modules/fuel.md)
    livestock    head count on and off, and how long they stood on the truck
                 (docs/modules/livestock.md)
    roadside     a QR code for one record, and the check behind it
                 (docs/modules/roadside.md, with qr, a plain QR encoder)
    payee        new pay-to details need two of three keys and a wait
                 (docs/modules/payee.md)
    fmcsa        optional: what FMCSA's public data said about a USDOT number
                 (docs/modules/fmcsa.md)

examples/13_one_load.py runs one load through five of them, tender to payment.

Documents and personal data never go on the ledger. Only hashes do.
"""
