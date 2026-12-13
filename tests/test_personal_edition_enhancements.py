"""Tests for personal/friends edition enhancements:
- Privacy-first defaults (no telemetry, no hardcoded proxy, direct Gemini enabled + custom base_url)
- CN jsDelivr mirror fallback chain in AramHexSyncer
- 14-stat Stat Anvil (属性铁砧) recommendation engine & EdgeDrawer strip
- Shop pinyin-initial search code labels
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hex_helper.coach.gemini_coach import GeminiCoachClient
from hex_helper.config import AppConfig
from hex_helper.data.aramhex_sync import ARAMHEX_MIRROR_BASES, ARAMHEX_RAW_BASE, AramHexSyncer
from hex_helper.edition import is_commercial_edition
from hex_helper.scoring.matchup_optimizer import MatchupThreatProfile
from hex_helper.scoring.stat_anvil import ANVIL_STATS, advise_stat_anvil
from hex_helper.ui.pinyin_match import format_shop_item_label, shop_item_search_code


def test_personal_edition_privacy_and_gemini_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEX_EDITION", raising=False)
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    assert is_commercial_edition() is False

    cfg = AppConfig()
    assert cfg.telemetry_enabled is False
    assert cfg.proxy_url == ""
    assert cfg.bridge_enabled is False
    assert cfg.gemini_base_url == ""
    assert cfg.resolved_gemini_base_url() == ""

    monkeypatch.setenv("GEMINI_BASE_URL", "https://relay.example.com/")
    assert cfg.resolved_gemini_base_url() == "https://relay.example.com"

    loaded = AppConfig.from_dict({"gemini_base_url": " https://my-gemini.example.com/v1/ "})
    assert loaded.gemini_base_url == "https://my-gemini.example.com/v1"
    assert loaded.resolved_gemini_base_url() == "https://my-gemini.example.com/v1"


def test_gemini_client_threads_custom_base_url() -> None:
    seen: list[tuple] = []

    class _FakeInteractions:
        def create(self, **kwargs):
            return SimpleNamespace(
                status="completed",
                output_text='{"ok": true, "model": "gemini-4-hydrogen"}',
                usage=SimpleNamespace(total_tokens=10, total_thought_tokens=2, total_input_tokens=5),
            )

    def _factory_4(api_key: str, proxy_url: str, timeout_s: float, base_url: str = ""):
        seen.append((api_key, proxy_url, timeout_s, base_url))
        return SimpleNamespace(interactions=_FakeInteractions())

    client = GeminiCoachClient(client_factory=_factory_4)
    ok, msg, _ms = client.test_connection(
        api_key="AIzaDummyKey",
        model="gemini-4-hydrogen",
        proxy_url="",
        base_url="https://relay.example.com/",
    )
    assert ok is True
    assert "连通成功" in msg
    assert seen == [("AIzaDummyKey", "", 45.0, "https://relay.example.com")]


def test_aramhex_syncer_cn_mirror_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    syncer = AramHexSyncer(tmp_path)
    assert syncer.proxy_url == ""
    assert syncer._mirror_bases == ARAMHEX_MIRROR_BASES
    assert ARAMHEX_RAW_BASE in syncer._mirror_bases

    payload = json.dumps({"datasets": []}).encode("utf-8")
    tried_urls: list[str] = []

    def _fake_cached(url: str, cache_file: Path, *, proxy_url: str = "", timeout: float = 15.0, client=None):
        tried_urls.append(url)
        if "cdn.jsdelivr.net" in url:
            raise OSError("simulated primary mirror failure")
        return payload, False

    monkeypatch.setattr("hex_helper.data.aramhex_sync.http_get_cached", _fake_cached)
    datasets = syncer.fetch_index()
    assert datasets == []
    assert len(tried_urls) == 2
    assert tried_urls[0].startswith("https://cdn.jsdelivr.net/")
    assert tried_urls[1].startswith("https://fastly.jsdelivr.net/")
    assert syncer._active_base_url == "https://fastly.jsdelivr.net/gh/czgreat/aramhex-data@main"


def test_shop_item_search_code_and_locale() -> None:
    assert shop_item_search_code("莫雷洛秘典") == "mllmd"
    assert shop_item_search_code("无尽之刃") == "wjzr"
    assert shop_item_search_code("中娅沙漏") == "zysl"
    assert format_shop_item_label("莫雷洛秘典", locale="zh_cn") == "莫雷洛秘典 · mllmd"
    assert format_shop_item_label("莫雷洛秘典", locale="zh_tw") == "莫雷洛秘典"
    assert format_shop_item_label("Infinity Edge", locale="zh_cn") == "Infinity Edge"


def _make_threat(**overrides) -> MatchupThreatProfile:
    defaults = dict(
        enemy_armor_score=1.0,
        enemy_hp_score=1.0,
        enemy_mr_score=1.0,
        enemy_ad_ratio=0.5,
        enemy_ap_ratio=0.5,
        enemy_heal_score=0.5,
        enemy_shield_score=0.5,
        enemy_cc_score=1.0,
        ally_has_grievous=False,
        ally_has_shield_break=False,
        top_threat_name="",
        top_threat_kda="",
        top_threat_type="MIXED",
        summary_tags=(),
        enemy_tank_count=1,
        enemy_mr_builder_count=0,
    )
    defaults.update(overrides)
    return MatchupThreatProfile(**defaults)


def test_stat_anvil_ranks_all_14_stats_and_respects_mechanics() -> None:
    # 1. AP mage with Jeweled Gauntlet (spell crit) vs heavy CC enemy -> crit + tenacity boosted
    class _FakeStore:
        def get_augment(self, aid: str):
            mapping = {
                "1020": SimpleNamespace(name="珠光护手"),
                "1404": SimpleNamespace(name="属性！"),
            }
            return mapping.get(aid)

        def get_item_info(self, iid: str):
            return SimpleNamespace(name="帽", gold=3600, category="complete_equipment")

    threat_cc = _make_threat(enemy_cc_score=3.5, enemy_mr_builder_count=2)
    advice = advise_stat_anvil(
        _FakeStore(),
        "99",
        selected_augments=["1020", "1404"],
        my_items=("3089",),
        threat=threat_cc,
        active_profile="AP",
        my_stats={"critChance": 0.25, "attackRange": 550.0},
    )
    assert len(advice.ranked) == len(ANVIL_STATS)
    assert advice.should_highlight is True
    assert "暴击几率" in advice.primary or "韧性" in advice.primary
    assert "护甲" in advice.avoid or "魔法抗性" in advice.avoid
    assert "⚒ 铁砧首选：" in advice.compact_banner()

    # 2. Crit overflow guard: AD crit carry already at >=90% crit avoids crit shard
    advice_overflow = advise_stat_anvil(
        None,
        "51",
        selected_augments=[],
        my_items=("3031", "3094", "3036", "3032"),
        threat=_make_threat(enemy_armor_score=3.5),
        active_profile="AD",
        my_level=17,
        my_gold=900,
        my_stats={"critChance": 95.0, "attackRange": 650.0},
    )
    assert advice_overflow.should_highlight is True
    assert "暴击几率" in advice_overflow.avoid
    assert "暴击几率" not in advice_overflow.primary

    # 3. Early game without anvil augment -> hidden (no UI clutter)
    advice_early = advise_stat_anvil(
        None,
        "51",
        selected_augments=[],
        my_items=("3031",),
        threat=_make_threat(),
        active_profile="AD",
        my_level=7,
        my_gold=500,
    )
    assert advice_early.should_highlight is False
