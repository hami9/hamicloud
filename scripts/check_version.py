"""Fail if the release version differs between files.

The Python package version in apps/api/pyproject.toml is the reference.
Every other place that states the current release must match it.
API contract versions (for example the OpenAPI info version and the
/v1 path prefix) are not release versions and are not checked here.
"""

import json
import re
import sys
from pathlib import Path

import tomllib

VERSION = r"(\d+\.\d+\.\d+)"


def find_all(root: Path, rel: str, pattern: str) -> list[str]:
    text = (root / rel).read_text(encoding="utf-8")
    found = re.findall(pattern, text, flags=re.MULTILINE)
    if not found:
        raise SystemExit(f"No version found in {rel}")
    return found


def collect(root: Path) -> dict[str, list[str]]:
    with open(root / "apps/api/pyproject.toml", "rb") as f:
        package = tomllib.load(f)["project"]["version"]
    web = json.loads((root / "apps/web/package.json").read_text(encoding="utf-8"))
    lock = json.loads((root / "apps/web/package-lock.json").read_text(encoding="utf-8"))
    return {
        "apps/api/pyproject.toml": [package],
        "apps/api/app/core/config.py": find_all(
            root, "apps/api/app/core/config.py", rf'VERSION: str = "{VERSION}"'
        ),
        "deploy/helm/hamicloud/Chart.yaml": [
            *find_all(root, "deploy/helm/hamicloud/Chart.yaml", rf"^version: {VERSION}"),
            *find_all(
                root, "deploy/helm/hamicloud/Chart.yaml", rf'^appVersion: "{VERSION}"'
            ),
        ],
        "deploy/helm/hamicloud/values.yaml": find_all(
            root, "deploy/helm/hamicloud/values.yaml", rf'tag: "{VERSION}"'
        ),
        "apps/web/package.json": [web["version"]],
        "apps/web/package-lock.json": [lock["version"], lock["packages"][""]["version"]],
        "runtime/cmd/hamicloud-scheduler/main.go": find_all(
            root,
            "runtime/cmd/hamicloud-scheduler/main.go",
            rf'"version", "{VERSION}"',
        ),
        "runtime/cmd/hamicloud-executor/main.go": find_all(
            root,
            "runtime/cmd/hamicloud-executor/main.go",
            rf'"version", "{VERSION}"',
        ),
        # Health examples mirror the running app version. The unquoted
        # OpenAPI info version is the API contract version, not checked.
        "contracts/openapi/v1.yaml (health examples)": find_all(
            root, "contracts/openapi/v1.yaml", rf'(?:version|example): "{VERSION}"'
        ),
    }


def main() -> int:
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
    versions = collect(root)
    reference = versions["apps/api/pyproject.toml"][0]
    bad = {
        path: found
        for path, found in versions.items()
        if any(v != reference for v in found)
    }
    if bad:
        print(f"Release version mismatch. Reference (pyproject.toml): {reference}")
        for path, found in bad.items():
            print(f"  {path}: {', '.join(found)}")
        return 1
    print(f"Release version {reference} is in sync in {len(versions)} files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
