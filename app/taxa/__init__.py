"""Standalone taxon pages served at /taxa/<Name>.

Each page is a self-contained folder, <repo>/taxa/<Name>/, holding an
index.html and the data files it fetches (JSON, images). nginx has no static
location for /taxa/, so its catch-all proxy sends these requests here. Pages
are written outside this app (e.g. the Mycena incarnatifolia distribution
report) and copied into place; no template or database is involved.

Names are restricted to Genus or Genus_species style folder names and files to
a flat allow-list of extensions, so nothing outside taxa/ can be reached.
"""
import re
from pathlib import Path

from flask import Blueprint, abort, current_app, send_from_directory

bp = Blueprint("taxa", __name__)

_NAME = re.compile(r"^[A-Z][a-z]+(?:_[a-z][a-z-]*){0,3}$")
_FILE = re.compile(r"^[A-Za-z0-9_-]+\.(?:html|json|css|js|png|jpg|jpeg|webp|svg)$")


def _taxa_root() -> Path:
    return Path(current_app.root_path).parent / "taxa"


@bp.route("/taxa/<name>")
@bp.route("/taxa/<name>/")
def page(name):
    if not _NAME.match(name):
        abort(404)
    folder = _taxa_root() / name
    if not (folder / "index.html").is_file():
        abort(404)
    return send_from_directory(folder, "index.html", max_age=300)


@bp.route("/taxa/<name>/<filename>")
def asset(name, filename):
    if not _NAME.match(name) or not _FILE.match(filename):
        abort(404)
    return send_from_directory(_taxa_root() / name, filename, max_age=3600)
