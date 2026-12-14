"""
Identifiers from a SIPREC source's vendor metadata and INVITE headers.

RFC 7865 metadata says who was on the call. What a hosted platform needs on
top (which account the call belongs to, which user triggered the recording,
which logical call a transfer segment is part of) arrives in a vendor
extension block or a SIP header, under names that differ per source. Config
says where each value lives (`metadata.identifiers`); this module reads them
out and applies the ones that describe parties.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Mapping, Optional

from .config import MetadataConfig
from .siprec_parser import _to_e164

logger = logging.getLogger(__name__)

# INVITE headers never kept on a session: credentials, and nothing else that
# a vCon or a log should carry.
_SECRET_HEADERS = {"authorization", "proxy-authorization"}


def keep_headers(headers) -> Dict[str, str]:
    """First value of each INVITE header, lower-cased names, secrets dropped."""
    out: Dict[str, str] = {}
    for name, value in headers:
        key = name.lower()
        if key in _SECRET_HEADERS or key in out:
            continue
        out[key] = value
    return out


def _find(node: Any, name: str) -> Optional[Any]:
    """Depth-first search of the parsed extension for an element `name`."""
    if isinstance(node, list):
        for item in node:
            found = _find(item, name)
            if found is not None:
                return found
        return None
    if not isinstance(node, dict):
        return None
    if name in node:
        return node[name]
    for key, value in node.items():
        if key.startswith("_"):
            continue
        found = _find(value, name)
        if found is not None:
            return found
    return None


def _walk(node: Any, path: List[str]) -> Optional[Any]:
    for part in path:
        if isinstance(node, list):
            node = node[0] if node else None
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _scalar(value: Any) -> Optional[str]:
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("_text")
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def extract_identifiers(cfg: MetadataConfig, vendor: Mapping[str, Any],
                        headers: Mapping[str, str]) -> Dict[str, str]:
    """{identifier name: value} for every configured identifier found.

    An identifier that is absent is left out, never filled with a guess.
    """
    out: Dict[str, str] = {}
    for name, source in (cfg.identifiers or {}).items():
        kind, _, where = source.partition(":")
        value: Optional[str] = None
        if kind == "ext":
            parts = where.split(".")
            raw = _find(vendor, parts[0]) if len(parts) == 1 else _walk(vendor, parts)
            value = _scalar(raw)
        elif kind == "header":
            value = (headers.get(where.lower()) or "").strip() or None
        if value is not None:
            out[name] = value
    return out


def _user_part(uri: str) -> str:
    user = re.sub(r"^(sips?|tel):", "", uri or "", flags=re.IGNORECASE)
    return user.split("@", 1)[0].split(";", 1)[0]


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def apply_to_participants(cfg: MetadataConfig, participants: List[Dict[str, Any]],
                          identifiers: Mapping[str, str]) -> Optional[str]:
    """Fold identifier values onto parties; return the calling participant id.

    * `tel_e164`: a `tel` that is a NANP number becomes E.164. An AOR such
      as `sip:3615550123@10.0.0.31` carries the number on a private host;
      the number is what search should see.
    * `calling_party`: the participant whose AOR user part (or tel) matches
      the calling number is the caller. Exactly one match is required; with
      none or several, no caller is named.
    """
    if cfg.tel_e164:
        for p in participants:
            if p.get("tel"):
                p["tel"] = _to_e164(p["tel"])

    calling = identifiers.get(cfg.calling_party) if cfg.calling_party else None
    if not calling:
        return None
    want = _digits(_to_e164(calling))
    matches = [
        p for p in participants
        if want and want in (_digits(_to_e164(_user_part(p.get("uri", "")))),
                             _digits(_to_e164(p.get("tel", ""))))
    ]
    if len(matches) != 1:
        if matches:
            logger.warning("calling party %s matches %d participants; not naming one",
                           calling, len(matches))
        return None
    caller = matches[0]
    if not caller.get("tel"):
        caller["tel"] = _to_e164(calling) if cfg.tel_e164 else calling
    return caller.get("id")
