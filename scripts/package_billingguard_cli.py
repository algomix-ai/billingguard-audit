"""Build the standalone BillingGuard CLI wheel and source archive offline."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import tarfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


NAME = "billingguard-audit"
VERSION = "0.1.2"
DIST_INFO = f"billingguard_audit-{VERSION}.dist-info"
MODULES = ("__init__.py", "models.py", "reconciler.py", "stripe_client.py", "cli.py")
TEMPLATES = (
    "supabase_entitlements.sql",
    "postgres_entitlements.sql",
    "nextjs_prisma_export.ts",
    "github_actions_nightly.yml",
    "github_ci.yml",
    "github_release_pypi.yml",
)
CLASSIFIERS = (
    "Programming Language :: Python :: 3.10",
    "Programming Language :: Python :: 3.11",
    "Programming Language :: Python :: 3.12",
    "Programming Language :: Python :: 3.13",
    "License :: OSI Approved :: MIT License",
    "Topic :: Office/Business :: Financial",
    "Topic :: System :: Monitoring",
)


def _read(path: Path) -> bytes:
    return path.read_bytes()


def _metadata(readme: bytes) -> bytes:
    metadata = [
        "Metadata-Version: 2.1",
        "Name: billingguard-audit",
        f"Version: {VERSION}",
        "Summary: Local read-only Stripe billing drift audits",
        "Author: Algomix Inc.",
        "Author-email: support@algomix.jp",
        "License: MIT",
        "Keywords: stripe, billing, saas, reconciliation, audit, entitlements, cli",
        "Requires-Python: >=3.10",
        "Description-Content-Type: text/markdown",
        "Project-URL: Homepage, https://billingguard.algomixai.com/",
        "Project-URL: Documentation, https://billingguard.algomixai.com/support",
        "Project-URL: Support, https://billingguard.algomixai.com/support",
        "Project-URL: Repository, https://github.com/algomix-ai/billingguard-audit",
        "Project-URL: Issues, https://github.com/algomix-ai/billingguard-audit/issues",
    ]
    metadata.extend(f"Classifier: {classifier}" for classifier in CLASSIFIERS)
    return (
        ("\n".join(metadata) + "\n\n").encode("utf-8")
        + readme
    )


def _kit_root(root: Path) -> Path:
    packaged = root / "packages" / NAME
    return packaged if packaged.is_dir() else root


def _package_files(root: Path) -> dict[str, bytes]:
    templates = root / "packages" / NAME / "templates"
    if not templates.is_dir():
        templates = root / "billingguard" / "templates"
    if not templates.is_dir():
        templates = root / "templates"
    files = {f"billingguard/{module}": _read(root / "billingguard" / module) for module in MODULES}
    files.update({
        f"billingguard/templates/{template}": _read(templates / template)
        for template in TEMPLATES
    })
    return files


def _wheel_files(root: Path) -> dict[str, bytes]:
    kit = _kit_root(root)
    files = _package_files(root)
    readme = _read(kit / "README.md")
    files.update({
        f"{DIST_INFO}/README.md": readme,
        f"{DIST_INFO}/licenses/LICENSE": _read(kit / "LICENSE"),
        f"{DIST_INFO}/licenses/SECURITY.md": _read(kit / "SECURITY.md"),
        f"{DIST_INFO}/CHANGELOG.md": _read(kit / "CHANGELOG.md"),
        f"{DIST_INFO}/METADATA": _metadata(readme),
        f"{DIST_INFO}/WHEEL": (
            b"Wheel-Version: 1.0\n"
            b"Generator: package_billingguard_cli.py\n"
            b"Root-Is-Purelib: true\n"
            b"Tag: py3-none-any\n"
        ),
        f"{DIST_INFO}/entry_points.txt": b"[console_scripts]\nbillingguard-audit = billingguard.cli:main\n",
    })
    return files


def _record_line(path: str, content: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode("ascii")
    return f"{path},sha256={digest},{len(content)}\n"


def _write_wheel(path: Path, files: dict[str, bytes]) -> None:
    records = [_record_line(name, content) for name, content in sorted(files.items())]
    records.append(f"{DIST_INFO}/RECORD,,\n")
    files = dict(files)
    files[f"{DIST_INFO}/RECORD"] = "".join(records).encode("utf-8")
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name, content in sorted(files.items()):
            info = ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, content)


def _sdist_files(root: Path) -> dict[str, bytes]:
    kit = _kit_root(root)
    prefix = f"{NAME}-{VERSION}"
    files = {
        f"{prefix}/pyproject.toml": _read(kit / "pyproject.toml"),
        f"{prefix}/README.md": _read(kit / "README.md"),
        f"{prefix}/LICENSE": _read(kit / "LICENSE"),
        f"{prefix}/CHANGELOG.md": _read(kit / "CHANGELOG.md"),
        f"{prefix}/SECURITY.md": _read(kit / "SECURITY.md"),
    }
    files.update({f"{prefix}/{name}": content for name, content in _package_files(root).items()})
    files[f"{prefix}/PKG-INFO"] = _metadata(files[f"{prefix}/README.md"])
    return files


def _write_sdist(path: Path, files: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, content in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o644
            info.mtime = 0
            archive.addfile(info, io.BytesIO(content))


def build(output_dir: Path, root: Path | None = None) -> tuple[Path, Path]:
    root = root or Path(__file__).resolve().parents[1]
    output_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = output_dir / f"billingguard_audit-{VERSION}-py3-none-any.whl"
    sdist_path = output_dir / f"billingguard_audit-{VERSION}.tar.gz"
    _write_wheel(wheel_path, _wheel_files(root))
    _write_sdist(sdist_path, _sdist_files(root))
    return wheel_path, sdist_path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build the standalone BillingGuard CLI kit")
    parser.add_argument("--output-dir", type=Path, default=Path("dist/billingguard-audit"))
    args = parser.parse_args(argv)
    wheel, sdist = build(args.output_dir)
    print(wheel)
    print(sdist)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
