"""Behavioral tests for physical GPIO button security policy."""

import sys
import time
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace

import pytest


@pytest.fixture
def button_module(monkeypatch):
    gpio = SimpleNamespace(
        RPI_INFO={"P1_REVISION": 3}, LOW=0, HIGH=1, BOARD=10, IN=1, PUD_UP=2
    )
    rpi = ModuleType("RPi")
    rpi.GPIO = gpio
    monkeypatch.setitem(sys.modules, "RPi", rpi)
    monkeypatch.setitem(sys.modules, "RPi.GPIO", gpio)
    sys.modules.pop("seedcash.hardware.buttons", None)
    import importlib
    module = importlib.import_module("seedcash.hardware.buttons")
    yield module, gpio
    sys.modules.pop("seedcash.hardware.buttons", None)


def make_buttons(module, gpio, pressed=()):
    buttons = module.HardwareButtons.__new__(module.HardwareButtons)
    gpio.states = {
        key: (gpio.LOW if key in pressed else gpio.HIGH)
        for key in module.HardwareButtonsConstants.ALL_KEYS
    }
    gpio.input = lambda key: gpio.states.get(key, gpio.HIGH)
    buttons.GPIO = gpio
    buttons.override_ind = False
    buttons.cur_input = None
    buttons.cur_input_started = None
    buttons.last_input_time = int(time.time() * 1000)
    buttons.first_repeat_threshold = 225
    buttons.next_repeat_threshold = 250
    buttons.ignored_held_keys = set()
    buttons._fresh_press_token = None
    buttons._screen_entry_generation = 0
    buttons._ambiguous_input = False
    buttons._gpio_error_logged = False
    return buttons


def install_controller(monkeypatch, threshold=10**12):
    controller = SimpleNamespace(
        screensaver_activation_ms=threshold,
        is_screensaver_running=False,
        start_screensaver=lambda: None,
    )
    monkeypatch.setitem(
        sys.modules, "seedcash.controller",
        SimpleNamespace(Controller=SimpleNamespace(get_instance=lambda: controller)),
    )
    return controller


def schedule_sleeps(monkeypatch, module, events, tick=0.01):
    """Apply state changes keyed by sleep count and advance monotonic time."""
    state = {"sleeps": 0, "now": 0.0}

    def sleep(_duration):
        state["sleeps"] += 1
        state["now"] += tick
        callback = events.get(state["sleeps"])
        if callback:
            callback()

    monkeypatch.setattr(module.time, "sleep", sleep)
    monkeypatch.setattr(module, "monotonic", lambda: state["now"])
    return state


def test_fresh_gate_consumes_held_press_then_accepts_release_and_repress(
    button_module, monkeypatch
):
    module, gpio = button_module
    key = module.HardwareButtonsConstants.KEY2
    buttons = make_buttons(module, gpio, pressed=[key])
    install_controller(monkeypatch)
    schedule_sleeps(monkeypatch, module, {
        1: lambda: gpio.states.update({key: gpio.HIGH}),
        2: lambda: gpio.states.update({key: gpio.LOW}),
    })

    token = buttons.begin_screen_entry()
    assert buttons.wait_for([key], repeat=False, fresh_press=True,
                            fresh_press_token=token) == key


def test_screen_entry_tokens_are_unique_and_gate_reentry(button_module, monkeypatch):
    module, gpio = button_module
    key = module.HardwareButtonsConstants.KEY2
    buttons = make_buttons(module, gpio, pressed=[key])
    install_controller(monkeypatch)
    state = schedule_sleeps(monkeypatch, module, {
        1: lambda: gpio.states.update({key: gpio.HIGH}),
        2: lambda: gpio.states.update({key: gpio.LOW}),
        3: lambda: gpio.states.update({key: gpio.HIGH}),
        4: lambda: gpio.states.update({key: gpio.LOW}),
        5: lambda: gpio.states.update({key: gpio.HIGH}),
        6: lambda: gpio.states.update({key: gpio.LOW}),
    })
    same_screen_instance = object()
    enter_screen = lambda _screen: buttons.begin_screen_entry()

    first = enter_screen(same_screen_instance)
    assert buttons.wait_for([key], repeat=False, fresh_press=True,
                            fresh_press_token=first) == key
    buttons.end_screen_entry(first)

    second = enter_screen(object())
    assert second != first
    assert buttons.wait_for([key], repeat=False, fresh_press=True,
                            fresh_press_token=second) == key
    buttons.end_screen_entry(second)

    # Re-entering the same screen object still gets a new display-entry token.
    assert same_screen_instance is same_screen_instance
    third = enter_screen(same_screen_instance)
    assert third != second
    assert buttons.wait_for([key], repeat=False, fresh_press=True,
                            fresh_press_token=third) == key
    buttons.end_screen_entry(third)
    assert state["sleeps"] >= 6
    assert buttons._fresh_press_token is None


@pytest.mark.parametrize("release_sleep", [3, 220], ids=["within-timeout", "after-timeout"])
def test_screensaver_release_waits_until_release_even_after_timeout(
    button_module, monkeypatch, release_sleep
):
    module, gpio = button_module
    key = module.HardwareButtonsConstants.KEY1
    buttons = make_buttons(module, gpio, pressed=[key])
    state = schedule_sleeps(monkeypatch, module, {
        release_sleep: lambda: gpio.states.update({key: gpio.HIGH}),
    }, tick=0.05)

    assert buttons.wait_until_all_released(timeout_seconds=10)
    assert gpio.states[key] == gpio.HIGH
    if release_sleep == 220:
        assert state["now"] > 10


def test_screensaver_wait_handles_multiple_release_times(button_module, monkeypatch):
    module, gpio = button_module
    first, second = (module.HardwareButtonsConstants.KEY1,
                     module.HardwareButtonsConstants.KEY3)
    buttons = make_buttons(module, gpio, pressed=[first, second])
    state = schedule_sleeps(monkeypatch, module, {
        2: lambda: gpio.states.update({first: gpio.HIGH}),
        5: lambda: gpio.states.update({second: gpio.HIGH}),
    })
    assert buttons.wait_until_all_released(timeout_seconds=10)
    assert state["sleeps"] == 5


def test_screensaver_gpio_read_error_keeps_waiting_until_recovery(button_module, monkeypatch):
    module, gpio = button_module
    buttons = make_buttons(module, gpio)
    normal_input = gpio.input
    failures = {"remaining": 2}

    def flaky_input(key):
        if failures["remaining"]:
            raise OSError("mock GPIO read failure")
        return normal_input(key)

    gpio.input = flaky_input
    state = schedule_sleeps(monkeypatch, module, {
        2: lambda: failures.update(remaining=0),
    })
    assert buttons.wait_until_all_released(timeout_seconds=1)
    assert state["sleeps"] >= 2


@pytest.mark.parametrize("chord_size", [2, 3])
def test_simultaneous_buttons_are_discarded_until_fresh_single_press(
    button_module, monkeypatch, chord_size
):
    module, gpio = button_module
    keys = module.HardwareButtonsConstants.ALL_KEYS[:chord_size]
    fresh_key = module.HardwareButtonsConstants.KEY3
    buttons = make_buttons(module, gpio, pressed=keys)
    install_controller(monkeypatch)
    changes = {key: gpio.HIGH for key in keys}
    schedule_sleeps(monkeypatch, module, {
        1: lambda: gpio.states.update(changes),
        2: lambda: gpio.states.update({fresh_key: gpio.LOW}),
    })

    assert buttons.wait_for(module.HardwareButtonsConstants.ALL_KEYS) == fresh_key


def test_second_button_while_first_held_does_not_become_a_second_event(
    button_module, monkeypatch
):
    module, gpio = button_module
    first = module.HardwareButtonsConstants.KEY1
    second = module.HardwareButtonsConstants.KEY2
    fresh = module.HardwareButtonsConstants.KEY3
    buttons = make_buttons(module, gpio, pressed=[first])
    install_controller(monkeypatch)
    # First single press is a legitimate event. The next poll sees a chord and
    # must wait for both releases before returning the later fresh press.
    assert buttons.wait_for(module.HardwareButtonsConstants.ALL_KEYS) == first
    schedule_sleeps(monkeypatch, module, {
        1: lambda: gpio.states.update({second: gpio.LOW}),
        2: lambda: gpio.states.update({first: gpio.HIGH}),
        3: lambda: gpio.states.update({second: gpio.HIGH}),
        4: lambda: gpio.states.update({fresh: gpio.LOW}),
    })
    assert buttons.wait_for(module.HardwareButtonsConstants.ALL_KEYS) == fresh


def test_passphrase_keyboard_repeat_remains_enabled(button_module, monkeypatch):
    module, gpio = button_module
    key = module.HardwareButtonsConstants.KEY_PRESS
    buttons = make_buttons(module, gpio, pressed=[key])
    buttons.first_repeat_threshold = -1
    buttons.next_repeat_threshold = 0
    install_controller(monkeypatch)
    assert buttons.wait_for([key]) == key
    assert buttons.wait_for([key]) == key


def test_passphrase_save_button_requires_fresh_press(button_module, monkeypatch):
    module, gpio = button_module
    key = module.HardwareButtonsConstants.KEY3
    buttons = make_buttons(module, gpio, pressed=[key])
    install_controller(monkeypatch)
    schedule_sleeps(monkeypatch, module, {
        1: lambda: gpio.states.update({key: gpio.HIGH}),
        2: lambda: gpio.states.update({key: gpio.LOW}),
    })
    token = buttons.begin_screen_entry()
    assert buttons.wait_for(
        [key], fresh_press=True, fresh_press_token=token
    ) == key


def test_backup_success_requires_fresh_press_before_wallet_creation(
    button_module, monkeypatch
):
    module, gpio = button_module
    key = module.HardwareButtonsConstants.KEY2
    buttons = make_buttons(module, gpio, pressed=[key])
    install_controller(monkeypatch)
    events = []
    schedule_sleeps(monkeypatch, module, {
        1: lambda: (gpio.states.update({key: gpio.HIGH}), events.append("release")),
        2: lambda: (gpio.states.update({key: gpio.LOW}), events.append("fresh-press")),
    })

    from seedcash.gui.screens.screen import LargeIconStatusScreen
    from seedcash.views.generate_seed_views import SeedWordsBackupTestSuccessView
    from seedcash.views.view import View

    storage = SimpleNamespace(
        convert_mnemonic_to_seed=lambda: events.append("convert"),
        create_wallet=lambda: events.append("create-wallet"),
    )
    view = SeedWordsBackupTestSuccessView.__new__(SeedWordsBackupTestSuccessView)
    view.controller = SimpleNamespace(storage=storage)

    def run_screen(screen_cls, **kwargs):
        assert screen_cls is LargeIconStatusScreen
        assert kwargs["sensitive_input"] is True
        token = buttons.begin_screen_entry()
        try:
            return buttons.wait_for(
                module.HardwareButtonsConstants.ALL_KEYS,
                repeat=not kwargs["sensitive_input"],
                fresh_press=kwargs["sensitive_input"],
                fresh_press_token=token,
            )
        finally:
            buttons.end_screen_entry(token)

    view.run_screen = run_screen
    monkeypatch.setattr(View, "__init__", lambda self: None)
    view.run()
    assert events.index("release") < events.index("fresh-press")
    assert events.index("fresh-press") < events.index("create-wallet")


def test_psbt_signing_and_discard_confirmation_use_sensitive_policy(
    button_module, monkeypatch
):
    module, gpio = button_module
    key = module.HardwareButtonsConstants.KEY_PRESS
    buttons = make_buttons(module, gpio, pressed=[key])
    install_controller(monkeypatch)
    schedule_sleeps(monkeypatch, module, {
        1: lambda: gpio.states.update({key: gpio.HIGH}),
        2: lambda: gpio.states.update({key: gpio.LOW}),
    })

    from seedcash.gui.screens.psbt_screens import PSBTFinalizeScreen
    from seedcash.views.psbt_views import PSBTDiscardWarningView

    assert PSBTFinalizeScreen.sensitive_input
    token = buttons.begin_screen_entry()
    assert buttons.wait_for(
        [key],
        repeat=not PSBTFinalizeScreen.sensitive_input,
        fresh_press=PSBTFinalizeScreen.sensitive_input,
        fresh_press_token=token,
    ) == key
    buttons.end_screen_entry(token)

    # The discard view passes the policy explicitly to its generic warning screen;
    # assert the actual call argument rather than the generic class default.
    from seedcash.views.view import View
    calls = []
    monkeypatch.setattr(
        View, "__init__",
        lambda self: setattr(self, "controller", SimpleNamespace(
            discard_psbt=lambda: None, psbt_seed=None
        )),
    )
    monkeypatch.setattr(View, "run_screen", lambda self, cls, **kwargs: calls.append((cls, kwargs)) or 0)
    PSBTDiscardWarningView().run()
    assert calls[0][1]["sensitive_input"] is True


@pytest.mark.parametrize("screen_name", [
    "mnemonic-review",
    "passphrase-entry",
    "passphrase-review",
    "wallet-finalize",
    "psbt-finalize",
])
def test_sensitive_screen_policies_reject_held_entry_button(
    button_module, monkeypatch, screen_name
):
    module, gpio = button_module
    from seedcash.gui.screens.load_seed_screens import (
        SeedAddPassphraseScreen,
        SeedCashSeedWordsScreen,
        SeedReviewPassphraseScreen,
    )
    from seedcash.gui.screens.psbt_screens import PSBTFinalizeScreen
    from seedcash.gui.screens.wallet_screens import SeedFinalizeScreen

    screens = {
        "mnemonic-review": (SeedCashSeedWordsScreen, False),
        "passphrase-entry": (SeedAddPassphraseScreen, True),
        "passphrase-review": (SeedReviewPassphraseScreen, False),
        "wallet-finalize": (SeedFinalizeScreen, False),
        "psbt-finalize": (PSBTFinalizeScreen, False),
    }
    screen_class, repeat = screens[screen_name]
    key = module.HardwareButtonsConstants.KEY2
    buttons = make_buttons(module, gpio, pressed=[key])
    install_controller(monkeypatch)
    state = schedule_sleeps(monkeypatch, module, {
        1: lambda: gpio.states.update({key: gpio.HIGH}),
        2: lambda: gpio.states.update({key: gpio.LOW}),
    })
    token = buttons.begin_screen_entry()
    assert screen_class.sensitive_input
    assert buttons.wait_for(
        [key], repeat=repeat, fresh_press=True, fresh_press_token=token
    ) == key
    assert state["sleeps"] >= 2


def make_visual_group_share_screen(screen_cls, buttons, token, **kwargs):
    screen = screen_cls.__new__(screen_cls)
    screen.hw_inputs = buttons
    screen.renderer = SimpleNamespace(lock=nullcontext())
    screen.top_nav = SimpleNamespace(is_selected=False)
    screen.selected_button = 5
    screen.selected_key = 1
    screen.total_members = kwargs.get("total_members", 1)
    screen.threshold = kwargs.get("threshold", 1)
    screen.text = kwargs.get("text", "Shares")
    screen.passphrase = kwargs.get("passphrase")
    screen.components = [
        SimpleNamespace(is_selected=False, render=lambda: None)
        for _ in range(7)
    ]
    screen._screen_entry_token = token
    screen._render = lambda: None
    return screen


def test_slip_held_entry_waits_for_release_then_fresh_confirm_before_wallet_creation(
    button_module, monkeypatch
):
    module, gpio = button_module
    held_key = module.HardwareButtonsConstants.KEY_PRESS
    buttons = make_buttons(module, gpio, pressed=[held_key])
    install_controller(monkeypatch)
    events = []
    wallet_calls = []
    token = buttons.begin_screen_entry()
    params = SimpleNamespace(
        update_groups=lambda index, values: events.append(("groups", index, values)),
        scheme_is_complete=lambda: True,
    )
    storage = SimpleNamespace(
        scheme=SimpleNamespace(scheme_parameters=params),
        passphrase="",
        create_wallet=lambda: (wallet_calls.append("wallet"), events.append("wallet")),
    )

    from seedcash.gui.screens.slip_screens import VisualGroupShareScreen
    from seedcash.views.generate_slip_views import VisualSharesView

    screen = make_visual_group_share_screen(VisualGroupShareScreen, buttons, token)
    calls = []
    original_wait_for = buttons.wait_for

    def traced_wait_for(*args, **kwargs):
        calls.append(kwargs.copy())
        return original_wait_for(*args, **kwargs)

    buttons.wait_for = traced_wait_for

    def press_after_verified_release():
        assert wallet_calls == []
        events.append("released-without-confirmation")
        gpio.states[held_key] = gpio.LOW
        events.append("fresh-confirm")

    schedule_sleeps(monkeypatch, module, {
        1: lambda: (gpio.states.update({held_key: gpio.HIGH}), events.append("release")),
        2: press_after_verified_release,
    })

    view = VisualSharesView.__new__(VisualSharesView)
    view.controller = SimpleNamespace(storage=storage)
    view.group_index = 0
    view.is_single_level = False
    view.threshold = 1
    view.total_members = 1
    view.run_screen = lambda screen_cls, **kwargs: screen._run()

    result = view.run()
    assert result.View_cls.__name__ == "ListOfGroupsView"
    assert wallet_calls == ["wallet"]
    assert events.index("release") < events.index("released-without-confirmation")
    assert events.index("fresh-confirm") < events.index("wallet")
    assert calls[0]["fresh_press"] is True
    assert calls[0]["repeat"] is False


def test_slip_release_without_repress_does_not_return_confirmation(
    button_module, monkeypatch
):
    module, gpio = button_module
    key = module.HardwareButtonsConstants.KEY_PRESS
    buttons = make_buttons(module, gpio, pressed=[key])
    install_controller(monkeypatch)
    token = buttons.begin_screen_entry()

    from seedcash.gui.screens.slip_screens import VisualGroupShareScreen

    screen = make_visual_group_share_screen(VisualGroupShareScreen, buttons, token)

    class StopAfterRelease(Exception):
        pass

    schedule_sleeps(monkeypatch, module, {
        1: lambda: gpio.states.update({key: gpio.HIGH}),
        2: lambda: (_ for _ in ()).throw(StopAfterRelease()),
    })
    with pytest.raises(StopAfterRelease):
        screen._run()


def test_slip_share_navigation_still_updates_once_and_allows_fresh_confirm(
    button_module, monkeypatch
):
    module, gpio = button_module
    key1 = module.HardwareButtonsConstants.KEY1
    key_press = module.HardwareButtonsConstants.KEY_PRESS
    buttons = make_buttons(module, gpio)
    install_controller(monkeypatch)
    token = buttons.begin_screen_entry()

    from seedcash.gui.screens.slip_screens import VisualGroupShareScreen

    screen = make_visual_group_share_screen(VisualGroupShareScreen, buttons, token)
    schedule_sleeps(monkeypatch, module, {
        1: lambda: gpio.states.update({key1: gpio.LOW}),
        2: lambda: gpio.states.update({key1: gpio.HIGH}),
        3: lambda: gpio.states.update({key_press: gpio.LOW}),
    })

    assert screen._run() == ("CONFIRM", 2, 2)
    assert screen.total_members == 2
