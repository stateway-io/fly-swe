from __future__ import annotations

import json
import re
from pathlib import Path
from typing import ClassVar

import httpx

from issue_agent.logging import get_logger
from issue_agent.runner.toolchains._utils import download_and_install
from issue_agent.runner.toolchains.base import ToolchainPlugin
from issue_agent.runner.toolchains.exceptions import ToolchainDetectError, ToolchainInstallError
from issue_agent.runner.toolchains.spec import ToolchainSpec

logger = get_logger(__name__)

NODEJS_PLATFORM = "linux-x64"
NODEJS_ARCHIVE_EXT = "tar.xz"
NODEJS_DEFAULT_MIRROR = "https://nodejs.org/dist"

# Version specifiers like "20", ">=18.0.0 <21", "^20.10.0", "lts/*"
_VERSION_RE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")

# A single comparator of a range specifier, e.g. ">=18.0.0", "^20.10.0", "20.x"
_CLAUSE_RE = re.compile(r"^(>=|<=|>|<|\^|~|=)?\s*[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?$")

Version = tuple[int, int, int]
Predicate = tuple[str, Version]


class NodejsPlugin(ToolchainPlugin):
    """Node.js toolchain plugin.

    Detects Node.js projects via ``package.json`` and resolves the requested
    version from ``.nvmrc``, ``package.json → engines.node`` or a configured
    default (falling back to the latest LTS).
    """

    name: ClassVar[str] = "nodejs"

    def __init__(
        self,
        tools_root: Path,
        default_version: str = "26",
        mirror: str = NODEJS_DEFAULT_MIRROR,
        project_version: str = "",
    ) -> None:
        self.tools_root = tools_root
        self.default_version = default_version
        self.mirror = mirror.rstrip("/")
        # Explicit per-repo override (`repos[].project.node_version`). Empty
        # means "discover from the project files".
        self.project_version = project_version.strip()
        self._index_cache: list[dict] | None = None

    def detect(self, workspace_path: Path) -> ToolchainSpec | None:
        package_json = workspace_path / "package.json"
        if not package_json.is_file():
            return None

        requested = self._resolve_requested_version(workspace_path)
        exact_version = self._resolve_exact_version(requested)
        install_dir = self.tools_root / self.name / exact_version
        source_url = (
            f"{self.mirror}/v{exact_version}/"
            f"node-v{exact_version}-{NODEJS_PLATFORM}.{NODEJS_ARCHIVE_EXT}"
        )
        checksum = self._fetch_checksum(exact_version, source_url)

        return ToolchainSpec(
            name=self.name,
            version=exact_version,
            install_dir=install_dir,
            source_url=source_url,
            checksum=checksum,
        )

    def install(self, spec: ToolchainSpec) -> None:
        try:
            download_and_install(spec, strip_components=1)
        except Exception as exc:
            raise ToolchainInstallError(f"failed to install Node.js {spec.version}: {exc}") from exc

    def env(self, spec: ToolchainSpec) -> dict[str, str]:
        bin_dir = spec.bin_dir
        lib_dir = spec.install_dir / "lib" / "node_modules"
        return {
            "PATH": f"{bin_dir}{_path_separator()}{_current_path()}",
            "NODE_PATH": str(lib_dir),
        }

    # ------------------------------------------------------------------
    # Version resolution
    # ------------------------------------------------------------------

    def _resolve_requested_version(self, workspace_path: Path) -> str:
        """Pick a requested Node version from project files or config default."""
        if self.project_version:
            logger.info("nodejs_version_from_project_config", version=self.project_version)
            return self.project_version

        nvmrc = workspace_path / ".nvmrc"
        if nvmrc.is_file():
            version = nvmrc.read_text(encoding="utf-8").strip()
            if version:
                logger.info("nodejs_version_from_nvmrc", version=version)
                return version

        package_json = workspace_path / "package.json"
        if package_json.is_file():
            try:
                data = json.loads(package_json.read_text(encoding="utf-8"))
                engines = data.get("engines", {})
                version = engines.get("node") or data.get("volta", {}).get("node")
                if version:
                    logger.info("nodejs_version_from_package_json", version=version)
                    return version
            except (json.JSONDecodeError, OSError):
                pass

        logger.info("nodejs_version_using_default", version=self.default_version)
        return self.default_version

    def _resolve_exact_version(self, requested: str) -> str:
        """Convert a requested version specifier into an exact semver string."""
        requested = requested.strip()

        # Already exact, e.g. "20.17.0"
        match = _VERSION_RE.fullmatch(requested.lstrip("v").lstrip("="))
        if match:
            major = match.group(1)
            minor = match.group(2)
            patch = match.group(3)
            if minor and patch:
                return f"{major}.{minor}.{patch}"
            return self._latest_matching(major=major, lts_only=False)

        # "lts/*" or aliases
        if requested.lower() in {"lts/*", "lts", "lts-latest"}:
            return self._latest_matching(lts_only=True)

        # Range specifiers. An open lower bound such as ">=20.0.0" is
        # satisfied by newer majors too, so take the configured default when
        # it satisfies the range instead of pinning the lowest major the range
        # happens to mention. Ranges an older major satisfies ("^20.10.0") and
        # ranges with an upper bound below the default (">=18 <21") still fall
        # through to the legacy behaviour below.
        default = self._default_satisfying(requested)
        if default is not None:
            return self._resolve_default(default)

        # Range-ish specifiers: take the major from the first numeric segment
        match = _VERSION_RE.search(requested)
        if match:
            major = match.group(1)
            return self._latest_matching(major=major, lts_only=False)

        raise ToolchainDetectError(f"could not resolve Node.js version from '{requested}'")

    def _default_satisfying(self, requested: str) -> Version | None:
        """Return the configured default when the specifier accepts it."""
        predicates = _range_predicates(requested)
        default = _parse_version(self.default_version)
        if not predicates or default is None:
            return None
        if not all(_satisfies(default, operator, bound) for operator, bound in predicates):
            return None
        return default

    def _resolve_default(self, default: Version) -> str:
        """Resolve the configured default version to an exact version."""
        pinned = _pinned_version(self.default_version)
        if pinned is not None:
            return pinned
        return self._latest_matching(major=str(default[0]), lts_only=False)

    def _latest_matching(self, major: str | None = None, lts_only: bool = False) -> str:
        index = self._fetch_index()
        for release in index:
            version = release.get("version", "").lstrip("v")
            if not version:
                continue
            if major and not version.startswith(f"{major}."):
                continue
            if lts_only and release.get("lts") is False:
                continue
            return version

        available = ", ".join(r["version"].lstrip("v") for r in index[:5])
        raise ToolchainDetectError(
            f"no Node.js release matched major={major} lts={lts_only}; recent releases: {available}"
        )

    def _fetch_index(self) -> list[dict]:
        if self._index_cache is not None:
            return self._index_cache

        index_url = f"{self.mirror}/index.json"
        try:
            response = httpx.get(index_url, follow_redirects=True, timeout=30.0)
            response.raise_for_status()
            index = response.json()
        except Exception as exc:
            raise ToolchainDetectError(f"failed to fetch Node.js release index: {exc}") from exc

        # index.json is already ordered newest-first by nodejs.org
        self._index_cache = index
        return index

    def _fetch_checksum(self, version: str, source_url: str) -> str | None:
        """Fetch SHA256 for the tarball from the mirror's SHASUMS256.txt."""
        shasums_url = f"{self.mirror}/v{version}/SHASUMS256.txt"
        archive_name = Path(source_url).name
        try:
            response = httpx.get(shasums_url, follow_redirects=True, timeout=30.0)
            response.raise_for_status()
            for line in response.text.splitlines():
                parts = line.strip().split()
                if len(parts) == 2 and parts[1] == archive_name:
                    return parts[0]
        except Exception:
            logger.warning("nodejs_checksum_lookup_failed", version=version, url=shasums_url)
        return None


def _parse_version(value: str) -> Version | None:
    """Parse a leading "X[.Y[.Z]]" version, ignoring a leading v/= prefix."""
    match = _VERSION_RE.match(value.strip().lstrip("vV="))
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2) or 0),
        int(match.group(3) or 0),
    )


def _pinned_version(value: str) -> str | None:
    """Return ``value`` as an exact version when it pins major.minor.patch."""
    match = _VERSION_RE.fullmatch(value.strip().lstrip("vV="))
    if match and match.group(2) and match.group(3):
        return f"{match.group(1)}.{match.group(2)}.{match.group(3)}"
    return None


def _range_predicates(requested: str) -> list[Predicate] | None:
    """Parse an AND-style semver range into ``(operator, bound)`` predicates.

    Returns ``None`` for specifiers that carry no usable bound or that this
    helper does not model (``||`` alternatives, ``lts/*`` aliases, ...), so the
    caller keeps its legacy resolution.
    """
    if "||" in requested:
        return None

    # npm allows whitespace between the operator and the version
    # (">= 20.0.0"), so glue the two back together before splitting on the
    # clause separators.
    normalised = re.sub(r"([<>=^~])\s+", r"\1", requested.replace(",", " "))

    predicates: list[Predicate] = []
    for clause in normalised.split():
        clause = clause.strip()
        for suffix in (".x", ".*"):
            if clause.endswith(suffix):
                clause = clause[: -len(suffix)]
        match = _CLAUSE_RE.fullmatch(clause)
        if not match:
            return None
        operator = match.group(1) or "="
        major = int(match.group(2))
        has_minor = match.group(3) is not None
        minor = int(match.group(3) or 0)
        patch = int(match.group(4) or 0)
        bound: Version = (major, minor, patch)

        if operator == "=":
            upper: Version = (major, minor + 1, 0) if has_minor else (major + 1, 0, 0)
            predicates += [(">=", bound), ("<", upper)]
        elif operator == "^":
            upper = (major + 1, 0, 0) if major else ((0, minor + 1, 0) if minor else (1, 0, 0))
            predicates += [(">=", bound), ("<", upper)]
        elif operator == "~":
            upper = (major, minor + 1, 0) if has_minor else (major + 1, 0, 0)
            predicates += [(">=", bound), ("<", upper)]
        else:
            predicates.append((operator, bound))

    return predicates or None


def _satisfies(version: Version, operator: str, bound: Version) -> bool:
    if operator == ">=":
        return version >= bound
    if operator == ">":
        return version > bound
    if operator == "<=":
        return version <= bound
    if operator == "<":
        return version < bound
    return version == bound


def _current_path() -> str:
    return __import__("os").environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")


def _path_separator() -> str:
    return __import__("os").pathsep
