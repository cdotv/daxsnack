"""Strict metadata and template rendering for the public source export."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
METADATA_PATH = ROOT / "public_scaffold" / "public_metadata.toml"

REQUIRED_METADATA = {
    "project_name",
    "project_title",
    "project_summary",
    "example_site_url",
    "example_contact_email",
    "example_owner_name",
    "provider_setting",
    "provider_example",
    "copyright_notice",
    "source_project_name",
    "source_project_url",
    "source_author",
}
SOURCE_IDENTITY_METADATA = {
    "copyright_notice",
    "source_project_name",
    "source_project_url",
    "source_author",
}
_PLACEHOLDER = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")
_FORBIDDEN_IDENTITY = re.compile(r"christopher\s+vogt", re.IGNORECASE)


class PublicMetadataError(RuntimeError):
    """Raised when public metadata or one of its templates is unsafe."""


def load_public_metadata(path: Path = METADATA_PATH) -> dict[str, str]:
    try:
        with path.open("rb") as metadata_file:
            document = tomllib.load(metadata_file)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PublicMetadataError(f"Cannot read public metadata: {exc}") from exc

    metadata = document.get("public")
    if not isinstance(metadata, dict) or set(metadata) != REQUIRED_METADATA:
        raise PublicMetadataError(
            "Public metadata must contain exactly the reviewed field set."
        )
    for key, value in metadata.items():
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            raise PublicMetadataError(f"Invalid public metadata value: {key}")
        if key not in SOURCE_IDENTITY_METADATA and _FORBIDDEN_IDENTITY.search(value):
            raise PublicMetadataError(f"Private identity is forbidden in: {key}")
    if not metadata["example_site_url"].startswith("https://example."):
        raise PublicMetadataError("The public site URL must use an example domain.")
    if not metadata["example_contact_email"].endswith("@example.com"):
        raise PublicMetadataError("The public contact must use example.com.")
    source_url = urlsplit(metadata["source_project_url"])
    if (
        source_url.scheme != "https"
        or source_url.hostname != f"{metadata['source_project_name']}.com"
        or source_url.path not in {"", "/"}
        or source_url.query
        or source_url.fragment
    ):
        raise PublicMetadataError("The source project URL is inconsistent.")
    if not re.fullmatch(r"[A-Z][A-Z0-9_]+", metadata["provider_setting"]):
        raise PublicMetadataError("The provider setting must be an environment name.")
    return dict(metadata)


def render_public_template(content: bytes, *, path: str) -> bytes:
    """Render a reviewed UTF-8 template with the strict public metadata table."""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PublicMetadataError(f"Public template is not UTF-8: {path}") from exc

    metadata = load_public_metadata()
    used = set(_PLACEHOLDER.findall(text))
    unknown = sorted(used - set(metadata))
    if unknown:
        raise PublicMetadataError(
            f"Unknown public template fields in {path}: {unknown}"
        )
    if not used:
        raise PublicMetadataError(f"Public template has no metadata fields: {path}")

    rendered = _PLACEHOLDER.sub(lambda match: metadata[match.group(1)], text)
    if "{{" in rendered or "}}" in rendered:
        raise PublicMetadataError(f"Unresolved public template syntax in {path}")
    identity_templates = {
        "public_scaffold/NOTICE.tmpl",
        "public_scaffold/README.md.tmpl",
    }
    if path not in identity_templates and _FORBIDDEN_IDENTITY.search(rendered):
        raise PublicMetadataError(f"Private identity appeared after rendering: {path}")
    return rendered.encode("utf-8")


def materialize_public_content(entry: dict, content: bytes) -> bytes:
    if entry.get("template") is True:
        return render_public_template(content, path=entry["path"])
    if "sha256" in entry:
        return content
    from tools.public_transforms import transform

    return transform(entry["path"], content)
