"""Dictation status banner: state, pulse and auto-hide."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtTest import QTest
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from svara.ui import banner as banner_module


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_busy_banner_shows_and_pulses(app):
    widget = banner_module.StatusBanner()
    widget.show_message("Transcribing…")
    assert widget.isVisible()
    assert widget._text.text() == "Transcribing…"
    assert widget._pulse.isActive()
    widget.close()


def test_success_hides_after_timeout(app):
    widget = banner_module.StatusBanner()
    widget.show_message("Pasted", banner_module.SUCCESS, timeout_ms=60)
    assert not widget._pulse.isActive()
    assert widget.isVisible()
    QTest.qWait(250)
    assert not widget.isVisible()


def test_error_uses_error_colour(app):
    widget = banner_module.StatusBanner()
    widget.show_message("No speech detected", banner_module.ERROR, timeout_ms=0)
    assert "#f38ba8" in widget._dot.styleSheet()
    widget.close()


def test_pinning_reports_why_it_did_not_apply(monkeypatch):
    import svara.ui.banner as banner
    """A pill that never appears must be diagnosable from the log: the pin used
    to swallow every failure, so "no window yet", "no PyObjC" and "placed
    off-screen" all looked identical."""
    from svara.ui import banner

    app = QGuiApplication.instance() or QGuiApplication([])
    widget = banner.StatusBanner()
    report = banner.pin_window_to_every_space(widget)
    assert report["applied"] is False
    assert report["reason"], "a skipped pin must say why"
    assert report["reason"].startswith("headless-platform"), "offscreen must be named, not guessed at"
    widget.close()


def test_pinning_is_a_no_op_off_cocoa(monkeypatch):
    from svara.ui import banner

    class FakeApp:
        def platformName(self):
            return "offscreen"

    monkeypatch.setattr(banner.QGuiApplication, "instance", staticmethod(lambda: FakeApp()))
    report = banner.pin_window_to_every_space(object())
    assert report["applied"] is False
    assert report["platform"] == "offscreen"
    assert report["reason"] == "headless-platform (offscreen)"


def test_a_non_headless_platform_is_still_attempted(monkeypatch):
    import svara.ui.banner as banner
    """Any real platform gets the PyObjC path; only headless ones are refused."""

    class FakeApp:
        def platformName(self):
            return "cocoa"

    monkeypatch.setattr(banner.QGuiApplication, "instance", staticmethod(lambda: FakeApp()))
    report = banner.pin_window_to_every_space(object())
    assert report["platform"] == "cocoa"
    assert report["applied"] is False, "a plain object has no NSView to pin"
    assert report["reason"].startswith("failed ("), report["reason"]


def test_no_qapplication_is_reported_distinctly(monkeypatch):
    import svara.ui.banner as banner
    monkeypatch.setattr(banner.QGuiApplication, "instance", staticmethod(lambda: None))
    report = banner.pin_window_to_every_space(object())
    assert report["reason"] == "no-qapplication"
