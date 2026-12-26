"""
Who vouches for this carrier or broker, and as which company.

An address is a key, not a company. This module ties the two together with
statements made by others, and takes the tie apart again when it ends.

  Vouching   An insurer, an authority checker and a factor each issue a
             Credential to the carrier's account. A broker gets its own kinds:
             its authority and its bond. Each has an end date, and its issuer
             can delete it at any time.
  Gates      A Permissioned Domain (any ONE listed credential lets you in)
             and deposit authorization (ALL listed credentials are needed).
  Website    The account names a site, and the site names the account.
  Profile    A DID that points to a public company profile and fixes its hash.

    issue_credential, accept_credential, delete_credential
    check_credential        one kind of credential, from an issuer you trust
    check_carrier           every kind you ask for, in one ledger
    check_company           the same for a carrier or a broker, and that all of
                            it is about the company on the booking
    verify_signed_record    a record signed while the credentials were good
    create_domain, check_member
    require_credentials, pay_with_credentials
    set_website, toml_text, read_toml, verify_website
    set_profile, delete_profile, verify_profile
    read_credential, read_did, public_fields

Every check reads one numbered ledger, so all its facts are from the same
moment. The latest ledger is used unless you name another.

What goes on the ledger: a type from a fixed list, and a URI that holds 32
bytes in hex. Always give it Packet.root(). The code cannot tell a salted
root from any other 32 bytes, and an unsalted hash of a number can be guessed.

A pass says an account is vouched for. It does not say the caller controls
that account: credentials are public, and anyone can point at one. For that,
have the account sign something, as verify_signed_record() and
tender.check_pickup() do. It also does not say how the issuer tied the
account to the company. This code cannot check that. Nothing here is a record,
a filing or an endorsement of FMCSA or any other agency.
docs/modules/identity.md lists what gets through.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import fields
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Tuple, Union

from xrpl.clients import JsonRpcClient
from xrpl.core import addresscodec
from xrpl.models.requests import Ledger, LedgerEntry
from xrpl.models.transactions import (AccountSet, AccountSetAsfFlag, CredentialAccept,
                                      CredentialCreate, CredentialDelete, DepositPreauth,
                                      DIDDelete, DIDSet, Payment, PermissionedDomainSet)
from xrpl.models.transactions.deposit_preauth import Credential
from xrpl.transaction import autofill, sign
from xrpl.wallet import Wallet

from .net import (NETWORKS, RIPPLE_EPOCH, ask_patiently, iso_time, network_of, receipt,
                  retry_connection, ripple_now, send)
from .record import Verdict, digest, hex32, verify_disclosure
from .stamp import check_kind, check_ref, verify_stamp

# The kinds of credential, and the type each one has on the ledger. A type
# says what the issuer saw and nothing about who the company is.
CREDENTIAL_TYPES = {
    "insurer": "insurer.insured.v1",        # this account belongs to our insured
    "authority": "saw-authority.carrier.v2",    # we saw active operating authority, as a carrier
    "factor": "factor.payee.v1",            # we pay this carrier at the bank account on file
    "broker_authority": "saw-authority.broker.v2",     # we saw active authority, as a broker
    "bond": "bond.active.v1",               # this broker's bond or trust fund is in force
}
# In which capacity a company is vouched for, and the kinds that speak to it.
# One company can be both. Then it holds both sets, one credential of each kind.
ROLE_KINDS = {
    "carrier": ("insurer", "authority", "factor"),
    "broker": ("broker_authority", "bond"),
}
AUTHORITY_KIND = {"carrier": "authority", "broker": "broker_authority"}
SHOWS_ROLE = ("authority", "broker_authority", "bond")      # their evidence must name the role
EVIDENCE_PREFIX = "xrpl-logistics/v1/evidence/"
PROFILE_PATH = "/company-profile.json"
LSF_ACCEPTED = 0x00010000       # on a Credential: the subject has accepted it
MAX_CLOCK_GAP = 60              # seconds the latest ledger may be from this machine's clock

Accepted = Iterable[Tuple[str, str]]        # (issuer address, kind) pairs


# ------------------------------------------------------------ small helpers

def _hex(text: str) -> str:
    return text.encode("ascii").hex().upper()


def _text(hex_text: Any) -> Optional[str]:
    """Hex from the ledger as ASCII text, or None if it is not that."""
    try:
        return bytes.fromhex(hex_text).decode("ascii")
    except (TypeError, ValueError):
        return None


def _address(value: Any) -> str:
    """Return a classic address, or raise ValueError. For values the caller supplies."""
    if not isinstance(value, str) or not addresscodec.is_valid_classic_address(value):
        raise ValueError(f"{value!r} is not an account address")
    return value


def _type_hex(kind: str) -> str:
    """The ledger's CredentialType for one of the kinds above."""
    if kind not in CREDENTIAL_TYPES:
        raise ValueError(f"kind must be one of {', '.join(CREDENTIAL_TYPES)}, not {kind!r}")
    return _hex(CREDENTIAL_TYPES[kind])


def evidence_uri(root: Union[str, bytes]) -> str:
    """The URI of a credential, as the hex the ledger stores. It holds a packet root, no more."""
    return _hex(EVIDENCE_PREFIX + hex32(root))


def evidence_root(credential: Dict[str, Any]) -> Optional[str]:
    """The packet root in a credential's URI, or None if the URI is not in this module's form."""
    text = _text(credential.get("URI")) or ""
    found = re.fullmatch(re.escape(EVIDENCE_PREFIX) + r"([0-9a-f]{64})", text)
    return found.group(1) if found else None


def usdot_number(value: Any) -> Optional[int]:
    """
    The digits of a USDOT number as an integer, or None if the value is not one.

    The value is text: 1 to 9 digits, and then any capital letters. FMCSA's
    registration system shows letters after new numbers, such as B for a
    broker. They show a type of registration, not that it is active, so they
    are dropped here and nothing in this package relies on them.
    """
    found = re.fullmatch(r"([0-9]{1,9})[A-Z]*", value) if isinstance(value, str) else None
    return int(found.group(1)) if found else None


def _docket(value: Any) -> Optional[Tuple[str, int]]:
    """A docket number such as "MC 000000" as (prefix, integer), or None if it is not one."""
    found = re.fullmatch(r"(MC|FF|MX)[ -]?([0-9]{1,9})", value) if isinstance(value, str) else None
    return (found.group(1), int(found.group(2))) if found else None


# --------------------------------------------------------- reading the ledger

class _Moment(NamedTuple):
    """One validated ledger: its index and its close time."""
    index: int
    closed: int


def moment_at(client: JsonRpcClient, ledger_index: Union[int, str]) -> _Moment:
    """
    Fix the ledger a check will read. LookupError if the server does not have
    it, or if a word such as "validated" or "closed" gives a ledger too far
    from this machine's clock: a server that is stuck would go on showing a
    credential that is gone. A ledger named by its number may be any age.
    """
    result = ask_patiently(client, Ledger(ledger_index=ledger_index), "lgrNotFound")
    if not result.get("validated"):
        raise LookupError("ledger not validated")
    moment = _Moment(result["ledger_index"], result["ledger"]["close_time"])
    gap = abs(ripple_now() - moment.closed)
    if not str(ledger_index).isdigit() and gap > MAX_CLOCK_GAP:
        raise LookupError(f"the server's ledger and this machine's clock are {gap} seconds apart")
    return moment


def ledger_object(client: JsonRpcClient, ledger_index: Union[int, str],
           **which: str) -> Optional[Dict[str, Any]]:
    """One ledger object, or None if that ledger does not hold it."""
    try:
        result = ask_patiently(client, LedgerEntry(ledger_index=ledger_index, **which),
                               "lgrNotFound")
    except LookupError as error:
        if str(error) != "entryNotFound":
            raise
        return None
    if not result.get("validated"):
        raise LookupError("ledger not validated")
    return result["node"]


def credential_id_hex(subject: str, issuer: str, type_hex: str) -> str:
    """XLS-70 3.1.1: the ID of a Credential comes from its subject, issuer and type."""
    raw = (b"\x00D" + addresscodec.decode_classic_address(subject)
           + addresscodec.decode_classic_address(issuer) + bytes.fromhex(type_hex))
    return hashlib.sha512(raw).hexdigest()[:64].upper()


def credential_id(subject: str, issuer: str, kind: str) -> str:
    """The ledger ID of a credential. A payment that shows a credential names it by this."""
    return credential_id_hex(_address(subject), _address(issuer), _type_hex(kind))


def read_credential(client: JsonRpcClient, subject: str, issuer: str, kind: str,
                    ledger_index: Union[int, str] = "validated") -> Optional[Dict[str, Any]]:
    """A Credential object as the ledger holds it, or None. Reading is not checking."""
    return ledger_object(client, ledger_index, index=credential_id(subject, issuer, kind))


def read_did(client: JsonRpcClient, account: str,
             ledger_index: Union[int, str] = "validated") -> Optional[Dict[str, Any]]:
    """An account's DID object as the ledger holds it, or None."""
    return ledger_object(client, ledger_index, did=_address(account))


def public_fields(node: Dict[str, Any]) -> Dict[str, Any]:
    """
    Every field of a ledger object, the way any outsider can read it. The
    CredentialType, URI and Domain are turned from hex into text.
    """
    readable = {}
    for name, value in node.items():
        text = _text(value) if name in ("CredentialType", "URI", "Domain") else None
        readable[name] = value if text is None else text
    return readable


# --------------------------------------------------------------- credentials

def issue_credential(client: JsonRpcClient, issuer: Wallet, subject: str, kind: str,
                     expires: int, evidence: Union[str, bytes]) -> Dict[str, Any]:
    """
    An attester vouches for an account until `expires` (Ripple seconds).

    `evidence` is the root of a Packet that holds what the attester saw, such
    as the USDOT number and the policy. The packet stays off the ledger. The
    credential counts for nothing until the subject accepts it.
    """
    return send(client, CredentialCreate(
        account=issuer.address, subject=_address(subject), credential_type=_type_hex(kind),
        expiration=expires, uri=evidence_uri(evidence)), issuer)


def accept_credential(client: JsonRpcClient, subject: Wallet, issuer: str,
                      kind: str) -> Dict[str, Any]:
    """The subject accepts a credential. From here the subject carries its reserve."""
    return send(client, CredentialAccept(account=subject.address, issuer=_address(issuer),
                                         credential_type=_type_hex(kind)), subject)


def delete_credential(client: JsonRpcClient, wallet: Wallet, subject: str, issuer: str,
                      kind: str) -> Dict[str, Any]:
    """
    End a credential. The issuer does it to cancel, the subject to let go of
    it. Neither has to ask the other. Anyone may delete an expired one.
    """
    return send(client, CredentialDelete(account=wallet.address, subject=_address(subject),
                                         issuer=_address(issuer),
                                         credential_type=_type_hex(kind)), wallet)


def _credential_problem(node: Optional[Dict[str, Any]], subject: str, issuer: str, type_hex: str,
                        closed: int) -> Optional[str]:
    """Why the ledger itself would not count a credential at this close time. None if it would."""
    if node is None:
        return "no such credential"
    if (node.get("LedgerEntryType"), node.get("Subject"), node.get("Issuer"),
            node.get("CredentialType")) != ("Credential", subject, issuer, type_hex):
        return "the server returned some other object"
    if not node["Flags"] & LSF_ACCEPTED:
        return "issued, but not accepted by the account"
    if "Expiration" in node and closed > node["Expiration"]:
        return f"expired at {iso_time(node['Expiration'])}"
    return None


def _vouched_by(client: JsonRpcClient, subject: str, kind: str, issuer: str, moment: _Moment,
                before: Optional[int]) -> Verdict:
    """One issuer, one kind, one ledger."""
    type_hex = _type_hex(kind)
    node = ledger_object(client, moment.index, index=credential_id_hex(subject, issuer, type_hex))
    problem = _credential_problem(node, subject, issuer, type_hex, moment.closed)
    if problem is None and issuer == subject:
        problem = "an account cannot vouch for itself"
    if problem is None and "Expiration" not in node:
        problem = "it has no end date, and this type must have one"
    if problem is None and evidence_root(node) is None:
        problem = "its URI does not name the evidence behind it"
    if problem is None and before is not None and node["PreviousTxnLgrSeq"] >= before:
        problem = "accepted in the same ledger as the record, so nothing shows which came first"
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, "accepted and not expired", {
        "issuer": issuer, "id": node["index"], "evidence_root": evidence_root(node),
        "expires": iso_time(node["Expiration"]), "accepted_in_ledger": node["PreviousTxnLgrSeq"]})


def _same_role(role: str, kinds: Iterable[str]) -> None:
    """Raise ValueError if a kind says nothing about a company in this role."""
    if role not in ROLE_KINDS:
        raise ValueError(f"role must be one of {', '.join(ROLE_KINDS)}, not {role!r}")
    for kind in kinds:
        _type_hex(kind)
        if kind not in ROLE_KINDS[role]:
            raise ValueError(f"a {kind} credential does not vouch for a {role}")


def _check_kinds(client: JsonRpcClient, account: str, trusted: Mapping[str, Iterable[str]],
                 ledger_index: Union[int, str], before: Optional[int] = None) -> Verdict:
    """The work behind every check of credentials. It does not look at the evidence."""
    _address(account)
    lists = {}
    for kind, issuers in trusted.items():
        _type_hex(kind)
        if isinstance(issuers, str):
            raise ValueError("give the trusted issuers as a list, even if there is only one")
        lists[kind] = [_address(issuer) for issuer in issuers]
    if not lists:
        return Verdict(False, "no kind of credential was asked for")
    found = {}
    try:
        moment = moment_at(client, ledger_index)
        for kind, issuers in lists.items():
            reasons = []
            for issuer in issuers:
                vouched = _vouched_by(client, account, kind, issuer, moment, before)
                if vouched:
                    found[kind] = vouched.details
                    break
                reasons.append(f"{issuer}: {vouched.reason}")
            else:
                why = "; ".join(reasons) or "the list of trusted issuers is empty"
                return Verdict(False, f"no good {kind} credential in ledger {moment.index} ({why})")
    except LookupError as error:
        return Verdict(False, f"the ledger could not be read ({error})")
    return Verdict(True, f"vouched for by {', '.join(found)} as of {iso_time(moment.closed)}", {
        "carrier": account, "account": account, "ledger_index": moment.index,
        "as_of": iso_time(moment.closed), "credentials": found})


def check_credential(client: JsonRpcClient, carrier: str, kind: str, trusted: Iterable[str],
                     ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    Check that an issuer on your own list vouches for an account.

    It passes if one issuer in `trusted` has a credential of this kind for
    this account that exists, was accepted, has an end date that the ledger's
    clock has not passed, and names its evidence. `trusted` must come from
    you, never from the carrier: anyone can issue a credential of any type.

    details["credentials"][kind]["evidence_root"] is the root to check a
    disclosed field against, such as the USDOT number. Without that step a
    pass says "somebody we insure", not "the company on this booking".
    """
    return _check_kinds(client, carrier, {kind: trusted}, ledger_index)


def check_carrier(client: JsonRpcClient, carrier: str, trusted: Mapping[str, Iterable[str]],
                  ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    check_credential() for every kind in `trusted`, all in one ledger.

    `trusted` maps each kind to the issuers you accept for it, for example
    {"insurer": [a, b], "authority": [c]}. Every kind in it is required.

    The credentials can be about different companies: this does not compare
    them. check_company() does, from the fields the carrier shows you.
    """
    _same_role("carrier", trusted)
    return _check_kinds(client, carrier, trusted, ledger_index)


def _evidence_problem(kind: str, fields: Dict[str, Any], role: str, usdot: str,
                      docket: Optional[str]) -> Optional[str]:
    """Why the fields shown for one credential are not about this company. None if they are."""
    if usdot_number(fields.get("usdot")) is None:
        return f"the {kind} evidence shows no USDOT number"
    if usdot_number(fields["usdot"]) != usdot_number(usdot):
        return f"the {kind} evidence is about USDOT number {fields['usdot']}, not {usdot}"
    if kind in SHOWS_ROLE:
        if fields.get("role") not in ROLE_KINDS:
            return f"the {kind} evidence does not say whether it is about a carrier or a broker"
        if fields["role"] != role:
            return f"the {kind} evidence is about a {fields['role']}, not a {role}"
    if docket is not None and kind == AUTHORITY_KIND[role]:
        if _docket(fields.get("docket")) is None:
            return f"the booking names {docket}, and the {kind} evidence shows no docket number"
        if _docket(fields["docket"]) != _docket(docket):
            return f"the {kind} evidence is about {fields['docket']}, not {docket}"
    return None


def check_company(client: JsonRpcClient, account: str, role: str, usdot: str,
                  trusted: Mapping[str, Iterable[str]], shown: Mapping[str, Dict[str, Any]], *,
                  docket: Optional[str] = None, need: Iterable[str] = (),
                  ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    Check that an account is vouched for as the company on the booking.

    A broker runs it on a carrier with role "carrier". A carrier or a shipper
    runs it on a broker with role "broker". `trusted` is your own list of
    issuers for each kind, as in check_carrier(). Every kind in it is required,
    and ROLE_KINDS has the kinds that fit each role.

    `usdot` and `docket` come from the booking, not from the account. `shown`
    comes from the account: for each kind, disclose() of that packet's "usdot",
    of "role" too for the kinds in SHOWS_ROLE, and of "docket" for the
    authority. The USDOT number must match in every kind. A docket number, such
    as "MC 000000", is compared only if you name one, and only with the
    authority: one company can have one for each role. Leave it out for a
    company that has none. USDOT numbers are compared by their digits: letters
    after them, as in "0000000B", are ignored.

    `need` names more fields that the evidence of every kind must show, such
    as ("bound_by",): how the issuer tied this account to the company. The
    check refuses if one is missing or empty. It does not judge what it says.

    details["shown"] has every field that was shown, such as the amount of a
    bond. This check does not judge those. It does not ask FMCSA anything, and
    a pass does not say that the caller controls the account.
    """
    _same_role(role, trusted)
    if usdot_number(usdot) is None:
        raise ValueError(f"{usdot!r} is not a USDOT number, such as '0000000' or '0000000B'")
    if docket is not None and _docket(docket) is None:
        raise ValueError(f"{docket!r} is not a docket number, such as 'MC 000000'")
    if docket is not None and AUTHORITY_KIND[role] not in trusted:
        raise ValueError(f"a docket number is checked against the {AUTHORITY_KIND[role]} "
                         "credential, and that kind was not asked for")
    if isinstance(need, str):
        raise ValueError("give the needed fields as a list, even if there is only one")
    need = list(need)
    vouched = _check_kinds(client, account, trusted, ledger_index)
    if not vouched:
        return vouched
    fields_shown = {}
    for kind, found in vouched.details["credentials"].items():
        if not isinstance(shown, Mapping) or kind not in shown:
            return Verdict(False, f"nothing was shown of the evidence behind the {kind} credential")
        opened = verify_disclosure(found["evidence_root"], shown[kind])
        if not opened:
            return Verdict(False, f"the {kind} evidence was refused: {opened.reason}")
        problem = _evidence_problem(kind, opened.details["fields"], role, usdot, docket)
        if problem is not None:
            return Verdict(False, problem)
        for name in need:
            if opened.details["fields"].get(name) in (None, ""):
                return Verdict(False, f"the {kind} evidence shows no {name}")
        fields_shown[kind] = opened.details["fields"]
    named = f"USDOT number {usdot}" + (f" and {docket}" if docket is not None else "")
    return Verdict(True, f"{named}, as a {role}, {vouched.reason}",
                   dict(vouched.details, role=role, shown=fields_shown))


def verify_signed_record(client: JsonRpcClient, tx_hash: str, expected_root: Union[str, bytes],
                         carrier: str, trusted: Mapping[str, Iterable[str]], *,
                         expected_kind: str, expected_ref: str,
                         role: str = "carrier") -> Verdict:
    """
    Check that a carrier signed a record while it was vouched for.

    For a broker's signature, give the broker's account as `carrier` and
    role="broker", with the kinds that fit a broker.

    The stamp is checked first, and then the credentials as they stood in the
    stamp's own ledger, not as they are now. So a record signed before a
    credential was deleted still passes, and one signed after it does not.

    The record must be the carrier's own stamp. Another type of transaction
    with the same memo is refused. So is the stamp of a set of offline
    signatures: any account may send that one, whoever signed the set.

    For a Batch co-sign, pass the hash of the carrier's own inner stamp. A
    credential accepted in the same ledger as the stamp is refused, because
    the ledger's state does not show which of the two came first.
    """
    _address(carrier)
    _same_role(role, trusted)
    check_kind(expected_kind)
    if check_ref(expected_ref) is None:
        raise ValueError("name the ref you expect")
    signed = verify_stamp(client, tx_hash, expected_root, carrier, expected_kind=expected_kind,
                          expected_ref=expected_ref)
    if not signed:
        return Verdict(False, f"the record was refused: {signed.reason}")
    if signed.details["type"] != "AccountSet":
        return Verdict(False, f"the record was refused: a {signed.details['type']} is not a stamp")
    if "bundle" in signed.details["memo"]:
        return Verdict(False, "the record was refused: it stamps a set of offline signatures, "
                              f"and does not show that the {role} made one of them")
    stamped_in = signed.details["ledger_index"]
    vouched = _check_kinds(client, carrier, trusted, stamped_in, before=stamped_in)
    if not vouched:
        return Verdict(False, f"signed by the {role}, but {vouched.reason}")
    return Verdict(True, f"signed at {signed.details['close_time_iso']}, when the {role} was "
                         f"vouched for by {', '.join(trusted)}",
                   dict(vouched.details, signed_at=signed.details["close_time_iso"]))


# --------------------------------------------------------------------- gates

def _listed(accepted: Accepted) -> List[Credential]:
    return [Credential(issuer=_address(issuer), credential_type=_type_hex(kind))
            for issuer, kind in accepted]


def create_domain(client: JsonRpcClient, owner: Wallet, accepted: Accepted) -> Dict[str, Any]:
    """
    Make a Permissioned Domain from (issuer, kind) pairs, 1 to 10 of them.
    Any ONE of the credentials makes an account a member. Returns the
    receipt() facts plus `domain_id`.
    """
    result = send(client, PermissionedDomainSet(account=owner.address,
                                                accepted_credentials=_listed(accepted)), owner)
    made = [node["CreatedNode"]["LedgerIndex"] for node in result["meta"]["AffectedNodes"]
            if node.get("CreatedNode", {}).get("LedgerEntryType") == "PermissionedDomain"]
    return dict(receipt(result), domain_id=made[0])


def check_member(client: JsonRpcClient, account: str, domain_id: str, owner: str,
                 ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    Is this account a member of the domain right now. `owner` is the account
    you expect to run the domain, because that account decides who gets in.

    This is the ledger's own rule (XLS-80 3.1.2.2): one listed credential
    that is accepted and not expired. It is weaker than check_carrier(). It
    does not ask for every kind, for an end date or for evidence. The ledger's
    permissioned exchange also lets the owner in with no credential. This
    check does not.
    """
    _address(account)
    _address(owner)
    hex32(domain_id)
    try:
        moment = moment_at(client, ledger_index)
        domain = ledger_object(client, moment.index, index=domain_id)
        if domain is None or domain.get("LedgerEntryType") != "PermissionedDomain":
            return Verdict(False, f"there is no such domain in ledger {moment.index}")
        if domain["Owner"] != owner:
            return Verdict(False, f"the domain belongs to {domain['Owner']}, not to {owner}")
        for item in domain["AcceptedCredentials"]:
            issuer, type_hex = item["Credential"]["Issuer"], item["Credential"]["CredentialType"]
            node = ledger_object(client, moment.index,
                                 index=credential_id_hex(account, issuer, type_hex))
            if _credential_problem(node, account, issuer, type_hex, moment.closed) is None:
                name = _text(type_hex) or type_hex
                return Verdict(True, f"a member as of {iso_time(moment.closed)}, by {name}",
                               {"account": account, "domain_id": domain_id, "issuer": issuer,
                                "type": name, "ledger_index": moment.index})
    except LookupError as error:
        return Verdict(False, f"the ledger could not be read ({error})")
    return Verdict(False, f"not a member in ledger {moment.index}: none of the "
                          f"{len(domain['AcceptedCredentials'])} accepted credentials is good")


def require_credentials(client: JsonRpcClient, wallet: Wallet,
                        accepted: Accepted) -> List[Dict[str, Any]]:
    """
    Close an account to payments, except from senders that show exactly these
    credentials, 1 to 8 (issuer, kind) pairs. Two transactions, both returned:
    the list first and then the lock, so there is no moment with only a lock.

    It guards money coming IN. It does nothing for payments the account makes.
    """
    return [send(client, DepositPreauth(account=wallet.address,
                                        authorize_credentials=_listed(accepted)), wallet),
            send(client, AccountSet(account=wallet.address,
                                    set_flag=AccountSetAsfFlag.ASF_DEPOSIT_AUTH), wallet)]


class _ShowingPayment(Payment):
    """
    A Payment whose credentials are written under the ledger's own field name.
    xrpl-py 4.5.0 writes CredentialIds. The ledger's field is CredentialIDs,
    so xrpl-py cannot sign or send its own Payment(credential_ids=...).
    """

    def to_xrpl(self) -> Dict[str, Any]:
        tx = super().to_xrpl()
        if "CredentialIds" in tx:
            tx["CredentialIDs"] = tx.pop("CredentialIds")
        return tx

    @classmethod
    def of(cls, payment: Payment) -> "_ShowingPayment":
        return cls(**{field.name: getattr(payment, field.name)
                      for field in fields(payment) if field.init})


def pay_with_credentials(client: JsonRpcClient, sender: Wallet, destination: str, drops: int,
                         credential_ids: Iterable[str] = ()) -> Dict[str, Any]:
    """Send XRP and show credentials, by ID. The ledger never looks them up by itself."""
    network_of(client)
    payment = Payment(account=sender.address, destination=_address(destination),
                      amount=str(drops), credential_ids=list(credential_ids) or None)
    filled = retry_connection(lambda: autofill(payment, client))
    return send(client, _ShowingPayment.of(sign(_ShowingPayment.of(filled), sender)))


# ------------------------------------------------------------------- website

def _check_site(name: Any) -> str:
    """Return a bare lowercase host name, or raise ValueError. No https://, no slash, no port."""
    label = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
    if (not isinstance(name, str) or len(name) > 253
            or not re.fullmatch(label + r"(\." + label + r")+", name)):
        raise ValueError(f"{name!r} is not a bare lowercase host name, such as carrier.example")
    return name


def set_website(client: JsonRpcClient, wallet: Wallet, site: Optional[str]) -> Dict[str, Any]:
    """The account names its website in its Domain field. None takes the name off again."""
    domain = "" if site is None else _hex(_check_site(site)).lower()
    return send(client, AccountSet(account=wallet.address, domain=domain), wallet)


def toml_text(account: str, network: str, desc: str) -> str:
    """
    The file the website must serve, at https://SITE/.well-known/xrp-ledger.toml
    with the header Access-Control-Allow-Origin: *. `network` is "testnet" or
    "devnet". Without it, readers take the account to be on the main network.
    """
    if network not in NETWORKS:
        raise ValueError(f"network must be one of {', '.join(NETWORKS)}")
    if not re.fullmatch(r'[^"\\\x00-\x1f\x7f]*', desc):
        raise ValueError("desc must not hold a quote, a backslash or a control character")
    return (f'[[ACCOUNTS]]\naddress = "{_address(account)}"\n'
            f'network = "{network}"\ndesc = "{desc}"\n')


_COMMENT = r"[ \t]*(#[^\x00-\x08\x0a-\x1f\x7f]*)?"
_HEADER = re.compile(r"[ \t]*(\[\[?)[ \t]*([A-Za-z0-9_.-]+)[ \t]*(\]\]?)" + _COMMENT)
_PAIR = re.compile(r"[ \t]*([A-Za-z0-9_-]+)[ \t]*=[ \t]*"
                   r"(?:\"([^\"\\\x00-\x08\x0a-\x1f\x7f]*)\"|'([^'\x00-\x08\x0a-\x1f\x7f]*)'"
                   r"|(true|false|[+-]?[0-9][0-9A-Za-z_.:+-]*))" + _COMMENT)


def read_toml(text: str) -> Dict[str, List[Dict[str, str]]]:
    """
    Read a simple xrp-ledger.toml. Returns each section header as written,
    such as "[[ACCOUNTS]]", with the list of its tables.

    Python 3.9 has no TOML reader, so this is a small strict one. It knows
    sections, comments and one-line values. Anything else, such as an array,
    a backslash or a multi-line string, is a ValueError that names the line.
    Refusing beats guessing: a line read wrongly could put an address in a
    file that does not list it. Every value comes back as text.
    """
    if not isinstance(text, str):
        raise ValueError("the file must be given as text")
    tables: Dict[str, List[Dict[str, str]]] = {}
    current: Dict[str, str] = {}
    for number, line in enumerate(text.split("\n"), start=1):
        line = line[:-1] if line.endswith("\r") else line
        header, pair = _HEADER.fullmatch(line), _PAIR.fullmatch(line)
        if header:
            opened, name, closed = header.groups()[:3]
            if len(opened) != len(closed):
                raise ValueError(f"line {number}: the brackets do not match")
            if f"[{name}]" in tables or (opened == "[" and f"[[{name}]]" in tables):
                raise ValueError(f"line {number}: the section {name} appears twice")
            current = {}
            tables.setdefault(opened + name + closed, []).append(current)
        elif pair:
            key, *values = pair.groups()[:4]
            if key in current:
                raise ValueError(f"line {number}: {key} appears twice")
            current[key] = next(value for value in values if value is not None)
        elif not re.fullmatch(_COMMENT, line):
            raise ValueError(f"line {number} is not something this reader understands")
    return tables


def _file_problem(toml: str, account: str, network: str, closed: int) -> Optional[str]:
    """Why a site's file does not claim this account. None if it does."""
    try:
        tables = read_toml(toml)
        if "[ACCOUNTS]" in tables or "[[METADATA]]" in tables:
            raise ValueError("ACCOUNTS takes double brackets and METADATA single ones")
        expires = tables.get("[METADATA]", [{}])[0].get("expires")
        if expires is not None:
            moment = datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", expires))
            if moment.tzinfo is None:
                raise ValueError("expires has no time zone")
            if closed + RIPPLE_EPOCH >= moment.timestamp():
                return f"the site's file expired at {expires}"
    except ValueError as error:
        return f"the site's file cannot be read: {error}"
    listed = [entry for entry in tables.get("[[ACCOUNTS]]", []) if entry.get("address") == account]
    if not listed:
        return "the site's file does not list this account"
    if not any(entry.get("network") == network for entry in listed):
        return f"the site's file lists this account, but not for {network}"
    return None


def verify_website(client: JsonRpcClient, account: str, site: str, toml: str,
                   ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    Check the two-way link between an account and a website.

    `site` is the host you fetched the file from, over HTTPS, and `toml` is
    the text you got. This function fetches nothing. It passes only if the
    account's Domain field is exactly `site`, and the file lists the account
    under [[ACCOUNTS]] for this network and has not expired. Either half
    alone proves nothing: anyone can write any name in either place.

    A pass means one party controls the key and the site. It does not say
    which company that party is.
    """
    _address(account)
    _check_site(site)
    try:
        moment = moment_at(client, ledger_index)
        root = ledger_object(client, moment.index, account_root=account)
    except LookupError as error:
        return Verdict(False, f"the ledger could not be read ({error})")
    if root is None:
        return Verdict(False, f"there is no account {account} in ledger {moment.index}")
    if "Domain" not in root:
        return Verdict(False, "the account names no website")
    named = _text(root["Domain"])
    if named != site:
        return Verdict(False, f"the account names {named!r}, not {site!r}")
    problem = _file_problem(toml, account, network_of(client), moment.closed)
    if problem is not None:
        return Verdict(False, problem)
    return Verdict(True, f"{site} and the account name each other as of {iso_time(moment.closed)}",
                   {"account": account, "site": site, "ledger_index": moment.index})


# ------------------------------------------------------------------- profile

def _profile_url(site: str) -> str:
    return "https://" + _check_site(site) + PROFILE_PATH


def set_profile(client: JsonRpcClient, wallet: Wallet, site: str,
                profile: Dict[str, Any]) -> Dict[str, Any]:
    """
    Set the account's DID: a link to a public company profile on its website,
    and the hash of that profile. The hash has no salt, because the profile is
    meant to be public. Put nothing about a person in it.
    """
    return send(client, DIDSet(account=wallet.address, uri=_hex(_profile_url(site)),
                               data=digest(profile).upper()), wallet)


def delete_profile(client: JsonRpcClient, wallet: Wallet) -> Dict[str, Any]:
    """Delete the account's DID. Only the account itself can."""
    return send(client, DIDDelete(account=wallet.address), wallet)


def verify_profile(client: JsonRpcClient, account: str, site: str, profile: Dict[str, Any],
                   ledger_index: Union[int, str] = "validated") -> Verdict:
    """
    Check that the account's DID points to the profile on this site, and that
    `profile`, as you fetched it, is the one the DID names. The profile is the
    carrier's own word. A pass says it is unchanged, not that it is true.
    """
    _address(account)
    url = _profile_url(site)
    try:
        moment = moment_at(client, ledger_index)
        node = read_did(client, account, moment.index)
        profile_digest = digest(profile)
    except LookupError as error:
        return Verdict(False, f"the ledger could not be read ({error})")
    except ValueError as error:
        return Verdict(False, f"the profile cannot be hashed: {error}")
    if node is None:
        return Verdict(False, f"the account has no DID in ledger {moment.index}")
    if _text(node.get("URI")) != url:
        return Verdict(False, f"the DID points to {_text(node.get('URI'))!r}, not {url!r}")
    if str(node.get("Data", "")).lower() != profile_digest:
        return Verdict(False, "the profile is not the one the DID names")
    network_id = NETWORKS[network_of(client)]["network_id"]
    return Verdict(True, f"the DID names this profile as of {iso_time(moment.closed)}",
                   {"did": f"did:xrpl:{network_id}:{account}", "url": url,
                    "ledger_index": moment.index})
