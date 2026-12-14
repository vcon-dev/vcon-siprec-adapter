"""
Builders for a UCaaS SIPREC source's INVITE: two `sendonly` SRTP m-lines.

The offer shape follows the source's published example: `RTP/SAVP` with the
format list `8 101`, `a=rtpmap:8 PCMU/8000` (payload type 8 named mu-law,
although RFC 3551 assigns 8 to A-law), `telephone-event` on 101, `ptime:20`,
one SDES `a=crypto:1 AES_CM_128_HMAC_SHA1_80` per m-line, `a=label:1` and
`a=label:2`. Each m-line carries its own key.

The rs-metadata maps label 1 to the *second* participant on purpose, so a
test that passes cannot be relying on stream order.
"""

import base64
import os
import struct
import uuid
from typing import Dict, List, Optional, Sequence, Tuple

SUITE = "AES_CM_128_HMAC_SHA1_80"
PT_AUDIO = 8          # as offered; named PCMU by the rtpmap
PT_DTMF = 101


def new_inline_key() -> str:
    """A fresh 30-byte master key + salt, base64, as an SRC would send."""
    return base64.b64encode(os.urandom(30)).decode()


def offer_sdp(ip: str, ports: Sequence[int], keys: Sequence[str],
              labels: Sequence[str] = ("1", "2"),
              direction: str = "sendonly", version: int = 1) -> str:
    lines = [
        "v=0",
        f"o=orch {version} {version} IN IP4 {ip}",
        "s=-",
        f"c=IN IP4 {ip}",
        "t=0 0",
    ]
    for port, key, label in zip(ports, keys, labels):
        lines += [
            f"m=audio {port} RTP/SAVP {PT_AUDIO} {PT_DTMF}",
            f"a=rtpmap:{PT_AUDIO} PCMU/8000",
            f"a=rtpmap:{PT_DTMF} telephone-event/8000",
            "a=ptime:20",
            f"a=crypto:1 {SUITE} inline:{key}",
            f"a=label:{label}",
            f"a={direction}",
        ]
    return "\r\n".join(lines) + "\r\n"


# participant_id / stream_id values are opaque base64 strings in the source's
# example; these are made up in the same shape.
CALLER = ("okpwGCOIEfGU8gBQVpIAMg==", "sip:3615550123@10.0.0.31")
CALLEE = ("okpwGCOIEfGU8gBQVpIAMw==", "sip:3615550456@10.0.0.31")
STREAM_1 = "okpxWCOIEfGU8gBQVpIAMg=="
STREAM_2 = "okpxWCOIEfGU8gBQVpIAMw=="


def rs_metadata(session_id: str = "okpvyCOIEfGU8gBQVpIAMg==",
                start_time: str = "2026-12-01T15:00:00Z",
                ns_decls: str = "", extension_xml: str = "",
                caller: Tuple[str, str] = None, callee: Tuple[str, str] = None) -> str:
    """RFC 7865 metadata. Label 1 is sent by CALLEE, label 2 by CALLER.

    `ns_decls` adds namespace declarations to `<recording>`; `extension_xml`
    is appended as the last child of `<recording>`, where a vendor
    extension block sits.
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
            extra_headers: Sequence[Tuple[str, str]] = ()) -> bytes:
    to = f"<{ruri}>" + (f";tag={to_tag}" if to_tag else "")
    hdrs: List[Tuple[str, str]] = [
        ("Via", f"SIP/2.0/{transport} {via_host}:{via_port};"
                f"branch=z9hG4bK{uuid.uuid4().hex[:10]};rport"),
        ("Max-Forwards", "70"),
        ("From", f"<sip:src@{via_host}>;tag={from_tag}"),
        ("To", to),
        ("Call-ID", call_id),
        ("CSeq", f"{cseq} {method}"),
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


def mulaw_tone(n: int = 160, phase: int = 0) -> bytes:
    """Non-silent mu-law bytes; A-law decoding of these differs visibly."""
    return bytes(((i + phase) * 7) & 0xFF for i in range(n))


def dtmf_event(event: int = 5, end: bool = False, duration: int = 160) -> bytes:
    """RFC 4733 telephone-event payload."""
    return struct.pack(">BBH", event, (0x80 if end else 0) | 10, duration)


def parse_answer(text: str) -> List[Dict[str, object]]:
    """Per m-line view of an SDP answer: port, profile, fmts, attrs."""
    body = text.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in text else text
    out: List[Dict[str, object]] = []
    for line in body.replace("\r\n", "\n").split("\n"):
        if line.startswith("m=audio"):
            f = line[2:].split()
            out.append({"port": int(f[1]), "profile": f[2], "fmts": f[3:], "a": []})
        elif line.startswith("a=") and out:
            out[-1]["a"].append(line[2:])
    return out


# ---------------------------------------------------------------------------
# Vendor extension block and session header, as the source documents them
# ---------------------------------------------------------------------------

# The extension namespace and header name are protocol identifiers the source
# sends; the SRS itself does not hard-code either (see the profile example).
VENDOR_NS = "http://www.metaswitch.com/sbc/recording/V1.0"
SESSION_HEADER = "X-Alianza-Recording-Session-Id"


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


TRANSFER_TARGET = ("okpwGCOIEfGU8gBQVpIANA==", "sip:3615550789@10.0.0.31")


def source_metadata(account_id: str, user_id: str = "user-0001",
                    calling_number: str = "3615550123", **kw) -> str:
    """rs-metadata with the vendor block; CALLER's AOR user is 3615550123."""
    ns, ext = vendor_block(account_id, user_id, calling_number)
    return rs_metadata(ns_decls=ns, extension_xml=ext, **kw)
