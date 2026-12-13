"""The direction-anchor screen must give exactly best_hit's answer, faster."""
import random

from app.services.alignment_service import _direction_anchor_index, _motif_within
from app.services.orientation_service import (
    CORE_IDX, CORE_MAX_MM, FWD_MOTIFS, best_hit, revcomp,
)


def _mutate(rng, motif, count):
    chars = list(motif)
    for pos in rng.sample(range(len(chars)), count):
        chars[pos] = rng.choice([b for b in "ACGT" if b != chars[pos]])
    return "".join(chars)


def test_motif_within_matches_best_hit():
    rng = random.Random(7)
    for trial in range(400):
        motif = FWD_MOTIFS[trial % len(FWD_MOTIFS)]
        seq = "".join(rng.choice("ACGT") for _ in range(rng.randint(10, 300)))
        if trial % 2:
            pos = rng.randint(0, len(seq))
            seq = seq[:pos] + _mutate(rng, motif, rng.randint(0, 4)) + seq[pos:]
        if trial % 7 == 0:
            seq = seq.lower()
        if trial % 11 == 0:
            seq = seq[:5] + "NRY" + seq[5:]
        expected = best_hit(seq, motif, CORE_MAX_MM) is not None
        assert _motif_within(seq, motif, CORE_MAX_MM) == expected, (seq, motif)


def _block(name, seq):
    return f">{name}\n{seq}\n"


def test_anchor_criteria_unchanged_for_flank_only_records():
    rng = random.Random(3)
    filler = lambda n: "".join(rng.choice("ACGT") for _ in range(n))
    its1f = FWD_MOTIFS[0]
    forward = filler(100) + its1f + filler(300)
    blocks = [
        _block("noise", filler(400)),
        _block("reversed", revcomp(forward)),
        _block("forward", forward),
    ]
    assert best_hit(forward, FWD_MOTIFS[CORE_IDX], CORE_MAX_MM) is None
    assert _direction_anchor_index(blocks) == 2


def test_no_motif_dataset_returns_zero():
    rng = random.Random(5)
    blocks = [_block(f"s{i}", "".join(rng.choice("ACGT") for _ in range(500)))
              for i in range(10)]
    assert _direction_anchor_index(blocks) == 0
