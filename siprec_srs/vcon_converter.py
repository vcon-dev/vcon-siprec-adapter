"""
vCon converter that maps SIPREC data to vCon format.
"""

import logging
import base64
import hashlib
import json
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime, timezone
from pathlib import Path
from vcon import Vcon
from vcon.event import Event
from vcon.party import Party
from vcon.session import Session
from .siprec_parser import (
    enrich_participants_from_vendor,
    find_calling_participant_id,
)
from vcon.dialog import Dialog
from .rtp_handler import RTPHandler
from .config import LawfulBasisConfig, MediaConfig
from .media_publisher import (
    AudioPublisher,
    PublishingError,
    create_audio_publisher,
)
from .transcription import (
    NoopTranscriptionProvider,
    TranscriptionProvider,
    add_transcription_analysis,
)
from .vcon_extensions import (
    add_lawful_basis_attachment,
    add_sip_message_trace,
    annotate_dialog_with_sip,
)
from .srtp import redact_sdes_keys

logger = logging.getLogger(__name__)

# draft-ietf-vcon-vcon-core-05
SYNTAX_VERSION = "0.5.0"


def public_media_streams(streams: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """`media_streams` with SDES key material removed, for writing to a vCon.

    The parsed offer keeps every `a=crypto` key (`crypto`) and the answer key
    we generated (`srtp_answer`) so the recorder can decrypt. Neither may
    reach the vCon. The suite names are kept; they say how the leg was
    protected without saying how to decrypt it.
    """
    out = []
    for stream in streams or []:
        clean = {k: v for k, v in stream.items()
                 if k not in ("crypto", "srtp_answer")}
        if stream.get("crypto"):
            clean["crypto_suites"] = [c.get("suite") for c in stream["crypto"]]
        if stream.get("srtp_answer"):
            clean["srtp_suite"] = stream["srtp_answer"][1]
        out.append(clean)
    return out


class VConConverter:
    """Converts SIPREC sessions to vCon format."""
    
    def __init__(
        self,
        lawful_basis_config: Optional[LawfulBasisConfig] = None,
        media_config: Optional[MediaConfig] = None,
        transcription_provider: Optional[TranscriptionProvider] = None,
        audio_publisher: Optional[AudioPublisher] = None,
    ):
        self.lawful_basis_config = lawful_basis_config or LawfulBasisConfig()
        self.media_config = media_config or MediaConfig()
        self.audio_publisher = audio_publisher
        if (
            self.media_config.mode == "external"
            and self.audio_publisher is None
        ):
            self.audio_publisher = create_audio_publisher(self.media_config)
        self.transcription_provider: TranscriptionProvider = (
            transcription_provider or NoopTranscriptionProvider()
        )

    def convert_session_to_vcon(self, session_data: Dict[str, Any],
                               rtp_handler: RTPHandler,
                               lawful_basis_config: Optional[LawfulBasisConfig] = None,
                               ) -> Optional[Vcon]:
        """Convert a SIPREC session to vCon format.

        `lawful_basis_config` overrides the converter's own for this call
        (a tenant's basis from the tenant map). Optional session_data keys
        from source metadata: `identifiers`, `tenant_id`, `source_name`,
        `calling_participant_id`.
        """
        return self.convert_segments_to_vcon([(session_data, rtp_handler)],
                                             lawful_basis_config)

    def convert_segments_to_vcon(self, segments: List[Tuple[Dict[str, Any], RTPHandler]],
                                 lawful_basis_config: Optional[LawfulBasisConfig] = None,
                                 ) -> Optional[Vcon]:
        """Convert one or more SIPREC sessions of one logical call to a vCon.

        Each SIPREC session (a transfer segment) becomes its own core-05
        Session Object, in order, holding that segment's recording Dialogs,
        Events and attachments, with its own `session_id` (Recording-Session
        id, SIP Call-ID). Session k > 0 references session k-1 as its
        `precursor`. Parties are merged across segments by identity (uuid,
        then AOR, then tel), so a caller who stays on through a transfer is
        one party. The lawful_basis attachment covers every Session.
        """
        try:
            vcon = Vcon.build_new()
            # core-05 syntax version. Set explicitly so the output does not
            # depend on what the installed library defaults to.
            vcon.vcon_dict["vcon"] = SYNTAX_VERSION
            party_keys: Dict[str, int] = {}

            for k, (session_data, rtp_handler) in enumerate(segments):
                rs_keys = session_data.get('rs_keys') or {}
                vendor = session_data.get('vendor_extension') or {}
                participants = enrich_participants_from_vendor(
                    session_data.get('participants', []) or [], vendor,
                )
                party_map = self._merge_participants(vcon, participants, party_keys)

                # One SIPREC recording session is one core-05 Session Object.
                # Created before any attachment so that attachments can name it.
                session_index = self._add_session(
                    vcon, session_data, participants, vendor, party_map,
                    precursor=k - 1 if k else None)

                # Tags attachment built directly: core-05 section 4.6 needs
                # `party` plus `dialog` or `session` (Vcon.add_tag scopes to
                # every Session), and the speckit Tags Convention prescribes a
                # JSON-stringified object body (the lib emits "key:value").
                # group_id / groupSeq are tagged, not just buried in metadata:
                # without a segment join, a transfer arrives as several vCons,
                # and the group is the only way to find the siblings.
                self._add_tags_attachment(vcon, {
                    "source": "siprec",
                    "call_id": session_data.get('call_id', ''),
                    "recording_session_id": session_data.get('recording_session_id', ''),
                    "session_id": session_data.get('session_id', ''),
                    "rs_group_id": rs_keys.get('group_id', ''),
                    "rs_session_id": rs_keys.get('session_id', ''),
                    "group_seq": str(vendor.get('groupSeq', '')),
                    "by_action": str(vendor.get('byAction', '')),
                    "xferred_group_id": str(vendor.get('xferredGroupID', '')),
                    "conversion_timestamp": datetime.now(timezone.utc).isoformat(),
                }, start=session_data.get('start_time'), session_index=session_index)

                dialogs = self._add_audio_dialogs(vcon, session_data, rtp_handler,
                                                  session_index, party_map)
                self._add_participant_events(vcon, participants, session_index, party_map)
                self._add_session_metadata_attachment(vcon, session_data, session_index)
                self._add_identifiers_attachment(vcon, session_data, session_index)
                self._add_sip_signaling(vcon, session_data, session_index, dialogs)

            self._add_lawful_basis(
                vcon, segments[0][0], lawful_basis_config or self.lawful_basis_config,
                session_index=0 if len(segments) == 1 else list(range(len(segments))))

            self._strip_default_empty_fields(vcon)

            # Spec compliance is enforced by the test suite against the
            # vendored Appendix C schema; this method does not gate output on
            # the lib's validator.
            logger.info("Successfully converted %s to vCon",
                        ", ".join(str(sd.get('session_id')) for sd, _ in segments))
            return vcon

        except Exception as e:
            logger.error(f"Error converting session to vCon: {e}")
            return None

    @staticmethod
    def _party_key(participant: Dict[str, Any]) -> Optional[str]:
        """Identity for merging parties across segments, or None (no merge)."""
        for field_name in ('uuid', 'uri', 'tel'):
            value = participant.get(field_name)
            if value:
                return f"{field_name}:{str(value).lower()}"
        return None

    def _merge_participants(self, vcon: Vcon, participants: List[Dict[str, Any]],
                            party_keys: Dict[str, int]) -> List[int]:
        """Add new parties; return {segment position -> vCon party index}.

        Merging is across segments only: two participants of the same
        segment stay two parties even if they share an identity, exactly as
        a single-segment vCon always had them.
        """
        party_map: List[int] = []
        used: set = set()
        for participant in participants:
            key = self._party_key(participant)
            if key is not None and key in party_keys and party_keys[key] not in used:
                party_map.append(party_keys[key])
                used.add(party_keys[key])
                continue
            index = len(vcon.vcon_dict.get("parties", []))
            self._add_participants(vcon, [participant])
            if key is not None:
                party_keys.setdefault(key, index)
            party_map.append(index)
            used.add(index)
        return party_map

    def _add_participants(self, vcon: Vcon, participants: List[Dict[str, Any]]):
        """Add participants to the vCon.

        Core Party fields (core-05: name, tel, mailto, sip, did, uuid) are
        passed to the constructor. The SIP AOR is a core `sip` field, not a
        `meta` hint (partner feedback, 2026-09-06); the NetSapiens subscriber id is a
        core `did`, and its derived stable id a core `uuid`. Only the genuinely
        non-spec hints (role, domain, internal id) remain in `party.meta`, which
        is an extension-only field.
        """
        try:
            for participant in participants:
                party = Party(
                    name=participant.get('name', '') or None,
                    tel=participant.get('tel', '') or None,
                    mailto=participant.get('mailto', '') or None,
                    sip=participant.get('uri', '') or None,
                    did=participant.get('did', '') or None,
                    uuid=participant.get('uuid', '') or None,
                )

                meta = {}
                for key in ('role', 'domain', 'id'):
                    if participant.get(key):
                        meta[key] = participant[key]
                if meta:
                    party.meta = meta

                vcon.add_party(party)

        except Exception as e:
            logger.error(f"Error adding participants: {e}")
    
    @staticmethod
    def _duration_seconds(start: Optional[str], end: Optional[str]) -> Optional[float]:
        """Seconds between two ISO 8601 strings, or None if either is unusable."""
        if not start or not end:
            return None
        try:
            t0 = datetime.fromisoformat(str(start).replace('Z', '+00:00'))
            t1 = datetime.fromisoformat(str(end).replace('Z', '+00:00'))
            if (t0.tzinfo is None) != (t1.tzinfo is None):
                return None
            seconds = (t1 - t0).total_seconds()
        except (TypeError, ValueError):
            return None
        return seconds if seconds >= 0 else None

    def _add_session(self, vcon: Vcon, session_data: Dict[str, Any],
                     participants: List[Dict[str, Any]],
                     vendor: Dict[str, Any],
                     party_map: Optional[List[int]] = None,
                     precursor: Optional[int] = None) -> int:
        """Add the Session Object for this SIPREC recording session.

        * `parties` are the receivers: every participant of the recorded call.
        * `originator` is set only when the SRC says who placed the call
          (vendor `callingParty`) and that party is not first in `parties`.
          Otherwise the first party stays the implied originator; none is
          guessed.
        * `session_id` carries `{local: Recording-Session-ID, remote: SIP
          Call-ID}` (RFC 7989 section 5). It applies to every Dialog here,
          because every Dialog is a stream of this one session, so it lives on
          the Session and not on the Dialogs.
        """
        party_indices = list(party_map) if party_map is not None \
            else list(range(len(participants)))
        originator = None
        # The caller named by source metadata (metadata.calling_party), else
        # a NetSapiens-style vendor callingParty node.
        calling = session_data.get('calling_participant_id') or \
            find_calling_participant_id(session_data.get('vendor_extension') or vendor)
        if calling:
            for i, p in enumerate(participants):
                if p.get('id') == calling:
                    idx = party_indices[i]
                    originator = idx if idx != party_indices[0] else None
                    break

        recording_session_id = session_data.get('recording_session_id') or ''
        call_id = session_data.get('call_id') or ''
        session_id = None
        if recording_session_id and call_id:
            session_id = {"local": recording_session_id, "remote": call_id}

        start = session_data.get('start_time') or None
        return vcon.add_session(Session(
            start=start,
            duration=self._duration_seconds(start, session_data.get('end_time')),
            parties=party_indices or None,
            originator=originator,
            session_id=session_id,
            # A transfer segment follows the segment before it.
            sessions=[{"session": precursor, "type": "precursor",
                       "description": "previous transfer segment"}]
            if precursor is not None else None,
        ))

    def _add_participant_events(self, vcon: Vcon,
                                participants: List[Dict[str, Any]],
                                session_index: int = 0,
                                party_map: Optional[List[int]] = None) -> None:
        """Turn SIPREC join/leave metadata into `join` and `drop` Events.

        Source: RFC 7865 `associate-time` / `disassociate-time`. A participant
        with no such time gets no Event; a time is never invented. Per core-05
        section 4.3.1.1 these Events carry `sessions` and `party` and no
        `dialog`.
        """
        for i, p in enumerate(participants):
            for key, etype in (('associate_time', 'join'),
                               ('disassociate_time', 'drop')):
                when = p.get(key)
                if when:
                    vcon.add_event(Event(
                        type=etype, time=when, sessions=session_index,
                        party=party_map[i] if party_map is not None else i))

    def _party_of_stream(self, session_data: Dict[str, Any]) -> Dict[str, int]:
        """{capture stream_id: party index}, from the rs-metadata associations.

        Completes the RFC 7865 join that `parse_stream_labels` starts: it
        returns {sdp label: participant_id}, `media_streams` carries our
        capture `stream_id` alongside the `label` we answered with, and party
        index is the participant's position in `parties[]`. Streams whose
        label or participant is missing are simply absent, which sends the
        caller to the positional fallback for that stream only.
        """
        labels = session_data.get('stream_labels') or {}
        if not labels:
            return {}
        index_of_pid = {
            p.get('id'): i
            for i, p in enumerate(session_data.get('participants', []))
            if p.get('id')
        }
        out: Dict[str, int] = {}
        for stream in session_data.get('media_streams', []):
            pid = labels.get(stream.get('label'))
            idx = index_of_pid.get(pid)
            if stream.get('stream_id') and idx is not None:
                out[stream['stream_id']] = idx
        return out

    def _add_audio_dialogs(self, vcon: Vcon, session_data: Dict[str, Any],
                          rtp_handler: RTPHandler, session_index: int = 0,
                          party_map: Optional[List[int]] = None) -> List[int]:
        """Add audio dialogs from captured RTP streams; return their indices."""
        added: List[int] = []
        if rtp_handler is None:
            logger.warning("No RTP handler available for session")
            return added
        try:
            # Get audio files from RTP handler
            audio_files = rtp_handler.get_audio_files()
            
            if not audio_files:
                logger.warning("No audio files found for session")
                return added
            
            # Get session timing
            start_time = session_data.get('start_time', datetime.now(timezone.utc).isoformat())
            end_time = session_data.get('end_time', datetime.now(timezone.utc).isoformat())
            
            participant_count = len(session_data.get('participants', []))
            if party_map is None:
                party_map = list(range(participant_count))
            all_party_indices = list(party_map)
            party_of_stream = {sid: party_map[i]
                               for sid, i in self._party_of_stream(session_data).items()}
            rs_keys = session_data.get('rs_keys') or {}
            streams_by_id = {
                s['stream_id']: s
                for s in session_data.get('media_streams', [])
                if s.get('stream_id')
            }
            label_of_stream = {sid: s.get('label') for sid, s in streams_by_id.items()}
            # Each stream's WAV begins at its first RTP packet, which is later
            # than the INVITE; start the Dialog there so audio and time agree.
            starts_fn = getattr(rtp_handler, "stream_start_times", None)
            stream_starts = starts_fn() if callable(starts_fn) else {}
            if not isinstance(stream_starts, dict):
                stream_starts = {}

            # Sort streams for deterministic dialog ordering / party mapping.
            for stream_idx, (stream_id, audio_file_path) in enumerate(
                sorted(audio_files.items())
            ):
                if not Path(audio_file_path).exists():
                    if self.media_config.mode == "external":
                        raise PublishingError(
                            f"Audio file not found: {audio_file_path}"
                        )
                    logger.warning(f"Audio file not found: {audio_file_path}")
                    continue

                mime_type = self._get_audio_mime_type(audio_file_path)
                duration = self._get_audio_duration(audio_file_path)

                # Prefer the explicit RFC 7865 correlation (see
                # _party_of_stream). Positional 1:1 is only a fallback: it is
                # right only when the SRC happens to order its streams the way
                # it orders its participants, which nothing requires.
                if stream_id in party_of_stream:
                    parties_for_stream = [party_of_stream[stream_id]]
                elif participant_count and len(audio_files) == participant_count:
                    logger.warning(
                        "No rs-metadata stream association for %s; falling back "
                        "to positional party mapping (index %d)",
                        stream_id, stream_idx)
                    parties_for_stream = [party_map[stream_idx]]
                else:
                    parties_for_stream = all_party_indices

                dialog_start = stream_starts.get(stream_id)
                if not isinstance(dialog_start, str) or not dialog_start:
                    dialog_start = start_time
                dialog_kwargs = dict(
                    type="recording",
                    start=dialog_start,
                    parties=parties_for_stream,
                    mediatype=mime_type,
                    filename=Path(audio_file_path).name,
                )
                if duration is not None:
                    dialog_kwargs["duration"] = duration

                # Body vs URL+content_hash: see MediaConfig.
                if self.media_config.mode == "external":
                    object_key = self._media_object_key(
                        session_data, stream_id, audio_file_path
                    )
                    published = self.audio_publisher.publish(
                        Path(audio_file_path), object_key
                    )
                    dialog_kwargs["url"] = published.url
                    dialog_kwargs["content_hash"] = published.content_hash
                else:
                    audio_data = self._read_audio_file(audio_file_path)
                    if not audio_data:
                        continue
                    dialog_kwargs["body"] = audio_data
                    dialog_kwargs["encoding"] = "base64url"

                # Each stream is a recording Dialog referenced by the Session.
                dialog_index = vcon.add_dialog(Dialog(**dialog_kwargs),
                                               session=session_index)
                added.append(dialog_index)

                # Stream provenance (RTP capture origin, raw stream id) lives
                # in an attachment, not on the Dialog object — Dialog has no
                # `metadata` field in the spec.
                provenance = {
                    "stream_id": stream_id,
                    "source": "rtp_capture",
                }
                # The SRC's own stream_id, which it reuses across sessions for
                # the same media leg, so it correlates audio across a transfer
                # where our per-session stream_id cannot.
                label = label_of_stream.get(stream_id)
                rs_stream_id = (rs_keys.get('stream_ids') or {}).get(label)
                if label:
                    provenance["label"] = label
                if rs_stream_id:
                    provenance["rs_stream_id"] = rs_stream_id
                # Media transport: RTP/AVP (plain) or RTP/SAVP, and for SRTP
                # the negotiated SDES suite, so a consumer can tell whether
                # this leg was encrypted on the wire. Never the key.
                stream_meta = streams_by_id.get(stream_id, {})
                if stream_meta.get('profile'):
                    provenance["transport"] = stream_meta['profile']
                if stream_meta.get('srtp_answer'):
                    provenance["srtp_suite"] = stream_meta['srtp_answer'][1]
                vcon.vcon_dict.setdefault("attachments", []).append({
                    "purpose": "stream_provenance",
                    "start": dialog_start,
                    "party": parties_for_stream[0] if parties_for_stream else 0,
                    "dialog": dialog_index,
                    "mediatype": "application/json",
                    "encoding": "json",
                    "body": json.dumps(provenance),
                })

                # Optional transcription via pluggable provider. The Noop
                # default returns False here without touching the vcon.
                add_transcription_analysis(
                    vcon.vcon_dict,
                    provider=self.transcription_provider,
                    dialog_index=dialog_index,
                    audio_path=audio_file_path,
                )

        except Exception as e:
            logger.error(f"Error adding audio dialogs: {e}")
            raise
        return added
    
    def _add_session_metadata_attachment(self, vcon: Vcon, session_data: Dict[str, Any],
                                         session_index: int = 0):
        """Add SIPREC session metadata as a vCon attachment.

        Per draft-ietf-vcon-vcon-core-05, structured metadata belongs in
        attachments[] (with `purpose`), not as a synthetic text dialog.
        """
        try:
            session_info = {
                'session_id': session_data.get('session_id'),
                'call_id': session_data.get('call_id'),
                'recording_session_id': session_data.get('recording_session_id'),
                'start_time': session_data.get('start_time'),
                'end_time': session_data.get('end_time'),
                'remote_uri': session_data.get('remote_uri'),
                'local_uri': session_data.get('local_uri'),
                'media_streams': public_media_streams(
                    session_data.get('media_streams', [])),
                'source': 'siprec',
            }

            # RFC 7865 group/session keys. Kept verbatim and unvalidated: the
            # SRC owns their format (observed group_id as both a hex digest and
            # a SIP Call-ID with an @host), and they are what lets a consumer
            # stitch a transfer's several sessions back together.
            rs_keys = session_data.get('rs_keys') or {}
            if rs_keys:
                session_info['rs_metadata_keys'] = rs_keys

            # Vendor extension block from rs-metadata, verbatim. This is where
            # NetSapiens puts the real calling/called numbers and the reason
            # for the recording, none of which RFC 7865 has a field for.
            vendor = session_data.get('vendor_extension') or {}
            if vendor:
                session_info['vendor_extension'] = vendor

            # The vcon lib's add_attachment() rejects encoding="json"; build
            # the attachment dict directly per the speckit guidance.
            attachment_start = (
                session_data.get('start_time')
                or datetime.now(timezone.utc).isoformat()
            )
            vcon.vcon_dict.setdefault("attachments", []).append({
                "purpose": "session_metadata",
                "start": attachment_start,
                "party": 0,
                "session": session_index,
                "mediatype": "application/json",
                "encoding": "json",
                "body": json.dumps(session_info),
            })

            # Raw wire input/output attached verbatim: the SDP offer we received,
            # the SDP answer we emitted, and the raw rs-metadata. Lets any vCon
            # viewer show wire-in next to vCon-out (the a=label class of interop
            # bug is diagnosable from one object). Omitted when nothing captured.
            # SDES keys are redacted: the SDP is kept for interop debugging,
            # the keys that decrypt the media are not.
            wire = {
                "offer_sdp": redact_sdes_keys(session_data.get("raw_offer_sdp", "")),
                "answer_sdp": redact_sdes_keys(session_data.get("raw_answer_sdp", "")),
                "rs_metadata": session_data.get("raw_rs_metadata", ""),
            }
            if any(wire.values()):
                vcon.vcon_dict.setdefault("attachments", []).append({
                    "purpose": "siprec_wire",
                    "start": attachment_start,
                    "party": 0,
                    "session": session_index,
                    "mediatype": "application/json",
                    "encoding": "json",
                    "body": json.dumps(wire),
                })

        except Exception as e:
            logger.error(f"Error adding session metadata attachment: {e}")
    
    def _add_tags_attachment(
        self, vcon: Vcon, tags: Dict[str, str], start: Optional[str] = None,
        session_index: int = 0,
    ):
        """Append a core-05 tags attachment.

        See speckit "Tags Convention": purpose=tags, party=0, session=0,
        encoding=json, body=JSON-stringified object. `start` and `mediatype`
        are core Attachment-object requirements whenever a body is present
        (draft-ietf-vcon-vcon-core-05 Attachment Object).
        """
        # Drop empty values so consumers don't see "key": "".
        clean = {k: v for k, v in tags.items() if v not in (None, "")}
        vcon.vcon_dict.setdefault("attachments", []).append({
            "purpose": "tags",
            "start": start or datetime.now(timezone.utc).isoformat(),
            "party": 0,
            "session": session_index,
            "mediatype": "application/json",
            "encoding": "json",
            "body": json.dumps(clean),
        })

    def _strip_default_empty_fields(self, vcon: Vcon):
        """Remove lib-emitted default empty fields the spec discourages.

        Per the speckit:
        * `group` is reserved (drop empty list).
        * `redacted` should be omitted when empty (don't emit `{}`).
        * Dialog `metadata` is not a spec field at all; lib serializes
          empty `{}` by default — strip.
        * Dialog `meta` is documented as a Party-extension-only field;
          strip when empty so it doesn't masquerade as Dialog data.
        """
        d = vcon.vcon_dict
        if d.get("group") == []:
            d.pop("group", None)
        if d.get("redacted") == {}:
            d.pop("redacted", None)
        for dialog in d.get("dialog", []):
            if dialog.get("metadata") == {}:
                dialog.pop("metadata", None)
            if dialog.get("meta") == {}:
                dialog.pop("meta", None)

    def _add_sip_signaling(self, vcon: Vcon, session_data: Dict[str, Any],
                           session_index: int = 0,
                           dialogs: Optional[List[int]] = None):
        """Emit sip-signaling extension data (draft-howe-vcon-sip-signaling).

        Adds a `sip-message-trace` attachment summarizing the SIPREC INVITE
        and stamps `sip_call_id` onto every recording Dialog.
        """
        try:
            call_id = session_data.get('call_id') or ''
            if not call_id:
                return  # nothing to emit

            add_sip_message_trace(
                vcon.vcon_dict,
                call_id=call_id,
                recording_session_id=session_data.get('recording_session_id'),
                remote_uri=session_data.get('remote_uri'),
                local_uri=session_data.get('local_uri'),
                media_streams=public_media_streams(
                    session_data.get('media_streams', [])),
                start=session_data.get('start_time'),
                session_index=session_index,
            )

            # Stamp Dialog Object extension parameters on every recording.
            # The SIP session identifier is on the Session Object (see
            # _add_session), not repeated on each Dialog: it applies to all of
            # them (core-05 section 4.2.5).
            targets = [vcon.dialog[i] for i in dialogs] if dialogs is not None \
                else vcon.dialog
            for dialog in targets:
                if dialog.get('type') == 'recording':
                    annotate_dialog_with_sip(dialog, sip_call_id=call_id)

        except Exception as e:
            logger.error(f"Error adding sip_signaling extension data: {e}")

    def _add_identifiers_attachment(self, vcon: Vcon, session_data: Dict[str, Any],
                                    session_index: int = 0):
        """`siprec_identifiers`: source identifiers and the resolved tenant.

        What a hosted platform's metadata says about the call beyond RFC 7865
        (account, triggering user, logical call id), lifted out of the vendor
        block and headers by `metadata.identifiers`. An attachment, not tags,
        so the values keep their names and stay queryable. Omitted when there
        is nothing to say.
        """
        identifiers = session_data.get('identifiers') or {}
        tenant_id = session_data.get('tenant_id')
        if not identifiers and not tenant_id:
            return
        body: Dict[str, Any] = {"identifiers": dict(identifiers)}
        if tenant_id:
            body["tenant_id"] = tenant_id
        if session_data.get('source_name'):
            body["source"] = session_data['source_name']
        vcon.vcon_dict.setdefault("attachments", []).append({
            "purpose": "siprec_identifiers",
            "start": session_data.get('start_time')
            or datetime.now(timezone.utc).isoformat(),
            "party": 0,
            "session": session_index,
            "mediatype": "application/json",
            "encoding": "json",
            "body": body,
        })

    def _add_lawful_basis(self, vcon: Vcon, session_data: Dict[str, Any],
                          lawful_basis_config: Optional[LawfulBasisConfig] = None,
                          session_index: Any = 0):
        """Emit a lawful_basis attachment per draft-howe-vcon-lawful-basis.

        Scoped with `party` plus `session` (the one Session for this SIPREC
        recording session), not with a Dialog index.

        CON-1091: `lawful_basis.lawful_basis` has no code default. If it is
        enabled but unset, log one warning and omit the attachment rather
        than guessing a basis (deployments relying on the old
        "legitimate_interests" default must now set it explicitly — see
        CHANGELOG).
        """
        lb = lawful_basis_config or self.lawful_basis_config
        if not lb.enabled:
            return
        if not lb.lawful_basis:
            logger.warning(
                "lawful_basis is enabled but no basis is configured "
                "(config.yaml `lawful_basis.lawful_basis` or "
                "SIPREC_LAWFUL_BASIS); omitting the lawful_basis attachment "
                "for session %s",
                session_data.get('session_id'),
            )
            return
        try:
            add_lawful_basis_attachment(
                vcon.vcon_dict,
                lawful_basis=lb.lawful_basis,
                session_index=session_index,
                purposes=lb.purposes,
                expiration=lb.expiration,
                justification=lb.justification,
                granted_at=session_data.get('start_time')
                or datetime.now(timezone.utc).isoformat(),
            )
        except Exception as e:
            logger.error(f"Error adding lawful_basis attachment: {e}")

    def _external_media_url(self, file_path: str) -> Optional[str]:
        """Compose `base_url + filename` for external-media mode."""
        base = (self.media_config.base_url or "").rstrip("/")
        if not base:
            return None
        return f"{base}/{Path(file_path).name}"

    def _media_object_key(
        self,
        session_data: Dict[str, Any],
        stream_id: str,
        file_path: str,
    ) -> str:
        """Build a stable publisher key from configured session fields."""
        if self.media_config.publisher == "none":
            return Path(file_path).name

        values = {
            "recording_session_id": session_data.get(
                "recording_session_id", ""
            ),
            "session_id": session_data.get("session_id", ""),
            "call_id": session_data.get("call_id", ""),
            "stream_id": stream_id,
            "filename": Path(file_path).name,
        }
        safe_values = {
            key: str(value).replace("/", "_").replace("\\", "_")
            for key, value in values.items()
        }
        return self.media_config.key_pattern.format(**safe_values)

    def _sha512_content_hash(self, file_path: str) -> Optional[str]:
        """Return spec-form `sha512-<base64url(unpadded) of digest>`."""
        try:
            h = hashlib.sha512()
            with open(file_path, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            digest = h.digest()
            # `content_hash` uses unpadded base64url per the speckit
            # ("sha512-" + base64url-of-digest).
            b64 = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
            return f"sha512-{b64}"
        except Exception as e:
            logger.error(f"Error computing sha512 for {file_path}: {e}")
            return None

    def _read_audio_file(self, file_path: str) -> Optional[str]:
        """Read audio file and return base64url-encoded data (per vCon spec)."""
        try:
            with open(file_path, 'rb') as f:
                audio_data = f.read()

            # vCon spec uses unpadded base64url (RFC 4648 §5). urlsafe_b64encode
            # produces base64url but still pads with '='; CON-1091's schema
            # test caught that the padding was never actually stripped despite
            # this comment saying it was.
            encoded_data = base64.urlsafe_b64encode(audio_data).decode('ascii').rstrip('=')
            return encoded_data

        except Exception as e:
            logger.error(f"Error reading audio file {file_path}: {e}")
            return None
    
    def _get_audio_mime_type(self, file_path: str) -> str:
        """Get MIME type based on file extension."""
        extension = Path(file_path).suffix.lower()
        
        mime_types = {
            '.wav': 'audio/wav',
            '.mp3': 'audio/mpeg',
            '.ogg': 'audio/ogg',
            '.webm': 'audio/webm',
            '.m4a': 'audio/x-m4a',
            '.aac': 'audio/aac'
        }
        
        return mime_types.get(extension, 'audio/wav')
    
    def _get_audio_duration(self, file_path: str) -> Optional[float]:
        """Get audio duration in seconds."""
        try:
            import wave
            with wave.open(file_path, 'rb') as wav_file:
                frames = wav_file.getnframes()
                sample_rate = wav_file.getframerate()
                duration = frames / float(sample_rate)
                return duration
        except Exception as e:
            logger.warning(f"Could not determine audio duration for {file_path}: {e}")
            return None
    
    def validate_vcon(self, vcon: Vcon) -> bool:
        """Validate a vCon object.

        This is a cheap structural sanity check on the object we just built
        (syntax version, parties, at least one dialog), not a spec-shape
        validator; it deliberately does not call `vcon.is_valid()`. CON-1091:
        the historical reason for skipping it (the lawful_basis attachment
        lacked `purpose` and failed `is_valid()`'s "every attachment needs a
        purpose" check) is fixed now that `add_lawful_basis_attachment` emits
        `purpose` too. Full spec-shape conformance is asserted by the vendored
        JSON Schema in `tests/test_schema_validation.py`, which is a more
        complete check than `is_valid()` covers.
        """
        try:
            if vcon.vcon_dict.get("vcon") != SYNTAX_VERSION:
                logger.error("vCon syntax version is not %s", SYNTAX_VERSION)
                return False

            if not vcon.parties:
                logger.error("vCon has no parties")
                return False
            
            if not vcon.dialog:
                logger.error("vCon has no dialogs")
                return False
            
            # Check for at least one audio dialog
            has_audio = any(
                dialog.get('type') == 'recording' 
                for dialog in vcon.dialog
            )
            
            if not has_audio:
                logger.warning("vCon has no audio dialogs")
            
            return True
            
        except Exception as e:
            logger.error(f"Error validating vCon: {e}")
            return False
