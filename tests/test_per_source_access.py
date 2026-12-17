"""
Per-source digest and per-source tenants, for an SRS shared by two SRCs.

One SRC authenticates with digest and carries a tenant key in its metadata;
the other has neither. `access.digest.sources` challenges only the first,
and a tenant entry's `sources` gives the second a tenant without letting
any other source use it.

Both keys are optional. Without them the SRS behaves as before: every
INVITE is challenged, and a call without a tenant key is quarantined.
"""

import pytest

from siprec_srs.config import (
    AccessConfig,
    Config,
    ConfigManager,
    DigestAuthConfig,
    LawfulBasisConfig,
    ServerConfig,
    TenancyConfig,
    TenantEntry,
)
from siprec_srs.sip_auth import SourceAllowlist, digest_response, parse_digest
from siprec_srs.sip_server import SIPMessage, SIPRECServer
from siprec_srs.tenancy import decide
from tests.fixtures import srtp_source as src
from tests.fixtures.sip_client import UDPClient
from tests.test_source_metadata_tenancy import (
    ACCOUNT_A,
    _call,
    _metadata_cfg,
    _pipeline,
)

RURI = "sip:recorder@127.0.0.1"
PARTNER = "203.0.113.7"                       # authenticates, carries a tenant key
PEER_A, PEER_B = "192.0.2.10", "192.0.2.11"   # existing SRC: no credentials, no key
STRANGER = "198.51.100.99"


def _basis(value):
    return LawfulBasisConfig(enabled=True, lawful_basis=value, purposes=["recording"])


def _invite(call_id, auth=None, cseq=1):
    body, ctype = src.multipart(
        src.offer_sdp("0.0.0.0", (30000, 30002), (src.new_inline_key(),) * 2),
        src.rs_metadata())
    extra = [("Authorization", auth)] if auth else []
    return SIPMessage.parse(src.request(
        "INVITE", RURI, call_id, cseq, via_host="192.0.2.1", via_port=5061,
        transport="TLS", body=body, content_type=ctype, extra_headers=extra))


def _server(digest_sources=(), allowed=(PARTNER, PEER_A, PEER_B)):
    cfg = Config()
    cfg.access = AccessConfig(
        allowed_sources=list(allowed),
        digest=DigestAuthConfig(enabled=True, realm="r", username="u",
                                password="pw", sources=list(digest_sources)))
    return SIPRECServer(cfg)


def _admit(server, msg, ip):
    sent = []
    ok = server._admit(msg, ip, "tls", sent.append)
    code = int(sent[0].split(b" ", 2)[1]) if sent else None
    return ok, code, sent


# ---------------------------------------------------------------------------
# Without the new keys: exactly as before
# ---------------------------------------------------------------------------

def test_new_keys_default_to_empty_and_parse():
    assert DigestAuthConfig().sources == [] and TenantEntry("t").sources == []
    cfg = ConfigManager()._parse_config({
        "access": {"digest": {"enabled": True, "username": "u", "password": "p"}},
        "tenants": {"enabled": True, "key": "k", "map": {"x": {"tenant_id": "t"}}},
    })
    assert cfg.access.digest.sources == []
    assert cfg.tenants.map["x"].sources == []
    cfg = ConfigManager()._parse_config({
        "access": {"allowed_sources": [PARTNER, PEER_A],
                   "digest": {"enabled": True, "username": "u", "password": "p",
                              "sources": [f"{PARTNER}/32"]}},
        "tenants": {"enabled": True, "key": "k", "map": {
            "peer": {"tenant_id": "t", "sources": [PEER_A, "192.0.2.0/24"]}}},
    })
    assert cfg.access.digest.sources == [f"{PARTNER}/32"]
    assert cfg.tenants.map["peer"].sources == [PEER_A, "192.0.2.0/24"]


@pytest.mark.parametrize("ip", [PARTNER, PEER_A, PEER_B])
def test_without_digest_sources_every_source_is_challenged(ip):
    server = _server(digest_sources=())
    ok, code, sent = _admit(server, _invite(f"all-{ip}"), ip)
    assert not ok and code == 401
    assert b"WWW-Authenticate: Digest" in sent[0]


@pytest.mark.parametrize("ip", [None, PARTNER, PEER_A, STRANGER])
def test_without_tenant_sources_the_decision_ignores_the_source(ip):
    cfg = Config()
    cfg.metadata = _metadata_cfg()
    cfg.tenants = TenancyConfig(enabled=True, key="account_id", map={
        ACCOUNT_A: TenantEntry("tenant-a", lawful_basis=_basis("contract"))})
    keyless = decide(cfg, {}, source_ip=ip)
    assert not keyless.deliver
    assert keyless.reason == "tenant key 'account_id' missing from metadata"
    assert decide(cfg, {"account_id": "other"}, source_ip=ip).reason == "unknown tenant"
    known = decide(cfg, {"account_id": ACCOUNT_A}, source_ip=ip)
    assert known.deliver and known.lawful_basis.lawful_basis == "contract"
    # And identical to the call that passes no source at all.
    assert decide(cfg, {}).reason == keyless.reason


# ---------------------------------------------------------------------------
# access.digest.sources
# ---------------------------------------------------------------------------

def test_digest_only_for_listed_sources():
    server = _server(digest_sources=[f"{PARTNER}/32"])
    # The existing SRC is admitted with no credentials and no challenge.
    for ip in (PEER_A, PEER_B):
        ok, code, _ = _admit(server, _invite(f"peer-{ip}"), ip)
        assert ok and code is None
    # The listed source is challenged, then admitted with the right answer.
    ok, code, sent = _admit(server, _invite("partner-1"), PARTNER)
    assert not ok and code == 401
    ch = parse_digest(next(line for line in sent[0].decode().split("\r\n")
                           if line.startswith("WWW-Authenticate")).split(": ", 1)[1])
    good = digest_response("u", "pw", ch["realm"], ch["nonce"], "INVITE", RURI)
    ok, code, _ = _admit(server, _invite("partner-1", auth=good, cseq=2), PARTNER)
    assert ok and code is None
    bad = digest_response("u", "nope", ch["realm"], ch["nonce"], "INVITE", RURI,
                          nc="00000002")
    ok, code, _ = _admit(server, _invite("partner-2", auth=bad), PARTNER)
    assert not ok and code == 401
    # Outside the allowlist: 403 before any challenge.
    ok, code, sent = _admit(server, _invite("stranger"), STRANGER)
    assert not ok and code == 403 and b"WWW-Authenticate" not in sent[0]
    # A source the server cannot tell is challenged, never waved through.
    server.allowlist = SourceAllowlist()
    ok, code, _ = _admit(server, _invite("unknown"), None)
    assert not ok and code == 401


def test_digest_sources_needs_an_allowlist(tmp_path):
    mgr = ConfigManager()
    cfg = Config()
    cfg.storage.local_path = str(tmp_path / "v")
    cfg.access = AccessConfig(digest=DigestAuthConfig(
        enabled=True, username="u", password="p", sources=[PARTNER]))
    assert not mgr.validate_config(cfg)           # every other address skips digest
    cfg.access.allowed_sources = [PARTNER, PEER_A]
    assert mgr.validate_config(cfg)
    cfg.access.digest.sources = ["not-an-ip"]
    assert not mgr.validate_config(cfg)
    cfg.access.digest.sources = [PARTNER]
    cfg.metadata = _metadata_cfg()
    cfg.tenants = TenancyConfig(enabled=True, key="account_id", map={
        "peer": TenantEntry("peer", sources=["192.0.2.300"])})
    assert not mgr.validate_config(cfg)


@pytest.mark.asyncio
async def test_digest_sources_over_loopback():
    """The same rule on a real listener: loopback is listed or it is not."""
    for listed, expected in ((["127.0.0.1/32"], 401), (["192.0.2.0/24"], 200)):
        cfg = Config(server=ServerConfig(listen_address="127.0.0.1", sip_port_udp=0,
                                         sip_port_tcp=0, sip_port_tls=0))
        cfg.access = AccessConfig(
            allowed_sources=["127.0.0.1/32", "192.0.2.0/24"],
            digest=DigestAuthConfig(enabled=True, username="u", password="pw",
                                    sources=listed))
        server = SIPRECServer(cfg)
        await server.start()
        cli = UDPClient(server._udp_transports[0].get_extra_info("sockname")[1])
        try:
            body, ctype = src.multipart(
                src.offer_sdp("0.0.0.0", (30000, 30002), (src.new_inline_key(),) * 2),
                src.rs_metadata())
            await cli.send(src.request("INVITE", RURI, f"lo-{expected}", 1,
                                       via_host=cli.host, via_port=cli.port,
                                       body=body, content_type=ctype))
            assert (await cli.final()).code == expected
        finally:
            await server.stop()
            await cli.close()


# ---------------------------------------------------------------------------
# tenants.map.<key>.sources
# ---------------------------------------------------------------------------

def _shared_cfg():
    """The existing SRC tied to its two addresses; no entries for the other."""
    cfg = Config()
    cfg.metadata = _metadata_cfg()
    cfg.lawful_basis = _basis("legitimate_interests")     # global: must not be used
    cfg.tenants = TenancyConfig(enabled=True, key="account_id", map={
        "existing-src": TenantEntry(
            "existing-src", lawful_basis=_basis("legitimate_interests"),
            sources=[PEER_A, f"{PEER_B}/32"])})
    return cfg


def test_keyless_call_from_a_tied_source_gets_that_tenant():
    for ip in (PEER_A, PEER_B):
        d = decide(_shared_cfg(), {}, source_ip=ip)
        assert d.deliver and d.tenant_id == "existing-src"
        assert d.lawful_basis.lawful_basis == "legitimate_interests"


def test_partner_call_without_account_id_is_quarantined_not_matched():
    d = decide(_shared_cfg(), {}, source_ip=PARTNER)
    assert not d.deliver and d.tenant is None and d.lawful_basis is None
    assert d.reason == "tenant key 'account_id' missing from metadata"


def test_partner_call_with_unknown_account_is_quarantined():
    d = decide(_shared_cfg(), {"account_id": ACCOUNT_A}, source_ip=PARTNER)
    assert not d.deliver and d.reason == "unknown tenant"


def test_a_tied_entry_is_never_usable_from_another_source():
    """Even a call that names the entry's key, from the wrong address."""
    d = decide(_shared_cfg(), {"account_id": "existing-src"}, source_ip=PARTNER)
    assert not d.deliver and d.reason == "tenant not allowed from this source"
    assert d.lawful_basis is None
    d = decide(_shared_cfg(), {"account_id": "existing-src"}, source_ip=PEER_A)
    assert d.deliver


def test_ambiguous_and_inactive_tied_entries_quarantine():
    cfg = _shared_cfg()
    cfg.tenants.map["other"] = TenantEntry(
        "other", lawful_basis=_basis("contract"), sources=["192.0.2.0/24"])
    d = decide(cfg, {}, source_ip=PEER_A)
    assert not d.deliver and d.reason == "source matches several tenants"
    cfg = _shared_cfg()
    cfg.tenants.map["existing-src"].active = False
    assert decide(cfg, {}, source_ip=PEER_A).reason == "tenant inactive"


# ---------------------------------------------------------------------------
# End to end through the pipeline, over loopback
# ---------------------------------------------------------------------------

def _loopback_cfg(tied_to):
    from tests.test_source_metadata_tenancy import _server_cfg
    cfg = _server_cfg()
    cfg.tenants = TenancyConfig(enabled=True, key="account_id", map={
        "existing-src": TenantEntry(
            "existing-src", lawful_basis=_basis("legitimate_interests"),
            sources=tied_to)})
    return cfg


@pytest.mark.asyncio
async def test_existing_src_delivered_and_partner_quarantined_end_to_end(tmp_path):
    # Loopback stands for the existing SRC: its keyless call is delivered
    # under the tied tenant's basis.
    cfg = _loopback_cfg(["127.0.0.1/32"])
    session = await _call(cfg, src.rs_metadata())
    assert session.source_ip == "127.0.0.1"
    pipe, webhooks = _pipeline(tmp_path / "a", cfg)
    r = await pipe.handle(session)
    assert r.status == "delivered" and r.decision.tenant_id == "existing-src"
    (lb,) = [a for a in r.vcon["attachments"] if a["purpose"] == "lawful_basis"]
    assert lb["body"]["lawful_basis"] == "legitimate_interests"
    webhooks.deliver_vcon.assert_called_once()

    # A partner-shaped call (unknown account) from the same address: held.
    session = await _call(cfg, src.source_metadata(ACCOUNT_A))
    pipe, webhooks = _pipeline(tmp_path / "b", cfg)
    r = await pipe.handle(session)
    assert r.status == "quarantined" and r.decision.reason == "unknown tenant"
    webhooks.deliver_vcon.assert_not_called()

    # Loopback now stands for the partner: its keyless call is not matched
    # to the existing SRC's tenant.
    cfg = _loopback_cfg(["192.0.2.0/24"])
    session = await _call(cfg, src.rs_metadata())
    pipe, webhooks = _pipeline(tmp_path / "c", cfg)
    r = await pipe.handle(session)
    assert r.status == "quarantined"
    assert r.decision.reason == "tenant key 'account_id' missing from metadata"
    webhooks.deliver_vcon.assert_not_called()
    assert not [a for a in r.vcon["attachments"] if a["purpose"] == "lawful_basis"]
