"""Tests for v1.5.8 User Agreement alignment and legacy telemetry one-time notice bar."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from hex_helper.config import AppConfig
from hex_helper.ui.hextech_widgets import HextechActionButton
from hex_helper.ui.legacy_telemetry_notice import (
    LEGACY_TELEMETRY_NOTICE_ID,
    USER_AGREEMENT_FALLBACK,
    USER_AGREEMENT_VERSION,
    LegacyTelemetryNoticeBar,
    should_show_legacy_telemetry_notice,
)


def _qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_user_agreement_v158_keywords_and_typography() -> None:
    assert USER_AGREEMENT_VERSION == "v1.5.8-202612"

    root = Path(__file__).resolve().parents[1]
    agreement_path = root / "src" / "hex_helper" / "assets" / "user_agreement.md"
    assert agreement_path.is_file()
    text = agreement_path.read_text(encoding="utf-8")

    assert USER_AGREEMENT_VERSION in text
    assert USER_AGREEMENT_VERSION in USER_AGREEMENT_FALLBACK

    required_keywords = (
        "终局",
        "战斗表现",
        "对局模式",
        "强度先验",
        "LCU",
        "2400/2401/2402",
        "问题反馈",
        "积分",
        "免责",
    )
    for kw in required_keywords:
        assert kw in text, f"user_agreement.md missing required keyword: {kw}"
        assert kw in USER_AGREEMENT_FALLBACK, f"USER_AGREEMENT_FALLBACK missing keyword: {kw}"

    for forbidden in ("*", "**", "~", "～"):
        assert forbidden not in text, f"user_agreement.md contains forbidden character: {forbidden}"
        assert forbidden not in USER_AGREEMENT_FALLBACK, f"USER_AGREEMENT_FALLBACK contains forbidden character: {forbidden}"


def test_should_show_legacy_telemetry_notice_boundaries() -> None:
    default_cfg = AppConfig()
    assert default_cfg.telemetry_enabled is False
    assert should_show_legacy_telemetry_notice(default_cfg, None) is False

    cfg = AppConfig(telemetry_enabled=True)
    assert LEGACY_TELEMETRY_NOTICE_ID not in cfg.acknowledged_notices

    # 1. Guest / unauthenticated or legacy registered user without acknowledgement -> True
    assert should_show_legacy_telemetry_notice(cfg, None) is True
    assert should_show_legacy_telemetry_notice(cfg, {"terms_version": ""}) is True
    assert should_show_legacy_telemetry_notice(cfg, {"terms_version": "v1.5.6-202612"}) is True

    # 2. Telemetry disabled -> False
    cfg_disabled = AppConfig(telemetry_enabled=False)
    assert should_show_legacy_telemetry_notice(cfg_disabled, None) is False
    assert should_show_legacy_telemetry_notice(cfg_disabled, {"terms_version": "v1.5.6-202612"}) is False

    # 3. Already acknowledged in config -> False
    cfg_acked = AppConfig(telemetry_enabled=True, acknowledged_notices=[LEGACY_TELEMETRY_NOTICE_ID])
    assert should_show_legacy_telemetry_notice(cfg_acked, None) is False
    assert should_show_legacy_telemetry_notice(cfg_acked, {"terms_version": "v1.5.6-202612"}) is False

    # 4. Already accepted v1.5.8 User Agreement -> False
    assert should_show_legacy_telemetry_notice(cfg, {"terms_version": "v1.5.8-202612"}) is False
    assert should_show_legacy_telemetry_notice(None, None) is False


def test_legacy_telemetry_notice_bar_standalone_show_geometry() -> None:
    app = _qt_app()
    bar = LegacyTelemetryNoticeBar()
    try:
        bar.show()
        app.processEvents()
        assert bar.isVisible() is True
        assert bar.height() >= 34
        items = (bar.notice_lbl, bar.agree_btn, bar.opt_out_btn, bar.ack_btn)
        for btn in (bar.agree_btn, bar.opt_out_btn, bar.ack_btn):
            g = btn.geometry()
            assert g.top() >= 0
            assert g.left() >= 0
            assert g.bottom() <= bar.height()
            assert g.right() <= bar.width()
        for i, w_a in enumerate(items):
            for w_b in items[i + 1 :]:
                assert not w_a.geometry().intersects(w_b.geometry())
    finally:
        bar.close()
        app.processEvents()


def test_legacy_telemetry_notice_bar_callbacks_geometry_and_hextech_palette() -> None:
    app = _qt_app()
    agree_clicks: list[int] = []
    opt_out_clicks: list[int] = []
    ack_clicks: list[int] = []

    container = QWidget()
    container.resize(960, 140)
    lay = QVBoxLayout(container)
    lay.setContentsMargins(12, 12, 12, 12)

    bar = LegacyTelemetryNoticeBar(
        parent=container,
        on_open_agreement=lambda: agree_clicks.append(1),
        on_opt_out=lambda: opt_out_clicks.append(1),
        on_acknowledge=lambda: ack_clicks.append(1),
    )
    lay.addWidget(bar)
    lay.addStretch(1)

    try:
        assert isinstance(bar.agree_btn, HextechActionButton)
        assert isinstance(bar.opt_out_btn, HextechActionButton)
        assert isinstance(bar.ack_btn, HextechActionButton)
        assert bar.agree_btn.text() == "《用户协议》"
        assert bar.opt_out_btn.text() == "一键关闭上报"
        assert bar.ack_btn.text() == "知道了"
        assert bar.minimumHeight() >= 34

        all_qss = bar.styleSheet() + " " + " ".join(w.styleSheet() for w in bar.findChildren(QWidget))
        upper_qss = all_qss.upper()
        assert "RGBA(6, 26, 40, 224)" in upper_qss
        assert "#0AC8B9" in upper_qss
        assert "#C8AA6E" in upper_qss
        assert "#E2D9C5" in upper_qss
        assert "#FF5A1F" not in upper_qss
        assert "#101113" not in upper_qss

        for width in (960, 720):
            container.resize(width, 160)
            container.show()
            app.processEvents()

            assert bar.isVisible() is True
            assert bar.height() >= 34

            items = (bar.notice_lbl, bar.agree_btn, bar.opt_out_btn, bar.ack_btn)
            for btn in (bar.agree_btn, bar.opt_out_btn, bar.ack_btn):
                g = btn.geometry()
                assert btn.isVisible() is True
                assert g.top() >= 0
                assert g.left() >= 0
                assert g.bottom() <= bar.height(), f"Button clipped vertically at width={width}: {g} vs h={bar.height()}"
                assert g.right() <= bar.width(), f"Button clipped horizontally at width={width}: {g} vs w={bar.width()}"

            for i, w_a in enumerate(items):
                for w_b in items[i + 1 :]:
                    assert not w_a.geometry().intersects(w_b.geometry()), (
                        f"Overlapping widgets at width={width}: {w_a.geometry()} vs {w_b.geometry()}"
                    )

        bar.agree_btn.click()
        app.processEvents()
        assert agree_clicks == [1]
        assert bar.isVisible() is True

        bar.opt_out_btn.click()
        app.processEvents()
        assert opt_out_clicks == [1]
        assert bar.isVisible() is False

        bar.show()
        app.processEvents()
        assert bar.isVisible() is True

        bar.ack_btn.click()
        app.processEvents()
        assert ack_clicks == [1]
        assert bar.isVisible() is False
    finally:
        container.close()
        app.processEvents()


def test_load_user_agreement_text_falls_back_when_disk_asset_is_stale(tmp_path: Path, monkeypatch) -> None:
    import sys

    from hex_helper.ui import account_dialogs

    stale_assets = tmp_path / "stale_assets"
    stale_assets.mkdir(parents=True)
    (stale_assets / "user_agreement.md").write_text(
        "HexHelper 用户服务协议（v1.5.6-202612）\n旧版文本",
        encoding="utf-8",
    )
    monkeypatch.setattr(account_dialogs, "ASSETS_DIR", stale_assets)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    loaded = account_dialogs.load_user_agreement_text()
    assert loaded == USER_AGREEMENT_FALLBACK
    assert USER_AGREEMENT_VERSION in loaded

    fresh_assets = tmp_path / "fresh_assets"
    fresh_assets.mkdir(parents=True)
    fresh_text = f"HexHelper 用户服务协议（{USER_AGREEMENT_VERSION}）\n完整新版文本"
    (fresh_assets / "user_agreement.md").write_text(fresh_text, encoding="utf-8")
    monkeypatch.setattr(account_dialogs, "ASSETS_DIR", fresh_assets)
    assert account_dialogs.load_user_agreement_text() == fresh_text
