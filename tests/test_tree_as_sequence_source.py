"""The iNaturalist box also takes a Dikarya tree, whose sequences join the queue.

Someone typed a tree's id (z53r) into it five times on 2026-12-25 and was told
that no iNaturalist user had that name.
"""

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from flask import Flask

from app.config import Config
from app.extensions import db
from app.models import Job, User
from app.services import inaturalist_tree_service as inat
from app.services import job_name_service as names
from app.services.tree_import_service import find_tree, linked_tree_reference

NOT_FOUND = {"type": "not_found", "message": "No iNaturalist user or project was found."}


@pytest.fixture
def trees(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test", SQLALCHEMY_DATABASE_URI="sqlite://")
    monkeypatch.setattr(Config, "JOB_DIR", tmp_path)
    db.init_app(app)
    with app.test_request_context():
        db.create_all()
        db.session.add(User(id=1, email="owner@example.org", password_hash="test"))
        db.session.add(Job(id="z53r", user_id=1, job_dir="z53r", input_type="fasta",
                           status="completed", auto_title="Lepiota"))
        db.session.commit()
        (tmp_path / "z53r" / "input").mkdir(parents=True)
        (tmp_path / "z53r" / "input" / "input_raw.fasta").write_text(
            ">PP1 Lepiota one\nACGT\n>PP2 Lepiota two\nACGA\n>PP3 Lepiota three\nACGC\n")
        yield tmp_path


LINKS = {
    "https://dikarya.us/job/z53r": "z53r", "dikarya.us/job/z53r/view?x=1": "z53r",
    "HTTPS://WWW.Dikarya.us/job/My-Tree#top": "My-Tree", "http://dikarya.us/job/z53r": "z53r",
    "https://dikarya.us/tree": "", "https://dikarya.us/job/": "", "https://dikarya.us.evil.example/job/z53r": "",
    "https://www.inaturalist.org/observations/1": "", "z53r": "", "": "",
}


def test_only_a_dikarya_tree_link_is_read_as_one():
    assert {text: linked_tree_reference(text) for text in LINKS} == LINKS
    assert linked_tree_reference("  dikarya.us/job/z53r ") == "z53r" and linked_tree_reference(None) == ""


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_the_page_reads_tree_links_as_the_server_does():
    page = (Path(__file__).resolve().parents[1] / "app/templates/sequence_entry.html").read_text(encoding="utf-8")
    start = page.index("    function isValidInaturalistInput(value) {")
    script = page[start:page.index("    function getInaturalistBlastLimit", start)] + (
        f"console.log(JSON.stringify({json.dumps(list(LINKS))}.map(isDikaryaTreeLink)))")
    printed = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    assert json.loads(printed) == [bool(ref) for ref in LINKS.values()]


def test_a_tree_is_found_by_id_link_or_custom_url(trees, monkeypatch):
    names.claim("z53r", "Lepiota-Tree", 1)
    monkeypatch.setattr(inat, "resolve_inaturalist_user_or_project", lambda *a, **k: NOT_FOUND)
    for typed in ("z53r", "Z53r", "lepiota-tree", "https://dikarya.us/job/z53r"):
        preview = inat.preview_inaturalist_tree_input(typed)
        assert preview["type"] == "dikarya_tree", typed
        assert preview["dikarya_tree"]["job_id"] == "z53r"
        assert "Tree Lepiota-Tree (Lepiota): 3 sequences." in preview["message"]


def test_the_count_is_what_the_tree_shows(trees):
    (trees / "z53r" / "tree_state.json").write_text(json.dumps({"pruned_taxa": ["PP2 Lepiota two"]}))
    tree = find_tree("z53r")
    assert (tree["sequence_count"], tree["pruned_count"]) == (2, 1)


@pytest.mark.parametrize("change,words", [
    ({"status": "running"}, "still being built"), ({"deleted_at": datetime(2026, 12, 1)}, "no Dikarya tree"),
])
def test_an_unfinished_or_deleted_tree_is_not_offered(trees, change, words):
    job = db.session.get(Job, "z53r")
    for key, value in change.items():
        setattr(job, key, value)
    db.session.commit()
    preview = inat.preview_inaturalist_tree_input("https://dikarya.us/job/z53r")
    assert preview["type"] == "not_found" and words in preview["message"]


def test_a_name_that_is_also_an_inaturalist_user_offers_both(trees, monkeypatch):
    monkeypatch.setattr(inat, "resolve_inaturalist_user_or_project", lambda *a, **k: {
        "type": "user", "scope": {"type": "user", "value": "z53r", "display_name": "z53r"}})
    monkeypatch.setattr(inat, "count_tree_eligible_observations",
                        lambda scope: {"eligible_tree_count": 2})
    preview = inat.preview_inaturalist_tree_input("z53r")
    assert preview["type"] == "user" and preview["dikarya_tree"]["job_id"] == "z53r"
    # Having chosen the user, nothing more is said about the tree.
    assert "dikarya_tree" not in inat.preview_inaturalist_tree_input("z53r", resolved_type="user")


def test_a_tree_named_after_a_genus_does_not_replace_the_genus_hint(trees, monkeypatch):
    names.claim("z53r", "Lepiota", 1)
    monkeypatch.setattr(inat, "resolve_inaturalist_user_or_project", lambda *a, **k: {
        "type": "not_found", "message": "'lepiota' looks like the genus Lepiota.", "taxon_hint": {"id": 47382}})
    preview = inat.preview_inaturalist_tree_input("lepiota")
    assert (preview["type"], preview["taxon_hint"]["id"]) == ("not_found", 47382)
    assert preview["dikarya_tree"]["job_id"] == "z53r"
    assert preview["message"].startswith("'lepiota' looks like the genus") and "also a Dikarya tree" in preview["message"]


def test_a_mistyped_tree_id_is_told_that_no_tree_has_it(trees, monkeypatch):
    monkeypatch.setattr(inat, "resolve_inaturalist_user_or_project", lambda *a, **k: dict(NOT_FOUND))
    preview = inat.preview_inaturalist_tree_input("z35r")
    assert preview["type"] == "not_found" and "No Dikarya tree has that ID" in preview["message"]
    assert "dikarya_tree" not in preview


def test_a_tree_can_be_used_while_inaturalist_is_down(trees, monkeypatch):
    def down(*args, **kwargs):
        raise inat.InatTreeError("iNaturalist did not answer.")
    monkeypatch.setattr(inat, "resolve_inaturalist_user_or_project", down)
    assert inat.preview_inaturalist_tree_input("z53r")["type"] == "dikarya_tree"
    with pytest.raises(inat.InatTreeError):
        inat.preview_inaturalist_tree_input("nobody99")


def test_a_number_is_still_an_observation(trees, monkeypatch):
    asked = []
    monkeypatch.setattr(inat, "fetch_observation", lambda n: asked.append(n) or {"ofvs": []})
    inat.preview_inaturalist_tree_input("123456789")
    assert asked == [123456789]
