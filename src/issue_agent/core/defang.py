"""Defang untrusted text before the harness publishes it (opt-in,
``pr.defang_agent_text``).

The agent's final report becomes the PR body and issue comments, and the
issue title becomes the PR title and commit subject. Both can carry text an
attacker planted in the issue: a link or image to their server, an
``@mention`` that pings people, raw HTML that hides content, a ``Fixes #N``
that closes an unrelated issue on merge, a terminal escape sequence. Here
that text is made inert, while it stays readable.

There is no markdown parser here on purpose. A parser that reads a code
span differently from the forge's renderer is a bypass: the attacker's link
is left alone because "it's code", and the forge renders it live. So every
transformation is one that's harmless inside code as well, and it is
applied everywhere:

- ANSI escape sequences and control characters are removed;
- ``http(s)://`` / ``ftp://`` become ``hxxp(s)://`` / ``fxp://`` and
  ``www.`` becomes ``www[.]``, which no renderer links;
- ``](`` becomes ``] (`` and a reference definition's ``]:`` gets a
  zero-width space, so no link or image syntax survives;
- ``@`` before a name gets a zero-width space (no mention, no email link);
- ``<`` before a tag-like character gets a zero-width space (no raw HTML,
  no ``<autolink>``);
- a closing keyword (``close/fix/resolve`` and their forms) before an issue
  reference gets a zero-width space, so merging closes nothing;
- an unclosed fenced code block is closed, so it can't swallow the
  harness's own text that follows it.
"""

from __future__ import annotations

import re

ZWSP = "​"

# CSI / OSC / two-character ESC sequences, then any other C0/C1 control
# except tab and newline.
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

_SCHEME_RE = re.compile(r"\b(h)(ttps?)(:/{2})|\b(f)(tp)(:/{2})", re.IGNORECASE)
_WWW_RE = re.compile(r"\b(www)\.", re.IGNORECASE)
_LINK_TARGET_RE = re.compile(r"\]\s*\(")
_REF_DEFINITION_RE = re.compile(r"\]:")
_MENTION_RE = re.compile(r"@(?=[A-Za-z0-9_])")
_TAG_RE = re.compile(r"<(?=[A-Za-z/!?])")
_CLOSING_KEYWORD_RE = re.compile(
    r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)(:?\s+)(?=(?:[\w.-]+/[\w.-]+)?#\d|GH-\d)",
    re.IGNORECASE,
)
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})", re.MULTILINE)


def _strip_controls(text: str, *, keep_newlines: bool) -> str:
    text = _ANSI_RE.sub("", text)
    if not keep_newlines:
        text = re.sub(r"[\r\n]+", " ", text)
    else:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_RE.sub("", text)


def _defang_scheme(match: re.Match[str]) -> str:
    if match.group(1):
        return f"{match.group(1)}xx{match.group(2)[2:]}{match.group(3)}"
    return f"{match.group(4)}x{match.group(5)[1:]}{match.group(6)}"


def _neutralize(text: str) -> str:
    text = _SCHEME_RE.sub(_defang_scheme, text)
    text = _WWW_RE.sub(r"\1[.]", text)
    text = _LINK_TARGET_RE.sub("] (", text)
    text = _REF_DEFINITION_RE.sub(f"]{ZWSP}:", text)
    text = _MENTION_RE.sub(f"@{ZWSP}", text)
    text = _TAG_RE.sub(f"<{ZWSP}", text)
    return _CLOSING_KEYWORD_RE.sub(rf"\1{ZWSP}\2", text)


def _close_open_fence(text: str) -> str:
    """Append a closing fence when the text ends inside a fenced block.
    Each fence opens a block that only a fence of the same character, at
    least as long, closes."""
    open_fence: str | None = None
    for match in _FENCE_RE.finditer(text):
        fence = match.group(1)
        if open_fence is None:
            open_fence = fence
        elif fence[0] == open_fence[0] and len(fence) >= len(open_fence):
            open_fence = None
    if open_fence is None:
        return text
    return f"{text.rstrip()}\n{open_fence}"


def defang_markdown(text: str) -> str:
    """Make multi-line untrusted markdown inert (see the module docstring)."""
    if not text:
        return text
    return _close_open_fence(_neutralize(_strip_controls(text, keep_newlines=True)))


def defang_inline(text: str) -> str:
    """The same for a one-line value (a title): newlines collapse to spaces."""
    if not text:
        return text
    return _neutralize(_strip_controls(text, keep_newlines=False)).strip()


def defang_code_span(text: str) -> str:
    """A value the harness wraps in an inline code span itself (a file path,
    a command): one line, and no backtick that could end the span early."""
    if not text:
        return text
    return _strip_controls(text, keep_newlines=False).replace("`", "'").strip()
