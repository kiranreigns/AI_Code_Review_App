"""Deciding whether a comment on a pull request is for the bot, and from someone it answers."""

import re
from typing import Optional

# People who can change how the bot behaves in a repository (GitHub's author_association).
TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")
MAX_BODY_CHARS = 4000
MAX_HUNK_CHARS = 3000

_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,98}[a-z0-9])?$")
_CODE_BLOCK = re.compile(r"```.*?(```|$)|`[^`\n]*`", re.DOTALL)
_QUOTED_LINE = re.compile(r"^\s*>.*$", re.MULTILINE)


def valid_slug(slug: str) -> bool:
    return bool(_SLUG.match(slug))


def mention_pattern(slug: str) -> re.Pattern:
    """"@slug" or "@slug[bot]" as a word of its own: not part of an address or of a longer name."""
    return re.compile(rf"(?<![\w@.\[-])@{re.escape(slug)}(?:\[bot\])?(?![\w-])", re.IGNORECASE)


def mentions(body: str, slug: str) -> bool:
    """
    Does the comment address the bot? A mention inside code or a quoted line
    doesn't count: quoting the bot's own comment must not set it off.
    """
    visible = _QUOTED_LINE.sub("", _CODE_BLOCK.sub("", body))
    return bool(mention_pattern(slug).search(visible))


def may_ask(association: Optional[str], is_pr_author: bool) -> bool:
    """Who the bot answers: people with a role in the repository, and the pull request's author."""
    return is_pr_author or association in TRUSTED_ASSOCIATIONS


def is_trusted(association: Optional[str]) -> bool:
    return association in TRUSTED_ASSOCIATIONS
