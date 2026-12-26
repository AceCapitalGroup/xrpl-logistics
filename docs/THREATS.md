# Threats: who could attack this, and what happens

One page of attacks on the core and the modules, with what stops each one
and what does not. No outside security review has been done. This list was
written by the project, so it is only as good as what the project thought of.

The code runs on test networks only. "Stopped" means the check in this code
refuses it. It does not help someone who never runs the check.

| Attacker | Tries | Result |
|---|---|---|
| Two signers who work together | Sign a false count, a false time or a load that never moved | **Not stopped.** The false record is kept like a true one |
| One party | Hand over a false record, or a root with no record behind it, to sign | Stopped only if the signer rebuilds the root from the whole packet first (`Packet.from_private_dict`) and reads it |
| Stranger with new accounts | Fake a co-sign between two made-up parties | Stopped only if the checker has its own list of accounts. An address names nobody |
| Thief with a driver's phone and key | Sign as the driver | **Works until the key is cut off.** What was signed before that still counts. See [driverkey](modules/driverkey.md) |
| Thief with two of three payee keys | Change where a carrier is paid | Slowed by a wait, and visible. **Two keys and patience get through.** See [payee](modules/payee.md) |
| Hired carrier that helps a second truck | Answer the dock's code for a truck that is not its own | **Not stopped by the code alone.** `check_truck` compares the truck and the driver's key. A carrier that lists the other driver still passes. See [tender](modules/tender.md) |
| Someone with a photo of a real QR code | Use it on another truck | **The code verifies.** Only comparing the VIN, the USDOT number and the seal with the truck catches it. See [roadside](modules/roadside.md) |
| Party with a co-sign for one event | Show it as proof of another event | Stopped if the caller names the kind and the ref it expects. Not checked if they are left out |
| Submitter of a Batch | Add something the others did not approve, or keep an approval and use it late | Stopped. The checks refuse anything but plain stamps, and each inner stamp has an end |
| Submitter of a Batch | Land a Batch that says `tesSUCCESS` and recorded nothing | Stopped. The verifier looks up every inner stamp |
| Account with a small delegated right | Send a stamp in another account's name | Stopped. A stamp with a `Delegate` field is refused |
| Relay of offline signatures | Pass off the set as its own statement, or stamp it after it expired | Stopped. The set is read with `verify_detached_bundle`, which checks the end against the ledger's clock |
| Holder of an offline signature | Use it as a ledger transaction | Stopped. The signed message starts with a tag that no transaction has |
| Holder of an offline signature | Use it on the other test network | Stopped for new signatures, which name the network. **Not stopped for version 1 signatures**, made before 2026-12-26. They name none and still pass |
| Holder of an expired offline signature | Show it to someone with no coverage | **Not stopped.** With no ledger to ask, the end is not checked. The reason says so |
| Party with a second set of books | Keep a version back, or start a second chain | `eld` finds it if both are under one account. **Not stopped with a second account.** See [eld](modules/eld.md) |
| Dishonest or broken server | Invent a transaction, hide one, or show an old state | **Not stopped.** Each check asks one server and believes it. See below |
| Network operator | Reset or halt the network | **Not stopped.** On the test networks one company can do it. See [DEPENDENCIES.md](DEPENDENCIES.md) |
| Watcher of the public ledger | Learn who works with whom, and when | **Not stopped.** See [PRIVACY.md](PRIVACY.md) |
| Someone who guesses a hidden field | Hash likely values and compare | Stopped while the field's salt is secret. Not stopped for a hash made without a salt |
| Holder who loses the packet, the salts or the offline signatures | Prove the record later | **Cannot be done.** The ledger holds only a hash |
| Party who does not want a record | Refuse to sign, or not run the check | **Not stopped.** Nothing here makes anyone take part |

## The server is trusted

A verdict rests on the word of the server that was asked. This code does not
check a proof from the ledger's validators, and it does not ask a second
server.

What can be done today:

- Run a testnet or devnet server on your own machine and check through it:
  `net.connect_own("http://localhost:5005")`. That client can only read.
- Run the same check through `net.connect()` too, and compare the two answers
  by hand. No function here does that.

## Keys

- There is no plan here for how a driver, a dock or an officer keeps a key,
  backs it up or gets a new one. `driverkey` cuts a key off. Nothing restores
  one.
- Test wallets live in memory. This code has no key storage, and it uses no
  hardware module.
- The code that signs a Batch approval was written for this project, because
  xrpl-py 4.5.0 signs an older format. It works on testnet. Nobody outside
  has reviewed it.
