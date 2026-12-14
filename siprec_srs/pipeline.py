"""
What happens to a finished SIPREC session: tenant, vCon, then deliver or hold.

    session -> identifiers (metadata.identifiers)
            -> tenant + lawful basis (tenancy.decide)
            -> vCon (VConConverter, with that basis)
            -> lawful_basis attachment present?  yes -> sign, store, webhooks
                                                  no  -> quarantine

The SRS never emits a vCon without a lawful_basis attachment and never
invents one. A quarantined vCon is built without any basis, with audio
inline, and is written only to `quarantine.path`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from .config import Config, LawfulBasisConfig, MediaConfig
from .signing import Signer, SigningError
from .source_metadata import apply_to_participants, extract_identifiers
from .storage_handler import StorageHandler
from .tenancy import (
    Quarantine,
    TenantDecision,
    decide,
    has_lawful_basis,
    safe_component,
)
from .vcon_converter import VConConverter
from .webhook_delivery import WebhookDelivery

logger = logging.getLogger(__name__)


def session_data_from(session, **extra: Any) -> Dict[str, Any]:
    """The converter's view of a finished SIPRECSession."""
    data = {
        'session_id': session.session_id,
        'call_id': session.call_id,
        'recording_session_id': session.recording_session_id,
        'participants': session.participants,
        'vendor_extension': getattr(session, 'vendor_extension', {}),
        'stream_labels': getattr(session, 'stream_labels', {}),
        'rs_keys': getattr(session, 'rs_keys', {}),
        'start_time': session.start_time,
        'end_time': session.end_time,
        'media_streams': session.media_streams,
        'remote_uri': session.remote_uri,
        'local_uri': session.local_uri,
        'raw_offer_sdp': getattr(session, 'raw_offer_sdp', ''),
        'raw_answer_sdp': getattr(session, 'raw_answer_sdp', ''),
        'raw_rs_metadata': getattr(session, 'raw_rs_metadata', ''),
    }
    data.update(extra)
    return data


@dataclass
class PipelineResult:
    status: str                      # "delivered" | "quarantined" | "failed"
    decision: Optional[TenantDecision] = None
    path: Optional[str] = None
    vcon: Optional[Dict[str, Any]] = None
    identifiers: Dict[str, str] = field(default_factory=dict)
    webhook: Optional[Dict[str, Any]] = None


class SessionPipeline:
    def __init__(self, config: Config, converter: VConConverter,
                 storage: StorageHandler, webhooks: WebhookDelivery,
                 signer: Optional[Signer] = None,
                 quarantine: Optional[Quarantine] = None):
        self.config = config
        self.converter = converter
        # Quarantined vCons keep their audio inline: nothing about a call
        # that may not be delivered is published to an external store.
        self.quarantine_converter = VConConverter(
            lawful_basis_config=LawfulBasisConfig(enabled=False),
            media_config=MediaConfig(),
            transcription_provider=converter.transcription_provider,
        )
        self.storage = storage
        self.webhooks = webhooks
        self.signer = signer
        self.quarantine = quarantine or Quarantine(config.quarantine.path)

    async def handle(self, session) -> PipelineResult:
        sid, call_id = session.session_id, session.call_id
        logger.info("Processing completed SIPREC session: %s", sid)
        identifiers = extract_identifiers(
            self.config.metadata, getattr(session, 'vendor_extension', {}) or {},
            getattr(session, 'invite_headers', {}) or {})
        calling = apply_to_participants(self.config.metadata, session.participants,
                                        identifiers)
        decision = decide(self.config, identifiers)
        data = session_data_from(
            session, identifiers=identifiers, tenant_id=decision.tenant_id,
            source_name=self.config.metadata.source_name,
            calling_participant_id=calling)

        if decision.deliver:
            vcon = self.converter.convert_session_to_vcon(
                data, session, lawful_basis_config=decision.lawful_basis)
            if vcon is not None and not has_lawful_basis(vcon.vcon_dict):
                # Fail closed: a configured basis that did not make it onto
                # the vCon (e.g. an invalid value) is not delivered.
                decision = TenantDecision(
                    False, "lawful_basis attachment missing after conversion",
                    tenant=decision.tenant, tenant_key=decision.tenant_key)
                vcon = None
        else:
            vcon = None
        if not decision.deliver:
            vcon = self.quarantine_converter.convert_session_to_vcon(
                data, session, lawful_basis_config=LawfulBasisConfig(enabled=False))
        if vcon is None:
            logger.error("Failed to convert session %s to vCon", sid)
            return PipelineResult("failed", decision, identifiers=identifiers)

        if not decision.deliver:
            path = self.quarantine.write(vcon.vcon_dict, decision, sid, call_id,
                                         identifiers)
            if path:
                self._cleanup(session)
            return PipelineResult("quarantined" if path else "failed", decision,
                                  path, vcon.vcon_dict, identifiers)

        if self.signer is not None:
            try:
                self.signer.sign(vcon)
            except SigningError as e:
                logger.error("Signing failed for session %s: %s", sid, e)
                return PipelineResult("failed", decision, identifiers=identifiers)

        subdir = safe_component(decision.tenant_id) if decision.tenant_id else None
        path = self.storage.save_vcon(vcon, sid, call_id, subdir=subdir)
        if not path:
            logger.error("Failed to save vCon for session %s", sid)
            return PipelineResult("failed", decision, identifiers=identifiers)
        logger.info("Saved vCon to: %s", path)

        webhook = None
        if self.config.webhooks.enabled:
            webhook = await self.webhooks.deliver_vcon(
                vcon, sid, call_id,
                endpoints=decision.tenant.webhook_endpoints if decision.tenant else None,
                tenant_id=decision.tenant_id)
            logger.info("Webhook delivery result: %s", webhook)

        self._cleanup(session)
        return PipelineResult("delivered", decision, path, vcon.vcon_dict,
                              identifiers, webhook)

    def _cleanup(self, session) -> None:
        if not self.config.storage.cleanup_temp_files:
            return
        try:
            for path in session.get_audio_files().values():
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError as e:
                    logger.warning("Could not clean up %s: %s", path, e)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Error cleaning up temp files: %s", e)
