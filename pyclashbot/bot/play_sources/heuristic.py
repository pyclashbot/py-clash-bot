"""Heuristic play source.

This mirrors the card selection, elixir-threshold pacing, and play-coordinate
logic the fight loop has always used, behind the :class:`PlaySource` seam.
"""

from __future__ import annotations

import random
import time
from collections import deque
from typing import TYPE_CHECKING, Literal

from pyclashbot.bot.card_detection import (
    check_which_cards_are_available,
    create_default_bridge_iar,
    get_play_coords_for_card,
    is_hero_champion_ability_visible,
    switch_side,
    trigger_hero_champion_ability,
)
from pyclashbot.bot.play_sources.types import HeuristicPlaySourceError, PlayAction
from pyclashbot.bot.state_detect import count_elixir

if TYPE_CHECKING:
    from collections.abc import Sequence

    import numpy as np

    from pyclashbot.bot.play_sources.base import EmulatorProtocol
    from pyclashbot.utils.logger import Logger

__all__ = [
    "ELIXIR_WAIT_TIMEOUT",
    "PHASE_STRATEGIES",
    "PHASE_THRESHOLDS_1V1",
    "PHASE_THRESHOLDS_2V2",
    "HeuristicPlaySource",
    "battle_phase",
    "select_card_index",
    "select_elixir_amount",
]

ELIXIR_WAIT_TIMEOUT = 40
ABILITY_TRIGGER_DELAY_S = 3
ELIXIR_AMOUNTS = [3, 4, 5, 6, 7, 8, 9]
BattlePhase = Literal["early", "single", "double", "triple"]

PHASE_STRATEGIES: dict[BattlePhase, list[float]] = {
    "early": [0, 0, 0, 0, 0.3, 0.3, 0.4],  # 0-7s: wait for more elixir
    "single": [0.05, 0.05, 0.1, 0.15, 0.15, 0.3, 0.2],  # 7-90s
    "double": [0.05, 0.05, 0.1, 0.15, 0.25, 0.3, 0.1],  # 90-200s: favor 7-8
    "triple": [0.05, 0.05, 0.1, 0.1, 0.3, 0.4, 0],  # 200s+: never 9
}

PHASE_THRESHOLDS_1V1: dict[BattlePhase, tuple[int, int]] = {
    "early": (6000, 9000),
    "single": (6000, 9000),
    "double": (7000, 10000),
    "triple": (8000, 11000),
}

PHASE_THRESHOLDS_2V2: dict[BattlePhase, tuple[int, int]] = {
    "early": (7000, 13000),
    "single": (7000, 14000),
    "double": (8000, 15000),
    "triple": (9000, 16000),
}


def battle_phase(game_s: float) -> BattlePhase:
    """Return the battle phase for the elapsed fight time."""
    if game_s < 7:
        return "early"
    if game_s < 90:
        return "single"
    if game_s < 200:
        return "double"
    return "triple"


def select_elixir_amount(phase: BattlePhase) -> int:
    """Pick the elixir target to wait for in ``phase``."""
    return random.choices(ELIXIR_AMOUNTS, weights=PHASE_STRATEGIES[phase], k=1)[0]


def select_card_index(card_indices: Sequence[int], last_three_cards: deque[int]) -> int:
    """Choose a hand slot while avoiding the recently played cards."""
    if not card_indices:
        raise ValueError("card_indices cannot be empty")

    preferred_cards = [index for index in card_indices if index not in last_three_cards]

    if not preferred_cards and len(last_three_cards) == 3:
        preferred_cards = [index for index in card_indices if index not in list(last_three_cards)[-2:]]

    if not preferred_cards and last_three_cards:
        preferred_cards = [index for index in card_indices if index != last_three_cards[-1]]

    if not preferred_cards:
        preferred_cards = list(card_indices)

    return random.choice(preferred_cards)


class HeuristicPlaySource:
    """The bot's built-in card/elixir heuristic as a :class:`PlaySource`.

    Each :meth:`step` advances the same wait cycle the legacy loop used: pick a
    phase-appropriate elixir target, play when it is reached (or when the battle
    is active enough), then rotate the three-card history and request play
    coordinates for the chosen slot.
    """

    id = "heuristic"
    hz = 10.0
    session_id: str | None = None
    consent_training: bool | None = None

    def __init__(self) -> None:
        self._emulator: EmulatorProtocol | None = None
        self._logger: Logger | None = None
        self._last_three_cards: deque[int] = deque(maxlen=3)
        self._phase: BattlePhase | None = None
        self._elixir_target: int | None = None
        self._wait_started_s = 0.0
        self._last_wait_log_s = -1
        self._ability_available_since: float | None = None
        self._thresholds = PHASE_THRESHOLDS_1V1
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    def start(
        self,
        *,
        emulator: EmulatorProtocol | None = None,
        logger: Logger | None = None,
        fight_mode: str = "Classic 1v1",
        session_id: str | None = None,
        consent_training: bool | None = None,
    ) -> None:
        self._emulator = emulator
        self._logger = logger
        self._thresholds = PHASE_THRESHOLDS_2V2 if fight_mode == "Classic 2v2" else PHASE_THRESHOLDS_1V1
        self._last_three_cards.clear()
        self._reset_wait_cycle()
        self._ability_available_since = None
        if emulator is not None:
            create_default_bridge_iar(emulator)
        self._started = True

    def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
        if not self._started or self._emulator is None or self._logger is None:
            return None

        emulator = self._emulator
        phase = battle_phase(game_s)
        if phase != self._phase or self._elixir_target is None:
            self._phase = phase
            self._elixir_target = select_elixir_amount(phase)
            self._wait_started_s = game_s
            self._last_wait_log_s = -1

        self._maybe_trigger_ability(game_s)

        wait_threshold, play_threshold = self._thresholds[phase]
        if not count_elixir(emulator, self._elixir_target):
            card_indices = check_which_cards_are_available(emulator)
            action_offset, _side = switch_side()
            play_now = (action_offset > play_threshold and bool(card_indices)) or (
                action_offset > wait_threshold and len(card_indices) == 4
            )
            if not play_now:
                if game_s - self._wait_started_s > ELIXIR_WAIT_TIMEOUT:
                    raise HeuristicPlaySourceError("waited too long for elixir")
                self._log_wait(game_s)
                return PlayAction.none(seq, source=self.id)

        return self._play_a_card(seq, game_s)

    def close(self, outcome: str | None = None) -> None:
        self._started = False
        self._emulator = None
        self._logger = None
        self._last_three_cards.clear()
        self._reset_wait_cycle()
        self._ability_available_since = None

    # ---- internals -----------------------------------------------------

    def _reset_wait_cycle(self) -> None:
        self._phase = None
        self._elixir_target = None
        self._wait_started_s = 0.0
        self._last_wait_log_s = -1

    def _maybe_trigger_ability(self, game_s: float) -> None:
        emulator = self._emulator
        logger = self._logger
        if emulator is None or logger is None:
            return
        if not is_hero_champion_ability_visible(emulator):
            self._ability_available_since = None
            return
        if self._ability_available_since is None:
            self._ability_available_since = game_s
            logger.change_status(f"Hero/Champion ability ready — triggering in {ABILITY_TRIGGER_DELAY_S}s")
        elif game_s - self._ability_available_since >= ABILITY_TRIGGER_DELAY_S:
            trigger_hero_champion_ability(emulator, logger)
            self._ability_available_since = None

    def _log_wait(self, game_s: float) -> None:
        logger = self._logger
        elapsed = int(game_s - self._wait_started_s)
        if logger is None or elapsed == self._last_wait_log_s:
            return
        self._last_wait_log_s = elapsed
        logger.change_status(f"Waiting for {self._elixir_target} elixir for {elapsed}s...")

    def _play_a_card(self, seq: int, game_s: float) -> PlayAction | None:
        emulator = self._emulator
        logger = self._logger
        if emulator is None or logger is None:
            return None

        # The elixir target is consumed even when no card can be played, matching
        # the legacy loop's per-iteration selection.
        self._reset_wait_cycle()

        logger.change_status("Looking at which cards are available")
        available_cards_start = time.time()
        card_indices = check_which_cards_are_available(emulator, check_side=True)
        if not card_indices:
            logger.change_status("Failed to play a card")
            return PlayAction.none(seq, source=self.id)
        logger.change_status(
            f"These cards are available: {card_indices} ({str(time.time() - available_cards_start)[:3]}s)",
        )

        card_index = select_card_index(card_indices, self._last_three_cards)
        if card_index not in self._last_three_cards:
            self._last_three_cards.append(card_index)
        logger.change_status(f"Choosing this card index: {card_index}")

        play_coords_start = time.time()
        card_id, play_coord = get_play_coords_for_card(emulator, logger, card_index, game_s)
        logger.change_status(
            f"Calculated play for: {card_id} at {play_coord} ({str(time.time() - play_coords_start)[:3]}s)",
        )
        if play_coord is None:
            logger.change_status("Failed to play a card")
            return PlayAction.none(seq, source=self.id)

        logger.change_status("Made the play")
        return PlayAction(
            kind="deploy",
            slot=int(card_index),
            x=int(play_coord[0]),
            y=int(play_coord[1]),
            seq=seq,
            card=card_id,
            source=self.id,
        )
