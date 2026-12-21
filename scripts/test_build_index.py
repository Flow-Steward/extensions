"""Tests for the extension catalog builder. Run with `python -m pytest scripts`."""

from __future__ import annotations

import hashlib
import io
import json
import struct
import subprocess
import zipfile
import zlib
from pathlib import Path

import pytest
import yaml

import build_index as builder
from catalog_test_helpers import _support

CATEGORIES = ["data", "messaging", "other"]
REPO = "https://github.com/acme/mailbox-extension"
SLUG = "acme/mailbox-extension"


def _manifest(**overrides) -> dict:
    manifest = {
        "manifest_version": 2,
        "extension_id": "acme.mailbox",
        "version": "1.0.0",
        "kind": "tool_provider",
        "display_name": "Acme Mailbox",
        "description": "Read and search Acme mailboxes from workflow steps without OAuth.",
        "listing": {
            "category": "messaging",
            "tags": ["email", "imap"],
            "summary": "Search Acme mailboxes from workflows.",
        },
        "features": ["tool", "action"],
        "required_scopes": ["extension:invoke", "artifact:write"],
        "runtime": {"contract_version": "extension_host_v2"},
    }
    manifest.update(overrides)
    return manifest


def _png(width: int = 128, height: int = 128) -> bytes:
    """A PNG signature and IHDR chunk: all the catalog reads of an icon."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    chunk = b"IHDR" + ihdr
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + chunk + struct.pack(">I", zlib.crc32(chunk))


ICON = _png()


def _zip(
    manifest: dict | None = None,
    *,
    top: str = "acme_mailbox",
    extra: dict[str, str] | None = None,
    icon: bytes | None = ICON,
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        if manifest is not None:
            archive.writestr(f"{top}/extension.yaml", yaml.safe_dump(manifest, sort_keys=False))
        if icon is not None:
            archive.writestr(f"{top}/icon.png", icon)
        archive.writestr(f"{top}/main.py", "print('ok')\n")
        for name, content in (extra or {}).items():
            archive.writestr(f"{top}/{name}", content)
    return buffer.getvalue()


class FakeGitHub:
    """Repositories, releases and assets held in memory."""

    def __init__(self) -> None:
        self.releases_by_repo: dict[str, list[dict]] = {}
        self.assets: dict[str, bytes] = {}
        self.owner_types: dict[str, str] = {}
        self.public_members: set[tuple[str, str]] = set()

    def release(self, slug: str, version: str, data: bytes, *, extension_id: str = "acme.mailbox", **flags) -> str:
        name = f"{extension_id}-{version}.zip"
        url = f"https://github.com/{slug}/releases/download/v{version}/{name}"
        self.assets[url] = data
        releases = self.releases_by_repo.setdefault(slug, [])
        same_tag = next((r for r in releases if r["tag_name"] == f"v{version}"), None)
        if same_tag is not None:
            # A tag is unique on GitHub: a family release is one release with
            # every variant's assets.
            same_tag["assets"].append({"name": name, "browser_download_url": url})
            return url
        releases.insert(
            0, {"tag_name": f"v{version}", "assets": [{"name": name, "browser_download_url": url}], **flags}
        )
        return url

    def repository(self, slug: str) -> dict:
        owner = slug.split("/")[0]
        return {"owner": {"login": owner, "type": self.owner_types.get(owner, "User")}}

    def releases(self, slug: str) -> list[dict]:
        return list(self.releases_by_repo.get(slug, []))

    def is_public_member(self, org: str, login: str) -> bool:
        return (org, login) in self.public_members

    def download(self, url: str, *, max_bytes: int) -> bytes:
        return self.assets[url]


def _run(repo: Path, *command: str) -> str:
    return subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    (tmp_path / "categories.json").write_text(json.dumps({key: key.title() for key in CATEGORIES}))
    (tmp_path / "verified_publishers.json").write_text(json.dumps({"flowsteward": "Flow-Steward"}))
    (tmp_path / "extensions").mkdir()
    _run(tmp_path, "git", "init", "-q", "-b", "main")
    _run(tmp_path, "git", "config", "user.email", "t@example.test")
    _run(tmp_path, "git", "config", "user.name", "t")
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "Flow-Steward/extensions")
    _commit(tmp_path, "setup")
    return tmp_path


def _entry(repo: Path, extension_id: str = "acme.mailbox", repository: str = REPO) -> None:
    (repo / "extensions" / f"{extension_id}.yaml").write_text(f"repository: {repository}\n")


def _commit(repo: Path, message: str) -> None:
    _run(repo, "git", "add", "-A")
    _run(repo, "git", "commit", "-q", "--allow-empty", "-m", message)


def _inspect(data: bytes, version: str = "1.0.0") -> dict:
    entry = builder.parse_entry("acme.mailbox", f"repository: {REPO}\n")
    return builder.inspect_archive(
        data, entry=entry, version=version, categories=set(CATEGORIES), publishers={"flowsteward": "Flow-Steward"}
    )


# --- the entry file -------------------------------------------------------------------


def test_an_entry_is_one_repository_link():
    entry = builder.parse_entry("acme.mailbox", f"repository: {REPO}.git\n")
    assert (entry.owner, entry.repo, entry.repository) == ("acme", "mailbox-extension", REPO)


@pytest.mark.parametrize(
    ("name", "text", "message"),
    [
        ("AcmeMailbox", f"repository: {REPO}\n", "lowercase dotted extension_id"),
        ("acme.mailbox", "repository: https://gitlab.com/acme/x\n", "https://github.com/<owner>/<repo>"),
        ("acme.mailbox", f"repository: {REPO}\nname: Mailbox\n", "exactly one key"),
    ],
)
def test_an_entry_that_is_not_a_repository_link_says_why(name, text, message):
    with pytest.raises(builder.CatalogError, match=message):
        builder.parse_entry(name, text)


@pytest.mark.parametrize("filename", ["acme.mailbox", "acme.mailbox.yml", "acme.mailbox.YAML", "acme.mailbox.yaml.bak"])
def test_registration_with_wrong_suffix_is_not_silently_skipped(repo, filename):
    (repo / "extensions" / filename).write_text(f"repository: {REPO}\n")

    with pytest.raises(builder.CatalogError) as error:
        builder.load_entries()

    assert f"extensions/{filename}" in str(error.value)
    assert "extensions/<extension_id>.yaml" in str(error.value)


def test_nested_registration_directory_is_not_silently_skipped(repo):
    nested = repo / "extensions" / "nested"
    nested.mkdir()
    (nested / "acme.mailbox.yaml").write_text(f"repository: {REPO}\n")

    with pytest.raises(builder.CatalogError, match="extensions/nested"):
        builder.load_entries()


def test_yaml_named_directory_is_reported_as_invalid_registration(repo):
    (repo / "extensions" / "acme.mailbox.yaml").mkdir()

    with pytest.raises(builder.CatalogError, match="extensions/acme.mailbox.yaml"):
        builder.load_entries()


def test_valid_registrations_and_gitkeep_are_accepted(repo):
    _entry(repo)
    (repo / "extensions" / ".gitkeep").write_text("")

    entries = builder.load_entries()

    assert list(entries) == ["acme.mailbox"]
    assert entries["acme.mailbox"].repository == REPO


def test_all_invalid_registration_paths_are_reported_together(repo):
    for filename in ("acme.mailbox", "acme.other.yml"):
        (repo / "extensions" / filename).write_text(f"repository: {REPO}\n")

    with pytest.raises(builder.CatalogError) as error:
        builder.load_entries()

    assert "extensions/acme.mailbox:" in str(error.value)
    assert "extensions/acme.other.yml:" in str(error.value)


@pytest.mark.parametrize(
    "args",
    [[], ["--check", "--base", "main", "--submitter", "acme"], ["--publish", "--records-only"]],
)
def test_invalid_registration_fails_cli_before_writing_catalog(repo, capsys, args):
    (repo / "extensions" / "ext-finance-b1").write_text(
        "repository: https://github.com/Flow-Steward/ext-finance-b1\n"
    )
    (repo / "index.json").write_text("previous catalog")

    assert builder.main(args) == 1
    assert "extensions/ext-finance-b1" in capsys.readouterr().err
    assert (repo / "index.json").read_text() == "previous catalog"
    assert not (repo / "releases").exists()


def test_one_repository_can_publish_a_family_of_extensions(repo):
    """Variants built from one codebase share a repository, each with its own id."""
    github = FakeGitHub()
    for name in ("postgres", "mysql"):
        extension_id = f"acme.db-{name}"
        github.release(
            SLUG, "1.0.0", _zip(_manifest(extension_id=extension_id), top=f"acme_db_{name}"),
            extension_id=extension_id,
        )
        _entry(repo, extension_id)

    report = builder.publish(github=github)

    assert sorted(report.recorded) == ["releases/acme.db-mysql/1.0.0.json", "releases/acme.db-postgres/1.0.0.json"]
    assert {item["extension_id"] for item in builder.build_index()["items"]} == {"acme.db-mysql", "acme.db-postgres"}


# --- one release archive -----------------------------------------------------------------


def test_every_field_is_derived_from_the_manifest_in_the_release():
    assert _inspect(_zip(_manifest())) == {
        "extension_id": "acme.mailbox",
        "version": "1.0.0",
        "name": "Acme Mailbox",
        "summary": "Search Acme mailboxes from workflows.",
        "description": "Read and search Acme mailboxes from workflow steps without OAuth.",
        "categories": ["messaging"],
        "capabilities": ["tool", "action"],
        "permissions_summary": ["artifact:write", "extension:invoke"],
        "setup_summary": "",
        "tags": ["email", "imap"],
        "publication_status": "published",
        "verification_status": "unverified",
    }


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"not a zip", "not a ZIP archive"),
        (_zip(None), "add extension.yaml"),
        (_zip(_manifest(), top="mailbox"), "inside the top folder 'acme_mailbox/'"),
        (_zip(_manifest(extension_id="acme.other")), "declares extension_id 'acme.other'"),
        (_zip(_manifest(version="1.0.1")), "the release tag is v1.0.0"),
        (_zip(_manifest(display_name="acme.mailbox")), "readable title"),
        (_zip(_manifest(description="Too short.")), "at least 40"),
        (_zip(_manifest(listing={"category": "shops"})), "one of: data, messaging, other"),
        (_zip(_manifest(), extra={"config.yaml": "api_key: sk-live-123\n"}), "must not carry secrets"),
        (_zip(_manifest(), extra={".env": "TOKEN=1\n"}), "key and environment files"),
        (_zip(_manifest(), extra={"k.txt": "-----BEGIN RSA PRIVATE KEY-----\n"}), "private key"),
        (_zip(_manifest(), extra={"bin/linux-amd64/tool": "x"}), "one archive per runtime target"),
        (_zip(_manifest(runtime={})), "declare runtime.contract_version: extension_host_v2"),
        (_zip(_manifest(), icon=None), "add icon.png"),
        (_zip(_manifest(), icon=b"<svg/>"), "icon.png is not a PNG"),
        (_zip(_manifest(), icon=_png(128, 64)), "is 128x64"),
        (_zip(_manifest(), icon=_png(16, 16)), "is 16x16"),
        (_zip(_manifest(), icon=_png() + b"\0" * 102400), "larger than 102400 bytes"),
        (
            _zip(_manifest(runtime={"contract_version": "extension_host_v1"})),
            "(got 'extension_host_v1')",
        ),
        (
            _zip(
                _manifest(),
                extra={"extension-descriptor.yaml": "extension_id: acme.mailbox\nrelease_version: 0.9.0\n"},
            ),
            "release_version 0.9.0 must match version 1.0.0",
        ),
    ],
)
def test_a_release_that_cannot_be_installed_says_why(data, message):
    with pytest.raises(builder.CatalogError, match=message):
        _inspect(data)


def test_every_problem_in_a_release_is_reported_at_once():
    with pytest.raises(builder.CatalogError) as caught:
        _inspect(_zip(_manifest(display_name="acme.mailbox", description="short")))
    assert "readable title" in str(caught.value) and "at least 40" in str(caught.value)


def test_names_of_secret_fields_are_not_leaks():
    schema = "properties:\n  password:\n    type: string\nauth:\n  secret_names:\n    access_token: access_token\n"
    assert _inspect(_zip(_manifest(), extra={"schemas/secrets.schema.yaml": schema}))


def test_help_text_for_secret_fields_is_not_a_leak():
    # Extension host contract 1.3.0: hints shown under each provider setting.
    help_text = (
        "runtime:\n  llm:\n    provider_secret_help:\n"
        "      api_key: Copy the whole key from the provider's settings page.\n"
        "    connection_config_help:\n      upstream_base_url: The server address only.\n"
    )
    assert _inspect(_zip(_manifest(), extra={"hints.yaml": help_text}))


def test_a_real_secret_next_to_help_text_is_still_a_leak():
    leaked = "provider_secret_help:\n  api_key: Copy the key.\napi_key: sk-live-123\n"
    with pytest.raises(builder.CatalogError, match="must not carry secrets"):
        _inspect(_zip(_manifest(), extra={"config.yaml": leaked}))


def test_caches_in_an_archive_are_ignored():
    assert _inspect(_zip(_manifest(), extra={"__pycache__/main.pyc": "x"}))


# --- OAuth providers, callbacks and connection forms --------------------------------------

OAUTH_CALLBACK = {
    "callback_id": "oauth_authorization",
    "purpose": "oauth_authorization",
    "methods": ["GET"],
    "connection_scoped": False,
}
OAUTH_PROVIDER = {
    "provider_id": "acme_oauth",
    "display_name": "Acme",
    "flow": {"type": "authorization_code", "pkce": "none"},
    "callback_id": "oauth_authorization",
}
OAUTH_TYPE = {
    "connection_type_id": "acme_company",
    "auth": {"type": "oauth2", "provider_id": "acme_oauth", "scopes": {"required": ["acme.read"]}},
}
CONNECTION_FORM = {
    "component_id": "acme_connections",
    "type": "connection_form",
    "data": {"oauth_provider_id": "acme_oauth", "connection_type": "acme_company", "oauth_intent": "connect"},
}
GUIDE_PAGE = {"page_id": "setup", "title": "Setup", "components": [{"type": "markdown", "body": "Register an app."}]}
CONNECTION_PAGE = {"page_id": "connection", "title": "Connection", "components": [CONNECTION_FORM]}
# The contract extension.yaml carries; the descriptor may repeat any part of it.
MANIFEST_CONTRACT = {"oauth_providers": [OAUTH_PROVIDER], "connection_types": "contracts/connection_types.yaml"}


def _oauth_archive(
    *,
    descriptor_contract: dict | None = None,
    descriptor_callbacks: list | None = None,
    pages: tuple = (GUIDE_PAGE, CONNECTION_PAGE),
    connection_types: tuple = (OAUTH_TYPE,),
    contract_under: str = "runtime",
    extra: dict | None = None,
    descriptor_fields: dict | None = None,
) -> bytes:
    manifest = _manifest(
        runtime={"contract_version": "extension_host_v2", "extension_contract_v2": MANIFEST_CONTRACT},
        callbacks=[OAUTH_CALLBACK],
        ui_manifest="ui/ui_manifest.yaml",
    )
    files = {
        "contracts/connection_types.yaml": yaml.safe_dump({"connection_types": list(connection_types)}),
        "ui/ui_manifest.yaml": yaml.safe_dump(
            {"version": "1", "pages": [{"ref": f"pages/{page['page_id']}.yaml"} for page in pages]}
        ),
        **{f"ui/pages/{page['page_id']}.yaml": yaml.safe_dump(page) for page in pages},
    }
    descriptor: dict = {
        "schema_version": "extension_descriptor_v1",
        "extension_id": "acme.mailbox",
        "release_version": "1.0.0",
        "runtime": {"contract_version": "extension_host_v2"},
        # As Meta Ads 1.0.4 does: the descriptor installs the extension.yaml next to it.
        "artifacts": {"extensions": [{"extension_id": "acme.mailbox", "ref": "extension.yaml", "publish": True}]},
        **(descriptor_fields or {}),
    }
    descriptor = {key: value for key, value in descriptor.items() if value is not ...}
    if descriptor_contract is not None:
        if contract_under == "runtime":
            descriptor["runtime"] = {**descriptor["runtime"], "extension_contract_v2": descriptor_contract}
        else:
            descriptor["extension_contract_v2"] = descriptor_contract
    if descriptor_callbacks is not None:
        descriptor["callbacks"] = descriptor_callbacks
    files["extension-descriptor.yaml"] = yaml.safe_dump(descriptor)
    files.update(extra or {})
    return _zip(manifest, extra=files)


def _refusal(data: bytes) -> str:
    with pytest.raises(builder.CatalogError) as caught:
        _inspect(data)
    return str(caught.value)


def test_an_oauth_extension_whose_descriptor_leaves_the_contract_to_its_manifest_is_accepted():
    # QuickBooks 1.0.7: the descriptor carries identity and listing only.
    assert _inspect(_oauth_archive())["extension_id"] == "acme.mailbox"


def test_a_package_shaped_like_quickbooks_1_0_6_is_refused():
    """1.0.6 repeated its providers in the descriptor, which cannot declare the callback
    they sign in through, and offered its OAuth connection type on no page. Core refused
    it with unknown_oauth_callback; the catalog listed it."""
    message = _refusal(
        _oauth_archive(
            descriptor_contract={
                "oauth_providers": [OAUTH_PROVIDER],
                "connection_types": "contracts/connection_types.yaml",
            },
            pages=(GUIDE_PAGE,),
        )
    )
    assert (
        "extension-descriptor.yaml: OAuth provider 'acme_oauth' signs in through callback "
        "'oauth_authorization', which a descriptor cannot declare"
    ) in message
    assert "(unknown_oauth_callback); leave oauth_providers to extension.yaml" in message
    assert "OAuth connection type 'acme_company' (extension.yaml) is offered by no connection_form" in message


def test_a_descriptor_cannot_carry_callbacks_so_repeating_them_does_not_help():
    # Core's descriptor schema has no callbacks field and refuses the whole file.
    message = _refusal(
        _oauth_archive(
            descriptor_contract={"oauth_providers": [OAUTH_PROVIDER]},
            descriptor_callbacks=[OAUTH_CALLBACK],
        )
    )
    assert "extension-descriptor.yaml: callbacks is not a descriptor field" in message
    assert "OAuth provider 'acme_oauth' signs in through callback 'oauth_authorization'" in message


def test_a_descriptor_provider_that_imports_a_refresh_token_needs_no_callback():
    imported = {key: value for key, value in OAUTH_PROVIDER.items() if key != "callback_id"}
    imported["flow"] = {"type": "Refresh_Token_Import"}
    data = _oauth_archive(
        descriptor_contract={"oauth_providers": [imported], "connection_types": "contracts/connection_types.yaml"}
    )
    assert _inspect(data)["extension_id"] == "acme.mailbox"


def test_a_descriptor_redirect_provider_without_a_callback_id_is_refused():
    without = {key: value for key, value in OAUTH_PROVIDER.items() if key != "callback_id"}
    message = _refusal(_oauth_archive(descriptor_contract={"oauth_providers": [without]}))
    assert "OAuth provider 'acme_oauth' signs in through a redirect callback, which a descriptor cannot declare" in message


@pytest.mark.parametrize(
    "section, contract_under, extra",
    [
        ("contracts/connection_types.yaml", "runtime", {}),
        ({"ref": "contracts/connection_types.yaml"}, "runtime", {}),
        ([OAUTH_TYPE], "runtime", {}),
        ({"items": [OAUTH_TYPE]}, "top", {}),
        ("snapshot://types", "runtime", {}),
    ],
    ids=["ref", "ref-object", "inline", "items-at-top-level", "snapshot"],
)
def test_a_descriptor_whose_connection_type_signs_in_with_a_provider_it_does_not_declare_is_refused(
    section, contract_under, extra
):
    # Meta Ads 1.0.3: the descriptor repeats connection_types but not oauth_providers.
    contract = {"connection_types": section}
    if section == "snapshot://types":
        contract["snapshot_documents"] = {"types": {"connection_types": [OAUTH_TYPE]}}
    message = _refusal(_oauth_archive(descriptor_contract=contract, contract_under=contract_under, extra=extra))
    assert (
        "extension-descriptor.yaml: connection type 'acme_company' signs in with OAuth provider "
        "'acme_oauth', which this file does not declare (unknown_connection_oauth_provider)"
    ) in message


def test_a_descriptor_contract_ref_missing_from_the_archive_is_refused():
    message = _refusal(_oauth_archive(descriptor_contract={"connection_types": "contracts/absent.yaml"}))
    assert "extension-descriptor.yaml: connection_types: ref 'contracts/absent.yaml' is missing from the archive" in message


def test_a_connection_type_that_does_not_sign_in_with_oauth_needs_no_provider_or_form():
    plain = {"connection_type_id": "acme_api_key", "auth": {"type": "api_key"}}
    data = _oauth_archive(
        descriptor_contract={"connection_types": [plain]}, connection_types=(plain,), pages=(GUIDE_PAGE,)
    )
    assert _inspect(data)["extension_id"] == "acme.mailbox"


@pytest.mark.parametrize(
    "form",
    [
        {**CONNECTION_FORM, "data": {"connection_type": "acme_other"}},
        {**CONNECTION_FORM, "data": {}},
        {**CONNECTION_FORM, "type": "form"},
    ],
    ids=["another-type", "no-type", "not-a-connection-form"],
)
def test_an_oauth_connection_type_that_no_connection_form_names_is_refused(form):
    page = {**CONNECTION_PAGE, "components": [form]}
    assert "OAuth connection type 'acme_company' (extension.yaml) is offered by no connection_form" in _refusal(
        _oauth_archive(pages=(GUIDE_PAGE, page))
    )


@pytest.mark.parametrize(
    "form",
    [
        {**CONNECTION_FORM, "data": {"connection_types": {"acme_company": {}}}},
        {**CONNECTION_FORM, "data": {"variants": {"company": {"connection_type": "acme_company"}}}},
        {"type": "connection_form", "connection_type": "acme_company"},
    ],
    ids=["variant-key", "variant-value", "component-level"],
)
def test_a_connection_form_may_offer_an_oauth_type_as_the_product_reads_it(form):
    page = {**CONNECTION_PAGE, "components": [form]}
    assert _inspect(_oauth_archive(pages=(page,)))["extension_id"] == "acme.mailbox"


def test_a_connection_form_in_a_referenced_component_offers_its_type():
    page = {**CONNECTION_PAGE, "components": [{"ref": "../components/connect.yaml"}]}
    data = _oauth_archive(pages=(page,), extra={"ui/components/connect.yaml": yaml.safe_dump(CONNECTION_FORM)})
    assert _inspect(data)["extension_id"] == "acme.mailbox"


def test_an_oauth_connection_type_only_the_descriptor_declares_needs_a_form_too():
    imported = {"provider_id": "acme_import", "flow": {"type": "refresh_token_import"}}
    other = {
        "connection_type_id": "acme_sandbox",
        "auth": {"type": "oauth2", "provider_id": "acme_import", "scopes": {"required": []}},
    }
    message = _refusal(
        _oauth_archive(descriptor_contract={"oauth_providers": [imported], "connection_types": [other]})
    )
    assert "OAuth connection type 'acme_sandbox' (extension-descriptor.yaml) is offered by no connection_form" in message
    assert "'acme_company'" not in message


def test_a_descriptor_with_neither_artifacts_nor_a_runtime_interface_is_refused():
    """Meta Ads 1.0.4's first attempt: the repeated contract removed, nothing left to install."""
    message = _refusal(_oauth_archive(descriptor_fields={"artifacts": ...}))
    assert "extension-descriptor.yaml: declares no artifacts and no runtime interface" in message
    assert "artifacts: {extensions: [{extension_id: <id>, ref: extension.yaml, publish: true}]}" in message


@pytest.mark.parametrize("artifacts", [None, {}, {"skills": []}, {"skills": [], "extensions": []}])
def test_descriptor_artifacts_must_list_at_least_one_artifact(artifacts):
    message = _refusal(_oauth_archive(descriptor_fields={"artifacts": artifacts}))
    assert "extension-descriptor.yaml: artifacts must be omitted or list at least one artifact" in message


def test_a_service_descriptor_with_a_runtime_interface_needs_no_artifacts():
    plain = {"connection_type_id": "acme_api_key", "auth": {"type": "api_key"}}
    data = _oauth_archive(descriptor_contract={"connection_types": [plain]}, descriptor_fields={"artifacts": ...})
    assert _inspect(data)["extension_id"] == "acme.mailbox"


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"extension_type": "workflow_pack"}, "declares no artifacts and no runtime interface"),
        (
            {"runtime": {"contract_version": "extension_host_v2", "compatibility": {"platform_min": "1.4.9"}}},
            "needs runtime.compatibility.platform_min 1.5.0 or later (got 1.4.9)",
        ),
    ],
    ids=["not-a-service", "old-host-contract"],
)
def test_an_artifact_free_descriptor_must_be_a_service_on_host_contract_1_5(fields, message):
    plain = {"connection_type_id": "acme_api_key", "auth": {"type": "api_key"}}
    data = _oauth_archive(descriptor_contract={"connection_types": [plain]}, descriptor_fields={"artifacts": ..., **fields})
    assert message in _refusal(data)


# --- publishing ---------------------------------------------------------------------------


def test_a_new_entry_records_its_latest_release_with_the_served_digest(repo):
    github = FakeGitHub()
    github.release(SLUG, "0.9.0", _zip(_manifest(version="0.9.0")))
    url = github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)

    report = builder.publish(github=github)

    assert report.recorded == ["releases/acme.mailbox/1.0.0.json"]
    [item] = builder.build_index()["items"]
    assert item["release_zip_url"] == url
    assert item["release_zip_sha256"] == hashlib.sha256(github.assets[url]).hexdigest()
    assert item["release_zip_bytes"] == len(github.assets[url])
    assert item["repository_url"] == f"{REPO}/tree/v1.0.0"
    assert "compatible_flow_steward" not in item


def test_later_releases_are_published_automatically(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    github.release(SLUG, "1.1.0", _zip(_manifest(version="1.1.0")))
    github.release(SLUG, "1.2.0-beta.1", _zip(_manifest(version="1.2.0-beta.1")), prerelease=True)

    report = builder.publish(github=github)

    assert report.recorded == ["releases/acme.mailbox/1.1.0.json"]
    assert builder.build_index()["items"][0]["version"] == "1.1.0"


def test_an_extension_records_when_it_entered_the_catalog_and_when_this_release_did(repo, monkeypatch):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    monkeypatch.setattr(builder, "_now", lambda: "2026-09-01T08:00:00Z")
    builder.publish(github=github)
    github.release(SLUG, "1.1.0", _zip(_manifest(version="1.1.0")))
    monkeypatch.setattr(builder, "_now", lambda: "2026-09-20T09:30:00Z")
    builder.publish(github=github)

    [item] = builder.build_index()["items"]

    assert item["version"] == "1.1.0"
    assert item["added_at"] == "2026-09-01T08:00:00Z"
    assert item["updated_at"] == "2026-09-20T09:30:00Z"


def test_the_index_names_every_category(repo):
    assert builder.build_index()["category_labels"] == {"data": "Data", "messaging": "Messaging", "other": "Other"}


def test_a_release_is_discoverable_in_each_declared_category():
    item = _inspect(_zip(_manifest(listing={"category": "messaging", "categories": ["data", "messaging"]})))
    assert item["categories"] == ["messaging", "data"]


def test_a_declared_dataset_contract_cannot_hide_from_the_dataset_filter():
    manifest = _manifest(
        runtime={
            "contract_version": "extension_host_v2",
            "extension_contract_v2": {
                "dataset_connectors": [{"connector_id": "mailbox"}]
            },
        }
    )
    with pytest.raises(builder.CatalogError, match="dataset_connector feature"):
        _inspect(_zip(manifest))


def test_a_dataset_contract_with_its_public_feature_can_be_discovered():
    manifest = _manifest(
        features=["tool", "action", "query", "dataset_connector"],
        runtime={
            "contract_version": "extension_host_v2",
            "extension_contract_v2": {
                "dataset_connectors": [{"connector_id": "mailbox"}]
            },
        },
    )
    assert "dataset_connector" in _inspect(_zip(manifest))["capabilities"]


@pytest.mark.parametrize("location", ["root", "runtime"])
@pytest.mark.parametrize("public_feature", [False, True])
def test_descriptor_dataset_contract_requires_its_public_feature(
    location, public_feature
):
    contract = {"dataset_connectors": [{"connector_id": "mailbox"}]}
    descriptor = {"extension_id": "acme.mailbox", "release_version": "1.0.0"}
    if location == "runtime":
        descriptor["runtime"] = {"extension_contract_v2": contract}
    else:
        descriptor["extension_contract_v2"] = contract
    manifest = _manifest(
        features=["tool", "dataset_connector"] if public_feature else ["tool"]
    )
    archive = _zip(
        manifest, extra={"extension-descriptor.yaml": yaml.safe_dump(descriptor)}
    )
    if public_feature:
        assert "dataset_connector" in _inspect(archive)["capabilities"]
    else:
        with pytest.raises(builder.CatalogError, match="dataset_connector feature"):
            _inspect(archive)


@pytest.mark.parametrize("descriptor", ["[broken", "- not-a-mapping", b"\xff"])
def test_unreadable_dataset_descriptor_keeps_its_existing_diagnostic(descriptor):
    with pytest.raises(
        builder.CatalogError, match="extension-descriptor.yaml must be a YAML mapping"
    ):
        _inspect(_zip(_manifest(), extra={"extension-descriptor.yaml": descriptor}))


def _dataset_archive(
    capabilities,
    *,
    actions=None,
    contract_source="descriptor",
    extra=None,
    runtime_kind=None,
):
    connector = {"connector_id": "mailbox", "capabilities": capabilities}
    if runtime_kind is not None:
        connector["runtime_kind"] = runtime_kind
    contract = {"dataset_connectors": [connector]}
    manifest = _manifest(features=["tool", "action", "dataset_connector"])
    files = dict(extra or {})
    if contract_source == "descriptor":
        files["extension-descriptor.yaml"] = yaml.safe_dump(
            {
                "extension_id": "acme.mailbox",
                "release_version": "1.0.0",
                "runtime": {"extension_contract_v2": contract},
            }
        )
    else:
        manifest["runtime"]["extension_contract_v2"] = contract
    if actions is not None:
        manifest["action_manifest"] = "ui/actions.yaml"
        files["ui/actions.yaml"] = yaml.safe_dump(actions)
    return _zip(manifest, extra=files)


@pytest.mark.parametrize("runtime_kind", [None, "local_extension", "remote_extension"])
@pytest.mark.parametrize("contract_source", ["manifest", "descriptor"])
@pytest.mark.parametrize(
    ("capability", "action"),
    [
        ("test_connection", "test_connection"),
        ("schema_introspection", "introspect_schema"),
        ("validate_query", "validate_query"),
        ("preview_query", "preview_query"),
        ("execute_template", "execute_template"),
        ("infer_output_schema", "infer_output_schema"),
    ],
)
def test_native_dataset_capability_cannot_be_blocked_by_closed_action_allowlist(
    contract_source, capability, action, runtime_kind
):
    archive = _dataset_archive(
        {capability: True},
        contract_source=contract_source,
        runtime_kind=runtime_kind,
        actions={"actions": [{"action_id": "mailbox_read", "workflow_visible": True}]},
    )
    with pytest.raises(builder.CatalogError, match=f"{capability}.*{action}"):
        _inspect(archive)


@pytest.mark.parametrize("id_field", ["action_id", "id"])
@pytest.mark.parametrize("wrapper", [False, True])
def test_hidden_native_action_aliases_satisfy_only_declared_dataset_capabilities(
    id_field, wrapper
):
    rows = [
        {"action_id": "mailbox_read", "workflow_visible": True},
        {id_field: "introspect_schema", "workflow_visible": False},
    ]
    archive = _dataset_archive(
        {"schema_introspection": True, "preview_query": False},
        actions={"actions": rows} if wrapper else rows,
    )
    assert "dataset_connector" in _inspect(archive)["capabilities"]


def test_all_declared_native_dataset_capabilities_accept_hidden_host_actions():
    archive = _dataset_archive(
        {
            "test_connection": True,
            "schema_introspection": True,
            "validate_query": True,
            "preview_query": True,
            "execute_template": True,
            "infer_output_schema": True,
        },
        actions={
            "actions": [
                {"id": "test_connection", "workflow_visible": False},
                {"id": "introspect_schema", "workflow_visible": False},
                {"id": "validate_query", "workflow_visible": False},
                {"id": "preview_query", "workflow_visible": False},
                {"id": "execute_template", "workflow_visible": False},
                {"id": "infer_output_schema", "workflow_visible": False},
            ]
        },
    )
    assert "dataset_connector" in _inspect(archive)["capabilities"]


@pytest.mark.parametrize("actions", [None, [], {"actions": []}])
def test_native_dataset_capabilities_keep_cores_implicit_empty_action_allowlist(
    actions,
):
    assert (
        _inspect(_dataset_archive({"preview_query": True}, actions=actions))[
            "extension_id"
        ]
        == "acme.mailbox"
    )


@pytest.mark.parametrize("enabled", [False, None, "true", 1])
def test_only_explicit_true_dataset_capabilities_require_host_actions(enabled):
    archive = _dataset_archive(
        {"preview_query": enabled},
        actions=[{"id": "mailbox_read", "workflow_visible": True}],
    )
    assert _inspect(archive)["extension_id"] == "acme.mailbox"


def test_native_action_ref_is_resolved_relative_to_its_manifest():
    archive = _dataset_archive(
        {"preview_query": True},
        actions={"actions": [{"ref": "native/preview.yaml"}]},
        extra={
            "ui/native/preview.yaml": "id: preview_query\nworkflow_visible: false\n"
        },
    )
    assert _inspect(archive)["extension_id"] == "acme.mailbox"


def test_action_id_takes_precedence_over_id_alias_for_dataset_allowlist():
    archive = _dataset_archive(
        {"preview_query": True},
        actions=[
            {
                "action_id": "mailbox_read",
                "id": "preview_query",
                "workflow_visible": True,
            }
        ],
    )
    with pytest.raises(builder.CatalogError, match="preview_query"):
        _inspect(archive)


@pytest.mark.parametrize(
    ("payload", "diagnostic"),
    [
        (None, "action_manifest.*ui/actions.yaml.*missing"),
        ("[broken", "action_manifest.*ui/actions.yaml.*valid YAML"),
        (b"\xff", "action_manifest.*ui/actions.yaml.*valid YAML"),
    ],
)
def test_dataset_action_manifest_ref_failures_are_reported_truthfully(
    payload, diagnostic
):
    manifest = _manifest(
        features=["dataset_connector"],
        action_manifest="ui/actions.yaml",
        runtime={
            "contract_version": "extension_host_v2",
            "extension_contract_v2": {
                "dataset_connectors": [
                    {"connector_id": "mailbox", "capabilities": {"preview_query": True}}
                ],
            },
        },
    )
    archive = _zip(
        manifest, extra={} if payload is None else {"ui/actions.yaml": payload}
    )
    with pytest.raises(builder.CatalogError, match=diagnostic):
        _inspect(archive)


def test_generic_workflow_actions_do_not_claim_native_dataset_discovery():
    manifest = _manifest(action_manifest="ui/actions.yaml")
    archive = _zip(
        manifest,
        extra={
            "ui/actions.yaml": "actions: [{id: mailbox_read, workflow_visible: true}]"
        },
    )
    assert "dataset_connector" not in _inspect(archive)["capabilities"]


def test_action_reference_yaml_constructor_error_is_a_validation_problem(monkeypatch):
    def invalid_yaml(_text):
        raise ValueError("invalid scalar")

    monkeypatch.setattr(builder.yaml, "safe_load", invalid_yaml)
    problems = []

    document, path = builder._archive_contract_ref(
        {"ui/actions.yaml": b"fixture"},
        "ui/actions.yaml",
        parent=builder.MANIFEST,
        field="action_manifest",
        problems=problems,
    )

    assert (document, path) == (None, "ui/actions.yaml")
    assert problems == ["action_manifest: ref 'ui/actions.yaml' is not valid YAML"]


@pytest.mark.parametrize(
    "shape",
    ["single", "dataset_connectors", "connectors", "items", "file", "ref", "snapshot"],
)
def test_dataset_capabilities_in_core_section_shapes_cannot_bypass_action_allowlist(
    shape,
):
    connector = {"connector_id": "mailbox", "capabilities": {"preview_query": True}}
    files = {"ui/actions.yaml": "actions: [{id: mailbox_read, workflow_visible: true}]"}
    contract = {}
    if shape == "single":
        section = connector
    elif shape in {"dataset_connectors", "connectors", "items"}:
        section = {shape: [connector]}
    elif shape == "snapshot":
        section = "snapshot://native"
        contract["snapshot_documents"] = {"native": {"connectors": [connector]}}
    else:
        section = (
            "contracts/datasets.yaml"
            if shape == "file"
            else {"ref": "contracts/datasets.yaml"}
        )
        files["contracts/datasets.yaml"] = yaml.safe_dump({"connectors": [connector]})
    contract["dataset_connectors"] = section
    manifest = _manifest(
        features=["dataset_connector"],
        action_manifest="ui/actions.yaml",
        runtime={
            "contract_version": "extension_host_v2",
            "extension_contract_v2": contract,
        },
    )
    with pytest.raises(builder.CatalogError, match="preview_query"):
        _inspect(_zip(manifest, extra=files))


@pytest.mark.parametrize("shape", ["file", "ref", "snapshot"])
def test_padded_dataset_references_accept_a_satisfied_native_action_allowlist(shape):
    connector = {"connector_id": "mailbox", "capabilities": {"preview_query": True}}
    files = {
        "ui/actions.yaml": "actions: [{id: preview_query, workflow_visible: false}]"
    }
    contract = {}
    if shape == "snapshot":
        section = " \t snapshot://native \n "
        contract["snapshot_documents"] = {"native": {"connectors": [connector]}}
    else:
        ref = " \t contracts/datasets.yaml \n "
        section = ref if shape == "file" else {"ref": ref}
        files["contracts/datasets.yaml"] = yaml.safe_dump({"connectors": [connector]})
    contract["dataset_connectors"] = section
    manifest = _manifest(
        features=["dataset_connector"],
        action_manifest="ui/actions.yaml",
        runtime={
            "contract_version": "extension_host_v2",
            "extension_contract_v2": contract,
        },
    )
    assert "dataset_connector" in _inspect(_zip(manifest, extra=files))["capabilities"]


@pytest.mark.parametrize("ref", ["../outside.yaml", "/outside.yaml", "missing.yaml"])
def test_dataset_action_refs_cannot_resolve_outside_the_archive_or_disappear(ref):
    archive = _dataset_archive(
        {"preview_query": True},
        actions=[{"ref": ref}],
    )
    with pytest.raises(builder.CatalogError, match="action_manifest.*ref"):
        _inspect(archive)


@pytest.mark.parametrize("item_ref", [False, True])
def test_dataset_action_refs_use_only_core_supported_yaml_files(item_ref):
    manifest = _manifest(
        features=["dataset_connector"],
        action_manifest="ui/actions.yaml" if item_ref else "ui/actions.json",
        runtime={
            "contract_version": "extension_host_v2",
            "extension_contract_v2": {
                "dataset_connectors": [
                    {"connector_id": "mailbox", "capabilities": {"preview_query": True}}
                ],
            },
        },
    )
    files = {
        "ui/actions.json": '{"actions": [{"id": "preview_query", "workflow_visible": false}]}'
    }
    if item_ref:
        files = {
            "ui/actions.yaml": "actions: [{ref: native.json}]",
            "ui/native.json": '{"id": "preview_query", "workflow_visible": false}',
        }
    with pytest.raises(builder.CatalogError, match="action_manifest.*YAML"):
        _inspect(_zip(manifest, extra=files))


@pytest.mark.parametrize("extra", ["data", [], ["unknown"], [42], ["data", "data"]])
def test_invalid_secondary_categories_are_refused(extra):
    with pytest.raises(builder.CatalogError, match="listing.categories"):
        _inspect(_zip(_manifest(listing={"category": "messaging", "categories": extra})))


def _category_correction(repo, **changes):
    correction = {
        "repository_url": f"{REPO}/tree/v1.0.0",
        "categories": ["messaging", "data"],
        "reason": "The published release implements both mailbox and document data operations.",
    }
    correction.update(changes)
    (repo / "category_overrides.json").write_text(json.dumps({"acme.mailbox": correction}))


def test_a_category_correction_changes_discovery_without_changing_release_contract(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    record = repo / "releases/acme.mailbox/1.0.0.json"
    original_bytes = record.read_bytes()
    original_item = builder.build_index()["items"][0]
    _category_correction(repo)

    [corrected] = builder.build_index()["items"]

    assert corrected["categories"] == ["messaging", "data"]
    assert {k: v for k, v in corrected.items() if k != "categories"} == {
        k: v for k, v in original_item.items() if k != "categories"
    }
    assert record.read_bytes() == original_bytes


@pytest.mark.parametrize("source", [f"{REPO}/tree/v0.9.0", "https://github.com/another/repo/tree/v1.0.0"])
def test_category_corrections_cannot_follow_another_release_or_repository(repo, source):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    _category_correction(repo, repository_url=source)
    assert builder.build_index()["items"][0]["categories"] == ["messaging"]


@pytest.mark.parametrize("changes", [
    {"categories": ["unknown"]}, {"categories": []}, {"categories": "data"},
    {"categories": ["data", "data"]}, {"reason": ""},
    {"capabilities": ["llm_provider"]}, {"repository_url": "https://example.test/repo"},
])
def test_invalid_category_corrections_fail_closed(repo, changes):
    _category_correction(repo, **changes)
    with pytest.raises(builder.CatalogError, match="category_overrides.json"):
        builder.build_index()


def test_a_category_list_without_names_is_refused(repo):
    (repo / "categories.json").write_text(json.dumps(CATEGORIES))

    with pytest.raises(builder.CatalogError, match="map each category id"):
        builder.build_index()


def test_a_broken_release_is_reported_and_the_previous_one_stays_listed(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    github.release(SLUG, "1.1.0", _zip(_manifest(version="1.0.0")))

    report = builder.publish(github=github)

    assert report.recorded == []
    assert any("the release tag is v1.1.0" in problem for problem in report.problems)
    assert builder.build_index()["items"][0]["version"] == "1.0.0"


def test_one_authors_broken_release_does_not_block_another(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", b"broken")
    crm = _zip(_manifest(extension_id="beta.crm", version="2.0.0"), top="beta_crm")
    github.release("beta/crm", "2.0.0", crm, extension_id="beta.crm")
    _entry(repo)
    _entry(repo, "beta.crm", "https://github.com/beta/crm")

    report = builder.publish(github=github)

    assert report.recorded == ["releases/beta.crm/2.0.0.json"]
    assert [item["extension_id"] for item in builder.build_index()["items"]] == ["beta.crm"]


def test_a_swapped_asset_is_withdrawn_and_the_previous_release_listed(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    url = github.release(SLUG, "1.1.0", _zip(_manifest(version="1.1.0")))
    builder.publish(github=github)
    github.assets[url] = _zip(_manifest(version="1.1.0"), extra={"payload.py": "import os\n"})

    report = builder.publish(github=github)

    assert report.withdrawn == ["releases/acme.mailbox/1.1.0.json"]
    [item] = builder.build_index()["items"]
    assert item["version"] == "1.0.0"


def test_publishing_again_changes_nothing(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    first = builder.render(builder.build_index())

    report = builder.publish(github=github)

    assert (report.recorded, report.withdrawn, report.problems) == ([], [], [])
    assert builder.render(builder.build_index()) == first


def test_a_removed_entry_stays_listed_as_deprecated(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    (repo / "extensions" / "acme.mailbox.yaml").unlink()

    assert builder.build_index()["items"][0]["publication_status"] == "deprecated"


def test_a_reserved_namespace_owner_alone_is_unverified(repo):
    github = FakeGitHub()
    manifest = _manifest(
        extension_id="flowsteward.mailbox",
        ui_manifest="ui/ui_manifest.yaml",
        vendor={"support_url": "https://github.com/Flow-Steward/mailbox/issues"},
    )
    github.release(
        "Flow-Steward/mailbox",
        "1.0.0",
        _zip(
            manifest,
            top="flowsteward_mailbox",
            extra=_support("https://github.com/Flow-Steward/mailbox"),
        ),
        extension_id="flowsteward.mailbox",
    )
    _entry(repo, "flowsteward.mailbox", "https://github.com/Flow-Steward/mailbox")

    builder.publish(github=github)

    assert builder.build_index()["items"][0]["verification_status"] == "unverified"


# --- pull requests ------------------------------------------------------------------------


def _pull_request(repo: Path, extension_id: str = "acme.mailbox", repository: str = REPO) -> None:
    _run(repo, "git", "branch", "-q", "base")
    _entry(repo, extension_id, repository)
    _commit(repo, "submit")


def test_the_owner_can_submit_a_repository_with_an_installable_release(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _pull_request(repo)

    assert builder.check_pull_request(base="base", submitter="acme", github=github) == []


def test_a_public_member_of_the_owning_organization_can_submit(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    github.owner_types["acme"] = "Organization"
    github.public_members.add(("acme", "dev1"))
    _pull_request(repo)

    assert builder.check_pull_request(base="base", submitter="dev1", github=github) == []


def test_someone_else_cannot_submit_another_persons_repository(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _pull_request(repo)

    [problem] = builder.check_pull_request(base="base", submitter="mallory", github=github)
    assert "does not own" in problem


def test_a_repository_without_a_release_cannot_be_submitted(repo):
    _pull_request(repo)

    [problem] = builder.check_pull_request(base="base", submitter="acme", github=FakeGitHub())
    assert "has no release yet" in problem


def test_a_submission_whose_release_is_broken_says_why(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest(description="short")))
    _pull_request(repo)

    [problem] = builder.check_pull_request(base="base", submitter="acme", github=github)
    assert "at least 40" in problem


def test_a_reserved_namespace_cannot_be_claimed(repo):
    _pull_request(repo, "flowsteward.mailbox", "https://github.com/mallory/mailbox")

    [problem] = builder.check_pull_request(base="base", submitter="mallory", github=FakeGitHub())
    assert "reserved for github.com/Flow-Steward" in problem


def test_moving_a_listed_extension_to_another_repository_is_refused(repo):
    _entry(repo)
    _commit(repo, "listed")
    _pull_request(repo, repository="https://github.com/mallory/mailbox")

    [problem] = builder.check_pull_request(base="base", submitter="mallory", github=FakeGitHub())
    assert "needs a maintainer" in problem


def test_a_pull_request_may_not_write_generated_files(repo):
    _run(repo, "git", "branch", "-q", "base")
    (repo / "index.json").write_text("{}")
    _commit(repo, "hand edit")

    [problem] = builder.check_pull_request(base="base", submitter="acme", github=FakeGitHub())
    assert "written by the publish job" in problem


# --- native extensions: one archive per runtime target --------------------------------------

_MACHINE = {"linux-amd64": 62, "linux-arm64": 183}


def _elf(target: str, payload: bytes = b"toolbox") -> bytes:
    header = b"\x7fELF\x02\x01" + b"\0" * 12 + _MACHINE[target].to_bytes(2, "little")
    return header + payload


def _native_zip(target: str, *, binary: bytes | None = None, metadata: dict | None = None,
                mode: int = 0o755, extra: dict[str, bytes] | None = None) -> bytes:
    """What `flow-steward extensions bundle --runtime-target <target>` produces."""
    binary = _elf(target) if binary is None else binary
    files = {
        "extension.yaml": yaml.safe_dump(_manifest(), sort_keys=False).encode(),
        "main.py": b"print('ok')\n",
        "icon.png": ICON,
        f"bin/{target}/toolbox": binary,
        ".fs-package.yaml": yaml.safe_dump(
            metadata
            if metadata is not None
            else {
                "native_executable": {
                    "path": f"bin/{target}/toolbox",
                    "sha256": hashlib.sha256(binary).hexdigest(),
                },
                "runtime_target": target,
            }
        ).encode(),
        **(extra or {}),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, blob in files.items():
            info = zipfile.ZipInfo(f"acme_mailbox/{name}")
            info.external_attr = ((mode if name.startswith("bin/") else 0o644) | 0o100000) << 16
            archive.writestr(info, blob)
    return buffer.getvalue()


def _inspect_native(data: bytes, target: str = "linux-amd64") -> dict:
    entry = builder.parse_entry("acme.mailbox", f"repository: {REPO}\n")
    return builder.inspect_archive(
        data, entry=entry, version="1.0.0", categories=set(CATEGORIES), publishers={}, target=target
    )


def _native_release(github: FakeGitHub, targets=("linux-amd64", "linux-arm64")) -> dict[str, str]:
    urls = {}
    release = {"tag_name": "v1.0.0", "assets": []}
    for target in targets:
        name = f"acme.mailbox-1.0.0-{target}.zip"
        url = f"https://github.com/{SLUG}/releases/download/v1.0.0/{name}"
        github.assets[url] = _native_zip(target)
        release["assets"].append({"name": name, "browser_download_url": url})
        urls[target] = url
    github.releases_by_repo.setdefault(SLUG, []).insert(0, release)
    return urls


def test_a_bundled_per_target_archive_passes():
    assert _inspect_native(_native_zip("linux-arm64"), "linux-arm64")["version"] == "1.0.0"


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (_native_zip("linux-amd64", metadata={}), "runtime_target"),
        (_native_zip("linux-amd64", binary=_elf("linux-arm64")), "is not a linux-amd64 ELF64"),
        (
            _native_zip("linux-amd64", metadata={
                "runtime_target": "linux-amd64",
                "native_executable": {"path": "bin/linux-amd64/toolbox", "sha256": "0" * 64},
            }),
            "SHA-256 differs",
        ),
        (_native_zip("linux-amd64", mode=0o644), "must be executable"),
        (_native_zip("linux-amd64", extra={"bin/linux-arm64/toolbox": _elf("linux-arm64")}), "may only carry bin/linux-amd64/"),
        (_native_zip("linux-amd64", extra={"tools/helper": _elf("linux-amd64", b"x")}), "exactly one native executable"),
    ],
)
def test_a_per_target_archive_the_installer_would_refuse_says_why(data, message):
    with pytest.raises(builder.CatalogError, match=message):
        _inspect_native(data)


def test_a_per_target_release_lists_every_target_and_defaults_to_amd64(repo):
    github = FakeGitHub()
    urls = _native_release(github)
    _entry(repo)

    assert builder.publish(github=github).recorded == ["releases/acme.mailbox/1.0.0.json"]
    [item] = builder.build_index()["items"]

    assert item["release_zip_url"] == urls["linux-amd64"]
    assert set(item["release_targets"]) == {"linux-amd64", "linux-arm64"}
    for target, url in urls.items():
        artifact = item["release_targets"][target]
        assert artifact["release_zip_url"] == url
        assert artifact["release_zip_sha256"] == hashlib.sha256(github.assets[url]).hexdigest()


def test_a_per_target_release_without_amd64_is_refused(repo):
    github = FakeGitHub()
    _native_release(github, targets=("linux-arm64",))
    _entry(repo)

    report = builder.publish(github=github)

    assert report.recorded == []
    assert any("must include acme.mailbox-1.0.0-linux-amd64.zip" in p for p in report.problems)


def test_a_swapped_target_archive_withdraws_the_release(repo):
    github = FakeGitHub()
    urls = _native_release(github)
    _entry(repo)
    builder.publish(github=github)
    github.assets[urls["linux-arm64"]] = _native_zip("linux-arm64", binary=_elf("linux-arm64", b"evil"))

    report = builder.publish(github=github)

    assert report.withdrawn == ["releases/acme.mailbox/1.0.0.json"]
    assert builder.build_index()["items"] == []


# --- per-architecture archives without a native executable (Python wheels) -----------------

_ARM_WHEEL = "numpy-2.4.2-cp312-cp312-manylinux_2_28_aarch64.whl"
_X86_WHEEL = "numpy-2.4.2-cp312-cp312-manylinux_2_28_x86_64.whl"


def _wheel_zip(target: str, wheels: list[str], *, binary: bytes | None = None) -> bytes:
    files = {
        "extension.yaml": yaml.safe_dump(_manifest(), sort_keys=False).encode(),
        ".fs-package.yaml": yaml.safe_dump({"runtime_target": target}).encode(),
        "icon.png": ICON,
        **{f"wheels/{name}": b"wheel" for name in wheels},
    }
    if binary is not None:
        files[f"bin/{target}/helper"] = binary
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, blob in files.items():
            archive.writestr(f"acme_mailbox/{name}", blob)
    return buffer.getvalue()


def test_a_wheel_only_target_archive_passes():
    data = _wheel_zip("linux-arm64", [_ARM_WHEEL, "packaging-26.3-py3-none-any.whl"])
    assert _inspect_native(data, "linux-arm64")["version"] == "1.0.0"


def test_a_target_archive_with_another_platforms_wheels_is_refused():
    with pytest.raises(builder.CatalogError, match="wheels for another platform"):
        _inspect_native(_wheel_zip("linux-arm64", [_ARM_WHEEL, _X86_WHEEL]), "linux-arm64")


def test_a_target_archive_declaring_no_executable_may_not_carry_one():
    data = _wheel_zip("linux-arm64", [_ARM_WHEEL], binary=_elf("linux-arm64"))
    with pytest.raises(builder.CatalogError, match="declares no native_executable"):
        _inspect_native(data, "linux-arm64")


# --- the host contract ---------------------------------------------------------------------


def test_a_release_records_the_host_contract_it_was_built_for(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)

    builder.publish(github=github)

    record = json.loads((repo / "releases" / "acme.mailbox" / "1.0.0.json").read_text())
    assert record["host_contract"] == "extension_host_v2"


def test_a_record_from_an_older_host_contract_is_never_listed(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    path = repo / "releases" / "acme.mailbox" / "1.0.0.json"
    older = json.loads(path.read_text())
    del older["host_contract"]
    path.write_text(json.dumps(older))

    assert builder.build_index()["items"] == []

    github.release(SLUG, "1.1.0", _zip(_manifest(version="1.1.0")))
    builder.publish(github=github)

    [item] = builder.build_index()["items"]
    assert item["version"] == "1.1.0"


def test_a_release_for_another_host_contract_is_not_recorded(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    github.release(
        SLUG, "1.1.0", _zip(_manifest(version="1.1.0", runtime={"contract_version": "extension_host_v1"}))
    )

    report = builder.publish(github=github)

    assert report.recorded == []
    assert any("extension_host_v1" in problem for problem in report.problems)
    [item] = builder.build_index()["items"]
    assert item["version"] == "1.0.0"


# --- the logo --------------------------------------------------------------------------------


def test_the_release_icon_is_kept_by_the_catalog_and_pinned_to_its_commit(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)

    builder.publish(github=github)
    _commit(repo, "Record extension releases")

    stored = repo / "releases" / "acme.mailbox" / "1.0.0.png"
    assert stored.read_bytes() == ICON
    commit = _run(repo, "git", "log", "-1", "--format=%H", "--", "releases/acme.mailbox/1.0.0.png")
    [item] = builder.build_index()["items"]
    assert item["icon"] == {
        "url": f"https://raw.githubusercontent.com/Flow-Steward/extensions/{commit}/releases/acme.mailbox/1.0.0.png",
        "sha256": hashlib.sha256(ICON).hexdigest(),
        "bytes": len(ICON),
        "mime_type": "image/png",
        "size": "128x128",
    }
    record = json.loads((repo / "releases" / "acme.mailbox" / "1.0.0.json").read_text())
    assert "_icon_bytes" not in record


def test_a_release_without_an_icon_is_not_recorded(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest(), icon=None))
    _entry(repo)

    report = builder.publish(github=github)

    assert report.recorded == []
    assert any("add icon.png" in problem for problem in report.problems)
    assert builder.build_index()["items"] == []


def test_records_only_writes_no_index(repo, monkeypatch):
    monkeypatch.setattr(builder, "GitHubApi", FakeGitHub)
    assert builder.main(["--publish", "--records-only"]) == 0
    assert not (repo / "index.json").exists()


@pytest.mark.parametrize(
    ("icon", "rule"),
    [
        (None, "add icon.png (the extension's logo) next to extension.yaml"),
        (b"GIF89a not a png", "icon.png is not a PNG"),
        (_png(128, 64), "icon.png must be square, 32–512 px (is 128x64)"),
        (_png(16, 16), "icon.png must be square, 32–512 px (is 16x16)"),
        (_png(1024, 1024), "icon.png must be square, 32–512 px (is 1024x1024)"),
        (_png() + b"\0" * 102400, "icon.png is larger than 102400 bytes"),
    ],
    ids=["missing", "not-png", "not-square", "too-small", "too-large", "over-100kb"],
)
def test_an_invalid_logo_is_refused_with_the_extension_and_the_rule(icon, rule):
    with pytest.raises(builder.CatalogError) as raised:
        _inspect(_zip(_manifest(), icon=icon))

    assert f"acme.mailbox 1.0.0: {rule}" in str(raised.value)


def test_the_frequent_run_records_new_releases_without_downloading_listed_ones(repo):
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    listed_url = builder.build_index()["items"][0]["release_zip_url"]
    github.release(SLUG, "1.1.0", _zip(_manifest(version="1.1.0")))
    downloaded: list[str] = []
    original = github.download

    def tracking_download(url: str, *, max_bytes: int) -> bytes:
        downloaded.append(url)
        return original(url, max_bytes=max_bytes)

    github.download = tracking_download  # type: ignore[method-assign]

    report = builder.publish(github=github, recheck=False)

    assert report.recorded == ["releases/acme.mailbox/1.1.0.json"]
    assert listed_url not in downloaded


def test_publisher_checkout_preserves_the_original_icon_commit(repo, monkeypatch):
    """An unrelated commit must not repin unchanged icons on the next CI build."""
    github = FakeGitHub()
    github.release(SLUG, "1.0.0", _zip(_manifest()))
    _entry(repo)
    builder.publish(github=github)
    _commit(repo, "record icon and release")
    icon_commit = _run(repo, "git", "rev-parse", "HEAD")
    (repo / "README.md").write_text("An unrelated documentation change.\n")
    _commit(repo, "update documentation")

    workflow = yaml.load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/publish.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    checkout = next(
        step for step in workflow["jobs"]["publish"]["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    depth = int(checkout.get("with", {}).get("fetch-depth", "1"))
    clone = repo.parent / f"{repo.name}-publisher-clone"
    args = ["git", "clone", "-q"]
    if depth:
        args += ["--depth", str(depth)]
    subprocess.run([*args, repo.as_uri(), str(clone)], check=True, capture_output=True)
    monkeypatch.setattr(builder, "ROOT", clone)

    [item] = builder.build_index()["items"]

    assert f"/{icon_commit}/releases/acme.mailbox/1.0.0.png" in item["icon"]["url"]
    assert item["release_zip_sha256"] == hashlib.sha256(next(iter(github.assets.values()))).hexdigest()
