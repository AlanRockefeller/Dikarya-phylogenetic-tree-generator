"""Check the same font measurements the comment renderer uses."""

import pytest
from PIL import Image, ImageDraw

from app.services import comment_image_service as comments


@pytest.mark.parametrize("label", ["Amanita muscaria", "Pseudoclitocybe"])
def test_type_marker_alone_overflows(label):
    draw = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    font = comments._font(40, True)
    reserve = draw.textlength("T", font=comments._font(28, True)) + 6
    width = draw.textlength(label, font=font) + reserve / 2
    indent = 20
    assert comments._wrap(draw, label, font, width, indent, 0) == [label]
    lines = comments._wrap(draw, label, font, width, indent, reserve)
    if " " in label:
        assert lines == label.split()
    else:
        assert len(lines) == 1 and lines[0].endswith("…")
    assert draw.textlength(lines[-1], font=font) + (indent if len(lines) > 1 else 0) + reserve <= width


@pytest.mark.parametrize("metrics, interest, source, expected", [
    ({"inat_observation_id": 7}, "iNat5 Amanita", None, {"site": "inat", "id": 7}),
    ({}, "iNat5 Amanita", None, {"site": "inat", "id": 5}),
    ({}, "MO9 Amanita", None, {"site": "mo", "id": 9}),
    # The comment is drawn around the sequence of interest, not some other tip.
    (None, "AB1 Amanita", "https://www.inaturalist.org/observations/3", None),
    (None, None, "https://www.inaturalist.org/observations/3", {"site": "inat", "id": 3}),
    (None, None, "https://www.inaturalist.org/observations?user_id=3", None),
])
def test_comment_target(tmp_path, metrics, interest, source, expected):
    import json
    (tmp_path / "tree_state.json").write_text(json.dumps({"sequence_of_interest": interest}))
    refs = {"names": {"iNat5 Amanita": ["inat:5"], "MO9 Amanita": ["mo:9"],
                      "AB1 Amanita": ["gb:AB1"]}}
    assert comments.comment_target_for_job(tmp_path, metrics, refs, source) == expected
