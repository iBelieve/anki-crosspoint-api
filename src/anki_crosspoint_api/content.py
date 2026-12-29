"""Turns a card into the text the reader shows."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser

from .config import CardLayout, HintRule

_TAGS = {"b": "b", "strong": "b", "i": "i", "em": "i", "sup": "sup"}
_BLOCKS = frozenset(
    [
        "address",
        "article",
        "blockquote",
        "dd",
        "div",
        "dl",
        "dt",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "li",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    ]
)
_HIDDEN = frozenset({"script", "style", "title"})
_NEVER_CLOSED = frozenset({"area", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"})
_NOT_DISPLAYED = re.compile(r"\bdisplay\s*:\s*none\b", re.IGNORECASE)
_ANSWER_MARK = re.compile(r"<hr\b[^>]*\bid\s*=\s*[\"']?answer\b[^>]*>", re.IGNORECASE)
_MEDIA = re.compile(r"\[sound:[^\]]*\]|\[\[type:[^\]]*\]\]|\[anki:[^\]]*\]")
# Soft hyphens, zero-width characters and direction marks.
_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")
# The reader's built-in fonts have no small capitals, as in "Lᴏʀᴅ".
_SMALL_CAPITALS = str.maketrans("ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘꞯʀꜱᴛᴜᴠᴡʏᴢ", "ABCDEFGHIJKLMNOPQRSTUVWYZ")
_FIELD = re.compile(r"\{([^{}]+)\}")

# The reader puts the text in a <p>.
PARAGRAPH_BREAK = "</p><p>"

_WORD = re.compile(r"\b(\w)[\w'’-]*")
_SPACE_BETWEEN_LETTERS = re.compile(r"(?<=\w)[^\S\n]+(?=\w)")


@dataclass(frozen=True)
class Content:
    question: str
    answer: str
    hint: str = ""
    hint_shown_chars: int = 0
    hint_on_request: bool = False
    answer_replaces_question: bool = False


class _Cleaner(HTMLParser):
    """Collects lines of (text, open tags) pieces."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[list[tuple[str, tuple[str, ...]]]] = [[]]
        self._open: list[str] = []
        self._hidden: list[str] = []  # the hidden element and the open ones in it

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden and self._closes_hidden(tag):
            self._hidden = []
        if self._hidden:
            if tag not in _NEVER_CLOSED:
                self._hidden.append(tag)
        elif tag not in _NEVER_CLOSED and _is_hidden(tag, dict(attrs)):
            self._hidden = [tag]
        elif tag in ("td", "th"):
            self.handle_data(" ")
        elif tag == "br":
            self.lines.append([])
        elif tag in _BLOCKS:
            self._start_block()
        elif tag in _TAGS:
            self._open.append(_TAGS[tag])

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br" or tag in _BLOCKS:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in self._hidden:
            del self._hidden[len(self._hidden) - 1 - self._hidden[::-1].index(tag) :]
            return
        if self._hidden and self._hidden[0] in ("p", "li") and tag in _BLOCKS:
            self._hidden = []  # the end of the element around it
        if self._hidden:
            return
        if tag in _BLOCKS:
            self._start_block()
        elif _TAGS.get(tag) in self._open:
            # Close the innermost one; tags in fields can overlap.
            del self._open[len(self._open) - 1 - self._open[::-1].index(_TAGS[tag])]

    def _closes_hidden(self, tag: str) -> bool:
        """HTML lets <p> and <li> end without a closing tag."""
        if self._hidden[0] == "p":
            return tag in _BLOCKS
        return self._hidden[0] == tag == "li" and not {"ul", "ol"} & set(self._hidden)

    def handle_data(self, data: str) -> None:
        if self._hidden:
            return
        data = _INVISIBLE.sub("", data).translate(_SMALL_CAPITALS)
        if data:
            self.lines[-1].append((data, tuple(sorted(set(self._open)))))

    def _start_block(self) -> None:
        if any(text.strip() for text, _ in self.lines[-1]):
            self.lines.append([])


def _is_hidden(tag: str, attrs: Mapping[str, str | None]) -> bool:
    if tag in _HIDDEN or _NOT_DISPLAYED.search(attrs.get("style") or ""):
        return True
    # {{hint:Field}} makes this link, followed by the hidden text.
    return tag == "a" and "hint" in (attrs.get("class") or "").split()


def _clean_lines(html: str, *, superscripts: bool = True) -> list[list[tuple[str, tuple[str, ...]]]]:
    cleaner = _Cleaner()
    cleaner.feed(_MEDIA.sub("", html))
    cleaner.close()
    lines = [_collapse(line, superscripts) for line in cleaner.lines]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _collapse(line: list[tuple[str, tuple[str, ...]]], superscripts: bool) -> list[tuple[str, tuple[str, ...]]]:
    """Collapses white space, but keeps the no-break spaces that indent a line."""
    out: list[tuple[str, tuple[str, ...]]] = []
    at_start = indenting = True
    after_space = False
    for text, tags in line:
        if not superscripts and "sup" in tags:
            # What follows is not an indent, and stays apart if there was a space.
            indenting = False
            after_space |= not at_start and any(char.isspace() for char in text)
            continue
        kept = ""
        for char in text:
            if indenting and char == "\u00a0":
                kept += char
            elif char.isspace():
                after_space = not at_start
            else:
                kept += " " + char if after_space else char
                at_start = indenting = after_space = False
        if kept:
            out.append((kept, tags))
    return out if any(text.strip() for text, _ in out) else []


def to_markup(html: str) -> str:
    """Only <b>, <i>, <sup> and <br/>, as docs/flashcard-formats.md allows."""
    lines = []
    for line in _clean_lines(html):
        out = ""
        for text, tags in line:
            opening = "".join(f"<{tag}>" for tag in tags)
            closing = "".join(f"</{tag}>" for tag in reversed(tags))
            out += opening + escape(text, quote=False) + closing
        lines.append(out)
    return "<br/>".join(lines)


def to_text(html: str, *, superscripts: bool = True) -> str:
    return "\n".join("".join(text for text, _ in line) for line in _clean_lines(html, superscripts=superscripts))


def initials(html: str) -> str:
    """The first letter of every word: "For God so loved," becomes "FGsl,"."""
    # Superscripts are verse numbers, which would swallow the word after them.
    text = to_text(html, superscripts=False).replace("[", "").replace("]", "")
    return _SPACE_BETWEEN_LETTERS.sub("", _WORD.sub(r"\1", text))


def _hint(html: str, rule: HintRule, interval: int) -> dict[str, object]:
    """The whole hint always goes along: the reader shows it after a lapse."""
    hint = initials(html)
    if interval <= rule.full_until:
        return {"hint": hint, "hint_shown_chars": len(hint)}
    if interval <= rule.start_until:
        return {"hint": hint, "hint_shown_chars": 3, "hint_on_request": rule.start_has_button}
    return {"hint": hint, "hint_on_request": interval <= rule.button_until}


def render_layout(layout: CardLayout, fields: Mapping[str, str], interval: int) -> Content:
    hint = _hint(fields[layout.initials], layout.hint, interval) if layout.initials and layout.hint else {}
    return Content(
        question=_fill(layout.question, fields),
        answer=_fill(layout.answer, fields),
        **hint,  # type: ignore[arg-type]
    )


def _fill(lines: tuple[str, ...], fields: Mapping[str, str]) -> str:
    """Makes each line a paragraph, and leaves out one whose fields are all empty."""
    out = []
    for line in lines:
        names = _FIELD.findall(line)
        if names and not any(to_text(fields[name]) for name in names):
            continue
        # Each field on its own, so that its line breaks and tags end with it.
        out.append(to_markup(_FIELD.sub(lambda match: to_markup(fields[match[1]]), line)))
    return PARAGRAPH_BREAK.join(out)


def render_templates(question_html: str, answer_html: str) -> Content:
    """For note types without a layout: what Anki shows, without scripts."""
    question = to_markup(question_html)
    above, *below = _ANSWER_MARK.split(answer_html, maxsplit=1)
    if below and to_markup(above) == question:
        return Content(question=question, answer=to_markup(below[0]))
    return Content(question=question, answer=to_markup(answer_html), answer_replaces_question=True)
