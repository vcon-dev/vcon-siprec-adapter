# SIPREC SRS to vCon Server

A Session Recording Server (SRS) that receives SIPREC recording sessions and
emits them as **spec-compliant vCons** (IETF `draft-ietf-vcon-vcon-core-05`,
syntax `0.5.0`).

## Features

- **SIPREC Protocol Support** — RFC 7866; UDP, TCP, and TLS transports.
- **Access control** (optional, off by default) — mutual TLS, SIP digest
  auth on INVITE, a source IP allowlist, and 503 at `max_sessions`.
- **Spec-compliant vCon emission** — vcon syntax `0.5.0`, one Session per recording session, `mediatype`,
  `base64url` body encoding, ISO-8601 UTC timestamps, attachment vs.
  analysis vs. dialog placed correctly.
- **Extension support** — emits structured attachments for the
  `sip-signaling` extension (call_id, recording_session_id, URIs) and the
  `lawful_basis` extension (recording consent / legitimate interest).
- **JWS signing** (optional) — RS256-sign every vCon before storage and
  delivery using a configured RSA private key.
- **External-media publishing** (optional) - publish audio to a filesystem or
  S3 bucket, then emit `url` + `sha512-<base64url>` `content_hash` instead of
  inlining audio.
- **Pluggable transcription** — `TranscriptionProvider` Protocol places
  WTF transcripts in `analysis[]` per `draft-howe-vcon-wtf-extension`.
  Default is no-op; plug in Whisper / Deepgram / etc. without modifying
  the converter.
- **Hardened webhook delivery** — per-endpoint HMAC-SHA256 body signing
  (`X-Hub-Signature-256`), `Idempotency-Key` header (= vCon UUID),
  exponential-backoff retries, and an optional dead-letter queue (DLQ)
  for vCons whose every endpoint fails.
- **Health & metrics** — built-in `/healthz` and Prometheus `/metrics`
  endpoint exposing webhook-delivery counters.
- **Local storage** — filesystem with configurable filename pattern.
- **Audio codec support** — G.711 (μ-law / A-law), G.722, Opus.
- **SRTP** — SDES-keyed SRTP (RFC 3711 / RFC 4568), suites
  `AES_CM_128_HMAC_SHA1_80` / `_32` and `AES_256_CM_HMAC_SHA1_80` / `_32`,
  negotiated per m-line from the offer's `RTP/SAVP` profile. Policy via
  `rtp.srtp: allow | require | off`. Keys are never written to the vCon.
- **Concurrent sessions** — multiple SIPREC sessions in flight at once.

## Quick Start

### Prerequisites

- Python 3.12+ recommended (3.8+ may work; Docker uses 3.12).
- An RSA private key (PEM) only if JWS signing is enabled.
- No PJSIP / `pjsua2` install. The SRS is a pure-Python asyncio SIP UAS
  plus RTP recorder.

### Installation

```bash
git clone https://github.com/vcon-dev/vcon-siprec-adapter
cd vcon-siprec-adapter

python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Or, for development:
pip install -e ".[dev]"
```

### Configuration

Configure via `config.yaml` (copy and edit) or environment variables.
A starter `.env.example` is committed.

```bash
cp .env.example .env
# or
cp config.yaml config.local.yaml
```

Common env vars include listen/storage/webhook settings plus optional
`SIPREC_PUBLIC_IP` (IP advertised in SDP/`Contact` when the host bind
address is not the public address). S3 publishing uses the standard AWS
credential provider chain; see *External audio publishing* below.

### Run the server

```bash
python main.py --config config.yaml
# or, with environment variables:
python main.py --env-file .env
# log-level override:
python main.py --log-level DEBUG
```

### Docker

```bash
docker build -t siprec-srs .

docker run -d \
  --name siprec-srs \
  -p 5060:5060/udp \
  -p 5060:5060/tcp \
  -p 5061:5061/tcp \
  -p 8080:8080/tcp \
  -v "$(pwd)/vcons:/app/vcons" \
  -v "$(pwd)/dlq:/app/dlq" \
  -v "$(pwd)/config.yaml:/app/config.yaml:ro" \
  -v "$(pwd)/certs:/app/certs:ro" \
  -e SIPREC_PUBLIC_IP=YOUR.PUBLIC.IP \
  -e SIPREC_VCON_API_TOKEN=change-me \
  siprec-srs
```

`SIPREC_VCON_API_TOKEN` enables the read-only retrieval API on the health
port (`GET /vcons`, `GET /vcons/<name>`, `Authorization: Bearer <token>`).
Leave it unset and those routes return `503 {"error": "vcon API disabled"}`.

## Configuration

All sections in `config.yaml` are optional; each ships with sensible
defaults. The most commonly tuned blocks:

```yaml
server:
  listen_address: "0.0.0.0"
  sip_port_udp: 5060
  sip_port_tcp: 5060
  sip_port_tls: 5061

storage:
  local_path: "./vcons"
  filename_pattern: "{timestamp}_{call_id}.vcon.json"

webhooks:
  enabled: true
  dlq_path: "./dlq"          # null disables the dead-letter queue
  endpoints:
    - url: "https://api.example.com/vcons"
      headers:
        Authorization: "Bearer your-token"
      retry_attempts: 3
      timeout: 30
      backoff_factor: 2.0
      hmac_secret: null      # set to enable X-Hub-Signature-256

media:
  mode: "inline"             # "inline" | "external"
  publisher: "none"          # "none" | "filesystem" | "s3"
  base_url: null             # optional public/CDN URL override
  key_pattern: "{recording_session_id}/{stream_id}.wav"
  filesystem:
    path: "./recordings"
  s3:
    bucket: null
    region: null
    prefix: ""
    endpoint_url: null
    retry_attempts: 3
    backoff_factor: 1.0

lawful_basis:
  enabled: true
  lawful_basis: "legitimate_interests"  # no default; unset + enabled omits the attachment (CON-1091)
  purposes: ["recording", "transcription", "analysis"]

signing:
  enabled: false
  private_key_path: null     # PEM path; RS256 only
  private_key_password: null

health:
  enabled: true
  host: "0.0.0.0"
  port: 8080
```

See `config.yaml` in the repo root for the full annotated reference.

### External audio publishing

`media.mode: inline` retains the default self-contained vCon behavior and
ignores publisher settings.

`media.mode: external` selects one of these publishers:

- `none` retains the previous operator-managed behavior. The adapter hashes
  the local WAV and composes its URL from `base_url` plus the WAV filename.
  `base_url` is required because the adapter does not copy the file.
- `filesystem` atomically copies each WAV below `filesystem.path`. If
  `base_url` is set, dialogs use that public or CDN URL. Otherwise, dialogs
  contain the stored file's absolute `file://` URL. Mount the destination into
  the container when running under Docker.
- `s3` uploads each WAV to `s3.bucket` using `key_pattern` and `s3.prefix`.
  If `base_url` is set, dialogs use it as a CDN or public URL origin.
  Otherwise, the adapter derives the standard S3 HTTPS object URL.
  `endpoint_url` supports S3-compatible stores.

S3 credentials come from boto3's standard AWS credential provider chain,
including IAM roles, web identity, shared credentials, and the
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `AWS_SESSION_TOKEN`
environment variables. Do not put credentials in `config.yaml`.

The minimal S3 identity policy needs `s3:PutObject` for the configured bucket
and prefix. The adapter does not list or delete objects. Bucket lifecycle rules
or filesystem operations own retention.

Publishing fails closed. S3 retries transient network, throttling, and server
errors using bounded exponential backoff. If any stream still fails, the
adapter does not sign, store, or deliver a partial vCon, and it keeps temporary
WAV files for operator recovery. It does not fall back to inline audio.

### Transport and access control

Each control is off by default and set in `config.yaml`. Status codes follow
RFC 3261.

| Setting | Effect |
| --- | --- |
| `server.transports` | SIP listeners to open, any of `udp`, `tcp`, `tls`. Run `[tls]` when the SRC sends SDES keys, since those keys travel in the SDP. |
| `server.tls_verify_client`, `tls_client_ca` | Mutual TLS: the TLS listener requires a client certificate that chains to the CA. Without one the handshake fails. |
| `server.tls_client_names` | Also require the client certificate's CN or a DNS SAN to be one of these. Use it when the client CA is a public one. |
| `access.allowed_sources` | IPs and CIDRs. A request from any other source gets `403 Forbidden`. |
| `access.digest` | Digest auth on dialog-creating INVITEs: `401 Unauthorized` with a `WWW-Authenticate` challenge (MD5 and/or SHA-256, `qop=auth`). Wrong credentials are challenged again; an expired nonce is challenged with `stale=TRUE`; a replayed nonce count is refused. In-dialog requests (re-INVITE, BYE) are not challenged; they must come from the INVITE's source address, or from any allowlisted source when `access.allowed_sources` is set. The password comes from `SIPREC_DIGEST_PASSWORD`. |
| `access.digest.sources` | Optional. Only INVITEs from these IPs or CIDRs are challenged; other allowlisted sources are admitted without credentials, so an SRS can serve one SRC that authenticates and one that cannot. Empty: every source is challenged. Requires `access.allowed_sources`. |
| `server.max_sessions` | A new INVITE beyond this many live sessions gets `503 Service Unavailable` with `Retry-After`, so an SRC with SRV failover moves to its next target. |

CRLF keepalives (RFC 5626) on TCP and TLS connections get a CRLF pong.

`config/ucaas-siprec-source.example.yaml` is a complete profile for a UCaaS
SIPREC source that dials out over TLS with digest auth and SDES SRTP.

### Source metadata, tenants and quarantine

A hosted platform's SIPREC source can carry the account, the triggering user
and a logical call id outside RFC 7865: in a vendor extension block (any
direct child of `<recording>` outside the RFC 7865 namespace) or a SIP
header. `metadata.identifiers` names where each value lives (`ext:accountId`,
`header:X-Example-Session`); the values go into a `siprec_identifiers`
attachment. `metadata.calling_party` marks the caller as the Session
originator; `metadata.tel_e164` normalises NANP numbers.

With `tenants.enabled`, `tenants.key` (one of those identifiers) is looked up
in `tenants.map`. A known, active tenant's vCon is stored under
`<storage.local_path>/<tenant_id>/`, sent to that tenant's
`webhook_endpoints` if set (else the global ones) with an `X-Tenant-ID`
header, and carries **that tenant's** `lawful_basis`. There is no default
tenant.

A map entry may list `sources` (IPs or CIDRs). A call whose metadata carries
no tenant key gets that entry only if it comes from one of those sources, and
a call from any other source never gets it, even one that names its key. That
is how an SRC with no tenant key in its metadata shares an SRS with one that
has one: the first is tied to its addresses, the second's accounts are
looked up by key. A keyless call from an untied source, or one tied to
several entries, is quarantined.

**The SRS never emits a vCon without a `lawful_basis` attachment and never
invents one.** A call with no applicable basis (tenancy off and no global
`lawful_basis.lawful_basis`; or an unknown, inactive or basis-less tenant) is
written to `quarantine.path` with a `.reason.json` sidecar, audio inline and
no basis, and is not stored with delivered vCons or sent anywhere.

### Transfer segments

Some SRCs open a new SIPREC session for each transfer segment (new INVITE,
Call-ID and metadata session) and keep one value the same across them, often
a header, without a BYE on the previous segment. With `segments.enabled` and
`segments.key` naming that value (an identifier from `metadata.identifiers`):

- a new segment ends any live session with the same key (`end_previous`);
- a segment with no RTP for `idle_timeout` seconds ends without a BYE,
  unless every stream is on hold;
- `window` seconds after the last segment ends, with none still live, the
  segments are emitted as **one vCon**: one Session Object per segment, in
  order, each with its own `session_id` (Recording-Session id, SIP Call-ID),
  each later Session referencing the one before as `precursor`; parties
  merged across segments by uuid, AOR or tel; the `lawful_basis` attachment
  covers every Session. Segments that disagree on the tenant are
  quarantined.

A segment that ends after its call was emitted becomes a second vCon; both
carry the key in `siprec_identifiers`.

## Generated vCon Format

A typical signed vCon emitted by this server looks like the following.
Before signing, the same payload appears at the top level — after
signing, it's wrapped in a JWS form (`payload` + `signatures`).

```json
{
  "vcon": "0.5.0",
  "uuid": "019e08c5-3065-868f-9dd8-dd37220d739c",
  "created_at": "2026-05-08T12:00:00+00:00",
  "extensions": ["sip-signaling", "lawful_basis"],
  "parties": [
    { "tel": "+1234567890", "name": "Alice" },
    { "tel": "+1987654321", "name": "Bob" }
  ],
  "sessions": [
    {
      "start": "2026-05-08T12:00:00+00:00",
      "duration": 300,
      "parties": [0, 1],
      "session_id": { "local": "session-456", "remote": "call-123@example.com" },
      "dialog": [0]
    }
  ],
  "events": [
    { "type": "join", "time": "2026-05-08T12:00:01+00:00", "sessions": 0, "party": 0 }
  ],
  "dialog": [
    {
      "type": "recording",
      "start": "2026-05-08T12:00:00+00:00",
      "parties": [0],
      "mediatype": "audio/wav",
      "duration": 12.34,
      "filename": "stream_0.wav",
      "encoding": "base64url",
      "body": "UklGRiQ...",
      "sip_call_id": "call-123@example.com"
    }
  ],
  "attachments": [
    {
      "purpose": "session_metadata",
      "party": 0, "session": 0,
      "encoding": "json",
      "body": "{\"call_id\":\"call-123@example.com\", ... }"
    },
    {
      "purpose": "sip-message-trace",
      "party": 0, "session": 0,
      "mediatype": "application/json",
      "encoding": "json",
      "body": "{\"call_id\":\"call-123@example.com\", ... }"
    },
    {
      "purpose": "stream_provenance",
      "party": 0, "dialog": 0,
      "encoding": "json",
      "body": "{\"stream_id\":\"stream_0\",\"source\":\"rtp_capture\"}"
    },
    {
      "purpose": "tags",
      "party": 0, "session": 0,
      "encoding": "json",
      "body": "{\"source\":\"siprec\",\"call_id\":\"call-123@example.com\",\"recording_session_id\":\"session-456\"}"
    },
    {
      "purpose": "lawful_basis",
      "party": 0, "session": 0,
      "mediatype": "application/json",
      "encoding": "json",
      "body": {"lawful_basis": "legitimate_interests", "...": "..."}
    }
  ]
}
```

Notes on the core-05 shape:
- One SIPREC recording session is one Session Object. Each captured stream is
  a `recording` Dialog (contributor party in `parties`) that the Session
  references. `session_id` (`{local: Recording-Session-ID, remote: SIP
  Call-ID}`) sits on the Session because it applies to every Dialog.
  `originator` is on the Session, set only when the SRC identifies the
  calling party and that party is not first in `parties`.
- RFC 7865 `associate-time` / `disassociate-time` become `join` / `drop`
  Events (`sessions` plus `party`, no `dialog`). A missing time yields no
  Event.
- `lawful_basis` attachments carry `purpose: "lawful_basis"` only, scoped with
  `party` plus `session`. The legacy `type` key is no longer written.
  There is no default basis: if `lawful_basis.lawful_basis` is unset while
  `lawful_basis.enabled` is true, the adapter logs a warning and omits the
  attachment (`CON-1091`; see CHANGELOG).
- Transcripts (when a `TranscriptionProvider` is configured) appear in
  `analysis[]`, **not** `attachments[]`, per `draft-howe-vcon-wtf-extension`.
- External-media mode replaces the dialog `body` + `encoding` with `url` +
  `content_hash` of the form `sha512-<base64url-unpadded(digest)>`.

### Verifying a signed vCon

```python
from vcon import Vcon
from cryptography.hazmat.primitives import serialization

vcon = Vcon.build_from_json(open("recording.vcon.json").read())
public_key_pem = open("vcon-signing.pub.pem", "rb").read()
assert vcon.verify(public_key_pem) is True
```

### Verifying a webhook signature (receiver side)

```python
import hmac, hashlib
def verify(secret: str, body: bytes, header: str) -> bool:
    expected = "sha256=" + hmac.new(
        secret.encode(), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, header or "")
```

The `Idempotency-Key` header is set to the vCon UUID, so receivers can
dedupe retries and DLQ replays safely.

## Testing SIPREC capture

There is no checked-in SIPp scenario file. The loopback capture test
drives INVITE → RTP → BYE → vCon without an external SIP stack:

```bash
.venv/bin/python -m pytest tests/test_siprec_capture.py -q
```

### Synthetic SIPREC source

`tools/synthetic_siprec_source.py` plays a UCaaS SIPREC source end to end,
in the shape the source confirmed for production: TLS (or TCP/UDP)
signalling with `Require: siprec`, a digest challenge answered per INVITE,
two `sendonly` SDES-SRTP streams with PCMU on payload type 0 (`--codec PCMA`
for 8) and telephone-event, `c=IN IP4 0.0.0.0` in every offer, rs-metadata
with a vendor extension block, and a session header. A hold is a re-INVITE
setting the paused party's stream to `inactive` while the other keeps
sending; resume sets it back to `sendonly` (`--rekey` for new keys). The
call ends on one BYE; `--transfer` adds a second SIPREC session with no BYE
on the first. Every packet is stamped from one sampling clock for the call.

```bash
SIPREC_SOURCE_DIGEST_PASSWORD=... python3 tools/synthetic_siprec_source.py \
    --host srs.example.net --port 5061 --transport tls --ca ca.pem \
    --digest-user recording-source --account-id <account uuid> \
    --talk 5 --hold 3
```

It prints a JSON report: Call-IDs, the WAV length the SRS should write per
stream of each segment, how many 401 challenges it answered, every final
response.

`tests/test_synthetic_source.py` runs it against the real app configured
from `config/ucaas-siprec-source.example.yaml` and checks the one vCon that
comes out: tenant, lawful basis, both Sessions, exact audio lengths, no SDES
keys. It also proves an unknown account is quarantined and a wrong password
records nothing.

For live-target debugging, see [`docs/`](docs/) (DigitalOcean runbook,
capture-window runbook, and complex-call-flow notes).

## Health and metrics

When `health.enabled: true`, the server listens on `:8080` and exposes:

- `GET /healthz` — JSON `{"status": "ok", "timestamp": "..."}`.
- `GET /metrics` — Prometheus text format with counters
  `siprec_webhook_total_attempts`, `siprec_webhook_successful`,
  `siprec_webhook_failed`, `siprec_webhook_retries`.

## API Reference

### Command Line Options

- `--config FILE` — path to YAML configuration file
- `--env-file FILE` — path to environment file
- `--log-level LEVEL` — `DEBUG` | `INFO` | `WARNING` | `ERROR`

### Configuration Options

See `config.yaml` for the complete reference.

## Development

### Running Tests

The suite currently collects **125 tests**. All of them run offline with
the project venv (no PJSIP / `pjsua2`):

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

Focused capture / publisher checks:

```bash
.venv/bin/python -m pytest tests/test_siprec_capture.py tests/test_media_publisher.py -q
```

Coverage:

```bash
.venv/bin/python -m pytest --cov=siprec_srs -q
```

### Code Formatting

```bash
black siprec_srs/ tests/
flake8 siprec_srs/ tests/
mypy siprec_srs/
```

## License

MIT — see [`LICENSE`](LICENSE).

## Contributing

Issues and pull requests are welcome at
<https://github.com/vcon-dev/vcon-siprec-adapter>. Please run
`pytest -q` and `black` before opening a PR. Start with
[`docs/README.md`](docs/README.md) for the documentation map.
