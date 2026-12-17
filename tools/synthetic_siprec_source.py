#!/usr/bin/env python3
"""
A synthetic SIPREC recording client (SRC) shaped like a UCaaS source.

Plays the source's interface against an SRS, end to end, in the shape the
source confirmed for production:

* SIP over TLS (or TCP/UDP), digest auth answered from a 401 challenge,
  `Require: siprec`, a multipart body of SDP and rs-metadata, a session
  header that stays the same across the transfer segments of one call;
* two `sendonly` `RTP/SAVP` m-lines with standard static payload types:
  `0 101`, `a=rtpmap:0 PCMU/8000` (or PCMA on 8 when asked),
  `telephone-event` on 101, one SDES `AES_CM_128_HMAC_SHA1_80` key per
  m-line, `a=label:1` / `a=label:2`;
* `c=IN IP4 0.0.0.0` in every offer, the initial one, the hold and the
  resume alike: it is not a hold and not where the media comes from;
* RFC 7865 metadata with a vendor extension block carrying account, user,
  calling number, call type and system name;
* paced SRTP media with a per-stream timestamp clock that keeps running
  across a hold, telephone-event packets in place of audio for a key press;
* hold by re-INVITE that sets only the paused party's stream to
  `a=inactive` while the other stream keeps sending; resume sets it back to
  `a=sendonly` (same keys unless a rekey is asked for);
* one recording session per call ending in a single BYE; optionally, a
  transfer as a new SIPREC session with the same session header and no BYE
  on the previous segment.

Run against an SRS:

    SIPREC_SOURCE_DIGEST_PASSWORD=... python3 tools/synthetic_siprec_source.py \\
        --host srs.example.net --port 5061 --transport tls --ca ca.pem \\
        --digest-user recording-source --account-id <uuid> --hold 3

The test suite drives the same code (tests/test_synthetic_source.py).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import os
import re
import socket
import ssl
import struct
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):  # run as a script from a checkout
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from siprec_srs.sip_auth import digest_response, parse_digest  # noqa: E402
from siprec_srs.srtp import SRTPContext  # noqa: E402

# ---------------------------------------------------------------------------
# The source's wire format
# ---------------------------------------------------------------------------

SUITE = "AES_CM_128_HMAC_SHA1_80"
PT_AUDIO = 0          # PCMU, RFC 3551 static type
PT_PCMA = 8           # PCMA, RFC 3551 static type
PT_DTMF = 101
CODECS = {"PCMU": PT_AUDIO, "PCMA": PT_PCMA}
PTIME = 0.02
SAMPLES = 160

# Protocol identifiers the source sends. The SRS does not hard-code them; its
# side lives in config/ucaas-siprec-source.example.yaml.
VENDOR_NS = "http://www.metaswitch.com/sbc/recording/V1.0"
SESSION_HEADER = "X-Alianza-Recording-Session-Id"

# participant_id / stream_id values are opaque base64 strings in the
# source's example; these are made up in the same shape.
CALLER = ("okpwGCOIEfGU8gBQVpIAMg==", "sip:3615550123@10.0.0.31")
CALLEE = ("okpwGCOIEfGU8gBQVpIAMw==", "sip:3615550456@10.0.0.31")
TRANSFER_TARGET = ("okpwGCOIEfGU8gBQVpIANA==", "sip:3615550789@10.0.0.31")
STREAM_1 = "okpxWCOIEfGU8gBQVpIAMg=="
STREAM_2 = "okpxWCOIEfGU8gBQVpIAMw=="


def new_inline_key() -> str:
    """A fresh 30-byte master key + salt, base64, as an SRC would send."""
    return base64.b64encode(os.urandom(30)).decode()


def offer_sdp(ip: str, ports: Sequence[int], keys: Sequence[str],
              labels: Sequence[str] = ("1", "2"),
              direction="sendonly", version: int = 1,
              conn: str = "0.0.0.0", codec: str = "PCMU") -> str:
    """The source's SDP offer.

    `direction` is one value for every m-line or one per m-line (a hold
    pauses one party's stream). `conn` is the session connection address;
    the source sends `0.0.0.0` in every offer. `ip` goes in the origin line.
    """
    directions = [direction] * len(ports) if isinstance(direction, str) else list(direction)
    pt = CODECS[codec]
    lines = [
        "v=0",
        f"o=orch {version} {version} IN IP4 {ip}",
        "s=-",
        f"c=IN IP4 {conn}",
        "t=0 0",
    ]
    for port, key, label, d in zip(ports, keys, labels, directions):
        lines += [
            f"m=audio {port} RTP/SAVP {pt} {PT_DTMF}",
            f"a=rtpmap:{pt} {codec}/8000",
            f"a=rtpmap:{PT_DTMF} telephone-event/8000",
            "a=ptime:20",
            f"a=crypto:1 {SUITE} inline:{key}",
            f"a=label:{label}",
            f"a={d}",
        ]
    return "\r\n".join(lines) + "\r\n"


def rs_metadata(session_id: str = "okpvyCOIEfGU8gBQVpIAMg==",
                start_time: str = "2026-12-01T15:00:00Z",
                ns_decls: str = "", extension_xml: str = "",
                caller: Optional[Tuple[str, str]] = None,
                callee: Optional[Tuple[str, str]] = None) -> str:
    """RFC 7865 metadata. Label 1 is sent by the callee, label 2 by the caller,
    so a consumer that maps streams by order gets it wrong.

    `ns_decls` adds namespace declarations to `<recording>`; `extension_xml`
    is appended as the last child of `<recording>`, where the vendor block
    sits.
    """
    caller_pid, caller_aor = caller or CALLER
    callee_pid, callee_aor = callee or CALLEE
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<recording xmlns="urn:ietf:params:xml:ns:recording:1"{' ' + ns_decls if ns_decls else ''}>
  <datamode>complete</datamode>
  <session session_id="{session_id}">
    <start-time>{start_time}</start-time>
  </session>
  <participant participant_id="{caller_pid}">
    <nameID aor="{caller_aor}"/>
  </participant>
  <participant participant_id="{callee_pid}">
    <nameID aor="{callee_aor}"/>
  </participant>
  <stream stream_id="{STREAM_1}"
    session_id="{session_id}">
    <label>1</label>
  </stream>
  <stream stream_id="{STREAM_2}"
    session_id="{session_id}">
    <label>2</label>
  </stream>
  <participantsessionassoc participant_id="{caller_pid}" session_id="{session_id}">
    <associate-time>{start_time}</associate-time>
  </participantsessionassoc>
  <participantsessionassoc participant_id="{callee_pid}" session_id="{session_id}">
    <associate-time>{start_time}</associate-time>
  </participantsessionassoc>
  <participantstreamassoc participant_id="{caller_pid}">
    <send>{STREAM_2}</send>
    <recv>{STREAM_1}</recv>
  </participantstreamassoc>
  <participantstreamassoc participant_id="{callee_pid}">
    <send>{STREAM_1}</send>
    <recv>{STREAM_2}</recv>
  </participantstreamassoc>{extension_xml}
</recording>"""


def vendor_block(account_id: str, user_id: str, calling_number: str,
                 call_type: str = "interconnect",
                 system_name: str = "orchestration", extra: str = "") -> Tuple[str, str]:
    """(namespace declaration, extension XML) for rs_metadata().

    The block is a direct child of <recording>; its inner elements are
    unprefixed, so they sit in the default (RFC 7865) namespace.
    """
    xml = f"""
  <msw:extensiondata>
    <metaswitchRecordingMetadata>
      <callType>{call_type}</callType>
      <callingPartyNumber>{calling_number}</callingPartyNumber>
      <systemName>{system_name}</systemName>
      <accountId>{account_id}</accountId>
      <userId>{user_id}</userId>{extra}
    </metaswitchRecordingMetadata>
  </msw:extensiondata>"""
    return f'xmlns:msw="{VENDOR_NS}"', xml


def source_metadata(account_id: str, user_id: str = "user-0001",
                    calling_number: str = "3615550123", **kw) -> str:
    """rs-metadata with the vendor block; the caller's AOR user is the
    calling number."""
    ns, ext = vendor_block(account_id, user_id, calling_number)
    return rs_metadata(ns_decls=ns, extension_xml=ext, **kw)


def multipart(sdp: str, xml: str, boundary: str = "SIPREC-boundary") -> Tuple[bytes, str]:
    body = (
        f"--{boundary}\r\nContent-Type: application/sdp\r\n\r\n{sdp}\r\n"
        f"--{boundary}\r\nContent-Type: application/rs-metadata+xml\r\n"
        f"Content-Disposition: recording-session\r\n\r\n{xml}\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    return body, f"multipart/mixed;boundary={boundary}"


def request(method: str, ruri: str, call_id: str, cseq: int, *,
            via_host: str, via_port: int, transport: str = "UDP",
            from_tag: str = "srctag", to_tag: Optional[str] = None,
            body: bytes = b"", content_type: Optional[str] = None,
            extra_headers: Sequence[Tuple[str, str]] = (),
            cseq_method: Optional[str] = None) -> bytes:
    to = f"<{ruri}>" + (f";tag={to_tag}" if to_tag else "")
    hdrs: List[Tuple[str, str]] = [
        ("Via", f"SIP/2.0/{transport} {via_host}:{via_port};"
                f"branch=z9hG4bK{uuid.uuid4().hex[:10]};rport"),
        ("Max-Forwards", "70"),
        ("From", f"<sip:src@{via_host}>;tag={from_tag}"),
        ("To", to),
        ("Call-ID", call_id),
        ("CSeq", f"{cseq} {cseq_method or method}"),
        ("Contact", f"<sip:{via_host}:{via_port};transport={transport.lower()}>"),
    ]
    if method == "INVITE":
        hdrs.append(("Require", "siprec"))
    hdrs.extend(extra_headers)
    if content_type:
        hdrs.append(("Content-Type", content_type))
    hdrs.append(("Content-Length", str(len(body))))
    head = f"{method} {ruri} SIP/2.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs)
    return (head + "\r\n").encode() + body


def rtp_header(seq: int, ts: int, ssrc: int, pt: int = PT_AUDIO,
               marker: bool = False) -> bytes:
    return struct.pack(">BBHII", 0x80, (0x80 if marker else 0) | pt,
                       seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc)


def mulaw_tone(n: int = SAMPLES, phase: int = 0) -> bytes:
    """Non-silent G.711 bytes; mu-law and A-law decodings of these differ."""
    return bytes(((i + phase) * 7) & 0xFF for i in range(n))


def dtmf_event(event: int = 5, end: bool = False, duration: int = SAMPLES) -> bytes:
    """RFC 4733 telephone-event payload."""
    return struct.pack(">BBH", event, (0x80 if end else 0) | 10, duration)


def parse_answer(text: str) -> List[Dict[str, object]]:
    """Per m-line view of an SDP answer: port, profile, fmts, attrs, conn."""
    body = text.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in text else text
    conn = None
    out: List[Dict[str, object]] = []
    for line in body.replace("\r\n", "\n").split("\n"):
        if line.startswith("c=IN IP4 "):
            if out:
                out[-1]["conn"] = line.split()[2]
            else:
                conn = line.split()[2]
        elif line.startswith("m=audio"):
            f = line[2:].split()
            out.append({"port": int(f[1]), "profile": f[2], "fmts": f[3:], "a": [],
                        "conn": conn})
        elif line.startswith("a=") and out:
            out[-1]["a"].append(line[2:])
    return out


# ---------------------------------------------------------------------------
# SIP transport
# ---------------------------------------------------------------------------

class Response:
    def __init__(self, raw: bytes):
        self.text = raw.decode("utf-8", "replace")
        head = self.text.split("\r\n\r\n", 1)[0].split("\r\n")
        parts = head[0].split(" ", 2)
        self.code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        self.headers = [tuple(x.strip() for x in line.split(":", 1))
                        for line in head[1:] if ":" in line]

    def get_all(self, name: str) -> List[str]:
        return [v for k, v in self.headers if k.lower() == name.lower()]

    def get(self, name: str) -> str:
        values = self.get_all(name)
        return values[0] if values else ""


class _Transport:
    """One SIP connection to the SRS (stream) or one UDP socket."""

    def __init__(self, host: str, port: int, transport: str,
                 ssl_ctx: Optional[ssl.SSLContext], server_hostname: Optional[str]):
        self.host, self.port, self.transport = host, port, transport.upper()
        self.ssl_ctx, self.server_hostname = ssl_ctx, server_hostname
        self.local_host, self.local_port = "127.0.0.1", 0

    async def open(self):
        if self.transport == "UDP":
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.connect((self.host, self.port))
            self.sock.setblocking(False)
            self.local_host, self.local_port = self.sock.getsockname()[:2]
            return
        self.reader, self.writer = await asyncio.open_connection(
            self.host, self.port, ssl=self.ssl_ctx if self.transport == "TLS" else None,
            server_hostname=self.server_hostname if self.transport == "TLS" else None)
        self.local_host, self.local_port = self.writer.get_extra_info("sockname")[:2]

    async def send(self, data: bytes):
        if self.transport == "UDP":
            await asyncio.get_running_loop().sock_sendall(self.sock, data)
        else:
            self.writer.write(data)
            await self.writer.drain()

    async def recv(self, timeout: float) -> Response:
        if self.transport == "UDP":
            data = await asyncio.wait_for(
                asyncio.get_running_loop().sock_recv(self.sock, 65535), timeout)
            return Response(data)
        head = await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), timeout)
        if not head.strip():
            return await self.recv(timeout)   # CRLF keepalive pong
        m = re.search(rb"(?im)^(?:content-length|l)\s*:\s*(\d+)", head)
        n = int(m.group(1)) if m else 0
        body = await asyncio.wait_for(self.reader.readexactly(n), timeout) if n else b""
        return Response(head + body)

    async def close(self):
        if self.transport == "UDP":
            self.sock.close()
            return
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except (ConnectionError, ssl.SSLError):
            pass


# ---------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------

@dataclass
class Segment:
    """One SIPREC session (one transfer segment) and its media state."""
    call_id: str
    rs_session_id: str
    callee: Tuple[str, str]
    keys: List[str]
    cseq: int = 1
    version: int = 1
    to_tag: Optional[str] = None
    answer: List[Dict[str, object]] = field(default_factory=list)
    ssrcs: Tuple[int, int] = field(default_factory=lambda: (
        int.from_bytes(os.urandom(4), "big"), int.from_bytes(os.urandom(4), "big")))
    contexts: List[SRTPContext] = field(default_factory=list)
    # One sampling clock for the call: a packet's timestamp is the 20 ms
    # slot it is sent in, counted from the call's first packet, so a paused
    # stream's clock runs on and both streams share one timeline.
    t0: Optional[float] = None
    next_slot: int = 0          # first 20 ms slot not yet used by any stream
    # Per stream (index 0 is label 1, the callee's audio; 1 is the caller's).
    directions: List[str] = field(default_factory=lambda: ["sendonly", "sendonly"])
    seq: List[int] = field(default_factory=lambda: [0, 0])
    first_ts: List[Optional[int]] = field(default_factory=lambda: [None, None])
    last_ts: List[Optional[int]] = field(default_factory=lambda: [None, None])
    dtmf_ts: List[int] = field(default_factory=lambda: [0, 0])
    packets: List[int] = field(default_factory=lambda: [0, 0])       # audio
    dtmf_packets: List[int] = field(default_factory=lambda: [0, 0])  # telephone-event


class SyntheticSource:
    def __init__(self, host: str, port: int, *, transport: str = "TLS",
                 ssl_ctx: Optional[ssl.SSLContext] = None,
                 server_hostname: Optional[str] = None,
                 ruri: Optional[str] = None,
                 digest_user: Optional[str] = None,
                 digest_password: Optional[str] = None,
                 account_id: str = "00000000-0000-4000-8000-000000000000",
                 user_id: str = "user-0001", calling_number: str = "3615550123",
                 logical_call_id: Optional[str] = None,
                 rtp_host: Optional[str] = None, timeout: float = 5.0,
                 codec: str = "PCMU"):
        self.sip = _Transport(host, port, transport, ssl_ctx, server_hostname)
        self.ruri = ruri or f"sip:recorder@{host}:{port}" + (
            ";transport=tls" if transport.upper() == "TLS" else "")
        self.digest_user, self.digest_password = digest_user, digest_password
        self.account_id, self.user_id = account_id, user_id
        self.calling_number = calling_number
        self.logical_call_id = logical_call_id or str(uuid.uuid4())
        self.timeout = timeout
        self.rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rtp.bind((rtp_host or "0.0.0.0", 0))
        # Address offered for media: the one given, else the local end of the
        # SIP connection (known once it is open).
        self.rtp_host = rtp_host if rtp_host not in (None, "0.0.0.0") else None
        self.codec = codec
        self.log: List[str] = []       # status lines of every final response
        self.challenges = 0

    async def open(self):
        await self.sip.open()

    async def close(self):
        self.rtp.close()
        await self.sip.close()

    # -- signalling --
    def _req(self, method: str, seg: Segment, cseq: int, body: bytes = b"",
             content_type: Optional[str] = None, auth: Optional[str] = None,
             to_tag: Optional[str] = None, cseq_method: Optional[str] = None) -> bytes:
        extra = [(SESSION_HEADER, self.logical_call_id)] if method == "INVITE" else []
        if auth:
            extra.append(("Authorization", auth))
        return request(method, self.ruri, seg.call_id, cseq,
                       via_host=self.sip.local_host, via_port=self.sip.local_port,
                       transport=self.sip.transport, to_tag=to_tag,
                       body=body, content_type=content_type, extra_headers=extra,
                       cseq_method=cseq_method)

    async def _final(self) -> Response:
        while True:
            r = await self.sip.recv(self.timeout)
            if r.code >= 200:
                self.log.append(r.text.split("\r\n", 1)[0])
                return r

    async def _invite(self, seg: Segment) -> Response:
        sdp = offer_sdp(self.rtp_host or self.sip.local_host,
                        [self.rtp.getsockname()[1]] * 2, seg.keys,
                        direction=seg.directions, version=seg.version,
                        codec=self.codec)
        xml = source_metadata(self.account_id, self.user_id, self.calling_number,
                              session_id=seg.rs_session_id, callee=seg.callee)
        body, ctype = multipart(sdp, xml)
        auth = None
        for _ in range(3):
            await self.sip.send(self._req("INVITE", seg, seg.cseq, body, ctype,
                                          auth=auth, to_tag=seg.to_tag))
            resp = await self._final()
            # ACK the final response (RFC 3261 17.1.1.3 / 13.2.2.4).
            tag = re.search(r";tag=([^;\s]+)", resp.get("To"))
            await self.sip.send(self._req("ACK", seg, seg.cseq,
                                          to_tag=tag.group(1) if tag else seg.to_tag,
                                          cseq_method="ACK"))
            seg.cseq += 1
            if resp.code == 401 and self.digest_user:
                self.challenges += 1
                challenges = [parse_digest(v) for v in resp.get_all("WWW-Authenticate")]
                ch = next((c for c in challenges if c and c.get("algorithm", "MD5") == "MD5"),
                          challenges[0])
                auth = digest_response(self.digest_user, self.digest_password or "",
                                       ch["realm"], ch["nonce"], "INVITE", self.ruri,
                                       algorithm=ch.get("algorithm", "MD5"))
                continue
            if resp.code == 200 and tag:
                seg.to_tag = tag.group(1)
            return resp
        return resp

    async def start_segment(self, callee: Tuple[str, str] = CALLEE) -> Segment:
        """A new SIPREC session: new Call-ID and metadata session, same
        session header. A previous segment gets no BYE, as the source does."""
        seg = Segment(call_id=f"{uuid.uuid4().hex}@synthetic-src",
                      rs_session_id=base64.b64encode(os.urandom(16)).decode(),
                      callee=callee, keys=[new_inline_key(), new_inline_key()])
        resp = await self._invite(seg)
        if resp.code != 200:
            raise RuntimeError(f"INVITE refused: {resp.text.splitlines()[0]}")
        seg.answer = parse_answer(resp.text)
        seg.contexts = [SRTPContext(SUITE, k) for k in seg.keys]
        return seg

    async def hold(self, seg: Segment, streams: Sequence[int] = (0,)) -> Response:
        """Re-INVITE pausing one party: its stream goes `inactive`, the
        other stays `sendonly`. `c=` stays `0.0.0.0` as in every offer."""
        seg.version += 1
        for i in streams:
            seg.directions[i] = "inactive"
        return await self._invite(seg)

    async def resume(self, seg: Segment, rekey: bool = False) -> Response:
        """Re-INVITE setting every stream back to `sendonly`."""
        seg.version += 1
        seg.directions = ["sendonly"] * len(seg.directions)
        if rekey:
            seg.keys = [new_inline_key(), new_inline_key()]
        resp = await self._invite(seg)
        if resp.code == 200:
            seg.answer = parse_answer(resp.text)
            if rekey:
                seg.contexts = [SRTPContext(SUITE, k) for k in seg.keys]
        return resp

    async def bye(self, seg: Segment) -> Response:
        await self.sip.send(self._req("BYE", seg, seg.cseq, to_tag=seg.to_tag))
        seg.cseq += 1
        return await self._final()

    # -- media --
    async def talk(self, seg: Segment, seconds: float, dtmf_at: Optional[int] = None,
                   streams: Optional[Sequence[int]] = None):
        """Paced SRTP on the streams that are `sendonly` (or those given).

        Timestamps come from the call's one sampling clock (see `Segment`),
        so a stream that was paused resumes at the timestamp real time has
        reached, as a real SRC's would. Media goes to the port in the SRS's
        answer, at the address of the answer's `c=` line.
        """
        if streams is None:
            streams = [i for i, d in enumerate(seg.directions) if d == "sendonly"]
        pt = CODECS[self.codec]
        n = int(round(seconds / PTIME))
        now = time.monotonic()
        if seg.t0 is None:
            seg.t0 = now
        # Start at the next whole slot of the call's clock that no packet has
        # used yet, so slots never repeat and timestamps stay exact.
        k0 = max(math.ceil((now - seg.t0) / PTIME - 1e-9), seg.next_slot)
        for k in range(n):
            slot = k0 + k
            delay = seg.t0 + slot * PTIME - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            ts = slot * SAMPLES
            dtmf = dtmf_at is not None and dtmf_at <= k < dtmf_at + 3
            for i in streams:
                m, ctx, ssrc = seg.answer[i], seg.contexts[i], seg.ssrcs[i]
                if seg.first_ts[i] is None:
                    seg.first_ts[i] = ts
                if dtmf:
                    # RFC 4733: every packet of one event carries its start.
                    if k == dtmf_at:
                        seg.dtmf_ts[i] = ts
                    pkt = rtp_header(seg.seq[i], seg.dtmf_ts[i], ssrc, pt=PT_DTMF) + \
                        dtmf_event(end=(k == dtmf_at + 2))
                    seg.dtmf_packets[i] += 1
                else:
                    pkt = rtp_header(seg.seq[i], ts, ssrc, pt=pt) + \
                        mulaw_tone(phase=seg.seq[i] + i)
                    seg.packets[i] += 1
                self.rtp.sendto(ctx.protect(pkt), (m.get("conn") or self.sip.host, m["port"]))
                seg.seq[i] += 1
                seg.last_ts[i] = ts
        seg.next_slot = k0 + n

    @staticmethod
    def expected_samples(seg: Segment) -> List[int]:
        """WAV length, per stream, the SRS should write for this segment: the
        span of the stream's timeline from its first packet to its last."""
        return [0 if f is None else last + SAMPLES - f
                for f, last in zip(seg.first_ts, seg.last_ts)]

    @classmethod
    def expected_silence(cls, seg: Segment) -> List[int]:
        """Of that, the samples the SRS fills in: holds, gaps between talk
        spurts, and the time telephone-event packets cover."""
        return [span - p * SAMPLES
                for span, p in zip(cls.expected_samples(seg), seg.packets)]


async def run_call(source: SyntheticSource, *, talk: float = 0.5, hold: float = 0.0,
                   transfer: bool = False, dtmf: bool = True,
                   rekey: bool = False) -> Dict[str, object]:
    """One call: talk, an optional hold of one party (the other keeps
    talking) and resume, an optional transfer, then a single BYE."""
    await source.open()
    try:
        segments = [await source.start_segment(CALLEE)]
        await source.talk(segments[0], talk, dtmf_at=5 if dtmf else None)
        if hold:
            await source.hold(segments[0], streams=(0,))
            await source.talk(segments[0], hold)           # the other party only
            await source.resume(segments[0], rekey=rekey)
            await source.talk(segments[0], talk)
        if transfer:
            segments.append(await source.start_segment(TRANSFER_TARGET))
            await source.talk(segments[1], talk)
        bye = await source.bye(segments[-1])
    finally:
        await source.close()
    return {
        "logical_call_id": source.logical_call_id,
        "call_ids": [s.call_id for s in segments],
        "expected_samples": [source.expected_samples(s) for s in segments],
        "auth_challenges": source.challenges,
        "final_responses": source.log,
        "bye": bye.code,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=5061)
    ap.add_argument("--transport", default="tls", choices=["tls", "tcp", "udp"])
    ap.add_argument("--ca", help="CA bundle to verify the SRS certificate")
    ap.add_argument("--insecure", action="store_true",
                    help="do not verify the SRS certificate (lab only)")
    ap.add_argument("--client-cert", help="PEM certificate for mutual TLS")
    ap.add_argument("--client-key", help="PEM key for mutual TLS")
    ap.add_argument("--server-name", help="TLS SNI / name to verify (default: --host)")
    ap.add_argument("--ruri", help="Request-URI (default sip:recorder@host:port)")
    ap.add_argument("--digest-user")
    ap.add_argument("--account-id", default="00000000-0000-4000-8000-000000000000")
    ap.add_argument("--user-id", default="user-0001")
    ap.add_argument("--calling-number", default="3615550123")
    ap.add_argument("--rtp-host", default=None,
                    help="address to offer for RTP (default: the SIP connection's "
                         "local address)")
    ap.add_argument("--talk", type=float, default=2.0, help="seconds per talk spurt")
    ap.add_argument("--hold", type=float, default=0.0,
                    help="hold one party for this many seconds while the other "
                         "keeps talking, then resume")
    ap.add_argument("--rekey", action="store_true",
                    help="send new SDES keys on resume")
    ap.add_argument("--codec", default="PCMU", choices=sorted(CODECS),
                    help="PCMU on payload type 0 (default) or PCMA on 8")
    ap.add_argument("--transfer", action="store_true",
                    help="start a second segment with no BYE on the first")
    args = ap.parse_args(argv)

    ctx = None
    if args.transport == "tls":
        ctx = ssl.create_default_context(cafile=args.ca)
        if args.insecure:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        if args.client_cert:
            ctx.load_cert_chain(args.client_cert, args.client_key)
    source = SyntheticSource(
        args.host, args.port, transport=args.transport, ssl_ctx=ctx,
        server_hostname=args.server_name or args.host, ruri=args.ruri,
        digest_user=args.digest_user,
        digest_password=os.getenv("SIPREC_SOURCE_DIGEST_PASSWORD"),
        account_id=args.account_id, user_id=args.user_id,
        calling_number=args.calling_number, rtp_host=args.rtp_host,
        codec=args.codec)
    report = asyncio.run(run_call(source, talk=args.talk, hold=args.hold,
                                  transfer=args.transfer, rekey=args.rekey))
    print(json.dumps(report, indent=2))
    return 0 if report["bye"] == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
