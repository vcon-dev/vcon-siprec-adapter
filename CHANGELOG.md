# Changelog

All notable changes to this project are documented here. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the
project loosely follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

> Test counts inside dated entries below are point-in-time figures for
> that entry. The suite currently collects **280 tests**.

### 2026-12-17 The UCaaS source's confirmed call shape

The source confirmed its production shape, which differs from the example in
its documentation. Nothing in the SRS changes behaviour; the synthetic
source, the profile example and the tests now match the confirmed shape.

- **Payload types are the standard static ones**: PCMU on 0, PCMA on 8. The
  documented example paired 8 with `PCMU/8000`; production does not. The
  synthetic source offers `0 101` with `a=rtpmap:0 PCMU/8000` (`--codec
  PCMA` offers 8). Tests show 0 answered and decoded as PCMU, 8 answered
  and decoded as PCMA whether or not the offer maps it, and an offer of both
  answered on 0. The rtpmap still names the encoding (RFC 4566), so a
  remapped static number is still decoded by its name.
- **`c=IN IP4 0.0.0.0` in every offer**, initial, hold and resume. Tests show
  it is read neither as a hold (direction comes from the direction
  attributes only) nor as a media address: the answer carries the SRS's own
  address, and media is recorded from whatever address it arrives from,
  including a new source port mid-call.
- **Hold pauses one party**: a re-INVITE sets that stream to `a=inactive`
  while the other stays `a=sendonly`; resume sets it back. Tested on a bare
  server and through the app: one recorder per stream, the paused stream's
  gap as silence, both streams exactly as long as the source's timeline.
- **One session per call, one BYE**: the profile example now has segment
  joining off. A new end-to-end test runs a call through a one-sided hold
  and resume to a single BYE and gets one vCon with one Session at once.
- The synthetic source stamps every packet from one sampling clock per call
  (whole 20 ms slots), keeps per-stream state, holds one party while the
  other talks, and resumes without a rekey unless `--rekey` is given. Its
  report gives the expected WAV length per stream.

### 2026-12-17 Per-source digest and per-source tenants

For one SRS shared by an SRC that authenticates and carries a tenant key,
and an SRC that has neither. Both keys are optional; a config without them
behaves exactly as before.

- **`access.digest.sources`** (IPs or CIDRs): only INVITEs from these
  sources are challenged. Other allowlisted sources are admitted without
  credentials. Empty: every source is challenged, as before. Validation
  requires `access.allowed_sources` with it, since any other address would
  otherwise skip digest. A source the server cannot identify is challenged.
- **`tenants.map.<key>.sources`** (IPs or CIDRs): a call with no tenant key
  gets this entry only from one of these sources, and the entry is never
  used for a call from any other source, even one that names its key
  (`tenant not allowed from this source`). A keyless call from an untied
  source is quarantined as before; one tied to several entries is
  quarantined (`source matches several tenants`). `decide()` takes the
  call's `source_ip`, which the pipeline passes from the INVITE.

### 2026-12-14 Synthetic SIPREC source, end-to-end test

- `tools/synthetic_siprec_source.py`: a UCaaS-shaped SRC. TLS/TCP/UDP,
  digest challenge answered per INVITE, two `sendonly` SDES-SRTP streams
  (`8 101`, `rtpmap:8 PCMU/8000`) paced in real time with a sampling clock
  that runs across a hold, telephone-event in place of audio, rs-metadata
  with a vendor block, the session header, hold and rekeyed resume, a
  transfer with no BYE on the first segment. Library (`SyntheticSource`,
  `run_call`) and CLI (password from `SIPREC_SOURCE_DIGEST_PASSWORD`).
- `tests/test_synthetic_source.py` runs it against `main.SIPRECSRSApp`
  configured from `config/ucaas-siprec-source.example.yaml` (TLS only,
  digest, allowlist, SRTP required, tenant map, segments) with a local
  webhook receiver: one vCon, to the tenant, two Sessions, exact audio
  lengths, the tenant's basis, no SDES keys, schema valid. Also: unknown
  account quarantined, wrong password records nothing, the CLI as a
  subprocess.
- `SRTPContext.protect()` (sender side, for the source and tests).
- The source's wire builders moved from `tests/fixtures/srtp_source.py`
  into the tool; the fixture re-exports them, so tests and tool share one
  description of the offer and metadata.

### 2026-12-14 Transfer segments joined into one vCon

For SRCs that open a new SIPREC session per transfer segment and keep one
value (a header) the same across them. Off by default (`segments`).

- `segments.key` names that value (an identifier). A new segment ends any
  live session with the same key (`end_previous`), for SRCs that send no
  BYE on the previous segment; a later BYE for it gets `200` and does
  nothing. `idle_timeout` ends a segment with no RTP and no signalling,
  except while every stream is held.
- `SegmentJoiner` emits a call `window` seconds after its last segment
  ended, once no segment with the key is live, as **one vCon**.
- `VConConverter.convert_segments_to_vcon`: one Session Object per segment
  with its own `session_id` (Recording-Session id, SIP Call-ID) and
  Dialogs, Events and attachments scoped to it; Session k references k-1 as
  `precursor`; parties merged across (never within) segments by uuid, AOR,
  then tel; one `lawful_basis` attachment covering every Session.
  `convert_session_to_vcon` is the one-segment case, output unchanged.
- Segments naming different tenants are quarantined.
- The server's session end is one idempotent `end_session` (BYE,
  superseded, idle), so no session is handed on twice.
- Limitation: a segment that ends after its call was emitted becomes a
  second vCon; both carry the key in `siprec_identifiers`.

### 2026-12-14 Source metadata, tenants, quarantine, lawful basis enforced

**Behaviour change: the SRS no longer emits a vCon without a
`lawful_basis` attachment.** Before, with `lawful_basis.lawful_basis` unset
(or `lawful_basis.enabled: false`) it stored and delivered the vCon without
one. Now that vCon goes to `quarantine.path` instead. The shipped
`config.yaml` sets a basis, so a deployment using it is unaffected.

- **Vendor extension blocks** are captured when they sit outside the RFC
  7865 namespace, not only when named `*Extension`. A block such as
  `<xx:extensiondata>` was silently dropped before. Unknown children are
  kept, verbatim, as before.
- **`metadata.identifiers`** lifts named values out of the vendor block
  (`ext:<element>` or `ext:a.b`) and the INVITE headers (`header:<Name>`)
  into a `siprec_identifiers` attachment (JSON object body), not tags.
  `metadata.calling_party` names the caller; the matching participant
  becomes the Session originator. `metadata.tel_e164` normalises NANP
  numbers. INVITE headers are kept on the session minus `Authorization`.
- **Tenant map** (`tenants`, off by default): the tenant comes from one
  identifier, never a default. A known, active tenant's vCon carries that
  tenant's own `lawful_basis` (never the global one), is stored under
  `<storage.local_path>/<tenant_id>/`, and goes to the tenant's
  `webhook_endpoints` if set, with `X-Tenant-ID`.
- **Quarantine**: a missing or unknown tenant key, an inactive tenant, a
  tenant without a basis, or (tenancy off) no global basis sends the vCon to
  `quarantine.path` with a `.reason.json` sidecar. It is built with no
  basis and inline audio, never published, stored or delivered.
- Session handling moved from `main.py` into `siprec_srs/pipeline.py`
  (`SessionPipeline`) so the same path is testable end to end.
- `lawful_basis` values are validated at startup, globally and per tenant.

### 2026-12-14 Hold and resume inside one recording session

A mid-call re-INVITE (hold, resume, rekey, codec change) keeps one
recording per stream on one timeline.

- **Answer direction per RFC 3264 6.1.** `parse_sdp` records each
  m-line's direction (session-level as default). An offer of `inactive`
  (a hold) or `recvonly` is answered `inactive`; `sendonly` / `sendrecv`
  are answered `recvonly`. Before, every m-line was answered `recvonly`.
  An m-line offered on port 0 is answered on port 0 and its recorder kept.
- **A re-offer that repeats the SRTP key keeps the context and our answer
  key.** Before, every re-offer rebuilt the context, resetting its
  rollover counter: after 65536 packets (about 21 minutes) a hold made
  every later packet fail authentication.
- **A rekey carries the rollover state on**, and the old key stays as a
  fallback until 50 packets authenticate under the new one, so packets
  sealed before the SRC switched are not lost.
- **The WAV is one timeline.** Gaps are filled with silence: from the RTP
  timestamps when they agree with the wall clock (loss, skipped
  telephone-event packets, a hold with the timestamp clock running), from
  the wall clock when they do not (timestamps paused over a hold, a new
  SSRC on resume). A timestamp that jumps ahead of real time is not a gap.
  Before, a hold was spliced out and the audio after it was early.
- Each recording Dialog `start` is its stream's first RTP packet, not the
  INVITE time. `stats()` adds `first_packet_at`, `samples_written`,
  `silence_samples`; `srtp_auth_failures` counts at the recorder.

### 2026-12-14 Transport and access control

Every control is off by default; existing deployments behave as before.

- **`server.transports`**: open any of `udp`, `tcp`, `tls`. Default all
  three (unchanged). A source that sends SDES keys should get `[tls]`.
- **Mutual TLS**: `server.tls_verify_client` + `tls_client_ca` require a
  client certificate chained to that CA; `tls_client_names` optionally pins
  the CN or a DNS SAN. TLS 1.2 minimum.
- **Source allowlist**: `access.allowed_sources` (IPs, CIDRs, IPv4-mapped
  IPv6 handled). Anything else gets `403 Forbidden`.
- **Digest auth** on dialog-creating INVITEs (`access.digest`): `401` with
  `WWW-Authenticate` (MD5 and/or SHA-256, `qop=auth`), stateless HMAC
  nonces, `stale=TRUE` for an expired nonce, replayed nonce counts refused,
  Request-URI bound. In-dialog requests are not re-challenged; they must
  come from the INVITE's source, or any allowlisted source when an
  allowlist is set. Password from `SIPREC_DIGEST_PASSWORD`.
- **`503 Service Unavailable` + `Retry-After`** for new INVITEs at
  `server.max_sessions`, which was parsed but never enforced.
- CRLF keepalives (RFC 5626) on TCP/TLS get a CRLF pong instead of closing
  the connection.
- Responses carry `Server: <server.user_agent>`.
- `config/ucaas-siprec-source.example.yaml`: a complete profile for a
  UCaaS SIPREC source (TLS only, digest, allowlist, `rtp.srtp: require`).

### 2026-12-14 SDES SRTP media

First opened 2026-09-12, rebased onto the core-05 port.

- **SRTP receive** (RFC 3711, SDES keying per RFC 4568). An `RTP/SAVP`
  m-line is answered SAVP with the first supported `a=crypto` suite
  (`AES_CM_128_HMAC_SHA1_80/_32`, `AES_256_CM_HMAC_SHA1_80/_32`) and a
  fresh answer key; media is authenticated and decrypted before the
  existing depacketizer. Mixed AVP/SAVP offers work per m-line; re-offers
  rekey the live recorder.
- **`rtp.srtp`** policy: `allow` (default) | `require` | `off`. Offers
  outside policy, or SAVP with no supported suite, get `488`.
- `stream_provenance` attachments now carry `transport` (`RTP/AVP` or
  `RTP/SAVP`) and, for SRTP, `srtp_suite`. Never the key.
- **SDES keys never reach the vCon.** `siprec_wire` SDP has every
  `inline:` key replaced with `[redacted]`; `session_metadata` and
  `sip-message-trace` `media_streams` drop `crypto` and `srtp_answer` and
  keep only the suite names.
- **Payload types decode by the offer's `a=rtpmap` name**, falling back to
  the RFC 3551 static table only for unmapped types. A published SIPREC
  offer names payload type 8 (static PCMA) `PCMU/8000`; it is now answered
  `8 PCMU` and decoded as mu-law, where before it was answered PCMA and
  decoded as A-law.
- Unhandled payload types (telephone-event, comfort noise) are counted per
  type in `stats()["skipped_payload_types"]` and warned once per type.
- The SRTP rollover counter advances only after a packet authenticates
  (RFC 3711 3.3.1), so one corrupt packet cannot desynchronise the stream.
- `cryptography` declared in `requirements.txt` (signing already used it).
- Not included: AES-GCM suites, MKI, replay window, DTLS-SRTP.

## [2.0.0]

### 2026-11-01 Port to vCon core-05 (syntax 0.5.0)

**Breaking: output is no longer readable as 0.4.0.** Consumers must accept
`"vcon": "0.5.0"`. Requires `vcon>=1.0.3,<2` (1.0.3 is on PyPI). This
replaces the `vcon>=0.10.0,<1` safety pin from #13.

- One SIPREC recording session is now one Session Object in `sessions[]`:
  `start`, `duration` (from start and end time), `parties` (the receivers),
  `session_id` `{local: Recording-Session-ID, remote: SIP Call-ID}`, and
  `dialog` (the per-stream recording Dialogs). `session_id` moved off the
  Dialogs because it applies to all of them. `originator` moved from the
  Dialog to the Session and is set only when the SRC's `callingParty` names a
  participant who is not first in `parties`. It is never guessed.
- Recording Dialogs no longer carry `originator` or `session_id`; `parties`
  holds the contributor only. The adapter never emitted a recording-set
  Dialog.
- RFC 7865 `associate-time` and `disassociate-time` (parsed from
  `participantsessionassoc`) become `join` and `drop` Events with `sessions`
  and `party`. No time, no Event.
- Attachments are scoped `party` plus `session` (tags, session_metadata,
  siprec_wire, sip-message-trace, lawful_basis); `stream_provenance` keeps its
  `dialog` index.
- `lawful_basis` attachment: `purpose` only, the legacy `type` key is removed,
  scoped `party` plus `session`. `add_lawful_basis_attachment` takes
  `session_index` (default 0) and no longer defaults `dialog_index`.
  Behaviour unchanged: no basis is configured, none is emitted.
- Transcription `analysis[]` entries use `type: "wtf_transcription"` (the WTF
  draft's required value; was `"transcript"`) and carry the WTF document as
  the JSON `body` value instead of a `json.dumps` string. Only affects
  deployments that plug in a transcription provider.
- `Signer` takes `alg` (default RS256) and refuses `none` and non-RSA JWS
  algorithms with `SigningError`.
- Vendored schema `tests/schema/vcon_json_schema.json` replaced verbatim with
  core-05 Appendix C.
- Fixed `setup.py` description (named core-02) and `docs/ONBOARDING.md`.
- Version 1.0.0 to 2.0.0.

## Before 2.0.0

### 2026-09-26 Require vcon 0.10.0

- Require `vcon>=0.10.0`, the first vcon-lib release that writes draft-ietf-vcon-vcon-core-04 attachment defaults and raw JSON bodies, and omits empty `meta`/`metadata`.

### 2026-09-26 — Spec-shape cleanup, lawful_basis default removed (CON-1091)

**Behaviour changes for deployments — read before upgrading:**

- **`lawful_basis.lawful_basis` no longer defaults to
  `"legitimate_interests"`.** A deployment that relies on the old
  hardcoded default and never set this key gets no `lawful_basis`
  attachment on emitted vCons from this release on (one WARNING is logged
  per session instead). To keep emitting the attachment, set it
  explicitly: `lawful_basis.lawful_basis: "legitimate_interests"` in
  `config.yaml` (or whichever basis is actually correct for the
  deployment), or the `SIPREC_LAWFUL_BASIS` env var when running without a
  config file. `lawful_basis.enabled` still defaults to `true` and still
  gates the attachment outright.
- **Inline recording-dialog audio (`dialog[].body` with
  `encoding: "base64url"`) is now unpadded base64url.** The encoder was
  already labeled base64url but never actually stripped the trailing `=`
  padding standard base64 uses; a consumer that decodes this body with a
  strict/standard base64 decoder needs to re-pad first (or use a
  base64url decoder that tolerates missing padding). `content_hash`
  values were already unpadded and are unaffected.

**Spec-shape fixes:**

- `lawful_basis` attachments now carry `purpose: "lawful_basis"`
  (draft-ietf-vcon-vcon-core-04) in addition to `type: "lawful_basis"`
  (`draft-howe-vcon-lawful-basis`, and conserver's `pii_redact` link,
  which still keys off `type`); the body is the raw JSON object rather
  than a `json.dumps` string, and the attachment gained `mediatype:
  "application/json"`. Also fixes `Vcon.is_valid()` rejecting this
  attachment for lacking `purpose` (see `vcon_extensions.py`).
- `tags`, `session_metadata`, `siprec_wire`, and `stream_provenance`
  attachments were missing `start` (all four) and `mediatype` (all four),
  and `siprec_wire` was additionally missing `party`/`dialog` — all
  required by the Attachment Object whenever a body is present. Found by
  the new vendored-schema test; fixed by adding the missing fields, no
  attachment restructuring.
- Removed dead code: `VConConverter.create_summary_vcon`,
  `merge_audio_streams`, and `_replace_with_merged_audio` (unreferenced;
  the last of the three also still emitted the legacy `mimetype` field).
- `config.yaml`'s example webhook Bearer token is now the obviously-fake
  `CHANGE_ME` instead of a token-shaped placeholder.
- Vendored the vCon WG's JSON Schema
  (`tests/schema/vcon_json_schema.json`, see `tests/schema/SOURCE.md`) and
  added `tests/test_schema_validation.py`, which builds a vCon through the
  real SIPREC-capture -> converter path and validates it against that
  schema plus this repo's own non-negotiables (no legacy `mimetype`,
  required attachment fields, body shape by encoding, no empty
  `meta`/`metadata`, unpadded base64url).
- Added `.github/workflows/tests.yml` (pull_request + push to main): this
  repo had no CI before now.
- `requirements.txt`: added `jsonschema` (schema test) and
  `pytest-aiohttp` (already required by
  `tests/test_webhook_delivery.py`'s `aiohttp_server` fixture, but missing
  from `requirements.txt` — a plain `pip install -r requirements.txt` could
  not previously run the full suite).

### 2026-07-30 — External audio publishing (filesystem + S3)

- **`media.publisher`** added: `none` | `filesystem` | `s3`. In
  `mode: external`, the adapter can now publish the captured WAV itself
  instead of only labelling a URL.
  - `filesystem` copies each recording atomically under
    `media.filesystem.path`.
  - `s3` uploads to `media.s3.bucket` using boto3's standard AWS
    credential provider chain, with bounded retries for transient
    network / throttling / 5xx errors.
  - `none` preserves the previous operator-managed behavior and still
    requires `media.base_url`.
- **Deterministic object keys** via `media.key_pattern`
  (default `{recording_session_id}/{stream_id}.wav`).
- **URL derivation:** `media.base_url` overrides the publisher URL for
  CDN / public front doors; otherwise filesystem emits `file://` and S3
  emits its HTTPS object URL.
- **Fail-closed publishing:** if any stream cannot be published, no vCon
  is signed, stored, or delivered, and temporary WAVs are retained for
  operator recovery. No silent fallback to inline audio.
- **Startup validation** for media mode, publisher name, bucket / path,
  retry settings, and `key_pattern`.
- `boto3` added to `requirements.txt`.

### 2026-07-29 — NetSapiens / Crexendo interop fixes

- SDP answers echo `a=label` per RFC 7866 §5.2 (root cause of the
  zero-RTP interop failure).
- Streams correlate to participants via rs-metadata instead of
  positional order, with positional mapping only as a fallback.
- Re-INVITE / UPDATE re-offers are answered with SDP and updated
  rs-metadata is absorbed rather than discarded.
- RFC 7865 group / session keys are retained so transfer legs stitch
  across multiple SIPREC sessions.
- RTP recorders bind inside the configured firewall port range, and
  `Contact` reflects the actual transport and port.

### 2026-07-20 — Capture path rewritten as a pure-Python SIP UAS

- Dropped `pjsua2` / PJSIP entirely. The SRS is now an asyncio SIP UAS
  (`sip_server.py`) plus an RTP recorder (`rtp_recorder.py`, stdlib
  `audioop` G.711 decode).
- `siprec_parser.py` parses the real multipart INVITE
  (`application/sdp` + `application/rs-metadata+xml`).
- Session emission is BYE-driven via `_on_session_complete`, replacing
  the placeholder fixed-duration sleep.
- Docker image no longer builds pjproject from source.
- Added end-to-end loopback capture test
  (`tests/test_siprec_capture.py`).

### 2026-05-10 — Phase 5 (post-merge speckit re-audit)

Re-audit against the 2026-05-07 speckit refresh (which verified spec
alignment with vcon-lib v0.9.1) surfaced five issues caused by
vcon-library quirks. All five fixed.

- **Tags attachment compliance:** `Vcon.add_tag()` emits a
  `purpose: "tags"` attachment without the `party` / `dialog` indices
  that draft-02 §4.4 REQUIRES. Replaced the five `add_tag()` calls with
  a `_add_tags_attachment()` helper that emits `party: 0`, `dialog: 0`,
  `encoding: "json"`, and a JSON-stringified object body (lib emitted
  an array of `"key:value"` strings).
- **Dialog default-strip extended:** `_strip_default_empty_fields` now
  also removes lib-emitted empty `metadata: {}` and `meta: {}` keys
  from every Dialog. `metadata` isn't a spec Dialog field; `meta` is
  documented as Party-extension-only.
- **Dialog `session_id` populated:** every recording dialog now carries
  `session_id: {local: <recording-session-id>, remote: <call-id>}` per
  draft-02 / RFC 7989 §5. Omitted when `recording_session_id` is empty.
- **Transcription analysis carries `mediatype`:** speckit Analysis
  Object lists `mediatype` as recommended; `add_transcription_analysis`
  now sets it to `"application/json"`.

6 new tests added; 72 passing total.

---

## Phases 1–4 — branch `refactor/phase1-spec-compliance`

A four-phase refactor bringing the adapter into compliance with
`draft-ietf-vcon-vcon-core-02` (vcon syntax `0.4.0`) and adding the
production-hardening features common to other vCon adapters.

### Added

- **vCon extensions**
  - `sip-signaling` (draft-howe-vcon-sip-signaling): emits a
    `purpose: "sip-message-trace"` attachment with call_id,
    recording_session_id, URIs, and media-stream summary; stamps
    `sip_call_id` on every recording dialog.
  - `lawful_basis` (draft-howe-vcon-lawful-basis): emits a
    `type: "lawful_basis"` attachment with configurable basis,
    purposes, expiration, and justification. Default: enabled with
    `legitimate_interests` for `[recording]`.
  - `wtf_transcription` (draft-howe-vcon-wtf-extension): pluggable
    `TranscriptionProvider` Protocol places transcripts in
    `analysis[]`.
- **JWS signing** (`Signer` class) — RS256 signing with eager PEM key
  loading. Disabled by default.
- **External-media mode** — Dialog `url` + `content_hash` of form
  `sha512-<base64url-unpadded>` instead of inline base64url body.
- **Webhook hardening**
  - HMAC-SHA256 body signing per endpoint, sent as
    `X-Hub-Signature-256: sha256=<hex>`.
  - `Idempotency-Key: <vCon-UUID>` on every request.
  - Dead-letter queue (`webhooks.dlq_path`) for vCons whose every
    endpoint fails after retries.
- **Health server** — `/healthz` + Prometheus `/metrics` on `:8080`
  (configurable; enabled by default).
- **Configuration** — new top-level sections: `media`, `lawful_basis`,
  `signing`, `health`. New webhook fields: `dlq_path`,
  `endpoints[].hmac_secret`.
- **Tests** — 66 tests (covering converter, extensions, signing,
  webhook delivery + HMAC round-trip, external media, health server,
  and transcription provider interface).
- **Docs** — `.env.example`, JWS-verification and webhook-HMAC-verification
  snippets in README, this CHANGELOG.

### Changed (spec compliance)

- vCon syntax version is now `"0.4.0"` (was `"0.0.1"` / unset).
- Recording dialog `mimetype` → `mediatype`; `encoding` `"base64"` →
  `"base64url"` (with matching `urlsafe_b64encode`).
- Session metadata moved from a synthetic `type: "text"` Dialog to a
  proper `purpose: "session_metadata"` attachment.
- All vCon-payload timestamps are now timezone-aware UTC ISO-8601.
- Stream provenance moved from non-spec `dialog.metadata` to a
  `purpose: "stream_provenance"` attachment.
- Party constructor calls drop non-spec `role`/`uuid` kwargs; identity
  hints (`name`, `tel`, `mailto`) only.
- Per-stream party indexing: when SIPREC stream count matches participant
  count, recording dialogs map 1:1 to a single participant index and
  set `originator`.
- `vcon.is_valid()` is no longer a delivery gate (it rejects
  extension-defined attachments such as `lawful_basis` that legally
  use `type:`).

### Fixed

- `setup.py` console-script entry point pointed at a non-existent
  `siprec_srs.main:main`; now resolves to `siprec_srs.cli:run`.
- `main.py --daemon` argparse flag removed (was advertised but
  unimplemented).
- `vcon` library pin tightened from `>=0.0.1` to `>=0.9.1` so spec-
  correct names (`amended`, `critical`) and modern helpers are present.
- Eliminated default empty `redacted: {}` and `group: []` keys per
  speckit guidance.
- SIPREC parser had a copy-paste-duplicated header list.

### Deferred

- `lifecycle` extension — current `draft-howe-vcon-lifecycle` is
  SCITT-protocol-focused and does not yet define a concrete
  attachment shape.
- Redaction hooks — heavily policy-driven; needs a stable spec for
  the `redacted` block before implementation.
- Concrete ASR backends (Whisper, Deepgram) — the
  `TranscriptionProvider` interface is in place; specific vendor
  adapters belong in their own packages.
