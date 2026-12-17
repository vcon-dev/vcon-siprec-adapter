"""
`c=IN IP4 0.0.0.0` in every offer, and a hold that pauses one party.

A UCaaS SIPREC source confirmed its production shape: the connection line is
`0.0.0.0` in the initial offer, on hold and on resume alike; a hold is a
re-INVITE setting the paused party's stream to `a=inactive` while the other
stream stays `a=sendonly`; resume sets it back. One recording session runs
to a single BYE.

`0.0.0.0` was the old RFC 2543 way to signal hold, and it is not a usable
RTP destination. The SRS must read neither meaning into it: direction comes
from the direction attributes only, the SRS never sends media anywhere, and
it records whatever arrives on the port it answered, from any address.
"""

import asyncio
import socket
import wave

import pytest

from siprec_srs.config import Config, ServerConfig
from siprec_srs.siprec_parser import SIPRECParser
from siprec_srs.sip_server import SIPRECServer
from tests.fixtures import srtp_source as src
from tools.synthetic_siprec_source import SyntheticSource

KEYS = (src.new_inline_key(), src.new_inline_key())


def test_zero_connection_is_not_a_hold_and_not_an_address():
    parser = SIPRECParser()
    initial = parser.parse_sdp(src.offer_sdp("10.1.2.3", (4000, 4002), KEYS))
    assert [s["connection"] for s in initial] == ["0.0.0.0", "0.0.0.0"]
    assert [s["direction"] for s in initial] == ["sendonly", "sendonly"]

    held = parser.parse_sdp(src.offer_sdp("10.1.2.3", (4000, 4002), KEYS,
                                          direction=["inactive", "sendonly"], version=2))
    assert [s["direction"] for s in held] == ["inactive", "sendonly"]

    server = SIPRECServer(Config())
    answer = server._build_sdp_answer("198.51.100.5", [(s, 6000) for s in initial])
    assert "c=IN IP4 198.51.100.5" in answer and "0.0.0.0" not in answer
    assert answer.count("a=recvonly") == 2
    answer = server._build_sdp_answer("198.51.100.5", [(s, 6000) for s in held])
    assert answer.index("a=inactive") < answer.index("a=recvonly")   # stream order kept


@pytest.mark.asyncio
async def test_one_party_hold_and_resume_with_zero_connection_over_loopback():
    cfg = Config(server=ServerConfig(listen_address="127.0.0.1", sip_port_udp=0,
                                     sip_port_tcp=0, sip_port_tls=0))
    server = SIPRECServer(cfg)
    await server.start()
    done = asyncio.get_running_loop().create_future()

    async def on_complete(session):
        if not done.done():
            done.set_result(session)
    server.set_session_complete_callback(on_complete)
    port = server._udp_transports[0].get_extra_info("sockname")[1]
    source = SyntheticSource("127.0.0.1", port, transport="UDP")
    sent_after_swap = 0
    try:
        await source.open()
        seg = await source.start_segment()
        first_answer = seg.answer
        assert all(m["conn"] == "127.0.0.1" for m in first_answer)
        assert all("recvonly" in m["a"] for m in first_answer)
        await source.talk(seg, 0.3, dtmf_at=3)

        # Hold: the paused party's stream inactive, the other still sending.
        resp = await source.hold(seg, streams=(0,))
        assert resp.code == 200
        held = src.parse_answer(resp.text)
        assert [m["port"] for m in held] == [m["port"] for m in first_answer]
        assert "inactive" in held[0]["a"] and "recvonly" in held[1]["a"]
        session = server.sessions[seg.call_id]
        assert [s["direction"] for s in session.media_streams] == ["inactive", "sendonly"]
        await source.talk(seg, 0.4)                      # only stream 1 sends

        # The SRC's media may come back from another address: send the rest
        # of the call from a new socket.
        source.rtp.close()
        source.rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        source.rtp.bind(("127.0.0.1", 0))

        resp = await source.resume(seg)
        assert resp.code == 200
        resumed = src.parse_answer(resp.text)
        assert [m["port"] for m in resumed] == [m["port"] for m in first_answer]
        assert all("recvonly" in m["a"] for m in resumed)
        before = list(seg.packets)
        await source.talk(seg, 0.3)
        sent_after_swap = sum(seg.packets) - sum(before)
        await asyncio.sleep(0.1)

        assert len(server.sessions) == 1                 # still one session
        stats = [session.recorders[s["stream_id"]].stats()
                 for s in session.media_streams]
        bye = await source.bye(seg)
        assert bye.code == 200
        session = await asyncio.wait_for(done, 3)
    finally:
        await source.close()
        await server.stop()

    assert session.end_reason == "bye" and server.sessions == {}
    assert len(session.recorders) == 2 and len(session.media_streams) == 2
    assert {s["connection"] for s in session.media_streams} == {"0.0.0.0"}
    assert sent_after_swap == 2 * 15

    expected = source.expected_samples(seg)
    for i, st in enumerate(stats):
        # Every audio packet recorded, including those from the new address.
        assert st["packet_count"] == seg.packets[i], (i, st)
        assert st["srtp_auth_failures"] == 0
        assert st["samples_written"] == expected[i], (i, st, expected)
        assert st["silence_samples"] == source.expected_silence(seg)[i], (i, st)
    # The held party's stream carries the hold as silence; the other kept
    # talking. Both share the call's one timeline, so they are equally long.
    silence = source.expected_silence(seg)
    assert silence[0] - silence[1] >= int(0.4 / 0.02) * 160
    assert expected[0] == expected[1]
    for i, path in enumerate(session.get_audio_files()[s["stream_id"]]
                             for s in session.media_streams):
        with wave.open(path) as w:
            assert w.getnframes() == expected[i]
