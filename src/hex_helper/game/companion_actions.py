"""Optional personal-edition actions. Only run on the telemetry worker."""
from __future__ import annotations

import json
import re
import logging
import time
from pathlib import Path

from hex_helper.game.lol_locator import validate_lol_install_dir
from hex_helper.game.lcu_client import MAYHEM_QUEUE_IDS
from hex_helper.data.aramhex_sync import atomic_write_bytes

log = logging.getLogger(__name__)
READY = "/lol-matchmaking/v1/ready-check"
FILENAME = "HexHelper-Mayhem.json"


def build_item_set(store, hid: str, alias: str, band: str) -> dict | None:
    """Reuse local core builds and follow-up recommendations for this champion."""
    builds = store.get_core_builds(hid, band_mode=band)
    recs = store.get_hero_item_recs(hid, band_mode=band)
    if not builds and not recs:
        return None
    seen = set()
    blocks = []

    def add(title, ids, limit):
        items = []
        for key in ids:
            key = str(key)
            if not re.fullmatch(r"[1-9][0-9]{2,6}", key) or key in seen:
                continue
            if not store.get_item_info(key).aram_available:
                continue
            seen.add(key)
            items.append({"id": key, "count": 1})
            if len(items) == limit:
                break
        if items:
            blocks.append({"type": title, "items": items})

    if builds:
        best = max(builds, key=lambda b: (b.wins + 50) / (b.games + 100))
        if best.items:
            components = store.get_item_info(best.items[0]).components
            add("首件散件", (i for i in components if 0 < store.get_item_info(i).gold <= 1400), 4)
        add("核心出装", best.items, 3)
    ranked = sorted(recs.values(), key=lambda r: (r.wins + 50) / (r.games + 100), reverse=True)
    boots, later = [], []
    for rec in ranked:
        meta = store.get_item_info(rec.item_id)
        if "Boots" in meta.tags or meta.category == "boots":
            boots.append(rec.item_id)
        elif meta.gold >= 1800:
            later.append(rec.item_id)
    if hid != "69":  # Cassiopeia cannot buy boots.
        if boots:
            add("鞋子", boots, 3)
        else:
            # Current recommendation tables often omit boots. Don't imply a measured win rate.
            tags = {tag for item in seen for tag in store.get_item_info(item).tags}
            options = ["3047", "3111"]
            if "AttackSpeed" in tags:
                options.insert(0, "3006")
            elif "SpellDamage" in tags:
                options.insert(0, "3020")
            add("鞋子备选（按属性）", options, 3)
    add("后续备选", later, 6)
    if not blocks:
        return None
    return {"title": "HexHelper · 海克斯大乱斗", "type": "custom", "map": "any",
            "mode": "any", "champion": alias, "priority": False, "blocks": blocks}


def write_item_set(root: Path, alias: str, data: dict) -> Path:
    info = validate_lol_install_dir(root)
    if info is None or not re.fullmatch(r"[A-Za-z0-9]{1,40}", alias):
        raise ValueError("未能确认 LOL 安装目录或英雄代号")
    base = info.install_dir.resolve()
    target = base / "Config" / "Champions" / alias / "Recommended" / FILENAME
    if target.resolve() != target:
        raise ValueError("装备方案路径重定向，已跳过")
    if target.exists():
        existing = json.loads(target.read_text(encoding="utf-8"))
        if existing.get("title") != data["title"] or existing.get("champion") != alias:
            raise ValueError("同名装备方案已存在，已保留")
        if existing == data:
            return target
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
    return target


class CompanionActions:
    def __init__(self):
        self.ready_since = None
        self.attempted = False
        self.last_set = None

    def tick(self, phase, cs, cfg, lcu, store, notify, now=None):
        now = time.monotonic() if now is None else now
        if phase != "ReadyCheck" or not cfg.auto_accept_enabled:
            self.ready_since = None
            if phase not in ("ReadyCheck", "Disconnected"):
                self.attempted = False
        elif not self.attempted:
            if self.ready_since is None:
                self.ready_since = now
            if now - self.ready_since >= cfg.auto_accept_delay_s:
                state = lcu._get_json(READY)
                if (isinstance(state, dict) and state.get("state") == "InProgress"
                        and state.get("playerResponse") == "None" and cfg.auto_accept_enabled
                        and lcu._client is not None):
                    self.attempted = True
                    try:
                        lcu._client.post(READY + "/accept").raise_for_status()
                        notify("已接受本次匹配")
                    except Exception:
                        notify("自动接受失败，请手动确认匹配")
        if phase != "ChampSelect" or not cfg.shop_sets_enabled:
            self.last_set = None
            return
        if not cs or not cs.is_mayhem or not cs.my_hero_id or not store.is_loaded:
            return
        if cs.queue_id not in MAYHEM_QUEUE_IDS and cs.game_mode.upper() not in {"KIWI", "MAYHEM"}:
            return
        hid = str(cs.my_hero_id)
        key = (hid, cfg.data_band_mode, cfg.lol_install_dir)
        if key == self.last_set:
            return
        alias = store.static.get_champion_alias(hid)
        if not alias:
            return
        data = build_item_set(store, hid, alias, cfg.data_band_mode)
        if not data:
            return
        self.last_set = key
        try:
            if not cfg.shop_sets_enabled:
                return
            if not cfg.lol_install_dir:
                raise ValueError("请先设置 LOL 安装目录")
            write_item_set(Path(cfg.lol_install_dir), alias, data)
            notify(f"已生成 {alias} 商店方案 · 在装备组中选择 HexHelper")
        except (OSError, ValueError, AttributeError) as exc:
            log.warning("Item set skipped: %s", exc)
            notify("生成商店方案失败，请检查安装目录和写入权限")
