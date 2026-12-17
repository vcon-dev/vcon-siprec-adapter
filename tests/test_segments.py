"""
Transfer segments of one call joined into one vCon.

A UCaaS SIPREC source starts a new SIPREC session for each transfer segment
(new INVITE, new Call-ID, new metadata session, updated participants), keeps
only a header the same across them, and sends no BYE on the previous
segment. The SRS ends the previous segment when the next arrives, waits a
window after the last one ends, and emits one vCon: one Session per segment,
the second referencing the first as its precursor, parties merged.
"""

import asyncio
import json
import socket
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jsonschema
import pytest

from siprec_srs.config import (
    Config,
    ConfigManager,
    LawfulBasisConfig,
    SegmentsConfig,
    ServerConfig,
    StorageConfig,
    TenancyConfig,
    TenantEntry,
)
from siprec_srs.pipeline import SegmentJoiner, SessionPipeline
from siprec_srs.sip_server import SIPRECServer
from siprec_srs.srtp import SRTPContext
from siprec_srs.storage_handler import StorageHandler
from siprec_srs.vcon_converter import VConConverter
from tests.fixtures import srtp_source as src
from tests.fixtures.sip_client import UDPClient
from tests.test_schema_validation import SCHEMA_PATH
from tests.test_source_metadata_tenancy import IDENTIFIERS, _metadata_cfg
from tests.test_srtp import _protect

ACCOUNT = "3f2a9c1e-0000-4000-8000-0000000000aa"
LOGICAL = "550e8400-e29b-41d4-a716-446655440000"
RURI = "sip:recorder@127.0.0.1"


# ---------------------------------------------------------------------------
# Joiner timing
# ---------------------------------------------------------------------------

def _seg(name, key, start):
    return SimpleNamespace(session_id=name, key=key, start_time=start)


@pytest.mark.asyncio
async def test_joiner_emits_segments_together_after_the_window():
    emitted = []

    async def emit(group):
        emitted.append([s.session_id for s in group])
        return group
    live = set()
    j = SegmentJoiner(0.15, lambda s: s.key, emit, lambda: live)

    await j.add(_seg("no-key", None, "t0"))
    assert emitted == [["no-key"]]                # keyless: straight out

    live.add("K")                                  # segment 2 still recording
    await j.add(_seg("seg-1", "K", "2026-01-01T00:00:00Z"))
    await asyncio.sleep(0.25)
    assert emitted == [["no-key"]]                 # window passed, but K is live
    live.discard("K")
    await j.add(_seg("seg-2", "K", "2026-01-01T00:01:00Z"))
    await asyncio.sleep(0.05)
    assert emitted == [["no-key"]]                 # window restarted
    await asyncio.sleep(0.2)
    assert emitted == [["no-key"], ["seg-1", "seg-2"]]

    await j.add(_seg("seg-x", "Z", "t"))
    await j.flush()
    assert emitted[-1] == ["seg-x"]


# ---------------------------------------------------------------------------
# Converter: two segments -> one vCon
# ---------------------------------------------------------------------------

def _wav(path, frames=800):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * frames)
    return str(path)


def _segment_data(tmp_path, n, call_id, rs_session, callee):
    from siprec_srs.siprec_parser import SIPRECParser
    xml = src.source_metadata(ACCOUNT, session_id=rs_session,
                              start_time=f"2026-12-01T15:0{n}:00Z", callee=callee)
    p = SIPRECParser()
    streams = [{"stream_id": f"s{n}_stream_{i}", "label": str(i + 1),
                "profile": "RTP/SAVP"} for i in range(2)]
    data = {
        "session_id": f"s{n}", "call_id": call_id, "recording_session_id": rs_session,
        "participants": p.parse_rs_metadata(xml),
        "stream_labels": p.parse_stream_labels(xml),
        "rs_keys": p.parse_session_keys(xml),
        "vendor_extension": p.parse_vendor_extension(xml),
        "start_time": f"2026-12-01T15:0{n}:00+00:00",
        "end_time": f"2026-12-01T15:0{n}:30+00:00",
        "media_streams": streams,
        "identifiers": {"account_id": ACCOUNT, "recording_session_id": LOGICAL},
    }
    files = {s["stream_id"]: _wav(tmp_path / f"{s['stream_id']}.wav") for s in streams}
    return data, SimpleNamespace(get_audio_files=lambda: files)


def test_two_segments_become_two_sessions_in_one_vcon(tmp_path):
    seg1 = _segment_data(tmp_path, 1, "call-1@src", "rs-1", src.CALLEE)
    seg2 = _segment_data(tmp_path, 2, "call-2@src", "rs-2", src.TRANSFER_TARGET)
    basis = LawfulBasisConfig(enabled=True, lawful_basis="contract")
    v = VConConverter().convert_segments_to_vcon([seg1, seg2], basis).vcon_dict

    jsonschema.validate(instance=v, schema=json.loads(Path(SCHEMA_PATH).read_text()))
    s0, s1 = v["sessions"]
    assert s0["session_id"] == {"local": "rs-1", "remote": "call-1@src"}
    assert s1["session_id"] == {"local": "rs-2", "remote": "call-2@src"}
    assert "sessions" not in s0
    assert s1["sessions"] == [{"session": 0, "type": "precursor",
                               "description": "previous transfer segment"}]
    assert s0["dialog"] == [0, 1] and s1["dialog"] == [2, 3]

    # Caller stays one party across the transfer: three parties, not four.
    sips = [p["sip"] for p in v["parties"]]
    assert sips == [src.CALLER[1], src.CALLEE[1], src.TRANSFER_TARGET[1]]
    assert s0["parties"] == [0, 1] and s1["parties"] == [0, 2]
    # Dialog parties follow participantstreamassoc in each segment.
    by_label = {}
    for a in v["attachments"]:
        if a["purpose"] == "stream_provenance":
            by_label[a["dialog"]] = json.loads(a["body"])["label"]
    for i, d in enumerate(v["dialog"]):
        callee_party = 1 if i < 2 else 2
        assert d["parties"] == ([callee_party] if by_label[i] == "1" else [0])

    # Each segment's attachments name its own Session; the basis covers both.
    for purpose in ("session_metadata", "tags", "siprec_wire", "sip-message-trace"):
        assert sorted(a["session"] for a in v["attachments"]
                      if a["purpose"] == purpose and "session" in a) in ([0, 1], []), purpose
    (lb,) = [a for a in v["attachments"] if a["purpose"] == "lawful_basis"]
    assert lb["session"] == [0, 1]
    # join Events are per segment
    assert {(e["sessions"], e["party"]) for e in v["events"]} == {
        (0, 0), (0, 1), (1, 0), (1, 2)}


# ---------------------------------------------------------------------------
# End to end: a two-segment transfer over loopback, no BYE on segment 1
# ---------------------------------------------------------------------------

def _config(tmp_path, window=0.3, idle=None):
    cfg = Config(server=ServerConfig(listen_address="127.0.0.1", sip_port_udp=0,
                                     sip_port_tcp=0, sip_port_tls=0))
    cfg.metadata = _metadata_cfg()
    cfg.tenants = TenancyConfig(enabled=True, key="account_id", map={
        ACCOUNT: TenantEntry("tenant-x", lawful_basis=LawfulBasisConfig(
            enabled=True, lawful_basis="contract"))})
    cfg.segments = SegmentsConfig(enabled=True, key="recording_session_id",
                                  window=window, idle_timeout=idle)
    cfg.storage = StorageConfig(local_path=str(tmp_path / "vcons"))
    cfg.quarantine.path = str(tmp_path / "quarantine")
    return cfg


async def _app(cfg):
    server = SIPRECServer(cfg)
    await server.start()
    webhooks = MagicMock()
    webhooks.deliver_vcon = AsyncMock(return_value={"status": "ok"})
    cfg.webhooks.enabled = True
    pipe = SessionPipeline(cfg, VConConverter(media_config=cfg.media),
                           StorageHandler(cfg.storage), webhooks)
    results = []

    async def emit(group):
        r = await pipe.handle_segments(group)
        results.append(r)
        return r
    joiner = SegmentJoiner(cfg.segments.window, server.segment_key, emit,
                           server.live_segment_keys)
    server.set_session_complete_callback(joiner.add)
    cli = UDPClient(server._udp_transports[0].get_extra_info("sockname")[1])
    return server, joiner, cli, results, webhooks


async def _invite(cli, call_id, rs_session, callee, keys, cseq=1, direction="sendonly",
                  logical=LOGICAL):
    xml = src.source_metadata(ACCOUNT, session_id=rs_session, callee=callee)
    body, ctype = src.multipart(
        src.offer_sdp("127.0.0.1", (6000, 6002), keys, direction=direction,
                      version=cseq), xml)
    await cli.send(src.request("INVITE", RURI, call_id, cseq, via_host=cli.host,
                               via_port=cli.port, body=body, content_type=ctype,
                               to_tag=None if cseq == 1 else "t",
                               extra_headers=[(src.SESSION_HEADER, logical)]))
    resp = await cli.final()
    assert resp.code == 200, resp
    return src.parse_answer(resp.text)


def _talk(answer, keys, n=10):
    rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for m, key, ssrc in zip(answer, keys, (7, 8)):
        ctx = SRTPContext(src.SUITE, key)
        for seq in range(n):
            hdr = struct.pack(">BBHII", 0x80, src.PT_AUDIO, seq, seq * 160, ssrc)
            rtp.sendto(_protect(ctx, hdr, src.mulaw_tone(), 0), ("127.0.0.1", m["port"]))
    rtp.close()


@pytest.mark.asyncio
async def test_two_segment_transfer_without_bye_is_one_vcon(tmp_path):
    cfg = _config(tmp_path)
    server, joiner, cli, results, webhooks = await _app(cfg)
    try:
        k1 = (src.new_inline_key(), src.new_inline_key())
        a1 = await _invite(cli, "seg-1", "rs-1", src.CALLEE, k1)
        _talk(a1, k1)
        await asyncio.sleep(0.1)

        # Transfer: segment 2 arrives with the same session header and no BYE
        # was ever sent for segment 1.
        k2 = (src.new_inline_key(), src.new_inline_key())
        a2 = await _invite(cli, "seg-2", "rs-2", src.TRANSFER_TARGET, k2)
        assert set(server.sessions) == {"seg-2"}      # segment 1 ended
        _talk(a2, k2)
        await asyncio.sleep(0.4)                       # longer than the window
        assert results == []                           # segment 2 still live

        await cli.send(src.request("BYE", RURI, "seg-2", 2, via_host=cli.host,
                                   via_port=cli.port, to_tag="t"))
        assert (await cli.final()).code == 200
        await asyncio.sleep(0.5)
        # The source's late BYE for segment 1 (if it ever sends one) is fine.
        await cli.send(src.request("BYE", RURI, "seg-1", 2, via_host=cli.host,
                                   via_port=cli.port, to_tag="t"))
        assert (await cli.final()).code == 200
        await asyncio.sleep(0.1)
    finally:
        await cli.close()
        await server.stop()

    assert server.sessions == {}                       # no orphan session
    assert len(results) == 1, results
    r = results[0]
    assert r.status == "delivered" and r.decision.tenant_id == "tenant-x"
    v = r.vcon
    assert [s["session_id"]["remote"] for s in v["sessions"]] == ["seg-1", "seg-2"]
    assert v["sessions"][1]["sessions"][0] == {
        "session": 0, "type": "precursor", "description": "previous transfer segment"}
    assert len(v["dialog"]) == 4 and all(d.get("body") for d in v["dialog"])
    assert [p["sip"] for p in v["parties"]] == [
        src.CALLER[1], src.CALLEE[1], src.TRANSFER_TARGET[1]]
    ids = [a["body"] for a in v["attachments"] if a["purpose"] == "siprec_identifiers"]
    assert len(ids) == 2
    assert {i["identifiers"]["recording_session_id"] for i in ids} == {LOGICAL}
    meta = [json.loads(a["body"]) for a in v["attachments"]
            if a["purpose"] == "session_metadata"]
    assert [m["call_id"] for m in meta] == ["seg-1", "seg-2"]
    (lb,) = [a for a in v["attachments"] if a["purpose"] == "lawful_basis"]
    assert lb["session"] == [0, 1] and lb["body"]["lawful_basis"] == "contract"
    webhooks.deliver_vcon.assert_called_once()
    stored = list((tmp_path / "vcons" / "tenant-x").glob("*.json"))
    assert len(stored) == 1


@pytest.mark.asyncio
async def test_idle_segment_ends_without_bye_but_a_held_one_does_not(tmp_path):
    cfg = _config(tmp_path, window=0.1, idle=0.3)
    server, joiner, cli, results, _ = await _app(cfg)
    try:
        k = (src.new_inline_key(), src.new_inline_key())
        a = await _invite(cli, "idle-1", "rs-i", src.CALLEE, k, logical="call-idle")
        _talk(a, k, n=3)
        held_keys = (src.new_inline_key(), src.new_inline_key())
        await _invite(cli, "held-1", "rs-h", src.CALLEE, held_keys, cseq=1,
                      logical="call-held")
        # Put held-1 on hold; it must survive the idle timeout.
        await _invite(cli, "held-1", "rs-h", src.CALLEE, held_keys, cseq=2,
                      direction="inactive", logical="call-held")
        await asyncio.sleep(1.0)
        assert "idle-1" not in server.sessions        # no RTP, no BYE: ended
        assert "held-1" in server.sessions            # held: kept
    finally:
        await cli.close()
        await server.stop()
    assert [r.status for r in results] == ["delivered"]
    assert results[0].vcon["sessions"][0]["session_id"]["remote"] == "idle-1"


def test_segments_config_parses_and_validates(tmp_path):
    mgr = ConfigManager()
    cfg = mgr._parse_config({
        "metadata": {"identifiers": IDENTIFIERS},
        "segments": {"enabled": True, "key": "recording_session_id",
                     "window": 20, "end_previous": True, "idle_timeout": 90},
        "storage": {"local_path": str(tmp_path / "v")},
    })
    assert cfg.segments == SegmentsConfig(True, "recording_session_id", 20.0, True, 90.0)
    assert mgr.validate_config(cfg)
    cfg.segments.key = "nope"
    assert not mgr.validate_config(cfg)
    cfg.segments.key = "recording_session_id"
    cfg.segments.idle_timeout = 0
    assert not mgr.validate_config(cfg)


def test_profile_example_leaves_joining_off_but_ready(monkeypatch, tmp_path):
    """The source confirmed one session per call with a BYE at the end, so the
    profile leaves joining off; turned on, it joins on the session header."""
    monkeypatch.setenv("SIPREC_DIGEST_PASSWORD", "x")
    path = Path(__file__).resolve().parent.parent / "config" / "ucaas-siprec-source.example.yaml"
    mgr = ConfigManager()
    cfg = mgr.load_from_file(str(path))
    assert cfg.segments.enabled is False
    assert cfg.metadata.identifiers[cfg.segments.key] == f"header:{src.SESSION_HEADER}"
    # Everything the profile sets is consistent (cert paths aside), with
    # joining off and with it on.
    cfg.server.tls_cert = cfg.server.tls_key = None
    cfg.server.transports = ["udp"]
    cfg.storage.local_path = str(tmp_path / "v")
    assert mgr.validate_config(cfg)
    cfg.segments.enabled = True
    assert mgr.validate_config(cfg)


@pytest.mark.asyncio
async def test_joiner_survives_an_emit_failure(caplog):
    calls = []

    async def emit(group):
        calls.append([s.session_id for s in group])
        if group[0].session_id == "bad":
            raise RuntimeError("storage down")
        return group
    j = SegmentJoiner(0.05, lambda s: s.key, emit)
    await j.add(_seg("bad", "A", "t1"))
    await j.add(_seg("good", "B", "t2"))
    await asyncio.sleep(0.2)
    assert calls == [["bad"], ["good"]]
    assert "Emitting segments ['bad'] (key A) failed" in caplog.text
