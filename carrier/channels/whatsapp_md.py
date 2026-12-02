"""Markdown -> WhatsApp formatting (ledger: ``carrier.channels``).

WhatsApp does not understand GitHub-flavoured markdown. It has its own small
markup subset (rendered natively on the phone):

    *bold*            _italic_          ~strikethrough~
    `monospace`       > blockquote      - bullet list
    1. numbered list  (links are plain URLs, no [text](url) syntax)

The model emits markdown in its final answers. Sending that raw means the user
sees literal ``**`` / ``#`` / ``[text](url)`` tokens on their phone. This module
converts the markdown into WhatsApp's subset so it renders correctly.

It is deliberately dependency-free (regex only) and conservative: anything it
does not recognise is passed through unchanged, so a plain-text message is a
no-op.
"""

from __future__ import annotations

import re

# Inline elements, tried in priority order (left-to-right alternation). Order
# matters: bold (**x**) must be tried before italic (*x*) so a bold token is
# not half-consumed as an italic.
_INLINE = re.compile(
    r'`[^`]+`'                 # code span (already WhatsApp-compatible)
    r'|~~[^~]+~~'              # strikethrough
    r'|\*\*[^*]+\*\*'          # bold
    r'|\*[^*]+\*'              # italic
    # [text](url) link — url may contain one level of balanced parens
    # (e.g. Wikipedia "…/Foo_(bar)"), so allow (… ) groups inside.
    r'|\[[^\]]+\]\((?:[^()\s]|\([^()\s]*\))+\)'
)

_HEADING = re.compile(r'^#{1,6}\s+(.*)$')
_BULLET = re.compile(r'^[-*+]\s+(.*)$')
_HRULE = re.compile(r'^\s*(?:-{3,}|\*{3,}|_{3,})\s*$')
_FENCE = re.compile(r'^\s*```')
_IMAGE = re.compile(r'!\[([^\]]*)\]\([^)]+\)')
_TABLE_ROW = re.compile(r'^\s*\|(.*)\|\s*$')
# A table separator row: only pipes, dashes, colons, spaces, and at least one
# dash (e.g. |---|---| or |:---|---:|).
_TABLE_SEP = re.compile(r'^\s*\|[\s:|-]*-[\s:|-]*\|\s*$')


def _inline(text: str) -> str:
    """Convert inline markdown (bold/italic/strike/code/link) to WhatsApp."""
    def repl(m: re.Match) -> str:
        s = m.group(0)
        if s.startswith('`'):
            return s                                  # code span: as-is
        if s.startswith('~~'):
            return '~' + s[2:-2] + '~'                # ~~x~~ -> ~x~
        if s.startswith('**'):
            return '*' + s[2:-2] + '*'                # **x** -> *x*
        if s.startswith('*'):
            return '_' + s[1:-1] + '_'                # *x* -> _x_
        if s.startswith('['):
            # s == [label](url) — label ends at the first ']', url is
            # everything between ']( ' and the final ')'.
            idx = s.find(']')
            label = s[1:idx]
            url = s[idx + 2:-1]
            # A placeholder label ("url only", "link", or the URL itself)
            # carries no info — render the bare URL instead.
            if not label or label.lower() in ('url only', 'url', 'link') or label == url:
                return url
            return f'{label} ({url})'
        return s
    return _INLINE.sub(repl, text)


def markdown_to_whatsapp(text: str) -> str:
    """Convert markdown ``text`` to WhatsApp's native markup subset.

    Conservative and idempotent-ish: unrecognised constructs pass through, so
    a plain-text message is returned unchanged (modulo whitespace tidy-up).
    """
    if not text:
        return text
    out: list[str] = []
    in_code = False
    for line in text.split('\n'):
        # Toggle fenced code blocks (``` ... ```). Keep inner lines verbatim.
        if _FENCE.match(line):
            in_code = not in_code
            continue
        if in_code:
            out.append(line)
            continue
        # Headings -> bold (strip any inner emphasis to avoid ***x***).
        m = _HEADING.match(line)
        if m:
            inner = _inline(m.group(1)).replace('**', '*').strip()
            out.append('*' + inner + '*')
            continue
        # Horizontal rules -> drop.
        if _HRULE.match(line):
            continue
        # Bullet lists -> "- item" (avoid "*", which is bold in WhatsApp).
        m = _BULLET.match(line)
        if m:
            out.append('- ' + _inline(m.group(1)))
            continue
        # Table rows: drop separator rows, otherwise strip the outer pipes.
        if _TABLE_ROW.match(line):
            if _TABLE_SEP.match(line):
                continue
            cells = [c.strip() for c in _TABLE_ROW.match(line).group(1).split('|')]
            out.append('  '.join(c for c in cells if c != ''))
            continue
        # Images -> alt text (a text message can't carry the image itself).
        line = _IMAGE.sub(lambda mm: mm.group(1) or 'image', line)
        out.append(_inline(line))
    result = '\n'.join(out)
    result = re.sub(r'\n{3,}', '\n\n', result)
    return result.strip()
