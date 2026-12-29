import pytest

from anki_crosspoint_api.config import CardLayout, HintRule
from anki_crosspoint_api.content import initials, render_layout, render_templates, to_markup, to_text

VERSE = HintRule(full_until=13, start_until=20, start_has_button=True)
BASIC = HintRule(full_until=14, start_until=21, button_until=35)


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("one &amp; two &lt;b&gt;", "one &amp; two &lt;b&gt;"),
        ("<strong>a</strong><em>b</em><u>c</u>", "<b>a</b><i>b</i>c"),
        ("a<br>b<br/>c", "a<br/>b<br/>c"),
        ("a<br><br>b", "a<br/><br/>b"),
        ("<div>a</div><div>b</div>", "a<br/>b"),
        ("a<div><br></div><div>b</div>", "a<br/><br/>b"),
        ("  a\n  b  ", "a b"),
        ("a <b> b</b>", "a<b> b</b>"),
        ("a&nbsp; b", "a b"),
        ("a<br>&nbsp;&nbsp;b", "a<br/>\u00a0\u00a0b"),
        ("<sup>16</sup>For", "<sup>16</sup>For"),
        ("the L\u1d0f\u0280\u1d05", "the LORD"),
        ("a\u00adb\u200e", "ab"),
        ("a<script>var x = '<b>';</script><style>p{}</style>b", "ab"),
        ("a [sound:x.mp3]<img src=x>b", "a b"),
        ("<b>a<i>b</b>c</i>", "<b>a</b><b><i>b</i></b><i>c</i>"),
        ("</b>a</div>", "a"),
        ("<b>never closed", "<b>never closed</b>"),
        ("", ""),
        ("&nbsp;<br>", ""),
        ('a <a class=hint href="#">Show</a><div class=hint style="display: none">x<div>y</div>z<br></div>b', "a b"),
        ('<p style="display:none">x<p>y</p>z', "y<br/>z"),
        ('<ul><li style="display:none">x<ul><li>y</li></ul><li>z</ul>', "z"),
        ('<div><p style="display:none">x</div>y', "y"),
        ("<table><tr><td>a</td><td>b c</td></tr><tr><th>d<th>e</table>", "a b c<br/>d e"),
        ('a<br style="display:none">b<img style="display:none">c', "a<br/>bc"),
    ],
)
def test_markup(html, expected):
    assert to_markup(html) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("For God so loved the world,", "FGsltw,"),
        ("The L\u1d0f\u0280\u1d05\u2019s steadfast love", "TLsl"),
        ("\u201cBe still, and know\u201d", "\u201cBs, ak\u201d"),
        ("one<br>&nbsp;&nbsp;two three", "o\n\u00a0\u00a0tt"),
        ("[He] is good\u2014always; well-known", "Hig\u2014a; w"),
        ("a &amp; b", "a & b"),
        ("<td>Genesis</td><td>fifty</td>", "Gf"),
        ("<sup>16</sup>For God so loved", "FGsl"),
        ("<sup>16</sup>&nbsp;For God", "FG"),
        ("God so loved <sup>17</sup>the world", "Gsltw"),
        ("God so loved<sup> 17 </sup>the world", "Gsltw"),
    ],
)
def test_initials(html, expected):
    assert initials(html) == expected


def shown(rule, interval):
    layout = CardLayout(("{Ref}",), ("{Text}",), "Text", rule)
    content = render_layout(layout, {"Ref": "r", "Text": "a b c d e"}, interval)
    assert content.hint == "abcde"  # always complete, for when the card lapses
    return content.hint_shown_chars, content.hint_on_request


def test_hint_rules_follow_the_interval():
    full, start_with_button, start, button, nothing = (5, False), (3, True), (3, False), (0, True), (0, False)
    assert [shown(VERSE, i) for i in (0, 13, 14, 20, 21)] == [full, full, start_with_button, start_with_button, nothing]
    assert [shown(BASIC, i) for i in (0, 14, 15, 21, 22, 35, 36)] == [
        full, full, start, start, button, button, nothing,
    ]  # fmt: skip


def test_layout_drops_lines_without_content():
    layout = CardLayout(("Where?", "{A}"), ("<b>{Topic}</b>", "{A} ({B})", "{Notes}"))
    fields = {"A": "x", "B": "", "Topic": "&nbsp;", "Notes": "n<br>m"}
    content = render_layout(layout, fields, 0)
    assert content.question == "Where?</p><p>x"
    assert content.answer == "x ()</p><p>n<br/>m"
    assert content.hint == ""


def test_a_field_ends_before_the_text_after_it():
    layout = CardLayout(("{Name}<br><i>{Number}</i>",), ("{Name} ({Number})",))
    for name in ("<b>N &lt; M</b>", "<div>N &lt; M</div>", "N &lt; M<br>", "<b>N &lt; M<div><br></div>"):
        content = render_layout(layout, {"Name": name, "Number": "1"}, 0)
        shown = "<b>N &lt; M</b>" if name.startswith("<b>") else "N &lt; M"
        assert (content.question, content.answer) == (f"{shown}<br/><i>1</i>", f"{shown} (1)")
    assert render_layout(layout, {"Name": "N", "Number": ""}, 0).question == "N"
    assert render_layout(layout, {"Name": "", "Number": "1"}, 0).question == "<i>1</i>"


def test_templates_split_at_the_answer_mark():
    content = render_templates("<style>x</style>Q", "Q<hr id=answer>A")
    assert (content.question, content.answer, content.answer_replaces_question) == ("Q", "A", False)
    content = render_templates("Q", "Q [reading]<hr id=answer>A")
    assert (content.answer, content.answer_replaces_question) == ("Q [reading]<br/>A", True)
    content = render_templates("Q", "Both")
    assert (content.answer, content.answer_replaces_question) == ("Both", True)


def test_every_small_capital_becomes_a_normal_one():
    assert to_text("ꜰɪʀꜱᴛ ʙʟᴇꜱꜱɪɴɢ ꞯ") == "FIRST BLESSING Q"
