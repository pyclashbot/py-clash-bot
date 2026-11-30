"""Offline regression: every fight starts with an empty recent-card queue."""

from pyclashbot.bot import fight
from pyclashbot.bot.play_sources import HeuristicPlaySource


def test_fight_loop_starts_with_fresh_heuristic_card_history(monkeypatch):
    created: list[HeuristicPlaySource] = []

    def factory() -> HeuristicPlaySource:
        source = HeuristicPlaySource()
        source._last_three_cards.extend([0, 1, 2])
        created.append(source)
        return source

    monkeypatch.setattr(fight, "default_play_source", factory)
    monkeypatch.setattr(fight, "_maybe_start_fight_recording", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight, "check_if_in_battle", lambda emulator: False)
    monkeypatch.setattr(fight, "check_if_battle_has_ended", lambda emulator: True)
    monkeypatch.setattr(fight, "stop_fight_capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight.time, "sleep", lambda seconds: None)

    assert fight._fight_loop(None, fight.Logger(timed=False), recording_flag=False) is True
    assert len(created) == 1
    assert list(created[0]._last_three_cards) == [], "next fight inherited the previous fight's cards"
