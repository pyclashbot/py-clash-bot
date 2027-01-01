"""Clan war runs independently of regular battle modes."""

from unittest.mock import Mock

import pytest

from pyclashbot.bot import states
from pyclashbot.bot.jobs import make_job_dictionary
from pyclashbot.interface.enums import UIField
from pyclashbot.utils.logger import Logger


@pytest.mark.parametrize("donate", [False, True])
@pytest.mark.parametrize("classic_1v1", [False, True])
def test_clan_war_after_clan_chat(monkeypatch: pytest.MonkeyPatch, donate: bool, classic_1v1: bool) -> None:
    jobs = make_job_dictionary(
        {
            UIField.CLAN_DONATE_USER_TOGGLE.value: donate,
            UIField.WAR_USER_TOGGLE.value: True,
            UIField.CLASSIC_1V1_USER_TOGGLE.value: classic_1v1,
        }
    )
    chat = Mock(return_value=True)
    war = Mock(return_value=True)
    monkeypatch.setattr(states, "clan_chat_state", chat)
    monkeypatch.setattr(states, "war_state", war)
    monkeypatch.setattr(states.time, "sleep", lambda _: None)
    emulator = object()
    logger = Logger(timed=False)
    history = states.StateHistory(logger)
    order = states.StateOrder()

    state = states.state_tree(emulator, logger, "clan_chat", jobs, history, order)
    assert chat.called == donate
    assert state == "war"

    state = states.state_tree(emulator, logger, state, jobs, history, order)
    war.assert_called_once_with(emulator, logger)
    assert state == ("select_battle_mode" if classic_1v1 else order.next_state("end_fight"))
