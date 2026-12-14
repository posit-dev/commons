"""Documents the agent writes: their source, validation, and edits.

An artifact is a Quarto document that the model writes inside an
``<artifact>`` element and changes with the ``edit_artifact`` tool.
``tests/shared/artifact-edit.json`` pins how a source is validated and how an
edit matches, for this package and for ``pkg-r/R/artifacts.R``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import yaml

__all__ = [
    "ARTIFACT_ALLOWED_KEYS",
    "ArtifactDocument",
    "ArtifactInvalid",
    "apply_artifact_edit",
    "parse_artifact_document",
    "split_artifact_source",
]

# The only frontmatter a model may write. Everything else (filters,
# includes, engines, execution options) can run code or change how cells run,
# so commons sets it.
ARTIFACT_ALLOWED_KEYS = ("title", "subtitle", "date", "format")


class ArtifactInvalid(ValueError):
    """A source or edit commons refuses, with a slug that names the reason."""

    def __init__(self, slug: str, message: str) -> None:
        super().__init__(message)
        self.slug = slug


@dataclass(frozen=True)
class ArtifactDocument:
    """A validated source: its frontmatter, and the body after it."""

    frontmatter: dict[str, Any] = field(default_factory=dict)
    body: str = ""


class _Loader(yaml.SafeLoader):
    """Plain scalars that stay text: dates, `yes` and `no`, and numbers written
    with underscores, base 60 (`10:30`), or `0b`. Only true and false are
    booleans."""


_Loader.yaml_implicit_resolvers = {
    first: [
        (tag, pattern)
        for tag, pattern in resolvers
        if tag
        not in (
            "tag:yaml.org,2002:timestamp",
            "tag:yaml.org,2002:bool",
            "tag:yaml.org,2002:int",
            "tag:yaml.org,2002:float",
        )
    ]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:int",
    re.compile(r"^(?:[-+]?0[0-7]+|[-+]?(?:0|[1-9][0-9]*)|[-+]?0x[0-9a-fA-F]+)$"),
    list("-+0123456789"),
)
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(
        r"^(?:[-+]?[0-9]+\.[0-9]*(?:[eE][-+][0-9]+)?"
        r"|\.[0-9]+(?:[eE][-+][0-9]+)?"
        r"|[-+]?\.(?:inf|Inf|INF)"
        r"|\.(?:nan|NaN|NAN))$"
    ),
    list("-+0123456789."),
)

_LEADING_BLANK_LINES = re.compile(r"\A(?:[ \t]*\n)+")
_FRONTMATTER = re.compile(
    r"\A---[ \t]*\n(?:(.*?)\n)??(?:---|\.\.\.)[ \t]*(?:\n|\Z)", re.DOTALL
)


def split_artifact_source(source: str, complete: bool = True) -> tuple[str, str] | None:
    """The frontmatter's YAML and the body after it.

    Frontmatter is optional. None means the frontmatter that opens the source
    has no closing line. While the source is still arriving (``complete`` is
    False), None also means it cannot yet tell whether frontmatter opens it.
    """
    text = _LEADING_BLANK_LINES.sub("", source.replace("\r\n", "\n"))
    if not text.startswith("---"):
        if not complete and "---".startswith(text):
            return None
        return "", text
    match = _FRONTMATTER.match(text)
    if match is None:
        return None
    return match.group(1) or "", text[match.end() :]


def parse_artifact_document(source: str) -> ArtifactDocument:
    """Validate a source and split it into its frontmatter and body."""
    split = split_artifact_source(source)
    if split is None:
        raise ArtifactInvalid(
            "unterminated_frontmatter",
            "The frontmatter that opens the document needs a closing `---` line.",
        )
    yaml_text, body = split
    return ArtifactDocument(frontmatter=_validate_frontmatter(yaml_text), body=body)


def validate_artifact_frontmatter(yaml_text: str) -> dict[str, Any]:
    """The frontmatter's YAML as a mapping, once it passes the document rules."""
    return _validate_frontmatter(yaml_text)


def _validate_frontmatter(yaml_text: str) -> dict[str, Any]:
    try:
        front = yaml.load(yaml_text, Loader=_Loader)
    # A tag whose value cannot be built raises whatever its constructor
    # does, such as ValueError for `!!int nope` or KeyError for `!!bool nope`.
    except Exception as error:
        raise ArtifactInvalid(
            "invalid_yaml", f"The frontmatter is not valid YAML: {error}"
        ) from error
    if front is None:
        front = {}
    if not isinstance(front, dict):
        raise ArtifactInvalid("invalid_yaml", "The frontmatter must be a YAML mapping.")
    disallowed = [key for key in front if key not in ARTIFACT_ALLOWED_KEYS]
    if disallowed:
        raise ArtifactInvalid(
            "disallowed_key",
            f"The frontmatter may only set {', '.join(ARTIFACT_ALLOWED_KEYS)}, not "
            f"{', '.join(map(str, disallowed))}. The format, theme, and execution "
            "options are set for you.",
        )
    for key in ("title", "subtitle", "date"):
        if key in front and not isinstance(front[key], str):
            raise ArtifactInvalid(
                "invalid_value", f"The frontmatter's {key} must be text."
            )
    if "format" in front and front["format"] != "html":
        raise ArtifactInvalid(
            "disallowed_format",
            "The frontmatter's format can only be html; its options are set for you.",
        )
    return front


def apply_artifact_edit(
    source: str, old_string: str, new_string: str, replace_all: bool = False
) -> str:
    """Replace ``old_string`` in ``source``, which must match exactly once.

    With ``replace_all``, every non-overlapping match is replaced instead.
    """
    count = source.count(old_string) if old_string else 0
    if count == 0:
        raise ArtifactInvalid(
            "no_match", "old_string does not appear in the document's current source."
        )
    if old_string == new_string:
        raise ArtifactInvalid("unchanged", "old_string and new_string are identical.")
    if count > 1 and not replace_all:
        raise ArtifactInvalid(
            "multiple_matches",
            f"old_string appears {count} times. Include more context to make it "
            "unique, or set replace_all.",
        )
    return source.replace(old_string, new_string, -1 if replace_all else 1)
