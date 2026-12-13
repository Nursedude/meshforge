"""MeshCore contact resolution for an addressed DM — BYTE-IDENTICAL in
MeshForge and MeshAnchor (``scripts/parity_check.py`` BYTE_IDENTICAL in
MeshForge): one resolver for every ``@contact`` / DM send path in both
repos, so the two bridges cannot address a contact two ways.

Rules the operator agreed 2026-12-12 (MeshAnchor grilling Q1–Q14, plan
``.claude/plans/bic2_ma_1c_contact_resolution_2026_12_12.md`` in
MeshAnchor; Q8 = the MeshForge port). Consumers: the DM send path
(:func:`resolve`) and MeshAnchor's allowlist capture
(:func:`capture_matches`).

Why it exists: the old matcher (both repos) took ``address in pk_hex`` — a
substring anywhere in the key, no minimum, first match wins. A short or
typo'd query could DM the wrong contact, whose radio then ACKs: a
true-looking "delivered" for a message the addressed person never got.

- hex: a PREFIX of the pubkey, case-insensitive, >= HEX_MIN chars (Q1)
- names: NFKC + casefold + strip on both sides; emoji significant (Q2)
- one exact name wins; else name-prefix (>= NAME_PREFIX_MIN) ∪ hex-prefix;
  one distinct contact matches, several are AMBIGUOUS — refused, never a
  guess (Q3, Q9, Q10)
- capture: exact name or hex prefix only — a config entry never stores a
  contact by name prefix (Q6)

Pure and stdlib-only: no I/O, no handler state, no app imports. How a
match is NAMED in a mesh notice is app-specific (MeshAnchor:
``meshcore_contact_notice``).
"""
from __future__ import annotations

import string
import unicodedata
from typing import Any, Iterable, NamedTuple, Optional, Tuple

HEX_MIN = 6
NAME_PREFIX_MIN = 2
ID_HEX = 8

_HEX = frozenset(string.hexdigits.lower())


class Candidate(NamedTuple):
    name: str
    pk8: str


class Resolution(NamedTuple):
    kind: str                       # "match" | "ambiguous" | "none"
    contact: Any                    # the contact on "match", else None
    candidates: Tuple[Candidate, ...]   # sorted; () on "none"


def contact_fields(contact: Any) -> Tuple[str, str]:
    """(adv_name, lowercase pubkey hex) of a dict or object contact; a
    missing field is ``""``, never None."""
    if isinstance(contact, dict):
        pk = contact.get("public_key")
        name = contact.get("adv_name")
    else:
        pk = getattr(contact, "public_key", None)
        name = getattr(contact, "adv_name", None)
    if isinstance(pk, (bytes, bytearray)):
        pk_hex = bytes(pk).hex()
    else:
        pk_hex = "" if pk is None else str(pk).strip().lower()
    return ("" if name is None else str(name)), pk_hex


def norm_name(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value)).casefold().strip()


def hex_query(value: Any) -> Optional[str]:
    """The query as a lowercase hex prefix, or None when it is not one."""
    q = str(value).strip().lower()
    if len(q) >= HEX_MIN and all(ch in _HEX for ch in q):
        return q
    return None


def is_short_hex(value: Any) -> bool:
    """All hex but under HEX_MIN: never a key address (review r1 #2/#3) —
    the sender / the config author is TOLD the rule, never a bare miss."""
    q = str(value).strip().lower()
    return 0 < len(q) < HEX_MIN and all(ch in _HEX for ch in q)


def _identity(contact: Any, pk_hex: str) -> Any:
    return pk_hex if pk_hex else id(contact)


def _candidates(found: Iterable[Tuple[Any, str, str]]) -> Tuple[Candidate, ...]:
    return tuple(sorted(
        (Candidate(name, pk[:ID_HEX]) for _c, name, pk in found),
        key=lambda c: (norm_name(c.name), c.pk8)))


def _distinct(found):
    seen, out = set(), []
    for c, name, pk in found:
        key = _identity(c, pk)
        if key not in seen:
            seen.add(key)
            out.append((c, name, pk))
    return out


def resolve(contacts: Optional[Iterable[Any]], query: Any, *,
            name_prefix: bool = True) -> Resolution:
    """Resolve an ``@query`` against the radio's contact list (Q3).

    ``name_prefix=False`` is STRICT mode, for a destination that is an
    address (MeshForge's bridged / queued / oracle DM send path) rather than
    something a person typed and can correct after a refusal (2026-12-12
    review): a hex query of >= HEX_MIN is a KEY address matched by key
    prefix ONLY (a contact named like the key never wins — Fable r2); any
    other query needs the exact name; never a name prefix. Ambiguity is
    refused in both modes. Default mode keeps the agreed Q3 order (exact
    name first)."""
    q = norm_name(query)
    if not contacts or not q:
        return Resolution("none", None, ())
    fields = [(c, *contact_fields(c)) for c in contacts]
    if not name_prefix and hex_query(query) is not None:
        # STRICT + hex: a KEY address — names are never consulted, so a
        # contact NAMED like someone's key cannot take the DM (Fable 12-12)
        hq = hex_query(query)
        keyed = _distinct([f for f in fields if f[2].startswith(hq)])
        if len(keyed) == 1:
            return Resolution("match", keyed[0][0], _candidates(keyed))
        if len(keyed) > 1:
            return Resolution("ambiguous", None, _candidates(keyed))
        return Resolution("none", None, ())
    exact = _distinct([f for f in fields if f[1] and norm_name(f[1]) == q])
    if len(exact) == 1:
        return Resolution("match", exact[0][0], _candidates(exact))
    if len(exact) > 1:
        return Resolution("ambiguous", None, _candidates(exact))
    hq = hex_query(query)
    pool = []
    for f in fields:
        _c, name, pk = f
        by_name = (name_prefix and len(q) >= NAME_PREFIX_MIN and name
                   and norm_name(name).startswith(q))
        by_hex = hq is not None and pk.startswith(hq)
        if by_name or by_hex:
            pool.append(f)
    pool = _distinct(pool)
    if len(pool) == 1:
        return Resolution("match", pool[0][0], _candidates(pool))
    if len(pool) > 1:
        return Resolution("ambiguous", None, _candidates(pool))
    return Resolution("none", None, ())


def capture_matches(contact: Any, entry: Any) -> bool:
    """Does this pending contact satisfy one allowlist entry (Q6)? Exact
    normalised name, or a pubkey prefix of >= HEX_MIN hex — never a name
    prefix."""
    e = norm_name(entry)
    if not e:
        return False
    name, pk = contact_fields(contact)
    if name and norm_name(name) == e:
        return True
    hq = hex_query(entry)
    return bool(hq and pk.startswith(hq))
