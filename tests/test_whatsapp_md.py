"""Tests for the markdown -> WhatsApp formatter (carrier.channels.whatsapp_md)."""

from __future__ import annotations

from carrier.channels.whatsapp_md import markdown_to_whatsapp as wa


def test_plain_text_unchanged():
    assert wa("hello world") == "hello world"


def test_empty():
    assert wa("") == ""


def test_bold():
    assert wa("**bold**") == "*bold*"


def test_italic():
    assert wa("*italic*") == "_italic_"


def test_strikethrough():
    assert wa("~~gone~~") == "~gone~"


def test_code_span_kept():
    assert wa("`code`") == "`code`"


def test_link_with_label():
    assert wa("[Docs](https://x.com/a)") == "Docs (https://x.com/a)"


def test_link_bare_url():
    assert wa("([url only](https://x.com))") == "(https://x.com)"


def test_heading_to_bold():
    assert wa("# Title") == "*Title*"
    assert wa("### Sub") == "*Sub*"


def test_bullet_list():
    assert wa("- one\n- two") == "- one\n- two"
    # asterisk bullets must not become bold
    assert wa("* one\n* two") == "- one\n- two"


def test_numbered_list_kept():
    assert wa("1. first\n2. second") == "1. first\n2. second"


def test_hrule_dropped():
    assert wa("a\n---\nb") == "a\nb"


def test_code_fence_preserved_verbatim():
    src = "```\n**not bold**\n# not a heading\n```"
    assert wa(src) == "**not bold**\n# not a heading"


def test_table_row_strips_pipes():
    assert wa("| a | b |") == "a  b"


def test_table_separator_dropped():
    assert wa("| a | b |\n|---|---|\n| 1 | 2 |") == "a  b\n1  2"


def test_image_to_alt():
    assert wa("![alt text](https://x.com/i.png)") == "alt text"
    assert wa("![](https://x.com/i.png)") == "image"


def test_mixed_paragraph():
    src = "## Summary\n\nHere is **bold** and *italic* plus [a link](https://x.com).\n\n- item one\n- item two"
    out = wa(src)
    assert out == (
        "*Summary*\n\n"
        "Here is *bold* and _italic_ plus a link (https://x.com).\n\n"
        "- item one\n- item two"
    )


def test_excess_blank_lines_collapsed():
    assert wa("a\n\n\n\nb") == "a\n\nb"


def test_idempotent_enough():
    # Running it twice should not corrupt the already-converted output.
    once = wa("**bold** and *italic*")
    twice = wa(once)
    assert "bold" in twice and "italic" in twice
