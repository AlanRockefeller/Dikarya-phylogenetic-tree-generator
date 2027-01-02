"""Serialization of phylogenetic trees to Newick and NEXUS.

Every tree file under ``var/jobs/<id>/tree`` must be written through this
module. Two Biopython defaults are actively wrong for this project and both are
corrected here:

1. ``Phylo.write()`` formats branch lengths with ``"%1.5f"``, so any branch
   shorter than 5e-6 becomes a hard ``0.00000``. RAxML-NG's minimum branch
   length is 1e-6 and the trees in var/jobs carry nine decimal places with
   hundreds of branches at ~6e-9, so the default silently manufactured
   zero-length branches that read as "identical sequences" downstream.

2. Biopython's NEXUS *writer* emits the ``TaxLabels`` block unquoted and
   space-separated. Fungal labels routinely contain spaces, commas,
   parentheses and semicolons, so a 147-taxon tree came out declaring
   ``NTax=147`` above 800-odd whitespace-separated tokens, and a label
   containing ``(`` or ``;`` terminated the block early. Essentially every
   NEXUS file the site had ever served was malformed. `write_nexus_tree`
   replaces that writer entirely.

A third Biopython default is corrected here for the same reason as the first:

3. Its Newick writer renders every node's branch length as
   ``clade.branch_length or 0.0``, so a clade that carries *no* branch length
   is written as an explicit zero. "Not measured" and "measured as zero" are
   different claims, and the second one reads as "these sequences are
   identical" -- the very inference item 1 exists to prevent. `_render_newick`
   keeps the distinction by omitting the ``:length`` token entirely for such a
   clade, which is what Newick uses to mean "unspecified".

And one in its parser:

4. ``Phylo.read()`` drops the apostrophe a quoted tip name starts with, so
   ``'Cudoniella2' PNW03`` was read, edited and saved as ``Cudoniella2' PNW03``
   and no longer matched the page, the alignment or the FASTA. `read_newick`
   puts it back.

`write_tree_file` is the entry point for writing both formats; it is re-exported
from ``tree_edit_service`` under the name the rest of the codebase already uses.
`read_newick` is the one for reading a Newick file.
"""

import logging
import math
import re
from io import StringIO
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

try:
    from Bio import Phylo
    HAS_BIOPYTHON = True
except ImportError:  # pragma: no cover - Biopython is a hard dependency in prod
    HAS_BIOPYTHON = False

# Ten decimal places covers everything the tree builders emit and, unlike a
# "%g" format, never introduces exponent notation into a file the user may open
# in FigTree or MEGA.
NEWICK_BRANCH_LENGTH_FORMAT = "%1.10f"

# A label may be left unquoted only if it is purely alphanumeric. This is
# deliberately stricter than Newick alone requires, because the same label has
# to survive NEXUS too, where the punctuation set is wider
# (``(){}/\,;:=*'"`+-<>``) and where a bare underscore is read as a space --
# unquoted ``MO142746_2`` means "MO142746 2" to a strict NEXUS reader. Quoting
# on the stricter rule keeps one representation valid in both formats.
_UNQUOTED_LABEL_RE = re.compile(r"^[A-Za-z0-9]+$")


def quote_tree_label(name: str) -> str:
    """Quote a taxon label for Newick/NEXUS, doubling any internal quote."""
    name = "" if name is None else str(name)
    if _UNQUOTED_LABEL_RE.match(name):
        return name
    return "'" + name.replace("'", "''") + "'"


# Candidate stand-ins for "this clade has no branch length". Negative, because
# no tree builder Dikarya runs emits a negative branch length -- but the choice
# is still verified against the actual tree rather than assumed (see
# `_absent_length_sentinel`), because Biopython's own NJ implementation can
# produce one.
def _absent_length_sentinel(tree) -> float:
    """Pick a branch length whose serialized token appears nowhere else.

    The comparison is on the *formatted* token, not on the float: two different
    floats can render to the same ten-decimal string, and it is the string that
    the substitution below removes.
    """
    taken = set()
    for clade in tree.find_clades():
        if clade.branch_length is not None:
            taken.add(NEWICK_BRANCH_LENGTH_FORMAT % clade.branch_length)
    # A label or a comment is copied into the output verbatim, so a sentinel
    # token occurring inside one would be deleted from it by the substitution.
    # Labels containing ':' are quoted, which does not protect them from a plain
    # str.replace, so they have to be checked explicitly.
    literals = []
    for clade in tree.find_clades():
        if clade.name is not None:
            literals.append(str(clade.name))
        comment = getattr(clade, "comment", None)
        if comment:
            literals.append(str(comment))
    # A finite candidate list creates a semantic failure path: a tree that uses
    # every entry makes absent lengths fall back to explicit zero. A finite tree
    # contains only finitely many formatted lengths and literal substrings, so
    # walking the negative integers must eventually find a collision-free token.
    candidate = -1.0
    while True:
        token = NEWICK_BRANCH_LENGTH_FORMAT % candidate
        if token not in taken and not any(token in literal for literal in literals):
            return candidate
        candidate -= 1.0


def _render_newick(tree) -> str:
    """Serialize to Newick, keeping "no branch length" distinct from zero.

    Biopython's Newick writer builds every node's suffix from
    ``clade.branch_length or 0.0``, so a clade with no branch length is written
    as an explicit zero and reloads as 0.0. Those are different statements: a
    zero-length terminal branch says two sequences are identical, which is
    exactly the false reading this module exists to prevent for short branches.
    No writer parameter reaches that expression, and hand-rolling a Newick
    emitter would put every tree the site produces behind new parsing code, so
    the absent lengths are carried through Biopython as a sentinel value and the
    sentinel's token is then removed -- leaving the clade with no ``:length`` at
    all, which is what "unspecified" looks like in Newick.

    The substitution is exact rather than merely improbable: the sentinel is
    chosen so its rendered token matches no real branch length, no taxon label
    and no comment in this tree.
    """
    absent = [clade for clade in tree.find_clades() if clade.branch_length is None]
    if not absent:
        return _biopython_newick(tree)

    sentinel = _absent_length_sentinel(tree)
    token = ":" + (NEWICK_BRANCH_LENGTH_FORMAT % sentinel)
    for clade in absent:
        clade.branch_length = sentinel
    try:
        text = _biopython_newick(tree)
    finally:
        # The caller's tree object must come back exactly as it was handed over.
        for clade in absent:
            clade.branch_length = None
    return text.replace(token, "")


def _biopython_newick(tree) -> str:
    handle = StringIO()
    # format_confidence="%s": Biopython's default "%1.2f" turned a posterior
    # of 0.949 into 0.95 (the "strong" cutoff) on every write.
    Phylo.write(
        tree, handle, "newick",
        format_branch_length=NEWICK_BRANCH_LENGTH_FORMAT,
        format_confidence="%s",
    )
    return handle.getvalue().strip()


def _split_key(clade, all_ids: frozenset, anchor) -> Optional[frozenset]:
    """The unrooted bipartition below ``clade``, or None if it is trivial.

    Keyed on terminal object identity rather than on names, so duplicate or
    missing tip labels cannot collide. The side NOT containing ``anchor`` is
    used, which makes the key independent of where the tree is rooted.
    """
    below = frozenset(id(t) for t in clade.get_terminals())
    if len(below) < 2 or len(all_ids) - len(below) < 2:
        return None
    return all_ids - below if anchor in below else below


def _numeric_label_parts(name):
    """``"82.7/87"`` -> [82.7, 87.0]; None when any part is not a finite number.

    ``float()`` accepts "nan" and "inf", which are not support values: NaN
    compares false both ways, so a merge involving one picked a side by child
    order.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    parts = name.split("/")
    try:
        values = [float(p) for p in parts]
    except ValueError:
        return None
    return values if all(math.isfinite(v) for v in values) else None


def label_support_parts(label):
    """Numeric support carried by a ``(confidence, name)`` label, else None.

    One finite number for a confidence, the parts of a numeric name (a quoted
    ``'80'`` or a dual ``'82.7/87'`` parses into ``clade.name``). A label with
    both a confidence and a name is not plain support.
    """
    conf, name = label
    if conf is not None:
        if name is not None:
            return None
        try:
            value = float(conf)
        except (TypeError, ValueError):
            return None
        return [value] if math.isfinite(value) else None
    return _numeric_label_parts(name)


def merge_support_labels(kept, other):
    """Merge two ``(confidence, name)`` annotations that describe ONE split.

    Pruning or rerooting can leave two internal labels on what is a single
    unrooted edge (both children of a bifurcating root, or a collapsed node and
    its only child). Which node happened to survive depends on where the root
    sits, so "survivor wins" made the reported support depend on the root.
    Decided rule: two numeric supports keep the LARGER, which for bootstrap,
    UFBoot and posterior is a true lower bound on the induced split's support.
    Dual ``a/b`` labels with the same number of parts merge componentwise.
    Anything non-numeric keeps the old behaviour: ``kept`` wins, and ``other``
    is used only when ``kept`` carries nothing. Never returns both a name and
    a confidence.
    """
    k_conf, k_name = kept
    o_conf, o_name = other
    if k_conf is None and k_name is None:
        return (o_conf, o_name) if o_conf is None or o_name is None else (o_conf, None)
    # A single number counts the same whether it parsed as a confidence or as
    # a quoted name ('80'); _remove_clades already treats both as support, and
    # "kept wins" for the name form made the result depend on child order.
    k_parts, o_parts = label_support_parts(kept), label_support_parts(other)
    if k_parts and o_parts and len(k_parts) == len(o_parts):
        if len(k_parts) == 1:
            return kept if k_parts[0] >= o_parts[0] else other
        # More than one part only ever comes from a name.
        k_text, o_text = k_name.split("/"), o_name.split("/")
        merged = [kt if kv >= ov else ot
                  for kv, ov, kt, ot in zip(k_parts, o_parts, k_text, o_text)]
        return None, "/".join(merged)
    return (k_conf, None) if k_conf is not None else (None, k_name)


def reroot_preserving_support(tree, reroot) -> None:
    """Run ``reroot()`` on ``tree`` and keep each support value on its split.

    Newick stores a branch's support on the node *below* that branch.
    Biopython's ``root_with_outgroup`` (and ``root_at_midpoint``, which calls
    it) reverses parent/child along the path to the new root but leaves each
    node's ``confidence`` and ``name`` where they were, so every support on
    that path ends up describing the neighbouring branch. On real jobs 444 of
    463 midpoint-rooted trees had shifted values: an SH-aLRT of 83.4 moved from
    the 91-tip clade it tested onto a 73-tip clade, and the 91-tip clade read 0.

    Support belongs to an unrooted bipartition, not to a node, so it is
    recorded per split before rerooting and written back per split afterwards.
    Both children of a bifurcating root share one split and therefore both
    carry its value; a split that became trivial (an outgroup tip's sibling)
    carries none. Internal ``name`` values are moved the same way, because
    IQ-TREE's dual "SH-aLRT/UFBoot" labels do not parse as a float and land in
    ``name`` rather than ``confidence``.
    """
    terminals = tree.get_terminals()
    all_ids = frozenset(id(t) for t in terminals)
    anchor = id(terminals[0]) if terminals else None

    labels = {}
    for clade in tree.get_nonterminals():
        if clade is tree.root:
            continue
        key = _split_key(clade, all_ids, anchor)
        if key is not None and (clade.confidence is not None or clade.name is not None):
            # Two nodes on one split (both children of a bifurcating root)
            # merge by merge_support_labels() rather than "last in preorder
            # wins", so the value cannot depend on child order.
            current = (clade.confidence, clade.name)
            labels[key] = (merge_support_labels(labels[key], current)
                           if key in labels else current)

    reroot()

    for clade in tree.get_nonterminals():
        key = None if clade is tree.root else _split_key(clade, all_ids, anchor)
        clade.confidence, clade.name = labels.get(key, (None, None))


def root_at_midpoint_preserving_lengths(tree) -> None:
    """``tree.root_at_midpoint()`` without Biopython 1.87's length inflation.

    When the midpoint falls on the branch of a child of the (bifurcating) root,
    ``root_with_outgroup(..., outgroup_branch_length=x)`` gives the old root's
    other child the outgroup's WHOLE original branch instead of what is left
    after ``x`` is cut off, so that child's branch grows by exactly ``x``. In
    ``root_at_midpoint`` the root is first moved onto a tip, so the child that
    grows is that tip. A rerooting must never change the total length or any
    tip-to-tip distance: the excess is taken back off that tip's branch.
    """
    before = float(tree.total_branch_length() or 0.0)
    tree.root_at_midpoint()
    excess = float(tree.total_branch_length() or 0.0) - before
    if excess <= 1e-12 * max(1.0, before):
        return
    children = list(tree.root.clades)
    tips = [c for c in children if c.is_terminal()]
    if len(children) != 2 or not tips:
        logger.warning(
            "event=tree.midpoint_length_excess_unrepaired excess=%r children=%d",
            excess, len(children),
        )
        return
    # Exactly one tip in every tree of 3+ tips; with two tips (both children
    # tips) the inflated one is the longer.
    target = max(tips, key=lambda c: float(c.branch_length or 0.0))
    target.branch_length = max(0.0, float(target.branch_length or 0.0) - excess)


def tree_to_newick_string(tree) -> str:
    """Return the tree as a Newick string at full branch-length precision."""
    for clade in tree.get_nonterminals():
        if clade.name is not None and clade.confidence is not None:
            # Biopython concatenates these two fields with no delimiter, turning
            # e.g. name="CladeA", confidence=95 into the invented label
            # "CladeA95". There is no portable Newick representation for two
            # independent internal annotations, so fail instead of corrupting
            # either one.
            raise ValueError(
                "Cannot serialize an internal node carrying both a name and a "
                "confidence value"
            )
    return _render_newick(tree)


def _newick_tip_label_spans(text: str) -> list:
    """``(start, end)`` of every tip label in a Newick string, in order.

    An unlabelled tip gets an empty span at the point its label would go, so
    the list lines up one-to-one with ``tree.get_terminals()``. Quoted labels
    and bracketed comments are skipped whole, so a parenthesis or comma inside
    either is never read as structure.
    """
    spans = []
    expect_tip = False
    i, n = 0, len(text)

    def skip_quoted(pos: int) -> int:
        pos += 1
        while pos < n:
            if text[pos] == "'":
                if pos + 1 < n and text[pos + 1] == "'":
                    pos += 2
                    continue
                return pos + 1
            pos += 1
        return pos

    while i < n:
        ch = text[i]
        if ch == "[":
            depth = 0
            while i < n:
                depth += {"[": 1, "]": -1}.get(text[i], 0)
                i += 1
                if depth == 0:
                    break
            continue
        if ch.isspace():
            i += 1
            continue
        if ch == "(" or (ch == "," and not expect_tip):
            expect_tip = True
            i += 1
            continue
        if expect_tip:
            expect_tip = False
            if ch in ",:);":
                spans.append((i, i))
                continue
            start = i
            if ch == "'":
                i = skip_quoted(i)
            else:
                while i < n and text[i] not in "(),:;[]'" and not text[i].isspace():
                    i += 1
            spans.append((start, i))
            continue
        i = skip_quoted(i) if ch == "'" else i + 1
    return spans


def _unquote_newick_label(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] == "'":
        return token[1:-1].replace("''", "'")
    return token


def read_newick(source):
    """``Phylo.read(source, "newick")`` with the tip names the text really holds.

    ``source`` is a path or an open text handle, and errors are Biopython's own.

    Alan 12/31/26 - Every Newick file must be read through here. A quote inside
    a quoted name is doubled, so ``'Cudoniella2' PNW03`` is written
    ``'''Cudoniella2'' PNW03'``. Biopython reads that as a run of quoted pieces,
    of which the first is empty, and the next piece then *replaces* the still
    empty name instead of extending it: the leading apostrophe was lost, the
    server knew the tip by another name than the page did, and every edit of it
    was refused.
    """
    if hasattr(source, "read"):
        text = source.read()
    else:
        with open(source, encoding="utf-8") as handle:
            text = handle.read()
    tree = Phylo.read(StringIO(text), "newick")
    if "'''" in text:
        _restore_leading_apostrophes(tree, text)
    return tree


def _tips_in_order(tree) -> list:
    """``tree.get_terminals()`` without its recursion, which a deep ladder exceeds."""
    tips, waiting = [], [tree.root]
    while waiting:
        clade = waiting.pop()
        if clade.clades:
            waiting.extend(reversed(clade.clades))
        else:
            tips.append(clade)
    return tips


def _restore_leading_apostrophes(tree, text: str) -> None:
    terminals = _tips_in_order(tree)
    spans = _newick_tip_label_spans(text)
    if len(spans) != len(terminals):
        return
    for (start, end), tip in zip(spans, terminals):
        written = _unquote_newick_label(text[start:end])
        if written.startswith("'") and written.lstrip("'") == (tip.name or ""):
            tip.name = written


def relabel_newick_text(text: str, relabel) -> Optional[str]:
    """Rename tips in a Newick string without re-serializing anything else.

    ``relabel(name)`` returns the new tip name, or None to leave it. Only the
    renamed labels are rewritten, so branch lengths, support values and
    comments stay byte-for-byte as the tree builder wrote them -- a Biopython
    round trip would round every support value to two decimals. Returns None if
    the text cannot be matched tip-for-tip against Biopython's own parse, which
    decides what each label means, so the caller can serve the file unchanged.
    """
    if not HAS_BIOPYTHON:
        return None
    try:
        tree = read_newick(StringIO(text))
    except Exception as exc:
        logger.warning("Cannot parse Newick for relabelling: %s", exc)
        return None
    terminals = tree.get_terminals()
    spans = _newick_tip_label_spans(text)
    if len(spans) != len(terminals):
        return None
    edits = []
    for (start, end), tip in zip(spans, terminals):
        if _unquote_newick_label(text[start:end]) != (tip.name or ""):
            return None
        renamed = relabel(tip.name) if tip.name else None
        if renamed is not None and renamed != tip.name:
            edits.append((start, end, quote_tree_label(renamed)))
    for start, end, label in reversed(edits):
        text = text[:start] + label + text[end:]
    return text


def expand_newick_tips(text: str, expansions: dict) -> Optional[str]:
    """Give tips zero-length siblings without re-serializing anything else.

    ``expansions`` maps a tip name to the names of the sequences identical to
    it. Each such tip becomes ``(tip:0,added:0,...)``, and the branch length
    and anything else the builder wrote after the tip now belong to that new
    clade. The new clade has no support label, because no replicate ever saw
    the added tips. Everything outside the edited tips stays byte for byte as
    the builder wrote it, as in `relabel_newick_text`. Returns None if the text
    cannot be matched tip for tip, or if a named tip does not occur exactly
    once.
    """
    if not HAS_BIOPYTHON:
        return None
    try:
        tree = read_newick(StringIO(text))
    except Exception as exc:
        logger.warning("Cannot parse Newick to add identical tips: %s", exc)
        return None
    terminals = tree.get_terminals()
    spans = _newick_tip_label_spans(text)
    if len(spans) != len(terminals):
        return None
    zero = NEWICK_BRANCH_LENGTH_FORMAT % 0.0
    seen = {}
    edits = []
    for (start, end), tip in zip(spans, terminals):
        token = text[start:end]
        if _unquote_newick_label(token) != (tip.name or ""):
            return None
        added = expansions.get(tip.name) if tip.name else None
        if not added:
            continue
        seen[tip.name] = seen.get(tip.name, 0) + 1
        members = [token] + [quote_tree_label(name) for name in added]
        edits.append((start, end, "(" + ",".join(f"{m}:{zero}" for m in members) + ")"))
    if any(seen.get(name) != 1 for name, added in expansions.items() if added):
        return None
    for start, end, replacement in reversed(edits):
        text = text[:start] + replacement + text[end:]
    return text


def _terminal_labels(tree) -> list:
    """Return one existing, unique label per terminal or fail loudly."""
    labels = []
    seen = set()
    for position, tip in enumerate(tree.get_terminals(), start=1):
        if tip.name is None or not str(tip.name).strip():
            raise ValueError(
                f"Cannot write NEXUS: terminal taxon {position} has no label"
            )
        label = str(tip.name)
        if label in seen:
            raise ValueError(
                f"Cannot write NEXUS: duplicate terminal taxon label {label!r}"
            )
        seen.add(label)
        labels.append(label)
    return labels


def write_nexus_tree(tree, path, tree_name: str = "tree1",
                     comment: Optional[str] = None) -> None:
    """Write a valid NEXUS file for a single tree (see `tree_to_nexus_text`)."""
    Path(path).write_text(tree_to_nexus_text(tree, tree_name, comment), encoding="utf-8")


def tree_to_nexus_text(tree, tree_name: str = "tree1",
                       comment: Optional[str] = None,
                       rooted: Optional[bool] = None) -> str:
    """Render a single tree as valid NEXUS text.

    Biopython's own NEXUS writer cannot be used here (see the module
    docstring). Two things make this one safe:

    * The taxon names appear only in TAXLABELS and TRANSLATE, one per line,
      where `quote_tree_label` can quote them unambiguously.
    * The tree string itself refers to taxa by **integer**, through a TRANSLATE
      block. This is what MrBayes and PAUP* do, and it is the only reliable
      way to carry a label containing a parenthesis or a semicolon: real-world
      readers (Biopython's included) match parentheses in a tree string without
      honouring quotes, so a quoted ``'...Zeng3026(FHMU1987)'`` sitting inline
      breaks the parse even though it is legal NEXUS.
    """
    if not HAS_BIOPYTHON:
        raise RuntimeError("BioPython is required to write NEXUS trees.")

    terminals = tree.get_terminals()
    labels = _terminal_labels(tree)
    # Serialize with the tips renamed to their translate indices, then put the
    # original names back on the in-memory tree so the caller's object is
    # unchanged. Indices come from each tip's *position*, not from a lookup on
    # its name: two tips sharing a name would otherwise both be renamed to the
    # same index, and an unnamed tip would keep no index at all.
    original_names = [(tip, tip.name) for tip in terminals]
    try:
        for position, tip in enumerate(terminals, start=1):
            tip.name = str(position)
        newick = tree_to_newick_string(tree)
    finally:
        for tip, name in original_names:
            tip.name = name

    # ``tree.rooted`` is only set by an in-memory reroot (a Newick parse gives
    # False), so the flag flipped with edit history. Callers that know the
    # job's rooting pass ``rooted`` (see `job_tree_is_rooted`).
    if rooted is None:
        rooted = bool(getattr(tree, "rooted", False))
    rooted_flag = "[&R]" if rooted else "[&U]"

    lines = ["#NEXUS", ""]
    if comment:
        # NEXUS comments are bracketed; strip brackets from the text so a
        # caller cannot accidentally close the comment early.
        lines.append(f"[{comment.replace('[', '(').replace(']', ')')}]")
        lines.append("")
    lines.append("BEGIN TAXA;")
    lines.append(f"    DIMENSIONS NTAX={len(labels)};")
    lines.append("    TAXLABELS")
    lines.extend(f"        {quote_tree_label(label)}" for label in labels)
    lines.append("    ;")
    lines.append("END;")
    lines.append("")
    lines.append("BEGIN TREES;")
    lines.append("    TRANSLATE")
    translate_entries = [
        f"        {index} {quote_tree_label(label)}"
        for index, label in enumerate(labels, start=1)
    ]
    lines.append(",\n".join(translate_entries) + ";")
    lines.append(f"    TREE {tree_name} = {rooted_flag} {newick}")
    lines.append("END;")
    lines.append("")

    return "\n".join(lines)


def write_tree_file(tree, path, fmt: str = "newick") -> None:
    """Serialize a Bio.Phylo tree without rounding short branches away.

    Use this instead of ``Phylo.write()`` for anything under
    ``var/jobs/<id>/tree``. ``fmt="nexus"`` routes to `write_nexus_tree` rather
    than to Biopython's broken NEXUS writer.
    """
    if fmt == "nexus":
        write_nexus_tree(tree, path)
        return
    if fmt == "newick":
        # Through `tree_to_newick_string`, not `_render_newick` directly, so a
        # file on disk and a string in memory agree about clades that carry no
        # branch length *and* are subject to the same guard against an internal
        # node carrying both a name and a confidence. Rendering fully before
        # touching the path means a rejected tree leaves no truncated file
        # behind.
        text = tree_to_newick_string(tree)
        Path(path).write_text(text + "\n", encoding="utf-8")
        return
    Phylo.write(
        tree, str(path), fmt,
        format_branch_length=NEWICK_BRANCH_LENGTH_FORMAT,
        format_confidence="%s",
    )


_NTAX_RE = re.compile(r"dimensions\s+ntax\s*=\s*(\d+)\s*;", re.IGNORECASE)
_TAXLABELS_RE = re.compile(r"taxlabels\b", re.IGNORECASE)


def _parse_taxlabels(text: str):
    """Return ``(declared_ntax, [label, ...])`` for a TAXA block, or None.

    Hand-scanned rather than matched with a regex because the block terminates
    at a semicolon *outside* quotes, and fungal labels are full of semicolons
    inside them -- a GenBank description reads "... partial sequence; 5.8S
    ribosomal RNA gene, complete sequence; and ...". A ``[^;]*`` capture stops
    at the first of those, truncating the list and reporting a bogus token
    count for a perfectly valid file.
    """
    ntax_match = _NTAX_RE.search(text)
    if not ntax_match:
        return None
    labels_match = _TAXLABELS_RE.search(text, ntax_match.end())
    if not labels_match:
        return None

    tokens: list[str] = []
    current = ""
    index, end = labels_match.end(), len(text)
    while index < end:
        char = text[index]
        if char == "'":
            # Quoted label; a doubled '' is an escaped quote, not the end.
            index += 1
            buffer = []
            while index < end:
                if text[index] == "'":
                    if index + 1 < end and text[index + 1] == "'":
                        buffer.append("'")
                        index += 2
                        continue
                    index += 1
                    break
                buffer.append(text[index])
                index += 1
            tokens.append("".join(buffer))
            continue
        if char == ";":
            if current:
                tokens.append(current)
            return int(ntax_match.group(1)), tokens
        if char.isspace():
            if current:
                tokens.append(current)
                current = ""
            index += 1
            continue
        current += char
        index += 1
    return None  # unterminated block


def validate_nexus_file(path) -> tuple:
    """Return ``(ok, reason)`` for a NEXUS tree file on disk.

    Biopython parsing is tried first, but a failure there is not conclusive:
    Biopython cannot read MrBayes' own ``.con.tre`` (it raises "Two string
    taxonomies?" on the perfectly legal combination of a TAXLABELS block and a
    TRANSLATE block), and that file is copied through verbatim because it
    carries posterior annotations our own writer does not reproduce.

    So a parse failure falls back to a structural check aimed at the defect
    that actually occurred: TAXLABELS emitted unquoted and space-separated, so
    the token count stopped matching the declared NTAX and a label containing
    ``(`` or ``;`` truncated the block.
    """
    try:
        text = Path(path).read_text(errors="replace")
    except OSError as exc:
        return False, f"unreadable:{type(exc).__name__}"

    if HAS_BIOPYTHON:
        try:
            Phylo.read(str(path), "nexus")
            return True, "parsed"
        except Exception:
            pass  # fall through to the structural check

    if "#NEXUS" not in text[:200].upper():
        return False, "missing_nexus_header"
    if not re.search(r"begin\s+trees\s*;", text, re.IGNORECASE):
        return False, "missing_trees_block"
    if not re.search(r"^\s*tree\s+\S+\s*=", text, re.IGNORECASE | re.MULTILINE):
        return False, "no_tree_statement"

    parsed = _parse_taxlabels(text)
    if parsed:
        declared, tokens = parsed
        if len(tokens) != declared:
            return False, f"taxlabels_{len(tokens)}_vs_ntax_{declared}"

    # The fallback is deliberately narrow. A tree statement that names taxa
    # inline is legal NEXUS, but real readers -- Biopython among them -- match
    # parentheses without honouring quotes, so a label containing "(" breaks
    # them. Only the TRANSLATE form, where the tree refers to taxa by integer,
    # is portable enough to pass without a successful parse. That is what
    # MrBayes' own .con.tre uses, and what write_nexus_tree emits.
    if not re.search(r"\btranslate\b", text, re.IGNORECASE):
        return False, "unparseable_and_no_translate_block"

    return True, "structurally_valid"


def newick_file_to_nexus(newick_path, nexus_path, comment: Optional[str] = None,
                         rooted=None) -> bool:
    """Convert a Newick file to a valid NEXUS file. Returns True on success.

    Reading through Biopython un-quotes the labels and `write_nexus_tree` then
    re-quotes them under the stricter rule, so this is also what repairs a
    Newick that was quoted for Newick only.
    """
    text = newick_file_to_nexus_text(newick_path, comment=comment, rooted=rooted)
    if text is None:
        return False
    Path(nexus_path).write_text(text, encoding="utf-8")
    return True


ROOTED_TREE_STATE_MODES = frozenset({
    "midpoint", "tip", "manual", "auto", "most_divergent_hit", "outgroup",
})


def read_tree_state_readonly(job_dir) -> dict:
    """``tree_state.json`` as stored, or {}. Never creates or saves state."""
    from app.services.artifact_storage import artifact_exists, open_artifact

    path = Path(job_dir) / "tree_state.json"
    try:
        if not artifact_exists(path):
            return {}
        with open_artifact(path, "rt") as handle:
            import json
            state = json.load(handle)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def current_tree_newick_text(job_dir, type_labels: bool = True) -> Optional[str]:
    """The tree as the viewer shows it, as Newick text, or None if none exists.

    Served inline by ``/job/<x>/tree.newick`` so a script or an AI tool handed
    a tree link can read the topology without running the viewer. Pruning and
    rerooting are already in ``tree_pruned.newick``; tip renames live only in
    ``tree_state.json`` (keyed on the original name) and are applied here, then
    type status is appended the way the viewer's Current Newick export does
    (``getNewickString({typeLabels})``: looked up by the original name, appended
    to the displayed one). Labels are edited as text, so branch lengths and
    support values stay byte for byte as written. Read-only: never creates the
    pruned tree or the state.
    """
    from app.services.artifact_storage import artifact_exists, open_artifact

    job_dir = Path(job_dir)
    source = None
    for name in ("tree_pruned.newick", "tree_original.newick"):
        candidate = job_dir / "tree" / name
        if artifact_exists(candidate) and not candidate.is_symlink():
            source = candidate
            break
    if source is None:
        return None
    with open_artifact(source, "rt", encoding="utf-8") as handle:
        text = handle.read()
    if not text.strip():
        return None

    state = read_tree_state_readonly(job_dir)
    renames = {
        str(original): str(renamed).strip()
        for original, renamed in (state.get("renames") or {}).items()
        if str(renamed or "").strip() and str(renamed).strip() != str(original)
    }
    job_types = None
    if type_labels:
        try:
            from app.services.type_specimen_service import (
                job_sequence_metadata,
                type_specimens_for_job,
            )
            job_types = type_specimens_for_job(job_dir, job_sequence_metadata(job_dir))
            if not job_types.get("records"):
                job_types = None
        except Exception as exc:
            logger.warning("Type status unavailable for %s: %s", job_dir.name, exc)
            job_types = None
    if not renames and job_types is None:
        return text

    def relabel(name):
        label = renames.get(name, name)
        if job_types is not None:
            from app.services.type_specimen_service import append_type_status, resolve_tip
            info = resolve_tip(name, job_types)
            if info:
                label = append_type_status(label, info)
        return label if label != name else None

    relabelled = relabel_newick_text(text, relabel)
    if relabelled is None:
        # Served with the stored labels rather than not at all.
        logger.warning("event=tree.current_newick_relabel_unmatched job=%s", job_dir.name)
        return text
    return relabelled


def job_tree_is_rooted(tree, state: Optional[dict] = None) -> bool:
    """Whether a job's tree is rooted, for the NEXUS ``[&R]``/``[&U]`` flag.

    Topology alone cannot decide it (thousands of auto-rooted trees have a
    degree-3 root), so the viewer's rooting state decides first: an explicit
    rooting mode or ``is_midpoint_rooted``. An explicit ``unrooted`` choice is
    honoured whatever the root's degree. Otherwise a bifurcating root is read
    as rooted.
    """
    state = state or {}
    mode = str(state.get("root_mode") or "").lower()
    if mode == "unrooted":
        return False
    if state.get("is_midpoint_rooted") is True:
        return True
    # Auto rooting records root_mode "auto" even when it rooted nothing: while
    # it waits for a sequence of interest, or when its midpoint fallback
    # failed. Mirrors tree_analysis_service._rooting_state(): such a mode says
    # nothing about the tree, so the topology decides.
    rooting_info = state.get("rooting_info")
    chosen_by = rooting_info.get("chosen_by") if isinstance(rooting_info, dict) else None
    if mode in ("auto", "most_divergent_hit") and chosen_by in (
        "midpoint_fallback", "user_prompt_required"
    ):
        return len(tree.root.clades) == 2
    if mode in ROOTED_TREE_STATE_MODES:
        return True
    return len(tree.root.clades) == 2


def newick_file_to_nexus_text(newick_path, comment: Optional[str] = None,
                              rooted=None) -> Optional[str]:
    """Render a Newick file as NEXUS text, or None if it cannot be read.

    The in-memory half of `newick_file_to_nexus`, for callers that want to hand
    the result straight to a client instead of putting it on disk. ``rooted``
    is a bool, or a callable taking the parsed tree and returning one.
    """
    if not HAS_BIOPYTHON:
        return None
    try:
        tree = read_newick(newick_path)
        if callable(rooted):
            rooted = rooted(tree)
        return tree_to_nexus_text(tree, comment=comment, rooted=rooted)
    except Exception as exc:
        logger.error("Failed to convert %s to NEXUS: %s", newick_path, exc)
        return None


_NEXUS_ROOTED_FLAG_RE = re.compile(r"^\s*TREE\s+[^=]*=\s*\[&([RU])\]", re.IGNORECASE | re.MULTILINE)


def _nexus_rooted_flag(text) -> Optional[str]:
    """``"R"``/``"U"`` from a NEXUS file's first TREE line, or None."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    match = _NEXUS_ROOTED_FLAG_RE.search(text)
    return match.group(1).upper() if match else None


def build_nexus_download(job_dir) -> Optional[tuple]:
    """Return ``(nexus_bytes, source_filename)`` for a job's NEXUS download.

    Serving ``tree/*.nexus`` off disk directly is not safe, for two reasons
    that both show up as "my NEXUS file will not open":

    * Almost every stored NEXUS predates `write_nexus_tree` and was produced by
      Biopython's writer, which emits TAXLABELS unquoted and space-separated.
      Any label with a space -- i.e. essentially all of them -- inflates the
      token count past the declared NTAX, and a label containing ``(`` or ``;``
      truncates the block outright. 82% of the ~10,500 files on disk fail
      `validate_nexus_file`; regenerating from the sibling Newick repairs all
      of them, because the Newick carries the same labels correctly quoted.
    * `tree_pruned.nexus` exists for only ~5% of jobs that have a
      `tree_pruned.newick`, so a job whose tree has been edited served the
      *unpruned* original under a name that promised the current tree, while
      the Newick download beside it served the pruned one.

    So the Newick is treated as the source of truth and the stored NEXUS is
    used only when it is both valid and no older than that Newick. Nothing is
    written back: a download is not a tree edit, and regenerating in memory
    keeps it clear of tree_state locking and of the undo snapshot.
    """
    job_dir = Path(job_dir)
    tree_dir = job_dir / "tree"

    def usable(path) -> bool:
        # The same containment rule validate_safe_file_path() applies at the
        # route: a real file, never a symlink, resolving inside the job dir.
        try:
            if path.is_symlink() or not path.is_file():
                return False
            return path.resolve().is_relative_to(job_dir.resolve())
        except OSError:
            return False

    state = read_tree_state_readonly(job_dir)

    # Same preference order as /download/tree/newick, so the two downloads can
    # never describe different trees.
    for nexus_name, newick_name in (
        ("tree_pruned.nexus", "tree_pruned.newick"),
        ("tree_original.nexus", "tree_original.newick"),
    ):
        nexus_path = tree_dir / nexus_name
        newick_path = tree_dir / newick_name
        has_nexus = usable(nexus_path)
        has_newick = usable(newick_path)
        if not has_nexus and not has_newick:
            continue

        # The edited tree is always regenerated from its Newick, so its
        # rooted flag comes from tree_state.json rather than from whichever
        # edit last wrote the stored NEXUS. tree_original.nexus keeps the
        # stored shortcut: the MrBayes con.tre copy carries annotations this
        # writer does not reproduce.
        pruned = nexus_name == "tree_pruned.nexus"
        if pruned and has_newick:
            text = newick_file_to_nexus_text(
                newick_path, rooted=lambda tree: job_tree_is_rooted(tree, state))
            if text is not None:
                return text.encode("utf-8"), newick_name

        if has_nexus and validate_nexus_file(nexus_path)[0]:
            fresh = not has_newick or (
                nexus_path.stat().st_mtime >= newick_path.stat().st_mtime
            )
            if fresh:
                stored = nexus_path.read_bytes()
                # Alan 12/15/26 - The builder wrote tree_original.nexus from a
                # Newick parse, which always reads as unrooted, so an
                # outgroup- or midpoint-rooted tree was served as [&U]. Keep the
                # stored file only when it carries MrBayes' posterior
                # annotations or already has the flag the job's state implies.
                if pruned or not has_newick or b"[&prob=" in stored:
                    return stored, nexus_name
                text = newick_file_to_nexus_text(
                    newick_path, rooted=lambda tree: job_tree_is_rooted(tree, state))
                if text is None or _nexus_rooted_flag(stored) == _nexus_rooted_flag(text):
                    return stored, nexus_name
                return text.encode("utf-8"), newick_name

        if has_newick and not pruned:
            text = newick_file_to_nexus_text(
                newick_path, rooted=lambda tree: job_tree_is_rooted(tree, state))
            if text is not None:
                return text.encode("utf-8"), newick_name

        if has_nexus:
            # Unparseable and unrepairable. Handing back what we have beats a
            # 404 -- the user can still see the labels in it.
            logger.warning("Serving unrepaired NEXUS %s", nexus_path)
            return nexus_path.read_bytes(), nexus_name

    return None
