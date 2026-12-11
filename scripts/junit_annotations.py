"""Turn pytest JUnit XML failures into GitHub Actions error annotations.

    python scripts/junit_annotations.py junit.xml

Annotations show on the PR/checks page, so failures are readable without opening logs.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET  # noqa: S405 — parsing our own pytest output

MAX_ANNOTATIONS = 10  # GitHub shows at most 10 error annotations per step
MAX_CHARS = 3500


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "").replace("\n", "%0A")


def main(path: str) -> int:
    root = ET.parse(path).getroot()  # noqa: S314
    failures = []
    for case in root.iter("testcase"):
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is not None:
                name = f"{case.get('classname', '')}::{case.get('name', '')}"
                detail = (node.text or node.get("message") or "")[-MAX_CHARS:]
                failures.append((name, detail))
    for name, detail in failures[:MAX_ANNOTATIONS]:
        print(f"::error title={_escape(name)}::{_escape(detail)}")
    if len(failures) > MAX_ANNOTATIONS:
        rest = ", ".join(n for n, _ in failures[MAX_ANNOTATIONS:])
        print(f"::error title=More failures::{_escape(rest[:MAX_CHARS])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
