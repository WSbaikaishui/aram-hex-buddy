"""Tests for embedded official hidden MMR lookup panel, URL construction, Riot ID extraction, and LookupWindow integration."""

from __future__ import annotations

import os
from urllib.parse import quote

import pytest

from hex_helper.config import AppConfig
from hex_helper.game.lobby_scout import LobbyScoutSnapshot, PlayerScoutCard, _extract_riot_id
from hex_helper.ui.external_rating_panel import (
    DEFAULT_RATING_PROVIDER,
    EmbeddedRatingPanel,
    InGameRatingOverlay,
    build_rating_url,
    is_webengine_supported,
    normalize_provider_key,
    normalize_riot_id,
)


def test_normalize_riot_id_handles_cjk_fullwidth_and_whitespace() -> None:
    assert normalize_riot_id("  提莫 # 12345 ") == ("提莫#12345", "提莫", "12345")
    assert normalize_riot_id("Faker＃KR1") == ("Faker#KR1", "Faker", "KR1")
    assert normalize_riot_id("OnlyName") == ("OnlyName", "OnlyName", "")
    assert normalize_riot_id("   ") == ("", "", "")
    assert normalize_riot_id(None) == ("", "", "")


def test_build_rating_url_aramhex_aramkit_hexdata() -> None:
    assert normalize_provider_key("unknown") == DEFAULT_RATING_PROVIDER
    assert normalize_provider_key("ARAMKIT") == "aramkit"

    # AramHex native hash direct-load URL
    assert build_rating_url("aramhex", "提莫#12345") == (
        f"https://aramhex.com/rank/#{quote('提莫#12345', safe='')}"
    )
    assert build_rating_url("aramhex", "") == "https://aramhex.com/rank/"
    assert build_rating_url("aramhex", "NoTagName") == "https://aramhex.com/rank/"

    # ARAMKit native query-param direct-load URL
    assert build_rating_url("aramkit", "提莫#12345") == (
        f"https://aramkit.cn/zh-CN/rating?gameName={quote('提莫', safe='')}&tagLine=12345"
    )
    assert build_rating_url("aramkit", "") == "https://aramkit.cn/zh-CN/rating"

    # Hexdata official login-based lookup page
    assert build_rating_url("hexdata", "提莫#12345") == "https://hexdata.com.cn/matchmaking-position"


def test_extract_riot_id_from_lcu_payloads() -> None:
    assert _extract_riot_id({"riotIdGameName": "亚索", "riotIdTagLine": "88888"}) == "亚索#88888"
    assert _extract_riot_id({"gameName": "Ezreal", "tagLine": "#CN1"}) == "Ezreal#CN1"
    assert _extract_riot_id({"summonerName": "提莫＃12345"}) == "提莫#12345"
    assert _extract_riot_id({"summonerName": "PlainLegacyName"}) == ""


def test_app_config_persists_rating_lookup_prefs() -> None:
    cfg = AppConfig.from_dict(
        {
            "rating_lookup_provider": "ARAMKIT",
            "last_rating_lookup_id": "  提莫#12345 ",
            "auto_show_rating_on_game_start": False,
        }
    )
    assert cfg.rating_lookup_provider == "aramkit"
    assert cfg.last_rating_lookup_id == "提莫#12345"
    assert cfg.auto_show_rating_on_game_start is False

    fallback = AppConfig.from_dict({"rating_lookup_provider": "invalid_site"})
    assert fallback.rating_lookup_provider == "aramhex"
    assert fallback.last_rating_lookup_id == ""
    assert fallback.auto_show_rating_on_game_start is True


def test_embedded_rating_panel_offscreen_safe_and_direct_autoload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert is_webengine_supported() is False

    saved_prefs: list[tuple[str, str]] = []
    panel = EmbeddedRatingPanel(
        initial_provider="aramhex",
        initial_riot_id="",
        on_prefs_changed=lambda p, rid: saved_prefs.append((p, rid)),
    )
    try:
        panel.ensure_loaded()
        assert panel.last_loaded_url == "https://aramhex.com/rank/"
        assert panel.has_live_webengine is False

        # Auto-populates and auto-loads when LCU reports local summoner Riot ID
        panel.show()
        panel.set_current_riot_id("提莫#12345", auto_load_if_visible=True)
        assert panel.active_riot_id == "提莫#12345"
        assert panel.last_loaded_url == f"https://aramhex.com/rank/#{quote('提莫#12345', safe='')}"
        assert panel.self_btn.isEnabled() is True

        # Switching provider immediately loads ARAMKit direct query URL for the same ID
        panel.set_provider("aramkit", load_now=True)
        assert panel.last_loaded_url == (
            f"https://aramkit.cn/zh-CN/rating?gameName={quote('提莫', safe='')}&tagLine=12345"
        )
        assert saved_prefs[-1] == ("aramkit", "提莫#12345")

        # Lobby quick-chips populate and clicking switches to teammate lookup
        panel.set_lobby_players([("亚索·队友A", "队友A#10001"), ("无效无编号", "NoTag")])
        assert len(panel._quick_player_buttons) == 1
        panel._quick_player_buttons[0].click()
        assert panel.active_riot_id == "队友A#10001"
        assert panel.last_loaded_url == (
            f"https://aramkit.cn/zh-CN/rating?gameName={quote('队友A', safe='')}&tagLine=10001"
        )

        # Clicking "查自己" switches back to local LCU account
        panel.self_btn.click()
        assert panel.active_riot_id == "提莫#12345"
        app.processEvents()
    finally:
        panel.shutdown_webview()
        panel.close()


def test_lookup_window_hidden_mmr_tab_defaults_to_embedded_direct_load(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("HEX_HELPER_DATA_DIR", str(tmp_path))
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from hex_helper.ui.lookup_window import LookupWindow

    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(rating_lookup_provider="aramhex")
    win = LookupWindow(cfg=cfg)
    try:
        assert win.rating_web_panel is not None
        assert win._scout_submode == "web"
        assert win.scout_subpages is not None
        assert win.scout_subpages.currentIndex() == 0

        # Switching to tab 4 ("十人隐藏分") directly loads embedded score view without extra clicks
        win.set_current_riot_id("盖伦#66666")
        win._switch_page(4)
        assert win.rating_web_panel.last_loaded_url == f"https://aramhex.com/rank/#{quote('盖伦#66666', safe='')}"

        # Receiving a LobbyScoutSnapshot populates quick player chips AND keeps radar cards working
        card = PlayerScoutCard(
            puuid="p-1",
            summoner_name="拉克丝",
            champion_id="99",
            champion_name="拉克丝",
            team="ORDER",
            hex_rating=2450,
            rank_label="翡翠",
            aram_wr=0.58,
            aram_games=12,
            kda=3.6,
            streak_tag="3连胜",
            premade_group="",
            hidden_history=False,
            riot_id="拉克丝#99999",
        )
        snap = LobbyScoutSnapshot(
            my_team=(card,),
            enemy_team=(),
            mvp_card=card,
            mvp_lead_gap=0,
            top_enemy_card=None,
            premade_notes=(),
            degraded_count=0,
        )
        win.set_lobby_scout(snap, source="champ_select")
        assert len(win.rating_web_panel._quick_player_buttons) == 1

        # Clicking open_embedded_rating_for jumps directly to embedded view and loads that player
        win._switch_scout_submode("radar")
        assert win.scout_subpages.currentIndex() == 1
        win.open_embedded_rating_for("拉克丝#99999")
        assert win.scout_subpages.currentIndex() == 0
        assert win.rating_web_panel.last_loaded_url == f"https://aramhex.com/rank/#{quote('拉克丝#99999', safe='')}"
        app.processEvents()
    finally:
        win.close()


def test_in_game_rating_overlay_auto_popup_combat_autohide_and_edge_drawer_wiring(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("HEX_HELPER_DATA_DIR", str(tmp_path))
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from hex_helper.ui.edge_drawer import EdgeBuildDrawer

    app = QApplication.instance() or QApplication([])

    ov = InGameRatingOverlay(initial_provider="aramhex")
    assert ov.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is False
    opened_ids: list[str] = []
    drawer = EdgeBuildDrawer(on_open_rating_overlay=lambda rid: opened_ids.append(rid))
    try:
        ov.set_current_riot_id("提莫#12345")
        ov.sync_lobby_teams(
            allies=[("提莫·我", "提莫#12345"), ("亚索·队友", "亚索#22222")],
            enemies=[("拉克丝·敌方", "拉克丝#33333")],
        )
        assert len(ov.panel._quick_player_buttons) == 3

        # Auto-show on game entry loads local Riot ID immediately
        ov.show_for_game(auto_popup=True)
        assert ov.isVisible() is True
        assert ov.shown_for_match is True
        assert ov.panel.last_loaded_url == f"https://aramhex.com/rank/#{quote('提莫#12345', safe='')}"

        # Before 95s combat threshold: stays open; temporary unfocus hide restores cleanly on return
        assert ov.maybe_auto_hide_for_combat(70.0) is False
        assert ov.isVisible() is True
        ov.hide_for_game_unfocus()
        assert ov.isVisible() is False
        assert ov.restore_after_game_focus() is True
        assert ov.isVisible() is True

        # At >= 95s with no recent manual click: auto-hides cleanly
        assert ov.maybe_auto_hide_for_combat(100.0) is True
        assert ov.isVisible() is False

        # Manual re-open for a specific enemy stays open and resets dismiss flag
        ov.show_for_game(riot_id="拉克丝#33333", auto_popup=False)
        assert ov.isVisible() is True
        assert ov.panel.last_loaded_url == f"https://aramhex.com/rank/#{quote('拉克丝#33333', safe='')}"
        assert ov.maybe_auto_hide_for_combat(120.0) is False

        # Clicking close marks dismissed for current match; reset_for_new_match clears it
        ov.close_btn.click()
        assert ov.dismissed_for_match is True
        assert ov.isVisible() is False
        ov.show_for_game(auto_popup=True)
        assert ov.isVisible() is False
        ov.reset_for_new_match()
        assert ov.dismissed_for_match is False

        # EdgeBuildDrawer radar card button and per-player lookup button trigger callback
        ally = PlayerScoutCard(
            puuid="a1", summoner_name="提莫", champion_id="17", champion_name="提莫",
            team="ORDER", hex_rating=2400, rank_label="翡翠", aram_wr=0.55, aram_games=10,
            kda=3.1, streak_tag="", premade_group="", hidden_history=False, riot_id="提莫#12345",
        )
        enemy = PlayerScoutCard(
            puuid="e1", summoner_name="拉克丝", champion_id="99", champion_name="拉克丝",
            team="CHAOS", hex_rating=2750, rank_label="钻石", aram_wr=0.62, aram_games=16,
            kda=4.2, streak_tag="4连胜", premade_group="车队A", hidden_history=False,
            is_mvp_carry=True, riot_id="拉克丝#33333",
        )
        snap = LobbyScoutSnapshot(
            my_team=(ally,), enemy_team=(enemy,), mvp_card=enemy,
            mvp_lead_gap=350, top_enemy_card=enemy, premade_notes=("敌方双排",), degraded_count=0,
        )
        drawer.set_lobby_scout(snap, game_time_s=0.0)
        drawer.rating_hdr_btn.click()
        assert opened_ids == [""]
        drawer.radar_web_btn.click()
        assert opened_ids == ["", ""]
        drawer._toggle_radar_detail()
        # Find one of the per-row '查' buttons in radar_detail_wrap
        from PySide6.QtWidgets import QPushButton
        row_btns = [b for b in drawer.radar_detail_wrap.findChildren(QPushButton) if b.text() == "查"]
        assert len(row_btns) == 2
        row_btns[1].click()
        assert opened_ids[-1] == "拉克丝#33333"
        app.processEvents()
    finally:
        drawer.close()
        ov.close()
