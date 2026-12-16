import pytest

from conflusync.convert import markdown_to_storage, normalize, storage_to_markdown

STORAGE = """<h1>Title &amp; more</h1>
<p>Hello <strong>world</strong>&nbsp;and <em>x_y</em> <code>a*b</code>.
A <a href="https://e.com/x">link</a>.<br />Line two</p>
<ul><li>one</li><li>two<ul><li>nested</li></ul></li></ul>
<ol><li><p>para</p></li><li><p>para2</p></li></ol>
<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">python</ac:parameter>\
<ac:plain-text-body><![CDATA[print("&nbsp; <x>")
x ]]]]><![CDATA[> y]]></ac:plain-text-body></ac:structured-macro>
<ac:structured-macro ac:name="info"><ac:rich-text-body><p>Note!</p></ac:rich-text-body>\
</ac:structured-macro>
<p>See <ac:link><ri:page ri:content-title="Other Page" /></ac:link> now.</p>
<table><tbody><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>x|y</td></tr></tbody></table>
<p><ac:image ac:alt="pic"><ri:attachment ri:filename="a.png" /></ac:image></p>
<blockquote><p>quoted</p></blockquote><hr /><p>1. not a list</p>"""


def test_storage_to_markdown_features():
    md = storage_to_markdown(STORAGE)
    assert md.startswith("# Title & more\n")
    assert "**world**\u00a0and *x\\_y* `a*b`" in md
    assert "[link](https://e.com/x).\\\nLine two" in md
    assert "- one\n- two\n  - nested" in md
    assert "1. para\n\n2. para2" in md
    assert '```python\nprint("&nbsp; <x>")\nx ]]> y\n```' in md
    assert '```confluence\n<ac:structured-macro ac:name="info">' in md
    assert '<ac:link><ri:page ri:content-title="Other Page" /></ac:link>' in md
    assert "| A | B |\n|---|---|\n| 1 | x\\|y |" in md
    assert "![pic](a.png)" in md
    assert "> quoted" in md
    assert "1\\. not a list" in md


def test_round_trip_is_stable():
    md = storage_to_markdown(STORAGE)
    assert storage_to_markdown(markdown_to_storage(md)) == md
    assert normalize(md) == md


def test_preserved_macros_survive_round_trip():
    storage = markdown_to_storage(storage_to_markdown(STORAGE))
    assert '<ac:structured-macro ac:name="info">' in storage
    assert '<ac:link><ri:page ri:content-title="Other Page" /></ac:link>' in storage
    assert '<ri:attachment ri:filename="a.png" />' in storage


def test_code_block_becomes_code_macro():
    storage = markdown_to_storage("```bash\necho hi && ls\n```\n")
    assert storage == (
        '<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">bash'
        "</ac:parameter><ac:plain-text-body><![CDATA[echo hi && ls]]></ac:plain-text-body>"
        "</ac:structured-macro>\n"
    )


def test_code_macro_with_extra_parameters_is_kept_verbatim():
    storage = (
        '<ac:structured-macro ac:name="code"><ac:parameter ac:name="title">T</ac:parameter>'
        "<ac:plain-text-body><![CDATA[x]]></ac:plain-text-body></ac:structured-macro>"
    )
    md = storage_to_markdown(storage)
    assert md.startswith("```confluence\n")
    assert markdown_to_storage(md).strip() == (
        '<ac:structured-macro ac:name="code"><ac:parameter ac:name="title">T</ac:parameter>'
        "<ac:plain-text-body>x</ac:plain-text-body></ac:structured-macro>"
    )


@pytest.mark.parametrize(
    "markdown",
    [
        "# Heading\n\nSome *emphasis* and **strong** and ~~gone~~ text.\n",
        "- a\n- b\n  1. c\n  2. d\n",
        "| a | b |\n|---|---|\n| `x` | [l](https://x.y) |\n",
        "> quote\n>\n> - item\n",
        "Text with <u>underline</u> and H<sub>2</sub>O.\n",
        "![remote](https://img.example/x.png)\n",
        "````\ncode with ``` fence\n````\n",
        "Escapes: \\* \\_ \\[ \\] \\<tag> and a\\\\b\n",
    ],
)
def test_normalize_is_idempotent(markdown):
    once = normalize(markdown)
    assert normalize(once) == once


def test_complex_table_is_preserved_raw():
    storage = '<table><tbody><tr><td colspan="2">wide</td></tr></tbody></table>'
    md = storage_to_markdown(storage)
    assert md.startswith("```confluence\n<table>")


def test_empty():
    assert storage_to_markdown("") == ""
    assert markdown_to_storage("") == ""


def test_cloud_editor_image_markup():
    # what the Confluence Cloud editor stores for an inserted image
    storage = (
        '<p><ac:image ac:align="center" ac:layout="center" ac:local-id="img1" ac:alt="red.png" '
        'ac:width="80"><ri:attachment ri:filename="red pic.png" ri:version-at-save="3" />'
        "</ac:image></p>"
    )
    md = storage_to_markdown(storage)
    assert md == "![red.png](red%20pic.png){align=center layout=center width=80}\n"
    assert normalize(md) == md
    assert markdown_to_storage(md) == (
        '<p><ac:image ac:alt="red.png" ac:align="center" ac:layout="center" ac:width="80">'
        '<ri:attachment ri:filename="red pic.png" /></ac:image></p>\n'
    )


def test_image_attribute_with_spaces_is_quoted():
    storage = '<ac:image ac:title="A title"><ri:url ri:value="https://x.y/a.png" /></ac:image>'
    md = storage_to_markdown(storage)
    assert md == '![](https://x.y/a.png){title="A title"}\n'
    assert normalize(md) == md


def test_image_of_another_page_stays_raw():
    storage = (
        '<ac:image><ri:attachment ri:filename="a.png">'
        '<ri:page ri:content-title="Other" /></ri:attachment></ac:image>'
    )
    assert storage_to_markdown(storage) == storage + "\n"
