# Security

This is research code for XRPL test networks. It is not a product, and it
has not had an outside security review.

- **Never use a real key or seed with it.** The code refuses any network but
  testnet and devnet, makes its wallets from the faucet, and keeps them in
  memory. Nothing in it needs a key that holds value.
- **Do not put real documents or personal data through it.** Only hashes go
  on the ledger, but a test network is public and its history can be read by
  anyone. See [docs/PRIVACY.md](docs/PRIVACY.md).
- **Known attacks**, with the ones that are not stopped, are in
  [docs/THREATS.md](docs/THREATS.md).
- Each module page ends with its known limits. Read them before building on
  a module.

## Found a hole?

Report it in private first. On this repository's GitHub page, open the
**Security** tab and choose **Report a vulnerability**. Say what you found, how
to repeat it, and which version you used.

Please do not open a public issue for a security hole until it is fixed.
Ordinary bugs can go in public issues.

Testing in good faith on the test networks is welcome. Use your own test
accounts, not other people's.
