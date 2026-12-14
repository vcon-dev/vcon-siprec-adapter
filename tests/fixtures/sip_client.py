"""
Minimal SIP client transports for tests: UDP datagrams, TCP and TLS streams.

Each client sends raw request bytes and reads back whole responses, framed by
Content-Length on streams. `final()` skips provisional (1xx) responses.
"""

import asyncio
import re
import socket
import ssl
from typing import Optional


class SIPResponse:
    def __init__(self, raw: bytes):
        self.raw = raw
        self.text = raw.decode("utf-8", "replace")
        head, _, self.body = self.text.partition("\r\n\r\n")
        lines = head.split("\r\n")
        self.status_line = lines[0]
        parts = self.status_line.split(" ", 2)
        self.code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        self.headers = []
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                self.headers.append((k.strip(), v.strip()))

    def get(self, name: str) -> str:
        return next((v for k, v in self.headers if k.lower() == name.lower()), "")

    def get_all(self, name: str):
        return [v for k, v in self.headers if k.lower() == name.lower()]

    def to_tag(self) -> Optional[str]:
        m = re.search(r";tag=([^;\s]+)", self.get("To"))
        return m.group(1) if m else None

    def __repr__(self):
        return f"<SIPResponse {self.status_line!r}>"


class UDPClient:
    transport = "UDP"

    def __init__(self, server_port: int, host: str = "127.0.0.1"):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((host, 0))
        self.sock.connect((host, server_port))
        self.sock.setblocking(False)
        self.host = host
        self.port = self.sock.getsockname()[1]

    async def send(self, data: bytes):
        await asyncio.get_running_loop().sock_sendall(self.sock, data)

    async def recv(self, timeout: float = 2.0) -> SIPResponse:
        data = await asyncio.wait_for(
            asyncio.get_running_loop().sock_recv(self.sock, 65535), timeout)
        return SIPResponse(data)

    async def final(self, timeout: float = 2.0) -> SIPResponse:
        for _ in range(5):
            r = await self.recv(timeout)
            if r.code >= 200:
                return r
        raise AssertionError("no final response")

    async def close(self):
        self.sock.close()


class StreamClient:
    """TCP, or TLS when an SSLContext is given."""

    def __init__(self, reader, writer, transport: str):
        self.reader, self.writer, self.transport = reader, writer, transport
        sock = writer.get_extra_info("sockname")
        self.host, self.port = sock[0], sock[1]

    @classmethod
    async def connect(cls, port: int, host: str = "127.0.0.1",
                      ssl_ctx: Optional[ssl.SSLContext] = None,
                      server_hostname: Optional[str] = None) -> "StreamClient":
        reader, writer = await asyncio.wait_for(asyncio.open_connection(
            host, port, ssl=ssl_ctx,
            server_hostname=server_hostname if ssl_ctx else None), 3)
        return cls(reader, writer, "TLS" if ssl_ctx else "TCP")

    async def send(self, data: bytes):
        self.writer.write(data)
        await self.writer.drain()

    async def recv(self, timeout: float = 2.0) -> SIPResponse:
        head = await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), timeout)
        m = re.search(rb"(?im)^(?:content-length|l)\s*:\s*(\d+)", head)
        n = int(m.group(1)) if m else 0
        body = await asyncio.wait_for(self.reader.readexactly(n), timeout) if n else b""
        return SIPResponse(head + body)

    async def final(self, timeout: float = 2.0) -> SIPResponse:
        for _ in range(5):
            r = await self.recv(timeout)
            if r.code >= 200:
                return r
        raise AssertionError("no final response")

    async def close(self):
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except (ConnectionError, ssl.SSLError):
            pass
