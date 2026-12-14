"""
Transport and access control on the SIP listener.

Covers each control on its own and off by default: TLS, mutual TLS (client
certificate chained to a configured CA, optional name pinning), digest auth
on dialog-creating INVITEs (401 challenge, stale nonce, replay, in-dialog
requests), the source allowlist (403), 503 at max_sessions, the transport
list, and CRLF keepalives on stream transports.
"""

import asyncio
import ssl
import uuid

import pytest

from siprec_srs.config import (
    AccessConfig,
    Config,
    ConfigManager,
    DigestAuthConfig,
    ServerConfig,
)
from siprec_srs.sip_auth import (
    DigestAuthenticator,
    SourceAllowlist,
    digest_response,
    parse_digest,
)
from siprec_srs.sip_server import SIPMessage, SIPRECServer
from tests.fixtures import srtp_source as src
from tests.fixtures import tls_certs
from tests.fixtures.sip_client import StreamClient, UDPClient

RURI = "sip:recorder@127.0.0.1"


def _config(**server_kw) -> Config:
    base = dict(listen_address="127.0.0.1", sip_port_udp=0, sip_port_tcp=0,
                sip_port_tls=0, tls_cert=None, tls_key=None)
    base.update(server_kw)
    return Config(server=ServerConfig(**base))


def _invite(client, call_id, cseq=1, auth=None, keys=None):
    keys = keys or (src.new_inline_key(), src.new_inline_key())
    body, ctype = src.multipart(
        src.offer_sdp("127.0.0.1", (30000, 30002), keys), src.rs_metadata())
    extra = [("Authorization", auth)] if auth else []
    return src.request("INVITE", RURI, call_id, cseq, via_host=client.host,
                       via_port=client.port, transport=client.transport,
                       body=body, content_type=ctype, extra_headers=extra)


def _bye(client, call_id, cseq=3):
    return src.request("BYE", RURI, call_id, cseq, via_host=client.host,
                       via_port=client.port, transport=client.transport, to_tag="t")


async def _udp_server(cfg):
    server = SIPRECServer(cfg)
    await server.start()
    port = server._udp_transports[0].get_extra_info("sockname")[1]
    return server, UDPClient(port)


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

def test_every_control_is_off_by_default():
    cfg = Config()
    assert cfg.access.allowed_sources == []
    assert cfg.access.digest.enabled is False
    assert cfg.server.tls_verify_client is False
    assert cfg.server.transports == ["udp", "tcp", "tls"]
    server = SIPRECServer(cfg)
    assert server.digest is None and not server.allowlist.enabled


def test_config_yaml_parses_access_and_tls(tmp_path, monkeypatch):
    monkeypatch.setenv("SIPREC_DIGEST_PASSWORD", "from-env")
    ca = tls_certs.make_ca(tmp_path)
    cfg = ConfigManager()._parse_config({
        "server": {"transports": ["TLS"], "tls_verify_client": True,
                   "tls_client_ca": ca["cert"],
                   "tls_client_names": ["src.example.net"]},
        "access": {"allowed_sources": ["192.0.2.0/24", "198.51.100.7"],
                   "digest": {"enabled": True, "realm": "rec",
                              "username": "src", "algorithms": ["sha-256", "md5"]}},
    })
    assert cfg.server.transports == ["tls"]
    assert cfg.server.tls_verify_client and cfg.server.tls_client_ca == ca["cert"]
    assert cfg.server.tls_client_names == ["src.example.net"]
    assert cfg.access.allowed_sources == ["192.0.2.0/24", "198.51.100.7"]
    d = cfg.access.digest
    assert (d.enabled, d.realm, d.username, d.password) == (True, "rec", "src", "from-env")
    assert d.algorithms == ["SHA-256", "MD5"]


def test_validation_rejects_incomplete_security_config(tmp_path, monkeypatch):
    monkeypatch.delenv("SIPREC_DIGEST_PASSWORD", raising=False)
    monkeypatch.delenv("SIPREC_DIGEST_USERNAME", raising=False)
    mgr = ConfigManager()
    cfg = Config()
    cfg.storage.local_path = str(tmp_path / "vcons")
    assert mgr.validate_config(cfg)
    cfg.access = AccessConfig(allowed_sources=["not-an-ip"])
    assert not mgr.validate_config(cfg)
    cfg.access = AccessConfig(digest=DigestAuthConfig(enabled=True, username="u"))
    assert not mgr.validate_config(cfg)  # no password
    cfg.access = AccessConfig()
    cfg.server.tls_verify_client = True
    assert not mgr.validate_config(cfg)  # no client CA
    cfg.server.tls_verify_client = False
    cfg.server.transports = ["tls"]
    assert not mgr.validate_config(cfg)  # TLS only with no cert
    cfg.server.transports = ["sctp"]
    assert not mgr.validate_config(cfg)


# ---------------------------------------------------------------------------
# Source allowlist -> 403
# ---------------------------------------------------------------------------

def test_allowlist_matching():
    assert SourceAllowlist().allows("203.0.113.9")  # empty: everyone
    al = SourceAllowlist(["10.0.0.0/8", "192.0.2.7", "2001:db8::/32"])
    assert al.allows("10.1.2.3") and al.allows("192.0.2.7")
    assert not al.allows("192.0.2.8") and not al.allows("127.0.0.1")
    assert al.allows("2001:db8::1") and not al.allows("2001:db9::1")
    assert al.allows("::ffff:10.9.9.9")  # IPv4 peer on a dual-stack socket
    assert not al.allows(None) and not al.allows("garbage")


@pytest.mark.asyncio
async def test_source_outside_allowlist_gets_403():
    cfg = _config()
    cfg.access = AccessConfig(allowed_sources=["10.0.0.0/8"])
    server, cli = await _udp_server(cfg)
    try:
        await cli.send(_invite(cli, "deny-1"))
        resp = await cli.final()
        assert resp.code == 403, resp
        assert "deny-1" not in server.sessions
        assert server.access_stats["forbidden_source"] == 1
        # Not a challenge: no WWW-Authenticate.
        assert not resp.get("WWW-Authenticate")
    finally:
        await server.stop()
        await cli.close()


@pytest.mark.asyncio
async def test_source_inside_allowlist_is_answered():
    cfg = _config()
    cfg.access = AccessConfig(allowed_sources=["127.0.0.1/32"])
    server, cli = await _udp_server(cfg)
    try:
        await cli.send(_invite(cli, "allow-1"))
        assert (await cli.final()).code == 200
        assert "allow-1" in server.sessions
    finally:
        await server.stop()
        await cli.close()


# ---------------------------------------------------------------------------
# Digest -> 401
# ---------------------------------------------------------------------------

def _digest_cfg(**kw):
    cfg = _config()
    d = dict(enabled=True, realm="siprec-test", username="src", password="s3cret")
    d.update(kw)
    cfg.access = AccessConfig(digest=DigestAuthConfig(**d))
    return cfg


def _challenge(resp):
    values = resp.get_all("WWW-Authenticate")
    assert values, resp.text
    return [parse_digest(v) for v in values]


@pytest.mark.asyncio
async def test_invite_is_challenged_then_accepted_with_credentials():
    server, cli = await _udp_server(_digest_cfg())
    call_id = f"auth-{uuid.uuid4().hex}"
    try:
        await cli.send(_invite(cli, call_id, cseq=1))
        resp = await cli.final()
        assert resp.code == 401, resp
        (ch,) = _challenge(resp)
        assert ch["realm"] == "siprec-test" and ch["algorithm"] == "MD5"
        assert ch["qop"] == "auth" and "stale" not in ch
        assert call_id not in server.sessions

        auth = digest_response("src", "s3cret", ch["realm"], ch["nonce"],
                               "INVITE", RURI)
        await cli.send(_invite(cli, call_id, cseq=2, auth=auth))
        ok = await cli.final()
        assert ok.code == 200, ok
        assert server.sessions[call_id].source_ip == "127.0.0.1"

        # In-dialog requests from the same source are not challenged again:
        # a hold re-INVITE and the BYE carry no Authorization.
        await cli.send(_invite(cli, call_id, cseq=3))
        assert (await cli.final()).code == 200
        await cli.send(_bye(cli, call_id, cseq=4))
        assert (await cli.final()).code == 200
        assert server.access_stats["auth_challenged"] == 1
        assert server.access_stats["auth_failed"] == 0
    finally:
        await server.stop()
        await cli.close()


@pytest.mark.asyncio
async def test_wrong_password_is_rechallenged_not_admitted():
    server, cli = await _udp_server(_digest_cfg())
    try:
        await cli.send(_invite(cli, "bad-pw", cseq=1))
        (ch,) = _challenge(await cli.final())
        auth = digest_response("src", "wrong", ch["realm"], ch["nonce"], "INVITE", RURI)
        await cli.send(_invite(cli, "bad-pw", cseq=2, auth=auth))
        resp = await cli.final()
        assert resp.code == 401
        (again,) = _challenge(resp)
        assert "stale" not in again  # credentials rejected, not a stale nonce
        assert "bad-pw" not in server.sessions
        assert server.access_stats["auth_failed"] == 1
    finally:
        await server.stop()
        await cli.close()


def test_digest_stale_replay_uri_realm_and_algorithm():
    now = [1_800_000_000.0]
    auth = DigestAuthenticator("r", "src", "pw", nonce_ttl=60,
                               algorithms=["SHA-256", "MD5"], clock=lambda: now[0])
    sha, md5 = (parse_digest(v) for v in auth.challenges())
    assert (sha["algorithm"], md5["algorithm"]) == ("SHA-256", "MD5")
    nonce = sha["nonce"]

    good = digest_response("src", "pw", "r", nonce, "INVITE", RURI, algorithm="SHA-256")
    assert auth.verify("INVITE", RURI, good).ok
    # Same nonce, same nc: a replay.
    replay = auth.verify("INVITE", RURI, good)
    assert not replay.ok and replay.reason == "replayed nonce count"
    # Next nc on the same nonce is fine.
    assert auth.verify("INVITE", RURI, digest_response(
        "src", "pw", "r", nonce, "INVITE", RURI, algorithm="SHA-256", nc="00000002")).ok
    # MD5 works too, without qop (RFC 2069 form).
    assert auth.verify("INVITE", RURI, digest_response(
        "src", "pw", "r", nonce, "INVITE", RURI, qop=None)).ok

    # Expired nonce with correct credentials: stale, so the UAC retries.
    now[0] += 61
    stale = auth.verify("INVITE", RURI, digest_response(
        "src", "pw", "r", nonce, "INVITE", RURI, nc="00000009"))
    assert not stale.ok and stale.stale
    # Expired nonce with wrong credentials: not stale.
    wrong = auth.verify("INVITE", RURI, digest_response(
        "src", "nope", "r", nonce, "INVITE", RURI, nc="0000000a"))
    assert not wrong.ok and not wrong.stale
    assert "stale=TRUE" in auth.challenges(stale=True)[0]

    fresh = parse_digest(auth.challenges()[0])["nonce"]
    for bad, reason in (
        (digest_response("src", "pw", "other", fresh, "INVITE", RURI), "wrong realm"),
        (digest_response("src", "pw", "r", fresh, "INVITE", "sip:x@y"),
         "uri does not match Request-URI"),
        (digest_response("src", "pw", "r", "abc.def", "INVITE", RURI),
         "nonce not issued here"),
        (digest_response("eve", "pw", "r", fresh, "INVITE", RURI), "bad credentials"),
    ):
        res = auth.verify("INVITE", RURI, bad)
        assert not res.ok and res.reason == reason, (res.reason, reason)
    md5_only = DigestAuthenticator("r", "src", "pw", algorithms=["MD5"])
    n = parse_digest(md5_only.challenges()[0])["nonce"]
    res = md5_only.verify("INVITE", RURI, digest_response(
        "src", "pw", "r", n, "INVITE", RURI, algorithm="SHA-256"))
    assert not res.ok and "not offered" in res.reason


def test_in_dialog_request_from_another_source_is_forbidden():
    server = SIPRECServer(_digest_cfg())
    from siprec_srs.sip_server import SIPRECSession
    sess = SIPRECSession("dlg-1")
    sess.source_ip = "192.0.2.10"
    server.sessions["dlg-1"] = sess
    sent = []
    bye = SIPMessage.parse(src.request("BYE", RURI, "dlg-1", 5, via_host="192.0.2.99",
                                       via_port=5060, to_tag="t"))
    assert not server._admit(bye, "192.0.2.99", "udp", sent.append)
    assert sent and sent[0].startswith(b"SIP/2.0 403")
    sent.clear()
    assert server._admit(bye, "192.0.2.10", "udp", sent.append)
    assert not sent

    # With an allowlist, another allowlisted node of the same SRC may continue
    # the dialog (a clustered SRC can re-INVITE from a different address).
    server.allowlist = SourceAllowlist(["192.0.2.0/24"])
    assert server._admit(bye, "192.0.2.99", "udp", sent.append)
    assert not sent
    assert not server._admit(bye, "198.51.100.1", "udp", sent.append)
    assert sent[0].startswith(b"SIP/2.0 403")


# ---------------------------------------------------------------------------
# Overload -> 503
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_invite_beyond_max_sessions_gets_503():
    cfg = _config(max_sessions=1)
    server, cli = await _udp_server(cfg)
    try:
        await cli.send(_invite(cli, "first"))
        assert (await cli.final()).code == 200
        await cli.send(_invite(cli, "second"))
        resp = await cli.final()
        assert resp.code == 503 and resp.get("Retry-After")
        assert "second" not in server.sessions
        # A re-INVITE on the live dialog is not new load.
        await cli.send(_invite(cli, "first", cseq=2))
        assert (await cli.final()).code == 200
    finally:
        await server.stop()
        await cli.close()


# ---------------------------------------------------------------------------
# TLS and mutual TLS
# ---------------------------------------------------------------------------

def _pki(tmp_path):
    ca = tls_certs.make_ca(tmp_path, "srs-ca")
    server = tls_certs.make_leaf(tmp_path, ca, "srs.test", dns=["srs.test"],
                                 ips=["127.0.0.1"])
    client_ca = tls_certs.make_ca(tmp_path, "client-ca")
    good = tls_certs.make_leaf(tmp_path, client_ca, "src.example.net",
                               dns=["src.example.net"], server=False)
    other_name = tls_certs.make_leaf(tmp_path, client_ca, "intruder.example.net",
                                     server=False)
    rogue_ca = tls_certs.make_ca(tmp_path, "rogue-ca")
    rogue = tls_certs.make_leaf(tmp_path, rogue_ca, "src.example.net",
                                server=False, filename="rogue")
    return dict(ca=ca, server=server, client_ca=client_ca, good=good,
                other_name=other_name, rogue=rogue)


def _client_ctx(pki, client=None):
    ctx = ssl.create_default_context(cafile=pki["ca"]["cert"])
    if client:
        ctx.load_cert_chain(client["cert"], client["key"])
    return ctx


async def _tls_server(pki, **kw):
    cfg = _config(tls_cert=pki["server"]["cert"], tls_key=pki["server"]["key"],
                  transports=["tls"], **kw)
    server = SIPRECServer(cfg)
    await server.start()
    return server, server.tls_server.sockets[0].getsockname()[1]


async def _tls_invite(port, ctx, call_id):
    cli = await StreamClient.connect(port, ssl_ctx=ctx, server_hostname="srs.test")
    try:
        await cli.send(_invite(cli, call_id))
        return await cli.final()
    finally:
        await cli.close()


@pytest.mark.asyncio
async def test_tls_only_listener_records_and_routes_back_over_tls(tmp_path):
    pki = _pki(tmp_path)
    server, port = await _tls_server(pki)
    try:
        assert server._udp_transports == [] and server.tcp_server is None
        resp = await _tls_invite(port, _client_ctx(pki), "tls-1")
        assert resp.code == 200, resp
        assert "transport=tls" in resp.get("Contact")
        assert server.sessions["tls-1"].transport == "tls"
    finally:
        await server.stop()


async def _refused(port, ctx, call_id):
    """True when the server never answers: handshake or connection refused."""
    try:
        resp = await _tls_invite(port, ctx, call_id)
    except (ssl.SSLError, ConnectionError, asyncio.IncompleteReadError,
            asyncio.TimeoutError, OSError):
        return True
    return resp is None


@pytest.mark.asyncio
async def test_mutual_tls_requires_a_cert_from_the_configured_ca(tmp_path):
    pki = _pki(tmp_path)
    server, port = await _tls_server(pki, tls_verify_client=True,
                                     tls_client_ca=pki["client_ca"]["cert"])
    try:
        assert await _refused(port, _client_ctx(pki), "mtls-none")
        assert await _refused(port, _client_ctx(pki, pki["rogue"]), "mtls-rogue")
        resp = await _tls_invite(port, _client_ctx(pki, pki["good"]), "mtls-ok")
        assert resp.code == 200
        assert set(server.sessions) == {"mtls-ok"}
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_mutual_tls_name_pinning(tmp_path):
    pki = _pki(tmp_path)
    server, port = await _tls_server(pki, tls_verify_client=True,
                                     tls_client_ca=pki["client_ca"]["cert"],
                                     tls_client_names=["src.example.net"])
    try:
        assert await _refused(port, _client_ctx(pki, pki["other_name"]), "pin-bad")
        assert server.access_stats["tls_client_rejected"] == 1
        resp = await _tls_invite(port, _client_ctx(pki, pki["good"]), "pin-ok")
        assert resp.code == 200
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_plain_tls_does_not_ask_for_a_client_cert(tmp_path):
    """Off by default: a source that presents no client certificate (as the
    UCaaS source's own docs say it does not) connects fine."""
    pki = _pki(tmp_path)
    server, port = await _tls_server(pki)
    try:
        assert (await _tls_invite(port, _client_ctx(pki), "no-cert")).code == 200
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# Stream framing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_crlf_keepalive_gets_pong_and_keeps_the_connection():
    cfg = _config(transports=["tcp"])
    server = SIPRECServer(cfg)
    await server.start()
    port = server.tcp_server.sockets[0].getsockname()[1]
    cli = await StreamClient.connect(port)
    try:
        await cli.send(b"\r\n\r\n")
        pong = await asyncio.wait_for(cli.reader.readexactly(2), 2)
        assert pong == b"\r\n"
        await cli.send(_invite(cli, "after-ping"))
        assert (await cli.final()).code == 200
    finally:
        await cli.close()
        await server.stop()


def test_ucaas_profile_example_turns_on_tls_digest_and_allowlist(monkeypatch):
    """The shipped profile example parses and sets the source's transport."""
    from pathlib import Path
    monkeypatch.setenv("SIPREC_DIGEST_PASSWORD", "x")
    path = Path(__file__).resolve().parent.parent / "config" / "ucaas-siprec-source.example.yaml"
    cfg = ConfigManager().load_from_file(str(path))
    assert cfg.server.transports == ["tls"] and cfg.server.sip_port_tls == 5061
    assert cfg.server.tls_verify_client is False  # source sends no client cert
    assert cfg.access.digest.enabled and cfg.access.digest.password == "x"
    assert cfg.access.allowed_sources
    assert cfg.rtp.srtp == "require"
