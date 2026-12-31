"""Comment images: a picture of the tree to paste into an observation comment.

iNaturalist comments render Markdown and Mushroom Observer comments render
Textile, and both show an image hot-linked from another host. The viewer's
"Comment on iNaturalist / Mushroom Observer" action (and the automatic Mushroom
Observer comment of a one-click tree) gets a PNG from here and a ready-to-paste
snippet that links the image to the tree.

The image is the link-preview's tip selection (``social_preview_service``)
around one focal tip, drawn for a comment column rather than a 1200x630 card:

* both sites shrink the image to the column (about 600-650 px on a laptop), so
  what decides legibility is the label size as a share of the image WIDTH --
  ``LABEL_WIDTH_SHARE`` -- not its pixel size;
* the tree drawing gets ``TREE_WIDTH_SHARE`` of the width and labels the rest,
  wrapping onto a second line rather than being cut;
* long branches are broken earlier than in the viewer (``LONG_BRANCH_*``),
  because a 25%-wide drawing of an induced subtree (where dropped nodes merge
  into one longer branch) is squashed by a single outlier.

Images are FROZEN: ``comment_images/comment-<key>.png`` in the job directory,
keyed on the tree's state and the focal tip, never pruned and never
regenerated, so a comment always shows the tree as it was when it was written.
The link under it still goes to the live tree. Unlike ``social/`` these files
are not a cache and must not be deleted.
"""
from __future__ import annotations

import hashlib
import io
import logging
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from app.services.log_context import sanitize_log_text
from app.services.security_utils import validate_safe_file_path
from app.services.social_preview_service import (
    BG, BRANCH, DARK, FOCAL, FOCAL_BAND, GOLD, LABEL, MAX_NEWICK_BYTES, MUTED, RULE,
    PreviewUnavailable, _Node, _display_label, _fit_text, _font,
    _has_branch_lengths, _load_state, _preorder, _resolve_focal_name, _tips_under,
    _tree_file, induced_subtree, parse_newick, select_preview_tips, source_signature,
)

logger = logging.getLogger(__name__)

# Bump when the drawing or the selection changes. Old images stay as they are
# (they are frozen); only new requests get the new drawing.
COMMENT_RENDER_VERSION = 2

COMMENT_WIDTH = 900            # output px; both sites scale it to their column
SCALE = 2                      # drawn at 2x and downsampled, for antialiasing
# Labels at ~2.2% of the width read at ~13-14 px in a laptop comment column.
LABEL_WIDTH_SHARE = 0.022
TREE_WIDTH_SHARE = 0.25
MAX_LABEL_LINES = 2

FULL_TREE_MAX_TIPS = 28        # drawn whole up to here
TARGET_TIPS = 25
CONTEXT_TIPS = 4

# Long-branch breaks: the viewer's rule (_findLongBranchBreaks in
# tree_viewer_phylotree_v2.js) with lower thresholds, applied to the DRAWN
# subtree. The viewer's stays 25% / 6x; see the module docstring for why this
# one breaks earlier.
LONG_BRANCH_DEPTH_SHARE = 0.15
LONG_BRANCH_OUTLIER_RATIO = 4.0
LONG_BRANCH_DRAWN_RATIO = 2.0
LONG_BRANCH_MAX_BREAKS = 3
LONG_BRANCH_MIN_GAIN = 1.25
ZERO_LENGTH_EPSILON = 1e-5     # the viewer's ZERO_LENGTH_POLYTOMY_EPSILON

IMAGE_DIRNAME = "comment_images"
IMAGE_PREFIX = "comment-"
IMAGE_KEY_RE = re.compile(r"^[0-9a-f]{20}$")

SUPPORT_NAMES = {
    "BS": "bootstrap",
    "PP": "posterior probability",
    "SH": "SH-like local support",
    "ALRT": "SH-aLRT",
    "UFBOOT": "UFBoot",
    "ALRT_UFBOOT": "SH-aLRT / UFBoot",
    "mixed": "support",
}
METHOD_NAMES = {
    "iqtree": "IQ-TREE",
    "iqtree_fast": "IQ-TREE Quick Tree",
    "raxml": "RAxML-NG",
    "fasttree": "FastTree",
    "mrbayes": "MrBayes",
    "nj": "Neighbor joining",
}


@dataclass
class CommentModel:
    root: _Node
    focal: Optional[_Node]
    labels: Dict[int, str]           # id(tip) -> display label
    types: Dict[int, str]            # id(tip) -> type status, for type tips
    shown: int
    total: int
    mode: str
    support_name: Optional[str]      # "SH-aLRT / UFBoot", ...
    method_name: Optional[str]       # "IQ-TREE", ...
    focal_name: Optional[str]        # the focal tip's tree name
    breaks: Dict[int, float] = field(default_factory=dict)  # id(node) -> true length


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

def _strip_reversed(name: str) -> str:
    return name[3:] if name.startswith("_R_") else name


def _job_details(job_dir: Path) -> Dict[str, Any]:
    import json
    path = job_dir / "input_info.json"
    if not validate_safe_file_path(path, job_dir):
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _support_values(root: _Node) -> Tuple[List[float], bool]:
    values: List[float] = []
    dual = False
    for node in _preorder(root):
        if not node.children or node.support is None:
            continue
        parts = str(node.support).split("/")
        if len(parts) > 1:
            dual = True
        try:
            values.append(float(parts[-1]))
        except ValueError:
            continue
    return values, dual


def _describe_method(job_dir: Path, full: _Node) -> Tuple[Optional[str], Optional[str]]:
    """(method name, support name) for the caption; (None, None) when unknown."""
    try:
        from app.services.tree_analysis_service import (
            _classify_support, _normalize_tree_method, resolve_tree_support_context,
        )
        context = resolve_tree_support_context(job_dir)
        method = context.get("tree_method") or ""
        values, dual = _support_values(full)
        kind = _classify_support(values, dual, method, bool(context.get("alrt_only")))
        return METHOD_NAMES.get(_normalize_tree_method(method)), SUPPORT_NAMES.get(kind)
    except Exception as exc:  # display only: a caption without it is still right
        logger.warning("event=comment_image.method_unresolved error=%s", type(exc).__name__)
        return None, None


def _type_status_by_name(job_dir: Path, details: Dict[str, Any], names: List[str]) -> Dict[str, str]:
    try:
        from app.services.type_specimen_service import resolve_tip, type_specimens_for_job
        job_types = type_specimens_for_job(job_dir, details.get("sequence_metadata"))
        out = {}
        for name in names:
            info = resolve_tip(name, job_types)
            status = str((info or {}).get("status") or "").strip()
            if status:
                out[name] = status
        return out
    except Exception as exc:
        logger.warning("event=comment_image.types_unresolved error=%s", type(exc).__name__)
        return {}


def build_comment_model(job_dir: Path, focal_name: Optional[str] = None) -> CommentModel:
    """The drawn subtree around `focal_name` (default: the sequence of interest)."""
    tree_path = _tree_file(job_dir)
    if tree_path is None:
        raise PreviewUnavailable("no tree file")
    from app.services.artifact_storage import open_artifact
    with open_artifact(tree_path, "rt") as handle:
        text = handle.read(MAX_NEWICK_BYTES + 1)
    if len(text) > MAX_NEWICK_BYTES or not text.strip():
        raise PreviewUnavailable("tree file unusable")
    full = parse_newick(text)
    tips = _tips_under(full)
    if len(tips) < 2:
        raise PreviewUnavailable("fewer than two tips")

    state = _load_state(job_dir)
    renames = state.get("renames") if isinstance(state.get("renames"), dict) else {}
    if focal_name:
        focal = next((t for t in tips if t.name == focal_name), None)
        if focal is None:
            # The viewer's Newick parser and Biopython can disagree on whether
            # an unquoted "_" is a space; match through that one difference.
            wanted = focal_name.replace("_", " ")
            matches = [t for t in tips if t.name and t.name.replace("_", " ") == wanted]
            focal = matches[0] if len(matches) == 1 else None
        if focal is None:
            raise LookupError("tip not in tree")
    else:
        default = _resolve_focal_name(state, [t.name for t in tips if t.name])
        focal = next((t for t in tips if default and t.name == default), None)

    selected, mode = select_preview_tips(full, focal, full_tree_max=FULL_TREE_MAX_TIPS,
                                         target=TARGET_TIPS, context=CONTEXT_TIPS)
    sub = induced_subtree(full, selected)
    sub_tips = _tips_under(sub)
    labels = {id(t): _display_label(t.name, renames) for t in sub_tips}
    sub_focal = next((t for t in sub_tips if focal is not None and t.source is focal), None)

    details = _job_details(job_dir)
    by_name = _type_status_by_name(job_dir, details, [t.name for t in sub_tips if t.name])
    types = {id(t): by_name[t.name] for t in sub_tips if t.name in by_name}
    method_name, support_name = _describe_method(job_dir, full)
    model = CommentModel(root=sub, focal=sub_focal, labels=labels, types=types,
                         shown=len(sub_tips), total=len(tips), mode=mode,
                         support_name=support_name, method_name=method_name,
                         focal_name=focal.name if focal is not None else None)
    model.breaks = find_long_branch_breaks(sub)
    return model


# ---------------------------------------------------------------------------
# Long-branch breaks
# ---------------------------------------------------------------------------

def _length(node: _Node) -> float:
    value = node.length or 0.0
    return value if value > 0 else 0.0


def _drawn_depth(root: _Node, shortened: Dict[int, float]) -> float:
    deepest = 0.0
    stack = [(root, 0.0)]
    while stack:
        node, depth = stack.pop()
        if not node.children:
            deepest = max(deepest, depth)
        for kid in node.children:
            stack.append((kid, depth + shortened.get(id(kid), _length(kid))))
    return deepest


def find_long_branch_breaks(root: _Node) -> Dict[int, float]:
    """{id(node): true length} of the branches drawn shortened, or {}.

    The viewer's algorithm with this module's thresholds: a branch is broken
    when it exceeds both LONG_BRANCH_OUTLIER_RATIO x the 90th-percentile
    branch and LONG_BRANCH_DEPTH_SHARE of the (already shortened) drawn depth,
    longest first, at most LONG_BRANCH_MAX_BREAKS, and only if the whole tree
    then gains at least LONG_BRANCH_MIN_GAIN in width.
    """
    if not _has_branch_lengths(root):
        return {}
    branches = [n for n in _preorder(root) if n.parent is not None]
    positive = sorted(v for v in (_length(n) for n in branches) if v > ZERO_LENGTH_EPSILON)
    if len(positive) < 5:
        return {}
    q90 = positive[int(math.floor(0.9 * (len(positive) - 1)))]
    drawn = q90 * LONG_BRANCH_DRAWN_RATIO
    full_depth = _drawn_depth(root, {})
    if not full_depth > 0:
        return {}
    shortened: Dict[int, float] = {}
    candidates = sorted((n for n in branches if _length(n) > drawn), key=_length, reverse=True)
    for node in candidates:
        if len(shortened) >= LONG_BRANCH_MAX_BREAKS:
            break
        length = _length(node)
        if (length <= LONG_BRANCH_OUTLIER_RATIO * q90
                or length <= LONG_BRANCH_DEPTH_SHARE * _drawn_depth(root, shortened)):
            break
        shortened[id(node)] = drawn
    if not shortened or full_depth / _drawn_depth(root, shortened) < LONG_BRANCH_MIN_GAIN:
        return {}
    by_id = {id(n): n for n in branches}
    return {key: _length(by_id[key]) for key in shortened}


def _break_drawn_length(root: _Node, breaks: Dict[int, float]) -> Dict[int, float]:
    if not breaks:
        return {}
    positive = sorted(v for v in (_length(n) for n in _preorder(root) if n.parent is not None)
                      if v > ZERO_LENGTH_EPSILON)
    q90 = positive[int(math.floor(0.9 * (len(positive) - 1)))]
    return {key: q90 * LONG_BRANCH_DRAWN_RATIO for key in breaks}


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------

def format_support(raw: Optional[str]) -> Optional[str]:
    """'95.3/100' -> '95/100', '0.987' -> '0.99', '100.0' -> '100'; None if not numeric."""
    if raw is None:
        return None
    parts = str(raw).strip().split("/")
    numbers = []
    for part in parts:
        try:
            value = float(part)
        except ValueError:
            return None
        if value != value or value < 0:
            return None
        numbers.append(value)
    if not numbers:
        return None
    if all(v <= 1.0 for v in numbers):
        return "/".join(f"{v:.2f}".rstrip("0").rstrip(".") if v not in (0.0, 1.0) else str(int(v))
                        for v in numbers)
    return "/".join(str(int(round(v))) for v in numbers)


def _shown_support(node: _Node) -> Optional[str]:
    """The support label drawn for `node`, or None.

    Not on the root or a tip, and not on a zero-length branch: IQ-TREE and
    RAxML write a meaningless 0 there for every arbitrary split of a polytomy,
    and dozens of them buried the real values.
    """
    if not node.children or node.parent is None:
        return None
    if node.length is not None and node.length <= ZERO_LENGTH_EPSILON:
        return None
    return format_support(node.support)


def _format_length(length: float) -> str:
    return f"{float(f'{length:.3g}'):g}"


def _wrap(draw, text: str, font, width: float, indent: float, reserve: float) -> List[str]:
    """At most MAX_LABEL_LINES lines; the last one is cut with an ellipsis.

    `reserve` is room kept free at the end of the last line (the type "T").
    """
    if draw.textlength(text, font=font) + reserve <= width:
        return [text]
    words = text.split(" ")
    line = ""
    index = 0
    while index < len(words):
        trial = (line + " " + words[index]) if line else words[index]
        if draw.textlength(trial, font=font) > width:
            break
        line = trial
        index += 1
    if not line:  # one word wider than the line: cut it, carry the rest
        line = _fit_text(draw, words[0], font, width).rstrip("…")
        rest = text[len(line):].lstrip()
    else:
        rest = " ".join(words[index:])
    if not rest:  # Only the type marker overflowed. Move the last word with it.
        line, _, rest = text.rpartition(" ")
    second = _fit_text(draw, rest, font, width - indent - reserve)
    if not line or not second:
        return [_fit_text(draw, text, font, width - reserve)]
    return [line, second][:MAX_LABEL_LINES]


def _caption_lines(model: CommentModel) -> List[str]:
    if model.mode == "focal":
        first = (f"{model.shown} of {model.total} sequences · "
                 "closest relatives of the highlighted sequence")
    elif model.mode == "overview":
        first = f"Overview · {model.shown} of {model.total} sequences, one per clade"
    else:
        first = f"{model.total} sequences"
    second = []
    if model.method_name:
        second.append(model.method_name)
    if model.support_name and any(_shown_support(n) for n in _preorder(model.root)):
        second.append(f"node labels: {model.support_name}")
    if model.breaks:
        second.append("// branch shortened, true length shown")
    return [first, " · ".join(second)] if second else [first]


def render_comment_png(model: CommentModel) -> Tuple[bytes, int, int]:
    """(png bytes, width, height)."""
    from PIL import Image, ImageDraw

    S = SCALE
    W = COMMENT_WIDTH * S
    font_px = round(COMMENT_WIDTH * LABEL_WIDTH_SHARE) * S
    font, bold = _font(font_px), _font(font_px, True)
    small = _font(round(font_px * 0.7))
    type_font = _font(round(font_px * 0.75), True)
    line_h = round(font_px * 1.22)
    pad = round(font_px * 0.3)
    left, right = 26 * S, W - 22 * S
    top = 22 * S
    gap = 8 * S
    indent = round(font_px * 0.8)

    tips = _tips_under(model.root)
    nodes = list(_preorder(model.root))
    shortened = _break_drawn_length(model.root, model.breaks)

    # x first: label room depends on where each tip ends.
    depth: Dict[int, float] = {}
    if _has_branch_lengths(model.root):
        for node in nodes:
            depth[id(node)] = 0.0 if node.parent is None else (
                depth[id(node.parent)] + shortened.get(id(node), _length(node)))
    else:
        height: Dict[int, int] = {}
        for node in reversed(nodes):
            height[id(node)] = 0 if not node.children else 1 + max(height[id(c)] for c in node.children)
        for node in nodes:
            depth[id(node)] = float(height[id(model.root)] - height[id(node)])
    max_depth = max(depth[id(t)] for t in tips) or 1.0
    # Measure on a scratch canvas, then size the real one.
    scratch = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    supports = {id(n): text for n in nodes if (text := _shown_support(n))}
    # Support labels sit left of their node, so the tree starts after the widest
    # one rather than letting the labels near the root run off the image.
    inset = max((scratch.textlength(t, font=small) for t in supports.values()), default=0)
    tree_left = left + inset + (4 * S if inset else 0)
    tree_width = (right - left) * TREE_WIDTH_SHARE
    x = {id(n): tree_left + depth[id(n)] / max_depth * tree_width for n in nodes}
    marker_r = round(font_px * 0.32)
    t_width = scratch.textlength("T", font=type_font) + 3 * S
    layout = []
    for tip in tips:
        is_focal = tip is model.focal
        label_x = x[id(tip)] + gap + (marker_r + gap // 2 if is_focal else 0)
        is_type = id(tip) in model.types
        lines = _wrap(scratch, model.labels[id(tip)], bold if (is_focal or is_type) else font,
                      right - label_x, indent, t_width if is_type else 0)
        layout.append((tip, label_x, lines))
    rows_h = sum(len(lines) * line_h + 2 * pad for _, _, lines in layout)

    caption = _caption_lines(model)
    cap_font = _font(round(font_px * 0.78))
    cap_line = round(font_px * 0.78 * 1.35)
    scale_h = round(font_px * 1.6) if _has_branch_lengths(model.root) else 0
    footer_h = 18 * S + max(len(caption) * cap_line, 30 * S) + 14 * S
    H = int(top + rows_h + scale_h + footer_h)

    image = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, W, 5 * S], fill=GOLD)

    # y: each tip's first line centred in its row; parents over first/last child.
    y: Dict[int, float] = {}
    cursor = top
    for tip, _, lines in layout:
        y[id(tip)] = cursor + pad + line_h / 2
        cursor += len(lines) * line_h + 2 * pad
    for node in reversed(nodes):
        if node.children:
            y[id(node)] = (y[id(node.children[0])] + y[id(node.children[-1])]) / 2

    focal_path: Set[int] = set()
    node = model.focal
    while node is not None:
        focal_path.add(id(node))
        node = node.parent

    if model.focal is not None:
        for tip, _, lines in layout:
            if tip is model.focal:
                fy = y[id(tip)] - line_h / 2 - pad + S
                draw.rounded_rectangle([left - 12 * S, fy, right + 10 * S,
                                        fy + len(lines) * line_h + 2 * pad - 2 * S],
                                       radius=6 * S, fill=FOCAL_BAND)

    width = max(2, int(2.2 * S))
    focal_width = int(3.5 * S)
    for on_focal in (False, True):
        for node in nodes:
            if not node.children:
                continue
            ys = [y[id(c)] for c in node.children]
            if not on_focal:
                draw.line([(x[id(node)], min(ys) - width / 2), (x[id(node)], max(ys) + width / 2)],
                          fill=BRANCH, width=width)
            for child in node.children:
                is_focal = id(child) in focal_path
                if is_focal != on_focal:
                    continue
                colour = FOCAL if is_focal else BRANCH
                w = focal_width if is_focal else width
                if is_focal:
                    draw.line([(x[id(node)], y[id(node)]), (x[id(node)], y[id(child)])],
                              fill=FOCAL, width=focal_width)
                draw.line([(x[id(node)], y[id(child)]), (x[id(child)], y[id(child)])],
                          fill=colour, width=w)
                if id(child) in model.breaks:
                    _draw_break(draw, x[id(node)], x[id(child)], y[id(child)], colour,
                                model.breaks[id(child)], small)

    # Support labels: right-aligned just above the branch, ending at its node.
    # Nodes on the focal path go first; a label that would overlap one already
    # drawn is left out rather than printed illegibly over it.
    drawn_boxes: List[Tuple[float, float, float, float]] = []
    ordered = sorted((n for n in nodes if id(n) in supports),
                     key=lambda n: 0 if id(n) in focal_path else 1)
    for node in ordered:
        text = supports[id(node)]
        anchor = (x[id(node)] - 3 * S, y[id(node)] - 3 * S)
        box = draw.textbbox(anchor, text, font=small, anchor="rs")
        if any(box[0] < b[2] and b[0] < box[2] and box[1] < b[3] and b[1] < box[3]
               for b in drawn_boxes):
            continue
        drawn_boxes.append(box)
        draw.text(anchor, text, font=small, fill=MUTED, anchor="rs")

    for tip, label_x, lines in layout:
        is_focal = tip is model.focal
        is_type = id(tip) in model.types
        tx, ty = x[id(tip)], y[id(tip)]
        if is_focal:
            draw.ellipse([tx - marker_r, ty - marker_r, tx + marker_r, ty + marker_r], fill=FOCAL)
        face = bold if (is_focal or is_type) else font
        colour = FOCAL if is_focal else LABEL
        for index, line in enumerate(lines):
            lx = label_x + (indent if index else 0)
            ly = ty + index * line_h
            draw.text((lx, ly), line, font=face, fill=colour, anchor="lm")
            if is_type and index == len(lines) - 1:
                end = lx + draw.textlength(line, font=face) + 2 * S
                draw.text((end, ly - font_px * 0.28), "T", font=type_font, fill=GOLD, anchor="lm")

    if scale_h:
        _draw_scale_bar(draw, left, top + rows_h + scale_h * 0.45, tree_width / max_depth,
                        max_depth, small, width)

    rule_y = H - footer_h + 4 * S
    draw.line([(left, rule_y), (right, rule_y)], fill=RULE, width=S)
    brand_font, site_font = _font(20 * S, True), _font(15 * S)
    mid = rule_y + 12 * S + max(len(caption) * cap_line, 30 * S) / 2
    site_w = draw.textlength("dikarya.us", font=site_font)
    brand_w = draw.textlength("Dikarya", font=brand_font)
    x_site = right - site_w
    x_brand = x_site - 12 * S - brand_w
    r = 6 * S
    x_dot = x_brand - 9 * S - r
    draw.ellipse([x_dot - r, mid - r, x_dot + r, mid + r], fill=GOLD)
    draw.text((x_brand, mid), "Dikarya", font=brand_font, fill=DARK, anchor="lm")
    draw.text((x_site, mid), "dikarya.us", font=site_font, fill=MUTED, anchor="lm")
    cap_top = mid - len(caption) * cap_line / 2 + cap_line / 2
    for index, line in enumerate(caption):
        fitted = _fit_text(draw, line, cap_font, x_dot - r - 20 * S - left)
        if fitted:
            draw.text((left, cap_top + index * cap_line), fitted, font=cap_font, fill=MUTED,
                      anchor="lm")

    out_w, out_h = COMMENT_WIDTH, max(1, round(H / S))
    image = image.resize((out_w, out_h), Image.Resampling.LANCZOS)
    image = image.quantize(colors=96, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue(), out_w, out_h


def _draw_break(draw, x0: float, x1: float, y: float, colour: str, true_length: float, font) -> None:
    """The viewer's '//' across a shortened branch, with its true length above it."""
    S = SCALE
    mid = (x0 + x1) / 2
    h, dx = 6 * S, 3 * S
    for offset in (-dx, dx):
        draw.line([(mid + offset - h / 2, y + h), (mid + offset + h / 2, y - h)], fill=BG, width=4 * S)
        draw.line([(mid + offset - h / 2, y + h), (mid + offset + h / 2, y - h)], fill=colour,
                  width=max(2, int(1.5 * S)))
    draw.text((mid, y - h - 2 * S), _format_length(true_length), font=font, fill=MUTED, anchor="ms")


def _draw_scale_bar(draw, left: float, y: float, px_per_unit: float, max_depth: float,
                    font, width: int) -> None:
    target = max_depth / 5
    if target <= 0:
        return
    exponent = math.floor(math.log10(target))
    unit = 10 ** exponent
    length = min((m * unit for m in (1, 2, 5, 10)), key=lambda v: abs(v - target))
    px = length * px_per_unit
    draw.line([(left, y), (left + px, y)], fill=BRANCH, width=width)
    for end in (left, left + px):
        draw.line([(end, y - 4 * SCALE), (end, y + 4 * SCALE)], fill=BRANCH, width=width)
    draw.text((left + px + 8 * SCALE, y), f"{length:g} substitutions/site", font=font,
              fill=MUTED, anchor="lm")


# ---------------------------------------------------------------------------
# Frozen images + snippets
# ---------------------------------------------------------------------------

def _image_dir(job_dir: Path) -> Path:
    return job_dir / IMAGE_DIRNAME


def image_key(job_dir: Path, focal_name: Optional[str]) -> Optional[str]:
    signature = source_signature(job_dir)
    if signature is None:
        return None
    raw = f"c{COMMENT_RENDER_VERSION}|{signature}|{focal_name or ''}"
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


def image_path(job_dir: Path, key: str) -> Optional[Path]:
    """The stored image for `key`, or None when the key is malformed or unsafe."""
    if not IMAGE_KEY_RE.match(key or ""):
        return None
    directory = _image_dir(job_dir)
    path = directory / f"{IMAGE_PREFIX}{key}.png"
    if directory.is_symlink() or path.is_symlink():
        return None
    if path.exists():
        return path if validate_safe_file_path(path, job_dir) else None
    # Not drawn yet: validate_safe_file_path() only accepts existing files, so
    # check the directory it will be written into instead.
    try:
        directory.resolve().relative_to(job_dir.resolve())
    except (OSError, ValueError):
        return None
    return path


@dataclass
class CommentImage:
    key: str
    width: int
    height: int
    focal_name: Optional[str]
    shown: int
    total: int
    method_name: Optional[str]
    support_name: Optional[str]
    focal_label: Optional[str] = None   # the focal tip as drawn, with any rename


def _publish_once(path: Path, data: bytes) -> bool:
    """Write ``path`` only if it does not exist yet. False if it already did.

    A published image is frozen: hard-linking a finished temp file into place
    fails when the name exists, so a concurrent render never replaces bytes a
    posted comment may already show.
    """
    import os
    import tempfile
    from app.services.artifact_storage import default_file_mode

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".comment.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp_name, default_file_mode())
        try:
            os.link(temp_name, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(temp_name)
        except OSError:
            pass


def ensure_comment_image(job_dir: Path, focal_name: Optional[str] = None) -> CommentImage:
    """Draw (once) and store the frozen image; return what the snippet needs.

    Raises PreviewUnavailable when the job has no drawable tree and LookupError
    when `focal_name` is not a tip of it.
    """
    # The key must name the tree state actually drawn: a tree edit landing
    # between reading the state and computing the key would file the old
    # drawing under the new state's key, frozen there for good.
    for _attempt in range(3):
        signature_before = source_signature(job_dir)
        model = build_comment_model(job_dir, focal_name)
        key = image_key(job_dir, model.focal_name)
        if source_signature(job_dir) == signature_before:
            break
    else:
        raise PreviewUnavailable("tree changed while drawing")
    if key is None:
        raise PreviewUnavailable("no tree file")
    path = image_path(job_dir, key)
    if path is None:
        raise PreviewUnavailable("unsafe image path")
    width = COMMENT_WIDTH
    height = 0
    if path.exists():
        try:
            from PIL import Image
            with Image.open(path) as existing:
                width, height = existing.size
        except Exception:
            height = 0
    if not height:
        data, width, height = render_comment_png(model)
        if not _publish_once(path, data):
            # Another request published this key first; its image is the one
            # comments may already point at, so keep it.
            try:
                from PIL import Image
                with Image.open(path) as existing:
                    width, height = existing.size
            except Exception:
                pass
        logger.info("event=comment_image.created key=%s tips=%d of=%d focal=%s",
                    key, model.shown, model.total,
                    sanitize_log_text(model.focal_name or "-"))
    return CommentImage(key=key, width=width, height=height, focal_name=model.focal_name,
                        shown=model.shown, total=model.total, method_name=model.method_name,
                        support_name=model.support_name,
                        focal_label=model.labels.get(id(model.focal)) if model.focal else None)


def caption_text(image: CommentImage) -> str:
    parts = ["Dikarya phylogenetic tree"]
    detail = [p for p in (image.method_name,
                          f"{image.support_name} support" if image.support_name else None) if p]
    if detail:
        parts[0] += f" ({', '.join(detail)})"
    parts.append(f"{image.total} sequences")
    return " · ".join(parts)


def snippets(image_url: str, tree_url: str, caption: str) -> Dict[str, str]:
    """Markdown for iNaturalist, Textile for Mushroom Observer.

    Both: the image linked to the tree, a caption line, the plain link (which is
    all a reader whose app does not show images gets).
    """
    alt = "Dikarya phylogenetic tree"
    return {
        "markdown": f"[![{alt}]({image_url})]({tree_url})\n\n{caption}\n{tree_url}",
        "textile": f"\"!{image_url}!\":{tree_url}\n\n{caption}\n{tree_url}",
    }


def comment_target_for_job(job_dir: Path, metrics: Any, tip_refs: Any,
                           inat_source_url: Any = None) -> Optional[Dict[str, Any]]:
    """The observation the viewer offers a ready-made comment for, or None.

    Alan 12/30/26 - Only one-click trees record their observation in the job
    metrics, so a tree built from the queue never got the prompt (job o6rw, whose
    sequence of interest is the observation it was made for). Next choice is the
    sequence of interest's own record, which is the tip the picture is drawn
    around; last, the single iNaturalist observation the job was imported from.
    """
    metrics = metrics if isinstance(metrics, dict) else {}
    for site, key in (("inat", "inat_observation_id"), ("mo", "mo_observation_id")):
        try:
            observation_id = int(metrics.get(key) or 0)
        except (TypeError, ValueError):
            observation_id = 0
        if observation_id > 0:
            return {"site": site, "id": observation_id}

    name = str(_load_state(job_dir).get("sequence_of_interest") or "")
    names = (tip_refs or {}).get("names") or {}
    refs = [str(ref).partition(":") for ref in
            (names.get(name) or names.get(_strip_reversed(name)) or [])] if name else []
    for site in ("inat", "mo"):
        for ref_site, _, ident in refs:
            if ref_site == site and ident.isdigit():
                return {"site": site, "id": int(ident)}
    if name:
        # A comment is drawn around the sequence of interest; do not offer it
        # for an observation that is some other tip.
        return None
    match = re.fullmatch(r"https://www\.inaturalist\.org/observations/(\d+)",
                         str(inat_source_url or ""))
    return {"site": "inat", "id": int(match.group(1))} if match else None


def observation_for_tip(job_dir: Path, tip_name: Optional[str]) -> Dict[str, Optional[Dict[str, Any]]]:
    """{"inat": {...}, "mo": {...}} records the tip names (either may be None)."""
    found: Dict[str, Optional[Dict[str, Any]]] = {"inat": None, "mo": None}
    if not tip_name:
        return found
    try:
        from app.services.tip_record_service import tip_refs_for_job
        details = _job_details(job_dir)
        names = tip_refs_for_job(job_dir, details.get("sequence_metadata")).get("names") or {}
    except Exception as exc:
        logger.warning("event=comment_image.refs_unresolved error=%s", type(exc).__name__)
        return found
    refs = names.get(tip_name) or names.get(_strip_reversed(tip_name)) or []
    for ref in refs:
        site, _, ident = str(ref).partition(":")
        if not ident.isdigit():
            continue
        if site == "inat" and found["inat"] is None:
            found["inat"] = {"id": int(ident),
                             "url": f"https://www.inaturalist.org/observations/{ident}"}
        elif site == "mo" and found["mo"] is None:
            found["mo"] = {"id": int(ident), "url": f"https://mushroomobserver.org/{ident}"}
    return found
