"""
The co-signed handoff: two or more parties sign the same facts at one moment.

There are two ways to do it.

On the ledger, when everyone has coverage
-----------------------------------------
ONE all-or-nothing Batch whose inner transactions are stamps, one from each
party, all carrying the same memo. Either every party's stamp is in the
ledger, in the same ledger, or none is. One party signs the Batch itself and
pays its fee. Each other party adds an approval with net.sign_batch_v1_1.

    build_cosign_batch    one party builds the Batch
    check_cosign_batch    every other party checks it before approving
    submit_cosign_batch   the first party signs, submits and confirms
    cosign_batch          all of the above, when one process holds the wallets
    verify_cosign_batch   anyone checks the result later

Off the ledger, for dead zones
------------------------------
Each party signs a short message with their XRPL key. No network is needed.
Later, anyone with coverage stamps the root together with the digest of the
signatures, which fixes the time.

    sign_detached           one party signs
    verify_detached         check one signature
    check_detached_bundle   check a whole set
    stamp_detached_bundle   put the whole set on the ledger's clock
    verify_detached_bundle  anyone checks the result later

Both ways are for accounts that sign with one key: the master key or a
regular key. Signer lists and tickets are not handled here.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional, Sequence, Union

from xrpl.clients import JsonRpcClient
from xrpl.core import addresscodec, keypairs
from xrpl.models.requests import AccountInfo
from xrpl.models.transactions import AccountSet, Batch
from xrpl.models.transactions.batch import BatchFlag
from xrpl.wallet import Wallet

from .net import (NETWORKS, TF_INNER_BATCH_TXN, batch_problem, ask_patiently, batch_inner,
                  expiry_problem, fetch_tx, fill_batch, iso_time, ledger_time, network_of,
                  outer_problem, receipt, send_batch, sign_batch_v1_1)
from .record import Verdict, canonical, digest, hex32
from .stamp import (label_problem, as_stamp, build_memo, check_kind, check_ref, parse_memo,
                    stamp, stamp_problem, verify_stamp)

LSF_DISABLE_MASTER = 0x00100000
MAX_PARTIES = 8                 # a Batch holds at most eight inner transactions
COSIGN_WINDOW = 20              # ledgers, about a minute: how long a co-sign Batch can be used
MAX_WINDOW = 40                 # the furthest end, in ledgers from now, that a party should accept
MAX_FEE_DROPS = 100000          # a co-sign costs 170 at most on testnet. More than this is refused

# The message one party signs offline is this tag followed by canonical JSON.
#
# Why a signature on it can never be replayed as an XRPL transaction: the
# ledger checks these signatures over bytes that begin with one of its own
# four-byte prefixes, each of them three letters and a zero byte: "STX\0"
# for a transaction, "SMT\0" for multi-signing, "BCH\0" for a Batch approval,
# "CLM\0" for a payment channel claim. This tag begins "XRPL", so its fourth
# byte is "L" where every one of those has zero. A signature covers the
# exact bytes signed (Ed25519) or their SHA-512Half (secp256k1), so a
# signature on bytes that start "XRPL" is not a signature on anything the
# ledger would check, and the reverse holds too: nothing signed for the
# ledger starts with this tag.
#
# Version 2 bodies name the network. Version 1 bodies did not, so a key used
# on two networks gave a signature that was good on both. Version 1 is still
# read, and never made. The version is in the signed bytes, so nobody can
# turn one kind into the other.
DETACHED_PREFIX = b"XRPL-LOGISTICS-HANDOFF-v2\x00"
DETACHED_PREFIX_V1 = b"XRPL-LOGISTICS-HANDOFF-v1\x00"

SECP256K1_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
ED25519_ORDER = 2 ** 252 + 27742317777372353535851937790883648493


# ------------------------------------------------------------- on the ledger

def build_cosign_batch(client: JsonRpcClient, addresses: Sequence[str],
                       root: Union[str, bytes], kind: str, ref: Optional[str] = None, *,
                       window: int = COSIGN_WINDOW) -> Batch:
    """
    Build the unsigned Batch for a co-sign: one stamp per party, same memo,
    all or nothing. The first address submits the Batch and pays its fee.

    The Batch names each party's next sequence number, and it expires after
    `window` ledgers, so every party has to approve it within that time, and
    none of them may send anything else in the meantime. The default window
    is about a minute.

    The expiry is on every inner transaction too, so each approval covers it.
    Nobody can keep a party's approval and use it later.
    """
    if not 2 <= len(addresses) <= MAX_PARTIES or len(set(addresses)) != len(addresses):
        raise ValueError(f"a co-sign needs 2 to {MAX_PARTIES} different accounts")
    memo = build_memo(root, kind, ref)
    stamps = [AccountSet(account=address, memos=[memo]) for address in addresses]
    batch = Batch(account=addresses[0], flags=BatchFlag.TF_ALL_OR_NOTHING,
                  raw_transactions=stamps)
    return fill_batch(client, batch, len(addresses) - 1, window=window)


def is_plain_stamp(inner: Dict[str, Any], memos: Any) -> bool:
    """
    True if an inner transaction of a Batch, as ledger JSON, sets nothing and
    carries exactly these memos (a list, as in the "Memos" field). It may
    have a LastLedgerSequence. No other field is allowed.
    """
    plain = {"TransactionType": "AccountSet", "Account": inner.get("Account"),
             "Sequence": inner.get("Sequence"), "Fee": "0", "SigningPubKey": "",
             "Flags": TF_INNER_BATCH_TXN, "Memos": memos}
    if "LastLedgerSequence" in inner:
        plain["LastLedgerSequence"] = inner["LastLedgerSequence"]
    return inner == plain and all(
        isinstance(inner[name], int) for name in ("Sequence", "LastLedgerSequence")
        if name in plain)


def check_cosign_batch(batch: Batch, root: Union[str, bytes], kind: str,
                       ref: Optional[str] = None, *, client: Optional[JsonRpcClient] = None,
                       max_window: int = MAX_WINDOW, allow_no_expiry: bool = False) -> Verdict:
    """
    What a party runs before approving a Batch someone else built.

    An approval covers every inner transaction in the Batch, so a party has
    to be sure it holds nothing but the agreed record. This passes only if
    the Batch is all-or-nothing and every inner transaction is an AccountSet
    that sets nothing and carries exactly the expected memo, one per account.
    The Batch itself may carry no memo and no other extra field.

    Every inner transaction must have a LastLedgerSequence, or the approval
    could be kept and used at any time. Give a client, and an end that has
    passed or is more than `max_window` ledgers away is refused too. Without
    one, nobody has looked at how far off the end is. allow_no_expiry=True
    lets a missing end through.

    It does not know who the parties should be: look at details["accounts"].
    details["last_ledger"] is the last ledger in which an approval can be
    used, or None if no inner transaction has an end.
    """
    stamp_of = AccountSet(account=batch.account, memos=[build_memo(root, kind, ref)])
    memos = stamp_of.to_xrpl()["Memos"]
    if batch._flags_to_int() != int(BatchFlag.TF_ALL_OR_NOTHING):
        return Verdict(False, "the Batch is not all-or-nothing")
    problem = outer_problem(batch.to_xrpl())
    if problem is not None:
        return Verdict(False, problem)
    accounts, ends = [], []
    for number, inner in enumerate(batch.raw_transactions, 1):
        got = inner.to_xrpl()
        if not is_plain_stamp(got, memos):
            return Verdict(False, f"inner transaction {number} is not a plain stamp of this record")
        accounts.append(got["Account"])
        if "LastLedgerSequence" in got:
            ends.append(got["LastLedgerSequence"])
    if len(set(accounts)) != len(accounts):
        return Verdict(False, "an account appears twice")
    if len(ends) == len(accounts) or not allow_no_expiry:
        problem = expiry_problem(client, batch, max_window)
        if problem is not None:
            return Verdict(False, problem)
    return Verdict(True, f"a plain co-sign by {len(accounts)} accounts",
                   {"accounts": accounts, "last_ledger": min(ends, default=None)})


def submit_cosign_batch(client: JsonRpcClient, batch: Batch, wallet: Wallet, *,
                        max_fee: int = MAX_FEE_DROPS) -> Dict[str, Any]:
    """
    The last step: the first party signs the Batch, submits it, and confirms
    that the ledger applied every inner transaction. Raises
    net.BatchNotApplied if the Batch landed but recorded nothing.

    The first party's signature covers every inner transaction too, and a
    Batch may have been changed while the others had it. So a Batch that is
    not a plain co-sign of one record is refused with ValueError before it is
    signed. So is one whose fee is above `max_fee` drops. Whether it is the
    right record is for the caller to check: compare it with the Batch that
    was sent out.

    Returns the receipt() facts for the Batch, plus `memo`, `accounts` (who
    co-signed) and `inner` (the hash of each party's own stamp).
    """
    memo = parse_memo(batch.raw_transactions[0].to_xrpl())
    # A missing inner expiry is no risk to this party. Its own signature covers the outer one.
    verdict = check_cosign_batch(batch, memo["root"], memo["kind"], memo.get("ref"),
                                 allow_no_expiry=True)
    if not verdict:
        raise ValueError(f"not signing this Batch: {verdict.reason}")
    if int(batch.fee or 0) > max_fee:
        raise ValueError(f"not signing this Batch: the fee is {batch.fee} drops, "
                         f"more than {max_fee}")
    result = send_batch(client, batch, wallet)
    stamps = [as_stamp(inner) for inner in result["inner"]]
    return dict(receipt(result), memo=stamps[0]["memo"],
                accounts=[found["account"] for found in stamps],
                inner=[found["hash"] for found in stamps])


def cosign_batch(client: JsonRpcClient, wallets: Sequence[Wallet], root: Union[str, bytes],
                 kind: str, ref: Optional[str] = None, *, window: int = COSIGN_WINDOW,
                 max_fee: int = MAX_FEE_DROPS) -> Dict[str, Any]:
    """
    Co-sign a record on the ledger in one call, for when one process holds
    every wallet. The first wallet submits and pays. In real use each party
    signs on their own device: see the three steps this is made of.
    """
    batch = build_cosign_batch(client, [wallet.address for wallet in wallets], root, kind, ref,
                               window=window)
    for wallet in wallets[1:]:
        batch = sign_batch_v1_1(wallet, batch)
    return submit_cosign_batch(client, batch, wallets[0], max_fee=max_fee)


def verify_cosign_batch(client: JsonRpcClient, tx_hash: str, expected_root: Union[str, bytes],
                        expected_accounts: Sequence[str], *,
                        expected_kind: Optional[str] = None,
                        expected_ref: Optional[str] = None,
                        exact_accounts: bool = False) -> Verdict:
    """
    Check a co-sign made with a Batch.

    It passes only if the Batch is validated, all-or-nothing and tesSUCCESS,
    the Batch itself carries no memo and no other extra field, every inner
    transaction was really applied by this Batch (see net.batch_inner), every
    one of them is a plain stamp of expected_root (the shape
    check_cosign_batch asks for) and not sent by a delegate, they all carry
    the same memo, no account appears twice, and every expected account is
    among them. At least one must be named. A kind or ref that is given must
    match the memo. One left out is not checked.

    Other accounts may have signed as well: see details["accounts"]. With
    exact_accounts=True that is refused, and only the expected accounts may
    be there. Feature modules should pass it.
    """
    if not expected_accounts:
        return Verdict(False, "no expected accounts named")
    try:
        outer = fetch_tx(client, tx_hash)
    except LookupError as error:
        return Verdict(False, f"transaction not found ({error})")
    tx = outer["tx_json"]
    problem = batch_problem(outer) or outer_problem(tx)
    if problem is not None:
        return Verdict(False, problem)
    try:
        stamps = [as_stamp(inner) for inner in batch_inner(client, outer)]
    except LookupError as error:
        return Verdict(False, f"the ledger says tesSUCCESS but the Batch recorded nothing: {error}")
    except ValueError as error:
        return Verdict(False, f"an inner transaction is not a stamp: {error}")
    for entry, found in zip(tx["RawTransactions"], stamps):
        inner = entry["RawTransaction"]
        problem = stamp_problem(found, expected_root)
        if problem is None and (len(inner["Memos"]) != 1
                                or not is_plain_stamp(inner, inner["Memos"])):
            problem = "it is not a plain stamp"
        if problem is not None:
            return Verdict(False, f"inner transaction {found['hash']}: {problem}")
    if any(found["memo"] != stamps[0]["memo"] for found in stamps):
        return Verdict(False, "the inner transactions do not all carry the same memo")
    if "bundle" in stamps[0]["memo"]:
        return Verdict(False, "the accounts only relayed a set of offline signatures")
    problem = label_problem(stamps[0]["memo"], expected_kind, expected_ref)
    if problem is not None:
        return Verdict(False, problem)
    accounts = [found["account"] for found in stamps]
    if len(set(accounts)) != len(accounts):
        return Verdict(False, "an account appears twice")
    missing = [account for account in expected_accounts if account not in accounts]
    if missing:
        return Verdict(False, "not signed by " + ", ".join(missing))
    others = [account for account in accounts if account not in expected_accounts]
    if exact_accounts and others:
        return Verdict(False, "also signed by " + ", ".join(others) + ", not named here")
    facts = dict(receipt(outer), memo=stamps[0]["memo"], accounts=accounts,
                 inner=[found["hash"] for found in stamps])
    return Verdict(True, f"co-signed by {len(accounts)} accounts at {facts['close_time_iso']}",
                   facts)


# ------------------------------------------------------------ off the ledger

def detached_message(body: Dict[str, Any]) -> bytes:
    """
    The exact bytes a party signs for a detached body. A body with no
    "network" is from version 1 and has the version 1 tag.
    """
    return (DETACHED_PREFIX if "network" in body else DETACHED_PREFIX_V1) + canonical(body)


def _body_problem(body: Any) -> Optional[str]:
    """Why a detached body is malformed. None if it is fine."""
    keys = {"root", "kind", "ref", "signer", "parties", "expires"}
    if not isinstance(body, dict) or set(body) - {"network"} != keys:
        return ("the body must hold exactly root, kind, ref, signer, parties and expires, "
                "and network unless it is an old one")
    if "network" in body and (type(body["network"]) is not int or body["network"] not in [
            known["network_id"] for known in NETWORKS.values()]):
        return "network must be 1 (testnet) or 2 (devnet)"
    try:
        check_kind(body["kind"])
        check_ref(body["ref"])
        if hex32(body["root"]) != body["root"]:
            return "root must be lowercase hex"
    except ValueError as error:
        return str(error)
    parties = body["parties"]
    if (not isinstance(parties, list) or not parties or not all(
            isinstance(p, str) and addresscodec.is_valid_classic_address(p) for p in parties)):
        return "parties must be a list of XRPL addresses"
    if parties != sorted(set(parties)) or body["signer"] not in parties:
        return "parties must be sorted, with no address twice, and must include the signer"
    if type(body["expires"]) is not int or body["expires"] <= 0:
        return "expires must be a time in Ripple seconds"
    return None


def sign_detached(wallet: Wallet, root: Union[str, bytes], kind: str, parties: Sequence[str],
                  expires: int, ref: Optional[str] = None, *,
                  network: str = "testnet") -> Dict[str, Any]:
    """
    One party's signature on a handoff, made with no network at all.

    parties  every address that is meant to sign, this wallet's included
    expires  Ripple seconds. The set must be stamped on the ledger by then,
             so a signature cannot sit in a drawer and be dated later.
             Offline, net.ripple_now() gives the device's own clock.
    network  "testnet" or "devnet": where the set will be stamped. Its ID is
             signed too, so the signature is no good on the other one.

    Returns {signer, public_key, signature, body}. All four are safe to
    send to the other parties.
    """
    if network not in NETWORKS:
        raise ValueError(f"network must be testnet or devnet, not {network!r}")
    body = {"root": hex32(root), "kind": kind, "ref": ref, "signer": wallet.address,
            "parties": sorted(parties), "expires": expires,
            "network": NETWORKS[network]["network_id"]}
    problem = _body_problem(body)
    if problem is not None:
        raise ValueError(problem)
    return {"signer": wallet.address, "public_key": wallet.public_key,
            "signature": keypairs.sign(detached_message(body), wallet.private_key), "body": body}


def _der_integer(part: bytes) -> int:
    """A DER integer that is positive and written the shortest way, or 0 if it is not."""
    if not part or part[0] & 0x80 or (part[0] == 0 and (len(part) == 1 or not part[1] & 0x80)):
        return 0
    return int.from_bytes(part, "big")


def _strict_encoding(raw: bytes, public_key: str) -> bool:
    """
    True if a signature is in the one encoding the ledger accepts on a
    transaction. xrpl-py's own check is looser: it passes some malformed
    encodings, so a signature with a bit changed could still verify.
    """
    if public_key.startswith("ED"):
        return len(raw) == 64 and int.from_bytes(raw[32:], "little") < ED25519_ORDER
    # secp256k1: 0x30 length, 0x02 length R, 0x02 length S, and S in the low half.
    if not 8 <= len(raw) <= 72 or raw[0] != 0x30 or raw[1] != len(raw) - 2 or raw[2] != 0x02:
        return False
    s_at = 6 + raw[3]
    if len(raw) <= s_at or raw[s_at - 2] != 0x02 or raw[s_at - 1] != len(raw) - s_at:
        return False
    r, s = _der_integer(raw[4:s_at - 2]), _der_integer(raw[s_at:])
    return 0 < r < SECP256K1_ORDER and 0 < s <= SECP256K1_ORDER // 2


def _signature_problem(sig: Any) -> Optional[str]:
    """Why a detached signature is malformed or wrong. None if it is good."""
    if not isinstance(sig, dict) or set(sig) != {"signer", "public_key", "signature", "body"}:
        return "a detached signature holds exactly signer, public_key, signature and body"
    problem = _body_problem(sig["body"])
    if problem is not None:
        return problem
    public_key, signature = sig["public_key"], sig["signature"]
    if sig["signer"] != sig["body"]["signer"]:
        return "signer and body.signer disagree"
    if (not isinstance(public_key, str)
            or not re.fullmatch(r"ED[0-9A-F]{64}|0[23][0-9A-F]{64}", public_key)):
        return "malformed public key"
    if not isinstance(signature, str) or not re.fullmatch(r"([0-9A-F]{2})+", signature):
        return "malformed signature"
    raw = bytes.fromhex(signature)
    try:
        good = _strict_encoding(raw, public_key) and keypairs.is_valid_message(
            detached_message(sig["body"]), raw, public_key)
    except Exception:                   # the library raises on some malformed input
        good = False
    return None if good else "the signature does not match the body"


def _key_problem(client: Optional[JsonRpcClient], signer: str, public_key: str,
                 ledger_index: Union[int, str]) -> Optional[str]:
    """Why this key may not speak for this account. None if it may."""
    owner = keypairs.derive_classic_address(public_key)
    if client is None:
        return None if owner == signer else (
            "the key is not the signer's master key; give a client to look for a regular key")
    try:
        request = AccountInfo(account=signer, ledger_index=ledger_index)
        account = ask_patiently(client, request, "lgrNotFound")["account_data"]
    except LookupError as error:
        if str(error) != "actNotFound":
            raise
        account = {}                    # not on the ledger: only its master key speaks for it
    if owner == signer:
        disabled = account.get("Flags", 0) & LSF_DISABLE_MASTER
        return "the account has disabled its master key" if disabled else None
    return None if account.get("RegularKey") == owner else (
        "the key is neither the signer's master key nor its regular key")


def _network_problem(client: Optional[JsonRpcClient], body: Dict[str, Any]) -> Optional[str]:
    """Why a body is not for the network this client is on. None if it is, or if it names none."""
    if client is None or "network" not in body:
        return None
    here = network_of(client)
    if body["network"] == NETWORKS[here]["network_id"]:
        return None
    return f"it was signed for network {body['network']}, and this server is on {here}"


def verify_detached(sig: Dict[str, Any], client: Optional[JsonRpcClient] = None,
                    ledger_index: Union[int, str] = "validated", *,
                    expected_kind: Optional[str] = None,
                    expected_ref: Optional[str] = None) -> Verdict:
    """
    Check one detached signature.

    Always checked: the body is well formed, and the signature is over
    exactly that body, in the one encoding the ledger itself would accept.
    A kind or ref that is given must match the body. One left out is not
    checked.

    Whose key: a key that derives to the signer's address is the signer's
    master key. Any other key is refused, unless a client is given and the
    ledger says it is the signer's regular key. With a client, a master key
    that the account has disabled is refused too.

    Expiry: checked against the ledger's clock when a client is given. With
    no client there is no clock to trust, so it is not checked, and the
    reason says so. Compare details["expires"] with net.ripple_now() if the
    device's clock will do.

    Network: with a client, a signature made for another network is refused.
    details["network"] is the network ID that was signed. It is None for a
    signature from before the network was part of the message. That one still
    passes, and it is good on any network.

    `ledger_index` names the validated ledger whose clock and account
    settings are used. The default is the latest, which answers "is this
    signature good now?". verify_detached_bundle passes the ledger of the
    stamp, which answers "was it good when the stamp fixed it?".
    """
    try:
        problem = _signature_problem(sig)
        if problem is None:
            problem = label_problem(sig["body"], expected_kind, expected_ref)
        if problem is None:
            problem = _network_problem(client, sig["body"])
        if problem is None:
            problem = _key_problem(client, sig["signer"], sig["public_key"], ledger_index)
        if problem is not None:
            return Verdict(False, problem)
        expires = sig["body"]["expires"]
        if client is not None and ledger_time(client, ledger_index) > expires:
            return Verdict(False, f"expired at {iso_time(expires)}")
    except LookupError as error:
        return Verdict(False, f"the server could not answer ({error})")
    unchecked = "" if client is not None else "; expiry not checked, there was no ledger to ask"
    return Verdict(True, f"signed by {sig['signer']}{unchecked}",
                   {"signer": sig["signer"], "expires": expires,
                    "network": sig["body"].get("network"),
                    "expiry_checked": client is not None})


def bundle_digest(signatures: Sequence[Dict[str, Any]]) -> str:
    """The digest of a set of detached signatures, taken in order of signer address."""
    return digest(sorted(signatures, key=lambda sig: sig["signer"]))


def check_detached_bundle(signatures: Sequence[Dict[str, Any]],
                          client: Optional[JsonRpcClient] = None,
                          ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    Check a whole set of detached signatures: each one passes
    verify_detached, they are all over the same record, and every party the
    record names has signed, once each.
    """
    if not isinstance(signatures, (list, tuple)) or not signatures:
        return Verdict(False, "there are no signatures")
    for sig in signatures:
        verdict = verify_detached(sig, client, ledger_index)
        if not verdict:
            return Verdict(False, f"a signature was refused: {verdict.reason}")
    record = {key: value for key, value in signatures[0]["body"].items() if key != "signer"}
    if any(dict(record, signer=sig["signer"]) != sig["body"] for sig in signatures):
        return Verdict(False, "the signatures are not all over the same record")
    if sorted(sig["signer"] for sig in signatures) != record["parties"]:
        return Verdict(False, "the signers are not exactly the parties the record names")
    return Verdict(True, f"all {len(signatures)} parties signed",
                   dict(record, bundle=bundle_digest(signatures)))


def stamp_detached_bundle(client: JsonRpcClient, wallet: Wallet,
                          signatures: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Put a complete set of detached signatures on the ledger's clock: stamp
    their root, with the digest of the signatures in the same memo.

    Any funded account can do this. It need not be one of the parties. The
    kind comes from the signatures, not from the account that stamps. So look
    at the kind before stamping a set somebody else made: a careless reader
    could take the stamp for a record of that kind by the stamping account.
    verify_stamp() refuses it for that reason.

    Raises ValueError rather than stamp a set that is incomplete, invalid or
    expired, and RuntimeError if the stamp landed after the expiry.
    """
    verdict = check_detached_bundle(signatures, client)
    if not verdict:
        raise ValueError(f"not stamping this bundle: {verdict.reason}")
    record = verdict.details
    stamped = stamp(client, wallet, record["root"], record["kind"], record["ref"],
                    bundle=record["bundle"])
    if stamped["close_time"] > record["expires"]:
        raise RuntimeError(f"stamp {stamped['hash']} landed after the signatures expired")
    return stamped


def verify_detached_bundle(client: JsonRpcClient, tx_hash: str,
                           signatures: Sequence[Dict[str, Any]],
                           expected_root: Union[str, bytes],
                           expected_accounts: Sequence[str], *,
                           expected_kind: Optional[str] = None,
                           expected_ref: Optional[str] = None,
                           exact_accounts: bool = False) -> Verdict:
    """
    Check an offline co-sign after it was stamped.

    It passes only if the stamp is valid for expected_root, it names the
    digest of exactly these signatures, the set is complete, every signature
    was good in the ledger that holds the stamp (the right key for the
    account then, and not yet expired), the signatures are over the same
    root, kind and ref as the stamp, and every expected account signed. At
    least one must be named. A kind or ref that is given must match too. One
    left out is not checked.

    Other accounts may have signed as well: see details["parties"]. With
    exact_accounts=True that is refused. The account that sent the stamp,
    details["account"], only relayed the set and may be anyone.
    """
    if not expected_accounts:
        return Verdict(False, "no expected accounts named")
    stamped = verify_stamp(client, tx_hash, expected_root, expected_kind=expected_kind,
                           expected_ref=expected_ref, allow_bundle=True)
    if not stamped:
        return stamped
    found = stamped.details
    checked = check_detached_bundle(signatures, client, found["ledger_index"])
    if not checked:
        return checked
    record, memo = checked.details, found["memo"]
    if memo.get("bundle") != record["bundle"]:
        return Verdict(False, "the stamp is not for this set of signatures")
    if (record["root"], record["kind"], record["ref"]) != (
            memo["root"], memo["kind"], memo.get("ref")):
        return Verdict(False, "the signatures and the stamp are for different records")
    missing = [account for account in expected_accounts if account not in record["parties"]]
    if missing:
        return Verdict(False, "not signed by " + ", ".join(missing))
    others = [account for account in record["parties"] if account not in expected_accounts]
    if exact_accounts and others:
        return Verdict(False, "also signed by " + ", ".join(others) + ", not named here")
    return Verdict(True, f"signed by {len(record['parties'])} parties, on the ledger's clock at "
                         f"{found['close_time_iso']}", dict(found, parties=record["parties"]))
