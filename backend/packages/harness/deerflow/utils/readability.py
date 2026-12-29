import logging
import re
import subprocess
from html import escape, unescape
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlparse, uses_relative
from uuid import uuid4

from bs4 import BeautifulSoup
from markdownify import markdownify as md
from readabilipy import simple_json_from_html_string

logger = logging.getLogger(__name__)


class Article:
    url: str

    def __init__(self, title: str, html_content: str, url: str | None = None):
        self.title = title
        self.html_content = html_content
        self.url = url or ""

    def to_markdown(self, including_title: bool = True) -> str:
        markdown = ""
        if including_title:
            markdown += f"# {self.title}\n\n"

        if self.html_content is None or not str(self.html_content).strip():
            markdown += "*No content available*\n"
        else:
            markdown += md(self.html_content)

        return markdown

    def to_message(self) -> list[dict]:
        image_pattern = r"!\[.*?\]\((.*?)\)"

        content: list[dict[str, str]] = []
        markdown = self.to_markdown()

        if not markdown or not markdown.strip():
            return [{"type": "text", "text": "No content available"}]

        parts = re.split(image_pattern, markdown)

        for i, part in enumerate(parts):
            if i % 2 == 1:
                image_url = urljoin(self.url, part.strip())
                content.append({"type": "image_url", "image_url": {"url": image_url}})
            else:
                text_part = part.strip()
                if text_part:
                    content.append({"type": "text", "text": text_part})

        # If after processing all parts, content is still empty, provide a fallback message.
        if not content:
            content = [{"type": "text", "text": "No content available"}]

        return content


_BASE_TAG_RE = re.compile(r"<base", re.IGNORECASE)
_MAIN_LANDMARK_RE = re.compile(r"<main\b|role\s*=\s*['\"]?main\b", re.IGNORECASE)


def _omit_outer_navigation(html: str) -> str:
    """Keep explicit navigation from crowding a page with a real main region."""
    if not _MAIN_LANDMARK_RE.search(html):
        return html
    page = BeautifulSoup(html, "html.parser")
    mains = [tag for tag in page.select("main, [role=main]") if tag.get_text(strip=True)
             and not any(node.has_attr("hidden") or node.get("aria-hidden") == "true" for node in (tag, *tag.parents))]
    if len(mains) != 1:
        return html
    main = mains[0]
    outside = [nav for nav in page.select("nav, [role=navigation]")
               if nav is not main and main not in nav.parents and nav not in main.parents]
    if not outside:
        return html
    for nav in outside:
        if nav.parent is not None:
            nav.decompose()
    return str(page)


def _resolve_html_urls(html: str, url: str) -> str:
    """Resolve destinations before extraction can discard the document's base tag."""
    # A base element requires a literal start-tag prefix. False positives in
    # comments or text elements still go through HTML5 tree construction.
    base = BeautifulSoup(html, "html5lib").find("base", href=True) if _BASE_TAG_RE.search(html) else None
    base_url = url
    if base is not None:
        try:
            candidate = urljoin(url, str(base["href"]).strip())
            # Keep only bases urljoin can resolve relative paths against.
            # Opaque bases fall back to the fetched URL; hierarchical FTP remains valid.
            if urlparse(candidate).scheme in uses_relative:
                base_url = candidate
        except ValueError:
            pass  # An invalid base must not prevent extraction of the page.
    resolver = _DestinationRewriter(html, base_url)
    resolver.feed(html)
    resolver.close()
    return resolver.result()


# Tokenize attributes only inside a start tag identified by HTMLParser. Keeping
# source spans avoids rebuilding malformed markup before jsdom parses it.
_ATTRIBUTE_RE = re.compile(r"""([^\s/>=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]*))?""")


class _DestinationRewriter(HTMLParser):
    # Treat link examples inside text-only elements as data, including nested
    # script-looking text; only the matching closing tag resumes tokenization.
    CDATA_CONTENT_ELEMENTS = ("script", "style", "textarea", "title", "xmp", "iframe", "noembed", "noframes", "plaintext")

    def __init__(self, html: str, base_url: str):
        super().__init__(convert_charrefs=False)
        self.html = html
        self.base_url = base_url
        self.text_element: str | None = None
        self.line_offsets = [0, *(match.end() for match in re.finditer("\n", html))]
        self.replacements: list[tuple[int, int, str]] = []

    def handle_starttag(self, tag, attrs):
        if self.text_element is not None:
            return
        if tag in {"textarea", "title", "xmp", "iframe", "noembed", "noframes", "plaintext"}:
            self.text_element = tag
            return
        attribute = {"a": "href", "img": "src"}.get(tag)
        if attribute is None:
            return
        raw = self.get_starttag_text()
        tag_end = re.match(r"<[^\s/>]+", raw).end()
        for match in _ATTRIBUTE_RE.finditer(raw, tag_end):
            if match.group(1).lower() != attribute:
                continue
            value = match.group(2)
            if value is not None:
                original = unescape(value[1:-1] if value.startswith(('"', "'")) else value)
                try:
                    resolved = urljoin(self.base_url, original.strip())
                except ValueError:
                    return
                if resolved != original:
                    line, column = self.getpos()
                    offset = self.line_offsets[line - 1] + column
                    self.replacements.append((offset + match.start(2), offset + match.end(2), '"' + escape(resolved, quote=True) + '"'))
            else:
                line, column = self.getpos()
                offset = self.line_offsets[line - 1] + column + match.end(1)
                self.replacements.append((offset, offset, '="' + escape(self.base_url, quote=True) + '"'))
            # Browsers use the first duplicate attribute, including a bare one.
            return

    def handle_endtag(self, tag):
        if tag == self.text_element and tag != "plaintext":
            self.text_element = None

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def result(self) -> str:
        parts = []
        cursor = 0
        for start, end, value in self.replacements:
            parts.extend((self.html[cursor:start], value))
            cursor = end
        parts.append(self.html[cursor:])
        return "".join(parts)


class ReadabilityExtractor:
    def extract_article(self, html: str, *, url: str | None = None) -> Article:
        if url:
            html = _resolve_html_urls(html, url)
        html = _omit_outer_navigation(html)
        links = _LinkProtector(html, url or "")
        links.feed(html)
        links.close()
        html = links.result()
        try:
            article = simple_json_from_html_string(html, use_readability=True)
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            stderr = getattr(exc, "stderr", None)
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            stderr_info = f"; stderr={stderr.strip()}" if isinstance(stderr, str) and stderr.strip() else ""
            logger.warning(
                "Readability.js extraction failed with %s%s; falling back to pure-Python extraction",
                type(exc).__name__,
                stderr_info,
                exc_info=True,
            )
            article = simple_json_from_html_string(html, use_readability=False)

        html_content = article.get("content")
        if not html_content or not str(html_content).strip():
            html_content = ""
        elif links.links:
            # Python extraction unwraps anchors; JS may retain them. Restore only
            # markers that survived extraction, never append the original link list.
            content = BeautifulSoup(html_content, "html.parser")
            for text in list(content.find_all(string=True)):
                pieces = re.split(r"(NDTLINK[0-9a-f]{32})", str(text))
                if not any(piece in links.links for piece in pieces):
                    continue
                replacements = []
                for piece in pieces:
                    if piece not in links.links:
                        replacements.append(piece)
                    elif text.find_parent("a") is None:
                        anchor = content.new_tag("a", href=links.links[piece])
                        anchor.string = links.links[piece]
                        replacements.append(anchor)
                    elif not re.sub(r"NDTLINK[0-9a-f]{32}", "", text.find_parent("a").get_text()).strip():
                        replacements.append(links.links[piece])
                text.replace_with(*replacements)
            html_content = str(content)
            html_content = re.sub(r"NDTLINK[0-9a-f]{32}", lambda match: "" if match[0] in links.links else match[0], html_content)

        title = article.get("title")
        if not title or not str(title).strip():
            title = "Untitled"

        return Article(title=title, html_content=html_content, url=url)


class _LinkProtector(_DestinationRewriter):
    """Keep href provenance through lossy extraction without rebuilding input HTML."""

    omitted = {"script", "style", "nav", "header", "footer", "template", "iframe", "noembed", "noframes"}

    def __init__(self, html, page_url=""):
        super().__init__(html, "")
        self.links = {}
        self.anchor = None
        self.skipped = []
        self.omitted_start = None
        self.page_url = page_url

    def handle_starttag(self, tag, attrs):
        if self.text_element is not None:
            return
        if tag in self.omitted:
            if not self.skipped:
                line, column = self.getpos()
                self.omitted_start = self.line_offsets[line - 1] + column
                self.anchor = None
            self.skipped.append(tag)
        if tag == "a":
            href = next((value for name, value in attrs if name == "href"), None)
            line, column = self.getpos()
            offset = self.line_offsets[line - 1] + column
            self._end_anchor(offset)
            self.anchor = (None, offset + len(self.get_starttag_text())) if not self.skipped else None
            replacement_href = None
            try:
                target = urlparse(href or "")
                if not self.skipped and target.scheme in {"http", "https"} and target.hostname and not target.username and not target.password:
                    replacement_href = href
                    if self.page_url and target._replace(fragment="") == urlparse(self.page_url)._replace(fragment=""):
                        # In-page navigation is not another fetchable resource.
                        replacement_href = "#" + quote(target.fragment, safe="")
                        if target.fragment:
                            self.anchor = (replacement_href, offset + len(self.get_starttag_text()))
                    else:
                        self.anchor = (href, offset + len(self.get_starttag_text()))
            except ValueError:
                pass
            if not self.skipped and replacement_href != href:
                raw = self.get_starttag_text()
                for match in _ATTRIBUTE_RE.finditer(raw, re.match(r"<[^\s/>]+", raw).end()):
                    if match.group(1).lower() == "href":
                        value = 'href="' + escape(replacement_href, quote=True) + '"' if replacement_href is not None else ""
                        self.replacements.append((offset + match.start(), offset + match.end(), value))
                        break
        else:
            super().handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.text_element is not None:
            super().handle_endtag(tag)
            self._end_omitted(tag)
            return
        if self.skipped:
            self._end_omitted(tag)
            return
        if tag == "a" and self.anchor:
            line, column = self.getpos()
            offset = self.line_offsets[line - 1] + column
            self._end_anchor(offset)

    def _end_anchor(self, offset):
        if self.anchor is None:
            return
        destination, start = self.anchor
        token = ""
        if destination:
            token = " NDTLINK" + uuid4().hex
            self.links[token.strip()] = destination
        caption = _caption_without_urls(self.html[start:offset])
        self.replacements.append((start, offset, caption + token))
        self.anchor = None

    def _end_omitted(self, tag):
        if self.skipped and self.skipped[-1] == tag:
            self.skipped.pop()
            if not self.skipped:
                line, column = self.getpos()
                end = self.html.find(">", self.line_offsets[line - 1] + column) + 1
                self.replacements.append((self.omitted_start, end, ""))
                self.omitted_start = None

    def close(self):
        super().close()
        if self.omitted_start is not None:
            self.replacements.append((self.omitted_start, len(self.html), ""))
        else:
            self._end_anchor(len(self.html))


def _caption_without_urls(html):
    """Remove URL-shaped captions across text nodes while retaining inline media."""
    tree = BeautifulSoup("<span>" + html + "</span>", "html.parser").span
    nodes = list(tree.find_all(string=True))
    text = "".join(str(node) for node in nodes)
    spans = [(match.start(), match.end()) for match in re.finditer(r"https?://[^\s<>]+", text, re.I)]
    if not spans:
        return html
    offset, span_index = 0, 0
    for node in nodes:
        value = str(node)
        pieces, cursor = [], 0
        while span_index < len(spans) and spans[span_index][1] <= offset:
            span_index += 1
        index = span_index
        while index < len(spans) and spans[index][0] < offset + len(value):
            start, end = spans[index]
            left, right = max(0, start - offset), min(len(value), end - offset)
            pieces.append(value[cursor:left])
            cursor = right
            index += 1
        pieces.append(value[cursor:])
        node.replace_with("".join(pieces))
        offset += len(value)
    return "".join(str(node) for node in tree.contents)
