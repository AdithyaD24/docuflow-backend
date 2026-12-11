from __future__ import annotations

import socket
import struct
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.scanning.clamav import ClamdScanner, parse_reply
from app.worker.errors import PermanentError, TransientError

# The standard antivirus test string (harmless by design). Split so scanners on developer
# machines don't flag this source file itself.
EICAR = rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$" + rb"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


class FakeClamd:
    """Speaks just enough INSTREAM to flag EICAR, like real clamd does."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        self.received = b""
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                cmd = conn.recv(10)
                if cmd.startswith(b"zPING"):
                    conn.sendall(b"PONG\0")
                    continue
                data = b""
                while True:
                    (size,) = struct.unpack("!L", self._exact(conn, 4))
                    if size == 0:
                        break
                    data += self._exact(conn, size)
                self.received = data
                reply = (
                    b"stream: Eicar-Test-Signature FOUND\0" if EICAR in data else b"stream: OK\0"
                )
                conn.sendall(reply)

    @staticmethod
    def _exact(conn: socket.socket, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            buf += conn.recv(n - len(buf))
        return buf


@pytest.fixture
def clamd() -> Iterator[FakeClamd]:
    server = FakeClamd()
    yield server
    server.sock.close()


def test_clean_file(clamd: FakeClamd, tmp_path: Path) -> None:
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF-1.7 hello" * 100_000)  # > 1 chunk
    result = ClamdScanner("127.0.0.1", clamd.port).scan_file(f)
    assert result.clean
    assert clamd.received == f.read_bytes()


def test_eicar_is_detected(clamd: FakeClamd, tmp_path: Path) -> None:
    f = tmp_path / "eicar.pdf"
    f.write_bytes(EICAR)
    result = ClamdScanner("127.0.0.1", clamd.port).scan_file(f)
    assert not result.clean
    assert result.signature == "Eicar-Test-Signature"


def test_ping(clamd: FakeClamd) -> None:
    assert ClamdScanner("127.0.0.1", clamd.port).ping()


def test_unreachable_is_transient(tmp_path: Path) -> None:
    f = tmp_path / "a.pdf"
    f.write_bytes(b"x")
    with pytest.raises(TransientError):
        ClamdScanner("127.0.0.1", 1, timeout=1).scan_file(f)


@pytest.mark.parametrize(
    ("reply", "exc"),
    [
        ("INSTREAM size limit exceeded. ERROR", PermanentError),
        ("stream: weird ERROR", TransientError),
    ],
)
def test_error_replies(reply: str, exc: type[Exception]) -> None:
    with pytest.raises(exc):
        parse_reply(reply)
