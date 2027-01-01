"""Exercise the restart limit with the real state transitions and no emulator."""

from multiprocessing import Queue
from unittest.mock import Mock

import pytest

from pyclashbot.bot import states
from pyclashbot.bot.jobs import make_job_dictionary
from pyclashbot.bot.worker import WorkerProcess
from pyclashbot.interface.enums import UIField
from pyclashbot.utils.logger import ProcessLogger


@pytest.mark.parametrize(
    ("outcomes", "expected_restarts"),
    [
        pytest.param([False] * 5, 4, id="persistent-failure"),
        pytest.param([RuntimeError] * 5, 4, id="persistent-exception"),
        pytest.param([False] * 4 + [True] + [False] * 5, 8, id="successful-cycle-resets-limit"),
    ],
)
def test_worker_restart_limit(monkeypatch, outcomes, expected_restarts):
    jobs = make_job_dictionary({UIField.SHOP_DAILY_OFFER_USER_TOGGLE.value: True})
    shop = Mock(side_effect=outcomes)
    restart = Mock()
    monkeypatch.setattr(states, "shop_daily_state", shop)
    monkeypatch.setattr(states, "restart_emulator_to_main_menu", restart)
    monkeypatch.setattr(states.time, "sleep", lambda _: None)

    # Bound the test even if a regression makes the worker retry forever.
    shutdown = Mock()
    shutdown.is_set.side_effect = [False] * 100 + [True]
    worker = WorkerProcess(jobs, Queue(), shutdown, "unused.log")

    assert worker._run_bot_loop(object(), jobs, ProcessLogger(None)) is False
    assert shop.call_count == len(outcomes)
    assert restart.call_count == expected_restarts
