"""The dictation pill, drawn as a native NSPanel.

A Qt window cannot appear over another application's fullscreen Space. The
window class is what matters, not the level: fullscreen apps sit at
``NSMainMenuWindowLevel + 1`` and only ``NSPanel`` participates in those Spaces.
That is the same conclusion Handy reached for the identical bug
(cjpais/Handy#361), and it replaces the earlier attempts here -- raising the Qt
window's level and borrowing activation for 350 ms -- which treated the symptom.

The panel is non-activating, ignores the mouse, and never becomes key, so it can
appear over a fullscreen app without taking focus from the app being dictated
into.
"""

from __future__ import annotations

from PySide6.QtCore import QTimer

BUSY = "busy"
SUCCESS = "success"
ERROR = "error"

_DOT_COLORS = {
    BUSY: (0.796, 0.651, 0.969),  # cba6f7
    SUCCESS: (0.651, 0.890, 0.631),  # a6e3a1
    ERROR: (0.953, 0.545, 0.659),  # f38ba8
}

#: Collection behaviour from the working fix in cjpais/Handy: join every Space,
#: auxiliary next to a fullscreen app, stationary, and out of the window cycle.
BEHAVIOUR_CAN_JOIN_ALL_SPACES = 1
BEHAVIOUR_STATIONARY = 16
BEHAVIOUR_IGNORES_CYCLE = 64
BEHAVIOUR_FULL_SCREEN_AUXILIARY = 256

MARGIN_TOP = 28
PADDING_X = 16
DOT_WIDTH = 22
HEIGHT = 34


def place_rect(width: int, visible_frame, screen_or_none=None) -> tuple[float, float]:
    """Top-centre of the screen, as AppKit coordinates (origin bottom-left)."""
    height = HEIGHT
    return (
        visible_frame[0] + (visible_frame[2] - width) / 2.0,
        visible_frame[1] + visible_frame[3] - height - MARGIN_TOP,
    )


class NativePill:
    """A native status pill with the API the window code already expects."""

    def __init__(self, enabled: bool = True) -> None:
        self._panel = None
        self._label = None
        self._dot = None
        self._available = False
        self._hide_timer = QTimer()
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.close)
        if enabled:
            self._build()

    # -- lifecycle ---------------------------------------------------------

    def _build(self) -> None:
        try:
            from AppKit import (
                NSBackingStoreBuffered,
                NSColor,
                NSFont,
                NSPanel,
                NSScreen,
                NSTextField,
                NSView,
                NSWindowCollectionBehaviorCanJoinAllSpaces,
                NSWindowCollectionBehaviorFullScreenAuxiliary,
                NSWindowCollectionBehaviorIgnoresCycle,
                NSWindowCollectionBehaviorStationary,
                NSWindowStyleMaskBorderless,
                NSWindowStyleMaskNonactivatingPanel,
                NSStatusWindowLevel,
            )
            from Foundation import NSMakeRect
        except Exception:  # noqa: BLE001 - not macOS, or PyObjC missing
            return
        self._NS = {
            "NSColor": NSColor,
            "NSFont": NSFont,
            "NSMakeRect": NSMakeRect,
            "NSScreen": NSScreen,
            "NSTextField": NSTextField,
            "NSView": NSView,
        }
        try:
            style = NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel
            panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(0, 0, 420, HEIGHT), style, NSBackingStoreBuffered, False
            )
            panel.setLevel_(NSStatusWindowLevel)
            panel.setCollectionBehavior_(
                NSWindowCollectionBehaviorCanJoinAllSpaces
                | NSWindowCollectionBehaviorFullScreenAuxiliary
                | NSWindowCollectionBehaviorStationary
                | NSWindowCollectionBehaviorIgnoresCycle
            )
            panel.setHidesOnDeactivate_(False)
            panel.setCanHide_(False)
            panel.setReleasedWhenClosed_(False)
            panel.setOpaque_(False)
            panel.setBackgroundColor_(NSColor.clearColor())
            panel.setHasShadow_(True)
            panel.setIgnoresMouseEvents_(True)
            panel.setBecomesKeyOnlyIfNeeded_(True)

            content = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 420, HEIGHT))
            content.setWantsLayer_(True)
            layer = content.layer()
            layer.setBackgroundColor_(
                NSColor.colorWithCalibratedRed_green_blue_alpha_(0.094, 0.094, 0.145, 0.94).CGColor()
            )
            layer.setCornerRadius_(14.0)
            layer.setBorderWidth_(1.0)
            layer.setBorderColor_(
                NSColor.colorWithCalibratedRed_green_blue_alpha_(0.271, 0.278, 0.353, 0.86).CGColor()
            )

            dot = self._make_label("●", 12.0, NSMakeRect(PADDING_X, 9, DOT_WIDTH, 16))
            label = self._make_label("", 12.0, NSMakeRect(PADDING_X + DOT_WIDTH, 9, 420 - PADDING_X - DOT_WIDTH - 12, 16))
            content.addSubview_(dot)
            content.addSubview_(label)
            panel.setContentView_(content)

            self._panel, self._label, self._dot = panel, label, dot
            self._available = True
        except Exception:  # noqa: BLE001 - the pill is cosmetic; never break dictation
            self._panel = self._label = self._dot = None
            self._available = False

    def _make_label(self, text: str, size: float, rect):
        NSTextField, NSFont, NSColor = self._NS["NSTextField"], self._NS["NSFont"], self._NS["NSColor"]
        field = NSTextField.alloc().initWithFrame_(rect)
        field.setBezeled_(False)
        field.setDrawsBackground_(False)
        field.setEditable_(False)
        field.setSelectable_(False)
        field.setFont_(NSFont.systemFontOfSize_(size))
        field.setTextColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(0.804, 0.839, 0.957, 1.0))
        field.setStringValue_(text)
        field.setLineBreakMode_(4)  # truncate the tail
        return field

    # -- API ---------------------------------------------------------------

    @property
    def available(self) -> bool:
        return self._available

    def isVisible(self) -> bool:
        return bool(self._panel is not None and self._panel.isVisible())

    def show_message(self, text: str, kind: str = BUSY, timeout_ms: int = 0) -> None:
        if not self._available:
            return
        self._text = text
        self._label.setStringValue_(text)
        red, green, blue = _DOT_COLORS.get(kind, _DOT_COLORS[BUSY])
        self._dot.setTextColor_(
            self._NS["NSColor"].colorWithCalibratedRed_green_blue_alpha_(red, green, blue, 1.0)
        )
        self._resize_to_text(text)
        self._place()
        self._panel.orderFrontRegardless()
        self._hide_timer.stop()
        if timeout_ms > 0:
            self._hide_timer.start(timeout_ms)

    def close(self) -> None:
        self._hide_timer.stop()
        if self._panel is not None:
            self._panel.orderOut_(None)

    # -- internals ---------------------------------------------------------

    def _resize_to_text(self, text: str) -> None:
        width = 420
        try:
            self._label.sizeToFit()
            width = int(min(520, max(180, self._label.frame().size.width + PADDING_X + DOT_WIDTH + 28)))
            self._label.setFrame_(((PADDING_X + DOT_WIDTH), 9, width - PADDING_X - DOT_WIDTH - 16, 16))
            self._panel.setContentSize_((width, HEIGHT))
            content = self._panel.contentView()
            content.setFrame_(((0, 0), (width, HEIGHT)))
        except Exception:  # noqa: BLE001 - keep the last good size
            return

    def _place(self) -> None:
        try:
            from AppKit import NSEvent, NSScreen

            screen = NSScreen.mainScreen()
            point = NSEvent.mouseLocation()
            for candidate in NSScreen.screens():
                frame = candidate.frame()
                if (
                    frame.origin.x <= point.x <= frame.origin.x + frame.size.width
                    and frame.origin.y <= point.y <= frame.origin.y + frame.size.height
                ):
                    screen = candidate
                    break
            if screen is None:
                return
            visible = screen.visibleFrame()
            frame = (
                visible.origin.x,
                visible.origin.y,
                visible.size.width,
                visible.size.height,
            )
            width = self._panel.frame().size.width
            x, y = place_rect(width, frame)
            self._panel.setFrameOrigin_((x, y))
        except Exception:  # noqa: BLE001 - keep the default position
            return

    def diagnostics(self) -> dict:
        """What the panel actually is, for the log and for tests."""
        if self._panel is None:
            return {"available": False}
        return {
            "available": True,
            "class": type(self._panel).__name__,
            "level": int(self._panel.level()),
            "behaviour": int(self._panel.collectionBehavior()),
            "on_active_space": bool(self._panel.isOnActiveSpace()),
            "visible": bool(self._panel.isVisible()),
            "frame": [round(v, 1) for v in (
                self._panel.frame().origin.x,
                self._panel.frame().origin.y,
                self._panel.frame().size.width,
                self._panel.frame().size.height,
            )],
        }
