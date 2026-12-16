"""Conversion between Markdown and Confluence *storage format* (XHTML + macros).

Design goals:

* Deterministic output, so that ``normalize(normalize(x)) == normalize(x)``.
  Change detection and three-way merges run on normalized Markdown, which
  makes them insensitive to purely cosmetic differences.
* Nothing is silently dropped. Confluence constructs that have no Markdown
  equivalent (macros, page links, layouts, complex tables, ...) are preserved
  verbatim: block-level ones inside a fenced code block with the info string
  ``confluence``, inline ones as raw inline XML. Both are written back to
  Confluence unchanged.
"""

from __future__ import annotations

import copy
import re
import xml.etree.ElementTree as ET
from html import escape
from html.entities import name2codepoint
from urllib.parse import unquote, urlparse

from markdown_it import MarkdownIt
from mdit_py_plugins.attrs import attrs_plugin

AC_NS = "http://atlassian.com/content"
RI_NS = "http://atlassian.com/resource/identifier"
AT_NS = "http://atlassian.com/template"
_NAMESPACES = {"ac": AC_NS, "ri": RI_NS, "at": AT_NS}
for _prefix, _uri in _NAMESPACES.items():
    ET.register_namespace(_prefix, _uri)

RAW_FENCE_LANG = "confluence"

_AC = "{" + AC_NS + "}"
_RI = "{" + RI_NS + "}"

# --------------------------------------------------------------------------- #
# Markdown -> storage format
# --------------------------------------------------------------------------- #


def _cdata(text: str) -> str:
    return "<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def _render_fence(self, tokens, idx, options, env) -> str:
    token = tokens[idx]
    info = token.info.strip().split()
    lang = info[0] if info else ""
    content = token.content
    if lang == RAW_FENCE_LANG:
        return content.strip("\n") + "\n"
    return _code_macro(content, lang)


def _render_code_block(self, tokens, idx, options, env) -> str:
    return _code_macro(tokens[idx].content, "")


def _code_macro(content: str, lang: str) -> str:
    if content.endswith("\n"):
        content = content[:-1]
    param = f'<ac:parameter ac:name="language">{escape(lang)}</ac:parameter>' if lang else ""
    return (
        f'<ac:structured-macro ac:name="code">{param}'
        f"<ac:plain-text-body>{_cdata(content)}</ac:plain-text-body>"
        "</ac:structured-macro>\n"
    )


def is_local_ref(src: str) -> bool:
    """A relative image path (not ``https://...``, ``data:...`` or ``/absolute``)."""
    return bool(src) and not urlparse(src).scheme and not src.startswith(("/", "#"))


def attachment_name(src: str) -> str:
    """``img/my%20pic.png`` -> ``my pic.png``: the attachment a local image becomes."""
    return unquote(src.replace("\\", "/").rsplit("/", 1)[-1])


def _render_image(self, tokens, idx, options, env) -> str:
    token = tokens[idx]
    src = token.attrGet("src") or ""
    alt = self.renderInlineAsText(token.children or [], options, env)
    alt_attr = f' ac:alt="{escape(alt)}"' if alt else ""
    if urlparse(src).scheme:
        target = f'<ri:url ri:value="{escape(src)}" />'
    else:
        # Relative paths refer to page attachments (matched by file name).
        filename = attachment_name(src)
        target = f'<ri:attachment ri:filename="{escape(filename)}" />'
    # {align=center width=300} after the image -> ac:align="center" ac:width="300"
    extra = "".join(
        f' ac:{key}="{escape(str(value))}"'
        for key, value in token.attrs.items()
        if key not in ("src", "alt", "id", "class") and _ATTR_NAME_RE.fullmatch(key)
    )
    return f"<ac:image{alt_attr}{extra}>{target}</ac:image>"


_ATTR_NAME_RE = re.compile(r"[A-Za-z][\w-]*")


_CONFLUENCE_TAG_RE = re.compile(
    r"</?(?:ac|ri|at):[A-Za-z][\w:-]*"
    r"(?:\s+[\w:-]+(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'))?)*\s*/?>"
)


def _confluence_tag_rule(state, silent: bool) -> bool:
    """Inline rule: ``<ac:link>`` etc. are raw XML, not ``<scheme:...>`` autolinks."""
    if state.src[state.pos] != "<":
        return False
    match = _CONFLUENCE_TAG_RE.match(state.src, state.pos)
    if not match:
        return False
    if not silent:
        token = state.push("html_inline", "", 0)
        token.content = match.group(0)
    state.pos = match.end()
    return True


def _make_markdown_parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": True, "xhtmlOut": True, "breaks": False})
    md.enable(["table", "strikethrough"])
    md.use(attrs_plugin, after=("image",))
    md.inline.ruler.before("autolink", "confluence_tag", _confluence_tag_rule)
    md.add_render_rule("fence", _render_fence)
    md.add_render_rule("code_block", _render_code_block)
    md.add_render_rule("image", _render_image)
    return md


_MD = _make_markdown_parser()


def markdown_to_storage(markdown: str) -> str:
    """Convert Markdown to Confluence storage format."""
    return _MD.render(markdown).strip() + ("\n" if markdown.strip() else "")


# --------------------------------------------------------------------------- #
# storage format -> Markdown
# --------------------------------------------------------------------------- #

_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")
_CDATA_SPLIT_RE = re.compile(r"(<!\[CDATA\[.*?\]\]>)", re.DOTALL)
_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}


def _fix_entities(fragment: str) -> str:
    """Replace HTML named entities (``&nbsp;``) by numeric ones that XML understands."""

    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in _XML_ENTITIES:
            return match.group(0)
        codepoint = name2codepoint.get(name)
        return f"&#{codepoint};" if codepoint else "&amp;" + name + ";"

    parts = _CDATA_SPLIT_RE.split(fragment)
    return "".join(p if p.startswith("<![CDATA[") else _ENTITY_RE.sub(repl, p) for p in parts)


def parse_storage(storage: str) -> ET.Element:
    ns_decl = " ".join(f'xmlns:{p}="{u}"' for p, u in _NAMESPACES.items())
    return ET.fromstring(f"<root {ns_decl}>{_fix_entities(storage)}</root>")


_NS_DECL_RE = re.compile(r' xmlns:(?:ac|ri|at)="[^"]+"')


def _raw_xml(el: ET.Element) -> str:
    el = copy.copy(el)
    el.tail = None
    return _NS_DECL_RE.sub("", ET.tostring(el, encoding="unicode"))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if tag.startswith("{") else tag


_BLOCK_TAGS = {
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "pre", "blockquote",
    "hr", "table", "div", "section", "dl", "thead", "tbody",
}  # fmt: skip
_AC_BLOCK = {"structured-macro", "macro", "layout", "task-list", "rich-text-body"}
_SIMPLE_INLINE_HTML = {"u", "sub", "sup", "small", "mark", "ins"}

_WS_RE = re.compile(r"[ \t\r\n\f\v]+")
_MD_ESCAPE_RE = re.compile(r"([\\`*_\[\]<])")
_LINE_START_RE = re.compile(r"^([#>+\-=|]|\d+(?=[.)]))", re.MULTILINE)


def _escape_line_start(text: str) -> str:
    """Escape characters that would turn a paragraph line into another block type."""

    def repl(match: re.Match[str]) -> str:
        token = match.group(1)
        if token[0].isdigit():  # "1." -> "1\." (a backslash before a digit is no escape)
            return token + "\\"
        return "\\" + token

    return _LINE_START_RE.sub(repl, text)


def _fence_for(content: str) -> str:
    longest = max((len(m) for m in re.findall(r"`{3,}", content)), default=0)
    return "`" * max(3, longest + 1)


class _StorageToMarkdown:
    def convert(self, root: ET.Element) -> str:
        return "\n\n".join(self.blocks(root)).strip()

    # -- helpers ------------------------------------------------------------
    def is_block(self, el: ET.Element) -> bool:
        tag = el.tag
        if tag.startswith(_AC):
            if _local(tag) == "image":
                return False
            return _local(tag) in _AC_BLOCK or not self._is_inline_ac(el)
        return tag in _BLOCK_TAGS or (tag.startswith("{") and not tag.startswith(_RI))

    @staticmethod
    def _is_inline_ac(el: ET.Element) -> bool:
        return _local(el.tag) in {"link", "emoticon", "placeholder", "inline-comment-marker"}

    @staticmethod
    def text(text: str | None) -> str:
        if not text:
            return ""
        text = _WS_RE.sub(" ", text)
        text = _MD_ESCAPE_RE.sub(r"\\\1", text)
        return re.sub(r"&(?=#?\w+;)", "&amp;", text)

    def blocks(self, el: ET.Element) -> list[str]:
        out: list[str] = []
        buf: list[str] = []

        def flush() -> None:
            para = "".join(buf)
            buf.clear()
            para = re.sub(r"[ \t]*\\\n[ \t]*", "\\\n", para).strip()
            if para:
                out.append(_escape_line_start(para))

        buf.append(self.text(el.text))
        for child in el:
            if self.is_block(child):
                flush()
                block = self.block(child)
                if block.strip():
                    out.append(block)
            else:
                buf.append(self.inline(child))
            buf.append(self.text(child.tail))
        flush()
        return out

    def inline_children(self, el: ET.Element) -> str:
        parts = [self.text(el.text)]
        for child in el:
            parts.append(
                self.inline(child) if not self.is_block(child) else " " + self.block(child) + " "
            )
            parts.append(self.text(child.tail))
        return "".join(parts)

    # -- inline -------------------------------------------------------------
    def inline(self, el: ET.Element) -> str:
        tag = el.tag
        if tag in ("strong", "b"):
            return self._wrap(self.inline_children(el), "**")
        if tag in ("em", "i"):
            return self._wrap(self.inline_children(el), "*")
        if tag in ("s", "del", "strike"):
            return self._wrap(self.inline_children(el), "~~")
        if tag == "code":
            code = _WS_RE.sub(" ", "".join(el.itertext()))
            ticks = "``" if "`" in code else "`"
            pad = " " if code.startswith("`") or code.endswith("`") else ""
            return f"{ticks}{pad}{code}{pad}{ticks}" if code else ""
        if tag == "br":
            return "\\\n"
        if tag == "a":
            href = el.get("href")
            label = self.inline_children(el).strip()
            if not href:
                return label
            return f"[{label or href}]({self._url(href)})"
        if tag == "img":
            src = el.get("src", "")
            return f"![{self.text(el.get('alt', ''))}]({self._url(src)})"
        if tag == _AC + "image":
            image = self._ac_image(el)
            if image is not None:
                return image
            return _raw_xml(el)
        if tag in _SIMPLE_INLINE_HTML:
            inner = self.inline_children(el)
            return f"<{tag}>{inner}</{tag}>" if inner.strip() else ""
        if tag.startswith("{"):
            return _raw_xml(el)
        # span, font, and unknown inline HTML: keep the content only
        return self.inline_children(el)

    @staticmethod
    def _wrap(inner: str, marker: str) -> str:
        stripped = inner.strip()
        if not stripped:
            return inner
        lead = " " if inner[:1].isspace() else ""
        trail = " " if inner[-1:].isspace() else ""
        return f"{lead}{marker}{stripped}{marker}{trail}"

    @staticmethod
    def _url(url: str) -> str:
        url = url.replace(" ", "%20")
        return f"<{url}>" if "(" in url or ")" in url else url

    # managed by Confluence, dropped (re-added by the server on save)
    _IMAGE_DROP = frozenset({_AC + "local-id", _RI + "version-at-save"})

    def _ac_image(self, el: ET.Element) -> str | None:
        """``ac:image`` -> ``![alt](src){align=center width=80}``, or None to keep it raw."""
        children = list(el)
        if len(children) != 1 or len(children[0]):
            return None  # e.g. an attachment of another page (has an ri:page child)
        target = children[0]
        target_attrs = set(target.attrib) - self._IMAGE_DROP
        if target.tag == _RI + "url" and target_attrs == {_RI + "value"}:
            src = target.get(_RI + "value", "")
        elif target.tag == _RI + "attachment" and target_attrs == {_RI + "filename"}:
            src = target.get(_RI + "filename", "")
        else:
            return None
        attrs = []
        for key, value in el.attrib.items():
            if key in self._IMAGE_DROP or key == _AC + "alt":
                continue
            name = _local(key)
            if not key.startswith(_AC) or not _ATTR_NAME_RE.fullmatch(name) or '"' in value:
                return None
            if name in ("id", "class"):
                return None
            plain = re.fullmatch(r"[\w.%:/-]+", value)
            attrs.append(f"{name}={value}" if plain else f'{name}="{value}"')
        alt = self.text(el.get(_AC + "alt", ""))
        image = f"![{alt}]({self._url(src)})"
        return image + "{" + " ".join(attrs) + "}" if attrs else image

    # -- blocks -------------------------------------------------------------
    def block(self, el: ET.Element) -> str:
        tag = el.tag
        if tag == "p":
            return "\n\n".join(self.blocks(el))
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            text = self.inline_children(el).replace("\\\n", " ")
            return "#" * int(tag[1]) + " " + _WS_RE.sub(" ", text).strip()
        if tag == "hr":
            return "---"
        if tag == "pre":
            return self._fenced("".join(el.itertext()), "")
        if tag == "blockquote":
            inner = "\n\n".join(self.blocks(el))
            return "\n".join(("> " + line) if line else ">" for line in inner.split("\n"))
        if tag in ("ul", "ol"):
            return self._list(el)
        if tag == "table":
            return self._table(el) or self._raw_block(el)
        if tag in ("div", "section", "thead", "tbody"):
            return "\n\n".join(self.blocks(el))
        if tag == _AC + "structured-macro" and el.get(_AC + "name") == "code":
            return self._code_macro(el) or self._raw_block(el)
        return self._raw_block(el)

    def _fenced(self, content: str, lang: str) -> str:
        content = content.rstrip("\n")
        fence = _fence_for(content)
        return f"{fence}{lang}\n{content}\n{fence}"

    def _raw_block(self, el: ET.Element) -> str:
        return self._fenced(_raw_xml(el), RAW_FENCE_LANG)

    def _code_macro(self, el: ET.Element) -> str | None:
        lang = ""
        body = None
        for child in el:
            if child.tag == _AC + "parameter":
                if child.get(_AC + "name") == "language":
                    lang = (child.text or "").strip()
                else:
                    return None  # title, linenumbers, ...: keep the macro verbatim
            elif child.tag == _AC + "plain-text-body":
                body = child.text or ""
        if body is None or lang == RAW_FENCE_LANG or " " in lang:
            return None
        return self._fenced(body, lang)

    def _list(self, el: ET.Element) -> str:
        ordered = el.tag == "ol"
        start = int(el.get("start", "1")) if ordered and el.get("start", "1").isdigit() else 1
        items = [li for li in el if li.tag == "li"]
        loose = any(child.tag == "p" for li in items for child in li)
        rendered = []
        for n, li in enumerate(items, start=start):
            marker = f"{n}. " if ordered else "- "
            body = ("\n\n" if loose else "\n").join(self.blocks(li))
            lines = body.split("\n") if body else [""]
            indent = " " * len(marker)
            text = (
                marker
                + lines[0]
                + "".join("\n" + (indent + line if line else "") for line in lines[1:])
            )
            rendered.append(text.rstrip())
        return ("\n\n" if loose else "\n").join(rendered)

    def _table(self, el: ET.Element) -> str | None:
        rows: list[list[str]] = []
        for tr in el.iter("tr"):
            cells = []
            for cell in tr:
                if cell.tag not in ("td", "th"):
                    return None
                if cell.get("colspan", "1") != "1" or cell.get("rowspan", "1") != "1":
                    return None
                content = self._cell(cell)
                if content is None:
                    return None
                cells.append(content)
            rows.append(cells)
        if not rows or any(t.tag == "table" for t in el.iter() if t is not el):
            return None
        width = max(len(r) for r in rows)
        if width == 0:
            return None
        rows = [r + [""] * (width - len(r)) for r in rows]
        lines = ["| " + " | ".join(rows[0]) + " |", "|" + "|".join(["---"] * width) + "|"]
        lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
        return "\n".join(lines)

    def _cell(self, cell: ET.Element) -> str | None:
        children = list(cell)
        if any(self.is_block(c) and c.tag != "p" for c in children):
            return None
        if sum(1 for c in children if c.tag == "p") > 1:
            return None
        text = self.inline_children(cell)
        if "\\\n" in text or "\n" in text.strip():
            return None
        return _WS_RE.sub(" ", text).strip().replace("|", "\\|")


def storage_to_markdown(storage: str) -> str:
    """Convert Confluence storage format to Markdown."""
    if not storage.strip():
        return ""
    md = _StorageToMarkdown().convert(parse_storage(storage))
    return md + "\n" if md else ""


def normalize(markdown: str) -> str:
    """Canonical Markdown for comparisons: a full round trip through storage format."""
    return storage_to_markdown(markdown_to_storage(markdown))


def local_image_refs(markdown: str) -> list[str]:
    """``src`` of every image in the document that points to a relative path."""
    refs: list[str] = []

    def walk(tokens) -> None:
        for token in tokens:
            if token.type == "image":
                src = token.attrGet("src") or ""
                if is_local_ref(src) and src not in refs:
                    refs.append(src)
            if token.children:
                walk(token.children)

    walk(_MD.parse(markdown))
    return refs


_IMAGE_LINK_RE = re.compile(r"(!\[[^\]\n]*\]\()(<[^>\n]+>|[^)\s]+)(\))")


def localize_images(markdown: str, refs: list[str]) -> str:
    """Point attachment images (``![](pic.png)``) back to local paths (``img/pic.png``).

    Confluence only knows attachment file names; ``refs`` are the image paths the
    local file used before, so they survive a pull.
    """
    by_name = {attachment_name(ref): ref for ref in refs if "/" in ref.replace("\\", "/")}
    if not by_name:
        return markdown

    def repl(match: re.Match[str]) -> str:
        target = match.group(2).strip("<>")
        if "/" in target or not is_local_ref(target):
            return match.group(0)
        local = by_name.get(unquote(target))
        return match.group(1) + local + match.group(3) if local else match.group(0)

    return _IMAGE_LINK_RE.sub(repl, markdown)
