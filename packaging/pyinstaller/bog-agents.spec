# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the standalone `bog-agents` build (ROADMAP #61).

Build with `python packaging/pyinstaller/build.py` (which is what the Windows
release job runs). The spec is deliberately generic: it walks the installed
dependency closure of `bog-agents-cli` and, for every distribution it finds,
copies its metadata (so `importlib.metadata`-based checks such as `--doctor`
keep working when frozen) and collects every top-level package it provides
(so the CLI's lazy provider imports — `langchain_anthropic.middleware`,
`langchain_aws`, … — resolve at runtime). Optional provider extras are part of
the bundle when they are installed in the build environment
(`uv sync --extra all-providers`).
"""

from __future__ import annotations

import importlib.metadata as md
import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, copy_metadata

ROOT_DIST = "bog-agents-cli"
ENTRY = str(Path(SPECPATH) / "entry.py")  # noqa: F821 - SPECPATH is injected by PyInstaller
# Build-only or self-referential distributions that add nothing at runtime.
SKIP_DISTS = {"pip", "setuptools", "wheel", "pyinstaller", "pyinstaller-hooks-contrib", "altgraph", "pefile", "pywin32-ctypes"}
# Top-level packages that pull in gigabytes or break collection; the CLI imports none of them eagerly.
SKIP_PACKAGES = {"tests", "test", "docs", "examples", "_distutils_hack", "pkg_resources", "setuptools", "pip"}


def _normalize(name: str) -> str:
    return name.lower().replace("_", "-")


def dependency_closure(root: str) -> list[str]:
    """Installed distributions reachable from `root` (extras included when installed)."""
    seen: set[str] = set()
    stack = [root]
    while stack:
        name = stack.pop()
        key = _normalize(name)
        if key in seen or key in SKIP_DISTS:
            continue
        try:
            dist = md.distribution(name)
        except md.PackageNotFoundError:
            continue
        seen.add(key)
        for requirement in dist.requires or []:
            dep = re.split(r"[\s;<>=!~\[(]", requirement, maxsplit=1)[0].strip()
            if dep:
                stack.append(dep)
    return sorted(seen)


def top_level_packages(dist_name: str) -> list[str]:
    """Importable top-level package names a distribution provides."""
    dist = md.distribution(dist_name)
    names: set[str] = set()
    top_level = dist.read_text("top_level.txt")
    if top_level:
        names.update(line.strip() for line in top_level.splitlines() if line.strip())
    else:
        for file in dist.files or []:
            parts = file.parts
            if len(parts) > 1 and parts[0].endswith((".dist-info", ".egg-info")):
                continue
            if parts[0].endswith(".py"):
                names.add(parts[0][:-3])
            elif len(parts) > 1 and not parts[0].startswith("_") or parts[0] in {"_pytest"}:
                names.add(parts[0])
    return sorted(n for n in names if n and not n.startswith(("__", ".")) and n not in SKIP_PACKAGES)


# Editable installs (`uv sync` in the workspace) list only a `.pth` file, so
# the closure walk cannot see their top-level packages; name ours explicitly
# so package data (`bog_agents_cli/system_prompt.md`, prompt templates, …)
# ships with the bundle.
ROOT_PACKAGES = ("bog_agents_cli", "bog_agents")

datas: list = []
binaries: list = []
hiddenimports: list = []
for package in ROOT_PACKAGES:
    d, b, h = collect_all(package)
    datas += d
    binaries += b
    hiddenimports += h
for dist_name in dependency_closure(ROOT_DIST):
    try:
        datas += copy_metadata(dist_name)
    except Exception:  # noqa: BLE001 - metadata copy is best effort
        pass
    for package in top_level_packages(dist_name):
        try:
            d, b, h = collect_all(package)
        except Exception:  # noqa: BLE001 - a namespace stub or non-package top level
            continue
        datas += d
        binaries += b
        hiddenimports += h

a = Analysis(  # noqa: F821 - PyInstaller globals
    [ENTRY],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "PyQt5", "PyQt6", "PySide2", "PySide6", "matplotlib"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="bog-agents",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)
coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="bog-agents",
)
