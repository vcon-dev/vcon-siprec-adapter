"""
Vendor extension metadata into parties and identifiers; tenant resolution;
quarantine; and the lawful-basis rule.

The SRS must never emit a vCon without a lawful_basis attachment and never
invent one. With tenancy on, the basis comes from the tenant map only; a
call whose tenant is unknown, inactive or without a basis is quarantined.
With tenancy off, the global basis applies, and without one the call is
quarantined too.
"""

import asyncio
import json
import socket
import struct
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from siprec_srs.config import (
    Config,
    ConfigManager,
    LawfulBasisConfig,
    MetadataConfig,
    ServerConfig,
    StorageConfig,
    TenancyConfig,
    TenantEntry,
)
from siprec_srs.pipeline import SessionPipeline
from siprec_srs.sip_server import SIPRECServer
from siprec_srs.siprec_parser import SIPRECParser
from siprec_srs.source_metadata import (
    apply_to_participants,
    extract_identifiers,
    keep_headers,
)
from siprec_srs.storage_handler import StorageHandler
from siprec_srs.tenancy import decide, has_lawful_basis
from siprec_srs.vcon_converter import VConConverter
from tests.fixtures import srtp_source as src
from tests.fixtures.sip_client import UDPClient

ACCOUNT_A = "3f2a9c1e-0000-4000-8000-00000000000a"
ACCOUNT_B = "3f2a9c1e-0000-4000-8000-00000000000b"

IDENTIFIERS = {
    "account_id": "ext:accountId",
    "user_id": "ext:userId",
    "calling_party_number": "ext:callingPartyNumber",
    "call_type": "ext:metaswitchRecordingMetadata.callType",
    "system_name": "ext:systemName",
    "recording_session_id": f"header:{src.SESSION_HEADER}",
}


def _metadata_cfg(**kw):
    base = dict(identifiers=dict(IDENTIFIERS), calling_party="calling_party_number",
                tel_e164=True, source_name="ucaas-siprec")
    base.update(kw)
    return MetadataConfig(**base)


def _tenancy(**entries):
    return TenancyConfig(enabled=True, key="account_id", map=entries)


def _basis(value="contract"):
    return LawfulBasisConfig(enabled=True, lawful_basis=value,
                             purposes=["recording", "transcription"],
                             justification="Tenant recording agreement")


# ---------------------------------------------------------------------------
# Parsing and identifiers
# ---------------------------------------------------------------------------

def test_vendor_block_outside_the_recording_namespace_is_captured():
    xml = src.source_metadata(ACCOUNT_A)
    ext = SIPRECParser().parse_vendor_extension(xml)
    assert ext["_element"] == "extensiondata"
    assert ext["_namespace"] == src.VENDOR_NS
    assert ext["metaswitchRecordingMetadata"]["accountId"] == ACCOUNT_A


def test_unknown_children_in_the_vendor_block_do_not_break_parsing():
    ns, ext_xml = src.vendor_block(ACCOUNT_A, "u1", "3615550123",
                                   extra="<futureField a='1'><x>y</x></futureField>")
    xml = src.rs_metadata(ns_decls=ns, extension_xml=ext_xml)
    parser = SIPRECParser()
    ext = parser.parse_vendor_extension(xml)
    assert ext["metaswitchRecordingMetadata"]["futureField"] == {"a": "1", "x": "y"}
    assert len(parser.parse_rs_metadata(xml)) == 2
    assert parser.parse_stream_labels(xml) == {"1": src.CALLEE[0], "2": src.CALLER[0]}


def test_identifiers_from_vendor_block_and_header():
    ext = SIPRECParser().parse_vendor_extension(
        src.source_metadata(ACCOUNT_A, user_id="user-77"))
    headers = keep_headers([(src.SESSION_HEADER, "550e8400-e29b-41d4-a716-446655440000"),
                            ("Authorization", "Digest secret"), ("Call-ID", "c1")])
    assert "authorization" not in headers
    ids = extract_identifiers(_metadata_cfg(), ext, headers)
    assert ids == {
        "account_id": ACCOUNT_A, "user_id": "user-77",
        "calling_party_number": "3615550123", "call_type": "interconnect",
        "system_name": "orchestration",
        "recording_session_id": "550e8400-e29b-41d4-a716-446655440000",
    }
    # Absent values are left out, never guessed.
    assert extract_identifiers(_metadata_cfg(), {}, {}) == {}


def test_calling_party_and_e164_on_parties():
    parser = SIPRECParser()
    xml = src.source_metadata(ACCOUNT_A)
    parts = parser.parse_rs_metadata(xml)
    ids = {"calling_party_number": "3615550123"}
    caller = apply_to_participants(_metadata_cfg(), parts, ids)
    assert caller == src.CALLER[0]
    assert {p["tel"] for p in parts} == {"+13615550123", "+13615550456"}
    # Ambiguous or absent caller: nobody is named.
    assert apply_to_participants(_metadata_cfg(), parts,
                                 {"calling_party_number": "999"}) is None
    twins = [dict(parts[0]), dict(parts[0], id="other")]
    assert apply_to_participants(_metadata_cfg(), twins, ids) is None


# ---------------------------------------------------------------------------
# Tenant decision
# ---------------------------------------------------------------------------

def test_decision_table():
    cfg = Config()
    cfg.metadata = _metadata_cfg()
    # Tenancy off: global basis or quarantine.
    assert not decide(cfg, {}).deliver
    cfg.lawful_basis = _basis("legitimate_interests")
    d = decide(cfg, {})
    assert d.deliver and d.lawful_basis.lawful_basis == "legitimate_interests"

    cfg.tenants = _tenancy(**{
        ACCOUNT_A: TenantEntry("tenant-a", lawful_basis=_basis("contract")),
        ACCOUNT_B: TenantEntry("tenant-b"),                       # no basis
        "acct-off": TenantEntry("tenant-off", lawful_basis=_basis(), active=False),
    })
    d = decide(cfg, {"account_id": ACCOUNT_A})
    assert d.deliver and d.tenant_id == "tenant-a"
    assert d.lawful_basis.lawful_basis == "contract"   # the tenant's, not the global
    for ids, reason in (
        ({}, "tenant key 'account_id' missing from metadata"),
        ({"account_id": "nobody"}, "unknown tenant"),
        ({"account_id": ACCOUNT_B}, "tenant has no lawful basis"),
        ({"account_id": "acct-off"}, "tenant inactive"),
    ):
        d = decide(cfg, ids)
        assert not d.deliver and d.reason == reason, (ids, d.reason)
        assert d.lawful_basis is None   # never falls back to the global basis


def test_config_parses_metadata_and_tenant_map(tmp_path):
    mgr = ConfigManager()
    cfg = mgr._parse_config({
        "metadata": {"identifiers": IDENTIFIERS, "calling_party": "calling_party_number",
                     "tel_e164": True, "source_name": "ucaas"},
        "tenants": {"enabled": True, "key": "account_id", "map": {
            ACCOUNT_A: {"tenant_id": "tenant-a",
                        "lawful_basis": {"lawful_basis": "contract",
                                         "purposes": ["recording"]},
                        "webhook_endpoints": [{"url": "https://a.example/vcons"}]},
            ACCOUNT_B: {"tenant_id": "tenant-b", "active": False},
        }},
        "quarantine": {"path": str(tmp_path / "q")},
        "storage": {"local_path": str(tmp_path / "v")},
    })
    a = cfg.tenants.map[ACCOUNT_A]
    assert a.tenant_id == "tenant-a" and a.lawful_basis.lawful_basis == "contract"
    assert a.webhook_endpoints[0].url == "https://a.example/vcons"
    assert cfg.tenants.map[ACCOUNT_B].lawful_basis is None
    assert not cfg.tenants.map[ACCOUNT_B].active
    assert cfg.quarantine.path == str(tmp_path / "q")
    assert mgr.validate_config(cfg)

    cfg.tenants.key = "not_an_identifier"
    assert not mgr.validate_config(cfg)
    cfg.tenants.key = "account_id"
    cfg.metadata.identifiers["bad"] = "body:foo"
    assert not mgr.validate_config(cfg)
    del cfg.metadata.identifiers["bad"]
    cfg.tenants.map[ACCOUNT_A].lawful_basis.lawful_basis = "because"
    assert not mgr.validate_config(cfg)


# ---------------------------------------------------------------------------
# End to end: SIPREC call -> pipeline -> stored or quarantined
# ---------------------------------------------------------------------------

def _pipeline(tmp_path, cfg):
    cfg.storage = StorageConfig(local_path=str(tmp_path / "vcons"))
    cfg.quarantine.path = str(tmp_path / "quarantine")
    cfg.webhooks.enabled = True
    webhooks = MagicMock()
    webhooks.deliver_vcon = AsyncMock(return_value={"status": "ok"})
    pipe = SessionPipeline(cfg, VConConverter(lawful_basis_config=cfg.lawful_basis,
                                              media_config=cfg.media),
                           StorageHandler(cfg.storage), webhooks)
    return pipe, webhooks


async def _call(cfg, xml, session_header="11111111-2222-3333-4444-555555555555"):
    """One SIPREC call over loopback: INVITE, a little SRTP, BYE."""
    from siprec_srs.srtp import SRTPContext
    from tests.test_srtp import _protect
    server = SIPRECServer(cfg)
    await server.start()
    cli = UDPClient(server._udp_transports[0].get_extra_info("sockname")[1])
    done = asyncio.get_running_loop().create_future()

    async def on_complete(session):
        done.set_result(session)
    server.set_session_complete_callback(on_complete)
    keys = (src.new_inline_key(), src.new_inline_key())
    body, ctype = src.multipart(src.offer_sdp("127.0.0.1", (5000, 5002), keys), xml)
    rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        await cli.send(src.request(
            "INVITE", "sip:recorder@127.0.0.1", "md-1", 1, via_host=cli.host,
            via_port=cli.port, body=body, content_type=ctype,
            extra_headers=[(src.SESSION_HEADER, session_header)]))
        answer = src.parse_answer((await cli.final()).text)
        for m, key, ssrc in zip(answer, keys, (1, 2)):
            ctx = SRTPContext(src.SUITE, key)
            for seq in range(10):
                hdr = struct.pack(">BBHII", 0x80, src.PT_AUDIO, seq, seq * 160, ssrc)
                rtp.sendto(_protect(ctx, hdr, src.mulaw_tone(), 0), ("127.0.0.1", m["port"]))
        await asyncio.sleep(0.1)
        await cli.send(src.request("BYE", "sip:recorder@127.0.0.1", "md-1", 2,
                                   via_host=cli.host, via_port=cli.port, to_tag="t"))
        await cli.final()
        return await asyncio.wait_for(done, 3)
    finally:
        rtp.close()
        await cli.close()
        await server.stop()


def _server_cfg():
    cfg = Config(server=ServerConfig(listen_address="127.0.0.1", sip_port_udp=0,
                                     sip_port_tcp=0, sip_port_tls=0))
    cfg.metadata = _metadata_cfg()
    cfg.lawful_basis = _basis("legitimate_interests")   # global, must be ignored
    cfg.tenants = _tenancy(**{ACCOUNT_A: TenantEntry("tenant-a", lawful_basis=_basis())})
    return cfg


def _att(vcon, purpose):
    return [a for a in vcon["attachments"] if a.get("purpose") == purpose]


@pytest.mark.asyncio
async def test_known_tenant_is_delivered_with_its_own_basis(tmp_path):
    cfg = _server_cfg()
    session = await _call(cfg, src.source_metadata(ACCOUNT_A, user_id="user-42"))
    pipe, webhooks = _pipeline(tmp_path, cfg)
    result = await pipe.handle(session)

    assert result.status == "delivered"
    assert Path(result.path).parent == tmp_path / "vcons" / "tenant-a"
    assert not (tmp_path / "quarantine").exists()
    kwargs = webhooks.deliver_vcon.call_args.kwargs
    assert kwargs["tenant_id"] == "tenant-a"

    v = result.vcon
    (lb,) = _att(v, "lawful_basis")
    assert lb["body"]["lawful_basis"] == "contract"   # tenant's, not the global
    (ident,) = _att(v, "siprec_identifiers")
    assert ident["body"]["tenant_id"] == "tenant-a"
    assert ident["body"]["source"] == "ucaas-siprec"
    assert ident["body"]["identifiers"]["account_id"] == ACCOUNT_A
    assert ident["body"]["identifiers"]["user_id"] == "user-42"
    assert ident["body"]["identifiers"]["recording_session_id"] == \
        "11111111-2222-3333-4444-555555555555"
    # Identifiers are not tags.
    tags = json.loads(_att(v, "tags")[0]["body"])
    assert ACCOUNT_A not in tags.values()

    # Parties: AOR kept, number in E.164, caller is the Session originator,
    # and each dialog's party comes from participantstreamassoc.
    parties = v["parties"]
    caller_idx = next(i for i, p in enumerate(parties) if p["sip"] == src.CALLER[1])
    assert parties[caller_idx]["tel"] == "+13615550123"
    session_obj = v["sessions"][0]
    assert session_obj.get("originator", 0) == caller_idx
    # Spec shape: the delivered vCon validates against the core-05 schema,
    # and siprec_identifiers carries a JSON object body.
    import jsonschema
    from tests.test_schema_validation import SCHEMA_PATH
    jsonschema.validate(instance=v, schema=json.loads(Path(SCHEMA_PATH).read_text()))
    assert isinstance(ident["body"], dict) and ident["encoding"] == "json"

    label_of_dialog = {a["dialog"]: json.loads(a["body"])["label"]
                       for a in _att(v, "stream_provenance")}
    assert sorted(label_of_dialog.values()) == ["1", "2"]
    for i, d in enumerate(v["dialog"]):
        want = src.CALLEE[1] if label_of_dialog[i] == "1" else src.CALLER[1]
        assert parties[d["parties"][0]]["sip"] == want


@pytest.mark.asyncio
async def test_unknown_tenant_is_quarantined_never_delivered(tmp_path):
    cfg = _server_cfg()
    session = await _call(cfg, src.source_metadata(ACCOUNT_B))
    pipe, webhooks = _pipeline(tmp_path, cfg)
    result = await pipe.handle(session)

    assert result.status == "quarantined"
    assert result.decision.reason == "unknown tenant"
    webhooks.deliver_vcon.assert_not_called()
    assert not (tmp_path / "vcons").exists() or not any((tmp_path / "vcons").rglob("*.json"))
    q = tmp_path / "quarantine"
    (vfile,) = q.glob("*.vcon.json")
    (rfile,) = q.glob("*.reason.json")
    reason = json.loads(rfile.read_text())
    assert reason["reason"] == "unknown tenant" and reason["tenant_key"] == ACCOUNT_B
    held = json.loads(vfile.read_text())
    assert not has_lawful_basis(held)                    # nothing invented
    assert all(d.get("body") for d in held["dialog"])    # audio inline, not published
    (ident,) = _att(held, "siprec_identifiers")
    assert "tenant_id" not in ident["body"]


@pytest.mark.asyncio
async def test_tenancy_off_and_no_basis_is_quarantined(tmp_path):
    cfg = _server_cfg()
    cfg.tenants = TenancyConfig()
    cfg.lawful_basis = LawfulBasisConfig(enabled=True, lawful_basis=None)
    session = await _call(cfg, src.rs_metadata())
    pipe, webhooks = _pipeline(tmp_path, cfg)
    result = await pipe.handle(session)
    assert result.status == "quarantined"
    assert result.decision.reason == "no lawful basis configured"
    webhooks.deliver_vcon.assert_not_called()


def test_profile_example_resolves_tenant_from_account_id(monkeypatch):
    monkeypatch.setenv("SIPREC_DIGEST_PASSWORD", "x")
    path = Path(__file__).resolve().parent.parent / "config" / "ucaas-siprec-source.example.yaml"
    cfg = ConfigManager().load_from_file(str(path))
    assert cfg.tenants.enabled and cfg.tenants.key == "account_id"
    assert cfg.metadata.identifiers["account_id"] == "ext:accountId"
    assert cfg.metadata.identifiers["recording_session_id"] == f"header:{src.SESSION_HEADER}"
    ext = SIPRECParser().parse_vendor_extension(src.source_metadata("acct-x"))
    ids = extract_identifiers(cfg.metadata, ext, {})
    assert ids["account_id"] == "acct-x" and ids["user_id"] == "user-0001"
    # The example tenant has no basis set, so its calls would be quarantined
    # until an operator fills one in.
    assert all(not (t.lawful_basis and t.lawful_basis.lawful_basis)
               for t in cfg.tenants.map.values())
