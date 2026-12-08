"""The browser assets commons ships, as a dependency a page can serve."""

from __future__ import annotations

import importlib.resources
from importlib.metadata import version as distribution_version
from pathlib import Path

from htmltools import HTMLDependency
from packaging.version import Version

from .._icons import set_asset_base_url

__all__ = ["asset_base_url", "commons_chat_dependency", "commons_share_dependency"]

_SUBDIR = "www/commons-chat"


def _asset_dir() -> Path:
    return Path(str(importlib.resources.files("commons"))) / _SUBDIR


def _asset_version() -> str:
    """Asset version used for caching so browsers invalidate when assets are updated."""
    stamp = max(p.stat().st_mtime_ns for p in _asset_dir().rglob("*") if p.is_file())
    base = Version(distribution_version("commons")).base_version
    return f"{base}.{stamp}"


def commons_chat_dependency() -> HTMLDependency:
    """The dependency serving the chat script, stylesheet and icons."""
    dep = HTMLDependency(
        name="commons-chat",
        version=_asset_version(),
        source={"package": "commons", "subdir": _SUBDIR},
        script=[{"src": "commons-chat.js"}, {"src": "commons-artifact.js"}],
        stylesheet=[{"href": "commons-chat.css"}, {"href": "commons-artifact.css"}],
        all_files=True,
    )
    # Asides resolve icon URLs against this base; see _icons.py. Set per
    # build, not once: the URL embeds the assets' newest mtime.
    set_asset_base_url(_base_url(dep))
    return dep


def asset_base_url() -> str:
    """The URL the assets are served under on a page."""
    return _base_url(commons_chat_dependency())


def _base_url(dep: HTMLDependency) -> str:
    return dep.source_path_map()["href"]


def commons_share_dependency() -> HTMLDependency:
    """The dependency serving the share script and stylesheet.

    Only sessions that can share load it, so the buttons it adds never reach
    a shared copy.
    """
    subdir = "www/commons-share"
    directory = Path(str(importlib.resources.files("commons"))) / subdir
    stamp = max(p.stat().st_mtime_ns for p in directory.rglob("*") if p.is_file())
    base = Version(distribution_version("commons")).base_version
    return HTMLDependency(
        name="commons-share",
        version=f"{base}.{stamp}",
        source={"package": "commons", "subdir": subdir},
        script={"src": "commons-share.js"},
        stylesheet={"href": "commons-share.css"},
    )
