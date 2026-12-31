"""random module for randomizing fight plays"""

import random
import time
from typing import Literal

from pyclashbot.bot.battle_errors import raise_deck_incomplete, raise_empty_deck
from pyclashbot.bot.card_detection import (
    check_which_cards_are_available,
    create_default_bridge_iar,
    is_hero_champion_ability_visible,
    switch_side,
    trigger_hero_champion_ability,
)
from pyclashbot.bot.coords import (
    CLOSE_BATTLE_LOG_BUTTON,
    EMOTE_BUTTON_COORD,
    EMOTE_ICON_COORDS,
    HAND_CARDS_COORDS,
    PLAYABLE_PLAY_REGION_LTRB,
    QUICKMATCH_POPUP_BUTTON_COORD,
    REFERENCE_FRAME_SIZE,
    START_FIGHT_BUTTON_COORD,
)
from pyclashbot.bot.nav import (
    check_for_in_battle_with_delay,
    get_to_activity_log,
    get_to_main_after_fight,
    wait_for_battle_start,
    wait_for_clash_main_menu,
)
from pyclashbot.bot.play_sources import (
    PlayAction,
    PlaySource,
    PlaySourceError,
    RemotePlaySourceAuthError,
    RemotePlaySourceUnavailableError,
    default_play_source,
)
from pyclashbot.bot.recorder import (
    finish_fight_recording,
    is_recording,
    log_play,
    start_fight_recording,
    stop_fight_capture,
)
from pyclashbot.bot.state_detect import (
    check_for_empty_battle_deck,
    check_for_incomplete_deck_popup,
    check_if_battle_has_ended,
    check_if_in_battle,
    check_if_on_clash_main_menu,
    check_pixels_for_win_in_battle_log,
    count_elixir,
    read_post_battle_crown_score,
)
from pyclashbot.utils.logger import Logger
from pyclashbot.utils.versioning import __version__

ELIXIR_WAIT_TIMEOUT = 40  # too high but someone got errors with that so idk
ABILITY_TRIGGER_DELAY_S = 3
INCOMPLETE_DECK_POPUP_DELAY_S = 0.5
RESULT_NOT_OBSERVED = "result_not_observed"

_battle_result_recorded = False
_battle_result_won: bool | None = None
_fight_active = False


def reset_battle_result_latch() -> None:
    global _battle_result_recorded, _battle_result_won, _fight_active
    _battle_result_recorded = False
    _battle_result_won = None
    _fight_active = False


def mark_fight_started() -> None:
    """Mark that a fight has started and its result has not been settled yet."""
    global _fight_active
    _fight_active = True


def clear_fight_active() -> None:
    """Mark the current fight cycle as finished (result settled or abandoned)."""
    global _fight_active
    _fight_active = False


def shutdown_battle_outcome() -> str | None:
    """Typed battle outcome for shutdown: win/loss, result_not_observed, or None.

    Returns None when no fight is active, so an early shutdown before a fight
    does not emit a battle result.
    """
    if not _fight_active:
        return None
    return battle_result_outcome() or RESULT_NOT_OBSERVED


def battle_result_recorded() -> bool:
    return _battle_result_recorded


def battle_result_outcome() -> str | None:
    if not _battle_result_recorded or _battle_result_won is None:
        return None
    return "win" if _battle_result_won else "loss"


def record_battle_result(
    logger: Logger,
    won: bool,
    *,
    track: bool = True,
    crowns: tuple[int, int] | None = None,
) -> bool:
    """Record the fight result once; return False when the latch already fired."""
    global _battle_result_recorded, _battle_result_won
    if _battle_result_recorded:
        return False
    _battle_result_recorded = True
    _battle_result_won = won
    if track:
        if won:
            logger.add_win()
        else:
            logger.add_loss()
        if crowns is not None:
            logger.add_crowns(crowns[0], crowns[1])
    logger.log(f"Recorded battle result: {'win' if won else 'loss'}")
    return True


def _record_post_battle_result(emulator, logger: Logger, *, track: bool) -> str | None:
    if _battle_result_recorded:
        return battle_result_outcome()
    score = read_post_battle_crown_score(emulator)
    if score is None:
        logger.log("Post-battle crown score not detected; deferring")
        return None
    player, opponent = score
    if player == opponent:
        logger.log(f"Post-battle crown score {player}-{opponent} has no winner; deferring")
        return None
    won = player > opponent
    record_battle_result(logger, won, track=track, crowns=(player, opponent))
    outcome = "win" if won else "loss"
    finish_fight_recording(outcome)
    logger.log(f"Post-battle result: {outcome} ({player}-{opponent})")
    return outcome


def _maybe_start_fight_recording(
    emulator, logger, recording_flag: bool, fight_mode_chosen: str, custom_path: str | None = None
) -> None:
    """Begin opt-in training-data capture for 1v1-type fights only (Trophy Road / Classic 1v1, never 2v2)."""
    if recording_flag and fight_mode_chosen in ["Classic 1v1", "Trophy Road"]:
        pack_mode = "1v1_trophy" if fight_mode_chosen == "Trophy Road" else "1v1_classic"
        start_fight_recording(emulator, pack_mode, __version__, logger=logger, custom_path=custom_path)


def do_fight_state(
    emulator,
    logger: Logger,
    random_fight_mode,
    fight_mode_chosen,
    called_from_launching=False,
    recording_flag: bool = False,
    custom_path: str | None = None,
    play_source: PlaySource | None = None,
) -> bool:
    """Handle the entirety of a battle state (start fight, do fight, end fight).

    ``play_source`` is an optional decision source. ``None`` (the default) uses
    :func:`default_play_source`; callers can pass any other ``PlaySource``.
    """

    reset_battle_result_latch()
    logger.change_status("Waiting for battle to start")

    # Wait for battle start
    if wait_for_battle_start(emulator, logger) is False:
        logger.change_status("Timed out waiting for battle to start")
        return False

    mark_fight_started()

    logger.change_status("Starting fight loop")
    logger.log(f'This is the fight mode: "{fight_mode_chosen}"')

    # Recording is started/stopped inside the fight loops themselves so each pack
    # brackets exactly the in-battle play loop (no pre-battle wait or post-fight nav).
    # Run regular fight loop if random mode not toggled
    if (
        not random_fight_mode
        and _fight_loop(
            emulator,
            logger,
            recording_flag,
            fight_mode_chosen,
            custom_path,
            play_source=play_source,
        )
        is False
    ):
        logger.change_status("Fight loop failed")
        return False

    # Run random fight loop if random mode toggled
    if (
        random_fight_mode
        and _random_fight_loop(emulator, logger, recording_flag, fight_mode_chosen, custom_path) is False
    ):
        logger.change_status("Fight loop failed")
        return False

    # Only log the fight if not called from the start
    if not called_from_launching:
        if fight_mode_chosen in ["Classic 1v1", "Trophy Road"]:
            logger.add_1v1_fight()
        elif fight_mode_chosen == "Classic 2v2":
            logger.increment_2v2_fights()

        if fight_mode_chosen == "Trophy Road":
            logger.increment_trophy_road_fights()
        elif fight_mode_chosen == "Classic 1v1":
            logger.increment_classic_1v1_fights()
        elif fight_mode_chosen == "Classic 2v2":
            logger.increment_classic_2v2_fights()

    time.sleep(10)
    return True


def start_fight(emulator, logger, mode) -> bool:
    """Start a fight with the specified mode.

    Args:
        emulator: The emulator controller
        logger: Logger instance
        mode: Fight mode - must be one of "Classic 1v1", "Classic 2v2", or "Trophy Road"

    Returns:
        bool: True if fight started successfully, False otherwise.

    Raises:
        BattleDeckIncompleteError: If the game refuses the match because the
            Battle Deck does not have 8 cards.
    """
    # Validate mode parameter
    logger.log(f'Input mode type: "{type(mode)}"')
    logger.log(f"Input mode value: {mode}")
    valid_modes = ["Classic 1v1", "Classic 2v2", "Trophy Road"]
    logger.log(f"Valid modes: {valid_modes}")
    if mode not in valid_modes:
        logger.log(f"The valid modes for start_fight() are: {valid_modes}")
        logger.log(f"But start_fight() got an invalid mode: '{mode}'")
        return False

    logger.change_status(f"Starting a {mode} fight")

    # Check if on clash main menu
    logger.log("Checking if on main menu before starting fight...")
    if not check_if_on_clash_main_menu(emulator):
        logger.change_status("Not on main menu — cannot start fight")
        return False

    if check_for_empty_battle_deck(emulator):
        raise_empty_deck(logger)

    # For all modes (1v1 and 2v2), use the same start button
    # Mode is already set by select_mode() in states.py, just click start button
    emulator.click(START_FIGHT_BUTTON_COORD[0], START_FIGHT_BUTTON_COORD[1])
    logger.log(f"Clicked Start button at {START_FIGHT_BUTTON_COORD}")

    # 2v2 needs a second popup after Start
    if mode == "Classic 2v2":
        logger.change_status("Classic 2v2 — clicking Quick Match popup...")
        time.sleep(3)
        emulator.click(QUICKMATCH_POPUP_BUTTON_COORD[0], QUICKMATCH_POPUP_BUTTON_COORD[1])
        logger.log(f"Clicked Quickmatch button at {QUICKMATCH_POPUP_BUTTON_COORD}")

    # The game can refuse the match ("You need to have 8 cards in your Battle
    # Deck!") while staying on the main menu. Treat it as a configuration stop,
    # not a battle failure that triggers emulator restarts.
    time.sleep(INCOMPLETE_DECK_POPUP_DELAY_S)
    if check_for_incomplete_deck_popup(emulator):
        raise_deck_incomplete(logger)

    return True


def send_emote(emulator, logger: Logger):
    """Method to do an emote in a fight"""
    logger.change_status("Sending emote")

    # click emote button
    emulator.click(EMOTE_BUTTON_COORD[0], EMOTE_BUTTON_COORD[1])
    time.sleep(0.33)

    emote_coord = random.choice(EMOTE_ICON_COORDS)
    emulator.click(emote_coord[0], emote_coord[1])


RANDOM_PLAY_ELIXIR_MIN = 3
RANDOM_PLAY_ELIXIR_MAX = 9


def play_random_available_card(emulator, logger, recording_flag: bool, elapsed_s: float) -> bool:
    """Play one card that is actually available, at a random friendly-half coord.

    Mirrors the rl-bot RandomPlayer so recorded plays are never polluted with cards
    that didn't deploy: read the available hand slots (affordable, non-empty) and, if
    any, play a random one; if none are available, do nothing. Returns True if a card
    was played. The caller gates this behind a random elixir wait.
    """
    card_indices = check_which_cards_are_available(emulator, check_side=True)
    if not card_indices:
        return False  # nothing playable -> no play, nothing recorded (caller re-rolls)

    card_index = random.choice(card_indices)
    left, top, right, bottom = PLAYABLE_PLAY_REGION_LTRB
    play_coord = (random.randint(left, right), random.randint(top, bottom))

    emulator.click(HAND_CARDS_COORDS[card_index][0], HAND_CARDS_COORDS[card_index][1])
    time.sleep(0.1)
    emulator.click(play_coord[0], play_coord[1])
    time.sleep(0.1)

    if recording_flag:
        # Card identity isn't computed for random plays; home re-derives it from pixels.
        log_play(card_index, play_coord[0], play_coord[1], elapsed_s)
    logger.add_card_played()
    return True


def wait_for_elixir(
    emulator,
    logger,
    elixir_wait_amount,
    WAIT_THRESHOLD=5000,  # noqa: N803
    PLAY_THRESHOLD=10000,  # noqa: N803
    recording_flag: bool = False,
) -> Literal["restart", "no battle"] | bool:
    """Method to wait for 4 elixir during a battle"""
    start_time = time.time()
    battle_detection_lost_count = 0
    last_logged_second = -1
    last_lost_detection_log_second = -1
    ability_available_since = None

    while not count_elixir(emulator, elixir_wait_amount):
        # debug screenshot saving removed from production
        wait_time = time.time() - start_time
        elapsed_second = int(wait_time)
        if elapsed_second != last_logged_second:
            logger.change_status(
                f"Waiting for {elixir_wait_amount} elixir for {elapsed_second}s...",
            )
            last_logged_second = elapsed_second

        card_indices = check_which_cards_are_available(emulator)
        if is_hero_champion_ability_visible(emulator):
            if ability_available_since is None:
                ability_available_since = time.time()
                logger.change_status(
                    f"Hero/Champion ability ready — triggering in {ABILITY_TRIGGER_DELAY_S}s",
                )
            elif time.time() - ability_available_since >= ABILITY_TRIGGER_DELAY_S:
                trigger_hero_champion_ability(emulator, logger)
                ability_available_since = None
        else:
            ability_available_since = None

        card_inhand = len(card_indices)
        action_offset, _ = switch_side()
        if action_offset > PLAY_THRESHOLD and card_inhand > 0:
            logger.change_status("Battle too active — playing now")
            return True

        if action_offset > WAIT_THRESHOLD and card_inhand == 4:
            logger.change_status("All cards are available!")
            return True

        if wait_time > ELIXIR_WAIT_TIMEOUT:
            logger.change_status(status="Waited too long for elixir")
            return "restart"

        if not check_for_in_battle_with_delay(emulator):
            if check_if_battle_has_ended(emulator):
                logger.change_status(status="Battle ended — stopping elixir wait")
                return "no battle"

            battle_detection_lost_count += 1
            lost_detection_second = int(time.time())
            if lost_detection_second != last_lost_detection_log_second:
                logger.change_status(
                    status="Lost battle detection while waiting for elixir — assuming still in battle",
                )
                last_lost_detection_log_second = lost_detection_second
            if battle_detection_lost_count >= 4:
                logger.change_status(
                    status="Lost battle detection repeatedly — assuming battle ended",
                )
                return "no battle"

            time.sleep(0.5)
            continue

        battle_detection_lost_count = 0

    logger.change_status(
        f"Took {str(time.time() - start_time)[:4]}s for {elixir_wait_amount} elixir.",
    )

    return True


def end_fight_state(
    emulator,
    logger: Logger,
    recording_flag,
    disable_win_tracker_toggle=True,
):
    """Record the result at the post-battle banner, then navigate back to main."""
    track_result = is_recording() or not disable_win_tracker_toggle
    if track_result:
        _record_post_battle_result(emulator, logger, track=not disable_win_tracker_toggle)

    logger.log("Returning to main menu after fight")
    if get_to_main_after_fight(emulator, logger) is False:
        logger.log("Failed to return to main menu after fight")
        if not battle_result_recorded():
            finish_fight_recording(None)
        clear_fight_active()
        return False

    logger.log("Returned to main menu after fight")
    time.sleep(3)

    if track_result:
        win_check_return = check_if_previous_game_was_win(emulator, logger, track=not disable_win_tracker_toggle)

        if win_check_return == "restart":
            logger.log("Failed while checking if previous game was a win")
            if not battle_result_recorded():
                finish_fight_recording(None)
            clear_fight_active()
            return False

        outcome = battle_result_outcome()
        if outcome is None:
            finish_fight_recording("win" if win_check_return else "loss")
        else:
            observed = "win" if win_check_return else "loss"
            if outcome != observed:
                logger.log(f"Battle-log result {observed} disagrees with recorded {outcome}; keeping recorded")
    else:
        logger.log("Not checking win/loss because check is disabled")
        finish_fight_recording(None)

    clear_fight_active()
    return True


def check_if_previous_game_was_win(
    emulator,
    logger: Logger,
    *,
    track: bool = True,
) -> bool | Literal["restart"]:
    """Verify the previous game in the battle log; record it if no early result landed."""
    logger.change_status(status="Checking last game result")

    # Use wait_for_clash_main_menu to ensure we are on the main menu.
    if not wait_for_clash_main_menu(emulator, logger, deadspace_click=True):
        logger.change_status(status="Not on main menu — cannot check last game result")
        return "restart"

    # get to clash main options menu
    if get_to_activity_log(emulator, logger, printmode=False) == "restart":
        logger.change_status(status="Failed to open battle log")

        return "restart"

    logger.change_status(status="Checking battle log for win...")
    is_a_win = check_pixels_for_win_in_battle_log(emulator)
    result = "win" if is_a_win else "loss"
    logger.change_status(status=f"Last game result: {result}")

    if battle_result_recorded():
        recorded = battle_result_outcome()
        if recorded != result:
            logger.log(f"Battle-log result {result} disagrees with recorded {recorded}; keeping recorded")
    else:
        record_battle_result(logger, is_a_win, track=track)
        finish_fight_recording(result)

    # close battle log
    logger.change_status(status="Returning to main menu")
    emulator.click(CLOSE_BATTLE_LOG_BUTTON[0], CLOSE_BATTLE_LOG_BUTTON[1])
    if wait_for_clash_main_menu(emulator, logger) is False:
        logger.change_status(status="Timed out returning to main menu after battle log")
        return "restart"
    time.sleep(2)

    return is_a_win


# main fight loop

PLAY_SOURCE_BATTLE_CHECK_INTERVAL_S = 1.0
# While battle detection is lost, re-check on every iteration (never fall through
# to a play) and only declare the battle over after this long. This mirrors the
# 3 s x 4 grace of check_for_in_battle_with_delay so a single missed frame
# (crown animation, emote overlay, lag) does not abort a live fight.
PLAY_SOURCE_BATTLE_DETECTION_GRACE_S = 16.0
PLAY_SOURCE_BATTLE_DETECTION_RETRY_S = 0.5


def _execute_play_action(
    emulator,
    logger: Logger,
    recording_flag: bool,
    action: PlayAction,
    game_s: float,
) -> bool:
    """Execute one decision from a play source. Returns True if a click was made."""
    if action.kind == "none":
        return False

    if action.kind == "ability":
        trigger_hero_champion_ability(emulator, logger)
        return True

    if action.kind != "deploy":
        logger.log(f"Unknown play action kind: {action.kind!r}")
        return False

    slot = action.slot
    if slot is None or not 0 <= slot < len(HAND_CARDS_COORDS):
        logger.log(f"Invalid play action slot: {slot!r}")
        return False
    if action.x is None or action.y is None:
        logger.log(f"Play action slot {slot} has no coordinates")
        return False

    frame_w, frame_h = REFERENCE_FRAME_SIZE
    x = min(max(int(action.x), 0), frame_w - 1)
    y = min(max(int(action.y), 0), frame_h - 1)
    emulator.click(HAND_CARDS_COORDS[slot][0], HAND_CARDS_COORDS[slot][1])
    time.sleep(0.1)
    emulator.click(x, y)
    time.sleep(0.1)

    if recording_flag:
        log_play(slot, x, y, game_s)
    logger.add_card_played()
    return True


def _fight_loop(
    emulator,
    logger: Logger,
    recording_flag: bool,
    fight_mode: str = "Classic 1v1",
    custom_path: str | None = None,
    play_source: PlaySource | None = None,
) -> bool:
    """Run one fight through a play source.

    ``play_source=None`` uses :func:`default_play_source`; every source uses the
    same capture, execution, and battle-end detection loop.
    """
    source = play_source if play_source is not None else default_play_source()
    prev_cards_played = logger.get_cards_played()
    fight_start = time.time()
    hz = source.hz if source.hz > 0 else 1.0
    interval = 1.0 / hz
    last_battle_check = time.monotonic() - PLAY_SOURCE_BATTLE_CHECK_INTERVAL_S
    battle_detection_lost_at: float | None = None
    battle_detection_lost_count = 0
    seq = 0
    source_started = False
    recording_started = False

    try:
        _maybe_start_fight_recording(emulator, logger, recording_flag, fight_mode, custom_path)
        recording_started = is_recording()
        source.start(
            emulator=emulator,
            logger=logger,
            fight_mode=fight_mode,
            session_id=source.session_id,
            consent_training=source.consent_training,
        )
        source_started = True

        while True:
            now = time.monotonic()
            # While detection is lost, check again on every iteration: a screen
            # that no longer looks like a battle must never reach step()/click().
            if battle_detection_lost_at is not None or now - last_battle_check >= PLAY_SOURCE_BATTLE_CHECK_INTERVAL_S:
                last_battle_check = now
                if check_if_in_battle(emulator):
                    if battle_detection_lost_at is not None:
                        logger.change_status("Battle detection recovered")
                    battle_detection_lost_at = None
                    battle_detection_lost_count = 0
                else:
                    if battle_detection_lost_at is None:
                        battle_detection_lost_at = now
                    if check_if_battle_has_ended(emulator):
                        logger.change_status("Battle ended (confirmed)")
                        break

                    battle_detection_lost_count += 1
                    lost_for_s = now - battle_detection_lost_at
                    if lost_for_s >= PLAY_SOURCE_BATTLE_DETECTION_GRACE_S:
                        logger.change_status(
                            f"Lost battle detection for {lost_for_s:.0f}s — assuming battle ended",
                        )
                        break
                    logger.change_status(
                        f"Lost battle detection mid-fight ({battle_detection_lost_count}) — waiting it out",
                    )
                    time.sleep(PLAY_SOURCE_BATTLE_DETECTION_RETRY_S)
                    continue

            frame = emulator.screenshot()
            if frame is None:
                time.sleep(interval)
                continue

            seq += 1
            game_s = time.time() - fight_start
            action = source.step(frame, seq, game_s)
            if action is not None:
                played = _execute_play_action(emulator, logger, recording_flag, action, game_s)
                if played and source.id == "heuristic" and random.randint(0, 9) == 1:
                    send_emote(emulator, logger)

            elapsed = time.monotonic() - now
            time.sleep(max(0.0, interval - elapsed))
    except (RemotePlaySourceAuthError, RemotePlaySourceUnavailableError) as exc:
        # Bad credentials or a missing optional client cannot be fixed by
        # restarting the emulator: finalize the recording, close the source in
        # ``finally``, and let the state machine stop the bot with this status.
        if recording_started:
            finish_fight_recording(None)
            recording_started = False
        logger.change_status(f"Remote play ({source.id}) stopped: {exc}")
        logger.log(f"Remote play ({source.id}) stopped: {exc}")
        raise
    except PlaySourceError as exc:
        if recording_started:
            # Finalize the failed fight so no live recorder / stub pack survives.
            finish_fight_recording(None)
        logger.change_status(f"Play source ({source.id}) failed: {exc}")
        logger.log(f"Play source ({source.id}) failed: {exc}")
        return False
    finally:
        if source_started:
            try:
                source.close()
            except Exception as exc:
                logger.log(f"Error closing play source: {exc}")
        # Fight over: freeze capture so the pack excludes post-fight nav.
        stop_fight_capture()

    logger.change_status("Fight complete")
    time.sleep(2.13)
    cards_played = logger.get_cards_played()
    logger.change_status(f"Played ~{cards_played - prev_cards_played} cards this fight")
    return True


def _random_fight_loop(
    emulator,
    logger,
    recording_flag: bool = False,
    fight_mode_chosen: str = "Trophy Road",
    custom_path: str | None = None,
) -> bool:
    """Method for handling dynamically timed fight with random plays"""
    logger.change_status(status="Starting battle with random plays")
    _maybe_start_fight_recording(emulator, logger, recording_flag, fight_mode_chosen, custom_path)
    create_default_bridge_iar(emulator)
    fight_timeout = 5 * 60  # 5 minutes
    start_time = time.time()
    battle_detection_lost_count = 0

    # while in battle:
    while True:
        if not check_for_in_battle_with_delay(emulator):
            if check_if_battle_has_ended(emulator):
                break

            battle_detection_lost_count += 1
            logger.change_status(
                f"Lost battle detection mid-fight ({battle_detection_lost_count}) — waiting it out",
            )

            if battle_detection_lost_count >= 4:
                logger.change_status(
                    "Lost battle detection repeatedly — assuming battle ended",
                )
                break

            time.sleep(1)
            continue

        battle_detection_lost_count = 0
        if time.time() - start_time > fight_timeout:
            logger.change_status("Random fight loop timed out after 5 minutes")
            return False

        # Clean random-play flow (mirrors rl-bot RandomPlayer): wait for a random
        # elixir gate, then play only if a card is actually available.
        target = random.randint(RANDOM_PLAY_ELIXIR_MIN, RANDOM_PLAY_ELIXIR_MAX)
        elixir_result = wait_for_elixir(emulator, logger, target, recording_flag=recording_flag)
        if elixir_result == "no battle":
            break
        if elixir_result == "restart":
            return False
        play_random_available_card(emulator, logger, recording_flag, time.time() - start_time)

    # Fight over: freeze capture so the pack excludes post-fight nav (manifest/outcome written later).
    stop_fight_capture()
    logger.change_status("Random-plays fight complete")
    return True


if __name__ == "__main__":
    pass
