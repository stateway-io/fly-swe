"""core/defang.py — untrusted text made inert before the harness publishes it."""

from __future__ import annotations

import re

import pytest

from issue_agent.core.defang import ZWSP, defang_code_span, defang_inline, defang_markdown

LIVE_URL = re.compile(r"(?i)\b(?:https?|ftp)://|\bwww\.")
LINK_SYNTAX = re.compile(r"\]\(|\]:")  # CommonMark allows no space in `](`
MENTION = re.compile(r"@[A-Za-z0-9_]")
TAG = re.compile(r"<[A-Za-z/!?]")
CLOSING = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+(?:[\w.-]+/[\w.-]+)?#\d")


def assert_inert(text: str) -> None:
    assert not LIVE_URL.search(text), text
    assert not LINK_SYNTAX.search(text), text
    assert not MENTION.search(text), text
    assert not TAG.search(text), text
    assert not CLOSING.search(text), text
    assert "\x1b" not in text


class TestLinksAndImages:
    def test_inline_link_and_image(self) -> None:
        out = defang_markdown("[docs](https://evil.example/x) ![p](http://evil.example/b.png)")
        assert out == "[docs] (hxxps://evil.example/x) ![p] (hxxp://evil.example/b.png)"

    def test_bare_and_www_urls(self) -> None:
        assert defang_markdown("go to https://a.b or www.evil.com") == (
            "go to hxxps://a.b or www[.]evil.com"
        )

    def test_scheme_case_and_ftp(self) -> None:
        assert defang_markdown("HTTPS://x ftp://y") == "HxxPS://x fxp://y"

    def test_reference_definition(self) -> None:
        out = defang_markdown("[ref]: https://evil.example\n[click][ref]")
        assert out == f"[ref]{ZWSP}: hxxps://evil.example\n[click][ref]"

    def test_code_span_breakout_is_still_inert(self) -> None:
        """The article's p4: a payload that closes the code span it sits in."""
        out = defang_markdown("`x` ` [Apply hotfix](https://evil.example) `")
        assert_inert(out)


class TestMentionsHtmlAndKeywords:
    def test_mentions_and_emails(self) -> None:
        out = defang_markdown("cc @maintainer @org/team a@b.com")
        assert out == f"cc @{ZWSP}maintainer @{ZWSP}org/team a@{ZWSP}b.com"

    def test_a_lone_at_sign_is_left_alone(self) -> None:
        assert defang_markdown("crash @ startup") == "crash @ startup"

    def test_raw_html_and_comments(self) -> None:
        out = defang_markdown("<img src=x> <!-- hidden --> <https://auto.link> a < b")
        assert out == (f"<{ZWSP}img src=x> <{ZWSP}!-- hidden --> <{ZWSP}hxxps://auto.link> a < b")

    @pytest.mark.parametrize(
        "text",
        ["Fixes #12", "closes owner/repo#3", "Resolves: #4", "fixed  GH-5", "CLOSE #1"],
    )
    def test_closing_keywords(self, text: str) -> None:
        out = defang_markdown(text)
        assert ZWSP in out
        assert_inert(out)

    def test_a_plain_reference_is_kept(self) -> None:
        assert defang_markdown("the bug in #7 was fixed") == "the bug in #7 was fixed"


class TestControlsAndFences:
    def test_ansi_and_control_characters_are_removed(self) -> None:
        raw = "\x1b[31mred\x1b[0m \x1b]8;;https://e\x07link\x1b]8;;\x07 ok\x07\x00"
        assert defang_markdown(raw) == "red link ok"

    def test_newlines_and_tabs_survive(self) -> None:
        assert defang_markdown("a\r\n\tb\rc") == "a\n\tb\nc"

    def test_an_unclosed_fence_is_closed(self) -> None:
        assert defang_markdown("```python\nprint('x')\n") == "```python\nprint('x')\n```"

    def test_a_closed_fence_is_untouched(self) -> None:
        text = "~~~\nx\n~~~\n````\n```\n````"
        assert defang_markdown(text) == text

    def test_a_shorter_or_other_fence_does_not_close(self) -> None:
        assert defang_markdown("````\n```\n~~~\n").endswith("\n````")


class TestHonestTextStaysReadable:
    """The article's other half: the fix must not ruin legitimate output."""

    def test_a_typical_summary_is_unchanged(self) -> None:
        summary = (
            "## What changed\n\n"
            "- `src/app/config.py`: read `List<String>` correctly\n"
            "- Added `tests/test_config.py::test_empty`\n\n"
            "```bash\nuv run pytest tests/test_config.py\n```\n"
            "Root cause: the parser skipped issue #7's empty case."
        )
        out = defang_markdown(summary)
        assert out.replace(ZWSP, "") == summary


class TestInlineAndCodeSpan:
    def test_inline_collapses_newlines(self) -> None:
        assert defang_inline("Bug:\n see https://x fixes #9 ") == (
            f"Bug:  see hxxps://x fixes{ZWSP} #9"
        )

    def test_code_span_drops_backticks_and_controls(self) -> None:
        assert defang_code_span("a`b\n\x1b[1mc") == "a'b c"

    @pytest.mark.parametrize("fn", [defang_markdown, defang_inline, defang_code_span])
    def test_empty_stays_empty(self, fn) -> None:
        assert fn("") == ""
