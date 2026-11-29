"""EPUB index: plain text, paragraphs, table of contents, and the conversion to and from reader positions.

A text position is a character offset into the text of the whole book, with runs of white space counted as one
character. CrossPoint and KOReader address a place as "DocFragment[n]" (n-th spine entry, 1-based) plus an xpath and a
character offset inside a text node. Standard library only.
"""
import html
import io
import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET
from html.entities import name2codepoint
from typing import Optional

BLOCK = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "dd", "dt", "figcaption", "td", "div"}
XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
MAX_XPATH = 120                 # the firmware ignores longer paths


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _fix_entities(raw: str) -> str:
    """Replace named HTML entities (&nbsp; ...) by numbers, the XML parser does not know them."""
    def rep(m):
        n = m.group(1)
        if n in XML_ENTITIES:
            return m.group(0)
        cp = name2codepoint.get(n)
        return f"&#{cp};" if cp else " "
    return re.sub(r"&([A-Za-z][A-Za-z0-9]*);", rep, raw)


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s)


class Chapter:
    __slots__ = ("title", "spine", "fragment")

    def __init__(self, title: str, spine: int, fragment: str):
        self.title, self.spine, self.fragment = title, spine, fragment


class EpubIndex:
    """Spine entries with text, sizes, paragraphs and text nodes, plus the table of contents."""

    def __init__(self, data: bytes):
        z = zipfile.ZipFile(io.BytesIO(data))
        container = ET.fromstring(z.read("META-INF/container.xml"))
        opf_path = container.find(".//{*}rootfile").get("full-path")
        opf = ET.fromstring(z.read(opf_path))
        base = posixpath.dirname(opf_path)
        manifest = {}
        nav_href = ncx_href = None
        for it in opf.find("{*}manifest"):
            manifest[it.get("id")] = it.get("href")
            if "nav" in (it.get("properties") or "").split():
                nav_href = it.get("href")
            if it.get("media-type") == "application/x-dtbncx+xml":
                ncx_href = it.get("href")
        spine_el = opf.find("{*}spine")
        if spine_el.get("toc") in manifest:
            ncx_href = manifest[spine_el.get("toc")]
        self.hrefs = [manifest[i.get("idref")] for i in spine_el if i.get("idref") in manifest]

        def full(h):
            return posixpath.normpath(posixpath.join(base, h))
        self.bytes = [z.getinfo(full(h)).file_size for h in self.hrefs]
        self.lengths, self.paragraphs, self.texts, self.nodes = [], [], [], []
        for h in self.hrefs:
            n, paragraphs, text, nodes = self._parse(z.read(full(h)).decode("utf-8", "replace"))
            self.lengths.append(n)
            self.paragraphs.append(paragraphs)
            self.texts.append(text)
            self.nodes.append(nodes)
        self.total = sum(self.lengths)
        self.chapters = self._toc(z, base, nav_href, ncx_href)

    @staticmethod
    def _parse(raw: str):
        """Text of one spine entry, its paragraphs [(start, xpath)] and the raw text nodes of each paragraph."""
        try:
            root = ET.fromstring(_fix_entities(raw))
        except ET.ParseError:
            txt = norm_ws(html.unescape(re.sub(r"<[^>]+>", " ", raw)))
            return len(txt), [], txt, {}
        body = next((e for e in root.iter() if _local(e.tag) == "body"), root)
        paragraphs, pos, parts, nodes = [], 0, [], {}

        def children(el):
            count, out = {}, []
            for k in el:
                t = _local(k.tag)
                if not t:
                    continue
                count[t] = count.get(t, 0) + 1
                out.append((k, f"{t}[{count[t]}]"))
            return out

        def has_block_child(el):
            return any(_local(k.tag) in BLOCK for k in el)

        def first_text(el, path):
            if el.text and el.text.strip():
                return path + "/text()[1].0"
            for k, step in children(el):
                r = first_text(k, path + "/" + step)
                if r:
                    return r
            return None

        def text_nodes(el, path, out):
            # Counting as in the CrossPoint firmware: text()[n] is the text after the (n-1)th child element.
            if el.text:
                out.append((f"{path}/text()[1]", el.text))
            for n, (k, step) in enumerate(children(el), 2):
                text_nodes(k, path + "/" + step, out)
                if k.tail:
                    out.append((f"{path}/text()[{n}]", k.tail))
            return out

        def walk(el, path):
            nonlocal pos
            if _local(el.tag) in BLOCK and not has_block_child(el):
                content = norm_ws("".join(el.itertext()))
                if content.strip():
                    paragraphs.append((pos, first_text(el, path) or path))
                    nodes[pos] = text_nodes(el, path, [])
                pos += len(content)
                parts.append(content)
                return
            if el.text:
                parts.append(norm_ws(el.text))
                pos += len(parts[-1])
            for k, step in children(el):
                walk(k, path + "/" + step)
                if k.tail:
                    parts.append(norm_ws(k.tail))
                    pos += len(parts[-1])

        walk(body, "/body")
        return pos, paragraphs, "".join(parts), nodes

    def _toc(self, z, base, nav_href, ncx_href):
        entries = []
        index = {posixpath.normpath(h): i for i, h in enumerate(self.hrefs)}

        def read(href):
            return z.read(posixpath.normpath(posixpath.join(base, href))).decode("utf-8", "replace")

        def add(title, href, rel):
            h, _, fragment = (href or "").partition("#")
            s = index.get(posixpath.normpath(posixpath.join(rel, h)))
            if s is not None:
                entries.append(Chapter(norm_ws(title).strip(), s, fragment))

        try:
            if nav_href:
                root = ET.fromstring(_fix_entities(read(nav_href)))
                navs = [n for n in root.iter() if _local(n.tag) == "nav"]
                toc = next((n for n in navs if any(k.endswith("type") and v == "toc" for k, v in n.attrib.items())),
                           navs[0] if navs else None)
                for a in (toc.iter() if toc is not None else ()):
                    if _local(a.tag) == "a" and a.get("href"):
                        add("".join(a.itertext()), a.get("href"), posixpath.dirname(nav_href))
            if not entries and ncx_href:
                root = ET.fromstring(_fix_entities(read(ncx_href)))
                for point in root.iter():
                    if _local(point.tag) == "navpoint":
                        label = next((t for t in point.iter() if _local(t.tag) == "text"), None)
                        content = next((t for t in point if _local(t.tag) == "content"), None)
                        if label is not None and content is not None:
                            add(label.text or "", content.get("src"), posixpath.dirname(ncx_href))
        except (ET.ParseError, KeyError):
            pass
        entries.sort(key=lambda c: c.spine)
        return entries

    # ------------------------------------------------------------ lookups
    def before(self, spine: int) -> int:
        return sum(self.lengths[:spine])

    def percent(self, spine: int, share: float) -> float:
        """Progress as the reader shows it: share of the bytes of all spine entries."""
        return (sum(self.bytes[:spine]) + share * self.bytes[spine]) / (sum(self.bytes) or 1)

    def spine_at(self, text: float) -> int:
        seen = 0
        for i, n in enumerate(self.lengths):
            if seen + n > text or i == len(self.lengths) - 1:
                return i
            seen += n
        return 0

    def chapter_at(self, spine: int) -> Optional[str]:
        return next((c.title for c in reversed(self.chapters) if c.spine <= spine), None)

    def excerpt(self, text: float, chars: int = 110) -> str:
        s = self.spine_at(text)
        at = int(text - self.before(s))
        return norm_ws(self.texts[s][max(0, at - chars // 2):at + chars // 2]).strip()

    def paragraph_at(self, spine: int, offset: float):
        """(start, xpath) of the paragraph containing offset, the first one before any text."""
        hit = None
        for start, path in self.paragraphs[spine]:
            if hit is None or start <= offset:
                hit = (start, path)
            else:
                break
        return hit

    def exact_xpath(self, spine: int, offset: float) -> Optional[str]:
        """xpath with the character offset inside its text node, None outside of a paragraph."""
        p = self.paragraph_at(spine, offset)
        want = int(offset - p[0]) if p else -1
        if want < 0:
            return None
        # "want" counts collapsed white space, the firmware counts raw characters.
        seen, blank = 0, False
        for path, raw in self.nodes[spine].get(p[0], ()):
            for i, c in enumerate(raw):
                if c.isspace() and blank:
                    continue
                if seen == want:
                    return f"{path}.{i}"
                blank = c.isspace()
                seen += 1
        return None

    def offset_from_xpath(self, spine: int, xpath: str) -> Optional[float]:
        """Text offset in a spine entry for an xpath reported by a reader."""
        m = re.match(r"^/body/DocFragment\[\d+\](/body.*?)(?:\.(\d+))?$", xpath or "")
        if not m:
            return None
        rest, char = m.group(1), int(m.group(2) or 0)
        t = re.match(r"^(.*)/text\(\)(?:\[(\d+)\])?$", rest)
        wanted = f"{t.group(1)}/text()[{t.group(2) or 1}]" if t else None
        bare = t.group(1) if t else rest
        for start, path in self.paragraphs[spine]:
            own = re.sub(r"/text\(\)(\[\d+\])?\.\d+$", "", path)
            nodes = self.nodes[spine].get(start, ())
            if not (any(p == wanted for p, _ in nodes) or bare == own or bare.startswith(own + "/") or own.startswith(bare + "/")):
                continue
            seen, blank = 0, False
            for p, raw in nodes:
                for i, c in enumerate(raw):
                    if p == wanted and i >= char:
                        return start + seen
                    if c.isspace() and blank:
                        continue
                    blank = c.isspace()
                    seen += 1
                if p == wanted:
                    return start + seen
            return start + char
        return None


def to_reader(epub: EpubIndex, text: float) -> dict:
    """Text position -> what crosspoint-sync stores: the CrossPoint position plus the overall percentage."""
    spine = epub.spine_at(text)
    offset = max(0.0, text - epub.before(spine))
    length = epub.lengths[spine] or 1
    pages = max(1, round(epub.lengths[spine] / 650))
    paragraph = epub.paragraph_at(spine, offset)
    xpath, at = None, offset
    if paragraph:
        prefix = f"/body/DocFragment[{spine + 1}]"
        exact = epub.exact_xpath(spine, offset)
        if exact is None:               # in the white space between two paragraphs: the next one
            following = next((q for q in epub.paragraphs[spine] if q[0] >= offset), None)
            if following and following[0] - offset < 40:
                paragraph = following
                exact = epub.exact_xpath(spine, following[0])
                at = offset = following[0]
        if exact and len((prefix + exact).encode()) <= MAX_XPATH:
            xpath = prefix + exact
        else:
            at = paragraph[0]
            if len((prefix + paragraph[1]).encode()) <= MAX_XPATH:
                xpath = prefix + paragraph[1]
    share = min(1.0, at / length)
    position = {"pctQ": int(round(epub.percent(spine, share) * 1_000_000)), "spine": spine,
                "page": min(pages - 1, int(share * pages)), "pages": pages}
    if xpath:
        position["xpath"] = xpath
    return {"position": position, "percentage": round(position["pctQ"] / 1_000_000, 6)}


def from_reader(epub: EpubIndex, position: Optional[dict], progress: str, percentage: float) -> float:
    """What a reader reported -> text position. Falls back from the exact place to the page and to the percentage."""
    position = position or {}
    spine, xpath = position.get("spine"), position.get("xpath") or progress or ""
    if not isinstance(spine, int):
        m = re.match(r"^/body/DocFragment\[(\d+)\]", xpath)          # plain KOSync client such as KOReader
        spine = int(m.group(1)) - 1 if m else None
    if isinstance(spine, int) and 0 <= spine < len(epub.lengths):
        offset = epub.offset_from_xpath(spine, xpath)
        if offset is None and position.get("pages"):
            offset = epub.lengths[spine] * min(1.0, position.get("page", 0) / position["pages"])
        if offset is not None:
            return epub.before(spine) + min(float(offset), float(epub.lengths[spine]))
    want, seen = percentage * sum(epub.bytes), 0
    for i, b in enumerate(epub.bytes):
        if seen + b > want or i == len(epub.bytes) - 1:
            return epub.before(i) + epub.lengths[i] * min(1.0, max(0.0, (want - seen) / b if b else 0.0))
        seen += b
    return 0.0
