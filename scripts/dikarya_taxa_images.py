#!/usr/bin/env python3
"""Draw a Taxonomy Blog post's tree images into its folder under taxa/.

Two PNGs, both drawn from the post's Dikarya tree job by the same renderers the
site already uses, so they look like the rest of Dikarya:

  taxa/<Post>/tree.png  the comment-image view (comment_image_service): about
                        25 tips around the focal sequence, 900 px wide. Shown
                        as a figure in the post and offered to Google Images.
  taxa/<Post>/card.png  the 1200x630 link-preview card (social_preview_service).
                        app/taxa/__init__.py uses it as the post's og:image.

The job is the first dikarya.us/job/<id> link in the post unless --job names
another; the focal tip is the tree's sequence of interest unless --tip names
one (exact, or any unique part of a tip name). Copies are written into the post folder (not hot-linked from var/jobs) so
the post keeps its picture even if the job is later edited or deleted. Re-run
it after the tree changes; nothing redraws them automatically.

    .venv/bin/python scripts/dikarya_taxa_images.py Inocybe_flocculosa_stuntzii
    .venv/bin/python scripts/dikarya_taxa_images.py Morchella-ITS --job a5sa
    .venv/bin/python scripts/dikarya_taxa_images.py Inocybe_flocculosa_stuntzii --tip HQ222008
    .venv/bin/python scripts/dikarya_taxa_images.py --all      # every post with a tree link
"""

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Config  # noqa: E402
from app.services import comment_image_service as comment  # noqa: E402
from app.services import social_preview_service as preview  # noqa: E402
from app.services.security_utils import validate_job_id  # noqa: E402

TAXA = ROOT / "taxa"
_JOB_LINK = re.compile(r"""(?:https?://dikarya\.us)?/job/([A-Za-z0-9_.-]+)""")


def first_job(post: Path):
    text = (post / "index.html").read_text(encoding="utf-8", errors="replace")
    for match in _JOB_LINK.finditer(text):
        job = match.group(1).rstrip(".")
        if validate_job_id(job) and (Config.JOB_DIR / job).is_dir():
            return job
    return None


def resolve_tip(job_dir: Path, wanted):
    """The exact tip name for `wanted`: itself, or the one tip containing it."""
    if not wanted:
        return None
    from app.services.artifact_storage import open_artifact
    tree_path = preview._tree_file(job_dir)
    with open_artifact(tree_path, "rt") as handle:
        names = [t.name for t in preview._tips_under(preview.parse_newick(handle.read()))
                 if t.name]
    if wanted in names:
        return wanted
    hits = [n for n in names if wanted.lower() in n.lower()]
    if len(hits) != 1:
        raise SystemExit(f"--tip {wanted!r} matches {len(hits)} tips: {hits[:5]}")
    return hits[0]


def write_png(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, path.stat().st_mode & 0o777 if path.exists() else 0o664)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def draw(name: str, job: str = None, tip: str = None) -> int:
    post = TAXA / name
    if not (post / "index.html").is_file():
        print(f"{name}: no taxa/{name}/index.html", file=sys.stderr)
        return 1
    job = job or first_job(post)
    if not job:
        print(f"{name}: no dikarya.us/job/<id> link with a job directory; skipped")
        return 1
    if not validate_job_id(job) or not (Config.JOB_DIR / job).is_dir():
        print(f"{name}: job {job!r} not found under {Config.JOB_DIR}", file=sys.stderr)
        return 1
    job_dir = Config.JOB_DIR / job
    tip = resolve_tip(job_dir, tip)

    model = comment.build_comment_model(job_dir, tip)
    data, width, height = comment.render_comment_png(model)
    write_png(post / "tree.png", data)
    print(f"{name}: tree.png {width}x{height} from job {job}, "
          f"{model.shown} of {model.total} tips, focal={model.focal_name or '(none)'}")

    if tip:
        # The card renderer takes its focal tip only from the tree state; point
        # it at the chosen tip for this one call.
        original = preview._resolve_focal_name
        preview._resolve_focal_name = lambda state, names: tip
        try:
            card = preview.build_preview_model(job_dir)
        finally:
            preview._resolve_focal_name = original
    else:
        card = preview.build_preview_model(job_dir)
    write_png(post / "card.png", preview.render_preview_png(card))
    print(f"{name}: card.png 1200x630, {card.shown} of {card.total} tips")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("post", nargs="?", help="folder name under taxa/")
    parser.add_argument("--job", help="tree job id (default: first job linked in the post)")
    parser.add_argument("--tip", help="focal tip name (default: the sequence of interest)")
    parser.add_argument("--all", action="store_true", help="every post, each from its first job link")
    args = parser.parse_args(argv)
    if args.all == bool(args.post):
        parser.error("give a post name or --all")
    if args.all:
        status = 0
        for post in sorted(p for p in TAXA.iterdir() if (p / "index.html").is_file()):
            text = (post / "index.html").read_text(encoding="utf-8", errors="replace")
            if not _JOB_LINK.search(text):
                print(f"{post.name}: no tree link; skipped")
                continue
            try:
                if draw(post.name):
                    status = 1
            except Exception as exc:  # one bad tree must not stop the rest
                print(f"{post.name}: failed: {exc}", file=sys.stderr)
                status = 1
        return status
    return draw(args.post, args.job, args.tip)


if __name__ == "__main__":
    sys.exit(main())
