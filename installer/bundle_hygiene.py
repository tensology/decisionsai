#!/usr/bin/env python3
"""macOS `.app` bundle pruning, build-path leak checks, and inside-out code signing.

Adapted from Freefall's `scripts/dmg_brain.py` (MIT) to shrink DecisionsAI `.app` /
`.dmg` artifacts, catch leaked operator `$HOME` / build-root paths fail-closed,
and replace deprecated `codesign --deep` with deterministic leaf-first signing.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

PRUNE_DIR_NAMES = frozenset(
    {
        "test",
        "tests",
        "idlelib",
        "tkinter",
        "turtledemo",
        "ensurepip",
        "lib2to3",
        "pydoc_data",
        "__pycache__",
    }
)
PRUNE_SITE_PACKAGES = frozenset(
    {
        "pip",
        "setuptools",
        "_distutils_hack",
        "pytest",
        "_pytest",
        "hypothesis",
    }
)
PRUNE_LIB_PATTERNS = re.compile(r"^(lib)?(tcl|tk|itcl|Tix|tdbc)\d.*|^pkgconfig$")
MACHO_MAGICS = frozenset(
    {
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xca\xfe\xba\xbf",
        b"\xbf\xba\xfe\xca",
    }
)


def _dir_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            fp = Path(root) / name
            if not fp.is_symlink():
                try:
                    total += fp.stat().st_size
                except OSError:
                    pass
    return total


def prune_app_bundle(app_path: Path) -> int:
    """Remove unused stdlib, installer, Tcl/Tk, and test directories inside `app_path`.

    Returns total bytes reclaimed.
    """
    if not app_path.is_dir():
        raise ValueError(f"App bundle not found: {app_path}")

    before = _dir_bytes(app_path)
    contents = app_path / "Contents"
    if not contents.is_dir():
        return 0

    to_delete: list[Path] = []
    for root, dirs, files in os.walk(contents, followlinks=False):
        root_path = Path(root)
        # Never prune bundled application source under Contents/Resources/distr or assets
        rel_parts = root_path.relative_to(contents).parts
        if len(rel_parts) >= 2 and rel_parts[0] == "Resources" and rel_parts[1] in ("assets", "distr"):
            # Only prune __pycache__ inside distr/assets
            for d in list(dirs):
                if d == "__pycache__":
                    to_delete.append(root_path / d)
                    dirs.remove(d)
            continue

        for d in list(dirs):
            candidate = root_path / d
            if candidate.is_symlink():
                continue
            if (
                d in PRUNE_DIR_NAMES
                or d in PRUNE_SITE_PACKAGES
                or PRUNE_LIB_PATTERNS.match(d)
                or any(d.startswith(f"{pkg}-") and d.endswith(".dist-info") for pkg in PRUNE_SITE_PACKAGES)
            ):
                to_delete.append(candidate)
                dirs.remove(d)

        for fname in files:
            fp = root_path / fname
            if fp.is_symlink():
                continue
            if fname.endswith((".pyc", ".pyo")) or fname == "distutils-precedence.pth":
                to_delete.append(fp)
            elif PRUNE_LIB_PATTERNS.match(fname):
                to_delete.append(fp)

    for target in to_delete:
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)

    after = _dir_bytes(app_path)
    return max(0, before - after)


def find_bundle_leaks(app_path: Path, forbidden: list[str] | None = None) -> list[str]:
    """Scan text/plist/script/binary metadata inside `app_path` for leaked host paths."""
    if not app_path.is_dir():
        raise ValueError(f"App bundle not found: {app_path}")

    needles: list[bytes] = []
    raw_terms = list(forbidden or [])
    home = str(Path.home())
    if home and home not in ("/", "/root") and len(home) >= 6:
        raw_terms.append(home)

    for term in raw_terms:
        cleaned = (term or "").strip()
        if len(cleaned) >= 5:
            needles.append(cleaned.encode("utf-8"))

    if not needles:
        return []

    hits: list[str] = []
    for root, _dirs, files in os.walk(app_path, followlinks=False):
        for fname in files:
            fp = Path(root) / fname
            if fp.is_symlink():
                target = os.readlink(fp).encode("utf-8", "replace")
                for needle in needles:
                    if needle in target:
                        hits.append(f"{fp.relative_to(app_path)} -> symlink target leaks {needle.decode()}")
                continue
            # Skip huge static media animations (>16 MB) when scanning text leaks
            try:
                size = fp.stat().st_size
            except OSError:
                continue
            if size == 0 or size > 16 * 1024 * 1024:
                continue
            if fp.suffix.lower() in {".webm", ".png", ".webp", ".icns", ".jpg", ".jpeg", ".wav", ".mp3"}:
                continue
            try:
                data = fp.read_bytes()
            except OSError:
                continue
            for needle in needles:
                if needle in data:
                    hits.append(f"{fp.relative_to(app_path)} contains {needle.decode()}")
                    break
    return hits


def is_macho_file(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    if path.suffix in {".dylib", ".so"}:
        return True
    try:
        with path.open("rb") as handle:
            head = handle.read(4)
        return head in MACHO_MAGICS
    except OSError:
        return False


def collect_signing_targets(app_path: Path) -> list[Path]:
    """Return nested Mach-O files and nested bundles deepest-first, ending with `app_path`."""
    nested: list[Path] = []
    main_exec = app_path / "Contents" / "MacOS" / app_path.stem

    for root, dirs, files in os.walk(app_path, followlinks=False):
        root_path = Path(root)
        for d in dirs:
            dp = root_path / d
            if not dp.is_symlink() and dp.suffix in {".framework", ".app", ".xpc", ".bundle"}:
                nested.append(dp)
        for f in files:
            fp = root_path / f
            if fp == main_exec:
                continue
            if is_macho_file(fp):
                nested.append(fp)

    # Sort deepest path first so children are always signed before enclosing directories/frameworks
    nested.sort(key=lambda p: (len(p.parts), str(p)), reverse=True)
    if main_exec.is_file():
        nested.append(main_exec)
    nested.append(app_path)
    return nested


def sign_app_inside_out(
    app_path: Path,
    *,
    identity: str = "-",
    hardened: bool = False,
    entitlements: Path | None = None,
) -> int:
    """Sign every nested Mach-O / framework leaf-first, then the outer `.app` bundle."""
    targets = collect_signing_targets(app_path)
    for target in targets:
        cmd = ["codesign", "--force"]
        if hardened and identity != "-":
            cmd.extend(["--options", "runtime", "--timestamp"])
        if target == app_path and entitlements is not None and entitlements.is_file():
            cmd.extend(["--entitlements", str(entitlements)])
        cmd.extend(["--sign", identity, str(target)])
        subprocess.run(cmd, check=True)
    return len(targets)


def main() -> int:
    parser = argparse.ArgumentParser(description="DecisionsAI macOS app bundle hygiene")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prune = sub.add_parser("prune", help="Prune unused stdlib/test/installer bloat from .app")
    p_prune.add_argument("app", type=Path)

    p_leaks = sub.add_parser("leaks", help="Fail if $HOME or build paths appear inside .app")
    p_leaks.add_argument("app", type=Path)
    p_leaks.add_argument("--forbid", action="append", default=[])

    p_sign = sub.add_parser("sign", help="Sign .app inside-out leaf-first")
    p_sign.add_argument("app", type=Path)
    p_sign.add_argument("--identity", default="-")
    p_sign.add_argument("--hardened", action="store_true")
    p_sign.add_argument("--entitlements", type=Path)

    args = parser.parse_args()
    if args.cmd == "prune":
        saved = prune_app_bundle(args.app.resolve())
        print(f"pruned {saved / (1024 * 1024):.2f} MiB from {args.app}")
        return 0
    if args.cmd == "leaks":
        leaks = find_bundle_leaks(args.app.resolve(), args.forbid)
        if leaks:
            for item in leaks[:25]:
                print(f"bundle leak: {item}", file=sys.stderr)
            return 1
        print(f"bundle leak check OK: {args.app}")
        return 0
    if args.cmd == "sign":
        count = sign_app_inside_out(
            args.app.resolve(),
            identity=args.identity,
            hardened=args.hardened,
            entitlements=args.entitlements,
        )
        print(f"signed {count} target(s) inside-out in {args.app}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
