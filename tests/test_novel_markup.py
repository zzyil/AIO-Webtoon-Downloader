"""How a site's markup becomes blocks (novels/markup.py): careless paragraphs, line breaks,
scene breaks, what is dropped."""
from __future__ import annotations

import pytest

from novels import text as T
from novels.markup import html_blocks, html_text, is_break, line_blocks


def texts(html, **kw):
    blocks = html_blocks(html, **kw)
    assert T.canon(blocks) == blocks
    return [b[2] for b in blocks]


@pytest.mark.parametrize("html,want", [
    ("<p>One<p>Two<p>Three", ["One", "Two", "Three"]),
    ("<div>Loose<p>One</p>more<p></p></div>tail", ["Loose", "One", "more", "tail"]),
    ("One<br /><br />Two<br/>Three", ["One", "Two", "Three"]),
    ("<p>One<br>still one<br> <br>\n<br/>Two</p>", ["One\nstill one", "Two"]),
    ("<p>One</p><br><p>Two</p><br><br>", ["One", "Two"]),
    ("<p>a wrapped\nline</p><p>&nbsp;</p><p>\n</p>", ["a wrapped line"]),
    ("<p>One</p><script>var a='<br>x<br>'</script><style>p{}</style><p>Two</p>", ["One", "Two"]),
    ("<p>One<template>a<hr>b</template> two</p>", ["One", "two"]),
    ("<p>&lt;Name&gt; said</p>", ["<Name> said"])])
def test_where_a_paragraph_ends(html, want):
    assert texts(html) == want


def test_emphasis_goes_on_over_the_end_of_a_paragraph():
    assert html_blocks("<p>One <i>two<br><br>three</i> four</p>") == [
        ["p", "", "One two", [[4, 7, "i"]]], ["p", "", "three four", [[0, 5, "i"]]]]
    assert html_blocks("<h3>Title</h3><p><img src='a.jpg' alt='A'></p>") == [["h", "", "Title", []], ["img", "a.jpg", "A", ""]]


def test_boxes_that_are_not_the_chapters_are_dropped():
    html = "<div id='frame'>ad</div><p>One<p>Two</p><div class='ads x'>ad <p>more</p></div><br><br>Three &lt;3"
    assert texts(html, drop=".ads, #frame") == ["One", "Two", "Three <3"]


@pytest.mark.parametrize("html,want", [
    ("<p>a</p><hr><p>b</p>", ["", "break", ""]), ("<hr><p>a</p><hr/><hr><br><p>b</p><hr>", ["", "break", ""]),
    ("<p>a</p><hr><p>***</p><hr><p>b</p>", ["", "break", ""]), ("<p>a<hr>b</p>", ["", "break", ""]),
    ("<p>* * *</p><p>a</p>", ["break", ""])])
def test_a_rule_is_a_scene_break_only_between_two_scenes(html, want):
    assert [b[1] for b in html_blocks(html)] == want


@pytest.mark.parametrize("line,want", [(x, True) for x in (
    "***", "* * *", "*", "\uff0a\uff0a\uff0a", "\u2666\u2002\u2666\u2002\u2666", "\u203b\u3000\u203b", "\u25b3\u25bc\u25b3\u25bc\u25b3", "---", "\u2015\u2015\u2015\u2015", "- - - -", "~~~", "***\xa0")]
    + [(x, False) for x in ("", "...", "\u2026\u2026", "?", "!?", ".", "-", "\u201c\u2014\u2014\u201d", "[\u2015\u2015\u2015]", "* a *", "4", "-.......")])
def test_lines_of_ornaments(line, want):
    assert is_break(line) is want


def test_plain_lines_are_no_markup():
    assert line_blocks("One\n\n<Star> &amp; co\r\n \n* * *\nTwo") == [
        ["p", "", "One", []], ["p", "", "<Star> &amp; co", []], ["p", "break", "* * *", []], ["p", "", "Two", []]]


def test_a_synopsis():
    assert html_text("<p>One <em>two</em></p>\n<p>3 &amp; 4<br>5</p>") == "One two\n\n3 & 4\n5" and html_text("Plain") == "Plain" and html_text("") == ""
