"""Layering rules from spec §17, enforced mechanically."""

from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).parents[2] / "app"


def _imports(path: Path) -> set[str]:
    mods: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


def _violations(package: str, banned: tuple[str, ...]) -> list[str]:
    return [
        f"{p.relative_to(APP)} imports {m}"
        for p in (APP / package).rglob("*.py")
        for m in _imports(p)
        if m.split(".")[0] in banned or m in banned
    ]


def test_services_and_repositories_do_not_import_fastapi() -> None:
    assert _violations("services", ("fastapi", "starlette")) == []
    assert _violations("repositories", ("fastapi", "starlette")) == []


def test_request_path_never_imports_heavy_pdf_or_llm_libs() -> None:
    heavy = ("fitz", "pymupdf", "pikepdf", "ocrmypdf", "anthropic", "openai")
    for pkg in ("api", "services", "repositories", "core"):
        assert _violations(pkg, heavy) == [], pkg


def test_api_process_never_imports_pdf_libraries() -> None:
    """Importing the API app must not load PyMuPDF/pikepdf (they belong to workers)."""
    import subprocess  # noqa: PLC0415
    import sys  # noqa: PLC0415

    code = (
        "import sys, app.main; "
        "bad = [m for m in ('pymupdf', 'fitz', 'pikepdf') if m in sys.modules]; "
        "print(','.join(bad))"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == ""


def test_dispatcher_task_name_matches_worker() -> None:
    from app.services.gateways import INGEST_TASK  # noqa: PLC0415
    from app.worker.tasks.ingest import ingest_document  # noqa: PLC0415

    assert ingest_document.name == INGEST_TASK
