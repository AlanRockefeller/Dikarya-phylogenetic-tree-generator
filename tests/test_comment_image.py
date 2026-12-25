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
