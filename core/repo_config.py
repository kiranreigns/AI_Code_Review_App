"""Per-repository settings, read from `.ai-review.yaml` on the default branch.

    enabled: true                  # false turns reviews off for the repository
    paths:
      include: ["src/**"]          # review only these (default: everything)
      exclude: ["**/*.lock"]       # never review these
    instructions: |                # extra guidance for every file
      We use Python 3.13. Don't suggest type comments.
    path_instructions:             # extra guidance for matching files
      - paths: ["migrations/**"]
        instructions: Check that every migration can be undone.
    min_severity: minor            # findings below this are not posted

The file is written by the repository's maintainers, so it is trusted more than
a pull request's contents, but it is still input from outside: sizes are
capped, and unknown keys are an error rather than silently ignored (a typo
would otherwise look like a setting that doesn't work).
"""

import re
from functools import lru_cache
from typing import Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from services.review_schema import SEVERITIES

CONFIG_PATH = ".ai-review.yaml"
MAX_CONFIG_BYTES = 64 * 1024
MAX_PATTERNS = 50
MAX_PATTERN_CHARS = 200
MAX_INSTRUCTION_CHARS = 2000
MAX_PATH_RULES = 20
# What one file's prompt may carry in total (general plus every matching rule).
MAX_COMBINED_INSTRUCTION_CHARS = 4000


class ConfigError(ValueError):
    """The config file can't be used. The message is safe to show to the repository's users."""


def _clean(text: str) -> str:
    return "".join(c for c in text if c in "\t\n" or c.isprintable()).strip()


def _patterns(value) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("must be a list of path patterns")
    if len(value) > MAX_PATTERNS:
        raise ValueError(f"at most {MAX_PATTERNS} patterns")
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("each pattern must be a non-empty string")
        item = item.strip()
        if len(item) > MAX_PATTERN_CHARS:
            raise ValueError(f"a pattern is longer than {MAX_PATTERN_CHARS} characters")
        out.append(item)
    return out


def _instructions(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("must be text")
    value = _clean(value)
    if len(value) > MAX_INSTRUCTION_CHARS:
        raise ValueError(f"at most {MAX_INSTRUCTION_CHARS} characters")
    return value


class _Paths(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)

    _check = field_validator("include", "exclude", mode="before")(lambda v: _patterns(v))


class _PathRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: list[str]
    instructions: str

    _check_paths = field_validator("paths", mode="before")(lambda v: _patterns(v))

    @field_validator("instructions", mode="before")
    @classmethod
    def instructions_text(cls, v):
        v = _instructions(v)
        if not v:
            raise ValueError("must not be empty")
        return v


class RepoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    paths: _Paths = Field(default_factory=_Paths)
    instructions: str = ""
    path_instructions: list[_PathRule] = Field(default_factory=list, max_length=MAX_PATH_RULES)
    min_severity: str = SEVERITIES[-1]  # the lowest: everything is posted

    _check_instructions = field_validator("instructions", mode="before")(lambda v: _instructions(v))

    @field_validator("min_severity", mode="before")
    @classmethod
    def known_severity(cls, v):
        v = str(v).strip().lower() if v is not None else ""
        if v not in SEVERITIES:
            raise ValueError(f"must be one of: {', '.join(SEVERITIES)}")
        return v

    def reviews(self, path: str) -> bool:
        """Should this file be reviewed? Exclude wins over include."""
        if any(matches(path, p) for p in self.paths.exclude):
            return False
        return not self.paths.include or any(matches(path, p) for p in self.paths.include)

    def instructions_for(self, path: str) -> str:
        """The general instructions plus those of every rule matching the file."""
        parts = [self.instructions] if self.instructions else []
        parts += [rule.instructions for rule in self.path_instructions if any(matches(path, p) for p in rule.paths)]
        return "\n\n".join(parts)[:MAX_COMBINED_INSTRUCTION_CHARS]

    def posts(self, severity: str) -> bool:
        """Is a finding of this severity serious enough to post?"""
        if severity not in SEVERITIES:
            return True
        return SEVERITIES.index(severity) <= SEVERITIES.index(self.min_severity)


def parse_config(text: str) -> RepoConfig:
    """
    Read the file's text. An empty file means the defaults.

    Raises:
        ConfigError: with a message that says what to fix.
    """
    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ConfigError(f"the file is larger than {MAX_CONFIG_BYTES // 1024} KB")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise ConfigError(f"it is not valid YAML{where}") from e
    except RecursionError as e:
        raise ConfigError("it is nested too deeply") from e
    if data is None:
        return RepoConfig()
    if not isinstance(data, dict):
        raise ConfigError("it must be a mapping of settings, like 'enabled: true'")
    try:
        return RepoConfig.model_validate(data)
    except ValidationError as e:
        error = e.errors()[0]
        field = ".".join(str(part) for part in error["loc"]) or "the file"
        reason = error["msg"].removeprefix("Value error, ")
        if error["type"] == "extra_forbidden":
            reason = "unknown setting"
        raise ConfigError(f"{field}: {reason}"[:300]) from e


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern:
    """
    A path pattern as a regular expression.

    `*` matches within one directory, `**` across directories, `?` one
    character. A pattern without a slash (`*.lock`) matches a file name in any
    directory, like a .gitignore line. A trailing slash (`docs/`) means
    everything under that directory.
    """
    pattern = pattern.lstrip("/")
    if pattern.endswith("/"):
        pattern += "**"
    if "/" not in pattern:
        pattern = "**/" + pattern
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(path: str, pattern: str) -> bool:
    return _compile(pattern).match(path) is not None


def load(text: Optional[str]) -> tuple[RepoConfig, Optional[str]]:
    """
    The config to use, and a note if the file had to be ignored. A broken file
    never blocks a review: the defaults apply and the note says why.
    """
    if text is None:
        return RepoConfig(), None
    try:
        return parse_config(text), None
    except ConfigError as e:
        return RepoConfig(), f"{CONFIG_PATH} was ignored: {e}"
