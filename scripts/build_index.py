#!/usr/bin/env python3
"""Build the Flow Steward extension catalog from authors' own GitHub repositories.

An extension lives in its author's repository. To list it, the author adds one
file to this catalog, ``extensions/<extension_id>.yaml``::

    repository: https://github.com/<owner>/<repo>

and publishes versions as GitHub Releases in that repository: tag ``v1.2.0``
with the asset ``<extension_id>-1.2.0.zip``. Nothing else is written by hand:

* a pull request adding an entry is checked here: the entry, the submitter's
  ownership of the repository, and that the latest release is installable;
* on a schedule, every entry's new releases are downloaded, checked, and
  recorded once in ``releases/<extension_id>/<version>.json`` with the asset's
  URL, size and SHA-256 — the digest Flow Steward verifies before installing;
* the listed asset of each extension is fetched again; one whose bytes changed
  is withdrawn and the previous release is listed instead;
* ``index.json`` is rebuilt from those records.

    python scripts/build_index.py                     # write index.json from releases/
    python scripts/build_index.py --check --base origin/main --submitter <login>
                                                      # validate a pull request
    python scripts/build_index.py --publish           # record new releases, then write index.json

The output follows ``extension_catalog/v1`` as Flow Steward validates it
(``core/application/extensions/extension_catalog.py``). Unknown fields are ignored
by Flow Steward, so fields added here must stay optional there.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import posixpath
import re
import struct
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import yaml

# FS_CATALOG_ROOT lets the pull request check run the base branch's copy of this
# script against the submitted tree, so a submission cannot rewrite its own check.
ROOT = Path(os.environ.get("FS_CATALOG_ROOT") or Path(__file__).resolve().parent.parent).resolve()
ENTRIES_DIR = "extensions"
RELEASES_DIR = "releases"
CATEGORIES_FILE = "categories.json"
CATEGORY_OVERRIDES_FILE = "category_overrides.json"
VERIFIED_PUBLISHERS_FILE = "verified_publishers.json"
VERIFIED_EXTENSIONS_FILE = "verified_extensions.json"
INDEX_FILE = "index.json"
MANIFEST = "extension.yaml"
DESCRIPTOR = "extension-descriptor.yaml"
# The logo Flow Steward shows: icon.png next to extension.yaml in the bundle (the file
# name is the contract). The same rules as the MCP catalog's icons.
ICON_FILE = "icon.png"
MAX_ICON_BYTES = 100 * 1024
MIN_ICON_PX, MAX_ICON_PX = 32, 512

SCHEMA_VERSION = "extension_catalog/v1"
# The one host contract Flow Steward 1.0 runs. A release built for another contract
# is not recorded, and a record without it (an older release) is never listed.
HOST_CONTRACT = "extension_host_v2"

# Flow Steward's own ceilings (core/infrastructure/static_catalog/settings.py and
# core/application/tooling/extensions/bundle_extension.py).
MAX_ZIP_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 150 * 1024 * 1024
MAX_MANIFEST_BYTES = 512 * 1024
MAX_INDEX_BYTES = 8 * 1024 * 1024
MAX_ITEMS = 5000
MAX_SUMMARY_CHARS = 160
MIN_DESCRIPTION_CHARS = 40

_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?$")
# core/infrastructure/extension_runtime/package_identity.py
_EXTENSION_ID = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_REPOSITORY = re.compile(r"^https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)$")

# Directories the product bundler leaves out; an archive carrying them is
# harmless, so they are ignored rather than refused.
_IGNORED_DIRECTORIES = frozenset(
    {
        ".fs-python",
        ".hypothesis",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "dev-wheels",
    }
)

# A scalar under one of these keys in a manifest or config file is a leaked secret.
_SECRET_KEYS = re.compile(r"(password|secret|api[_-]?key|access[_-]?token|private[_-]?key)$", re.I)
_PRIVATE_KEY_BLOCK = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_SECRET_FILE_NAMES = re.compile(r"^(\.env(\..*)?|id_rsa|id_ed25519|.*\.pem|.*\.key|.*\.p12|.*\.pfx)$")
_STRUCTURED_SUFFIXES = {".yaml", ".yml", ".json"}
_SYMLINK_MODE = 0o120000

# Runtime targets Flow Steward installs native packages for, with the ELF
# e_machine value of each (core/infrastructure/extension_runtime/native_package.py).
RUNTIME_TARGETS = {"linux-amd64": 62, "linux-arm64": 183}
DEFAULT_TARGET = "linux-amd64"
PACKAGE_METADATA = ".fs-package.yaml"


class CatalogError(Exception):
    """Something cannot be published; the message lists every problem found."""


@dataclass(frozen=True)
class Entry:
    """One ``extensions/<extension_id>.yaml`` file."""

    extension_id: str
    repository: str
    owner: str
    repo: str

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"


class GitHub(Protocol):
    """The few GitHub calls the catalog makes; tests substitute a fake."""

    def repository(self, slug: str) -> dict[str, Any]: ...

    def releases(self, slug: str) -> list[dict[str, Any]]: ...

    def is_public_member(self, org: str, login: str) -> bool: ...

    def download(self, url: str, *, max_bytes: int) -> bytes: ...


# ---------------------------------------------------------------------------
# GitHub over HTTPS
# ---------------------------------------------------------------------------


class GitHubApi:
    """GitHub REST client; GITHUB_TOKEN (set in Actions) raises the rate limit."""

    def __init__(self, token: str = "") -> None:
        self._token = token or os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GH_TOKEN", "")

    def _open(self, url: str, *, accept: str = "application/vnd.github+json"):
        if not url.startswith("https://"):
            raise CatalogError(f"{url}: only https URLs are fetched")
        request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "flow-steward-catalog"})
        if self._token and url.startswith("https://api.github.com/"):
            request.add_header("Authorization", f"Bearer {self._token}")
        return urllib.request.urlopen(request, timeout=60)  # noqa: S310 - https only

    def _json(self, path: str) -> Any:
        with self._open(f"https://api.github.com{path}") as response:
            return json.load(response)

    def repository(self, slug: str) -> dict[str, Any]:
        try:
            return self._json(f"/repos/{slug}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise CatalogError(f"https://github.com/{slug} is not a public repository") from exc
            raise

    def releases(self, slug: str) -> list[dict[str, Any]]:
        return self._json(f"/repos/{slug}/releases?per_page=100")

    def is_public_member(self, org: str, login: str) -> bool:
        try:
            with self._open(f"https://api.github.com/orgs/{org}/public_members/{login}") as response:
                return response.status == 204
        except urllib.error.HTTPError:
            return False

    def download(self, url: str, *, max_bytes: int) -> bytes:
        with self._open(url, accept="application/octet-stream") as response:
            data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise CatalogError(f"{url}: larger than {max_bytes} bytes")
        return data


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    return str(value or "").strip()


def _summary(description: str) -> str:
    first = re.split(r"(?<=[.!?])\s+|\n\s*\n", description.strip(), maxsplit=1)[0].strip()
    if len(first) <= MAX_SUMMARY_CHARS:
        return first
    return first[: MAX_SUMMARY_CHARS - 1].rstrip() + "…"


def folder_name(extension_id: str) -> str:
    """The product's folder name for an id (package_identity.extension_folder_name)."""
    return extension_id.replace(".", "_").replace("-", "_")


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(_text(item) for item in value if _text(item)))


def _semver_key(version: str) -> tuple[int, int, int, int, str]:
    core, _, pre = version.partition("-")
    major, minor, patch = (int(part) for part in core.split("."))
    # A release sorts after its pre-releases.
    return (major, minor, patch, 0 if pre else 1, pre)


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _secret_values(node: Any, path: str = "") -> list[str]:
    leaks: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}" if path else str(key)
            if str(key).endswith(("_names", "_help")):
                # `secret_names: {access_token: access_token}` names where a secret is
                # stored; `provider_secret_help: {api_key: "Copy the whole key..."}` is
                # the hint shown under that field. Neither value is a secret.
                continue
            if _SECRET_KEYS.search(str(key)) and isinstance(value, str) and value.strip():
                if not value.strip().startswith(("${", "secret:", "{{")):
                    leaks.append(here)
            leaks.extend(_secret_values(value, here))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            leaks.extend(_secret_values(value, f"{path}[{index}]"))
    return leaks


def _json_file(name: str, default: Any) -> Any:
    path = ROOT / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def _last_commit(path: str) -> str:
    """The commit that last changed *path*; HEAD while it is not committed yet.

    The publish job commits release records before it builds the index, so a
    listed icon is always pinned to the commit that added it.
    """
    try:
        sha = _git("log", "-1", "--format=%H", "--", path)
    except subprocess.CalledProcessError:  # a repository without commits yet
        sha = ""
    if sha:
        return sha
    try:
        return _git("rev-parse", "HEAD")
    except subprocess.CalledProcessError:
        return "main"


def _repository() -> str:
    """owner/name of this catalog for raw URLs: GITHUB_REPOSITORY in Actions, else the origin remote."""
    env = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env:
        return env
    try:
        url = _git("remote", "get-url", "origin")
    except subprocess.CalledProcessError as exc:
        raise CatalogError("cannot derive owner/name without an origin remote; set GITHUB_REPOSITORY") from exc
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    if not match:
        raise CatalogError(f"cannot derive owner/name from remote '{url}'; set GITHUB_REPOSITORY")
    return match.group(1)


def png_size(data: bytes) -> tuple[int, int]:
    """Width and height of a PNG, read from its IHDR chunk."""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError("not a PNG file")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def icon_problems(data: bytes | None) -> tuple[list[str], str]:
    """Why a bundle's icon.png cannot be shown, and its ``WxH`` when it can."""
    if data is None:
        return [f"add {ICON_FILE} (the extension's logo) next to {MANIFEST}"], ""
    try:
        width, height = png_size(data)
    except ValueError:
        return [f"{ICON_FILE} is not a PNG"], ""
    problems: list[str] = []
    if len(data) > MAX_ICON_BYTES:
        problems.append(f"{ICON_FILE} is larger than {MAX_ICON_BYTES} bytes")
    if width != height or not MIN_ICON_PX <= width <= MAX_ICON_PX:
        problems.append(f"{ICON_FILE} must be square, {MIN_ICON_PX}–{MAX_ICON_PX} px (is {width}x{height})")
    return problems, f"{width}x{height}"


# ---------------------------------------------------------------------------
# catalog entries
# ---------------------------------------------------------------------------


def parse_entry(extension_id: str, text: str) -> Entry:
    where = f"{ENTRIES_DIR}/{extension_id}.yaml"
    if not _EXTENSION_ID.match(extension_id):
        raise CatalogError(
            f"{where}: name the file after a lowercase dotted extension_id such as acme.crm-sync"
        )
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CatalogError(f"{where}: not valid YAML ({exc})") from exc
    if not isinstance(data, dict) or set(data) != {"repository"}:
        raise CatalogError(f"{where}: must contain exactly one key, repository")
    repository = _text(data["repository"]).rstrip("/").removesuffix(".git")
    match = _REPOSITORY.match(repository)
    if not match:
        raise CatalogError(f"{where}: repository must look like https://github.com/<owner>/<repo>")
    return Entry(extension_id=extension_id, repository=repository, owner=match.group(1), repo=match.group(2))


def load_entries() -> dict[str, Entry]:
    base = ROOT / ENTRIES_DIR
    entries: dict[str, Entry] = {}
    problems: list[str] = []
    for path in sorted(base.iterdir()) if base.is_dir() else []:
        if path.name == ".gitkeep" and path.is_file():
            continue
        if path.suffix != ".yaml" or not path.is_file():
            problems.append(
                f"{ENTRIES_DIR}/{path.name}: registration must be a regular file named "
                f"{ENTRIES_DIR}/<extension_id>.yaml; subdirectories are not supported"
            )
            continue
        try:
            entry = parse_entry(path.stem, path.read_text(encoding="utf-8"))
        except CatalogError as exc:
            problems.append(str(exc))
            continue
        # One repository may publish several extensions (a family of variants
        # built from one codebase); each still has its own entry, id and assets.
        entries[entry.extension_id] = entry
    if problems:
        raise CatalogError("\n".join(problems))
    return entries


def verified_publishers() -> dict[str, str]:
    """Reserved namespace (first part of an id) -> the GitHub owner allowed to use it."""
    return {str(k): str(v) for k, v in _json_file(VERIFIED_PUBLISHERS_FILE, {}).items()}


def verified_extensions() -> dict[str, Any]:
    """Maintainer-reviewed release baselines for repository-bound verification."""
    try:
        raw = _json_file(VERIFIED_EXTENSIONS_FILE, {})
    except (ValueError, UnicodeError) as exc:
        raise CatalogError(f"{VERIFIED_EXTENSIONS_FILE}: invalid JSON") from exc
    if not isinstance(raw, dict):
        raise CatalogError(
            f"{VERIFIED_EXTENSIONS_FILE} must map extension ids to tested releases"
        )
    for extension_id, selection in raw.items():
        if (
            not isinstance(extension_id, str)
            or not _EXTENSION_ID.fullmatch(extension_id)
            or not isinstance(selection, dict)
            or set(selection) != {"repository", "version", "reason"}
            or not isinstance(selection.get("repository"), str)
            or not _REPOSITORY.fullmatch(selection["repository"])
            or not isinstance(selection.get("version"), str)
            or not _SEMVER.fullmatch(selection["version"])
            or not isinstance(selection.get("reason"), str)
            or not selection["reason"].strip()
        ):
            raise CatalogError(
                f"{VERIFIED_EXTENSIONS_FILE}: invalid tested release for {extension_id}"
            )
    return raw


def verification_status(
    extension_id: str, version: str, repository: str, policy: dict[str, Any]
) -> str:
    selection = policy.get(extension_id)
    if not selection or selection["repository"] != repository:
        return "unverified"
    baseline = selection["version"]
    if version == baseline:
        return "verified"
    if (
        _SEMVER.fullmatch(version)
        and "-" not in version
        and _semver_key(version) > _semver_key(baseline)
    ):
        return "verified"
    return "unverified"


def namespace_problem(entry: Entry, publishers: dict[str, str]) -> str:
    namespace = entry.extension_id.split(".", 1)[0]
    owner = publishers.get(namespace)
    if owner and owner.lower() != entry.owner.lower():
        return f"the '{namespace}.' namespace is reserved for github.com/{owner}"
    return ""


def can_submit(entry: Entry, submitter: str, github: GitHub) -> bool:
    """The submitter owns the repository, or is a public member of the owning organization."""
    if submitter.lower() == entry.owner.lower():
        return True
    owner = github.repository(entry.slug).get("owner") or {}
    return owner.get("type") == "Organization" and github.is_public_member(entry.owner, submitter)


# ---------------------------------------------------------------------------
# one release archive
# ---------------------------------------------------------------------------


def _archive_files(
    archive: zipfile.ZipFile, top: str, problems: list[str], *, target: str = ""
) -> dict[str, zipfile.ZipInfo]:
    """Files under the one top folder, minus ignored directories; problems are appended.

    ``bin/`` is accepted only in a per-target archive, and only for its own target.
    """
    files: dict[str, zipfile.ZipInfo] = {}
    total = 0
    for info in archive.infolist():
        path = PurePosixPath(info.filename)
        if info.filename.startswith("/") or ".." in path.parts:
            problems.append(f"{info.filename}: unsafe path")
            continue
        if info.is_dir():
            continue
        if path.parts[0] != top or len(path.parts) < 2:
            problems.append(f"{info.filename}: every file must be inside the top folder '{top}/'")
            continue
        relative = PurePosixPath(*path.parts[1:])
        if any(part in _IGNORED_DIRECTORIES for part in relative.parts):
            continue
        total += info.file_size
        if (info.external_attr >> 16) & 0o170000 == _SYMLINK_MODE:
            problems.append(f"{relative}: symbolic links cannot be published")
        elif relative.parts[0] == "bin" and not target:
            problems.append(
                f"{relative}: a native executable needs one archive per runtime target "
                f"({', '.join(asset_name('<id>', '<version>', t) for t in RUNTIME_TARGETS)})"
            )
        elif relative.parts[0] == "bin" and relative.parts[1:2] != (target,):
            problems.append(f"{relative}: the {target} archive may only carry bin/{target}/")
        elif _SECRET_FILE_NAMES.match(relative.name):
            problems.append(f"{relative}: key and environment files must not be published")
        else:
            files[relative.as_posix()] = info
    if total > MAX_UNCOMPRESSED_BYTES:
        problems.append(f"unpacks to {total} bytes; the ceiling is {MAX_UNCOMPRESSED_BYTES}")
    return files


def _content_problems(contents: dict[str, bytes]) -> list[str]:
    problems: list[str] = []
    for name, blob in contents.items():
        if _PRIVATE_KEY_BLOCK.search(blob):
            problems.append(f"{name}: contains a private key")
        if PurePosixPath(name).suffix in _STRUCTURED_SUFFIXES:
            try:
                parsed = json.loads(blob) if name.endswith(".json") else yaml.safe_load(blob.decode("utf-8"))
            except (ValueError, yaml.YAMLError, UnicodeDecodeError):
                continue
            problems.extend(f"{name}: '{key}' must not carry secrets" for key in _secret_values(parsed))
    return problems


def _descriptor_problems(contents: dict[str, bytes], *, extension_id: str, version: str) -> list[str]:
    """The installer refuses a descriptor that disagrees with extension.yaml."""
    if DESCRIPTOR not in contents:
        return []
    try:
        descriptor = yaml.safe_load(contents[DESCRIPTOR].decode("utf-8"))
    except (yaml.YAMLError, ValueError):
        descriptor = None
    if not isinstance(descriptor, dict):
        return [f"{DESCRIPTOR} must be a YAML mapping"]
    problems: list[str] = []
    if _text(descriptor.get("extension_id")) != extension_id:
        problems.append(f"{DESCRIPTOR}: extension_id must be '{extension_id}'")
    release_version = _text(descriptor.get("release_version"))
    if release_version and release_version != version:
        problems.append(f"{DESCRIPTOR}: release_version {release_version} must match version {version}")
    problems.extend(_descriptor_artifact_problems(descriptor))
    problems.extend(_descriptor_oauth_problems(descriptor, contents))
    return problems


# Core's descriptor rule (extension_descriptor.ExtensionDescriptor
# _require_artifacts_or_service_runtime): a descriptor without artifacts must be a
# service extension whose contract declares one of these sections, on host contract
# 1.5.0 or later (RUNTIME_INTERFACE_SECTIONS, NATIVE_DATASET_PLATFORM_MIN).
_RUNTIME_INTERFACE_SECTIONS = (
    "connection_types",
    "dataset_connectors",
    "operation_manifest",
    "resource_query_manifest",
    "oauth_providers",
    "llm_provider",
)
_ARTIFACT_FREE_PLATFORM_MIN = "1.5.0"
_ARTIFACT_HINT = (
    "list the extension itself, e.g. artifacts: {extensions: [{extension_id: <id>, "
    "ref: extension.yaml, publish: true}]}"
)


def _descriptor_artifact_problems(descriptor: dict[str, Any]) -> list[str]:
    """A descriptor Core refuses for having nothing to install: no artifacts and no runtime
    interface. Removing a repeated contract from the descriptor can leave exactly this."""
    if "artifacts" in descriptor:
        artifacts = descriptor["artifacts"]
        entries = artifacts.values() if isinstance(artifacts, dict) else []
        if artifacts is None or (
            isinstance(artifacts, dict) and not any(isinstance(rows, list) and rows for rows in entries)
        ):
            return [f"{DESCRIPTOR}: artifacts must be omitted or list at least one artifact; {_ARTIFACT_HINT}"]
        return []
    extension_type = _text(descriptor.get("extension_type")) or "service_extension"
    contract = _contract_root(descriptor) or {}
    if extension_type != "service_extension" or not any(
        contract.get(section) for section in _RUNTIME_INTERFACE_SECTIONS
    ):
        return [
            f"{DESCRIPTOR}: declares no artifacts and no runtime interface "
            f"({', '.join(_RUNTIME_INTERFACE_SECTIONS)}), and Flow Steward refuses it; {_ARTIFACT_HINT}"
        ]
    runtime = descriptor.get("runtime") if isinstance(descriptor.get("runtime"), dict) else {}
    compatibility = runtime.get("compatibility") if isinstance(runtime.get("compatibility"), dict) else {}
    platform_min = _text(compatibility.get("platform_min"))
    if _SEMVER.match(platform_min) and _semver_key(platform_min) < _semver_key(_ARTIFACT_FREE_PLATFORM_MIN):
        return [
            f"{DESCRIPTOR}: a descriptor without artifacts needs runtime.compatibility.platform_min "
            f"{_ARTIFACT_FREE_PLATFORM_MIN} or later (got {platform_min}); {_ARTIFACT_HINT}"
        ]
    return []


# ---------------------------------------------------------------------------
# OAuth providers, callbacks and connection types
#
# Copied from Core's rules rather than run from Core: this file is fetched and run on
# its own by every extension's CI (templates/single-extension/.github/scripts/
# catalog_check.py) and runs without Flow Steward installed, and Core's validator also
# refuses provider details the catalog leaves to the installer. Only the
# cross-references that made published releases uninstallable are checked here.
# ---------------------------------------------------------------------------

# Core's provider flow that imports a refresh token: it has no redirect, so no callback
# (core/application/extensions/oauth_contract_models.py FLOW_REFRESH_TOKEN_IMPORT).
_OAUTH_IMPORT_FLOW = "refresh_token_import"
# The keys Core reads a referenced section's rows from
# (core/application/extensions/extension_contract_loading.py _normalize_section).
_SECTION_ROW_KEYS = {
    "oauth_providers": ("oauth_providers", "providers", "items"),
    "connection_types": ("connection_types", "items"),
}


def _contract_root(document: dict[str, Any]) -> dict[str, Any] | None:
    """``extension_contract_v2`` at the top or under ``runtime``, as Core finds it."""
    root = document.get("extension_contract_v2")
    if isinstance(root, dict):
        return root
    runtime = document.get("runtime")
    nested = runtime.get("extension_contract_v2") if isinstance(runtime, dict) else None
    return nested if isinstance(nested, dict) else None


def _contract_rows(
    contents: dict[str, bytes],
    root: dict[str, Any],
    section: str,
    *,
    parent: str,
    problems: list[str],
) -> list[dict[str, Any]]:
    """One section's rows: inline, a bundle-local ref, ``{ref: ...}`` or ``snapshot://``."""
    value = root.get(section)
    if isinstance(value, dict) and "ref" in value:
        value = _text(value.get("ref"))
    if value in (None, ""):
        return []
    if isinstance(value, str):
        ref = value.strip()
        if ref.startswith("snapshot://"):
            documents = root.get("snapshot_documents")
            key = ref[len("snapshot://") :].strip()
            if not isinstance(documents, dict) or key not in documents:
                problems.append(f"{parent}: {section} snapshot ref '{ref}' is missing")
                return []
            value = documents[key]
        else:
            value, _ = _archive_contract_ref(
                contents, ref, parent=parent, field=f"{parent}: {section}", problems=problems
            )
    if isinstance(value, dict):
        value = next(
            (value[key] for key in _SECTION_ROW_KEYS[section] if isinstance(value.get(key), list)),
            [value] if value else [],
        )
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _oauth_provider_id(connection_type: dict[str, Any]) -> str:
    """The provider an ``auth.type: oauth2`` connection type signs in with, or ""."""
    auth = connection_type.get("auth")
    if not isinstance(auth, dict) or (_text(auth.get("type")).lower() or "none") != "oauth2":
        return ""
    return _text(auth.get("provider_id"))


def _descriptor_oauth_problems(descriptor: dict[str, Any], contents: dict[str, bytes]) -> list[str]:
    """What Core refuses when it validates the descriptor on its own, before joining it
    with extension.yaml (lifecycle.validate_extension_descriptor_file).

    The descriptor schema has no ``callbacks`` field and refuses one
    (extension_descriptor.ExtensionDescriptor, extra="forbid"). A redirect provider in
    the descriptor therefore names a callback the descriptor can never declare
    (unknown_oauth_callback); only a provider that imports a refresh token needs none.
    A connection type in the descriptor must find its provider in the descriptor too
    (unknown_connection_oauth_provider). The way out is the same for all three: leave
    the OAuth part of the contract to extension.yaml.
    """
    problems: list[str] = []
    if "callbacks" in descriptor:
        problems.append(
            f"{DESCRIPTOR}: callbacks is not a descriptor field and Flow Steward refuses the file; "
            "declare callbacks in extension.yaml"
        )
    root = _contract_root(descriptor)
    if root is None:
        return problems
    providers = _contract_rows(contents, root, "oauth_providers", parent=DESCRIPTOR, problems=problems)
    connection_types = _contract_rows(contents, root, "connection_types", parent=DESCRIPTOR, problems=problems)
    provider_ids: set[str] = set()
    for provider in providers:
        provider_id = _text(provider.get("provider_id"))
        if provider_id:
            provider_ids.add(provider_id)
        flow = provider.get("flow")
        if isinstance(flow, dict) and _text(flow.get("type")).lower() == _OAUTH_IMPORT_FLOW:
            continue
        callback = _text(provider.get("callback_id"))
        problems.append(
            f"{DESCRIPTOR}: OAuth provider '{provider_id}' signs in through "
            + (f"callback '{callback}'" if callback else "a redirect callback")
            + ", which a descriptor cannot declare: Flow Steward validates the descriptor on its own "
            "and refuses it (unknown_oauth_callback); leave oauth_providers to extension.yaml"
        )
    for connection_type in connection_types:
        provider_id = _oauth_provider_id(connection_type)
        if provider_id and provider_id not in provider_ids:
            problems.append(
                f"{DESCRIPTOR}: connection type '{_text(connection_type.get('connection_type_id'))}' "
                f"signs in with OAuth provider '{provider_id}', which this file does not declare "
                "(unknown_connection_oauth_provider); leave connection_types to extension.yaml"
            )
    return problems


def _connection_form_types(component: dict[str, Any]) -> list[str]:
    """Connection types one ``connection_form`` creates, read as the product's page renderer
    reads them (connection-form-support.ts connectionFormTypes)."""
    data = component.get("data") if isinstance(component.get("data"), dict) else {}
    variants = data.get("connection_types") or data.get("variants")
    named = [_text(data.get("connection_type") or component.get("connection_type"))]
    if isinstance(variants, dict):
        named.extend(
            _text(variant.get("connection_type") if isinstance(variant, dict) else "") or _text(key)
            for key, variant in variants.items()
        )
    return [name for name in named if name]


def _page_components(document: dict[str, Any], contents: dict[str, bytes], parent: str) -> list[dict[str, Any]]:
    """Every component of every page of the document's ui_manifest, refs resolved."""
    ignored: list[str] = []

    def resolve(value: Any, base: str) -> tuple[Any, str]:
        if isinstance(value, dict) and "ref" in value:
            value = value.get("ref")
        if isinstance(value, str) and value.strip():
            return _archive_contract_ref(contents, value.strip(), parent=base, field="ui", problems=ignored)
        return value, base

    ui, ui_path = resolve(document.get("ui_manifest"), parent)
    pages = ui.get("pages") if isinstance(ui, dict) else None
    components: list[dict[str, Any]] = []
    for registration in pages if isinstance(pages, list) else []:
        page, page_path = resolve(registration, ui_path)
        rows = page.get("components") if isinstance(page, dict) else None
        for row in rows if isinstance(rows, list) else []:
            component, _ = resolve(row, page_path)
            if isinstance(component, dict):
                components.append(component)
    return components


def _oauth_connection_form_problems(manifest: dict[str, Any], contents: dict[str, bytes]) -> list[str]:
    """OAuth connection types no page offers in a ``connection_form``.

    The product draws a standard Connection form only for connection types that do
    not sign in with OAuth: how an account signs in is the extension's to declare, and
    an authorization starts only from a page's connection_form that names the type
    (oauth_authorization._return_page_owns_intent). An OAuth type without one can never
    be connected. Types from extension.yaml and the descriptor both count.
    """
    documents: list[tuple[dict[str, Any], str]] = [(manifest, MANIFEST)]
    if DESCRIPTOR in contents:
        try:
            descriptor = yaml.safe_load(contents[DESCRIPTOR].decode("utf-8"))
        except (yaml.YAMLError, ValueError):
            descriptor = None
        if isinstance(descriptor, dict):
            documents.append((descriptor, DESCRIPTOR))
    ignored: list[str] = []
    oauth_types: dict[str, str] = {}
    offered: set[str] = set()
    for document, path in documents:
        root = _contract_root(document) or {}
        for connection_type in _contract_rows(contents, root, "connection_types", parent=path, problems=ignored):
            type_id = _text(connection_type.get("connection_type_id"))
            if type_id and _oauth_provider_id(connection_type):
                oauth_types.setdefault(type_id, path)
        for component in _page_components(document, contents, path):
            if _text(component.get("type")) == "connection_form":
                offered.update(_connection_form_types(component))
    return [
        f"OAuth connection type '{type_id}' ({path}) is offered by no connection_form on any page; "
        "Flow Steward draws no standard form for OAuth connection types, so it could never be "
        "connected: add a connection_form whose data.connection_type names it"
        for type_id, path in sorted(oauth_types.items())
        if type_id not in offered
    ]


_DATASET_HOST_ACTIONS = {
    "test_connection": "test_connection",
    "schema_introspection": "introspect_schema",
    "validate_query": "validate_query",
    "preview_query": "preview_query",
    "execute_template": "execute_template",
    "infer_output_schema": "infer_output_schema",
}


def _archive_contract_ref(
    contents: dict[str, bytes],
    ref: str,
    *,
    parent: str,
    field: str,
    problems: list[str],
) -> tuple[Any, str]:
    """Read one bundle-local ref, without filesystem or network access."""
    path = posixpath.normpath(posixpath.join(posixpath.dirname(parent), ref))
    if ref.startswith("/") or path == ".." or path.startswith("../"):
        problems.append(f"{field}: ref '{ref}' escapes the archive")
        return None, path
    if path not in contents:
        problems.append(f"{field}: ref '{ref}' is missing from the archive")
        return None, path
    if field == "action_manifest" and PurePosixPath(path).suffix.lower() not in {
        ".yaml",
        ".yml",
    }:
        problems.append(f"{field}: ref '{ref}' must use a YAML file (.yaml or .yml)")
        return None, path
    try:
        return yaml.safe_load(contents[path].decode("utf-8")), path
    except (yaml.YAMLError, ValueError):
        problems.append(f"{field}: ref '{ref}' is not valid YAML")
        return None, path


def _dataset_contract_problems(
    manifest: dict[str, Any], contents: dict[str, bytes]
) -> list[str]:
    """Keep native Dataset discovery and explicitly declared host actions usable."""
    sources = [manifest]
    if DESCRIPTOR in contents:
        try:
            descriptor = yaml.safe_load(contents[DESCRIPTOR].decode("utf-8"))
        except (yaml.YAMLError, ValueError):
            descriptor = None
        if isinstance(descriptor, dict):
            sources.append(descriptor)
    contracts = []
    for source in sources:
        contract = source.get("extension_contract_v2")
        if not isinstance(contract, dict):
            runtime = source.get("runtime")
            contract = (
                runtime.get("extension_contract_v2")
                if isinstance(runtime, dict)
                else None
            )
        if isinstance(contract, dict) and contract.get("dataset_connectors"):
            contracts.append(contract)
    if not contracts:
        return []
    problems: list[str] = []
    if "dataset_connector" not in _strings(manifest.get("features")):
        problems.append(
            "a declared dataset_connectors contract requires the dataset_connector feature"
        )
    action_ref = _text(manifest.get("action_manifest"))
    if not action_ref:
        # Core accepts an implicit empty action allowlist.
        return problems
    required: dict[str, str] = {}
    for contract in contracts:
        section = contract["dataset_connectors"]
        ref = (
            section.get("ref")
            if isinstance(section, dict) and "ref" in section
            else section
        )
        if isinstance(ref, str):
            ref = ref.strip()
            if ref.startswith("snapshot://"):
                documents = contract.get("snapshot_documents")
                key = ref[len("snapshot://") :].strip()
                if not isinstance(documents, dict) or key not in documents:
                    problems.append(
                        f"dataset_connectors: snapshot ref '{ref}' is missing"
                    )
                    continue
                section = documents[key]
            else:
                section, _ = _archive_contract_ref(
                    contents,
                    ref,
                    parent=MANIFEST,
                    field="dataset_connectors",
                    problems=problems,
                )
        if isinstance(section, dict):
            section = next(
                (
                    section[key]
                    for key in ("dataset_connectors", "connectors", "items")
                    if isinstance(section.get(key), list)
                ),
                [section],
            )
        for connector in section if isinstance(section, list) else []:
            if not isinstance(connector, dict):
                continue
            runtime_kind = (
                _text(connector.get("runtime_kind")).lower() or "local_extension"
            )
            if runtime_kind not in {"local_extension", "remote_extension"}:
                continue
            capabilities = connector.get("capabilities")
            if isinstance(capabilities, dict):
                required.update(
                    {
                        capability: action
                        for capability, action in _DATASET_HOST_ACTIONS.items()
                        if capabilities.get(capability) is True
                    }
                )
    if not required:
        return problems
    before = len(problems)
    data, action_path = _archive_contract_ref(
        contents,
        action_ref,
        parent=MANIFEST,
        field="action_manifest",
        problems=problems,
    )
    rows = data.get("actions") if isinstance(data, dict) else data
    action_ids: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and _text(row.get("ref")):
            row, _ = _archive_contract_ref(
                contents,
                _text(row["ref"]),
                parent=action_path,
                field="action_manifest",
                problems=problems,
            )
        if isinstance(row, dict):
            action_id = _text(row.get("action_id") or row.get("id"))
            if action_id:
                action_ids.add(action_id)
    if len(problems) == before and action_ids:
        problems.extend(
            f"dataset_connectors capability '{capability}' requires host action '{action}' in action_manifest"
            for capability, action in required.items()
            if action not in action_ids
        )
    return problems


def _elf_machine(blob: bytes) -> int | None:
    if len(blob) < 20 or blob[:4] != b"\x7fELF" or blob[4] != 2:
        return None
    return int.from_bytes(blob[18:20], "little" if blob[5] == 1 else "big")


_WHEEL_ARCHITECTURE = {"linux-amd64": "x86_64", "linux-arm64": "aarch64"}


def wheel_supports_target(name: str, target: str) -> bool:
    """Flow Steward's rule (native_package.wheel_supports_runtime_target): pure, or Linux for this arch."""
    filename = PurePosixPath(name).name
    if not filename.endswith(".whl"):
        return True
    platforms = filename[: -len(".whl")].rsplit("-", 1)[-1].split(".")
    arch = _WHEEL_ARCHITECTURE[target]
    return any(
        platform == "any" or (platform.startswith(("manylinux", "musllinux", "linux")) and platform.endswith(f"_{arch}"))
        for platform in platforms
    )


def _native_problems(
    files: dict[str, zipfile.ZipInfo], contents: dict[str, bytes], *, target: str
) -> list[str]:
    """What Flow Steward's native package check would refuse in a per-target archive."""
    if PACKAGE_METADATA not in contents:
        return [f"{PACKAGE_METADATA} is missing; build with `flow-steward extensions bundle --runtime-target {target}`"]
    try:
        metadata = yaml.safe_load(contents[PACKAGE_METADATA].decode("utf-8")) or {}
    except (yaml.YAMLError, ValueError):
        metadata = None
    if not isinstance(metadata, dict):
        return [f"{PACKAGE_METADATA} must be a YAML mapping"]
    problems: list[str] = []
    if _text(metadata.get("runtime_target")) != target:
        problems.append(f"{PACKAGE_METADATA} declares runtime_target '{metadata.get('runtime_target')}', not {target}")
    foreign = sorted(
        name for name in contents
        if PurePosixPath(name).parts[0] == "wheels" and not wheel_supports_target(name, target)
    )
    if foreign:
        problems.append(f"the {target} archive carries wheels for another platform: {foreign}")
    executables = [name for name, blob in contents.items() if _elf_machine(blob[:20]) is not None]
    if "native_executable" not in metadata:
        # Built per architecture for its Python wheels; it may then ship no binary.
        if executables:
            problems.append(f"{PACKAGE_METADATA} declares no native_executable but the archive carries {executables}")
        return problems
    native = metadata.get("native_executable") if isinstance(metadata.get("native_executable"), dict) else {}
    path = _text(native.get("path"))
    if PurePosixPath(path).parts[:2] != ("bin", target) or path not in contents:
        return problems + [f"{PACKAGE_METADATA}: native_executable.path must name a file in bin/{target}/"]
    if executables != [path]:
        problems.append(f"exactly one native executable may ship, the declared {path} (found {executables})")
    blob = contents[path]
    if hashlib.sha256(blob).hexdigest() != _text(native.get("sha256")).lower():
        problems.append(f"{path}: SHA-256 differs from {PACKAGE_METADATA}")
    if _elf_machine(blob) != RUNTIME_TARGETS[target]:
        problems.append(f"{path}: is not a {target} ELF64 executable")
    if not (files[path].external_attr >> 16) & 0o111:
        problems.append(f"{path}: must be executable (mode +x in the archive)")
    return problems


def _support_problems(
    manifest: dict[str, Any], contents: dict[str, bytes], entry: Entry
) -> list[str]:
    """Check the registered, rendered Support path without executing code or fetching URLs.

    Apply to new first-party artifacts only. Immutable release rechecks compare
    bytes and deliberately do not call this policy.
    """
    if entry.owner.lower() != "flow-steward":
        return []
    problems: list[str] = []
    field = "Support"

    def resolve(value: Any, parent: str) -> tuple[Any, str]:
        if (
            not isinstance(value, str)
            or not value.strip()
            or "\\" in value
            or ":" in value
            or PurePosixPath(value).suffix.lower() not in {".yaml", ".yml"}
        ):
            problems.append("Support: declare a bundle-local YAML ref")
            return None, parent
        return _archive_contract_ref(
            contents, value, parent=parent, field=field, problems=problems
        )

    ui, ui_path = resolve(manifest.get("ui_manifest"), MANIFEST)
    if not isinstance(ui, dict) or not isinstance(ui.get("pages"), list):
        problems.append("Support: ui_manifest must register pages")
        return problems
    support: list[tuple[dict[str, Any], str]] = []
    for registration in ui["pages"]:
        page, page_path = registration, ui_path
        if isinstance(registration, dict) and "ref" in registration:
            page, page_path = resolve(registration["ref"], ui_path)
        if not isinstance(page, dict):
            problems.append("Support: registered page must resolve to an object")
        elif page.get("page_id") == "support":
            support.append((page, page_path))
    if len(support) != 1:
        problems.append(
            "Support: register exactly one global page_id: support in ui_manifest.pages"
        )
        return problems
    page, page_path = support[0]
    if page.get("project_scoped") is not False:
        problems.append("Support: page must declare project_scoped: false")
    if page.get("title") != "Support":
        problems.append("Support: page must have title: Support")
    bodies: list[str] = []

    def markdown(block: Any, parent: str) -> None:
        if not isinstance(block, dict):
            problems.append("Support: component must resolve to an object")
            return
        if "ref" in block:
            block, _ = resolve(block["ref"], parent)
            if not isinstance(block, dict):
                problems.append("Support: component ref must resolve to an object")
                return
            # The host resolves this registration once; it does not follow a
            # second own ref inside the resulting component object.
            if "ref" in block:
                problems.append(
                    "Support: chained component refs are not rendered by the host"
                )
                return
        if block.get("type") == "markdown":
            text = block.get("content") or block.get("body")
            if isinstance(text, str):
                bodies.append(text)

    components = page.get("components")
    if not isinstance(components, list) or not components:
        problems.append("Support: page must declare rendered markdown components")
    else:
        for component in components:
            markdown(component, page_path)
    # Only authored markdown links become clickable in the host renderer;
    # bare URLs, code samples and image destinations cannot provide Support.
    links: set[str] = set()
    for body in bodies:
        visible: list[str] = []
        fenced = False
        for line in body.splitlines():
            if line.lstrip().startswith("```"):
                fenced = not fenced
            elif not fenced:
                visible.append(line)
        text = re.sub(r"`[^`]*`", " ", "\n".join(visible))
        links.update(re.findall(r"(?<![!\\])\[[^\]\n]+\]\((https://[^\s()]+)\)", text))
    expected = {f"{entry.repository}/issues", f"{entry.repository}/issues/new/choose"}
    if not expected.issubset(links):
        problems.append(
            "Support: rendered markdown must link to this repository's /issues and /issues/new/choose"
        )
    raw_vendor = manifest.get("vendor")
    vendor = raw_vendor if isinstance(raw_vendor, dict) else {}
    support_url = vendor.get("support_url") or manifest.get("support_url")
    if not isinstance(support_url, str) or support_url.strip() not in expected:
        problems.append(
            "Support: vendor.support_url must link to this repository's GitHub issues"
        )
    return problems


def inspect_archive(
    data: bytes,
    *,
    entry: Entry,
    version: str,
    categories: set[str],
    publishers: dict[str, str],
    target: str = "",
) -> dict[str, Any]:
    """Check one release ZIP and derive its catalog fields; raises with every problem."""
    where = f"{entry.extension_id} {version}" + (f" ({target})" if target else "")
    if len(data) > MAX_ZIP_BYTES:
        raise CatalogError(f"{where}: the archive is {len(data)} bytes; the ceiling is {MAX_ZIP_BYTES}")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise CatalogError(f"{where}: not a ZIP archive") from exc
    top = folder_name(entry.extension_id)
    problems: list[str] = []
    with archive:
        files = _archive_files(archive, top, problems, target=target)
        if MANIFEST not in files:
            problems.append(f"add {MANIFEST} at the root of the '{top}/' folder")
            raise CatalogError("\n".join(f"{where}: {problem}" for problem in problems))
        if files[MANIFEST].file_size > MAX_MANIFEST_BYTES:
            raise CatalogError(f"{where}: {MANIFEST} is larger than {MAX_MANIFEST_BYTES} bytes")
        contents = {name: archive.read(info) for name, info in files.items()}
    # A native executable is not text; scanning it for secrets is noise.
    problems.extend(
        _content_problems({n: b for n, b in contents.items() if not n.startswith("bin/")})
    )
    if target:
        problems.extend(_native_problems(files, contents, target=target))

    try:
        manifest = yaml.safe_load(contents[MANIFEST].decode("utf-8"))
    except (yaml.YAMLError, ValueError) as exc:
        raise CatalogError(f"{where}: {MANIFEST} is not valid YAML ({exc})") from exc
    if not isinstance(manifest, dict):
        raise CatalogError(f"{where}: {MANIFEST} must be a mapping")

    listing = manifest.get("listing") if isinstance(manifest.get("listing"), dict) else {}
    name = _text(manifest.get("display_name"))
    description = _text(listing.get("description")) or _text(manifest.get("description"))
    summary = _text(listing.get("summary")) or _summary(description)
    category = _text(listing.get("category"))
    declared_id = _text(manifest.get("extension_id"))
    declared_version = _text(manifest.get("version"))
    if declared_id != entry.extension_id:
        problems.append(f"{MANIFEST} declares extension_id '{declared_id}', not '{entry.extension_id}'")
    if declared_version != version:
        problems.append(f"{MANIFEST} declares version '{declared_version}' but the release tag is v{version}")
    runtime = manifest.get("runtime") if isinstance(manifest.get("runtime"), dict) else {}
    declared_contract = _text(runtime.get("contract_version"))
    if declared_contract != HOST_CONTRACT:
        problems.append(
            f"declare runtime.contract_version: {HOST_CONTRACT} in {MANIFEST} and build on "
            f"flowsteward-extension-sdk 0.4.0 or later (got '{declared_contract or 'nothing'}')"
        )
    problems.extend(_dataset_contract_problems(manifest, contents))
    problems.extend(_support_problems(manifest, contents, entry))
    if not name or name == entry.extension_id:
        problems.append("display_name must be a readable title, not the extension id")
    if len(description) < MIN_DESCRIPTION_CHARS:
        problems.append(f"description must be at least {MIN_DESCRIPTION_CHARS} characters")
    if len(summary) > MAX_SUMMARY_CHARS:
        problems.append(f"listing.summary must be at most {MAX_SUMMARY_CHARS} characters")
    if category not in categories:
        problems.append(f"set listing.category to one of: {', '.join(sorted(categories))} (got '{category}')")
    secondary = listing.get("categories", [category])
    if not _valid_categories(secondary, categories):
        problems.append("listing.categories must be a non-empty list of distinct known category ids")
    problems.extend(_descriptor_problems(contents, extension_id=entry.extension_id, version=version))
    problems.extend(_oauth_connection_form_problems(manifest, contents))
    problems.extend(icon_problems(contents.get(ICON_FILE))[0])
    if problems:
        raise CatalogError("\n".join(f"{where}: {problem}" for problem in problems))

    # No compatible_flow_steward: the manifest's runtime.compatibility.platform_min is
    # the extension host contract version, not the product version Flow Steward
    # compares this range against. The installer still enforces platform_min itself.
    return {
        "extension_id": entry.extension_id,
        "version": version,
        "name": name,
        "summary": summary,
        "description": description,
        "categories": list(dict.fromkeys([category, *secondary])),
        "capabilities": _strings(manifest.get("features")),
        "permissions_summary": sorted(_strings(manifest.get("required_scopes"))),
        "setup_summary": _text(listing.get("setup_summary")),
        "tags": _strings(listing.get("tags")),
        "publication_status": "published",
        "verification_status": verification_status(
            entry.extension_id, version, entry.repository, verified_extensions()
        ),
    }


# ---------------------------------------------------------------------------
# releases
# ---------------------------------------------------------------------------


def asset_name(extension_id: str, version: str, target: str = "") -> str:
    """The product bundler's file name: ``<id>-<version>[-<target>].zip``."""
    return f"{extension_id}-{version}-{target}.zip" if target else f"{extension_id}-{version}.zip"


def release_candidates(releases: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """(version, release) for published SemVer releases, oldest first."""
    found: dict[str, dict[str, Any]] = {}
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        version = _text(release.get("tag_name")).removeprefix("v")
        if _SEMVER.match(version):
            found.setdefault(version, release)
    return sorted(found.items(), key=lambda pair: _semver_key(pair[0]))


def fetch_release(
    entry: Entry,
    version: str,
    release: dict[str, Any],
    *,
    github: GitHub,
    categories: set[str],
    publishers: dict[str, str],
) -> dict[str, Any]:
    """Download, check and describe one release; returns its record.

    A release carries either one portable archive or one archive per runtime
    target. Per-target releases must include linux-amd64: the top-level
    ``release_zip_*`` fields name it for products that predate ``release_targets``.
    """
    assets = {_text(a.get("name")): a for a in release.get("assets") or []}
    tag = _text(release.get("tag_name"))
    portable = asset_name(entry.extension_id, version)
    targeted = {t: asset_name(entry.extension_id, version, t) for t in RUNTIME_TARGETS}
    present = [t for t, name in targeted.items() if name in assets]
    if portable in assets and present:
        raise CatalogError(f"{entry.extension_id} {version}: attach {portable} or per-target archives, not both")
    if not present and portable not in assets:
        raise CatalogError(f"{entry.extension_id} {version}: attach {portable} to the release {tag}")
    if present and DEFAULT_TARGET not in present:
        raise CatalogError(f"{entry.extension_id} {version}: per-target releases must include {targeted[DEFAULT_TARGET]}")

    artifacts: dict[str, dict[str, Any]] = {}
    item: dict[str, Any] = {}
    icon = b""
    for target in present or [""]:
        url = _text(assets[targeted[target] if target else portable].get("browser_download_url"))
        data = github.download(url, max_bytes=MAX_ZIP_BYTES)
        item = inspect_archive(
            data, entry=entry, version=version, categories=categories, publishers=publishers, target=target
        )
        if not icon or target == DEFAULT_TARGET:
            icon = bundle_icon(data, entry.extension_id)
        artifacts[target] = {
            "release_zip_url": url,
            "release_zip_bytes": len(data),
            "release_zip_sha256": hashlib.sha256(data).hexdigest(),
        }
    item.update({"repository_url": f"{entry.repository}/tree/{tag}", **artifacts[DEFAULT_TARGET if present else ""]})
    if present:
        item["release_targets"] = {t: artifacts[t] for t in sorted(artifacts)}
    return {
        "extension_id": entry.extension_id,
        "version": version,
        "repository": entry.repository,
        "tag": tag,
        "host_contract": HOST_CONTRACT,
        "icon": {
            "path": icon_path(entry.extension_id, version),
            "sha256": hashlib.sha256(icon).hexdigest(),
            "bytes": len(icon),
            "mime_type": "image/png",
            "size": icon_problems(icon)[1],
        },
        "published_at": _now(),
        "item": item,
        "_icon_bytes": icon,
    }


def record_path(extension_id: str, version: str) -> Path:
    return ROOT / RELEASES_DIR / extension_id / f"{version}.json"


def icon_path(extension_id: str, version: str) -> str:
    """Where the catalog keeps a release's icon.png, relative to the catalog root."""
    return f"{RELEASES_DIR}/{extension_id}/{version}.png"


def bundle_icon(data: bytes, extension_id: str) -> bytes:
    """The icon.png of a release ZIP that inspect_archive already accepted."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(f"{folder_name(extension_id)}/{ICON_FILE}")


def write_record(record: dict[str, Any]) -> str:
    """Write a release record, and the icon a freshly fetched record carries."""
    icon = record.pop("_icon_bytes", None)
    path = record_path(record["extension_id"], record["version"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if icon is not None:
        (ROOT / icon_path(record["extension_id"], record["version"])).write_bytes(icon)
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path.relative_to(ROOT).as_posix()


def load_records() -> dict[str, dict[str, dict[str, Any]]]:
    """extension_id -> version -> release record."""
    records: dict[str, dict[str, dict[str, Any]]] = {}
    base = ROOT / RELEASES_DIR
    for path in sorted(base.glob("*/*.json")) if base.is_dir() else []:
        record = json.loads(path.read_text(encoding="utf-8"))
        records.setdefault(record["extension_id"], {})[record["version"]] = record
    return records


def listed_record(versions: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The newest recorded release that was not withdrawn and runs on this host contract.

    A record from before the contract was recorded is an older host contract: it
    stays in releases/ as history but is never listed again.
    """
    live = [
        version
        for version, record in versions.items()
        if not record.get("withdrawn") and record.get("host_contract") == HOST_CONTRACT
    ]
    return versions[max(live, key=_semver_key)] if live else None


@dataclass
class PublishReport:
    recorded: list[str]
    withdrawn: list[str]
    problems: list[str]


def _recheck(entry: Entry, versions: dict[str, dict[str, Any]], github: GitHub, report: PublishReport) -> None:
    """Withdraw the listed release when its served bytes no longer match the record."""
    listed = listed_record(versions)
    if listed is None or listed.get("repository") != entry.repository:
        return
    item = listed["item"]
    artifacts = list((item.get("release_targets") or {}).values()) or [item]
    for artifact in artifacts:
        try:
            served = github.download(artifact["release_zip_url"], max_bytes=MAX_ZIP_BYTES)
        except (CatalogError, OSError) as exc:
            report.problems.append(f"{entry.extension_id} {listed['version']}: could not re-check ({exc})")
            return
        if hashlib.sha256(served).hexdigest() != artifact["release_zip_sha256"]:
            listed["withdrawn"] = (
                f"{artifact['release_zip_url']} changed after it was recorded ({_now()})"
            )
            report.withdrawn.append(write_record(listed))
            return


def publish(*, github: GitHub, recheck: bool = True) -> PublishReport:
    """Record every entry's new releases, and withdraw listed assets whose bytes changed.

    ``recheck=False`` only records new releases: the frequent run stays cheap, and the
    hourly run downloads every listed asset again.

    One author's broken release never blocks another's: problems are collected
    and reported, and that release is simply not recorded.
    """
    entries = load_entries()
    records = load_records()
    categories = set(_json_file(CATEGORIES_FILE, []))
    publishers = verified_publishers()
    report = PublishReport(recorded=[], withdrawn=[], problems=[])

    for entry in entries.values():
        reserved = namespace_problem(entry, publishers)
        if reserved:
            report.problems.append(f"{entry.extension_id}: {reserved}")
            continue
        known = records.get(entry.extension_id, {})
        if recheck:
            _recheck(entry, known, github, report)
        try:
            candidates = release_candidates(github.releases(entry.slug))
        except (CatalogError, OSError) as exc:
            report.problems.append(f"{entry.extension_id}: could not list releases ({exc})")
            continue
        highest = max(known, key=_semver_key) if known else ""
        new = [
            (version, release)
            for version, release in candidates
            if not highest or _semver_key(version) > _semver_key(highest)
        ]
        if not known:
            # A new entry starts from its latest release; older ones were never listed.
            new = new[-1:]
        for version, release in new:
            try:
                record = fetch_release(
                    entry, version, release, github=github, categories=categories, publishers=publishers
                )
            except (CatalogError, OSError) as exc:
                report.problems.append(str(exc))
                continue
            report.recorded.append(write_record(record))
    return report


# ---------------------------------------------------------------------------
# the index
# ---------------------------------------------------------------------------


def _index_icon(record: dict[str, Any]) -> dict[str, Any]:
    """The index's icon object: the catalog's copy, pinned to the commit that added it."""
    icon = record.get("icon")
    if not isinstance(icon, dict) or not _text(icon.get("path")):
        raise CatalogError(f"{record['extension_id']} {record['version']}: the release record has no icon")
    path = _text(icon["path"])
    return {
        "url": f"https://raw.githubusercontent.com/{_repository()}/{_last_commit(path)}/{path}",
        "sha256": icon["sha256"],
        "bytes": icon["bytes"],
        "mime_type": icon["mime_type"],
        "size": icon["size"],
    }


def build_index() -> dict[str, Any]:
    """The newest recorded, not withdrawn release of each extension.

    An extension whose entry was removed stays listed as ``deprecated``, so
    existing installs still see where they came from.
    """
    entries = load_entries()
    records = load_records()
    corrections = category_overrides()
    tested = verified_extensions()
    items: list[dict[str, Any]] = []
    newest = ""
    for extension_id, versions in records.items():
        listed = listed_record(versions)
        if listed is None:
            continue
        item = dict(listed["item"])
        entry = entries.get(extension_id)
        # Project current curation over old owner-derived fields; never rewrite
        # immutable records or let their previous badge silently re-promote them.
        identity_matches = (
            listed.get("extension_id") == item.get("extension_id") == extension_id
            and listed.get("version") == item.get("version")
            and listed.get("tag") == f"v{listed.get('version')}"
            and item.get("repository_url")
            == f"{listed.get('repository')}/tree/{listed.get('tag')}"
            and (entry is None or entry.repository == listed.get("repository"))
        )
        item["verification_status"] = (
            verification_status(
                extension_id, listed["version"], listed.get("repository", ""), tested
            )
            if identity_matches
            else "unverified"
        )
        correction = corrections.get(extension_id)
        if correction and correction["repository_url"] == item.get("repository_url"):
            item["categories"] = list(correction["categories"])
        item["icon"] = _index_icon(listed)
        if entry is None:
            item["publication_status"] = "deprecated"
        # When the extension first entered the catalog, and when this release did.
        item["added_at"] = min(str(record.get("published_at") or "") for record in versions.values())
        item["updated_at"] = str(listed.get("published_at") or "")
        items.append(item)
        newest = max(newest, listed["published_at"])
    if len(items) > MAX_ITEMS:
        raise CatalogError(f"the catalog would carry {len(items)} items; the ceiling is {MAX_ITEMS}")
    items.sort(key=lambda item: (item["name"].lower(), item["extension_id"]))
    digest = hashlib.sha256(json.dumps(items, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8]
    published = newest or "1970-01-01T00:00:00Z"
    return {
        "schema_version": SCHEMA_VERSION,
        "catalog_revision": f"{published[:10]}.{digest}",
        "published_at": published,
        "items": items,
        "category_labels": category_labels(),
    }


def category_labels() -> dict[str, str]:
    """categories.json: category id -> the name to show; the workflow catalog keeps a copy."""
    raw = _json_file(CATEGORIES_FILE, {})
    if not isinstance(raw, dict) or not all(
        isinstance(key, str) and isinstance(value, str) and value.strip() for key, value in raw.items()
    ):
        raise CatalogError("categories.json must map each category id to the name to show")
    return {key: value.strip() for key, value in raw.items()}


def _valid_categories(value: Any, known: set[str]) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(category, str) and category in known for category in value)
        and len(set(value)) == len(value)
    )


def category_overrides() -> dict[str, Any]:
    """Maintainer discovery corrections, pinned to one immutable source release.

    Never alter release records, capabilities, permissions or artifact integrity.
    Future releases derive their categories from their own manifests again.
    """
    raw = _json_file(CATEGORY_OVERRIDES_FILE, {})
    known = set(category_labels())
    if not isinstance(raw, dict):
        raise CatalogError(f"{CATEGORY_OVERRIDES_FILE} must map extension ids to corrections")
    for extension_id, correction in raw.items():
        if (
            not isinstance(extension_id, str)
            or not _EXTENSION_ID.fullmatch(extension_id)
            or not isinstance(correction, dict)
            or set(correction) != {"repository_url", "categories", "reason"}
            or not _valid_categories(correction.get("categories"), known)
            or not isinstance(correction.get("reason"), str)
            or not correction["reason"].strip()
        ):
            raise CatalogError(f"{CATEGORY_OVERRIDES_FILE}: invalid correction for {extension_id}")
        url = correction.get("repository_url")
        repository, _, version = url.rpartition("/tree/v") if isinstance(url, str) else ("", "", "")
        if not _SEMVER.fullmatch(version):
            raise CatalogError(f"{CATEGORY_OVERRIDES_FILE}: {extension_id} must name a source release tag")
        try:
            parse_entry(extension_id, f"repository: {repository}\n")
        except CatalogError as exc:
            raise CatalogError(f"{CATEGORY_OVERRIDES_FILE}: {extension_id}: {exc}") from exc
    return raw


def render(index: dict[str, Any]) -> str:
    text = json.dumps(index, indent=2, ensure_ascii=False) + "\n"
    if len(text.encode("utf-8")) > MAX_INDEX_BYTES:
        raise CatalogError(f"index.json would exceed {MAX_INDEX_BYTES} bytes")
    return text


# ---------------------------------------------------------------------------
# pull requests
# ---------------------------------------------------------------------------


def changed_paths(base: str) -> list[tuple[str, str]]:
    """(status, path) of every file a pull request changes."""
    out = _git("diff", "--name-status", "--no-renames", f"{base}...HEAD")
    pairs: list[tuple[str, str]] = []
    for line in out.splitlines():
        if line.strip():
            status, path = line.split("\t", 1)
            pairs.append((status, path))
    return pairs


def _check_new_entry(entry: Entry, *, submitter: str, github: GitHub, categories: set[str], publishers: dict[str, str]) -> str:
    """Why a new entry cannot be listed; empty when it can."""
    reserved = namespace_problem(entry, publishers)
    if reserved:
        return reserved
    if not can_submit(entry, submitter, github):
        return (
            f"@{submitter} does not own {entry.repository}; submit from the owner's account "
            "or as a public member of the owning organization"
        )
    candidates = release_candidates(github.releases(entry.slug))
    if not candidates:
        return (
            f"{entry.repository} has no release yet; publish tag v<version> "
            f"with {asset_name(entry.extension_id, '<version>')}"
        )
    version, release = candidates[-1]
    fetch_release(entry, version, release, github=github, categories=categories, publishers=publishers)
    return ""


def check_pull_request(*, base: str, submitter: str, github: GitHub) -> list[str]:
    """Problems with a pull request; empty means it can be merged."""
    try:
        entries = load_entries()
    except CatalogError as exc:
        return [str(exc)]
    publishers = verified_publishers()
    categories = set(_json_file(CATEGORIES_FILE, []))
    problems: list[str] = []
    for status, path in changed_paths(base):
        if path == INDEX_FILE or path.startswith(f"{RELEASES_DIR}/"):
            problems.append(f"{path}: written by the publish job; do not edit it")
            continue
        entry = entries.get(PurePosixPath(path).stem) if path.startswith(f"{ENTRIES_DIR}/") else None
        if entry is None or status == "D":
            continue
        if status == "M":
            before = parse_entry(entry.extension_id, _git("show", f"{base}:{path}"))
            if before.repository != entry.repository:
                problems.append(f"{path}: moving a listed extension to another repository needs a maintainer")
            continue
        try:
            problem = _check_new_entry(
                entry, submitter=submitter, github=github, categories=categories, publishers=publishers
            )
        except (CatalogError, OSError) as exc:
            problem = str(exc)
        if problem:
            problems.append(f"{path}: {problem}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="validate a pull request")
    mode.add_argument("--publish", action="store_true", help="record new releases, then write the index")
    parser.add_argument(
        "--skip-recheck",
        action="store_true",
        help="with --publish: record new releases without downloading the listed ones again",
    )
    parser.add_argument(
        "--records-only",
        action="store_true",
        help="with --publish: record new releases and icons but do not write the index "
        "(the publish job commits them first, so the index pins each icon to its commit)",
    )
    parser.add_argument("--base", help="git ref the pull request targets")
    parser.add_argument("--submitter", help="GitHub login that opened the pull request")
    args = parser.parse_args(argv)
    github = GitHubApi()
    try:
        if args.check:
            if not args.base or not args.submitter:
                parser.error("--check needs --base and --submitter")
            problems = check_pull_request(base=args.base, submitter=args.submitter, github=github)
            if problems:
                raise CatalogError("\n".join(problems))
            print("Catalog OK.")
            return 0
        if args.publish:
            report = publish(github=github, recheck=not args.skip_recheck)
            for path in report.recorded:
                print(f"Recorded {path}")
            for path in report.withdrawn:
                print(f"Withdrew {path}")
            for problem in report.problems:
                print(f"::warning::{problem}")
            if args.records_only:
                return 0
        text = render(build_index())
    except CatalogError as exc:
        print(f"Catalog check failed:\n{exc}", file=sys.stderr)
        return 1
    (ROOT / INDEX_FILE).write_text(text, encoding="utf-8")
    print(f"Wrote {INDEX_FILE} with {len(json.loads(text)['items'])} extensions.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
