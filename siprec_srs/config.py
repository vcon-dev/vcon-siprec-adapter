"""
Configuration management for SIPREC SRS server.
"""

import ipaddress
import os
import yaml
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, field
from pathlib import Path
import logging

from .vcon_extensions import VALID_LAWFUL_BASES

logger = logging.getLogger(__name__)


@dataclass
class ServerConfig:
    """Server configuration settings."""
    listen_address: str = "0.0.0.0"
    sip_port_udp: int = 5060
    sip_port_tcp: int = 5060
    sip_port_tls: int = 5061
    tls_cert: Optional[str] = None
    tls_key: Optional[str] = None
    # Mutual TLS, off by default. When `tls_verify_client` is true the TLS
    # listener requires a client certificate that chains to `tls_client_ca`;
    # a client without one fails the handshake. `tls_client_names`, if set,
    # further requires the certificate's CN or a DNS SAN to be one of them,
    # which matters when the CA is a public one that signs for anybody.
    tls_verify_client: bool = False
    tls_client_ca: Optional[str] = None
    tls_client_names: List[str] = field(default_factory=list)
    # Which SIP listeners to open. An SRS that receives SDES keys should run
    # TLS only: the keys that decrypt the media travel in the SDP.
    transports: List[str] = field(default_factory=lambda: ["udp", "tcp", "tls"])
    user_agent: str = "SIPREC-SRS/1.0"
    # New INVITEs beyond this many live sessions get 503 + Retry-After, so
    # an SRC with SRV failover moves to its next target.
    max_sessions: int = 100
    session_timeout: int = 3600


@dataclass
class DigestAuthConfig:
    """SIP digest authentication of dialog-creating INVITEs (RFC 3261 22).

    Off by default. The password is a secret: leave `password` null in any
    file that is committed and supply it through `SIPREC_DIGEST_PASSWORD`.
    Requests inside a dialog that was authenticated are not challenged again.
    They must come from the INVITE's source address, or, when an allowlist
    is set, from any allowlisted source.

    `sources` (IPs or CIDRs), optional: when set, only INVITEs from those
    sources are challenged; every other allowlisted source is admitted
    without credentials. Empty (the default) challenges every source. It
    requires `access.allowed_sources`, or any unlisted address would skip
    digest entirely.
    """
    enabled: bool = False
    realm: str = "siprec-srs"
    username: Optional[str] = None
    password: Optional[str] = None
    # Seconds a nonce stays valid. An expired nonce with otherwise correct
    # credentials is re-challenged with stale=TRUE.
    nonce_ttl: int = 300
    # Offered in this order (RFC 8760): "SHA-256", "MD5".
    algorithms: List[str] = field(default_factory=lambda: ["MD5"])
    sources: List[str] = field(default_factory=list)


@dataclass
class AccessConfig:
    """Who may send SIP to the SRS. Every control here is off by default."""
    # IPs or CIDRs. Empty: requests are accepted from any source. Non-empty:
    # a request from anywhere else gets 403 Forbidden.
    allowed_sources: List[str] = field(default_factory=list)
    digest: DigestAuthConfig = field(default_factory=DigestAuthConfig)


@dataclass
class StorageConfig:
    """Storage configuration settings."""
    local_path: str = "./vcons"
    filename_pattern: str = "{timestamp}_{call_id}.vcon.json"
    create_directories: bool = True
    cleanup_temp_files: bool = True


@dataclass
class WebhookEndpoint:
    """Webhook endpoint configuration."""
    url: str
    headers: Dict[str, str] = field(default_factory=dict)
    retry_attempts: int = 3
    timeout: int = 30
    backoff_factor: float = 2.0
    # HMAC signing: when set, the request body is HMAC-SHA256-signed and
    # the digest is sent as `X-Hub-Signature-256: sha256=<hex>`.
    hmac_secret: Optional[str] = None


@dataclass
class WebhookConfig:
    """Webhook configuration settings."""
    enabled: bool = True
    endpoints: List[WebhookEndpoint] = field(default_factory=list)
    # Directory where vCons that exhaust all retries are written for
    # later replay. When None, failed deliveries are dropped (after logs).
    dlq_path: Optional[str] = None


@dataclass
class RTPConfig:
    """RTP configuration settings."""
    buffer_size: int = 65536
    supported_codecs: List[str] = field(default_factory=lambda: [
        "PCMU/8000", "PCMA/8000", "G722/8000", "opus/48000"
    ])
    audio_format: str = "wav"
    sample_rate: int = 8000
    channels: int = 1
    # RTP recorders bind within this inclusive UDP port range so the media
    # ports we advertise match the firewall/NAT the SRS sits behind. Must
    # cover at least max_sessions * streams-per-call ports.
    port_range_start: int = 10000
    port_range_end: int = 20000
    # SRTP policy for offered m-lines (SDES keying, RFC 4568):
    #   "allow"   answer RTP/AVP as RTP and RTP/SAVP as SRTP (default)
    #   "require" 488 any offer carrying a plain RTP/AVP audio line
    #   "off"     488 any RTP/SAVP line (pre-SRTP behaviour)
    srtp: str = "allow"


@dataclass
class FilesystemMediaConfig:
    """Durable filesystem destination for externally referenced audio."""
    path: str = "./recordings"


@dataclass
class S3MediaConfig:
    """S3 destination for externally referenced audio."""
    bucket: Optional[str] = None
    region: Optional[str] = None
    prefix: str = ""
    endpoint_url: Optional[str] = None
    retry_attempts: int = 3
    backoff_factor: float = 1.0


@dataclass
class MediaConfig:
    """How to embed audio in emitted vCons.

    `mode: "inline"` (default): audio bytes are base64url-encoded into the
    Dialog `body`. Vcons are self-contained but large.

    `mode: "external"`: audio is published by the configured publisher and
    the Dialog carries `url` + `content_hash` (sha512-base64url) per spec.
    """
    mode: str = "inline"  # "inline" | "external"
    publisher: str = "none"  # "none" | "filesystem" | "s3"
    base_url: Optional[str] = None
    key_pattern: str = "{recording_session_id}/{stream_id}.wav"
    filesystem: FilesystemMediaConfig = field(
        default_factory=FilesystemMediaConfig
    )
    s3: S3MediaConfig = field(default_factory=S3MediaConfig)


# Lawful-basis extension values, one list for config and emitter.
LAWFUL_BASES = VALID_LAWFUL_BASES


@dataclass
class LawfulBasisConfig:
    """Default lawful_basis attachment for emitted vCons.

    See draft-howe-vcon-lawful-basis. Set `enabled: false` to omit the
    attachment outright.

    CON-1091: `lawful_basis` has no default. The code must never guess a
    deployment's lawful basis for recording; an operator who wants the
    attachment emitted has to say what it is, in `config.yaml`'s
    `lawful_basis.lawful_basis` key or the `SIPREC_LAWFUL_BASIS` env var.
    Leaving it unset (with `enabled: true`) logs one warning per process
    and omits the attachment rather than emitting a default basis.
    """
    enabled: bool = True
    lawful_basis: Optional[str] = None
    purposes: List[str] = field(default_factory=lambda: ["recording"])
    expiration: Optional[str] = None  # ISO 8601 or None for indefinite
    justification: Optional[str] = (
        "SIPREC recording captured by network infrastructure; "
        "Data Controller manages data-subject consent separately."
    )


@dataclass
class MetadataConfig:
    """Identifiers lifted out of a SIPREC source's metadata and headers.

    `identifiers` maps a name of our choosing to where its value comes from:

      * `ext:<name>` - the first element called <name> anywhere in the
        vendor extension block of the rs-metadata; `ext:a.b` walks a path.
      * `header:<Name>` - a header of the dialog-creating INVITE.

    The values land in a `siprec_identifiers` attachment on the vCon, and
    any of them can key the tenant map or the segment join.
    """
    identifiers: Dict[str, str] = field(default_factory=dict)
    # Identifier holding the calling party's number (the AOR user part). The
    # participant whose AOR matches it becomes the Session originator.
    calling_party: Optional[str] = None
    # Normalise sip:/tel: user parts that are NANP numbers to E.164.
    tel_e164: bool = False
    # Free-form label for the source, written into siprec_identifiers.
    source_name: Optional[str] = None


@dataclass
class TenantEntry:
    """One tenant in the tenant map.

    `lawful_basis` is this tenant's basis for recording. It is never
    inherited from the global `lawful_basis` section: a tenant without one
    is quarantined. `webhook_endpoints`, if set, replace the global ones for
    this tenant's vCons; storage goes under `<storage.local_path>/<tenant_id>`.

    `sources` (IPs or CIDRs), optional, ties the entry to the SRCs that may
    use it. A call that carries no tenant key gets this entry only if it
    comes from one of these sources: that is how an SRC whose metadata has
    no tenant key at all is given a tenant. A call that carries the entry's
    key from any other source is quarantined. Empty (the default): the entry
    is matched by key alone, from any source, as before.
    """
    tenant_id: str
    lawful_basis: Optional[LawfulBasisConfig] = None
    webhook_endpoints: Optional[List[WebhookEndpoint]] = None
    active: bool = True
    sources: List[str] = field(default_factory=list)


@dataclass
class TenancyConfig:
    """Resolve the tenant of each call from one identifier (off by default).

    When enabled, a call whose `key` identifier is missing or not in `map`
    (or maps to an inactive tenant) is recorded to quarantine and never
    delivered under a default tenant.
    """
    enabled: bool = False
    key: Optional[str] = None
    map: Dict[str, TenantEntry] = field(default_factory=dict)


@dataclass
class SegmentsConfig:
    """Join the SIPREC sessions of one logical call into one vCon (off).

    Some SRCs start a new SIPREC session for each transfer segment (new
    INVITE, new Call-ID, new metadata session) and keep only one value the
    same across them, typically a header. `key` names that value as an
    identifier from `metadata.identifiers`.

    * `window`: seconds to wait after a segment ends, with no segment of the
      same call still live, before emitting the joined vCon.
    * `end_previous`: a new segment ends a live one with the same key, for
      SRCs that start the next segment without a BYE on the last.
    * `idle_timeout`: seconds with no RTP on any stream that end a segment
      without a BYE (null: never). Not applied while every stream is held
      (`inactive`).
    """
    enabled: bool = False
    key: Optional[str] = None
    window: float = 30.0
    end_previous: bool = True
    idle_timeout: Optional[float] = None


@dataclass
class QuarantineConfig:
    """Where vCons that must not be delivered are kept.

    A vCon goes here, never to storage or webhooks, when its tenant is
    unknown or inactive, or when no lawful basis applies to it. Audio is
    always inline in a quarantined vCon and never published externally.
    """
    path: str = "./quarantine"


@dataclass
class SigningConfig:
    """JWS signing for emitted vCons.

    When `enabled: true`, every vCon is signed in place after all extension
    attachments are added and before storage / webhook delivery, using the
    RSA private key at `private_key_path`. RS256 JWS is the only algorithm
    the upstream `vcon` lib supports today.
    """
    enabled: bool = False
    private_key_path: Optional[str] = None
    # Optional symmetric password protecting the PEM file (utf-8 string).
    private_key_password: Optional[str] = None


@dataclass
class HealthConfig:
    """Configuration for the /healthz + /metrics HTTP endpoint."""
    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 8080


@dataclass
class LoggingConfig:
    """Logging configuration settings."""
    level: str = "INFO"
    file: Optional[str] = None
    max_size: str = "10MB"
    backup_count: int = 5
    format: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


@dataclass
class Config:
    """Main configuration container."""
    server: ServerConfig = field(default_factory=ServerConfig)
    access: AccessConfig = field(default_factory=AccessConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    webhooks: WebhookConfig = field(default_factory=WebhookConfig)
    rtp: RTPConfig = field(default_factory=RTPConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    lawful_basis: LawfulBasisConfig = field(default_factory=LawfulBasisConfig)
    signing: SigningConfig = field(default_factory=SigningConfig)
    metadata: MetadataConfig = field(default_factory=MetadataConfig)
    tenants: TenancyConfig = field(default_factory=TenancyConfig)
    segments: SegmentsConfig = field(default_factory=SegmentsConfig)
    quarantine: QuarantineConfig = field(default_factory=QuarantineConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)


class ConfigManager:
    """Configuration manager for loading and validating settings."""
    
    def __init__(self):
        self.config: Optional[Config] = None
    
    def load_from_file(self, config_path: str) -> Config:
        """Load configuration from YAML file."""
        try:
            with open(config_path, 'r') as f:
                config_data = yaml.safe_load(f)
            return self._parse_config(config_data)
        except FileNotFoundError:
            logger.error(f"Configuration file not found: {config_path}")
            raise
        except yaml.YAMLError as e:
            logger.error(f"Invalid YAML in configuration file: {e}")
            raise
        except Exception as e:
            logger.error(f"Error loading configuration: {e}")
            raise
    
    def load_from_env(self) -> Config:
        """Load configuration from environment variables."""
        config_data = self._extract_env_config()
        return self._parse_config(config_data)
    
    def _extract_env_config(self) -> Dict[str, Any]:
        """Extract configuration from environment variables."""
        config = {}
        
        # Server configuration
        server_config = {}
        if addr := os.getenv('SIPREC_LISTEN_ADDRESS'):
            server_config['listen_address'] = addr
        if port := os.getenv('SIPREC_UDP_PORT'):
            server_config['sip_port_udp'] = int(port)
        if port := os.getenv('SIPREC_TCP_PORT'):
            server_config['sip_port_tcp'] = int(port)
        if port := os.getenv('SIPREC_TLS_PORT'):
            server_config['sip_port_tls'] = int(port)
        if cert := os.getenv('SIPREC_TLS_CERT'):
            server_config['tls_cert'] = cert
        if key := os.getenv('SIPREC_TLS_KEY'):
            server_config['tls_key'] = key
        
        if server_config:
            config['server'] = server_config
        
        # Storage configuration
        storage_config = {}
        if path := os.getenv('SIPREC_STORAGE_PATH'):
            storage_config['local_path'] = path
        if pattern := os.getenv('SIPREC_FILENAME_PATTERN'):
            storage_config['filename_pattern'] = pattern
        
        if storage_config:
            config['storage'] = storage_config
        
        # Webhook configuration
        webhook_config = {}
        if enabled := os.getenv('SIPREC_WEBHOOK_ENABLED'):
            webhook_config['enabled'] = enabled.lower() == 'true'
        
        if url := os.getenv('SIPREC_WEBHOOK_URL'):
            endpoint = {'url': url}
            if token := os.getenv('SIPREC_WEBHOOK_TOKEN'):
                endpoint['headers'] = {'Authorization': f'Bearer {token}'}
            if retries := os.getenv('SIPREC_WEBHOOK_RETRY_ATTEMPTS'):
                endpoint['retry_attempts'] = int(retries)
            if timeout := os.getenv('SIPREC_WEBHOOK_TIMEOUT'):
                endpoint['timeout'] = int(timeout)
            
            webhook_config['endpoints'] = [endpoint]
        
        if webhook_config:
            config['webhooks'] = webhook_config

        # Lawful basis configuration (CON-1091: no code default, must be
        # set explicitly via config.yaml or this env var).
        lawful_basis_config = {}
        if enabled := os.getenv('SIPREC_LAWFUL_BASIS_ENABLED'):
            lawful_basis_config['enabled'] = enabled.lower() == 'true'
        if basis := os.getenv('SIPREC_LAWFUL_BASIS'):
            lawful_basis_config['lawful_basis'] = basis

        if lawful_basis_config:
            config['lawful_basis'] = lawful_basis_config

        # Logging configuration
        logging_config = {}
        if level := os.getenv('SIPREC_LOG_LEVEL'):
            logging_config['level'] = level
        if log_file := os.getenv('SIPREC_LOG_FILE'):
            logging_config['file'] = log_file
        
        if logging_config:
            config['logging'] = logging_config
        
        return config
    
    def _parse_config(self, config_data: Dict[str, Any]) -> Config:
        """Parse configuration data into Config objects."""
        config = Config()
        
        # Parse server configuration
        if 'server' in config_data:
            server_data = config_data['server']
            config.server = ServerConfig(
                listen_address=server_data.get('listen_address', config.server.listen_address),
                sip_port_udp=server_data.get('sip_port_udp', config.server.sip_port_udp),
                sip_port_tcp=server_data.get('sip_port_tcp', config.server.sip_port_tcp),
                sip_port_tls=server_data.get('sip_port_tls', config.server.sip_port_tls),
                tls_cert=server_data.get('tls_cert', config.server.tls_cert),
                tls_key=server_data.get('tls_key', config.server.tls_key),
                tls_verify_client=server_data.get(
                    'tls_verify_client', config.server.tls_verify_client),
                tls_client_ca=server_data.get('tls_client_ca', config.server.tls_client_ca),
                tls_client_names=list(server_data.get('tls_client_names') or []),
                transports=[t.lower() for t in server_data.get(
                    'transports', config.server.transports)],
                user_agent=server_data.get('user_agent', config.server.user_agent),
                max_sessions=server_data.get('max_sessions', config.server.max_sessions),
                session_timeout=server_data.get('session_timeout', config.server.session_timeout)
            )
        
        # Parse access control (allowlist, digest). The digest password may
        # come from the environment so it never has to sit in config.yaml.
        access_data = config_data.get('access') or {}
        digest_data = access_data.get('digest') or {}
        config.access = AccessConfig(
            allowed_sources=[str(x) for x in access_data.get('allowed_sources') or []],
            digest=DigestAuthConfig(
                enabled=digest_data.get('enabled', False),
                realm=digest_data.get('realm', DigestAuthConfig.realm),
                username=digest_data.get('username')
                or os.getenv('SIPREC_DIGEST_USERNAME'),
                password=digest_data.get('password')
                or os.getenv('SIPREC_DIGEST_PASSWORD'),
                nonce_ttl=digest_data.get('nonce_ttl', DigestAuthConfig.nonce_ttl),
                algorithms=[a.upper() for a in digest_data.get('algorithms') or ["MD5"]],
                sources=[str(x) for x in digest_data.get('sources') or []],
            ),
        )

        # Parse storage configuration
        if 'storage' in config_data:
            storage_data = config_data['storage']
            config.storage = StorageConfig(
                local_path=storage_data.get('local_path', config.storage.local_path),
                filename_pattern=storage_data.get('filename_pattern', config.storage.filename_pattern),
                create_directories=storage_data.get('create_directories', config.storage.create_directories),
                cleanup_temp_files=storage_data.get('cleanup_temp_files', config.storage.cleanup_temp_files)
            )
        
        # Parse webhook configuration
        if 'webhooks' in config_data:
            webhook_data = config_data['webhooks']
            endpoints = []
            for endpoint_data in webhook_data.get('endpoints') or []:
                endpoints.append(self._parse_endpoint(endpoint_data))

            config.webhooks = WebhookConfig(
                enabled=webhook_data.get('enabled', True),
                endpoints=endpoints,
                dlq_path=webhook_data.get('dlq_path'),
            )
        
        # Parse RTP configuration
        if 'rtp' in config_data:
            rtp_data = config_data['rtp']
            config.rtp = RTPConfig(
                buffer_size=rtp_data.get('buffer_size', config.rtp.buffer_size),
                supported_codecs=rtp_data.get('supported_codecs', config.rtp.supported_codecs),
                audio_format=rtp_data.get('audio_format', config.rtp.audio_format),
                sample_rate=rtp_data.get('sample_rate', config.rtp.sample_rate),
                channels=rtp_data.get('channels', config.rtp.channels),
                port_range_start=rtp_data.get('port_range_start', config.rtp.port_range_start),
                port_range_end=rtp_data.get('port_range_end', config.rtp.port_range_end),
                srtp=rtp_data.get('srtp', config.rtp.srtp),
            )
        
        # Parse media configuration
        if 'media' in config_data:
            md = config_data['media']
            filesystem_data = md.get('filesystem') or {}
            s3_data = md.get('s3') or {}
            config.media = MediaConfig(
                mode=md.get('mode', config.media.mode),
                publisher=md.get('publisher', config.media.publisher),
                base_url=md.get('base_url', config.media.base_url),
                key_pattern=md.get('key_pattern', config.media.key_pattern),
                filesystem=FilesystemMediaConfig(
                    path=filesystem_data.get(
                        'path', config.media.filesystem.path
                    ),
                ),
                s3=S3MediaConfig(
                    bucket=s3_data.get('bucket', config.media.s3.bucket),
                    region=s3_data.get('region', config.media.s3.region),
                    prefix=s3_data.get('prefix', config.media.s3.prefix),
                    endpoint_url=s3_data.get(
                        'endpoint_url', config.media.s3.endpoint_url
                    ),
                    retry_attempts=s3_data.get(
                        'retry_attempts', config.media.s3.retry_attempts
                    ),
                    backoff_factor=s3_data.get(
                        'backoff_factor', config.media.s3.backoff_factor
                    ),
                ),
            )

        # Parse lawful_basis configuration
        if 'lawful_basis' in config_data:
            config.lawful_basis = self._parse_lawful_basis(
                config_data['lawful_basis'], config.lawful_basis)

        # Source metadata identifiers, tenant map, quarantine.
        md = config_data.get('metadata') or {}
        config.metadata = MetadataConfig(
            identifiers={str(k): str(v) for k, v in (md.get('identifiers') or {}).items()},
            calling_party=md.get('calling_party'),
            tel_e164=bool(md.get('tel_e164', False)),
            source_name=md.get('source_name'),
        )
        td = config_data.get('tenants') or {}
        tenant_map: Dict[str, TenantEntry] = {}
        for key, entry in (td.get('map') or {}).items():
            entry = entry or {}
            lb = entry.get('lawful_basis')
            endpoints = entry.get('webhook_endpoints')
            tenant_map[str(key)] = TenantEntry(
                tenant_id=str(entry.get('tenant_id') or ''),
                lawful_basis=self._parse_lawful_basis(lb, LawfulBasisConfig())
                if lb else None,
                webhook_endpoints=[self._parse_endpoint(e) for e in endpoints]
                if endpoints is not None else None,
                active=bool(entry.get('active', True)),
                sources=[str(x) for x in entry.get('sources') or []],
            )
        config.tenants = TenancyConfig(
            enabled=bool(td.get('enabled', False)),
            key=td.get('key'),
            map=tenant_map,
        )
        sd = config_data.get('segments') or {}
        config.segments = SegmentsConfig(
            enabled=bool(sd.get('enabled', False)),
            key=sd.get('key'),
            window=float(sd.get('window', SegmentsConfig.window)),
            end_previous=bool(sd.get('end_previous', True)),
            idle_timeout=float(sd['idle_timeout'])
            if sd.get('idle_timeout') is not None else None,
        )
        qd = config_data.get('quarantine') or {}
        config.quarantine = QuarantineConfig(
            path=qd.get('path', QuarantineConfig.path))

        # Parse signing configuration
        if 'signing' in config_data:
            sd = config_data['signing']
            config.signing = SigningConfig(
                enabled=sd.get('enabled', config.signing.enabled),
                private_key_path=sd.get('private_key_path', config.signing.private_key_path),
                private_key_password=sd.get('private_key_password', config.signing.private_key_password),
            )

        # Parse health server configuration
        if 'health' in config_data:
            hd = config_data['health']
            config.health = HealthConfig(
                enabled=hd.get('enabled', config.health.enabled),
                host=hd.get('host', config.health.host),
                port=hd.get('port', config.health.port),
            )

        # Parse logging configuration
        if 'logging' in config_data:
            logging_data = config_data['logging']
            config.logging = LoggingConfig(
                level=logging_data.get('level', config.logging.level),
                file=logging_data.get('file', config.logging.file),
                max_size=logging_data.get('max_size', config.logging.max_size),
                backup_count=logging_data.get('backup_count', config.logging.backup_count),
                format=logging_data.get('format', config.logging.format)
            )
        
        return config
    
    @staticmethod
    def _parse_endpoint(endpoint_data: Dict[str, Any]) -> WebhookEndpoint:
        return WebhookEndpoint(
            url=endpoint_data['url'],
            headers=endpoint_data.get('headers', {}),
            retry_attempts=endpoint_data.get('retry_attempts', 3),
            timeout=endpoint_data.get('timeout', 30),
            backoff_factor=endpoint_data.get('backoff_factor', 2.0),
            hmac_secret=endpoint_data.get('hmac_secret'),
        )

    @staticmethod
    def _parse_lawful_basis(lb_data: Dict[str, Any],
                            base: LawfulBasisConfig) -> LawfulBasisConfig:
        return LawfulBasisConfig(
            enabled=lb_data.get('enabled', base.enabled),
            lawful_basis=lb_data.get('lawful_basis', base.lawful_basis),
            purposes=lb_data.get('purposes', base.purposes),
            expiration=lb_data.get('expiration', base.expiration),
            justification=lb_data.get('justification', base.justification),
        )

    def validate_config(self, config: Config) -> bool:
        """Validate configuration settings."""
        errors = []
        
        # Validate server configuration
        if config.server.sip_port_udp <= 0 or config.server.sip_port_udp > 65535:
            errors.append("Invalid UDP port number")
        if config.server.sip_port_tcp <= 0 or config.server.sip_port_tcp > 65535:
            errors.append("Invalid TCP port number")
        if config.server.sip_port_tls <= 0 or config.server.sip_port_tls > 65535:
            errors.append("Invalid TLS port number")
        
        # Validate TLS configuration
        if config.server.tls_cert and not Path(config.server.tls_cert).exists():
            errors.append(f"TLS certificate file not found: {config.server.tls_cert}")
        if config.server.tls_key and not Path(config.server.tls_key).exists():
            errors.append(f"TLS key file not found: {config.server.tls_key}")
        
        # Transports, mutual TLS, access control.
        for t in config.server.transports:
            if t not in ('udp', 'tcp', 'tls'):
                errors.append(f"Unknown transport in server.transports: {t}")
        if config.server.transports == ['tls'] \
                and not (config.server.tls_cert and config.server.tls_key):
            errors.append("server.transports is TLS only but tls_cert/tls_key are unset")
        if config.server.tls_verify_client:
            if not config.server.tls_client_ca:
                errors.append("server.tls_verify_client needs server.tls_client_ca")
            elif not Path(config.server.tls_client_ca).exists():
                errors.append(f"TLS client CA file not found: {config.server.tls_client_ca}")
        for src in config.access.allowed_sources:
            try:
                ipaddress.ip_network(src, strict=False)
            except ValueError:
                errors.append(f"Invalid access.allowed_sources entry: {src}")
        digest = config.access.digest
        if digest.enabled:
            if not digest.username or not digest.password:
                errors.append("access.digest.enabled needs username and password "
                              "(password via SIPREC_DIGEST_PASSWORD)")
            for alg in digest.algorithms:
                if alg not in ('MD5', 'SHA-256'):
                    errors.append(f"Unsupported access.digest algorithm: {alg}")
            if digest.nonce_ttl <= 0:
                errors.append("access.digest.nonce_ttl must be positive")
        for src in digest.sources:
            try:
                ipaddress.ip_network(src, strict=False)
            except ValueError:
                errors.append(f"Invalid access.digest.sources entry: {src}")
        if digest.sources and not config.access.allowed_sources:
            # Without an allowlist every address outside digest.sources would
            # be admitted with no credentials at all.
            errors.append("access.digest.sources needs access.allowed_sources")

        # Metadata identifiers, tenant map.
        for name, source in config.metadata.identifiers.items():
            if not (source.startswith('ext:') or source.startswith('header:')) \
                    or not source.split(':', 1)[1]:
                errors.append(f"metadata.identifiers.{name}: source must be "
                              f"'ext:<element>' or 'header:<Name>', got {source!r}")
        if config.metadata.calling_party and \
                config.metadata.calling_party not in config.metadata.identifiers:
            errors.append("metadata.calling_party names an identifier that is not "
                          "in metadata.identifiers")
        if config.tenants.enabled:
            if not config.tenants.key:
                errors.append("tenants.enabled needs tenants.key")
            elif config.tenants.key not in config.metadata.identifiers:
                errors.append(f"tenants.key {config.tenants.key!r} is not in "
                              "metadata.identifiers")
            for key, entry in config.tenants.map.items():
                if not entry.tenant_id:
                    errors.append(f"tenants.map.{key}: tenant_id is required")
                if entry.lawful_basis and entry.lawful_basis.lawful_basis and \
                        entry.lawful_basis.lawful_basis not in LAWFUL_BASES:
                    errors.append(f"tenants.map.{key}: unknown lawful_basis "
                                  f"{entry.lawful_basis.lawful_basis!r}")
                for src in entry.sources:
                    try:
                        ipaddress.ip_network(src, strict=False)
                    except ValueError:
                        errors.append(f"tenants.map.{key}: invalid sources entry: {src}")
        if config.segments.enabled:
            if not config.segments.key:
                errors.append("segments.enabled needs segments.key")
            elif config.segments.key not in config.metadata.identifiers:
                errors.append(f"segments.key {config.segments.key!r} is not in "
                              "metadata.identifiers")
            if config.segments.window < 0:
                errors.append("segments.window cannot be negative")
            if config.segments.idle_timeout is not None and config.segments.idle_timeout <= 0:
                errors.append("segments.idle_timeout must be positive or null")
        if config.lawful_basis.lawful_basis and \
                config.lawful_basis.lawful_basis not in LAWFUL_BASES:
            errors.append(f"Unknown lawful_basis.lawful_basis "
                          f"{config.lawful_basis.lawful_basis!r}")

        # Validate storage configuration
        if config.storage.create_directories:
            try:
                Path(config.storage.local_path).mkdir(parents=True, exist_ok=True)
            except Exception as e:
                errors.append(f"Cannot create storage directory: {e}")
        
        # Validate webhook configuration
        for endpoint in config.webhooks.endpoints:
            if not endpoint.url.startswith(('http://', 'https://')):
                errors.append(f"Invalid webhook URL: {endpoint.url}")

        # Validate external media publishing.
        if config.media.mode not in ('inline', 'external'):
            errors.append(f"Invalid media mode: {config.media.mode}")
        if config.media.publisher not in ('none', 'filesystem', 's3'):
            errors.append(f"Invalid media publisher: {config.media.publisher}")
        if config.media.mode == 'external':
            if config.media.publisher == 'none' and not config.media.base_url:
                errors.append(
                    "media.base_url is required when media.publisher is none"
                )
            if (
                config.media.publisher == 'filesystem'
                and not config.media.filesystem.path
            ):
                errors.append(
                    "media.filesystem.path is required for filesystem publishing"
                )
            elif config.media.publisher == 'filesystem':
                try:
                    media_path = Path(config.media.filesystem.path)
                    media_path.mkdir(parents=True, exist_ok=True)
                    if not os.access(media_path, os.W_OK):
                        errors.append(
                            "media.filesystem.path is not writable: "
                            f"{media_path}"
                        )
                except OSError as exc:
                    errors.append(
                        "Cannot create media.filesystem.path: "
                        f"{exc}"
                    )
            if config.media.publisher == 's3' and not config.media.s3.bucket:
                errors.append("media.s3.bucket is required for S3 publishing")
            if config.media.s3.retry_attempts < 1:
                errors.append("media.s3.retry_attempts must be at least 1")
            if config.media.s3.backoff_factor < 0:
                errors.append("media.s3.backoff_factor cannot be negative")

            try:
                config.media.key_pattern.format(
                    recording_session_id="recording",
                    session_id="session",
                    call_id="call",
                    stream_id="stream",
                    filename="stream.wav",
                )
            except (KeyError, ValueError) as exc:
                errors.append(f"Invalid media.key_pattern: {exc}")
        
        if errors:
            for error in errors:
                logger.error(f"Configuration validation error: {error}")
            return False
        
        return True
    
    def get_config(self) -> Config:
        """Get the current configuration."""
        if self.config is None:
            raise RuntimeError("Configuration not loaded")
        return self.config
    
    def set_config(self, config: Config) -> None:
        """Set the current configuration."""
        if not self.validate_config(config):
            raise ValueError("Invalid configuration")
        self.config = config
