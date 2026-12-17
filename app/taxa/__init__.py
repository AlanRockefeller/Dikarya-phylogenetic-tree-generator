"""Standalone taxon pages served at /taxa/<Name>, listed at /taxa.

Each page is a self-contained folder, <repo>/taxa/<Name>/, holding an
index.html and the data files it fetches (JSON, images). nginx has no static
location for /taxa/, so its catch-all proxy sends these requests here. Pages
are written outside this app (e.g. the Mycena incarnatifolia distribution
report) and copied into place; no template or database is involved.

Names are restricted to Genus or Genus_species style folder names, optionally
with a hyphenated topic suffix (Morchella-ITS), and files to
a flat allow-list of extensions, so nothing outside taxa/ can be reached.

The index (/taxa), its Atom feed (/taxa/feed.xml) and the sitemap entries are
built from the pages themselves: each page's <title>, first <h1> and
description meta tag, dated by an explicit date meta tag when it has one and by
the file's mtime otherwise. Dropping a new folder into taxa/ is all it takes to
list it; nothing here needs editing.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
from html.parser import HTMLParser
from pathlib import Path

from flask import (Blueprint, Response, abort, current_app, redirect,
                   render_template, request, send_from_directory, url_for)
from markupsafe import Markup

bp = Blueprint("taxa", __name__)

# Alan 12/16/26 - A page may add a topic suffix after a hyphen, which may be
# capitalised (Morchella-ITS); still letters and digits only, so no dot or slash.
_NAME = re.compile(r"^[A-Z][a-z]+(?:_[a-z][a-z-]*){0,3}(?:-[A-Za-z0-9]+){0,3}$")
_FILE = re.compile(r"^[A-Za-z0-9_-]+\.(?:html|json|css|js|png|jpg|jpeg|webp|svg)$")

# Only the head and the opening of a page are read for the listing.
_READ_LIMIT = 256 * 1024
_SUMMARY_LIMIT = 400

# Meta tags consulted for the summary, in order of preference. claude:search is
# what the current pages carry; a plain description wins when a page has one.
_DESCRIPTION_KEYS = ("description", "og:description", "claude:search")
_DATE_KEYS = ("article:published_time", "date", "dcterms.created", "dc.date")


def _taxa_root() -> Path:
    return Path(current_app.root_path).parent / "taxa"


@dataclass(frozen=True)
class TaxonPage:
    name: str            # folder name, e.g. Mycena_incarnatifolia
    taxon: str           # folder name as a taxon, e.g. Mycena incarnatifolia
    title: str           # the page's <title>
    headline: Markup     # first <h1>, with only <i>/<em> kept
    headline_text: str
    summary: str
    published: datetime
    updated: datetime


# Tags that end an open <p> whose </p> was left out (HTML allows omitting it).
_P_CLOSING_START = frozenset({
    "address", "article", "aside", "blockquote", "details", "div", "dl",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hr", "main", "nav", "ol", "p", "pre",
    "section", "table", "ul",
})
# The end of any element that is not phrasing content ends an open <p> too: it
# can only be an element enclosing the paragraph (nav, form, td, li, div...).
# Closing inline tags (</a>, </i>) leave it open.
_PHRASING = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "big", "button", "cite", "code", "data",
    "del", "dfn", "em", "font", "i", "ins", "kbd", "label", "mark", "nobr",
    "output", "q", "rp", "rt", "ruby", "s", "samp", "select", "small", "span",
    "strike", "strong", "sub", "sup", "textarea", "time", "tt", "u", "var",
    # Embedded and void phrasing content.
    "area", "audio", "br", "canvas", "embed", "iframe", "img", "input", "map",
    "math", "meter", "noscript", "object", "picture", "progress", "source",
    "svg", "track", "video", "wbr",
})
# Inline SVG/MathML: their child elements (path, g, title, text...) are not
# HTML, so they neither end the paragraph nor contribute text to it.
_FOREIGN = frozenset({"svg", "math"})


class _PageReader(HTMLParser):
    """Collect <title>, meta tags, the first <h1> and the first paragraph."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = []
        self.meta = {}
        self.h1 = []          # list of (kind, text): ("text", s) / ("i", "") / ("/i", "")
        self.paragraph = []
        self._in = None       # "title" | "h1" | "p"
        self._h1_done = False
        self._p_done = False
        self._skip = 0        # inside <script>/<style>
        self._foreign = 0     # inside <svg>/<math>

    def handle_startendtag(self, tag, attrs):
        # HTMLParser's default runs the start and then the end handler, and an
        # end tag is what closes the first paragraph: <br/> or an <img/> in it
        # used to cut the summary short. A self-closed element has no content,
        # so only its start matters -- except that <script/> and <style/> must
        # not open a skip that no end tag will close.
        if tag in ("script", "style") or tag in _FOREIGN or self._foreign:
            return
        self.handle_starttag(tag, attrs)
        if tag in ("i", "em") and self._in == "h1":
            self.h1.append(("/i", ""))
        # Alan 12/16/26 - A self-closed <title/>, <h1/> or <p/> has no content
        # and no end tag: close what it opened, or every later text node is
        # read into it. Not marked done, so the real one further on still counts.
        elif tag in ("title", "h1", "p") and self._in == tag:
            self._in = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
            return
        if tag in _FOREIGN:
            self._foreign += 1
            return
        if self._foreign:
            return
        attrs = dict(attrs)
        if self._in == "p" and tag in _P_CLOSING_START:
            self._in = None
            self._p_done = True
        if tag == "meta":
            key = (attrs.get("name") or attrs.get("property") or "").strip().lower()
            if key and key not in self.meta and attrs.get("content"):
                self.meta[key] = attrs["content"]
        elif tag == "title" and not self.title:
            self._in = "title"
        elif tag == "h1" and not self._h1_done:
            self._in = "h1"
        elif tag == "p" and self._h1_done and not self._p_done and self._in is None:
            self._in = "p"
        elif tag in ("i", "em") and self._in == "h1":
            self.h1.append(("i", ""))
        elif tag == "br" and self._in == "h1":
            # A line break in a heading separates words.
            self.h1.append(("text", " "))
        elif tag == "br" and self._in == "p":
            self.paragraph.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in _FOREIGN:
            self._foreign = max(0, self._foreign - 1)
        elif self._foreign:
            return
        elif tag in ("i", "em") and self._in == "h1":
            self.h1.append(("/i", ""))
        elif tag == "title" and self._in == "title":
            self._in = None
        elif tag == "h1" and self._in == "h1":
            self._in = None
            self._h1_done = True
        elif self._in == "p" and tag not in _PHRASING:
            self._in = None
            self._p_done = True

    def handle_data(self, data):
        if self._skip or self._foreign:
            return
        if self._in == "title":
            self.title.append(data)
        elif self._in == "h1":
            self.h1.append(("text", data))
        elif self._in == "p":
            self.paragraph.append(data)


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + "…"


def _headline(parts) -> tuple[Markup, str]:
    """Rebuild the <h1> as escaped text with only balanced <i> tags kept."""
    html, plain, depth = [], [], 0
    for kind, text in parts:
        if kind == "text":
            html.append(escape(re.sub(r"\s+", " ", text)))
            plain.append(text)
        elif kind == "i":
            html.append("<i>")
            depth += 1
        elif kind == "/i" and depth:
            html.append("</i>")
            depth -= 1
    html.append("</i>" * depth)
    return Markup("".join(html).strip()), _squash("".join(plain))


def _parse_date(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# name -> ((mtime_ns, size), TaxonPage). Pages change rarely; this keeps the
# index from re-parsing every page on every request.
_cache: dict = {}


def _read_page(folder: Path):
    index = folder / "index.html"
    try:
        stat = index.stat()
    except OSError:
        return None
    key = (stat.st_mtime_ns, stat.st_size)
    cached = _cache.get(folder.name)
    if cached and cached[0] == key:
        return cached[1]

    try:
        with open(index, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(_READ_LIMIT)
    except OSError:
        return None
    reader = _PageReader()
    try:
        reader.feed(text)
    except Exception:
        current_app.logger.warning("Taxa index: could not parse %s", folder.name)
        return None

    taxon = folder.name.replace("_", " ")
    title = _squash("".join(reader.title)) or taxon
    headline, headline_text = _headline(reader.h1)
    summary = ""
    for meta_key in _DESCRIPTION_KEYS:
        if reader.meta.get(meta_key):
            summary = _squash(reader.meta[meta_key])
            break
    if not summary:
        summary = _squash("".join(reader.paragraph))
    summary = _truncate(summary, _SUMMARY_LIMIT)

    updated = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    published = next(
        (d for d in (_parse_date(reader.meta.get(k)) for k in _DATE_KEYS) if d),
        updated,
    )
    updated = max(updated, published)

    page_info = TaxonPage(
        name=folder.name, taxon=taxon, title=title,
        headline=headline, headline_text=headline_text, summary=summary,
        published=published, updated=updated,
    )
    _cache[folder.name] = (key, page_info)
    return page_info


def list_taxon_pages() -> list:
    """Every published taxon page, newest first."""
    root = _taxa_root()
    try:
        folders = [p for p in root.iterdir() if p.is_dir() and _NAME.match(p.name)]
    except OSError:
        return []
    pages = [p for p in (_read_page(f) for f in folders) if p is not None]
    # Alan 12/16/26 - Forget folders that have been removed.
    present = {f.name for f in folders}
    for name in [n for n in list(_cache) if n not in present]:
        _cache.pop(name, None)
    pages.sort(key=lambda p: (p.published, p.name), reverse=True)
    return pages


# strict_slashes=False, so /taxa/ still answers but url_for gives /taxa.
@bp.route("/taxa", strict_slashes=False)
def index():
    pages = list_taxon_pages()
    response = current_app.make_response(render_template("taxa/index.html", pages=pages))
    response.cache_control.public = True
    response.cache_control.max_age = 300
    return response


@bp.route("/taxa/feed.xml")
def feed():
    pages = list_taxon_pages()
    index_url = url_for("taxa.index", _external=True)
    feed_url = url_for("taxa.feed", _external=True)
    updated = max((p.updated for p in pages), default=datetime.now(timezone.utc))
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        "  <title>Dikarya taxon pages</title>",
        "  <subtitle>DNA-based evidence reviews and distribution maps for "
        "individual fungal taxa.</subtitle>",
        f'  <link rel="alternate" type="text/html" href="{escape(index_url)}"/>',
        f'  <link rel="self" type="application/atom+xml" href="{escape(feed_url)}"/>',
        f"  <id>{escape(index_url)}</id>",
        f"  <updated>{updated.isoformat(timespec='seconds')}</updated>",
        "  <author><name>Dikarya</name></author>",
    ]
    for p in pages:
        url = url_for("taxa.page", name=p.name, _external=True)
        summary = p.headline_text
        if p.summary:
            summary = f"{summary} {p.summary}".strip()
        lines += [
            "  <entry>",
            f"    <title>{escape(p.title)}</title>",
            f'    <link rel="alternate" type="text/html" href="{escape(url)}"/>',
            f"    <id>{escape(url)}</id>",
            f"    <published>{p.published.isoformat(timespec='seconds')}</published>",
            f"    <updated>{p.updated.isoformat(timespec='seconds')}</updated>",
            f"    <summary>{escape(summary)}</summary>",
            "  </entry>",
        ]
    lines.append("</feed>")
    response = Response("\n".join(lines) + "\n", mimetype="application/atom+xml")
    response.cache_control.public = True
    response.cache_control.max_age = 300
    return response


# A page's canonical URL ends in a slash. Pages are written outside this app
# and may load their data relatively (fetch("points.json"), <img src="map.png">);
# served at /taxa/Name, those would resolve against /taxa/ and 404. url_for
# (sitemap, feed, index) gives the slash form, and the slash-less form, which
# older links use, redirects to it once the page is known to exist.
@bp.route("/taxa/<name>/", strict_slashes=False)
def page(name):
    if not _NAME.match(name):
        abort(404)
    folder = _taxa_root() / name
    if not (folder / "index.html").is_file():
        abort(404)
    if not request.path.endswith("/"):
        target = url_for("taxa.page", name=name)
        if request.query_string:
            target += "?" + request.query_string.decode("latin-1")
        return redirect(target, code=301)
    return send_from_directory(folder, "index.html", max_age=300)


@bp.route("/taxa/<name>/<filename>")
def asset(name, filename):
    if not _NAME.match(name) or not _FILE.match(filename):
        abort(404)
    return send_from_directory(_taxa_root() / name, filename, max_age=3600)
