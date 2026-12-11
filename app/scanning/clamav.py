"""Minimal clamd client speaking the INSTREAM protocol over TCP (no third-party dependency).

Protocol: send `zINSTREAM\\0`, then chunks of `<uint32 big-endian length><bytes>`, then a
zero-length chunk. clamd replies `stream: OK\\0`, `stream: <Signature> FOUND\\0` or `… ERROR\\0`.
"""

from __future__ import annotations

import socket
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.worker.errors import PermanentError, TransientError

CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True, slots=True)
class ScanResult:
    clean: bool
    signature: str | None = None


class Scanner(Protocol):
    def scan_file(self, path: Path) -> ScanResult: ...


class ClamdScanner:
    def __init__(self, host: str, port: int, *, timeout: float = 120.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def ping(self) -> bool:
        try:
            return self._command(b"zPING\0") == "PONG"
        except TransientError:
            return False

    def scan_file(self, path: Path) -> ScanResult:
        try:
            with (
                socket.create_connection((self.host, self.port), timeout=self.timeout) as sock,
                path.open("rb") as fh,
            ):
                sock.sendall(b"zINSTREAM\0")
                while chunk := fh.read(CHUNK_SIZE):
                    sock.sendall(struct.pack("!L", len(chunk)) + chunk)
                sock.sendall(struct.pack("!L", 0))
                reply = _read_reply(sock)
        except OSError as exc:
            raise TransientError(f"clamd unreachable: {type(exc).__name__}") from exc
        return parse_reply(reply)

    def _command(self, cmd: bytes) -> str:
        try:
            with socket.create_connection((self.host, self.port), timeout=10) as sock:
                sock.sendall(cmd)
                return _read_reply(sock)
        except OSError as exc:
            raise TransientError(f"clamd unreachable: {type(exc).__name__}") from exc


def _read_reply(sock: socket.socket) -> str:
    data = b""
    while not data.endswith(b"\0"):
        part = sock.recv(4096)
        if not part:
            break
        data += part
    return data.rstrip(b"\0").decode("utf-8", "replace").strip()


def parse_reply(reply: str) -> ScanResult:
    body = reply.split(":", 1)[1].strip() if ":" in reply else reply
    if body == "OK":
        return ScanResult(clean=True)
    if body.endswith(" FOUND"):
        return ScanResult(clean=False, signature=body.removesuffix(" FOUND").strip())
    if "size limit exceeded" in body.lower():
        # clamd's StreamMaxLength is below our upload limit: a config error, not a virus.
        raise PermanentError("clamd StreamMaxLength is smaller than the file")
    raise TransientError(f"clamd error: {body[:200]}")
