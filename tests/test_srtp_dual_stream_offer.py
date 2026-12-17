"""
The SRTP offer shape a UCaaS SIPREC source sends in production, end to end
on loopback.

Two `sendonly` m-lines, `RTP/SAVP 0 101`, `a=rtpmap:0 PCMU/8000` (standard
static types; the source's published example showed `8` named PCMU, which
its production does not send), `c=IN IP4 0.0.0.0`, one
`AES_CM_128_HMAC_SHA1_80` key per m-line, telephone-event interleaved with
audio. Proves:

* the answer has two `recvonly` SAVP m-lines, labels echoed, payload type 0
  answered as PCMU, and a fresh key per m-line;
* each stream decrypts with its own key into its own WAV, decoded as mu-law;
* telephone-event packets are counted and skipped, not written as audio,
  and the time they cover is kept as silence;
* no SDES key, offered or answered, appears anywhere in the emitted vCon.
"""

import asyncio
import json
import re
import socket
import uuid
import wave

import pytest

import audioop  # stdlib to 3.12, audioop-lts on 3.13+

from siprec_srs.config import Config, ServerConfig
from siprec_srs.sip_server import SIPRECServer
from siprec_srs.srtp import SRTPContext
from siprec_srs.vcon_converter import VConConverter
from tests.fixtures import srtp_source as src

SSRCS = (0x11112222, 0x33334444)


async def _server():
    cfg = Config(server=ServerConfig(
        listen_address="127.0.0.1", sip_port_udp=0, sip_port_tcp=0,
        sip_port_tls=0, tls_cert=None, tls_key=None))
    cfg.lawful_basis.lawful_basis = "legitimate_interests"
    server = SIPRECServer(cfg)
    await server.start()
    port = server._udp_transports[0].get_extra_info("sockname")[1]
    cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    cli.bind(("127.0.0.1", 0))
    cli.connect(("127.0.0.1", port))
    cli.setblocking(False)
    return cfg, server, cli


async def _final(loop, cli):
    for _ in range(4):
        text = (await asyncio.wait_for(loop.sock_recv(cli, 65535), 2)).decode()
        if not text.startswith("SIP/2.0 1"):
            return text
    raise AssertionError("no final response")


def _session_data(session):
    return {
        "session_id": session.session_id,
        "call_id": session.call_id,
        "recording_session_id": session.recording_session_id,
        "participants": session.participants,
        "stream_labels": session.stream_labels,
        "rs_keys": session.rs_keys,
        "start_time": session.start_time,
        "end_time": session.end_time,
        "media_streams": session.media_streams,
        "remote_uri": session.remote_uri,
        "local_uri": session.local_uri,
        "raw_offer_sdp": session.raw_offer_sdp,
        "raw_answer_sdp": session.raw_answer_sdp,
        "raw_rs_metadata": session.raw_rs_metadata,
    }


@pytest.mark.asyncio
async def test_dual_sendonly_savp_offer_records_both_streams(tmp_path):
    cfg, server, cli = await _server()
    loop = asyncio.get_event_loop()
    done = loop.create_future()

    async def on_complete(session):
        if not done.done():
            done.set_result(session)
    server.set_session_complete_callback(on_complete)

    keys = (src.new_inline_key(), src.new_inline_key())
    call_id = f"dual-{uuid.uuid4().hex}"
    body, ctype = src.multipart(
        src.offer_sdp("127.0.0.1", (34318, 34320), keys), src.rs_metadata())
    cport = cli.getsockname()[1]
    await loop.sock_sendall(cli, src.request(
        "INVITE", "sip:recorder@127.0.0.1", call_id, 1,
        via_host="127.0.0.1", via_port=cport, body=body, content_type=ctype))
    ok = await _final(loop, cli)
    assert ok.startswith("SIP/2.0 200"), ok

    # ---- the answer ----
    answer = src.parse_answer(ok)
    assert len(answer) == 2
    answer_keys = []
    for m, label in zip(answer, ("1", "2")):
        assert m["profile"] == "RTP/SAVP"
        assert m["fmts"] == ["0"]
        assert "rtpmap:0 PCMU/8000" in m["a"], m["a"]
        assert "recvonly" in m["a"]
        assert f"label:{label}" in m["a"]
        (crypto,) = [a for a in m["a"] if a.startswith("crypto:")]
        tag, suite, inline = crypto[len("crypto:"):].split()
        assert (tag, suite) == ("1", src.SUITE)
        answer_keys.append(inline[len("inline:"):])
    assert not set(answer_keys) & set(keys), "answer must carry our own keys"
    assert answer_keys[0] != answer_keys[1]
    assert answer[0]["port"] != answer[1]["port"]

    # ---- encrypted media: each label with its own key and SSRC ----
    rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sent = {}
    for idx, (m, key, ssrc) in enumerate(zip(answer, keys, SSRCS)):
        ctx = SRTPContext(src.SUITE, key)
        sent[m["port"]] = b""
        for seq in range(25):
            if seq in (10, 11, 12):
                # DTMF on the same SSRC and clock, as an SRC sends it.
                pkt = src.rtp_header(seq, 10 * 160, ssrc, pt=src.PT_DTMF) \
                    + src.dtmf_event(end=(seq == 12))
            else:
                payload = src.mulaw_tone(phase=seq + idx)
                sent[m["port"]] += payload
                pkt = src.rtp_header(seq, seq * 160, ssrc) + payload
            rtp.sendto(_protect(ctx, pkt), ("127.0.0.1", m["port"]))
    await asyncio.sleep(0.2)

    session = server.sessions[call_id]
    stats = {rec.local_port: rec.stats() for rec in session.recorders.values()}
    await loop.sock_sendall(cli, src.request(
        "BYE", "sip:recorder@127.0.0.1", call_id, 2,
        via_host="127.0.0.1", via_port=cport, to_tag="x"))
    session = await asyncio.wait_for(done, 3)
    await server.stop()
    cli.close()
    rtp.close()

    for m in answer:
        st = stats[m["port"]]
        assert st["srtp"] == src.SUITE
        assert st["srtp_auth_failures"] == 0
        assert st["packet_count"] == 22
        assert st["codec"] == "PCMU"
        assert st["skipped_payload_types"] == {"101": 3}

    # Decoded as mu-law, byte for byte, per stream.
    by_port = {rec.local_port: rec.wav_path for rec in session.recorders.values()}
    for port, wav_path in by_port.items():
        with wave.open(wav_path) as w:
            pcm = w.readframes(w.getnframes())
        # The three telephone-event packets carry no audio, so their 60 ms
        # (480 samples) is silence: the WAV stays on the RTP timeline.
        audio = sent[port]
        expected = (audioop.ulaw2lin(audio[:10 * 160], 2) + b"\x00\x00" * 480
                    + audioop.ulaw2lin(audio[10 * 160:], 2))
        assert pcm == expected
        assert audioop.ulaw2lin(audio, 2) != audioop.alaw2lin(audio, 2)

    # ---- the vCon ----
    vcon = VConConverter(lawful_basis_config=cfg.lawful_basis,
                         media_config=cfg.media).convert_session_to_vcon(
        _session_data(session), session)
    assert vcon is not None
    text = json.dumps(vcon.vcon_dict)
    for secret in (*keys, *answer_keys):
        assert secret not in text, "SDES key leaked into the vCon"
    assert "inline:[redacted]" in text  # wire SDP kept, keys removed

    prov = [json.loads(a["body"]) for a in vcon.vcon_dict["attachments"]
            if a.get("purpose") == "stream_provenance"]
    assert {p["transport"] for p in prov} == {"RTP/SAVP"}
    assert {p["srtp_suite"] for p in prov} == {src.SUITE}

    # Label 1 is the callee's audio, label 2 the caller's (rs-metadata), not
    # stream order.
    parties = vcon.vcon_dict["parties"]
    sip_of = {p["label"]: parties[d["parties"][0]]["sip"]
              for p, d in zip(prov, vcon.vcon_dict["dialog"])}
    assert sip_of == {"1": src.CALLEE[1], "2": src.CALLER[1]}


def _protect(ctx: SRTPContext, packet: bytes) -> bytes:
    from tests.test_srtp import _protect as protect
    return protect(ctx, packet[:12], packet[12:], 0)


def _answer_for(sdp_text):
    from siprec_srs.siprec_parser import SIPRECParser
    streams = SIPRECParser().parse_sdp(sdp_text)
    answer = SIPRECServer(Config())._build_sdp_answer(
        "192.0.2.1", [(s, 5000) for s in streams])
    return streams, answer


def test_answer_keeps_standard_static_types():
    keys = (src.new_inline_key(),) * 2
    streams, sdp = _answer_for(src.offer_sdp("10.0.0.1", (4000, 4002), keys))
    assert streams[0]["codecs"] == {0: "PCMU", 101: "TELEPHONE-EVENT"}
    assert re.findall(r"m=audio \d+ (\S+) (\S+)", sdp) == [("RTP/SAVP", "0")] * 2
    assert sdp.count("a=rtpmap:0 PCMU/8000") == 2 and "PCMA" not in sdp

    streams, sdp = _answer_for(src.offer_sdp("10.0.0.1", (4000, 4002), keys,
                                             codec="PCMA"))
    assert streams[0]["codecs"] == {8: "PCMA", 101: "TELEPHONE-EVENT"}
    assert re.findall(r"m=audio \d+ (\S+) (\S+)", sdp) == [("RTP/SAVP", "8")] * 2
    assert sdp.count("a=rtpmap:8 PCMA/8000") == 2 and "PCMU" not in sdp

    # Both offered: the first one we can record is answered.
    _, sdp = _answer_for("v=0\r\nc=IN IP4 0.0.0.0\r\n"
                         "m=audio 4000 RTP/AVP 0 8 101\r\na=rtpmap:0 PCMU/8000\r\n"
                         "a=rtpmap:8 PCMA/8000\r\na=rtpmap:101 telephone-event/8000\r\n")
    assert "m=audio 5000 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000" in sdp


def test_rtpmap_name_wins_over_a_remapped_static_number():
    """RFC 4566: the rtpmap names the encoding. An offer that names payload
    type 8 PCMU is answered and decoded as PCMU. No known source sends this
    in production, but the rule stays general."""
    _, sdp = _answer_for("v=0\r\nc=IN IP4 0.0.0.0\r\n"
                         "m=audio 4000 RTP/AVP 8\r\na=rtpmap:8 PCMU/8000\r\n")
    assert "a=rtpmap:8 PCMU/8000" in sdp and "PCMA" not in sdp


@pytest.mark.parametrize("codecs", [{8: "PCMA"}, {}])
def test_payload_type_8_is_decoded_as_alaw(codecs):
    """PCMA on 8, whether the offer maps it or leaves it to the static table."""
    from siprec_srs.rtp_recorder import RTPRecorder

    class _Wave:
        frames = b""

        def writeframes(self, b):
            _Wave.frames += b
    rec = RTPRecorder("s", "/dev/null", payload_codecs=codecs)
    rec._wave = _Wave()
    payload = src.mulaw_tone()
    rec.handle_packet(src.rtp_header(1, 160, 0x1234, pt=8) + payload, now=0.0)
    assert rec.codec == "PCMA"
    assert _Wave.frames == audioop.alaw2lin(payload, 2)
    assert _Wave.frames != audioop.ulaw2lin(payload, 2)


def test_static_type_without_rtpmap_falls_back():
    from siprec_srs.siprec_parser import SIPRECParser
    (s,) = SIPRECParser().parse_sdp(
        "v=0\r\nc=IN IP4 1.2.3.4\r\nm=audio 4000 RTP/AVP 8 0\r\n")
    assert s["codecs"] == {8: "PCMA", 0: "PCMU"}
