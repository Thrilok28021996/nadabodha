"""The pill's geometry and its degraded path.

The panel itself needs a WindowServer connection, so it is not constructed here;
what is testable is where it lands and that a machine without AppKit (or with
the pill disabled) simply does nothing instead of raising inside a dictation.
"""

import pytest

from svara.ui.native_pill import DOT_WIDTH, HEIGHT, MARGIN_TOP, PADDING_X, NativePill, place_rect


def test_place_rect_centres_horizontally_and_sits_below_the_top_edge():
    visible = (0.0, 0.0, 1440.0, 900.0)
    x, y = place_rect(400, visible)
    assert x == pytest.approx((1440 - 400) / 2)
    assert y == pytest.approx(900 - HEIGHT - MARGIN_TOP)
    assert y + HEIGHT + MARGIN_TOP == pytest.approx(900), "pill hangs the same distance from the top"


def test_place_rect_honours_a_second_display():
    visible = (1920.0, 0.0, 1280.0, 800.0)
    x, _y = place_rect(400, visible)
    assert x == pytest.approx(1920 + (1280 - 400) / 2), "centred on its own screen, not the primary"


def test_disabled_pill_is_inert():
    pill = NativePill(enabled=False)
    assert pill.available is False
    assert pill.isVisible() is False
    pill.show_message("nothing should happen", "busy", 100)
    pill.close()
    assert pill.diagnostics() == {"available": False}


def test_layout_constants_add_up():
    # The label starts after the dot and both fit inside the padding.
    assert DOT_WIDTH > 0 and PADDING_X > 0
    assert PADDING_X + DOT_WIDTH < 420
