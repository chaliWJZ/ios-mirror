"""按键分类：普通键发给手机，Command 组合才走快捷键。"""
import pygame

import ios_mirror
from pymobiledevice3.remote.core_device.hid_service import KEY_A, KEY_H, KEY_L, KEY_LEFT_SHIFT


def test_letter_goes_to_keyboard():
    assert ios_mirror.key_action(pygame.K_h, 0, "h") == ("type", (KEY_H, False))
    assert ios_mirror.key_action(pygame.K_a, 0, "A") == ("type", (KEY_A, True))


def test_command_shortcuts_are_buttons():
    meta = pygame.KMOD_META
    assert ios_mirror.key_action(pygame.K_h, meta, "h") == ("button", ("home",))
    assert ios_mirror.key_action(pygame.K_l, meta, "l") == ("button", ("lock",))
    assert ios_mirror.key_action(pygame.K_UP, meta, "") == ("button", ("volume_up",))
    assert ios_mirror.key_action(pygame.K_EQUALS, meta, "=") == ("button", ("volume_up",))
    assert ios_mirror.key_action(pygame.K_DOWN, meta, "") == ("button", ("volume_down",))
    assert ios_mirror.key_action(pygame.K_MINUS, meta, "-") == ("button", ("volume_down",))


def test_plain_h_and_l_are_not_shortcuts():
    assert ios_mirror.key_action(pygame.K_l, 0, "l")[0] == "type"
    assert ios_mirror.key_action(pygame.K_UP, 0, "") == ("type", (ios_mirror.KEY_UP, False))


def test_frame_crop_drops_encoder_padding():
    assert ios_mirror.frame_crop(1248, 2704, 1242, 2688) == (1242, 2688)
    assert ios_mirror.frame_crop(100, 200, 0, 0) == (100, 200)


def test_scale_bgra_resizes_off_the_main_path():
    raw = bytes([1, 2, 3, 255]) * 4
    out = ios_mirror.scale_bgra(raw, 2, 2, 2, 2, (1, 1))
    assert out is not None and len(out) == 4
    assert ios_mirror.scale_bgra(b"", 2, 2, 2, 2, (1, 1)) is None


def test_close_button_and_quit_event_both_exit():
    assert ios_mirror.is_user_quit(pygame.QUIT) is True
    assert ios_mirror.is_user_quit(pygame.WINDOWCLOSE) is True
    assert ios_mirror.is_user_quit(pygame.KEYDOWN) is False


def test_command_q_quits():
    assert ios_mirror.key_action(pygame.K_q, pygame.KMOD_META, "q") == ("quit", ())
    assert ios_mirror.key_action(pygame.K_q, 0, "q")[0] == "type"


def test_escape_quits_even_with_command():
    assert ios_mirror.key_action(pygame.K_ESCAPE, pygame.KMOD_META, "") == ("quit", ())


def test_session_dead_when_flag_or_tunnel_drops():
    class Tunnel:
        _exit_stack = object()

    up = Tunnel()
    assert ios_mirror.session_dead(False, up) is False
    assert ios_mirror.session_dead(True, up) is True
    up._exit_stack = None
    assert ios_mirror.session_dead(False, up) is True
    assert ios_mirror.session_dead(False, None) is False


def test_cable_unplugged_only_after_tunnel_drops():
    assert ios_mirror.cable_unplugged(None) is False

    class Tunnel:
        _exit_stack = object()

    up = Tunnel()
    assert ios_mirror.cable_unplugged(up) is False
    up._exit_stack = None
    assert ios_mirror.cable_unplugged(up) is True


def test_wheel_up_moves_finger_up():
    assert ios_mirror.wheel_finger_delta(1) == -ios_mirror.WHEEL_DRAG
    assert ios_mirror.wheel_finger_delta(-2) == 2 * ios_mirror.WHEEL_DRAG
    assert ios_mirror.wheel_finger_delta(0) == 0


def test_shift_letter_pins_shift():
    kind, payload = ios_mirror.key_action(pygame.K_a, pygame.KMOD_SHIFT, "A")
    assert kind == "type"
    assert payload == (KEY_A, True)
    assert KEY_LEFT_SHIFT != payload[0]
