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
the folder's creation time otherwise (the file's mtime where that is unknown).
Posts dated the same day are ordered by when their folders were created, so
the index lists posts in the order they were written. Dropping a new folder
into taxa/ is all it takes to list it; nothing here needs editing.

Each post is served with search and link-preview tags added to its <head>
(_with_search_tags): canonical, description, Open Graph/Twitter, BlogPosting
JSON-LD, and og:image from the post's card.png/tree.png, which
scripts/dikarya_taxa_images.py draws from its tree job. TAXONOMY_BLOG.md (repo
root, not in git) is the writing guide that says what a post must carry.
"""
import ctypes
import ctypes.util
import json
import os
import re
import struct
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
# A later underscore segment may also be a provisional code such as WI01
# (Amanita_sinicoflava_WI01_submembranacea), so it allows capitals and digits.
_NAME = re.compile(r"^[A-Z][a-z]+(?:_[A-Za-z0-9][A-Za-z0-9-]*){0,3}(?:-[A-Za-z0-9]+){0,3}$")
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
    created: datetime    # when the folder was made; orders posts within a day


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


# Alan 12/18/26 - The folder's birth time is when the post was first written:
# index.html itself is replaced on every edit, so its own times move, but the
# folder stays. os.stat() has no birth time on Linux before Python 3.15, so this
# asks statx(2) through libc. struct statx keeps stx_mask at offset 0 and
# stx_btime.tv_sec at offset 80; the whole struct is 256 bytes.
_AT_FDCWD = -100
_STATX_BTIME = 0x800
try:
    _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
    _statx = _libc.statx
    _statx.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                       ctypes.c_uint, ctypes.c_void_p)
    _statx.restype = ctypes.c_int
except (OSError, AttributeError):
    _statx = None


def _created_time(path: Path):
    """When path was created, or None where the system does not record it."""
    if _statx is None:
        # macOS/BSD (and Python 3.12+ on Windows) report it in os.stat().
        birth = getattr(os.stat(path), "st_birthtime", None)
    else:
        buf = ctypes.create_string_buffer(256)
        if _statx(_AT_FDCWD, os.fsencode(path), 0, _STATX_BTIME, buf) != 0:
            return None
        mask, = struct.unpack_from("=I", buf.raw, 0)
        if not mask & _STATX_BTIME:
            return None
        birth, = struct.unpack_from("=q", buf.raw, 80)
    if not birth:
        return None
    return datetime.fromtimestamp(birth, tz=timezone.utc)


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
    try:
        created = _created_time(folder)
    except OSError:
        created = None
    published = next(
        (d for d in (_parse_date(reader.meta.get(k)) for k in _DATE_KEYS) if d),
        created or updated,
    )
    updated = max(updated, published)

    page_info = TaxonPage(
        name=folder.name, taxon=taxon, title=title,
        headline=headline, headline_text=headline_text, summary=summary,
        published=published, updated=updated, created=created or published,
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
    # Alan 12/18/26 - Date tags are usually a bare day, so several posts share
    # one; within a day the folder's creation time decides.
    pages.sort(key=lambda p: (p.published.date(), p.created, p.name), reverse=True)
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
        "  <title>Dikarya Taxonomy Blog</title>",
        "  <subtitle>Investigations into fungal taxonomy, identification and "
        "distribution using DNA sequences, morphology and the mycological "
        "literature.</subtitle>",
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
# Alan 12/18/26 - Search and link-preview tags are added when a post is served,
# so every post gets them without its author writing any: canonical URL,
# description, Open Graph/Twitter card, BlogPosting + BreadcrumbList JSON-LD.
# A tag the page already carries is left alone (its own description or
# og:title wins), and nothing is written back to the file. The picture is the
# post's card.png (1200x630 link-preview card) or tree.png (the in-page tree
# figure), drawn by scripts/dikarya_taxa_images.py; else the site default.
_HEAD_END = re.compile(r"</head\s*>", re.IGNORECASE)
_DEFAULT_AUTHOR = {"@type": "Organization", "name": "Dikarya", "url": "https://dikarya.us/"}


def _has_tag(head: str, pattern: str) -> bool:
    return re.search(pattern, head, re.IGNORECASE) is not None


def _meta_content(head: str, key: str):
    for tag in re.findall(r"<meta\b[^>]*>", head, re.IGNORECASE):
        if re.search(r"""(?:name|property)\s*=\s*["']?%s["'\s>/]""" % re.escape(key), tag, re.IGNORECASE):
            found = re.search(r"""\bcontent\s*=\s*(?:(["'])(.*?)\1|([^\s"'>]+))""", tag,
                              re.IGNORECASE | re.DOTALL)
            if found:
                return _squash(found.group(2) if found.group(1) else found.group(3))
    return None


def _post_images(folder: Path, name: str):
    """[(absolute url, width, height)] for card.png then tree.png, or the default."""
    images = []
    for filename in ("card.png", "tree.png"):
        path = folder / filename
        try:
            stat = path.stat()
            with open(path, "rb") as handle:
                header = handle.read(24)
        except OSError:
            continue
        if header[:8] != b"\x89PNG\r\n\x1a\n":
            continue
        width, height = int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")
        url = url_for("taxa.asset", name=name, filename=filename, _external=True)
        images.append((f"{url}?v={int(stat.st_mtime)}", width, height))
    if not images:
        images.append((url_for("static", filename="img/social-preview-default.png",
                               _external=True), 1200, 630))
    return images


def _iso(moment: datetime) -> str:
    if (moment.hour, moment.minute, moment.second) == (0, 0, 0):
        return moment.date().isoformat()
    return moment.isoformat(timespec="seconds")


def _with_search_tags(html: str, info: TaxonPage, folder: Path) -> str:
    match = _HEAD_END.search(html)
    if not match:
        return html
    head = html[:match.start()]
    url = url_for("taxa.page", name=info.name, _external=True)
    index_url = url_for("taxa.index", _external=True)
    description = info.summary or info.headline_text or info.title
    images = _post_images(folder, info.name)
    image_url, image_w, image_h = images[0]
    a = lambda value: escape(str(value), quote=True)  # noqa: E731
    tags = []
    if not _has_tag(head, r"<link\b[^>]*rel\s*=\s*[\"']?canonical"):
        tags.append(f'<link rel="canonical" href="{a(url)}">')
    if not _meta_content(head, "description"):
        tags.append(f'<meta name="description" content="{a(description)}">')
    if not _meta_content(head, "robots"):
        tags.append('<meta name="robots" content="max-image-preview:large">')
    og = {
        "og:type": "article",
        "og:site_name": "Dikarya Taxonomy Blog",
        "og:title": info.title,
        "og:description": description,
        "og:url": url,
        "og:image": image_url,
        "og:image:width": image_w,
        "og:image:height": image_h,
        "og:image:alt": (f"Phylogenetic tree for {info.title}"
                         if "/taxa/" in image_url else "Dikarya"),
        "article:published_time": _iso(info.published),
        "article:modified_time": _iso(info.updated),
    }
    for key, value in og.items():
        # A page's own name="article:published_time" is not a property tag,
        # so the property form is still added beside it.
        present = _has_tag(head, r"""property\s*=\s*["']?%s["'\s>/]""" % re.escape(key))
        if not present:
            tags.append(f'<meta property="{a(key)}" content="{a(value)}">')
    twitter = {
        "twitter:card": "summary_large_image",
        "twitter:title": info.title,
        "twitter:description": description,
        "twitter:image": image_url,
    }
    for key, value in twitter.items():
        if not _meta_content(head, key):
            tags.append(f'<meta name="{a(key)}" content="{a(value)}">')
    if not _has_tag(head, r"application/ld\+json"):
        author_name = _meta_content(head, "author")
        author = {"@type": "Person", "name": author_name} if author_name else _DEFAULT_AUTHOR
        ld = [
            {
                "@context": "https://schema.org",
                "@type": "BlogPosting",
                "headline": info.headline_text or info.title,
                "name": info.title,
                "description": description,
                "url": url,
                "mainEntityOfPage": url,
                "datePublished": _iso(info.published),
                "dateModified": _iso(info.updated),
                "image": [img[0] for img in images],
                "inLanguage": "en",
                "author": author,
                "publisher": _DEFAULT_AUTHOR,
                "isPartOf": {"@type": "Blog", "name": "Dikarya Taxonomy Blog", "url": index_url},
            },
            {
                "@context": "https://schema.org",
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "Dikarya",
                     "item": request.url_root},
                    {"@type": "ListItem", "position": 2, "name": "Taxonomy Blog", "item": index_url},
                    {"@type": "ListItem", "position": 3, "name": info.title, "item": url},
                ],
            },
        ]
        payload = json.dumps(ld, ensure_ascii=False).replace("<", "\\u003c")
        tags.append(f'<script type="application/ld+json">{payload}</script>')
    if not tags:
        return html
    block = "\n<!-- added by Dikarya when served -->\n" + "\n".join(tags) + "\n"
    return html[:match.start()] + block + html[match.start():]


# Keep the review copy outside _NAME so it never enters the index, feed or sitemap.
@bp.route("/taxa/test/")
@bp.route("/taxa/test/<filename>")
def preview(filename="index.html"):
    if not _FILE.fullmatch(filename):
        abort(404)
    response = send_from_directory(_taxa_root() / "test", filename, max_age=0)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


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
    info = _read_page(folder)
    try:
        html = (folder / "index.html").read_text(encoding="utf-8", errors="replace")
    except OSError:
        abort(404)
    if info is not None:
        html = _with_search_tags(html, info, folder)
    response = current_app.make_response(html)
    response.mimetype = "text/html"
    response.cache_control.public = True
    response.cache_control.max_age = 300
    response.add_etag()
    return response.make_conditional(request)


@bp.route("/taxa/<name>/<filename>")
def asset(name, filename):
    if not _NAME.match(name) or not _FILE.match(filename):
        abort(404)
    return send_from_directory(_taxa_root() / name, filename, max_age=3600)
