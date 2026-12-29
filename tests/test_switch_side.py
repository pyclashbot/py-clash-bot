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


def test_switch_side_preserves_bridge_bounds_and_ties(monkeypatch):
    width, height = REFERENCE_FRAME_SIZE
    baseline = np.zeros((height, width, 3), dtype=np.uint8)
    current = baseline.copy()
    for x, y in cards.bridge_pixel:
        # Both corners are inside the 40 by 175 region.
        current[y, x, 0] = 3
        current[y + 174, x + 39, 2] = 4
        # The next row and column must not affect the score.
        current[y + 175, x, 0] = 255
        current[y, x + 40, 0] = 255

    monkeypatch.setattr(cards, "bridge_iar", baseline)
    monkeypatch.setattr(cards, "battle_iar", current)

    assert cards.switch_side() == (5, "right")
