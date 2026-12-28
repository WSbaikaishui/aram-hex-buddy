"""All writes and queue responses use fixtures. Never touch a running game."""
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import pytest

from hex_helper.config import AppConfig, save_config, load_config
from hex_helper.game.companion_actions import (
    CompanionActions, READY, build_item_set, build_item_sets, write_item_set, write_item_sets,
)
from hex_helper.game.models import ChampSelectState
from hex_helper.data import aram_balance as balance
from hex_helper.data.static_assets import StaticAssetsManager
from hex_helper.data.provider import AugmentInfo, CoreBuild, ItemRecStat, ItemStaticInfo
from hex_helper.vision.capture import WindowRect
from hex_helper.vision.detector import AugmentPickerDetector
from hex_helper.vision.hybrid_ocr import HybridOCR, locate_titles
from hex_helper.vision.ocr_winrt import OcrLine
from hex_helper.vision.matcher import AugmentMatcher


def test_default_read_only_and_config(tmp_path):
    cfg = AppConfig.from_dict({"auto_accept_enabled": "false", "shop_sets_enabled": 1})
    assert not cfg.auto_accept_enabled and not cfg.shop_sets_enabled
    lcu = Mock()
    CompanionActions().tick("ReadyCheck", None, cfg, lcu, Mock(), Mock())
    assert not lcu.mock_calls
    cfg.auto_accept_enabled = cfg.shop_sets_enabled = True
    cfg.auto_accept_delay_s = 15
    path = tmp_path / "config.json"
    save_config(cfg, path)
    actual = load_config(path)
    assert actual.auto_accept_enabled and actual.shop_sets_enabled and actual.auto_accept_delay_s == 8


def test_delay_cancel_recheck_and_duplicate_guard():
    lcu, notify = Mock(), Mock()
    actions = CompanionActions()
    cfg = AppConfig(auto_accept_enabled=True, auto_accept_delay_s=2)

    def tick(now, phase="ReadyCheck"):
        actions.tick(phase, None, cfg, lcu, None, notify, now=now)

    tick(0)
    tick(1)
    tick(2, "Matchmaking")
    tick(3)
    tick(4)
    lcu._get_json.assert_not_called()
    lcu._get_json.return_value = {"state": "InProgress", "playerResponse": "Declined"}
    tick(5)
    lcu._client.post.assert_not_called()
    tick(6, "Lobby")
    tick(7)
    lcu._get_json.return_value = {"state": "InProgress", "playerResponse": "None"}
    tick(9)
    tick(10)
    lcu._client.post.assert_called_once_with(READY + "/accept")
    tick(11, "Matchmaking")
    tick(12)
    lcu._client.post.side_effect = OSError("offline")
    tick(14)
    tick(15)
    assert lcu._client.post.call_count == 2 and "失败" in notify.call_args.args[0]


def test_shop_sets_only_for_mayhem_keep_foreign_files(tmp_path):
    (tmp_path / "LeagueClient.exe").touch()
    cfg = AppConfig(shop_sets_enabled=True, lol_install_dir=str(tmp_path))
    actions = CompanionActions()
    store = Mock(is_loaded=True)
    store.static.get_champion_alias.return_value = "Yasuo"
    store.get_core_builds.return_value = [CoreBuild(("3031", "3046", "9999"), True, 200, 110, .55, .12)]
    store.get_hero_item_recs.return_value = {"3031": ItemRecStat("3031", 42, 23, .54)}
    store.get_item_info.side_effect = lambda k: ItemStaticInfo(k, k, gold=2500, aram_available=k != "9999")
    notify = Mock()
    for queue in (420, 2400, 2400):
        cs = ChampSelectState(queue_id=queue, is_mayhem=True, my_hero_id="157")
        actions.tick("ChampSelect", cs, cfg, None, store, notify)
        if queue == 420:
            assert not (tmp_path / "Config").exists()
    notify.assert_called_once()
    target = next(tmp_path.rglob("HexHelper-Mayhem.json"))
    data = json.loads(target.read_text(encoding="utf8"))
    ids = [i["id"] for b in data["blocks"] for i in b["items"]]
    assert ids.count("3031") == 1 and "9999" not in ids
    assert target.parent.name == "Recommended"
    target.write_text("{}", encoding="utf8")
    with pytest.raises(ValueError):
        write_item_set(tmp_path, "Yasuo", data)
    with pytest.raises(ValueError):
        write_item_set(tmp_path, "../Yasuo", data)
    assert target.read_text() == "{}"
    assert not build_item_set(Mock(**{"get_core_builds.return_value": [],
                                     "get_hero_item_recs.return_value": {}}), "69", "Cassiopeia", "all")


def test_shop_sets_generate_named_alternatives_with_sample_rates(tmp_path):
    (tmp_path / "LeagueClient.exe").touch()
    store = Mock(is_loaded=True)
    store.get_core_builds.return_value = [
        CoreBuild(("3031", "3046", "3085"), True, 1000, 580, .58, .30),
        CoreBuild(("3031", "6672", "3036"), True, 800, 440, .55, .20),
        CoreBuild(("3031", "3072", "3036"), True, 500, 255, .51, .10),
    ]
    store.get_hero_item_recs.return_value = {
        "3006": ItemRecStat("3006", 400, 220, .55),
        "3031": ItemRecStat("3031", 600, 330, .55),
        "6672": ItemRecStat("6672", 350, 190, .54),
    }
    store.get_item_info.side_effect = lambda k: ItemStaticInfo(
        str(k), str(k), gold=1000 if str(k) in {"1038", "1042"} else 2500, aram_available=True,
        components=("1038", "1042") if str(k) == "3031" else (),
    )
    sets = build_item_sets(store, "157", "Yasuo", "high")
    assert len(sets) == 3
    assert sets[0]["title"].startswith("HexHelper · 推荐出装 · 57.3% / 1000场")
    assert [item["id"] for item in sets[1]["blocks"][0]["items"]] == ["1038", "1042"]
    written = write_item_sets(tmp_path, "Yasuo", sets)
    assert [path.name for path in written] == [
        "HexHelper-Mayhem.json", "HexHelper-Mayhem-Safe.json", "HexHelper-Mayhem-Alternative.json"
    ]
    assert all(path.exists() for path in written)


def test_balance_snapshot_validation_and_offline(tmp_path, monkeypatch):
    before = balance._snapshot
    monkeypatch.setattr(balance, "_snapshot", before)
    updated = json.loads(balance.BUNDLED.read_bytes())
    updated["revision"] += 1
    updated["heroes"]["1"] = {"ability_haste": -12, "healing": 1.15}
    try:
        assert balance.load_balance(tmp_path, fetch=lambda _: json.dumps(updated).encode())
        assert "治疗 +15%" in balance.balance_detail("1")
        assert not balance.load_balance(tmp_path, fetch=lambda _: balance.BUNDLED.read_bytes())
        updated["revision"] += 1
        updated["heroes"]["1"]["healing"] = -12
        assert not balance.load_balance(tmp_path, fetch=lambda _: json.dumps(updated).encode())
        assert not balance.load_balance(tmp_path, fetch=Mock(side_effect=OSError()))
        assert balance.get_aram_balance("1").ability_haste == -12
        assert balance.parse_balance((tmp_path / "static/aram_balance.json").read_bytes())
    finally:
        balance.get_aram_balance.cache_clear()


def test_icon_refresh_retains_cache_on_corruption(tmp_path):
    output = BytesIO()
    Image.new("RGB", (32, 32), "gold").save(output, "PNG")
    fake = Mock(return_value=output.getvalue())
    mgr = StaticAssetsManager(tmp_path, fetcher=fake)
    mgr.hero_aliases["1"] = "Annie"
    path = mgr.icons_dir / "champion/1.png"
    path.parent.mkdir()
    path.write_bytes(b"old")
    assert mgr.refresh_cached_icons() == (1, 0)
    assert mgr.refresh_cached_icons() == (0, 0)
    mgr._ddragon_version = "999.0"
    fake.return_value = b"oops"
    assert mgr.refresh_cached_icons() == (0, 1)
    assert path.read_bytes() == output.getvalue()


def test_paddle_positioning_rejects_duplicates_and_separate_rows():
    matcher = AugmentMatcher([AugmentInfo("1", "珠光护手", "gold"), AugmentInfo("2", "钢化你心", "gold")])
    first = OcrLine("珠光护手", 20, 20, 100, 24)
    second = OcrLine("钢化你心", 400, 20, 100, 24)
    assert not locate_titles([first, first], matcher, 900, 200)
    assert not locate_titles([first, OcrLine("钢化你心", 400, 90, 100, 24)], matcher, 900, 200)
    assert locate_titles([first, second], matcher, 900, 200) == [first, second]


def test_real_onnx_misaligned_titles_without_windows_ocr():
    font_path = Path("C:/Windows/Fonts/msyhbd.ttc")
    if not font_path.exists():
        pytest.skip("Chinese font unavailable on this runner")
    names = ["珠光护手", "钢化你心", "利刃华尔兹"]
    matcher = AugmentMatcher([AugmentInfo(str(n+1), name, "gold") for n, name in enumerate(names)])
    cfg = AppConfig()
    ocr = HybridOCR(Mock(side_effect=RuntimeError("no Windows OCR")), "zh-Hans-CN")
    detector = AugmentPickerDetector(ocr_engine=ocr, matcher=matcher, card_band_roi=cfg.card_band_roi,
                                     title_band_roi=cfg.title_band_roi)
    img = Image.new("RGB", (1600, 900), "#454655")
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(str(font_path), 25)
    for x, name in zip([360, 800, 1240], names):
        draw.rectangle((x-165, 220, x+165, 650), fill="#0D1822", outline="#e0aa45", width=4)
        draw.text((x, 440), name, font=font, anchor="mm", fill="#eeeacb")
    frame = np.array(img)[:, :, ::-1].copy()
    result = detector.process_frame(frame, game_rect=WindowRect(0, 0, 1600, 900), force=True)
    assert result.diagnostics["ai_title_band"]
    assert [c.augment.name for c in result.cards] == names
    assert all(425 < (c.screen_box[1] + c.screen_box[3]) / 2 < 455 for c in result.cards)
    ocr.close()


def test_parse_champ_select_bench_lock_fields():
    from hex_helper.game.lcu_client import parse_champ_select_session

    payload = {
        "localPlayerCellId": 1,
        "myTeam": [{"cellId": 1, "team": 1, "championId": 222}],
        "benchEnabled": False,
        "benchChampions": [
            {"championId": 101, "isPriority": True},
            {"championId": 99, "isPriority": False},
        ],
        "timer": {"phase": "PLANNING", "totalTimeInPhase": 10000, "adjustedTimeLeftInPhase": 7500},
    }
    cs = parse_champ_select_session(payload, queue_id=2400, game_mode="KIWI", is_mayhem=True)
    assert cs.bench_enabled is False
    assert cs.bench_hero_ids == ("101", "99")
    assert cs.bench_priority_hero_ids == ("101",)
    assert cs.timer_phase == "PLANNING"
    assert cs.timer_total_ms == 10000
    assert cs.timer_remaining_ms == 7500


def test_bench_snipe_waits_for_global_and_priority_protection_then_swaps_once(tmp_path):
    cfg = AppConfig.from_dict({"bench_snipe_enabled": 1})
    assert cfg.bench_snipe_enabled is False
    cfg.bench_snipe_enabled = True
    save_config(cfg, tmp_path / "cfg.json")
    assert load_config(tmp_path / "cfg.json").bench_snipe_enabled is True

    changes, notices = [], []
    actions = CompanionActions(on_bench_target_changed=changes.append, jitter_fn=lambda: 0.1)
    lcu = Mock()
    lcu._client = Mock()
    lcu._client.post.return_value = SimpleNamespace(status_code=204)

    # 1) Global lock active (bench_enabled=False, PLANNING): reserve target -> ZERO POSTs sent
    cs_locked = ChampSelectState(
        queue_id=2400,
        game_mode="KIWI",
        is_mayhem=True,
        my_hero_id="222",
        bench_hero_ids=("101", "99"),
        bench_enabled=False,
        bench_priority_hero_ids=("101",),
        timer_phase="PLANNING",
        game_id=888,
    )
    assert actions.set_bench_target("101", "泽拉斯", now=10.0) == "101"
    actions.tick("ChampSelect", cs_locked, cfg, lcu, None, notices.append, now=10.5)
    actions.tick("ChampSelect", cs_locked, cfg, lcu, None, notices.append, now=15.0)
    assert lcu._client.post.call_count == 0

    # 2) Global unlocked, but hero 101 still priority-locked -> still ZERO POSTs
    cs_prio = ChampSelectState(
        queue_id=2400,
        game_mode="KIWI",
        is_mayhem=True,
        my_hero_id="222",
        bench_hero_ids=("101", "99"),
        bench_enabled=True,
        bench_priority_hero_ids=("101",),
        timer_phase="FINALIZATION",
        game_id=888,
    )
    actions.tick("ChampSelect", cs_prio, cfg, lcu, None, notices.append, now=16.0)
    assert lcu._client.post.call_count == 0

    # 3) Protection ends -> wait jitter (0.1s), then send strictly ONE swap POST and clear reservation
    cs_open = ChampSelectState(
        queue_id=2400,
        game_mode="KIWI",
        is_mayhem=True,
        my_hero_id="222",
        bench_hero_ids=("101", "99"),
        bench_enabled=True,
        bench_priority_hero_ids=(),
        timer_phase="FINALIZATION",
        game_id=888,
    )
    actions.tick("ChampSelect", cs_open, cfg, lcu, None, notices.append, now=17.0)
    assert lcu._client.post.call_count == 0  # waiting 0.1s human jitter
    actions.tick("ChampSelect", cs_open, cfg, lcu, None, notices.append, now=17.12)
    lcu._client.post.assert_called_once_with("/lol-champ-select/v1/session/bench/swap/101")
    assert actions.get_bench_target() == ""
    assert any("泽拉斯" in msg for msg in notices)
    assert changes[-1] == ""


def test_bench_snipe_mid_select_drop_respects_3s_cooldown_and_resets_on_leave():
    cfg = AppConfig(bench_snipe_enabled=True)
    notices = []
    actions = CompanionActions(jitter_fn=lambda: 0.05)
    lcu = Mock()
    lcu._client = Mock()
    lcu._client.post.return_value = SimpleNamespace(status_code=200)

    cs_start = ChampSelectState(
        queue_id=2400,
        game_mode="KIWI",
        is_mayhem=True,
        my_hero_id="222",
        bench_hero_ids=("99",),
        bench_enabled=True,
        timer_phase="FINALIZATION",
        game_id=901,
    )
    actions.tick("ChampSelect", cs_start, cfg, lcu, None, notices.append, now=100.0)

    # Teammate drops hero 101 at t=105.0 -> must wait 3.05s drop protection before swapping
    cs_drop = ChampSelectState(
        queue_id=2400,
        game_mode="KIWI",
        is_mayhem=True,
        my_hero_id="222",
        bench_hero_ids=("99", "101"),
        bench_enabled=True,
        timer_phase="FINALIZATION",
        game_id=901,
    )
    actions.tick("ChampSelect", cs_drop, cfg, lcu, None, notices.append, now=105.0)
    actions.set_bench_target("101", "泽拉斯", now=105.2)
    actions.tick("ChampSelect", cs_drop, cfg, lcu, None, notices.append, now=107.9)
    assert lcu._client.post.call_count == 0

    actions.tick("ChampSelect", cs_drop, cfg, lcu, None, notices.append, now=108.1)
    assert lcu._client.post.call_count == 0  # waiting 0.05s jitter
    actions.tick("ChampSelect", cs_drop, cfg, lcu, None, notices.append, now=108.16)
    lcu._client.post.assert_called_once_with("/lol-champ-select/v1/session/bench/swap/101")

    # Reservation clears cleanly on leaving ChampSelect
    actions.set_bench_target("99", "拉克丝", now=110.0)
    assert actions.has_bench_target()
    actions.tick("Lobby", None, cfg, lcu, None, notices.append, now=111.0)
    assert not actions.has_bench_target()


def test_champ_select_overlay_shows_reserve_button_only_when_enabled():
    from PySide6.QtWidgets import QApplication, QPushButton
    from hex_helper.data.provider import HeroStat
    from hex_helper.ui.champ_select_ui import ChampSelectOverlay

    app = QApplication.instance() or QApplication([])
    heroes = {
        "222": HeroStat("222", "金克丝", "暴走萝莉", 5000, 2600, 0.52, 0.08, 10),
        "101": HeroStat("101", "泽拉斯", "远古巫灵", 5000, 2750, 0.55, 0.07, 3),
    }
    fake_store = SimpleNamespace(
        descriptor=None,
        client_locale="zh_cn",
        get_hero=lambda hid, **_kw: heroes.get(str(hid)),
        get_hero_spells=lambda _hid: [],
        get_core_builds=lambda _hid, **_kw: [],
        display_hero_name=lambda _hid, name: name,
        static=SimpleNamespace(icons_dir=Path("nonexistent"), ensure_icon=lambda *_a, **_kw: None),
    )
    cs_locked = ChampSelectState(
        queue_id=2400,
        game_mode="KIWI",
        is_mayhem=True,
        my_hero_id="222",
        team_hero_ids=("222",),
        bench_hero_ids=("101",),
        bench_enabled=False,
        timer_phase="PLANNING",
    )
    clicked: list[tuple[str, str]] = []
    ov = ChampSelectOverlay(on_toggle_bench_snipe=lambda hid, nm: clicked.append((hid, nm)))
    try:
        # Disabled by default -> no reserve button
        ov.update_state(cs_locked, fake_store)  # type: ignore[arg-type]
        app.processEvents()
        assert not any(b.text() in ("预约抢", "已预约×", "立即换") for b in ov.findChildren(QPushButton))

        # Enabled -> shows 预约抢 while locked, toggles to 已预约× when reserved
        ov.set_bench_snipe_state(True, "")
        ov.update_state(cs_locked, fake_store)  # type: ignore[arg-type]
        app.processEvents()
        btns = [b for b in ov.findChildren(QPushButton) if b.text() == "预约抢"]
        assert len(btns) == 1
        btns[0].click()
        assert clicked == [("101", "泽拉斯")]

        ov.set_bench_snipe_state(True, "101")
        ov.update_state(cs_locked, fake_store)  # type: ignore[arg-type]
        app.processEvents()
        assert any(b.text() == "已预约×" for b in ov.findChildren(QPushButton))
    finally:
        ov.close()
        app.processEvents()
