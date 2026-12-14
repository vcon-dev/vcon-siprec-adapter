"""
Access control for the SIP listener: source allowlist, digest auth, TLS.

All three are off by default and driven by `server.*` and `access.*` in
config.yaml. Status codes follow RFC 3261:

* A request from a source outside `access.allowed_sources` gets 403
  Forbidden. Credentials cannot fix that, so it is not a challenge.
* A dialog-creating INVITE without acceptable digest credentials gets 401
  Unauthorized with a `WWW-Authenticate` challenge (RFC 3261 22.2). Wrong
  credentials are challenged again rather than refused, as RFC 2617 3.2.2
  describes; a UAC that sees a second 401 for the same realm without
  `stale=TRUE` knows its credentials were rejected and stops.
* A nonce that has expired but otherwise verifies is re-challenged with
  `stale=TRUE` so the UAC retries with the same credentials.

Nonces are stateless (timestamp plus HMAC under a per-process key), so any
INVITE can be checked without having issued its challenge from this exact
process state. Nonce counts are remembered for the nonce lifetime to refuse
replays.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import ssl
import time
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Source allowlist
# ---------------------------------------------------------------------------

class SourceAllowlist:
    """IP / CIDR allowlist. Empty means every source is allowed."""

    def __init__(self, entries: Iterable[str] = ()):
        self.networks = [ipaddress.ip_network(e, strict=False) for e in entries]

    @property
    def enabled(self) -> bool:
        return bool(self.networks)

    def allows(self, ip: Optional[str]) -> bool:
        if not self.networks:
            return True
        if not ip:
            return False
        try:
            addr = ipaddress.ip_address(ip.split("%", 1)[0])
        except ValueError:
            return False
        # An IPv4 peer on a dual-stack socket shows up as ::ffff:a.b.c.d.
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return any(addr in net for net in self.networks
                   if net.version == addr.version)


# ---------------------------------------------------------------------------
# Digest authentication (RFC 3261 22, RFC 2617, RFC 8760)
# ---------------------------------------------------------------------------

_ALGS = {
    "MD5": lambda b: hashlib.md5(b, usedforsecurity=False).hexdigest(),
    "SHA-256": lambda b: hashlib.sha256(b).hexdigest(),
}

_PARAM = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*("((?:[^"\\]|\\.)*)"|[^\s,]+)')


def parse_digest(header: str) -> Optional[Dict[str, str]]:
    """Parse a `Digest ...` Authorization value into a dict, or None."""
    if not header:
        return None
    scheme, _, rest = header.strip().partition(" ")
    if scheme.lower() != "digest":
        return None
    out: Dict[str, str] = {}
    for m in _PARAM.finditer(rest):
        key = m.group(1).lower()
        val = m.group(3) if m.group(3) is not None else m.group(2)
        out[key] = val.replace('\\"', '"')
    return out


class DigestResult:
    __slots__ = ("ok", "stale", "reason", "username")

    def __init__(self, ok: bool, stale: bool = False, reason: str = "",
                 username: str = ""):
        self.ok, self.stale, self.reason, self.username = ok, stale, reason, username


class DigestAuthenticator:
    """Issues challenges and verifies Authorization headers for one user."""

    def __init__(self, realm: str, username: str, password: str,
                 nonce_ttl: int = 300, algorithms: Sequence[str] = ("MD5",),
                 clock=time.time):
        self.realm = realm
        self.username = username
        self._password = password
        self.nonce_ttl = nonce_ttl
        self.algorithms = [a.upper() for a in algorithms]
        self._key = os.urandom(32)
        self._clock = clock
        # nonce -> highest nonce-count accepted, for replay refusal
        self._nc_seen: Dict[str, int] = {}

    # -- nonces --
    def _nonce(self) -> str:
        ts = format(int(self._clock()), "x")
        mac = hmac.new(self._key, ts.encode(), hashlib.sha256).hexdigest()[:32]
        return f"{ts}.{mac}"

    def _nonce_state(self, nonce: str) -> str:
        """'ok', 'stale' or 'bad'."""
        ts, _, mac = nonce.partition(".")
        good = hmac.new(self._key, ts.encode(), hashlib.sha256).hexdigest()[:32]
        if not mac or not hmac.compare_digest(mac, good):
            return "bad"
        try:
            age = self._clock() - int(ts, 16)
        except ValueError:
            return "bad"
        return "ok" if 0 <= age <= self.nonce_ttl else "stale"

    def challenges(self, stale: bool = False) -> List[str]:
        """WWW-Authenticate values, one per configured algorithm."""
        nonce = self._nonce()
        out = []
        for alg in self.algorithms:
            v = (f'Digest realm="{self.realm}", nonce="{nonce}", '
                 f'algorithm={alg}, qop="auth"')
            if stale:
                v += ", stale=TRUE"
            out.append(v)
        return out

    # -- verification --
    def _expected(self, alg: str, method: str, uri: str, p: Dict[str, str]) -> str:
        h = _ALGS[alg]
        ha1 = h(f"{self.username}:{self.realm}:{self._password}".encode())
        ha2 = h(f"{method}:{uri}".encode())
        if p.get("qop"):
            return h(f"{ha1}:{p['nonce']}:{p.get('nc', '')}:{p.get('cnonce', '')}:"
                     f"{p['qop']}:{ha2}".encode())
        return h(f"{ha1}:{p['nonce']}:{ha2}".encode())

    def verify(self, method: str, request_uri: str,
               authorization: str) -> DigestResult:
        p = parse_digest(authorization)
        if not p:
            return DigestResult(False, reason="no credentials")
        for field in ("username", "realm", "nonce", "uri", "response"):
            if field not in p:
                return DigestResult(False, reason=f"missing {field}")
        user = p["username"]
        alg = (p.get("algorithm") or "MD5").upper()
        if alg not in self.algorithms:
            return DigestResult(False, reason=f"algorithm {alg} not offered", username=user)
        if p["realm"] != self.realm:
            return DigestResult(False, reason="wrong realm", username=user)
        if p["uri"] != request_uri:
            return DigestResult(False, reason="uri does not match Request-URI",
                                username=user)
        qop = p.get("qop")
        if qop and qop != "auth":
            return DigestResult(False, reason=f"qop {qop} not offered", username=user)
        if qop and not (p.get("nc") and p.get("cnonce")):
            return DigestResult(False, reason="qop without nc/cnonce", username=user)
        state = self._nonce_state(p["nonce"])
        if state == "bad":
            return DigestResult(False, reason="nonce not issued here", username=user)
        if not hmac.compare_digest(user, self.username) or not hmac.compare_digest(
                p["response"].lower(), self._expected(alg, method, p["uri"], p)):
            return DigestResult(False, reason="bad credentials", username=user)
        if state == "stale":
            return DigestResult(False, stale=True, reason="stale nonce", username=user)
        if qop:
            try:
                nc = int(p["nc"], 16)
            except ValueError:
                return DigestResult(False, reason="bad nc", username=user)
            self._expire_nonces()
            if nc <= self._nc_seen.get(p["nonce"], 0):
                return DigestResult(False, reason="replayed nonce count", username=user)
            self._nc_seen[p["nonce"]] = nc
        return DigestResult(True, username=user)

    def _expire_nonces(self) -> None:
        now = self._clock()
        for nonce in [n for n in self._nc_seen
                      if now - int(n.partition(".")[0], 16) > self.nonce_ttl]:
            del self._nc_seen[nonce]


def digest_response(username: str, password: str, realm: str, nonce: str,
                    method: str, uri: str, algorithm: str = "MD5",
                    qop: Optional[str] = "auth", nc: str = "00000001",
                    cnonce: str = "0a4f113b") -> str:
    """Build an Authorization header value as a UAC would (for tests and
    the synthetic source)."""
    h = _ALGS[algorithm.upper()]
    ha1 = h(f"{username}:{realm}:{password}".encode())
    ha2 = h(f"{method}:{uri}".encode())
    if qop:
        resp = h(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode())
        return (f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
                f'uri="{uri}", response="{resp}", algorithm={algorithm}, '
                f'qop={qop}, nc={nc}, cnonce="{cnonce}"')
    resp = h(f"{ha1}:{nonce}:{ha2}".encode())
    return (f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
            f'uri="{uri}", response="{resp}", algorithm={algorithm}')


# ---------------------------------------------------------------------------
# TLS
# ---------------------------------------------------------------------------

def build_server_ssl_context(cert: str, key: str, verify_client: bool = False,
                             client_ca: Optional[str] = None) -> ssl.SSLContext:
    """TLS 1.2+ server context; with `verify_client`, mutual TLS."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    if verify_client:
        if not client_ca:
            raise ValueError("mutual TLS needs a client CA (server.tls_client_ca)")
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cafile=client_ca)
    return ctx


def peer_cert_names(peercert: Optional[dict]) -> List[str]:
    """CN and DNS SAN values from `SSLObject.getpeercert()`."""
    if not peercert:
        return []
    names = [v for k, v in peercert.get("subjectAltName", ()) if k == "DNS"]
    for rdn in peercert.get("subject", ()):
        for k, v in rdn:
            if k == "commonName":
                names.append(v)
    return names


def client_name_allowed(peercert: Optional[dict], allowed: Sequence[str]) -> bool:
    """True when no names are configured, or the cert carries one of them."""
    if not allowed:
        return True
    wanted = {a.lower() for a in allowed}
    return any(n.lower() in wanted for n in peer_cert_names(peercert))
