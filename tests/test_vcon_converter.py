"""
Tests for vCon converter functionality.

These integration tests require the `vcon` library (>=0.9.1). The tests
in test_vcon_extensions.py cover spec-shape contracts without that dep.
"""

import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from siprec_srs.config import LawfulBasisConfig
from siprec_srs.vcon_converter import VConConverter
from siprec_srs.rtp_handler import RTPHandler, RTPConfig


# ISO-8601 with explicit timezone (Z or +HH:MM / -HH:MM offset).
ISO8601_WITH_TZ = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})$"
)


def _session_data(**overrides):
    base = {
        'session_id': 'test_session_123',
        'call_id': 'call_456@example.com',
        'recording_session_id': 'rec_789',
        'remote_uri': 'sip:alice@example.com',
        'local_uri': 'sip:srs@example.com',
        'participants': [
            {'id': 'caller_1', 'name': 'Alice Smith', 'tel': '+1234567890', 'role': 'caller'},
            {'id': 'callee_1', 'name': 'Bob Jones', 'tel': '+1987654321', 'role': 'callee'},
        ],
        'start_time': '2026-05-08T12:00:00+00:00',
        'end_time': '2026-05-08T12:05:00+00:00',
        'media_streams': [{'type': 'audio', 'codec': 'PCMU', 'index': 0}],
    }
    base.update(overrides)
    return base


def _empty_rtp_handler():
    return RTPHandler(RTPConfig())


def _rtp_handler_with_audio(audio_files):
    """Return an RTPHandler-shaped mock yielding the given {stream_id: path}."""
    handler = MagicMock(spec=RTPHandler)
    handler.get_audio_files.return_value = audio_files
    return handler


def _make_wav(path: Path, payload_bytes: int = 0):
    """Write a minimal valid WAV file at `path`."""
    # 16-bit mono 8000Hz, payload bytes of zeros.
    header = (
        b'RIFF' + (36 + payload_bytes).to_bytes(4, 'little')
        + b'WAVEfmt ' + (16).to_bytes(4, 'little')
        + (1).to_bytes(2, 'little')   # PCM
        + (1).to_bytes(2, 'little')   # 1 channel
        + (8000).to_bytes(4, 'little')
        + (16000).to_bytes(4, 'little')
        + (2).to_bytes(2, 'little')
        + (16).to_bytes(2, 'little')
        + b'data' + payload_bytes.to_bytes(4, 'little')
    )
    path.write_bytes(header + b'\x00' * payload_bytes)


# ---------------------------------------------------------------------------
# Compliance contract tests (no audio)
# ---------------------------------------------------------------------------

class TestSpecCompliance:
    """Each test asserts one piece of draft-ietf-vcon-vcon-core-02 conformance."""

    def setup_method(self):
        self.converter = VConConverter()

    def test_syntax_version_is_0_5_0(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        assert vcon is not None
        assert vcon.vcon_dict["vcon"] == "0.5.0"

    def test_uuid_present(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        assert vcon.uuid is not None
        assert len(str(vcon.uuid)) > 0

    def test_extensions_declared(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        extensions = vcon.vcon_dict.get("extensions", [])
        assert "sip-signaling" in extensions
        # CON-1091: lawful_basis has no code default, so the unconfigured
        # converter (this class's setup_method) does not declare it.
        # TestLawfulBasisAttachment covers the configured-basis case.
        assert "lawful_basis" not in extensions

    def test_extensions_include_lawful_basis_when_configured(self):
        converter = VConConverter(
            lawful_basis_config=LawfulBasisConfig(lawful_basis="consent")
        )
        vcon = converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        assert "lawful_basis" in vcon.vcon_dict.get("extensions", [])

    def test_role_stays_in_meta_extension(self):
        """`role` is an EXTENSION-only Party field (speckit Party Object), so it
        must not appear at the top level; it lives in `meta`."""
        vcon = self.converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        for party_dict in vcon.vcon_dict.get("parties", []):
            assert "role" not in party_dict
            assert party_dict.get("meta", {}).get("role") in ("caller", "callee")

    def test_core_sip_did_uuid_map_from_netsapiens_fields(self):
        """AOR -> core `sip`, NetSapiens uid -> core `did` + derived core
        `uuid` (partner feedback, 2026-09-06). These are core Party fields, not meta."""
        participants = [{
            'id': 'p1', 'name': 'Boba Fett',
            'uri': 'sip:1002@vbox.netsapiens.com',
            'did': '1002@vbox.netsapiens.com',
            'uuid': '00000000-0000-5000-8000-000000000abc',
            'tel': '+18587641002',
        }]
        vcon = self.converter.convert_session_to_vcon(
            _session_data(participants=participants), _empty_rtp_handler()
        )
        party = vcon.vcon_dict["parties"][0]
        assert party["sip"] == "sip:1002@vbox.netsapiens.com"
        assert party["did"] == "1002@vbox.netsapiens.com"
        assert party["uuid"] == "00000000-0000-5000-8000-000000000abc"
        assert party["tel"] == "+18587641002"
        assert "uri" not in party  # AOR is `sip` now, not a meta hint


class TestTagsAttachment:
    """Speckit Tags Convention: purpose=tags, party=0, dialog=0,
    encoding=json, body=JSON-stringified object."""

    def setup_method(self):
        self.converter = VConConverter()

    def test_tags_attachment_present_with_indices(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        tags = [
            a for a in vcon.vcon_dict["attachments"]
            if a.get("purpose") == "tags"
        ]
        assert len(tags) == 1
        # core-05 §4.6: party plus dialog or session on every attachment.
        assert tags[0]["party"] == 0
        assert tags[0]["session"] == 0
        assert "dialog" not in tags[0]
        assert tags[0]["encoding"] == "json"

    def test_tags_body_is_json_object_string(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        tags = next(
            a for a in vcon.vcon_dict["attachments"]
            if a.get("purpose") == "tags"
        )
        # Body must be a JSON-stringified object (per speckit example),
        # not a list of "k:v" strings (lib's add_tag default).
        assert isinstance(tags["body"], str)
        body = json.loads(tags["body"])
        assert isinstance(body, dict)
        assert body["source"] == "siprec"
        assert body["call_id"] == "call_456@example.com"

    def test_tags_drops_empty_values(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(recording_session_id=''), _empty_rtp_handler()
        )
        tags = next(
            a for a in vcon.vcon_dict["attachments"]
            if a.get("purpose") == "tags"
        )
        body = json.loads(tags["body"])
        assert "recording_session_id" not in body


class TestDialogDefaultStrip:
    """Lib emits empty `metadata` and `meta` on Dialog by default; spec
    has neither field on Dialog (metadata) or limits it to Party (meta)."""

    def setup_method(self):
        self.converter = VConConverter()

    def test_no_empty_metadata_or_meta_on_dialog(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "stream_0.wav"
            _make_wav(wav, payload_bytes=8)
            handler = _rtp_handler_with_audio({"stream_0": str(wav)})
            vcon = self.converter.convert_session_to_vcon(
                _session_data(), handler
            )
            for d in vcon.vcon_dict["dialog"]:
                assert d.get("metadata") != {}
                assert d.get("meta") != {}


class TestSessionSessionId:
    """RFC 7989 §5: `session_id` is `{local, remote}`. For SIPREC,
    local = recording-session-id, remote = SIP Call-ID. It applies to every
    Dialog, so core-05 puts it on the Session Object."""

    def setup_method(self):
        self.converter = VConConverter()

    def test_session_id_on_session_not_dialogs(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "stream_0.wav"
            _make_wav(wav, payload_bytes=8)
            handler = _rtp_handler_with_audio({"stream_0": str(wav)})
            vcon = self.converter.convert_session_to_vcon(
                _session_data(), handler
            )
            recordings = [d for d in vcon.dialog if d.get("type") == "recording"]
            assert recordings
            assert vcon.vcon_dict["sessions"][0]["session_id"] == {
                "local": "rec_789",
                "remote": "call_456@example.com",
            }
            for d in recordings:
                assert "session_id" not in d

    def test_session_id_omitted_when_no_recording_session_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "stream_0.wav"
            _make_wav(wav, payload_bytes=8)
            handler = _rtp_handler_with_audio({"stream_0": str(wav)})
            vcon = self.converter.convert_session_to_vcon(
                _session_data(recording_session_id=''), handler
            )
            assert "session_id" not in vcon.vcon_dict["sessions"][0]
            for d in vcon.dialog:
                if d.get("type") == "recording":
                    assert "session_id" not in d


class TestSessionMetadataAttachment:
    def setup_method(self):
        self.converter = VConConverter()

    def test_present_with_correct_purpose(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        attachments = vcon.vcon_dict.get("attachments", [])
        assert any(a.get("purpose") == "session_metadata" for a in attachments)

    def test_required_fields(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        meta = next(
            a for a in vcon.vcon_dict["attachments"]
            if a.get("purpose") == "session_metadata"
        )
        assert meta["party"] == 0
        assert meta["session"] == 0
        assert meta["encoding"] == "json"
        # body must be a string (core spec)
        assert isinstance(meta["body"], str)
        body = json.loads(meta["body"])
        assert body["call_id"] == "call_456@example.com"


class TestSipSignalingExtension:
    def setup_method(self):
        self.converter = VConConverter()

    def test_emits_sip_message_trace_attachment(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        atts = vcon.vcon_dict.get("attachments", [])
        traces = [a for a in atts if a.get("purpose") == "sip-message-trace"]
        assert len(traces) == 1
        body = json.loads(traces[0]["body"])
        assert body["call_id"] == "call_456@example.com"
        assert body["recording_session_id"] == "rec_789"

    def test_no_call_id_skips_extension(self):
        vcon = self.converter.convert_session_to_vcon(
            _session_data(call_id=''), _empty_rtp_handler()
        )
        atts = vcon.vcon_dict.get("attachments", [])
        assert not any(a.get("purpose") == "sip-message-trace" for a in atts)


class TestLawfulBasisAttachment:
    def test_default_config_omits_attachment_and_warns(self, caplog):
        """CON-1091: no code default. Unset `lawful_basis` (the dataclass
        default) must log one warning and omit the attachment, not fall
        back to a guessed basis."""
        converter = VConConverter()
        with caplog.at_level("WARNING"):
            vcon = converter.convert_session_to_vcon(
                _session_data(), _empty_rtp_handler()
            )
        atts = vcon.vcon_dict.get("attachments", [])
        assert not any(
            a.get("type") == "lawful_basis" or a.get("purpose") == "lawful_basis"
            for a in atts
        )
        assert "lawful_basis" not in vcon.vcon_dict.get("extensions", [])
        assert any("lawful_basis" in r.message for r in caplog.records)

    def test_disabled_config_omits_attachment(self):
        converter = VConConverter(
            lawful_basis_config=LawfulBasisConfig(enabled=False)
        )
        vcon = converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        atts = vcon.vcon_dict.get("attachments", [])
        assert not any(a.get("type") == "lawful_basis" for a in atts)
        # And the extension must NOT be declared if no attachment was emitted.
        assert "lawful_basis" not in vcon.vcon_dict.get("extensions", [])

    def test_configured_basis_scoped_with_party_and_session(self):
        converter = VConConverter(
            lawful_basis_config=LawfulBasisConfig(
                enabled=True,
                lawful_basis="consent",
                purposes=["recording", "analysis", "training"],
            )
        )
        vcon = converter.convert_session_to_vcon(
            _session_data(), _empty_rtp_handler()
        )
        lb = next(
            a for a in vcon.vcon_dict["attachments"]
            if a.get("purpose") == "lawful_basis"
        )
        # core-05: `purpose` only, scoped with party plus session, and the
        # body is the raw JSON object, not a json.dumps string.
        assert "type" not in lb
        assert lb["party"] == 0
        assert lb["session"] == 0
        assert "dialog" not in lb
        assert isinstance(lb["body"], dict)
        body = lb["body"]
        assert body["lawful_basis"] == "consent"
        assert {g["purpose"] for g in body["purpose_grants"]} == {
            "recording", "analysis", "training"
        }


# ---------------------------------------------------------------------------
# Recording dialog contract (with audio)
# ---------------------------------------------------------------------------

class TestRecordingDialog:
    def setup_method(self):
        self.converter = VConConverter()

    def test_dialog_uses_base64url_encoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "stream_0.wav"
            _make_wav(wav, payload_bytes=8)
            handler = _rtp_handler_with_audio({"stream_0": str(wav)})

            vcon = self.converter.convert_session_to_vcon(
                _session_data(), handler
            )
            recordings = [d for d in vcon.dialog if d.get("type") == "recording"]
            assert recordings, "expected at least one recording dialog"
            for rec in recordings:
                assert rec["encoding"] == "base64url"

    def test_dialog_has_no_originator(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "stream_0.wav"
            _make_wav(wav, payload_bytes=8)
            handler = _rtp_handler_with_audio({"stream_0": str(wav)})

            vcon = self.converter.convert_session_to_vcon(
                _session_data(), handler
            )
            for rec in (d for d in vcon.dialog if d.get("type") == "recording"):
                # core-05: originator moved to the Session Object.
                assert "originator" not in rec
                assert "session_id" not in rec

    def test_dialog_carries_sip_call_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "stream_0.wav"
            _make_wav(wav, payload_bytes=8)
            handler = _rtp_handler_with_audio({"stream_0": str(wav)})

            vcon = self.converter.convert_session_to_vcon(
                _session_data(), handler
            )
            for rec in (d for d in vcon.dialog if d.get("type") == "recording"):
                assert rec["sip_call_id"] == "call_456@example.com"

    def test_per_stream_party_mapping(self):
        """When stream count == participant count, each stream maps 1:1."""
        with tempfile.TemporaryDirectory() as tmp:
            files = {}
            for i in range(2):
                p = Path(tmp) / f"stream_{i}.wav"
                _make_wav(p, payload_bytes=8)
                files[f"stream_{i}"] = str(p)
            handler = _rtp_handler_with_audio(files)

            vcon = self.converter.convert_session_to_vcon(
                _session_data(), handler  # 2 participants
            )
            recordings = [d for d in vcon.dialog if d.get("type") == "recording"]
            assert len(recordings) == 2
            # streams sorted -> stream_0 -> party 0, stream_1 -> party 1
            assert recordings[0]["parties"] == [0]
            assert recordings[1]["parties"] == [1]

    def test_stream_provenance_attachment_emitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "stream_0.wav"
            _make_wav(wav, payload_bytes=8)
            handler = _rtp_handler_with_audio({"stream_0": str(wav)})

            vcon = self.converter.convert_session_to_vcon(
                _session_data(), handler
            )
            provs = [
                a for a in vcon.vcon_dict["attachments"]
                if a.get("purpose") == "stream_provenance"
            ]
            assert len(provs) == 1
            body = json.loads(provs[0]["body"])
            assert body["stream_id"] == "stream_0"
            assert body["source"] == "rtp_capture"
