"""
Mid-call re-INVITE for hold and resume, including an SRTP rekey.

A UCaaS SIPREC source holds and resumes with a re-INVITE inside the same
recording session (it does not BYE and start again). That must leave one
recording per stream, on one timeline: the hold is silence of the right
length, not a splice, and the two streams stay the same length.

Recorder timing is tested with an injected clock; the end-to-end test runs
a real hold over loopback UDP.
"""

import asyncio
import json
import struct
import time
import wave

import pytest

from siprec_srs.config import Config, ServerConfig
from siprec_srs.rtp_recorder import RTPRecorder
from siprec_srs.sip_server import SIPRECServer, _answer_direction
from siprec_srs.srtp import SRTPContext
from siprec_srs.vcon_converter import VConConverter
from tests.fixtures import srtp_source as src
from tests.fixtures.sip_client import UDPClient
from tests.test_srtp import _protect as _seal

RATE = 8000
PKT = 160  # 20 ms of G.711


# ---------------------------------------------------------------------------
# Recorder timeline, injected clock
# ---------------------------------------------------------------------------

class _Wave:
    def __init__(self):
        self.frames = bytearray()

    def writeframes(self, b):
        self.frames += b

    def close(self):
        pass


def _rec():
    rec = RTPRecorder("s", "/dev/null")
    rec._wave = _Wave()
    return rec


def _pkt(seq, ts, ssrc=0xAAAA0001, payload=b"\x55" * PKT):
    return struct.pack(">BBHII", 0x80, 0, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) + payload


def _talk(rec, seq0, ts0, t0, n, ssrc=0xAAAA0001):
    for i in range(n):
        rec.handle_packet(_pkt(seq0 + i, ts0 + i * PKT, ssrc), now=t0 + i * 0.02)


def test_hold_with_running_timestamps_is_filled_exactly():
    rec = _rec()
    _talk(rec, 0, 0, 100.0, 50)                       # 1.0 s
    # 3.0 s hold, SRC kept its timestamp clock running.
    _talk(rec, 50, 50 * PKT + 3 * RATE, 104.0, 50)
    assert rec.silence_samples == 3 * RATE
    assert rec.samples_written == 100 * PKT + 3 * RATE
    assert len(rec._wave.frames) == 2 * rec.samples_written


def test_hold_with_paused_timestamps_uses_the_wall_clock():
    rec = _rec()
    _talk(rec, 0, 0, 100.0, 50)
    # SRC froze its timestamps over a 5 s hold: RTP says no gap, clock says 5 s.
    _talk(rec, 50, 50 * PKT, 106.0, 50)
    assert rec.silence_samples == 5 * RATE


def test_resume_on_a_new_ssrc_uses_the_wall_clock():
    rec = _rec()
    _talk(rec, 0, 0, 100.0, 50)
    _talk(rec, 9000, 123456789, 103.0, 50, ssrc=0xBBBB0002)
    assert rec.silence_samples == 2 * RATE


def test_new_timestamp_base_without_a_pause_is_not_a_gap():
    rec = _rec()
    _talk(rec, 0, 0, 100.0, 50)
    _talk(rec, 50, 50 * PKT + 3600 * RATE, 101.0, 10)  # ts jumps an hour
    assert rec.silence_samples == 0


def test_jitter_and_late_packets_do_not_add_silence():
    rec = _rec()
    _talk(rec, 0, 0, 100.0, 10)
    rec.handle_packet(_pkt(11, 11 * PKT), now=100.25)   # 10 lost, arrives late-ish
    rec.handle_packet(_pkt(10, 10 * PKT), now=100.26)   # reordered
    assert rec.silence_samples == PKT                    # only the lost packet's slot
    # New SSRC 100 ms after the audio so far ends: jitter, not a gap.
    _talk(rec, 0, 0, 100.0 + rec.samples_written / RATE + 0.1, 5, ssrc=0xCCCC0003)
    assert rec.silence_samples == PKT


def test_answer_direction_per_rfc3264():
    assert _answer_direction("sendonly") == "recvonly"
    assert _answer_direction("sendrecv") == "recvonly"
    assert _answer_direction("inactive") == "inactive"
    assert _answer_direction("recvonly") == "inactive"
    assert _answer_direction(None) == "recvonly"


# ---------------------------------------------------------------------------
# SRTP rekey
# ---------------------------------------------------------------------------

SUITE = src.SUITE


def _srtp_pkt(ctx, seq, roc, ssrc=0x1234):
    return _seal(ctx, struct.pack(">BBHII", 0x80, 0, seq, seq * PKT, ssrc),
                 b"\x55" * PKT, roc)


def test_rekey_after_rollover_keeps_decrypting():
    """Past 65536 packets (about 21 min) the ROC is 1. A rekey must not
    restart it at 0, or every packet after the resume fails auth."""
    k1, k2 = src.new_inline_key(), src.new_inline_key()
    rec = _rec()
    rec.srtp = SRTPContext(SUITE, k1)
    tx1 = SRTPContext(SUITE, k1)
    t = 0.0
    for seq in list(range(65530, 65536)) + list(range(0, 6)):
        roc = 0 if seq >= 65530 else 1
        rec.handle_packet(_srtp_pkt(tx1, seq, roc), now=t)
        t += 0.02
    rec.rekey(SRTPContext(SUITE, k2))
    tx2 = SRTPContext(SUITE, k2)
    for seq in range(6, 20):
        rec.handle_packet(_srtp_pkt(tx2, seq, 1), now=t)
        t += 0.02
    assert rec.srtp_auth_failures == 0
    assert rec.packet_count == 26


def test_rekey_overlap_accepts_in_flight_old_key_packets_then_drops_it():
    k1, k2 = src.new_inline_key(), src.new_inline_key()
    rec = _rec()
    rec.srtp = SRTPContext(SUITE, k1)
    tx1, tx2 = SRTPContext(SUITE, k1), SRTPContext(SUITE, k2)
    rec.handle_packet(_srtp_pkt(tx1, 1, 0), now=0.0)
    rec.rekey(SRTPContext(SUITE, k2))
    rec.handle_packet(_srtp_pkt(tx1, 2, 0), now=0.02)    # sealed before switch
    for seq in range(3, 60):
        rec.handle_packet(_srtp_pkt(tx2, seq, 0), now=seq * 0.02)
    assert rec.srtp_auth_failures == 0 and rec.packet_count == 59
    rec.handle_packet(_srtp_pkt(tx1, 61, 0), now=1.3)    # old key long retired
    assert rec.srtp_auth_failures == 1


def test_same_key_reoffer_keeps_the_context():
    from siprec_srs.siprec_parser import SIPRECParser
    k = src.new_inline_key()
    rec = _rec()
    (stream,) = SIPRECParser().parse_sdp(src.offer_sdp("10.0.0.1", (4000,), (k,)))
    SIPRECServer._setup_srtp(stream, rec)
    ctx, answer = rec.srtp, stream["srtp_answer"]
    (again,) = SIPRECParser().parse_sdp(
        src.offer_sdp("10.0.0.1", (4000,), (k,), direction="inactive", version=2))
    stream["crypto"] = again["crypto"]
    SIPRECServer._setup_srtp(stream, rec)
    assert rec.srtp is ctx and stream["srtp_answer"] == answer


# ---------------------------------------------------------------------------
# End to end over loopback
# ---------------------------------------------------------------------------

def _session_data(session):
    return {k: getattr(session, k) for k in (
        "session_id", "call_id", "recording_session_id", "participants",
        "stream_labels", "rs_keys", "start_time", "end_time", "media_streams",
        "remote_uri", "local_uri", "raw_offer_sdp", "raw_answer_sdp",
        "raw_rs_metadata")}


@pytest.mark.asyncio
async def test_hold_rekey_resume_keeps_one_recording_per_stream():
    cfg = Config(server=ServerConfig(listen_address="127.0.0.1", sip_port_udp=0,
                                     sip_port_tcp=0, sip_port_tls=0))
    server = SIPRECServer(cfg)
    await server.start()
    cli = UDPClient(server._udp_transports[0].get_extra_info("sockname")[1])
    done = asyncio.get_running_loop().create_future()

    async def on_complete(session):
        done.set_result(session)
    server.set_session_complete_callback(on_complete)

    ruri, call_id = "sip:recorder@127.0.0.1", "hold-1"

    async def offer(cseq, keys, direction, version):
        body, ctype = src.multipart(
            src.offer_sdp("127.0.0.1", (34318, 34320), keys,
                          direction=direction, version=version),
            src.rs_metadata())
        await cli.send(src.request("INVITE", ruri, call_id, cseq,
                                   via_host=cli.host, via_port=cli.port,
                                   body=body, content_type=ctype,
                                   to_tag=None if cseq == 1 else "t"))
        resp = await cli.final()
        assert resp.code == 200, resp
        return src.parse_answer(resp.text)

    def crypto_of(m):
        return next(a for a in m["a"] if a.startswith("crypto:"))

    rtp = __import__("socket").socket(2, 2)
    ssrcs = (0x51515151, 0x52525252)

    def talk(answer, keys, seq0, ts0, n, roc=0):
        for m, key, ssrc in zip(answer, keys, ssrcs):
            ctx = SRTPContext(SUITE, key)
            for i in range(n):
                hdr = struct.pack(">BBHII", 0x80, src.PT_AUDIO, seq0 + i,
                                  ts0 + i * PKT, ssrc)
                rtp.sendto(_seal(ctx, hdr, src.mulaw_tone(), roc),
                           ("127.0.0.1", m["port"]))

    try:
        keys1 = (src.new_inline_key(), src.new_inline_key())
        a1 = await offer(1, keys1, "sendonly", 1)
        assert all("recvonly" in m["a"] for m in a1)
        talk(a1, keys1, 0, 0, 25)
        await asyncio.sleep(0.1)

        # Hold: same keys, both streams inactive.
        a2 = await offer(2, keys1, "inactive", 2)
        assert [m["port"] for m in a2] == [m["port"] for m in a1]
        assert all("inactive" in m["a"] for m in a2)
        assert [crypto_of(m) for m in a2] == [crypto_of(m) for m in a1]  # no rekey

        hold = 0.6
        t_hold = time.monotonic()
        await asyncio.sleep(hold)

        # Resume with new keys: a rekey on the same ports.
        keys2 = (src.new_inline_key(), src.new_inline_key())
        a3 = await offer(3, keys2, "sendonly", 3)
        assert [m["port"] for m in a3] == [m["port"] for m in a1]
        assert all("recvonly" in m["a"] for m in a3)
        assert all(crypto_of(m3) != crypto_of(m1) for m1, m3 in zip(a1, a3))
        held = time.monotonic() - t_hold + 0.1
        # The SRC's timestamp clock ran through the hold.
        gap = int(round(held * RATE / PKT)) * PKT
        talk(a3, keys2, 25, 25 * PKT + gap, 25)
        await asyncio.sleep(0.1)

        session = server.sessions[call_id]
        assert len(session.recorders) == 2 and len(session.media_streams) == 2
        stats = [r.stats() for r in session.recorders.values()]
        await cli.send(src.request("BYE", ruri, call_id, 4, via_host=cli.host,
                                   via_port=cli.port, to_tag="t"))
        assert (await cli.final()).code == 200
        session = await asyncio.wait_for(done, 3)
    finally:
        await server.stop()
        await cli.close()
        rtp.close()

    for st in stats:
        assert st["srtp_auth_failures"] == 0
        assert st["packet_count"] == 50
        assert st["silence_samples"] == gap
        assert st["samples_written"] == 50 * PKT + gap
    lengths = set()
    for path in session.get_audio_files().values():
        with wave.open(path) as w:
            lengths.add(w.getnframes())
    assert lengths == {50 * PKT + gap}, "streams must stay on one timeline"

    vcon = VConConverter(lawful_basis_config=cfg.lawful_basis,
                         media_config=cfg.media).convert_session_to_vcon(
        _session_data(session), session)
    dialogs = vcon.vcon_dict["dialog"]
    assert len(dialogs) == 2
    for d in dialogs:
        assert d["duration"] == pytest.approx((50 * PKT + gap) / RATE)
        assert d["start"] in session.stream_start_times().values()
        assert d["start"] >= session.start_time
    meta = next(json.loads(a["body"]) for a in vcon.vcon_dict["attachments"]
                if a["purpose"] == "session_metadata")
    assert all(s["direction"] == "sendonly" for s in meta["media_streams"])
