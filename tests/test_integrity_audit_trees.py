"""Regression tests for the 2026-12-13 tree-correctness audit fixes.

Items: midpoint rooting must not change branch lengths; support on a split
must not depend on root position; support is not rounded on write; Auto root
does not depend on the current root; downloads follow the recomputed
generation; a new recompute outgroup wins; NEXUS [&R]/[&U] comes from state;
the RAxML TBE tree is installed after a recompute.
"""
import itertools
import json
import random
from io import StringIO
from pathlib import Path

import pytest
from Bio import Phylo

from app.services.tree_io import (
    build_nexus_download,
    job_tree_is_rooted,
    merge_support_labels,
    reroot_preserving_support,
    root_at_midpoint_preserving_lengths,
    tree_to_newick_string,
)


def _read(newick):
    return Phylo.read(StringIO(newick), "newick")


def _tip(tree, name):
    return next(tree.find_clades(name=name))


def _pairwise(tree):
    tips = [t.name for t in tree.get_terminals()]
    return {(a, b): tree.distance(a, b) for a, b in itertools.combinations(sorted(tips), 2)}


def _random_newick(rng, n_tips):
    nodes = [f"T{i}:{rng.uniform(0.0, 2.0) * (rng.random() < 0.9):.6f}"
             for i in range(n_tips)]
    while len(nodes) > 3:
        a = nodes.pop(rng.randrange(len(nodes)))
        b = nodes.pop(rng.randrange(len(nodes)))
        length = rng.uniform(0.0, 1.0) if rng.random() < 0.85 else rng.uniform(5, 50)
        nodes.append(f"({a},{b}):{length:.6f}")
    if rng.random() < 0.5 and len(nodes) == 3:
        nodes = [f"({nodes[0]},{nodes[1]}):{rng.uniform(0, 1):.6f}", nodes[2]]
    return "(" + ",".join(nodes) + ");"


# --- 1. midpoint rooting -----------------------------------------------------

def test_midpoint_rooting_keeps_lengths_on_the_reported_case():
    tree = _read("((A:1,B:1):1,C:100,(D:1,E:1):10);")
    before = _pairwise(tree)
    root_at_midpoint_preserving_lengths(tree)
    assert tree.total_branch_length() == pytest.approx(115.0)
    for pair, distance in _pairwise(tree).items():
        assert distance == pytest.approx(before[pair])


def test_midpoint_rooting_keeps_every_distance_on_random_trees():
    rng = random.Random(20261213)
    for _ in range(300):
        tree = _read(_random_newick(rng, rng.randint(3, 14)))
        if tree.total_branch_length() <= 0:
            continue
        before = _pairwise(tree)
        root_at_midpoint_preserving_lengths(tree)
        for pair, distance in _pairwise(tree).items():
            assert distance == pytest.approx(before[pair], abs=1e-9)
        # Balanced: the deepest tip on each side of the root is equally far.
        assert len(tree.root.clades) == 2
        depths = [
            max(tree.distance(tree.root, tip) for tip in child.get_terminals())
            for child in tree.root.clades
        ]
        assert depths[0] == pytest.approx(depths[1], abs=1e-9)


# --- 2. support after prune is independent of the root ----------------------

PRUNE_FIXTURES = [
    "(((A:1,B:1)51:1,C:1)99:1,(D:1,E:1)99:1);",
    "((D:1,E:1)99:1,(((A:1,B:1)51:1,C:1)99:1));",
    "((D:1,E:1)99:1,(C:1,(A:1,B:1)51:1)99:1);",
]


def _ab_split_support(tree):
    names = {"A", "B"}
    others = {t.name for t in tree.get_terminals()} - names
    for clade in tree.get_nonterminals():
        below = {t.name for t in clade.get_terminals()}
        if below in (names, others) and clade.confidence is not None:
            return clade.confidence
    return None


@pytest.mark.parametrize("newick", PRUNE_FIXTURES)
@pytest.mark.parametrize("reroot", [None, "A", "D", "midpoint"])
def test_support_after_prune_does_not_depend_on_the_root(newick, reroot):
    from app.services.tree_edit_service import _remove_clades

    tree = _read(newick)
    _remove_clades(tree, [_tip(tree, "C")])
    if reroot == "midpoint":
        reroot_preserving_support(tree, lambda: root_at_midpoint_preserving_lengths(tree))
    elif reroot:
        reroot_preserving_support(tree, lambda: tree.root_with_outgroup(_tip(tree, reroot)))
    assert _ab_split_support(tree) == pytest.approx(99)


@pytest.mark.parametrize("newick", [
    "((A:1,B:1)51:1,(D:1,E:1)99:1);",
    "((D:1,E:1)99:1,(A:1,B:1)51:1);",
])
def test_reroot_collision_keeps_the_larger_label(newick):
    tree = _read(newick)
    reroot_preserving_support(tree, lambda: tree.root_with_outgroup(_tip(tree, "A")))
    assert _ab_split_support(tree) == pytest.approx(99)


def test_merge_support_labels_rules():
    assert merge_support_labels((51, None), (99, None)) == (99, None)
    assert merge_support_labels((None, None), (88, None)) == (88, None)
    assert merge_support_labels((None, "82.7/87"), (None, "90/80")) == (None, "90/87")
    # Non-numeric keeps survivor-wins.
    assert merge_support_labels((95, None), (None, "CladeQ")) == (95, None)
    assert merge_support_labels((None, "child"), (None, "P")) == (None, "child")


# --- 3. support is not rounded ----------------------------------------------

@pytest.mark.parametrize("value", ["0.949", "97.5", "100", "1.2e-05"])
def test_support_round_trips_without_rounding(value):
    tree = _read(f"((A:1,B:1){value}:1,C:1,D:1);")
    text = tree_to_newick_string(tree)
    reread = _read(text)
    clade = next(c for c in reread.get_nonterminals() if c is not reread.root)
    assert float(clade.confidence) == pytest.approx(float(value), rel=1e-12)


# --- 4. Auto root does not depend on the current root ------------------------

def _auto_pick(tree, focal="A"):
    from app.services.tree_rooting_service import (
        LOCAL_NEIGHBORHOOD_EDGES,
        _patristic_distances,
    )

    pool = list(_patristic_distances(tree, focal).items())
    far = [item for item in pool if item[1].edges > LOCAL_NEIGHBORHOOD_EDGES]
    if far and len(far) < len(pool):
        pool = far
    pool.sort(key=lambda x: (-x[1].attachment, -x[1].patristic, x[0]))
    return pool[0][0]


@pytest.mark.parametrize("how", ["as_built", "midpoint", "A", "B", "C", "D", "E"])
def test_auto_root_choice_is_root_independent(how):
    tree = _read("((A:1,B:1):1,C:100,(D:1,E:1):10);")
    if how == "midpoint":
        root_at_midpoint_preserving_lengths(tree)
    elif how != "as_built":
        tree.root_with_outgroup(_tip(tree, how))
    assert _auto_pick(tree) == "D"


# --- 6. downloads follow the recomputed generation ---------------------------

def _recomputed_job(tmp_path):
    (tmp_path / "alignment").mkdir()
    (tmp_path / "tree").mkdir()
    for name in ("alignment_raw.fasta", "alignment_trimmed.fasta",
                 "alignment_pruned_aligned.fasta", "alignment_pruned_trimmed.fasta"):
        (tmp_path / "alignment" / name).write_text(f">x\n{name}\n")
    (tmp_path / "tree" / "tree_metadata.json").write_text("{}")
    (tmp_path / "tree" / "tree_pruned_metadata.json").write_text("{}")
    return tmp_path


def test_web_download_paths_follow_the_recompute(tmp_path):
    from app.api.routes import _alignment_generation_paths

    job_dir = _recomputed_job(tmp_path)
    aligned, trimmed, report, recomputed = _alignment_generation_paths(job_dir)
    assert recomputed
    assert aligned.name == "alignment_pruned_aligned.fasta"
    assert trimmed.name == "alignment_pruned_trimmed.fasta"
    assert report.name == "alignment_pruned_trimmed_report.html"
    aligned, trimmed, _, recomputed = _alignment_generation_paths(job_dir, "original")
    assert not recomputed
    assert (aligned.name, trimmed.name) == ("alignment_raw.fasta", "alignment_trimmed.fasta")


def test_v1_artifacts_follow_the_recompute(tmp_path):
    from app.api_v1.jobs import DOWNLOADABLE_ARTIFACTS, _logical_artifact_path

    job_dir = _recomputed_job(tmp_path)

    def resolved(name):
        return _logical_artifact_path(job_dir, name, DOWNLOADABLE_ARTIFACTS[name]).name

    assert resolved("trimmed.fasta") == "alignment_pruned_trimmed.fasta"
    assert resolved("alignment.fasta") == "alignment_pruned_aligned.fasta"
    assert resolved("tree_metadata.json") == "tree_pruned_metadata.json"
    assert resolved("trimmed.original.fasta") == "alignment_trimmed.fasta"
    assert resolved("alignment.original.fasta") == "alignment_raw.fasta"
    assert resolved("tree_metadata.original.json") == "tree_metadata.json"


# --- 7. a new recompute outgroup beats the stored viewer rooting -------------

@pytest.mark.parametrize("requested", [None, "OUT"])
def test_recompute_commit_roots_on_a_newly_requested_outgroup(tmp_path, requested):
    from app.services.tree_edit_service import (
        commit_recompute_tree_state,
        parse_newick_to_json,
    )

    builder = "(OUT:0.5,((A:1,B:1):1,(C:5,D:5):1):0.5);"
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "tree_pruned.newick").write_text(builder + "\n")
    (tmp_path / "tree" / "tree_pruned_metadata.json").write_text("{}")
    (tmp_path / "tree_state.json").write_text(json.dumps(
        {"root_mode": "midpoint", "pruned_taxa": [], "renames": {}}))
    structure = parse_newick_to_json(tmp_path / "tree" / "tree_pruned.newick")

    commit_recompute_tree_state(
        tmp_path, structure, initial_state={}, builder_newick=builder,
        requested_outgroup=requested,
    )
    tree = Phylo.read(str(tmp_path / "tree" / "tree_pruned.newick"), "newick")
    root_tips = {c.name for c in tree.root.clades if c.is_terminal()}
    if requested:
        assert "OUT" in root_tips
    else:
        assert "OUT" not in root_tips


def test_recompute_outgroup_yields_to_a_rooting_edit_made_during_the_run(tmp_path):
    from app.services.tree_edit_service import (
        commit_recompute_tree_state,
        parse_newick_to_json,
    )

    builder = "(OUT:0.5,((A:1,B:1):1,(C:5,D:5):1):0.5);"
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "tree_pruned.newick").write_text(builder + "\n")
    (tmp_path / "tree" / "tree_pruned_metadata.json").write_text("{}")
    # The run started midpoint-rooted; the user rooted on C while it ran.
    (tmp_path / "tree_state.json").write_text(json.dumps(
        {"root_mode": "tip", "root_target": "C", "pruned_taxa": [], "renames": {}}))
    structure = parse_newick_to_json(tmp_path / "tree" / "tree_pruned.newick")

    commit_recompute_tree_state(
        tmp_path, structure, initial_state={"root_mode": "midpoint"},
        builder_newick=builder, requested_outgroup="OUT",
    )
    tree = Phylo.read(str(tmp_path / "tree" / "tree_pruned.newick"), "newick")
    root_tips = {c.name for c in tree.root.clades if c.is_terminal()}
    assert "C" in root_tips


# --- 8. NEXUS rooted flag comes from state -----------------------------------

def test_rooted_flag_rule():
    degree3 = _read("((A:1,B:1):1,C:1,D:1);")
    bifurcating = _read("((A:1,B:1):1,(C:1,D:1):1);")
    assert job_tree_is_rooted(degree3, {"root_mode": "auto"})
    assert job_tree_is_rooted(degree3, {"is_midpoint_rooted": True})
    assert not job_tree_is_rooted(degree3, {})
    assert job_tree_is_rooted(bifurcating, {})
    assert not job_tree_is_rooted(bifurcating, {"root_mode": "unrooted"})


@pytest.mark.parametrize(("state", "flag"), [
    ({"root_mode": "midpoint"}, "[&R]"),
    ({}, "[&U]"),
])
def test_nexus_download_flag_follows_state(tmp_path, state, flag):
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "tree_pruned.newick").write_text("((A:1,B:1):1,C:1,D:1);\n")
    # A stale stored NEXUS with the other flag must not be served.
    other = "[&U]" if flag == "[&R]" else "[&R]"
    (tmp_path / "tree" / "tree_pruned.nexus").write_text(
        "#NEXUS\nBEGIN TREES;\n    TREE tree1 = " + other + " ((A,B),C,D);\nEND;\n")
    (tmp_path / "tree_state.json").write_text(json.dumps(state))
    data, source = build_nexus_download(tmp_path)
    text = data.decode("utf-8")
    assert source == "tree_pruned.newick"
    assert flag in text and other not in text


# --- 9. the RAxML TBE tree is installed after a recompute --------------------

@pytest.mark.parametrize("with_tbe", [True, False])
def test_recompute_installs_the_tbe_tree(tmp_path, with_tbe):
    from app.services.tree_edit_service import _install_recompute_outputs

    job_dir = tmp_path / "job"
    staged = tmp_path / "staged"
    for root in (job_dir, staged):
        (root / "alignment").mkdir(parents=True)
        (root / "tree").mkdir(parents=True)
    for rel in ("alignment/alignment_pruned.fasta", "alignment/alignment_pruned_aligned.fasta",
                "alignment/alignment_pruned_trimmed.fasta", "tree/tree_pruned.newick",
                "tree/tree_pruned.nexus", "tree/tree_pruned_metadata.json"):
        (staged / rel).write_text("x\n")
    (job_dir / "tree" / "tree_pruned_tbe.newick").write_text("stale\n")
    if with_tbe:
        (staged / "tree" / "tree_pruned_tbe.newick").write_text("(A,B,C);\n")

    _install_recompute_outputs(job_dir, staged)

    live = job_dir / "tree" / "tree_pruned_tbe.newick"
    if with_tbe:
        assert live.read_text() == "(A,B,C);\n"
    else:
        assert not live.exists()
