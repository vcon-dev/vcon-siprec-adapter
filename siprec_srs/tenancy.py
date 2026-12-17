"""
Tenant resolution and quarantine for finished SIPREC sessions.

One SRS can serve every account of a hosted platform; the tenant is read from
the call's own metadata (`tenants.key`, an identifier from
`metadata.identifiers`) and looked up in `tenants.map`. A call is delivered
only when a lawful basis applies to it:

* tenancy on: the tenant's own `lawful_basis` from the map;
* tenancy off: the global `lawful_basis` section.

Everything else is quarantined: written locally with its reason, never
stored with the delivered vCons and never sent to a webhook. No default
tenant exists and no basis is ever filled in.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .config import Config, LawfulBasisConfig, TenantEntry
from .sip_auth import SourceAllowlist

logger = logging.getLogger(__name__)


@dataclass
class TenantDecision:
    deliver: bool
    reason: str
    tenant: Optional[TenantEntry] = None
    tenant_key: Optional[str] = None
    lawful_basis: Optional[LawfulBasisConfig] = None

    @property
    def tenant_id(self) -> Optional[str]:
        return self.tenant.tenant_id if self.tenant else None


def _basis_usable(lb: Optional[LawfulBasisConfig]) -> bool:
    return bool(lb and lb.enabled and lb.lawful_basis)


def _from(entry: TenantEntry, source_ip: Optional[str]) -> bool:
    """True when the entry may be used for a call from `source_ip`."""
    return not entry.sources or SourceAllowlist(entry.sources).allows(source_ip)


def decide(config: Config, identifiers: Mapping[str, str],
           source_ip: Optional[str] = None) -> TenantDecision:
    """Which tenant and lawful basis apply, or why the call is quarantined.

    `source_ip` is the address the call's INVITE came from. It matters only
    for map entries that list `sources`: such an entry is used for a call
    that carries no tenant key and comes from one of them, and never for a
    call from anywhere else. Without `sources` anywhere in the map the
    result is the same as matching by key alone.
    """
    tenancy = config.tenants
    if not tenancy.enabled:
        if _basis_usable(config.lawful_basis):
            return TenantDecision(True, "global lawful basis",
                                  lawful_basis=config.lawful_basis)
        return TenantDecision(False, "no lawful basis configured")

    key = identifiers.get(tenancy.key or "")
    if key:
        entry = tenancy.map.get(key)
        if entry is None:
            return TenantDecision(False, "unknown tenant", tenant_key=key)
        if not _from(entry, source_ip):
            return TenantDecision(False, "tenant not allowed from this source",
                                  tenant_key=key)
    else:
        # No tenant key in the metadata: only an entry tied to this source
        # can apply. Never a default, never a guess between several.
        matches = [(k, e) for k, e in tenancy.map.items()
                   if e.sources and source_ip and _from(e, source_ip)]
        if not matches:
            return TenantDecision(
                False, f"tenant key {tenancy.key!r} missing from metadata")
        if len(matches) > 1:
            return TenantDecision(False, "source matches several tenants")
        key, entry = matches[0]
    if not entry.active:
        return TenantDecision(False, "tenant inactive", tenant=entry, tenant_key=key)
    if not _basis_usable(entry.lawful_basis):
        return TenantDecision(False, "tenant has no lawful basis",
                              tenant=entry, tenant_key=key)
    return TenantDecision(True, "tenant", tenant=entry, tenant_key=key,
                          lawful_basis=entry.lawful_basis)


def has_lawful_basis(vcon_dict: Mapping[str, Any]) -> bool:
    """True when the vCon carries a lawful_basis attachment (purpose or type)."""
    return any(
        isinstance(a, dict) and "lawful_basis" in (a.get("purpose"), a.get("type"))
        for a in vcon_dict.get("attachments") or []
    )


def safe_component(value: str) -> str:
    """A tenant id as one safe path component."""
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", value or "").strip("._")
    return clean or "_"


class Quarantine:
    """Writes vCons that must not be delivered, with a reason sidecar."""

    def __init__(self, path: str):
        self.path = Path(path)
        self.count = 0
        self.reasons: Dict[str, int] = {}

    def write(self, vcon_dict: Mapping[str, Any], decision: TenantDecision,
              session_id: str, call_id: str,
              identifiers: Mapping[str, str]) -> Optional[str]:
        self.path.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base = self.path / f"{stamp}_{safe_component(session_id)}"
        try:
            base.with_suffix(".vcon.json").write_text(json.dumps(vcon_dict))
            base.with_suffix(".reason.json").write_text(json.dumps({
                "reason": decision.reason,
                "tenant_key": decision.tenant_key,
                "tenant_id": decision.tenant_id,
                "session_id": session_id,
                "call_id": call_id,
                "identifiers": dict(identifiers),
                "quarantined_at": datetime.now(timezone.utc).isoformat(),
            }, indent=2))
        except OSError as e:
            logger.error("Quarantine write failed for session %s: %s", session_id, e)
            return None
        self.count += 1
        self.reasons[decision.reason] = self.reasons.get(decision.reason, 0) + 1
        logger.warning("Quarantined session %s (call_id=%s): %s%s", session_id,
                       call_id, decision.reason,
                       f" [{decision.tenant_key}]" if decision.tenant_key else "")
        return str(base.with_suffix(".vcon.json"))
