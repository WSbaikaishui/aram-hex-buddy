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

    # 4. Upgrade: Infinity Edge (1336) exempts crit >= 90% from avoid because excess crit converts to damage
    advice_uie = advise_stat_anvil(
        None,
        "51",
        selected_augments=["1336", "1404"],
        my_items=("3031", "3094", "3036", "3032"),
        threat=_make_threat(),
        active_profile="AD",
        my_stats={"critChance": 100.0, "attackRange": 650.0},
    )
    assert "暴击几率" not in advice_uie.avoid
    crit_entry = next(r for r in advice_uie.ranked if r.stat == "暴击几率")
    assert crit_entry.tier != "avoid"
    assert any("升级无尽" in rsn for rsn in crit_entry.reasons)

    # 5. Yasuo (157) / Yone (777) & Senna (235) also exempt crit >= 90% from hard avoid
    advice_yasuo = advise_stat_anvil(
        None,
        "157",
        selected_augments=["1404"],
        my_items=("3031", "3046"),
        threat=_make_threat(),
        active_profile="AD",
        my_stats={"critChance": 100.0, "attackRange": 175.0},
    )
    assert "暴击几率" not in advice_yasuo.avoid
    yasuo_crit = next(r for r in advice_yasuo.ranked if r.stat == "暴击几率")
    assert any("溢转额外攻击力" in rsn for rsn in yasuo_crit.reasons)

    advice_senna = advise_stat_anvil(
        None,
        "235",
        selected_augments=["1404"],
        my_items=("3031", "3094"),
        threat=_make_threat(),
        active_profile="AD",
        my_stats={"critChance": 100.0, "attackRange": 650.0},
    )
    assert "暴击几率" not in advice_senna.avoid


def test_openai_url_normalization_and_json_extraction() -> None:
    from hex_helper.coach.external_providers import (
        extract_json_object,
        is_local_openai_base_url,
        normalize_openai_chat_url,
    )

    assert normalize_openai_chat_url("") == "https://api.openai.com/v1/chat/completions"
    assert normalize_openai_chat_url("https://api.deepseek.com") == "https://api.deepseek.com/v1/chat/completions"
    assert normalize_openai_chat_url("https://api.deepseek.com/v1/") == "https://api.deepseek.com/v1/chat/completions"
    assert normalize_openai_chat_url("https://ark.cn-beijing.volces.com/api/v3") == (
        "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
    )
    assert normalize_openai_chat_url("https://generativelanguage.googleapis.com/v1beta/openai") == (
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert normalize_openai_chat_url("https://relay.example.com/v1/chat/completions") == (
        "https://relay.example.com/v1/chat/completions"
    )

    assert is_local_openai_base_url("http://127.0.0.1:11434/v1") is True
    assert is_local_openai_base_url("http://localhost:1234/v1") is True
    assert is_local_openai_base_url("https://api.deepseek.com/v1") is False

    raw = '<think>let me compare augments</think>\n```json\n{"pick_slot": 1, "action": "pick"}\n```'
    assert extract_json_object(raw) == {"pick_slot": 1, "action": "pick"}


def test_openai_compat_provider_retry_and_local_keyless() -> None:
    from hex_helper.coach.external_providers import call_openai_compat_json

    calls: list[tuple[str, dict, dict]] = []

    def _fake_post(url: str, headers: dict, payload: dict, timeout: float, proxy: str) -> tuple[int, str]:
        calls.append((url, dict(headers), dict(payload)))
        if "response_format" in payload:
            return 400, '{"error":{"message":"response_format json_object is not supported"}}'
        return 200, json.dumps(
            {
                "model": "deepseek-chat",
                "choices": [{"message": {"content": '<think>ok</think>{"ok": true, "model": "deepseek-chat"}'}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
            }
        )

    resp = call_openai_compat_json(
        api_key="",
        base_url="http://127.0.0.1:11434",
        model="deepseek-chat",
        system_instruction="test",
        prompt_text="ping",
        http_post=_fake_post,
    )
    assert len(calls) == 2
    assert calls[0][0] == "http://127.0.0.1:11434/v1/chat/completions"
    assert "Authorization" not in calls[0][1]
    assert "response_format" in calls[0][2]
    assert "response_format" not in calls[1][2]
    assert resp.parsed == {"ok": True, "model": "deepseek-chat"}
    assert resp.total_tokens == 32


def test_agy_cli_provider_flags_structured_output_and_auth_error(tmp_path: Path) -> None:
    import subprocess
    from hex_helper.coach.external_providers import call_agy_cli_json

    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n", encoding="utf-8")

    captured: list[list[str]] = []

    def _fake_runner(cmd: list[str], **kwargs):
        captured.append(list(cmd))
        schema_idx = cmd.index("--json-schema") + 1
        assert Path(cmd[schema_idx]).is_file()
        envelope = {
            "status": "SUCCESS",
            "response": '{"ok": true}',
            "structured_output": {"ok": True},
            "usage": {"input_tokens": 100, "output_tokens": 15, "thinking_tokens": 8, "total_tokens": 115},
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(envelope), stderr="")

    resp = call_agy_cli_json(
        agy_cli_path=str(fake_agy),
        model="gemini-3-flash",
        thinking_level="low",
        system_instruction="sys",
        prompt_text="ping",
        response_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        runner=_fake_runner,
    )
    assert resp.parsed == {"ok": True}
    assert resp.model == "gemini-3-flash"
    assert resp.total_tokens == 115
    assert resp.thought_tokens == 8
    assert "--output-format" in captured[0] and "json" in captured[0]
    assert "--disable-slash-commands" in captured[0]
    assert "--model" in captured[0] and "gemini-3-flash" in captured[0]

    def _auth_fail_runner(cmd: list[str], **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="authentication required")

    with pytest.raises(RuntimeError, match="未登录"):
        call_agy_cli_json(
            agy_cli_path=str(fake_agy),
            system_instruction="sys",
            prompt_text="ping",
            runner=_auth_fail_runner,
        )


def test_multi_provider_config_routing_and_coach_client_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hex_helper.bridge.protocol import CoachRequestPayload
    from hex_helper.coach.external_providers import ExternalCoachResponse

    monkeypatch.delenv("HEX_EDITION", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("AGY_CLI_PATH", raising=False)

    fake_agy = tmp_path / "agy.exe"
    fake_agy.write_text("stub", encoding="utf-8")

    cfg_openai = AppConfig.from_dict(
        {
            "coach_mode": "openai",
            "openai_base_url": "https://api.deepseek.com/v1/",
            "openai_api_key": "sk-test-1234",
            "openai_model": "deepseek-chat",
        }
    )
    assert cfg_openai.active_direct_coach_provider() == "openai"
    assert cfg_openai.selected_test_coach_provider() == "openai"
    assert cfg_openai.resolved_openai_base_url() == "https://api.deepseek.com/v1"

    cfg_agy = AppConfig.from_dict({"coach_mode": "agy_cli", "agy_cli_path": str(fake_agy), "agy_model": "gemini-3-flash"})
    assert cfg_agy.active_direct_coach_provider() == "agy_cli"
    assert cfg_agy.selected_test_coach_provider() == "agy_cli"

    # Commercial mode strips all personal provider credentials cleanly
    monkeypatch.setenv("HEX_EDITION", "commercial")
    cfg_comm = AppConfig.from_dict(
        {
            "coach_mode": "openai",
            "openai_api_key": "sk-secret",
            "openai_base_url": "https://api.deepseek.com/v1",
            "agy_cli_path": str(fake_agy),
        }
    )
    assert cfg_comm.coach_mode == "cloud"
    assert cfg_comm.openai_api_key == ""
    assert cfg_comm.agy_cli_path == ""
    assert cfg_comm.active_direct_coach_provider() == ""
    monkeypatch.delenv("HEX_EDITION", raising=False)

    # Dispatch through GeminiCoachClient.advise for both openai and agy_cli
    req = CoachRequestPayload(
        request_id="req-ext-1",
        timestamp="2026-12-13T00:00:00Z",
        trigger_reason="augment_picking",
        dataset_patch="16.24",
        my_hero={"hero_id": "51", "name": "凯特琳"},
        offered_augments=[{"augment_id": "1020", "name": "珠光护手", "hex_score": 82.0, "is_local_best": True}],
    )
    monkeypatch.setattr(
        "hex_helper.coach.external_providers.call_openai_compat_json",
        lambda **kw: ExternalCoachResponse(
            parsed=(
                {"ok": True, "model": "deepseek-chat"}
                if "Connectivity check" in str(kw.get("system_instruction", ""))
                else {
                    "pick_slot": 1,
                    "action": "pick",
                    "augment_pick_advice": "直拿珠光护手爆发拉满",
                    "tactical_summary": "卡射程打暴击消耗",
                }
            ),
            raw_text="{}",
            model="deepseek-chat",
            latency_ms=420,
            total_tokens=210,
        ),
    )
    monkeypatch.setattr(
        "hex_helper.coach.external_providers.call_agy_cli_json",
        lambda **kw: ExternalCoachResponse(
            parsed=(
                {"ok": True}
                if "Connectivity check" in str(kw.get("system_instruction", ""))
                else {
                    "pick_slot": 1,
                    "action": "pick",
                    "augment_pick_advice": "Antigravity 推荐珠光护手",
                    "tactical_summary": "站后排打技能暴击",
                }
            ),
            raw_text="{}",
            model="gemini-3-flash",
            latency_ms=3200,
            total_tokens=850,
            thought_tokens=120,
        ),
    )

    client = GeminiCoachClient()
    ok_oa, msg_oa, _ = client.test_connection(
        provider="openai",
        openai_api_key="sk-test",
        openai_base_url="https://api.deepseek.com/v1",
        openai_model="deepseek-chat",
    )
    assert ok_oa is True
    assert "OpenAI 兼容" in msg_oa

    ok_agy, msg_agy, _ = client.test_connection(
        provider="agy_cli",
        agy_cli_path=str(fake_agy),
        agy_model="gemini-3-flash",
    )
    assert ok_agy is True
    assert "Antigravity CLI" in msg_agy

    adv_oa, st_oa = client.advise(
        req,
        None,
        provider="openai",
        openai_api_key="sk-test",
        openai_base_url="https://api.deepseek.com/v1",
        openai_model="deepseek-chat",
    )
    assert adv_oa.pick_slot == 1
    assert "珠光护手" in adv_oa.augment_pick_advice
    assert st_oa.model == "deepseek-chat"
    assert st_oa.total_tokens == 210

    adv_agy, st_agy = client.advise(
        req,
        None,
        provider="agy_cli",
        agy_cli_path=str(fake_agy),
        agy_model="gemini-3-flash",
    )
    assert adv_agy.pick_slot == 1
    assert "珠光护手" in adv_agy.augment_pick_advice
    assert st_agy.model == "gemini-3-flash"
    assert st_agy.thought_tokens == 120
