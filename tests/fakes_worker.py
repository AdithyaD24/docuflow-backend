"""Fakes for worker-side code: a sync Session subset, object storage, scanner, event bus."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.scanning.clamav import ScanResult


class FakeSyncSession:
    """Just what the ingest pipeline uses: get / add / add_all / flush."""

    def __init__(self, store: dict[tuple[type, Any], Any]) -> None:
        self.store = store

    def get(self, model: type, ident: Any, **_: Any) -> Any:
        return self.store.get((model, ident))

    def add(self, obj: Any) -> None:
        self.store[(type(obj), obj.id)] = obj

    def add_all(self, objs: Iterable[Any]) -> None:
        for o in objs:
            self.add(o)

    def flush(self) -> None:
        return None


@dataclass
class FakeDatabase:
    store: dict[tuple[type, Any], Any] = field(default_factory=dict)

    @contextmanager
    def session(self) -> Iterator[FakeSyncSession]:
        yield FakeSyncSession(self.store)

    def put(self, obj: Any) -> Any:
        self.store[(type(obj), obj.id)] = obj
        return obj

    def all(self, model: type) -> list[Any]:
        return [v for (m, _), v in self.store.items() if m is model]


class FakeWorkerStorage:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.objects: dict[str, bytes] = {}

    def object_size(self, key: str) -> int | None:
        return len(self.objects[key]) if key in self.objects else None

    def download_file(self, key: str, dest: str) -> None:
        Path(dest).write_bytes(self.objects[key])

    def upload_file(self, src: str, key: str) -> None:
        self.objects[key] = Path(src).read_bytes()

    def put_png(self, key: str, data: bytes) -> None:
        self.objects[key] = data

    def delete_prefix(self, prefix: str) -> int:
        gone = [k for k in self.objects if k.startswith(prefix)]
        for k in gone:
            del self.objects[k]
        return len(gone)

    def delete_object(self, key: str) -> None:
        self.objects.pop(key, None)

    def put_file(self, key: str, path: Path) -> None:
        self.objects[key] = path.read_bytes()


class FakeScanner:
    """Flags the EICAR test string, like clamd."""

    def __init__(self) -> None:
        self.scanned = 0

    def scan_file(self, path: Path) -> ScanResult:
        self.scanned += 1
        if b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE" in path.read_bytes():
            return ScanResult(clean=False, signature="Eicar-Test-Signature")
        return ScanResult(clean=True)


@dataclass
class FakeBus:
    events: list[tuple[list[str], str, dict[str, Any]]] = field(default_factory=list)

    def __call__(self, channels: list[str], event_type: str, payload: dict[str, Any]) -> None:
        self.events.append((channels, event_type, payload))

    def types(self) -> list[str]:
        return [t for _, t, _ in self.events]
