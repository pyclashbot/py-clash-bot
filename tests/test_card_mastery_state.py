"""Offline checks for Card Mastery reward collection."""

from unittest.mock import Mock

import pytest

from pyclashbot.bot import card_mastery_state as mastery
from pyclashbot.utils.logger import Logger


@pytest.mark.parametrize("back_on_card_page", [False, True])
def test_mastery_counts_reward_only_after_returning_to_card_page(monkeypatch, back_on_card_page):
    emulator = Mock()
    logger = Logger(timed=False)
    clock = Mock()
    clock.time.side_effect = [0, 61]  # Exceed the return timeout if the card page never appears.
    monkeypatch.setattr(mastery, "time", clock)
    monkeypatch.setattr(mastery, "get_to_card_page_from_clash_main", Mock(return_value="good"))
    monkeypatch.setattr(mastery, "card_mastery_rewards_exist_with_delay", Mock(side_effect=[True, True, False]))
    monkeypatch.setattr(mastery, "check_for_inventory_full_popup", Mock(return_value=False))
    monkeypatch.setattr(mastery, "check_if_on_card_page", Mock(return_value=back_on_card_page))
    monkeypatch.setattr(mastery, "wait_for_clash_main_menu", Mock(return_value=True))

    result = mastery.collect_card_mastery_rewards(emulator, logger)

    assert logger.card_mastery_reward_collections == (1 if back_on_card_page else 0)
    assert result is back_on_card_page
