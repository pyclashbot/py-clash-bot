"""Offline coverage: fight card plays go through one ``emulator.play_card`` call."""

from pyclashbot.bot import fight
from pyclashbot.bot.coords import HAND_CARDS_COORDS, PLAYABLE_PLAY_REGION_LTRB


class _RecordingEmulator:
    """Fake emulator: only ``play_card`` should be called for a play."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def play_card(self, hand: tuple[int, int], play: tuple[int, int]) -> None:
        self.calls.append(("play_card", tuple(hand), tuple(play)))

    def click(self, x_coord: int, y_coord: int, *args: object, **kwargs: object) -> None:
        self.calls.append(("click", x_coord, y_coord))


def test_play_a_card_uses_one_play_card_call(monkeypatch) -> None:
    emulator = _RecordingEmulator()
    monkeypatch.setattr(fight, "check_which_cards_are_available", lambda emulator, **kwargs: [2])
    monkeypatch.setattr(fight, "select_card_index", lambda card_indices, history: 2)
    monkeypatch.setattr(fight, "get_play_coords_for_card", lambda *args, **kwargs: ("hog_rider", (150, 320)))
    monkeypatch.setattr(fight.random, "randint", lambda low, high: high)  # never send an emote

    fight.last_three_cards.clear()
    try:
        played = fight.play_a_card(
            emulator,
            fight.Logger(timed=False),
            recording_flag=False,
            battle_strategy=fight.BattleStrategy(),
        )
    finally:
        fight.last_three_cards.clear()

    assert played is True
    assert emulator.calls == [("play_card", HAND_CARDS_COORDS[2], (150, 320))]


def test_play_random_available_card_uses_play_card(monkeypatch) -> None:
    emulator = _RecordingEmulator()
    left, top, _, _ = PLAYABLE_PLAY_REGION_LTRB
    monkeypatch.setattr(fight, "check_which_cards_are_available", lambda emulator, **kwargs: [1])
    monkeypatch.setattr(fight.random, "choice", lambda values: values[0])
    monkeypatch.setattr(fight.random, "randint", lambda low, high: low)  # lowest in-region coord

    played = fight.play_random_available_card(emulator, fight.Logger(timed=False), recording_flag=False, elapsed_s=0.0)

    assert played is True
    assert emulator.calls == [("play_card", HAND_CARDS_COORDS[1], (left, top))]
