import re
from pathlib import Path

import pytest
from PySide6.QtGui import QFont, QFontDatabase, QFontMetrics

from gelinspect.services.appearance_service import AppearancePreferences
from gelinspect.ui.theme.appearance import system_body_size, tokens_for_preferences
from gelinspect.ui.theme.fonts import BUNDLED_FONT_FILES, FONT_DIR, load_fonts, mono_font, sans_font
from gelinspect.ui.theme.stylesheet import build_stylesheet
from gelinspect.ui.theme.tokens import LIGHT

UI = Path(__file__).resolve().parents[2] / "src" / "gelinspect" / "ui"


def test_stylesheet_has_no_unresolved_placeholders() -> None:
    from gelinspect.services.appearance_service import AppearancePreferences
    from gelinspect.ui.theme.appearance import tokens_for_preferences

    for palette in ("teal", "blue", "gray"):
        qss = build_stylesheet(tokens_for_preferences(AppearancePreferences(palette=palette)))
        assert not re.findall(r"\$\{?\w+\}?", qss)
        assert "QCalendarWidget" in qss
        assert "qt_calendar_navigationbar" in qss
        assert "QCalendarWidget QAbstractItemView:enabled" in qss
    light_qss = build_stylesheet(LIGHT)
    assert "#0E5A66" in light_qss
    assert "Noto Sans SC" in light_qss


def test_no_hardcoded_colors_in_widgets() -> None:
    offenders = [
        p.name
        for p in (UI / "widgets").glob("*.py")
        if re.search(r"#[0-9A-Fa-f]{6}\b", p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_fonts_bundled_and_loaded(qapp: object) -> None:
    for name in BUNDLED_FONT_FILES:
        assert (FONT_DIR / name).is_file(), name
    report = load_fonts(force=True)
    assert report.missing == ()
    assert report.sans_bundled
    assert report.mono_bundled
    assert report.mono == report.sans == "Noto Sans SC"
    assert mono_font(18).family() == sans_font(18).family()
    assert mono_font(18).pixelSize() == 18
    metrics = QFontMetrics(mono_font(18))
    digit_widths = [metrics.horizontalAdvance(digit) for digit in "0123456789"]
    assert len(set(digit_widths)) == 1


@pytest.mark.parametrize(("system_size", "expected"), [(8, 13), (14, 14), (36, 16)])
def test_system_size_is_bounded(system_size: int, expected: int) -> None:
    tokens = tokens_for_preferences(AppearancePreferences(), system_size=system_size)
    assert tokens.type.body == expected
    assert tokens.type.hero <= 64


@pytest.mark.parametrize("palette", ["teal", "blue", "gray"])
@pytest.mark.parametrize("font_scale", ["system", "small", "large"])
def test_each_style_and_size_keeps_semantic_result_colors(palette: str, font_scale: str) -> None:
    tokens = tokens_for_preferences(
        AppearancePreferences(palette=palette, font_scale=font_scale), system_size=14
    )
    assert tokens.colors.positive == "#B4480F"
    assert tokens.colors.negative == "#1F8A4C"
    assert tokens.colors.review == "#6D3FB5"


@pytest.mark.parametrize(("system_size", "expected"), [(8, 13), (14, 14), (36, 16)])
def test_detected_system_font_is_bounded(
    system_size: int, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    font = QFont()
    font.setPixelSize(system_size)
    monkeypatch.setattr(QFontDatabase, "systemFont", lambda _kind: font)
    assert system_body_size() == expected
