"""
SIPREC Session Recording Server (SRS) as a minimal, receive-only SIP UAS.

No pjsua2. SIPREC is a one-way recording delivery: the recording client (SRC)
sends an INVITE carrying a multipart body (SDP offer + rs-metadata), streams
RTP to the ports we advertise, and ends with BYE. We only need to be a UAS
that answers, captures RTP to WAV, and reports the finished session. Signaling
runs over UDP / TCP / TLS; media is RTP or SDES-keyed SRTP (RFC 4568), chosen
per m-line by the offer's profile.

The finished session exposes `get_audio_files()` so it plugs straight into the
existing VConConverter without changes.
"""

import asyncio
import base64
import logging
import os
import ssl
import time
import tempfile
import uuid
from datetime import datetime, timezone
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

from .config import Config
from .siprec_parser import SIPRECParser, split_multipart
from .rtp_recorder import RTPRecorder
from .srtp import SRTPContext, SUITES, choose_crypto
from .source_metadata import extract_identifiers, keep_headers
from .sip_auth import (
    DigestAuthenticator,
    SourceAllowlist,
    build_server_ssl_context,
    client_name_allowed,
    peer_cert_names,
)

logger = logging.getLogger(__name__)

SessionCallback = Callable[["SIPRECSession"], Awaitable[None]]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SIPMessage:
    """A parsed SIP message (request or response)."""

    def __init__(self, start_line: str, headers: List[Tuple[str, str]], body: bytes):
        self.start_line = start_line
        self.headers = headers  # ordered, may repeat (e.g. Via)
        self.body = body
        parts = start_line.split(" ", 2)
        self.is_request = not start_line.startswith("SIP/2.0")
        self.method = parts[0].upper() if self.is_request else ""
        self.ruri = parts[1] if self.is_request and len(parts) > 1 else ""

    def get(self, name: str, default: str = "") -> str:
        name = name.lower()
        for k, v in self.headers:
            if k.lower() == name:
                return v
        return default

    def get_all(self, name: str) -> List[str]:
        name = name.lower()
        return [v for k, v in self.headers if k.lower() == name]

    @classmethod
    def parse(cls, data: bytes) -> Optional["SIPMessage"]:
        if b"\r\n\r\n" in data:
            head, body = data.split(b"\r\n\r\n", 1)
        elif b"\n\n" in data:
            head, body = data.split(b"\n\n", 1)
        else:
            head, body = data, b""
        lines = head.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
        if not lines or not lines[0].strip():
            return None
        headers: List[Tuple[str, str]] = []
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers.append((k.strip(), v.strip()))
        return cls(lines[0].strip(), headers, body)

    def content_length(self) -> int:
        for name in ("content-length", "l"):
            v = self.get(name)
            if v.isdigit():
                return int(v)
        return 0


class SIPRECSession:
    """A recording session, built from an INVITE and finalized on BYE."""

    def __init__(self, call_id: str):
        self.session_id = str(uuid.uuid4())
        self.call_id = call_id
        self.recording_session_id = ""
        self.participants: List[Dict] = []
        self.vendor_extension: Dict = {}
        self.stream_labels: Dict[str, str] = {}  # sdp label -> participant_id
        self.rs_keys: Dict = {}  # RFC 7865 group/session correlation keys
        self.media_streams: List[Dict] = []
        self.remote_uri = ""
        self.local_uri = ""
        self.start_time = _now()
        self.end_time: Optional[str] = None
        self.recorders: Dict[str, RTPRecorder] = {}
        # Address the dialog-creating INVITE came from. With digest auth on,
        # in-dialog requests are accepted only from here.
        self.source_ip: Optional[str] = None
        self.transport = "udp"
        # Headers of the dialog-creating INVITE (first value, lower-case
        # names, credentials removed), for header-sourced identifiers.
        self.invite_headers: Dict[str, str] = {}
        # Monotonic time of the last signalling on this dialog, and why the
        # session ended when it was not a BYE.
        self.last_signal_mono = time.monotonic()
        self.end_reason = "bye"
        # Raw wire input/output, retained for the interop-debug attachment:
        # what the SRC offered, what we answered, and the raw rs-metadata.
        self.raw_offer_sdp = ""
        self.raw_answer_sdp = ""
        self.raw_rs_metadata = ""

    def stream_start_times(self) -> Dict[str, str]:
        """{stream_id: UTC time of the first packet}, for Dialog `start`."""
        return {
            sid: rec.first_packet_at
            for sid, rec in self.recorders.items()
            if rec.first_packet_at
        }

    def get_audio_files(self) -> Dict[str, str]:
        """{stream_id: wav_path} for streams that captured >0 packets."""
        return {
            sid: rec.wav_path
            for sid, rec in self.recorders.items()
            if rec.packet_count > 0
        }

    def stop(self):
        self.end_time = self.end_time or _now()
        for rec in self.recorders.values():
            rec.stop()


class SIPRECServer:
    """Receive-only SIP UAS that records SIPREC media to WAV per stream."""

    def __init__(self, config: Config):
        self.config = config
        self.parser = SIPRECParser()
        self.sessions: Dict[str, SIPRECSession] = {}
        self._on_complete: Optional[SessionCallback] = None
        self._servers: List[asyncio.AbstractServer] = []
        self._udp_transports: List[asyncio.BaseTransport] = []
        self.tcp_server: Optional[asyncio.AbstractServer] = None
        self.tls_server: Optional[asyncio.AbstractServer] = None
        self._idle_task: Optional[asyncio.Task] = None
        # transaction dedup: {(call_id, cseq): response_bytes}
        self._responses: Dict[Tuple[str, str], bytes] = {}
        self._public_ip = os.getenv("SIPREC_PUBLIC_IP") or getattr(
            config.server, "public_ip", None
        )
        access = getattr(config, "access", None)
        self.allowlist = SourceAllowlist(access.allowed_sources if access else ())
        digest = access.digest if access else None
        self.digest: Optional[DigestAuthenticator] = None
        if digest is not None and digest.enabled:
            self.digest = DigestAuthenticator(
                digest.realm, digest.username, digest.password,
                nonce_ttl=digest.nonce_ttl, algorithms=digest.algorithms)
        # Sources whose INVITEs are challenged. Empty: every source is.
        self.digest_sources = SourceAllowlist(
            getattr(digest, "sources", None) or () if digest is not None else ())
        # Counters for /metrics and tests.
        self.access_stats: Dict[str, int] = {
            "forbidden_source": 0, "auth_challenged": 0, "auth_failed": 0,
            "tls_client_rejected": 0, "overload_rejected": 0,
        }

    def set_session_complete_callback(self, cb: SessionCallback):
        self._on_complete = cb

    # Back-compat alias for existing callers.
    set_session_callback = set_session_complete_callback

    async def start(self):
        srv = self.config.server
        loop = asyncio.get_running_loop()
        transports = [t.lower() for t in getattr(srv, "transports",
                                                  ("udp", "tcp", "tls"))]
        opened = []

        if "udp" in transports:
            udp_tr, _ = await loop.create_datagram_endpoint(
                lambda: _UDPProtocol(self),
                local_addr=(srv.listen_address, srv.sip_port_udp),
            )
            self._udp_transports.append(udp_tr)
            opened.append(f"UDP:{udp_tr.get_extra_info('sockname')[1]}")

        if "tcp" in transports:
            tcp = await asyncio.start_server(
                lambda r, w: self._tcp_client(r, w, "tcp"),
                srv.listen_address, srv.sip_port_tcp)
            self._servers.append(tcp)
            self.tcp_server = tcp
            opened.append(f"TCP:{tcp.sockets[0].getsockname()[1]}")

        if "tls" in transports and srv.tls_cert and srv.tls_key:
            ctx = build_server_ssl_context(
                srv.tls_cert, srv.tls_key,
                verify_client=getattr(srv, "tls_verify_client", False),
                client_ca=getattr(srv, "tls_client_ca", None))
            tls = await asyncio.start_server(
                lambda r, w: self._tcp_client(r, w, "tls"),
                srv.listen_address, srv.sip_port_tls, ssl=ctx)
            self._servers.append(tls)
            self.tls_server = tls
            mtls = " (mutual TLS)" if getattr(srv, "tls_verify_client", False) else ""
            opened.append(f"TLS:{tls.sockets[0].getsockname()[1]}{mtls}")
        elif "tls" in transports:
            logger.warning("TLS listener not started: tls_cert/tls_key unset")

        seg = getattr(self.config, "segments", None)
        if seg is not None and seg.enabled and seg.idle_timeout:
            self._idle_task = asyncio.create_task(self._idle_watch(seg.idle_timeout))

        logger.info("SIPREC server started successfully")
        logger.info("Listening on %s; source allowlist %s; digest auth %s",
                    ", ".join(opened) or "nothing",
                    f"{len(self.allowlist.networks)} entr(ies)"
                    if self.allowlist.enabled else "off",
                    ("on for " + f"{len(self.digest_sources.networks)} source entr(ies)"
                     if self.digest_sources.enabled else "on for every source")
                    if self.digest else "off")

    async def stop(self):
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        for tr in self._udp_transports:
            tr.close()
        for s in self._servers:
            s.close()
        for session in list(self.sessions.values()):
            session.stop()
        logger.info("SIPREC server stopped")

    # ---- transports ----------------------------------------------------

    async def _tcp_client(self, reader: asyncio.StreamReader,
                          writer: asyncio.StreamWriter, transport: str = "tcp"):
        peer = writer.get_extra_info("peername")
        peer_ip = peer[0] if peer else None
        local_ip = writer.get_extra_info("sockname")[0]
        try:
            if transport == "tls" and self.config.server.tls_client_names:
                cert = writer.get_extra_info("peercert")
                if not client_name_allowed(cert, self.config.server.tls_client_names):
                    self.access_stats["tls_client_rejected"] += 1
                    logger.warning("TLS client %s rejected: certificate names %s not in "
                                   "server.tls_client_names", peer_ip,
                                   peer_cert_names(cert) or "none")
                    return
            while not reader.at_eof():
                msg = await self._read_stream_message(reader)
                if msg is None:
                    break
                if msg is _KEEPALIVE:
                    # RFC 5626 4.4.1: answer a CRLFCRLF ping with a CRLF pong.
                    writer.write(b"\r\n")
                    await writer.drain()
                    continue

                def reply(data: bytes):
                    writer.write(data)

                await self._dispatch(msg, local_ip, reply, peer_ip=peer_ip,
                                     transport=transport)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, ssl.SSLError):
            pass
        finally:
            writer.close()

    async def _read_stream_message(self, reader):
        """Read one SIP message from a stream, framed by Content-Length.

        Returns `_KEEPALIVE` for an RFC 5626 CRLF keepalive, which an SRC on a
        long-lived TLS connection sends between calls and which must not be
        mistaken for end of stream.
        """
        header = await reader.readuntil(b"\r\n\r\n") if not reader.at_eof() else b""
        if not header:
            return None
        if not header.strip():
            return _KEEPALIVE
        msg = SIPMessage.parse(header.lstrip(b"\r\n"))
        if msg is None:
            return None
        clen = msg.content_length()
        body = await reader.readexactly(clen) if clen else b""
        return SIPMessage(msg.start_line, msg.headers, body)

    # ---- dispatch ------------------------------------------------------

    async def _dispatch(self, msg: SIPMessage, local_ip: str,
                        reply: Callable[[bytes], None],
                        peer_ip: Optional[str] = None,
                        transport: str = "udp"):
        if not msg.is_request:
            return
        method = msg.method
        advertise_ip = self._public_ip or local_ip
        try:
            if not self._admit(msg, peer_ip, transport, reply):
                return
            if method == "INVITE":
                await self._on_invite(msg, advertise_ip, reply, peer_ip, transport)
            elif method == "BYE":
                await self._on_bye(msg, reply)
            elif method == "ACK":
                pass  # dialog confirmed; media flows
            elif method == "UPDATE" and msg.get("Call-ID") in self.sessions:
                # UPDATE can carry a re-offer just as a re-INVITE does, and it
                # needs the same SDP answer.
                await self._on_reoffer(
                    msg, advertise_ip, reply,
                    self.sessions[msg.get("Call-ID")],
                    (msg.get("Call-ID"), msg.get("CSeq")))
            elif method in ("OPTIONS", "INFO", "UPDATE"):
                reply(self._response(msg, 200, "OK"))
            else:
                reply(self._response(msg, 405, "Method Not Allowed"))
        except Exception as e:
            logger.error("Error handling %s: %s", method, e, exc_info=True)
            reply(self._response(msg, 500, "Server Internal Error"))

    def _admit(self, msg: SIPMessage, peer_ip: Optional[str], transport: str,
               reply: Callable[[bytes], None]) -> bool:
        """Apply the allowlist, overload limit and digest auth.

        Returns True to carry on with the request. Otherwise the response
        has been sent (or, for ACK, nothing is owed) and the request stops.
        """
        method = msg.method
        call_id = msg.get("Call-ID")
        if not self.allowlist.allows(peer_ip):
            self.access_stats["forbidden_source"] += 1
            logger.warning("403 %s from %s: source not in access.allowed_sources "
                           "(call_id=%s)", method, peer_ip, call_id)
            if method != "ACK":
                reply(self._response(msg, 403, "Forbidden"))
            return False

        session = self.sessions.get(call_id)
        if session is not None:
            # In-dialog. With digest on, the dialog was authenticated at its
            # INVITE and later requests are not challenged. Without an
            # allowlist, hold them to that INVITE's source address. With one,
            # any allowlisted source may continue the dialog: an SRC cluster
            # can send the re-INVITE from a different node than the INVITE.
            if (self.digest and not self.allowlist.enabled
                    and session.source_ip and peer_ip != session.source_ip):
                self.access_stats["forbidden_source"] += 1
                logger.warning("403 %s for call_id=%s from %s: dialog belongs to %s",
                               method, call_id, peer_ip, session.source_ip)
                if method != "ACK":
                    reply(self._response(msg, 403, "Forbidden"))
                return False
            return True

        if method != "INVITE":
            return True
        if (msg.get("Call-ID"), msg.get("CSeq")) in self._responses:
            return True  # retransmission of an INVITE we already answered

        limit = getattr(self.config.server, "max_sessions", 0)
        if limit and len(self.sessions) >= limit:
            self.access_stats["overload_rejected"] += 1
            logger.warning("503 INVITE call_id=%s: %d live sessions (max_sessions=%d)",
                           call_id, len(self.sessions), limit)
            reply(self._response(msg, 503, "Service Unavailable",
                                 extra_headers=[("Retry-After", "30")]))
            return False

        if self.digest is not None and (peer_ip is None
                                        or self.digest_sources.allows(peer_ip)):
            # `allows` is True for every source when digest.sources is empty,
            # so without that key every INVITE is challenged, as before. A
            # source that cannot be told is challenged too.
            result = self.digest.verify("INVITE", msg.ruri, msg.get("Authorization"))
            if not result.ok:
                if msg.get("Authorization"):
                    self.access_stats["auth_failed"] += 1
                    logger.warning("401 INVITE call_id=%s from %s: %s (user %r)",
                                   call_id, peer_ip, result.reason, result.username)
                else:
                    self.access_stats["auth_challenged"] += 1
                    logger.info("401 INVITE call_id=%s from %s: challenge",
                                call_id, peer_ip)
                reply(self._response(
                    msg, 401, "Unauthorized",
                    extra_headers=[("WWW-Authenticate", v)
                                   for v in self.digest.challenges(stale=result.stale)]))
                return False
        return True

    async def _on_invite(self, msg: SIPMessage, advertise_ip: str,
                         reply: Callable[[bytes], None],
                         peer_ip: Optional[str] = None, transport: str = "udp"):
        call_id = msg.get("Call-ID")
        cseq = msg.get("CSeq")
        key = (call_id, cseq)

        # Retransmitted INVITE: resend the cached final response.
        if key in self._responses:
            reply(self._responses[key])
            return
        # Re-INVITE on an existing dialog: a re-offer, not a no-op.
        if call_id in self.sessions:
            await self._on_reoffer(msg, advertise_ip, reply,
                                   self.sessions[call_id], key)
            return

        reply(self._response(msg, 100, "Trying"))

        sdp, rs_text = self._split_body(msg)
        streams = self.parser.parse_sdp(sdp) if sdp else []
        if not self._srtp_acceptable(streams):
            reply(self._response(msg, 488, "Not Acceptable Here"))
            logger.warning("Rejected SIPREC INVITE call_id=%s: offer fails rtp.srtp=%s "
                           "policy (supported suites %s)", call_id,
                           self.config.rtp.srtp, sorted(SUITES))
            return
        session = SIPRECSession(call_id)
        session.source_ip = peer_ip
        session.transport = transport
        session.invite_headers = keep_headers(msg.headers)
        session.raw_offer_sdp = sdp or ""
        session.raw_rs_metadata = rs_text or ""
        session.remote_uri = _uri(msg.get("From"))
        session.local_uri = _uri(msg.get("To"))
        session.recording_session_id = call_id  # SRC dialog id; refine if metadata carries one

        if rs_text:
            self._refresh_metadata(session, rs_text)

        answer_media = [await self._bind_stream(session, s) for s in streams]
        self.sessions[call_id] = session

        sdp_answer = self._build_sdp_answer(advertise_ip, answer_media)
        session.raw_answer_sdp = sdp_answer
        resp = self._response(msg, 200, "OK", body=sdp_answer.encode(),
                              content_type="application/sdp",
                              add_contact_ip=advertise_ip)
        self._responses[key] = resp
        reply(resp)
        seg_key = self.segment_key(session)
        logger.info("Answered SIPREC INVITE call_id=%s: %d stream(s), %d participant(s)%s",
                    call_id, len(streams), len(session.participants),
                    f", segment key {seg_key}" if seg_key else "")
        await self._end_superseded(session, seg_key)

    async def _on_reoffer(self, msg: SIPMessage, advertise_ip: str,
                          reply: Callable[[bytes], None],
                          session: "SIPRECSession",
                          key: Tuple[str, str]):
        """Answer a re-INVITE/UPDATE re-offer with a full SDP answer.

        A transfer is normally signalled this way: the SRC re-offers on the
        existing recording dialog with updated SDP and updated rs-metadata.
        Answering with a bare `200 OK` (no SDP) leaves the SRC no media
        address and no `a=label` to correlate against, which is the CON-704
        failure with less to work from, so it never sources RTP for the new
        leg.

        Existing streams keep the port they were already advertised on, so
        media in flight is not disturbed. A label we have not seen gets a
        new recorder.
        """
        session.last_signal_mono = time.monotonic()
        sdp, rs_text = self._split_body(msg)
        if not sdp:
            # No offer to answer (e.g. a keepalive re-INVITE). Metadata-only
            # updates are still worth absorbing.
            if rs_text:
                self._refresh_metadata(session, rs_text)
            reply(self._response(msg, 200, "OK", add_contact_ip=advertise_ip))
            return

        if rs_text:
            self._refresh_metadata(session, rs_text)

        offered = self.parser.parse_sdp(sdp)
        if not self._srtp_acceptable(offered):
            reply(self._response(msg, 488, "Not Acceptable Here"))
            return

        by_label = {s["label"]: s for s in session.media_streams if s.get("label")}
        answer_media: List[Tuple[Dict, int]] = []
        added = 0
        for stream in offered:
            known = by_label.get(stream.get("label"))
            if known is None and not stream.get("label"):
                # Unlabelled: fall back to position among existing streams.
                known = next(
                    (s for s in session.media_streams
                     if s["index"] == stream["index"] and not s.get("label")),
                    None)
            if known is not None:
                # A re-offer may carry a new key or switch profile; take the
                # offer's view and rekey the live recorder in place.
                known["profile"] = stream["profile"]
                known["crypto"] = stream["crypto"]
                rec = session.recorders[known["stream_id"]]
                self._setup_srtp(known, rec)
                # A codec change or a hold (direction, port 0) arrives the
                # same way; the recorder and its port stay, so the stream
                # stays one recording.
                for k in ("payload_types", "rtpmap", "codecs", "codec",
                          "direction", "remote_port", "connection"):
                    known[k] = stream[k]
                rec.payload_codecs = dict(stream["codecs"])
                answer_media.append((known, known["local_rtp_port"]))
            else:
                answer_media.append(await self._bind_stream(session, stream))
                added += 1

        sdp_answer = self._build_sdp_answer(advertise_ip, answer_media)
        resp = self._response(msg, 200, "OK", body=sdp_answer.encode(),
                              content_type="application/sdp",
                              add_contact_ip=advertise_ip)
        self._responses[key] = resp
        reply(resp)
        logger.info(
            "Answered %s re-offer call_id=%s: %d stream(s) in answer, %d new, "
            "%d participant(s)",
            msg.method, session.call_id, len(answer_media), added,
            len(session.participants))

    def _split_body(self, msg: SIPMessage) -> Tuple[str, str]:
        """(sdp_text, rs_metadata_text) from a SIPREC request body."""
        parts = split_multipart(msg.body, msg.get("Content-Type"))
        sdp = (parts.get("sdp") or b"").decode("utf-8", "replace")
        rs_meta = parts.get("rs-metadata+xml") or parts.get("rs-metadata") or b""
        return sdp, rs_meta.decode("utf-8", "replace") if rs_meta else ""

    def _refresh_metadata(self, session: "SIPRECSession", rs_text: str):
        """Absorb rs-metadata, preserving party indices already assigned.

        Participants are appended, never reordered or dropped: a party index
        is referenced by the dialogs built at conversion time, so renumbering
        mid-session would silently re-attribute audio. A participant that
        leaves is therefore still listed; representing disassociation is
        separate work.
        """
        participants = self.parser.parse_rs_metadata(rs_text)
        seen = {p.get("id") for p in session.participants}
        by_id = {p.get("id"): p for p in session.participants}
        for p in participants:
            if p.get("id") not in seen:
                session.participants.append(p)
                seen.add(p.get("id"))
            else:
                # Join/leave times can arrive in a later update.
                for key in ("associate_time", "disassociate_time"):
                    if p.get(key):
                        by_id[p.get("id")][key] = p[key]

        session.stream_labels.update(self.parser.parse_stream_labels(rs_text))
        session.rs_keys.update(self.parser.parse_session_keys(rs_text))

        # The SRC's own session id is the correlation key it will quote back to
        # us; ours is just the dialog Call-ID. Prefer theirs when offered.
        if session.rs_keys.get("session_id"):
            session.recording_session_id = session.rs_keys["session_id"]

        # Latest non-empty wins: on a transfer the newer extension is the one
        # carrying the xfer-from reference.
        ext = self.parser.parse_vendor_extension(rs_text)
        if ext:
            session.vendor_extension = ext

    async def _bind_stream(self, session: "SIPRECSession",
                           stream: Dict) -> Tuple[Dict, int]:
        """Bind an RTP recorder for one offered stream, return (stream, port).

        `stream_id` is numbered by position in `media_streams` rather than by
        the offer's m-line index, so streams added by a later re-offer cannot
        collide with the ones bound at INVITE time.
        """
        stream_id = f"{session.session_id}_stream_{len(session.media_streams)}"
        wav_path = tempfile.mktemp(prefix=f"{stream_id}_", suffix=".wav")
        rec = RTPRecorder(stream_id, wav_path,
                          sample_rate=self.config.rtp.sample_rate,
                          port_range=(self.config.rtp.port_range_start,
                                      self.config.rtp.port_range_end),
                          payload_codecs=stream.get("codecs"))
        self._setup_srtp(stream, rec)
        await rec.start()
        session.recorders[stream_id] = rec
        stream["local_rtp_port"] = rec.local_port
        stream["stream_id"] = stream_id
        session.media_streams.append(stream)
        return stream, rec.local_port

    def _srtp_acceptable(self, streams: List[Dict]) -> bool:
        """Apply `rtp.srtp` policy; False means answer 488.

        Any RTP/SAVP line must carry a suite we can decrypt. "require"
        additionally rejects plain RTP/AVP lines; "off" rejects SAVP.
        """
        policy = self.config.rtp.srtp
        for stream in streams:
            savp = stream.get("profile") == "RTP/SAVP"
            if savp and (policy == "off" or not choose_crypto(stream["crypto"])):
                return False
            if not savp and policy == "require":
                return False
        return True

    @staticmethod
    def _setup_srtp(stream: Dict, rec: RTPRecorder):
        """Pick the SDES suite for an RTP/SAVP stream and key the recorder.

        Stores the answer's crypto line on the stream as `srtp_answer`
        (tag, suite, our key). RFC 4568 makes the answerer send its own key
        even though a recvonly SRS never transmits; the SRC ignores it.

        On a re-offer (hold, resume) that repeats the key in use, the context
        and our answer key are kept: rebuilding the context would drop its
        rollover state. A different key is a rekey: the new context carries
        the rollover state on and the old key stays briefly as a fallback.
        """
        if stream.get("profile") != "RTP/SAVP":
            rec.rekey(None)
            stream.pop("srtp_answer", None)
            return
        chosen = choose_crypto(stream["crypto"])  # guaranteed by _srtp_acceptable
        if (rec.srtp is not None and stream.get("srtp_answer")
                and rec.srtp.same_key(chosen["suite"], chosen["key"])):
            tag, suite, our_key = stream["srtp_answer"]
            stream["srtp_answer"] = (chosen["tag"], suite, our_key)
            return
        ctx = SRTPContext(chosen["suite"], chosen["key"])
        if rec.srtp is None:
            rec.srtp = ctx
        else:
            rec.rekey(ctx)
            logger.info("stream %s: SRTP rekey (%s)", rec.stream_id, chosen["suite"])
        key_len, salt_len, _ = SUITES[chosen["suite"]]
        our_key = base64.b64encode(os.urandom(key_len + salt_len)).decode()
        stream["srtp_answer"] = (chosen["tag"], chosen["suite"], our_key)

    async def _on_bye(self, msg: SIPMessage, reply: Callable[[bytes], None]):
        call_id = msg.get("Call-ID")
        reply(self._response(msg, 200, "OK"))
        session = self.sessions.get(call_id)
        if session is None:
            return  # already ended (superseded or idle), or never existed
        await self.end_session(session, "bye")

    async def end_session(self, session: "SIPRECSession", reason: str):
        """Finish a session: BYE, superseded by its next segment, or RTP idle.

        Idempotent: a session is handed to the completion callback once.
        """
        if self.sessions.get(session.call_id) is not session:
            return
        del self.sessions[session.call_id]
        session.end_reason = reason
        session.stop()
        # drop cached INVITE responses for this dialog
        self._responses = {k: v for k, v in self._responses.items()
                           if k[0] != session.call_id}
        logger.info("Session %s ended (call_id=%s, %s); %d captured stream(s)",
                    session.session_id, session.call_id, reason,
                    len(session.get_audio_files()))
        if self._on_complete is not None:
            await self._on_complete(session)

    # ---- transfer segments ---------------------------------------------

    def segment_key(self, session: "SIPRECSession") -> Optional[str]:
        """The value tying this session to the other segments of its call."""
        seg = getattr(self.config, "segments", None)
        if seg is None or not seg.enabled or not seg.key:
            return None
        return extract_identifiers(self.config.metadata, session.vendor_extension,
                                   session.invite_headers).get(seg.key)

    def live_segment_keys(self) -> set:
        return {k for k in (self.segment_key(s) for s in self.sessions.values()) if k}

    async def _end_superseded(self, new: "SIPRECSession", key: Optional[str]):
        """End live sessions of the same call that `new` follows.

        For SRCs that open the next transfer segment without a BYE on the
        last one; when they do send the BYE later it finds nothing to end.
        """
        seg = getattr(self.config, "segments", None)
        if not key or seg is None or not seg.end_previous:
            return
        for other in list(self.sessions.values()):
            if other is not new and self.segment_key(other) == key:
                await self.end_session(other, f"superseded by {new.call_id}")

    async def _idle_watch(self, idle_timeout: float):
        """End sessions that have had no RTP and no signalling for a while.

        Not applied while every stream of a session is held (`inactive`):
        a hold can outlast any sensible RTP timeout.
        """
        interval = max(0.05, min(5.0, idle_timeout / 4))
        try:
            while True:
                await asyncio.sleep(interval)
                now = time.monotonic()
                for session in list(self.sessions.values()):
                    if session.media_streams and all(
                            s.get("direction") == "inactive"
                            for s in session.media_streams):
                        continue
                    last = max([session.last_signal_mono] + [
                        r.last_packet_mono for r in session.recorders.values()
                        if r.last_packet_mono is not None])
                    if now - last > idle_timeout:
                        await self.end_session(session, "rtp idle")
        except asyncio.CancelledError:
            pass

    # ---- SIP/SDP construction -----------------------------------------

    def _response(self, req: SIPMessage, code: int, reason: str,
                  body: bytes = b"", content_type: Optional[str] = None,
                  add_contact_ip: Optional[str] = None,
                  extra_headers: Optional[List[Tuple[str, str]]] = None) -> bytes:
        lines = [f"SIP/2.0 {code} {reason}"]
        # Echo Via (all), Record-Route, From, Call-ID, CSeq verbatim.
        for via in req.get_all("Via"):
            lines.append(f"Via: {via}")
        for rr in req.get_all("Record-Route"):
            lines.append(f"Record-Route: {rr}")
        lines.append(f"From: {req.get('From')}")
        to = req.get("To")
        if code >= 200 and ";tag=" not in to:
            to = f"{to};tag={uuid.uuid4().hex[:12]}"
        lines.append(f"To: {to}")
        lines.append(f"Call-ID: {req.get('Call-ID')}")
        lines.append(f"CSeq: {req.get('CSeq')}")
        if add_contact_ip:
            lines.append(f"Contact: {self._contact(req, add_contact_ip)}")
        for name, value in extra_headers or ():
            lines.append(f"{name}: {value}")
        lines.append(f"Server: {self.config.server.user_agent}")
        if content_type:
            lines.append(f"Content-Type: {content_type}")
        lines.append(f"Content-Length: {len(body)}")
        lines.append("")
        return ("\r\n".join(lines) + "\r\n").encode() + body

    def _contact(self, req: SIPMessage, ip: str) -> str:
        """Contact URI reflecting the transport the request arrived on and
        our matching listening port, so in-dialog BYE/re-INVITE route back
        here rather than defaulting to 5060/UDP."""
        via = req.get("Via")
        transport = "udp"
        if via.startswith("SIP/2.0/"):
            transport = via[8:].split(" ", 1)[0].strip().lower()
        srv = self.config.server
        port = {"tls": srv.sip_port_tls, "tcp": srv.sip_port_tcp}.get(
            transport, srv.sip_port_udp)
        if transport in ("tls", "tcp"):
            return f"<sip:recorder@{ip}:{port};transport={transport}>"
        return f"<sip:recorder@{ip}:{port}>"

    def _build_sdp_answer(self, ip: str,
                          media: List[Tuple[Dict, int]]) -> str:
        sid = uuid.uuid4().int % 10_000_000
        lines = [
            "v=0",
            f"o=- {sid} {sid} IN IP4 {ip}",
            "s=SIPREC-SRS",
            f"c=IN IP4 {ip}",
            "t=0 0",
        ]
        for stream, port in media:
            # Answer with the first payload type we can record (G.711), else
            # echo the offer's first PT so the m-line stays valid. Matched by
            # the offer's encoding name, falling back to the static table:
            # `0` is PCMU and `8` is PCMA unless the offer's rtpmap says
            # otherwise. The answer never contains the offer's `c=` address:
            # the SRS only receives, at its own address.
            codecs = stream.get("codecs") or {}
            pt = next((p for p in stream["payload_types"]
                       if codecs.get(p) in ("PCMU", "PCMA")),
                      stream["payload_types"][0] if stream["payload_types"] else 0)
            name = codecs.get(pt) or {0: "PCMU", 8: "PCMA"}.get(pt, "PCMU")
            # An m-line offered with port 0 is disabled and must be answered
            # with port 0 (RFC 3264 6); the recorder stays bound in case a
            # later re-offer brings the stream back.
            if stream.get("remote_port") == 0:
                port = 0
            lines.append(f"m=audio {port} {stream.get('profile', 'RTP/AVP')} {pt}")
            lines.append(f"a=rtpmap:{pt} {name}/8000")
            if stream.get("srtp_answer"):
                tag, suite, key = stream["srtp_answer"]
                lines.append(f"a=crypto:{tag} {suite} inline:{key}")
            lines.append(f"a={_answer_direction(stream.get('direction'))}")
            if stream.get("label"):
                lines.append(f"a=label:{stream['label']}")
        return "\r\n".join(lines) + "\r\n"


class _UDPProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: SIPRECServer):
        self._server = server
        self._transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport):
        self._transport = transport

    def datagram_received(self, data: bytes, addr):
        msg = SIPMessage.parse(data)
        if msg is None:
            return
        local_ip = self._transport.get_extra_info("sockname")[0]

        def reply(out: bytes):
            self._transport.sendto(out, addr)

        asyncio.create_task(self._server._dispatch(
            msg, local_ip, reply, peer_ip=addr[0], transport="udp"))


_KEEPALIVE = object()  # sentinel: a CRLF keepalive on a stream transport


def _answer_direction(offered: Optional[str]) -> str:
    """RFC 3264 6.1 answer direction for a receive-only recorder.

    We only ever receive, so `sendonly` and `sendrecv` are answered
    `recvonly`. A stream offered `inactive` (the usual hold) or `recvonly`
    (the SRC wants to receive, which we never send) is answered `inactive`.
    """
    return "inactive" if offered in ("inactive", "recvonly") else "recvonly"


def _uri(header_value: str) -> str:
    """Extract the SIP URI from a From/To header value."""
    if "<" in header_value and ">" in header_value:
        return header_value[header_value.index("<") + 1:header_value.index(">")]
    return header_value.split(";", 1)[0].strip()
