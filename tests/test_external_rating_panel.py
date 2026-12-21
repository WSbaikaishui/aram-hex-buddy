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
    RatingHistoryStore,
    build_rating_url,
    is_webengine_supported,
    normalize_provider_key,
    normalize_riot_id,
    reset_rating_history_store_cache,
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


def test_external_rating_slow_scan_paces_one_by_one_caches_scores_and_stops_on_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("HEX_HELPER_DATA_DIR", str(tmp_path))
    reset_rating_history_store_cache()
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    panel = EmbeddedRatingPanel(initial_provider="aramhex")
    try:
        assert panel.SLOW_SCAN_INTERVAL_MS >= 12_000
        panel.set_current_riot_id("我#10001", auto_load_if_visible=False)
        panel.set_lobby_teams(
            allies=[("提莫·我", "我#10001"), ("亚索·友", "友#10002")],
            enemies=[("拉克丝·敌", "敌#10003")],
            match_key="gid:5001",
        )
        assert not panel.slow_scan_btn.isHidden()

        # Starting slow scan loads ONLY the first player (self) and schedules the next one (never all at once)
        assert panel.start_slow_scan(auto=False) is True
        assert panel.is_slow_scan_active is True
        assert panel.active_riot_id == "我#10001"
        assert panel._slow_scan_timer.isActive() is True

        # Extracted visible score updates chip badge and persists to disk for same-day dedup
        panel._on_dom_score_extracted("我#10001", "aramhex", {"score": "2450分", "band": "高分"})
        assert "2450" in panel._chip_meta["我#10001"][0].text()
        assert panel._get_cached_badge("aramhex", "我#10001") == "2450"
        assert (tmp_path / RatingHistoryStore.CACHE_FILENAME).is_file()

        # Step to 2nd player
        panel._step_slow_scan()
        assert panel.active_riot_id == "友#10002"

        # Rate-limit error from page immediately halts slow-scan (no retry spam)
        panel._on_dom_score_extracted("友#10002", "aramhex", {"err": "今日查询次数已达上限"})
        assert panel.is_slow_scan_active is False
        assert panel._slow_scan_timer.isActive() is False
        assert "限流" in panel.status_lbl.text() or "上限" in panel.status_lbl.text()

        # Re-starting skips already-cached player 我#10001 and starts directly from 友#10002
        assert panel.start_slow_scan(auto=False) is True
        assert panel.active_riot_id == "友#10002"

        # Switching to Hexdata (no direct URL) stops slow-scan cleanly
        panel.set_provider("hexdata", load_now=False)
        assert panel.is_slow_scan_active is False
        assert panel.slow_scan_btn.isHidden() is True
        app.processEvents()
    finally:
        panel.shutdown_webview()
        panel.close()
        reset_rating_history_store_cache()


def test_rating_history_store_same_day_persistence_and_next_day_expiry(tmp_path) -> None:
    cache_path = tmp_path / "rating_score_cache.json"
    store = RatingHistoryStore(cache_path)
    store.set_today_score("aramhex", "提莫#12345", "2450", band="高分", today="2026-12-21")
    assert cache_path.is_file()

    # Reload from disk (simulating app restart) -> hits on same day, misses on next day
    reloaded = RatingHistoryStore(cache_path)
    assert reloaded.get_today_badge("aramhex", "提莫#12345", today="2026-12-21") == "2450"
    assert reloaded.get_today_badge("aramhex", "提莫#12345", today="2026-12-22") == ""
    # Last known score remains available for historical encounter tooltip even on next day
    last_known = reloaded.get_last_known_score("aramhex", "提莫#12345")
    assert last_known is not None and last_known["badge"] == "2450"


def test_rating_encounter_tracking_and_ui_familiar_player_badges(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("HEX_HELPER_DATA_DIR", str(tmp_path))
    reset_rating_history_store_cache()
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    ov = InGameRatingOverlay(initial_provider="aramhex")
    try:
        ov.set_current_riot_id("我#10001")

        # Match 1: first time meeting everyone -> no "遇到过" banner or badge yet
        ov.sync_lobby_teams(
            allies=[("提莫·我", "我#10001"), ("亚索·张三", "张三#20001")],
            enemies=[("拉克丝·李四", "李四#30001")],
            match_key="gid:9001",
        )
        # Re-syncing the exact same match_key (e.g. loading -> live) must NOT double-count
        ov.sync_lobby_teams(
            allies=[("提莫·我", "我#10001"), ("亚索·张三", "张三#20001")],
            enemies=[("拉克丝·李四", "李四#30001")],
            match_key="gid:9001",
        )
        assert ov.panel.encounter_banner_lbl.isHidden() is True
        assert "遇" not in ov.panel._chip_meta["张三#20001"][0].text()
        assert "遇" not in ov.panel._chip_meta["李四#30001"][0].text()

        # Cache self + 李四 scores during Match 1
        ov.panel._set_cached_badge("aramhex", "我#10001", "2380", band="高分")
        ov.panel._set_cached_badge("aramhex", "李四#30001", "2610", band="顶尖")

        # Champ select preview before Match 2 (match_key="") immediately flags prior encounter
        ov.panel.set_lobby_teams(
            allies=[("提莫·我", "我#10001"), ("金克丝·李四", "李四#30001")],
            enemies=[],
            match_key="",
        )
        assert ov.panel.encounter_banner_lbl.isHidden() is False
        assert "李四" in ov.panel.encounter_banner_lbl.text()
        assert "遇过1次" in ov.panel.encounter_banner_lbl.text()
        assert "对手拉克丝" in ov.panel.encounter_banner_lbl.text()
        assert "2610分" in ov.panel.encounter_banner_lbl.text()
        assert "2610·遇1" in ov.panel._chip_meta["李四#30001"][0].text()
        # Self is never flagged as "遇到过"
        assert "遇" not in ov.panel._chip_meta["我#10001"][0].text()

        # Match 2 starts (gid:9002) with 李四 now as ally and a new enemy 王五
        ov.reset_for_new_match()
        ov.sync_lobby_teams(
            allies=[("提莫·我", "我#10001"), ("金克丝·李四", "李四#30001")],
            enemies=[("盖伦·王五", "王五#40001")],
            match_key="gid:9002",
        )
        assert "2610·遇1" in ov.panel._chip_meta["李四#30001"][0].text()
        assert "遇" not in ov.panel._chip_meta["王五#40001"][0].text()
        assert "对手拉克丝" in ov.panel._chip_meta["李四#30001"][0].toolTip()

        # Auto-popup in Match 2 skips already-cached 我#10001 and 李四#30001 -> loads uncached 王五#40001
        ov.show_for_game(auto_popup=True)
        assert ov.panel.active_riot_id == "王五#40001"
        assert ov.panel.last_loaded_url == f"https://aramhex.com/rank/#{quote('王五#40001', safe='')}"

        # Match 3 (gid:9003): 李四 now shows 遇2 with ally/enemy split in tooltip
        ov.sync_lobby_teams(
            allies=[("提莫·我", "我#10001")],
            enemies=[("劫·李四", "李四#30001")],
            match_key="gid:9003",
        )
        assert "2610·遇2" in ov.panel._chip_meta["李四#30001"][0].text()
        tip = ov.panel._chip_meta["李四#30001"][0].toolTip()
        assert "之前遇过 2 次" in tip
        assert "队友1" in tip and "对手1" in tip
        assert "队友金克丝" in tip
        app.processEvents()
    finally:
        ov.close()
        reset_rating_history_store_cache()


def test_lcu_client_extracts_friend_and_lobby_member_riot_ids() -> None:
    from hex_helper.game.lcu_client import LcuClient

    lcu = LcuClient()
    fake_responses = {
        "/lol-chat/v1/friends": [
            {"gameName": "好兄弟A", "gameTag": "11111"},
            {"gameName": "好兄弟B", "gameTag": "#22222"},
            {"name": "老朋友C＃33333"},
            {"name": "NoTagLegacyOnly"},
        ],
        "/lol-lobby/v2/lobby": {
            "members": [
                {"gameName": "车队队友D", "tagLine": "44444"},
                {"summonerId": 987654, "summonerName": "PlainName"},
            ],
            "localMember": {"gameName": "我自己", "tagLine": "99999"},
        },
        "/lol-summoner/v1/summoners/987654": {
            "riotIdGameName": "房号路人E",
            "riotIdTagLine": "55555",
        },
    }
    lcu._get_json = lambda path: fake_responses.get(path)  # type: ignore[method-assign]

    friends = lcu.get_friend_riot_ids()
    assert friends == {"好兄弟A#11111", "好兄弟B#22222", "老朋友C#33333"}

    lobby_members = lcu.get_lobby_member_riot_ids()
    assert lobby_members == {"车队队友D#44444", "房号路人E#55555", "我自己#99999"}


def test_rating_encounters_exclude_friends_and_premades_while_keeping_score_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("HEX_HELPER_DATA_DIR", str(tmp_path))
    reset_rating_history_store_cache()
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    ov = InGameRatingOverlay(initial_provider="aramhex")
    try:
        ov.set_current_riot_id("我#10001")
        # Friend & premade teammate excluded from "遇到过", stranger NOT excluded
        ov.set_excluded_encounter_ids(["好兄弟#20001", "车队队友#20002"])

        # Match 1
        ov.sync_lobby_teams(
            allies=[("提莫·我", "我#10001"), ("亚索·好兄弟", "好兄弟#20001"), ("盖伦·车队队友", "车队队友#20002")],
            enemies=[("拉克丝·路人甲", "路人甲#30001")],
            match_key="gid:7701",
        )
        # Friend's hidden MMR score still caches and renders normally
        ov.panel._set_cached_badge("aramhex", "好兄弟#20001", "2520", band="高分")
        ov.panel._set_cached_badge("aramhex", "路人甲#30001", "2410", band="高分")

        # Match 2 with the exact same friend, premade, and stranger
        ov.sync_lobby_teams(
            allies=[("提莫·我", "我#10001"), ("金克丝·好兄弟", "好兄弟#20001"), ("锤石·车队队友", "车队队友#20002")],
            enemies=[("劫·路人甲", "路人甲#30001")],
            match_key="gid:7702",
        )
        # Friend shows score badge ONLY (never "遇1"), premade shows no "遇", stranger shows "2410·遇1"
        friend_txt = ov.panel._chip_meta["好兄弟#20001"][0].text()
        premade_txt = ov.panel._chip_meta["车队队友#20002"][0].text()
        stranger_txt = ov.panel._chip_meta["路人甲#30001"][0].text()
        assert "2520" in friend_txt and "遇" not in friend_txt
        assert "遇" not in premade_txt
        assert "2410·遇1" in stranger_txt

        # Banner lists ONLY the stranger, never the friend or premade
        banner = ov.panel.encounter_banner_lbl.text()
        assert ov.panel.encounter_banner_lbl.isHidden() is False
        assert "路人甲" in banner
        assert "好兄弟" not in banner
        assert "车队队友" not in banner

        # If 路人甲 is later added as a friend (or friend list loads late), banner & badge disappear immediately
        ov.set_excluded_encounter_ids(["好兄弟#20001", "车队队友#20002", "路人甲#30001"])
        assert ov.panel.encounter_banner_lbl.isHidden() is True
        assert "遇" not in ov.panel._chip_meta["路人甲#30001"][0].text()
        assert "2410" in ov.panel._chip_meta["路人甲#30001"][0].text()
        app.processEvents()
    finally:
        ov.close()
        reset_rating_history_store_cache()
