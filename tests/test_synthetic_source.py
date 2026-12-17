"""
The whole path, end to end, before any sandbox access: the synthetic UCaaS
SIPREC source (tools/synthetic_siprec_source.py) against the real app
(main.SIPRECSRSApp) configured from config/ucaas-siprec-source.example.yaml.

TLS on a TLS-only listener, digest challenge answered per INVITE, source
allowlist, SRTP on two `sendonly` streams with PCMU on payload type 0 and
telephone-event, `c=0.0.0.0` in every offer, the vendor metadata block, a
hold of one party (its stream `inactive`, the other still sending) and the
resume, the tenant map, quarantine, and webhook delivery. The source's
production call is one recording session ending in one BYE (segment joining
off, as in the profile); a transfer with no BYE on the first segment is
tested too, with joining turned on.
"""

import asyncio
import base64
import io
import json
import re
import secrets
import ssl
import wave
from pathlib import Path

import jsonschema
import pytest
from aiohttp import web

from main import SIPRECSRSApp
from siprec_srs.config import (
    ConfigManager,
    LawfulBasisConfig,
    TenantEntry,
    WebhookConfig,
    WebhookEndpoint,
)
from tests.fixtures import tls_certs
from tests.test_schema_validation import SCHEMA_PATH
from tools.synthetic_siprec_source import (
    CALLEE,
    CALLER,
    TRANSFER_TARGET,
    SyntheticSource,
    run_call,
)

PROFILE = Path(__file__).resolve().parent.parent / "config" / "ucaas-siprec-source.example.yaml"
ACCOUNT = "6b0e1a52-7f3c-4c1e-9d55-0a1b2c3d4e5f"
DIGEST_USER = "recording-source"
DIGEST_PASSWORD = secrets.token_urlsafe(16)   # made up per run, never stored


@pytest.fixture(autouse=True)
def _restore_process_state():
    """SIPRECSRSApp installs SIGINT/SIGTERM handlers and root log handlers;
    put both back so the rest of the test run is unaffected."""
    import logging
    import signal
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    yield
    for sig, h in handlers.items():
        signal.signal(sig, h)
    for h in root.handlers[:]:
        if h not in before:
            root.removeHandler(h)
    root.setLevel(level)


class Receiver:
    """A webhook endpoint that keeps what it is sent."""

    def __init__(self):
        self.posts = []

    async def start(self):
        app = web.Application()

        async def handle(request):
            self.posts.append((dict(request.headers), await request.json()))
            return web.json_response({"ok": True})
        app.router.add_post("/vcons", handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/vcons"

    async def stop(self):
        await self.runner.cleanup()


def _pki(tmp_path):
    ca = tls_certs.make_ca(tmp_path, "srs-ca")
    leaf = tls_certs.make_leaf(tmp_path, ca, "srs.test", dns=["srs.test"],
                               ips=["127.0.0.1"])
    client = ssl.create_default_context(cafile=ca["cert"])
    return leaf, client


def _config(tmp_path, monkeypatch, leaf, webhook_url, segments=False):
    monkeypatch.setenv("SIPREC_DIGEST_PASSWORD", DIGEST_PASSWORD)
    cfg = ConfigManager().load_from_file(str(PROFILE))
    # Test plumbing only; the security and media settings are the profile's.
    cfg.server.listen_address = "127.0.0.1"
    cfg.server.tls_cert, cfg.server.tls_key = leaf["cert"], leaf["key"]
    cfg.access.allowed_sources = ["127.0.0.1/32"]
    cfg.access.digest.username = DIGEST_USER
    cfg.tenants.map = {ACCOUNT: TenantEntry(
        "tenant-e2e", lawful_basis=LawfulBasisConfig(
            enabled=True, lawful_basis="contract",
            purposes=["recording", "transcription"],
            justification="Recording agreement with the tenant"))}
    cfg.segments.enabled = segments
    cfg.segments.window = 0.5
    cfg.storage.local_path = str(tmp_path / "vcons")
    cfg.quarantine.path = str(tmp_path / "quarantine")
    cfg.webhooks = WebhookConfig(enabled=True, endpoints=[
        WebhookEndpoint(url=webhook_url, retry_attempts=0, timeout=5)])
    cfg.health.enabled = False
    cfg.logging.file = None
    assert ConfigManager().validate_config(cfg)
    cfg.server.sip_port_tls = 0   # ephemeral, after validation (which wants 1-65535)
    return cfg


async def _run_app(cfg):
    app = SIPRECSRSApp(cfg)
    task = asyncio.create_task(app.start())
    for _ in range(100):
        if app.running and app.sip_server and app.sip_server.tls_server:
            break
        await asyncio.sleep(0.02)
    assert app.sip_server._udp_transports == [] and app.sip_server.tcp_server is None
    return app, task, app.sip_server.tls_server.sockets[0].getsockname()[1]


async def _stop(app, task):
    await app.stop()
    await asyncio.wait_for(task, 3)


def _source(port, client_ctx, **kw):
    return SyntheticSource("127.0.0.1", port, transport="TLS", ssl_ctx=client_ctx,
                           server_hostname="srs.test", digest_user=DIGEST_USER,
                           digest_password=DIGEST_PASSWORD, **kw)


async def _wait(predicate, seconds=6.0):
    for _ in range(int(seconds / 0.05)):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


def _wav_frames(dialog):
    raw = base64.urlsafe_b64decode(dialog["body"] + "=" * (-len(dialog["body"]) % 4))
    with wave.open(io.BytesIO(raw)) as w:
        return w.getnframes()


def _frames_by_stream(v, session):
    """{stream index: WAV frames} for one Session; label 1 is stream 0."""
    label_of = {a["dialog"]: json.loads(a["body"])["label"] for a in v["attachments"]
                if a["purpose"] == "stream_provenance"}
    return {int(label_of[i]) - 1: _wav_frames(v["dialog"][i]) for i in session["dialog"]}


@pytest.mark.asyncio
async def test_synthetic_source_call_with_hold_and_transfer(tmp_path, monkeypatch):
    leaf, client_ctx = _pki(tmp_path)
    receiver = Receiver()
    await receiver.start()
    cfg = _config(tmp_path, monkeypatch, leaf, receiver.url, segments=True)
    app, task, port = await _run_app(cfg)
    try:
        report = await run_call(_source(port, client_ctx, account_id=ACCOUNT,
                                        user_id="user-31337"),
                                talk=0.5, hold=0.4, transfer=True, rekey=True)
        assert await _wait(lambda: receiver.posts), "no vCon delivered"
        await asyncio.sleep(0.3)   # nothing else should arrive
        live = dict(app.sip_server.sessions)
    finally:
        await _stop(app, task)
        await receiver.stop()

    # ---- the source's side ----
    assert report["bye"] == 200
    assert report["auth_challenges"] == 2          # one per segment INVITE
    assert [r.split()[1] for r in report["final_responses"]] == [
        "401", "200",            # segment 1 INVITE, with credentials
        "200", "200",            # hold, rekeyed resume (in dialog: no challenge)
        "401", "200",            # segment 2 INVITE, no BYE on segment 1
        "200",                   # BYE segment 2
    ]
    assert live == {}                                # no orphan session

    # ---- exactly one vCon, to the tenant ----
    assert len(receiver.posts) == 1
    headers, v = receiver.posts[0]
    assert headers["X-Tenant-ID"] == "tenant-e2e"
    assert headers["Idempotency-Key"] == v["uuid"]
    jsonschema.validate(instance=v, schema=json.loads(Path(SCHEMA_PATH).read_text()))
    stored = list((tmp_path / "vcons" / "tenant-e2e").glob("*.json"))
    assert len(stored) == 1 and not (tmp_path / "quarantine").exists()

    # Two segments, two Sessions, linked.
    assert [s["session_id"]["remote"] for s in v["sessions"]] == report["call_ids"]
    assert v["sessions"][1]["sessions"][0]["type"] == "precursor"

    # Parties: caller merged across the transfer, numbers in E.164.
    assert [p["sip"] for p in v["parties"]] == [CALLER[1], CALLEE[1], TRANSFER_TARGET[1]]
    assert v["parties"][0]["tel"] == "+13615550123"

    # Audio: four dialogs, each exactly as long as the source's own timeline
    # for that stream (talk + telephone-event + hold for segment 1, talk for
    # segment 2).
    assert len(v["dialog"]) == 4
    for k, session in enumerate(v["sessions"]):
        frames = _frames_by_stream(v, session)
        assert frames == dict(enumerate(report["expected_samples"][k])), (k, frames, report)
    assert report["expected_samples"][0][0] > report["expected_samples"][1][0]  # the hold

    # Lawful basis from the tenant map, covering both Sessions.
    (lb,) = [a for a in v["attachments"] if a["purpose"] == "lawful_basis"]
    assert lb["body"]["lawful_basis"] == "contract" and lb["session"] == [0, 1]

    # Identifiers from the vendor block and the session header.
    ids = [a["body"]["identifiers"] for a in v["attachments"]
           if a["purpose"] == "siprec_identifiers"]
    assert {i["account_id"] for i in ids} == {ACCOUNT}
    assert {i["user_id"] for i in ids} == {"user-31337"}
    assert {i["recording_session_id"] for i in ids} == {report["logical_call_id"]}
    assert {i["call_type"] for i in ids} == {"interconnect"}

    # SRTP, and no key material anywhere in the vCon.
    prov = [json.loads(a["body"]) for a in v["attachments"]
            if a["purpose"] == "stream_provenance"]
    assert {p["transport"] for p in prov} == {"RTP/SAVP"}
    text = json.dumps(v)
    assert "inline:" in text
    assert not re.search(r"inline:(?!\[redacted\])", text)


@pytest.mark.asyncio
async def test_one_session_through_a_mid_call_reinvite_ends_on_one_bye(tmp_path, monkeypatch):
    """The source's production call, as it confirmed: one recording session,
    no transfer segmentation (joining off, the profile's setting), `c=0.0.0.0`
    throughout, a re-INVITE holding one party (its stream `inactive`, the
    other still sending), a re-INVITE resuming it, then one BYE. The SRS
    records both streams on one timeline and emits one vCon at that BYE."""
    leaf, client_ctx = _pki(tmp_path)
    receiver = Receiver()
    await receiver.start()
    cfg = _config(tmp_path, monkeypatch, leaf, receiver.url)
    assert cfg.segments.enabled is False
    app, task, port = await _run_app(cfg)
    try:
        report = await run_call(_source(port, client_ctx, account_id=ACCOUNT),
                                talk=0.5, hold=0.6)
        # No join window to wait out: the vCon follows the BYE at once.
        assert await _wait(lambda: receiver.posts, seconds=2.0), "no vCon after the BYE"
        await asyncio.sleep(0.3)
        live = dict(app.sip_server.sessions)
    finally:
        await _stop(app, task)
        await receiver.stop()

    assert [r.split()[1] for r in report["final_responses"]] == [
        "401", "200",   # INVITE, then with credentials
        "200",          # re-INVITE: one party on hold
        "200",          # re-INVITE: resumed
        "200",          # the one BYE
    ]
    assert len(report["call_ids"]) == 1 and live == {}
    assert len(receiver.posts) == 1
    _, v = receiver.posts[0]
    jsonschema.validate(instance=v, schema=json.loads(Path(SCHEMA_PATH).read_text()))
    (session,) = v["sessions"]
    assert session["session_id"]["remote"] == report["call_ids"][0]
    assert "sessions" not in session            # no precursor: not segmented
    assert len(v["dialog"]) == 2

    # One recording per stream, each exactly the source's timeline: the held
    # party's stream carries the hold as silence, the other kept talking, so
    # both end up the same length to within a packet or two.
    (expected,) = report["expected_samples"]
    frames = _frames_by_stream(v, session)
    assert frames == {0: expected[0], 1: expected[1]}, (frames, expected)
    assert frames[0] == frames[1]
    assert frames[0] >= int((0.5 + 0.6 + 0.5) * 8000) - 2 * 160
    (lb,) = [a for a in v["attachments"] if a["purpose"] == "lawful_basis"]
    assert lb["body"]["lawful_basis"] == "contract"

    # The offers said c=0.0.0.0; the SRS recorded media from wherever it came.
    wire = next(json.loads(a["body"]) for a in v["attachments"]
                if a["purpose"] == "siprec_wire")
    assert "c=IN IP4 0.0.0.0" in wire["offer_sdp"]
    assert "c=IN IP4 0.0.0.0" not in wire["answer_sdp"]


@pytest.mark.asyncio
async def test_synthetic_source_unknown_account_is_quarantined(tmp_path, monkeypatch):
    leaf, client_ctx = _pki(tmp_path)
    receiver = Receiver()
    await receiver.start()
    cfg = _config(tmp_path, monkeypatch, leaf, receiver.url)
    app, task, port = await _run_app(cfg)
    try:
        report = await run_call(_source(port, client_ctx,
                                        account_id="ffffffff-0000-4000-8000-000000000000"),
                                talk=0.3)
        q = tmp_path / "quarantine"
        assert await _wait(lambda: list(q.glob("*.reason.json")))
    finally:
        await _stop(app, task)
        await receiver.stop()
    assert report["bye"] == 200
    assert receiver.posts == []
    assert not list((tmp_path / "vcons").rglob("*.json"))
    (reason,) = [json.loads(p.read_text()) for p in q.glob("*.reason.json")]
    assert reason["reason"] == "unknown tenant"
    (held,) = [json.loads(p.read_text()) for p in q.glob("*.vcon.json")]
    assert not [a for a in held["attachments"] if a["purpose"] == "lawful_basis"]


@pytest.mark.asyncio
async def test_synthetic_source_with_wrong_password_records_nothing(tmp_path, monkeypatch):
    leaf, client_ctx = _pki(tmp_path)
    receiver = Receiver()
    await receiver.start()
    cfg = _config(tmp_path, monkeypatch, leaf, receiver.url)
    app, task, port = await _run_app(cfg)
    source = _source(port, client_ctx, account_id=ACCOUNT)
    source.digest_password = "wrong"
    try:
        with pytest.raises(RuntimeError, match="401"):
            await run_call(source, talk=0.1)
        live = dict(app.sip_server.sessions)
        stats = dict(app.sip_server.access_stats)
    finally:
        await _stop(app, task)
        await receiver.stop()
    assert live == {} and receiver.posts == []
    assert stats["auth_failed"] >= 1


@pytest.mark.asyncio
async def test_command_line_tool_runs_a_call(tmp_path, monkeypatch):
    """`python tools/synthetic_siprec_source.py ...` as an operator would run it."""
    import os
    import sys
    from siprec_srs.config import Config, ServerConfig
    from siprec_srs.sip_server import SIPRECServer
    ca = tls_certs.make_ca(tmp_path, "srs-ca")
    leaf = tls_certs.make_leaf(tmp_path, ca, "srs.test", dns=["srs.test"],
                               ips=["127.0.0.1"])
    cfg = Config(server=ServerConfig(listen_address="127.0.0.1", sip_port_tls=0,
                                     tls_cert=leaf["cert"], tls_key=leaf["key"],
                                     transports=["tls"]))
    server = SIPRECServer(cfg)
    done = []

    async def on_complete(session):
        done.append(session)
    server.set_session_complete_callback(on_complete)
    await server.start()
    port = server.tls_server.sockets[0].getsockname()[1]
    tool = Path(__file__).resolve().parent.parent / "tools" / "synthetic_siprec_source.py"
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(tool), "--host", "127.0.0.1", "--port", str(port),
            "--transport", "tls", "--ca", ca["cert"], "--server-name", "srs.test",
            "--account-id", ACCOUNT, "--talk", "0.2",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": ""})
        out, err = await asyncio.wait_for(proc.communicate(), 20)
    finally:
        await server.stop()
    assert proc.returncode == 0, err.decode()
    report = json.loads(out)
    assert report["bye"] == 200 and len(report["call_ids"]) == 1
    assert [s.call_id for s in done] == report["call_ids"]
    # 10 packets per stream: 7 audio, 3 telephone-event in place of audio.
    for rec in done[0].recorders.values():
        st = rec.stats()
        assert st["packet_count"] == 7 and st["skipped_payload_types"] == {"101": 3}
        assert st["srtp_auth_failures"] == 0 and st["samples_written"] == 10 * 160
