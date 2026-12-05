"""Ask PyPI which Python versions a package release can actually be installed on.

Uses the PEP 691 JSON simple API (one request per package, cached for a day).
From the wheel filenames we learn the newest CPython each release ships wheels
for; from ``requires-python`` we learn the oldest Python it supports.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from packaging.specifiers import SpecifierSet
from packaging.utils import InvalidSdistFilename, InvalidWheelFilename, parse_sdist_filename, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from . import __version__

SIMPLE_URL = "https://pypi.org/simple/{name}/"
CACHE_TTL = 24 * 3600
_CP_RE = re.compile(r"^cp3(\d+)$")


class PyPIError(Exception):
    pass


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "depsense" / "pypi"


@dataclass
class Release:
    version: Version
    max_cp_minor: int | None  # newest CPython 3.X with a version-specific wheel
    universal: bool  # has a py3-none-any or abi3 wheel: installs on any newer Python
    sdist_only: bool
    requires_python: str | None
    uploaded: str | None = None  # earliest file upload time (ISO 8601), if PyPI reported it


@dataclass
class PythonSupport:
    upper: str | None  # e.g. "3.12" meaning <3.12
    upper_reason: str | None
    lower: str | None  # e.g. "3.9" meaning >=3.9
    lower_reason: str | None


class PyPIClient:
    def __init__(self, cache: Path | None = None, offline: bool = False, timeout: float = 15.0) -> None:
        self.cache = cache or cache_dir()
        self.offline = offline
        self.timeout = timeout

    # ---------- fetching ----------
    def files(self, name: str) -> list[dict]:
        key = re.sub(r"[-_.]+", "-", name).lower()
        path = self.cache / f"{key}.v2.json"  # v2: files carry upload-time
        fresh = path.exists() and time.time() - path.stat().st_mtime < CACHE_TTL
        if fresh or (self.offline and path.exists()):
            return json.loads(path.read_text())
        if self.offline:
            raise PyPIError(f"{name}: not cached and running offline")
        req = urllib.request.Request(
            SIMPLE_URL.format(name=key),
            headers={"Accept": "application/vnd.pypi.simple.v1+json", "User-Agent": f"depsense/{__version__}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            if path.exists():
                return json.loads(path.read_text())
            raise PyPIError(f"{name}: PyPI returned HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if path.exists():
                return json.loads(path.read_text())
            raise PyPIError(f"{name}: could not reach PyPI ({e})") from e
        trimmed = [
            {
                "filename": f["filename"],
                "requires-python": f.get("requires-python"),
                "yanked": bool(f.get("yanked")),
                "upload-time": f.get("upload-time"),
            }
            for f in data.get("files", [])
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(trimmed))
        return trimmed

    # ---------- analysis ----------
    def releases(self, name: str) -> list[Release]:
        return releases_from_files(self.files(name))

    def python_support(self, name: str, specifier: str = "") -> PythonSupport:
        return python_support(name, self.releases(name), specifier)


def releases_from_files(files: list[dict]) -> list[Release]:
    by_version: dict[Version, dict] = {}
    for f in files:
        if f.get("yanked"):
            continue
        fn = f["filename"]
        try:
            if fn.endswith(".whl"):
                _, version, _, tags = parse_wheel_filename(fn)
            elif fn.endswith((".tar.gz", ".zip")):
                _, version = parse_sdist_filename(fn)
                tags = None
            else:
                continue
        except (InvalidWheelFilename, InvalidSdistFilename, InvalidVersion):
            continue
        entry = by_version.setdefault(
            version, {"max": None, "universal": False, "wheels": False, "rp": None, "up": None}
        )
        entry["rp"] = entry["rp"] or f.get("requires-python")
        up = f.get("upload-time")
        if up and (entry["up"] is None or up < entry["up"]):
            entry["up"] = up
        if tags is None:
            continue
        entry["wheels"] = True
        for t in tags:
            if t.abi == "abi3" or (t.interpreter in ("py3", "py2.py3") and t.abi == "none"):
                entry["universal"] = True
            m = _CP_RE.match(t.interpreter)
            if m and t.abi != "abi3":
                minor = int(m.group(1))
                entry["max"] = minor if entry["max"] is None else max(entry["max"], minor)
    return [
        Release(v, e["max"], e["universal"], not e["wheels"], e["rp"], e["up"]) for v, e in sorted(by_version.items())
    ]


def _lower_from_requires_python(rp: str | None) -> Version | None:
    if not rp:
        return None
    try:
        spec = SpecifierSet(rp)
    except Exception:
        return None
    lows = [Version(s.version.rstrip(".*")) for s in spec if s.operator in (">=", "~=", "==")]
    lows += [Version(s.version) for s in spec if s.operator == ">"]
    return max(lows) if lows else None


def python_support(name: str, releases: list[Release], specifier: str = "") -> PythonSupport:
    """Python range over all stable releases that satisfy ``specifier``.

    Upper: uv installs the *newest* allowed release. If that release only has
    version-specific CPython wheels, a newer Python means a source build, so
    its newest wheel (+1) is the cap. Pure-python / abi3 / sdist-only: no cap.
    Lower: the most permissive ``requires-python`` among allowed releases.
    """
    spec = SpecifierSet(specifier)
    allowed = [r for r in releases if not r.version.is_prerelease and r.version in spec]
    if not allowed:
        return PythonSupport(None, None, None, None)

    upper = upper_reason = None
    newest = allowed[-1]
    if not (newest.universal or newest.sdist_only) and newest.max_cp_minor is not None:
        upper = f"3.{newest.max_cp_minor + 1}"
        upper_reason = (
            f"{name}{specifier or ''} installs {name} {newest.version}, "
            f"which has wheels up to CPython 3.{newest.max_cp_minor} (PyPI)"
        )

    lower = lower_reason = None
    lows = [(_lower_from_requires_python(r.requires_python), r) for r in allowed]
    if all(lo is not None for lo, _ in lows):
        lo, r = min(lows, key=lambda x: x[0])
        lower = f"{lo.major}.{lo.minor}"
        lower_reason = (
            f"{name}{specifier}: every allowed release needs Python >={lower} ({name} {r.version}, from PyPI)"
        )
    return PythonSupport(upper, upper_reason, lower, lower_reason)
