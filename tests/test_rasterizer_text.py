from firmware.hal.display import rasterizer
from firmware.hal.display.profiles import PROFILE_2_13


def test_control_characters_in_a_line_do_not_break_rendering():
    # A newline in a catalog item name used to raise "raqm_layout() failed".
    with_controls = rasterizer.render(PROFILE_2_13, ["M31\nAndromeda", "a\r\nb", "tab\there"])
    with_spaces = rasterizer.render(PROFILE_2_13, ["M31 Andromeda", "a  b", "tab here"])
    assert with_controls == with_spaces


def test_line_and_paragraph_separators_do_not_break_rendering():
    # U+2028/U+2029 are not category Cc but also make raqm_layout() raise.
    separated = rasterizer.render(PROFILE_2_13, ["a\u2029b", "c\u2028d"])
    spaced = rasterizer.render(PROFILE_2_13, ["a b", "c d"])
    assert separated == spaced


def test_text_size_ignores_control_characters():
    assert rasterizer.text_size("a\nb", 12) == rasterizer.text_size("a b", 12)
