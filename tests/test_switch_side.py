"""Bridge activity should depend on the size of a change in either direction."""

import numpy as np
import pytest

from pyclashbot.bot import card_detection as cards
from pyclashbot.bot.coords import REFERENCE_FRAME_SIZE


@pytest.mark.parametrize(
    ("left", "right", "expected_side"),
    [(99, 120, "right"), (80, 101, "left")],
)
def test_switch_side_uses_signed_pixel_differences(monkeypatch, left, right, expected_side):
    width, height = REFERENCE_FRAME_SIZE
    baseline = np.full((height, width, 3), 100, dtype=np.uint8)
    current = baseline.copy()
    for (x, y), value in zip(cards.bridge_pixel, (left, right), strict=True):
        current[y, x, 0] = value

    monkeypatch.setattr(cards, "bridge_iar", baseline)
    monkeypatch.setattr(cards, "battle_iar", current)

    offset, side = cards.switch_side()
    assert side == expected_side
    assert offset == 20
