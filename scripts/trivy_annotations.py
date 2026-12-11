"""Turn a Trivy JSON report into GitHub Actions error annotations.

    python scripts/trivy_annotations.py trivy.json

Exits 1 when the report has any vulnerability, so the job still fails. The annotations make
the findings readable on the checks page without opening the logs.
"""

from __future__ import annotations

import json
import sys

MAX_ANNOTATIONS = 10  # GitHub shows at most 10 error annotations per step


def main(path: str) -> int:
    with open(path, encoding="utf-8") as fh:
        report = json.load(fh)
    findings: list[str] = []
    for result in report.get("Results") or []:
        target = result.get("Target", "?")
        for vuln in result.get("Vulnerabilities") or []:
            findings.append(
                f"{vuln.get('Severity')} {vuln.get('VulnerabilityID')} in "
                f"{vuln.get('PkgName')} {vuln.get('InstalledVersion')} "
                f"(fixed: {vuln.get('FixedVersion')}) [{target}]"
            )
    for line in findings[:MAX_ANNOTATIONS]:
        print(f"::error title=trivy::{line}")
    if len(findings) > MAX_ANNOTATIONS:
        print(f"::error title=trivy::... and {len(findings) - MAX_ANNOTATIONS} more")
    print(f"{len(findings)} fixable CRITICAL/HIGH vulnerabilities")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
