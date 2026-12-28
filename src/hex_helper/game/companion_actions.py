"""Optional personal-edition actions. Only run on the telemetry worker."""
from __future__ import annotations

import json
import random
import re
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

from hex_helper.game.lol_locator import validate_lol_install_dir
from hex_helper.game.lcu_client import MAYHEM_QUEUE_IDS
from hex_helper.data.aramhex_sync import atomic_write_bytes

log = logging.getLogger(__name__)
READY = "/lol-matchmaking/v1/ready-check"
BENCH_SWAP_PREFIX = "/lol-champ-select/v1/session/bench/swap/"
FILENAME = "HexHelper-Mayhem.json"
PRESET_FILENAMES = (
    FILENAME,
    "HexHelper-Mayhem-Safe.json",
    "HexHelper-Mayhem-Alternative.json",
)
BENCH_DROP_COOLDOWN_S = 3.05
BENCH_MAX_SWAP_ATTEMPTS = 14
BENCH_RETRY_BACKOFF_S = 0.90
BENCH_ARMED_TIMEOUT_S = 20.0


def _smoothed_rate(games: int, wins: int) -> float:
    return (max(0, int(wins)) + 50) / (max(0, int(games)) + 100)


def _ranked_builds(builds) -> list:
    """Return distinct core builds in a stable, sample-aware order."""
    ordered = sorted(
        builds or (),
        key=lambda b: (_smoothed_rate(b.games, b.wins), int(b.games), float(b.pick_rate)),
        reverse=True,
    )
    result = []
    seen = set()
    for build in ordered:
        items = tuple(str(item) for item in (build.items or ()) if item)
        if not items or items in seen:
            continue
        seen.add(items)
        result.append(build)
    return result


def _build_item_set_for_build(store, hid: str, alias: str, build, recs, *, title: str) -> dict | None:
    """Create one League recommended-item preset from one local core build."""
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

    if build and build.items:
        first = next((str(item) for item in build.items if str(item)), "")
        if first:
            components = store.get_item_info(first).components
            add("首件散件", (i for i in components if 0 < store.get_item_info(i).gold <= 1400), 4)
        add("核心出装", build.items, 6)
    ranked = sorted((recs or {}).values(), key=lambda r: _smoothed_rate(r.games, r.wins), reverse=True)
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
    return {"title": title, "type": "custom", "map": "any",
            "mode": "any", "champion": alias, "priority": False, "blocks": blocks}


def build_item_sets(store, hid: str, alias: str, band: str) -> list[dict]:
    """Build up to three named presets, matching the in-game multi-plan flow."""
    builds = _ranked_builds(store.get_core_builds(hid, band_mode=band))
    recs = store.get_hero_item_recs(hid, band_mode=band) or {}
    if not builds and not recs:
        return []
    plans = []
    names = ("推荐出装", "稳健备选", "另一套高胜率")
    for index, build in enumerate(builds[:3]):
        rate = _smoothed_rate(build.games, build.wins) * 100
        title = f"HexHelper · {names[index]} · {rate:.1f}% / {int(build.games)}场"
        data = _build_item_set_for_build(store, hid, alias, build, recs, title=title)
        if data:
            plans.append(data)
    if not plans:
        data = _build_item_set_for_build(store, hid, alias, None, recs, title="HexHelper · 推荐出装")
        if data:
            plans.append(data)
    return plans


def build_item_set(store, hid: str, alias: str, band: str) -> dict | None:
    """Backward-compatible first preset helper."""
    return next(iter(build_item_sets(store, hid, alias, band)), None)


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
        owned_title = str(existing.get("title", ""))
        if (not owned_title.startswith("HexHelper · 海克斯大乱斗")
                and not owned_title.startswith("HexHelper · ")) or existing.get("champion") != alias:
            raise ValueError("同名装备方案已存在，已保留")
        if existing == data:
            return target
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
    return target


def write_item_sets(root: Path, alias: str, data_sets: list[dict]) -> list[Path]:
    """Write the generated presets while leaving unrelated user files untouched."""
    written = []
    for filename, data in zip(PRESET_FILENAMES, data_sets[:len(PRESET_FILENAMES)]):
        if not data:
            continue
        # Keep the first filename stable for clients that already reference it.
        if filename == FILENAME:
            written.append(write_item_set(root, alias, data))
            continue
        info = validate_lol_install_dir(root)
        if info is None or not re.fullmatch(r"[A-Za-z0-9]{1,40}", alias):
            raise ValueError("未能确认 LOL 安装目录或英雄代号")
        target = info.install_dir.resolve() / "Config" / "Champions" / alias / "Recommended" / filename
        if target.resolve() != target:
            raise ValueError("装备方案路径重定向，已跳过")
        if target.exists():
            existing = json.loads(target.read_text(encoding="utf-8"))
            if (not str(existing.get("title", "")).startswith("HexHelper · ")
                    or existing.get("champion") != alias):
                continue
            if existing == data:
                written.append(target)
                continue
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
        written.append(target)
    return written


class CompanionActions:
    def __init__(
        self,
        *,
        on_bench_target_changed: Callable[[str], None] | None = None,
        jitter_fn: Callable[[], float] | None = None,
    ):
        self.ready_since = None
        self.attempted = False
        self.last_set = None
        self._lock = threading.Lock()
        self._on_bench_target_changed = on_bench_target_changed
        self._jitter_fn = jitter_fn or (lambda: random.uniform(0.06, 0.14))
        self._cs_entered_at: float | None = None
        self._cs_game_id: int = 0
        self._bench_first_seen: dict[str, float] = {}
        self._bench_seen_ever: set[str] = set()
        self._bench_was_priority: set[str] = set()
        self._bench_was_locked_global: bool = False
        self._bench_target_id: str = ""
        self._bench_target_name: str = ""
        self._bench_target_armed_at: float | None = None
        self._bench_unlock_ready_at: float | None = None
        self._bench_attempts: int = 0
        self._bench_next_retry_at: float = 0.0

    def set_bench_target(self, hero_id: str | None, hero_name: str = "", now: float | None = None) -> str:
        """Reserve (or cancel when empty/same) a bench champion to swap once protection expires."""
        norm = str(hero_id or "").strip()
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if not norm or norm == self._bench_target_id:
                changed = bool(self._bench_target_id)
                self._clear_bench_target_locked()
                current = ""
            else:
                self._bench_target_id = norm
                self._bench_target_name = str(hero_name or "").strip() or norm
                self._bench_target_armed_at = ts
                self._bench_unlock_ready_at = None
                self._bench_attempts = 0
                self._bench_next_retry_at = 0.0
                changed = True
                current = norm
        if changed and self._on_bench_target_changed is not None:
            try:
                self._on_bench_target_changed(current)
            except Exception:
                pass
        return current

    def get_bench_target(self) -> str:
        with self._lock:
            return self._bench_target_id

    def has_bench_target(self) -> bool:
        with self._lock:
            return bool(self._bench_target_id)

    def clear_bench_target(self) -> None:
        with self._lock:
            changed = bool(self._bench_target_id)
            self._clear_bench_target_locked()
        if changed and self._on_bench_target_changed is not None:
            try:
                self._on_bench_target_changed("")
            except Exception:
                pass

    def _clear_bench_target_locked(self) -> None:
        self._bench_target_id = ""
        self._bench_target_name = ""
        self._bench_target_armed_at = None
        self._bench_unlock_ready_at = None
        self._bench_attempts = 0
        self._bench_next_retry_at = 0.0

    def _reset_champ_select_bench_state(self) -> None:
        with self._lock:
            changed = bool(self._bench_target_id)
            self._cs_entered_at = None
            self._cs_game_id = 0
            self._bench_first_seen.clear()
            self._bench_seen_ever.clear()
            self._bench_was_priority.clear()
            self._bench_was_locked_global = False
            self._clear_bench_target_locked()
        if changed and self._on_bench_target_changed is not None:
            try:
                self._on_bench_target_changed("")
            except Exception:
                pass

    def _tick_bench_snipe(self, phase, cs, cfg, lcu, notify, now: float) -> None:
        if phase != "ChampSelect" or cs is None:
            self._reset_champ_select_bench_state()
            return

        cs_gid = int(getattr(cs, "game_id", 0) or 0)
        bench_ids = tuple(str(x) for x in (getattr(cs, "bench_hero_ids", ()) or ()) if x)
        bench_set = set(bench_ids)
        priority_set = {str(x) for x in (getattr(cs, "bench_priority_hero_ids", ()) or ()) if x}
        bench_enabled = bool(getattr(cs, "bench_enabled", False))
        timer_phase = str(getattr(cs, "timer_phase", "") or "").strip().upper()
        my_hero = str(getattr(cs, "my_hero_id", "") or "").strip()

        with self._lock:
            switched_game = cs_gid > 0 and self._cs_game_id > 0 and cs_gid != self._cs_game_id
            if self._cs_entered_at is None or switched_game:
                self._cs_entered_at = now
                self._cs_game_id = cs_gid
                self._bench_first_seen.clear()
                self._bench_seen_ever.clear()
                self._bench_was_priority.clear()
                self._bench_was_locked_global = False
                if switched_game and self._bench_target_id:
                    self._clear_bench_target_locked()
            elif cs_gid > 0 and self._cs_game_id == 0:
                self._cs_game_id = cs_gid

            # Track bench arrival timestamps cleanly (pruning heroes that left bench)
            for gone in [hid for hid in self._bench_first_seen if hid not in bench_set]:
                self._bench_first_seen.pop(gone, None)
            for hid in bench_ids:
                if hid not in self._bench_first_seen:
                    self._bench_first_seen[hid] = now
                self._bench_seen_ever.add(hid)
            self._bench_was_priority.update(priority_set)

            global_locked = (not bench_enabled) or (bool(timer_phase) and timer_phase != "FINALIZATION")
            if global_locked:
                self._bench_was_locked_global = True

            if not bool(getattr(cfg, "bench_snipe_enabled", False)):
                if self._bench_target_id:
                    self._clear_bench_target_locked()
                    should_emit = True
                else:
                    should_emit = False
                target_id = ""
                target_name = ""
            else:
                should_emit = False
                target_id = self._bench_target_id
                target_name = self._bench_target_name or target_id

        if should_emit and self._on_bench_target_changed is not None:
            try:
                self._on_bench_target_changed("")
            except Exception:
                pass
        if not target_id:
            return

        # Already ours!
        if my_hero and target_id == my_hero:
            self.clear_bench_target()
            notify(f"已拿到【{target_name}】")
            return

        # Target left bench after having been seen there -> taken by someone else
        with self._lock:
            seen_before = target_id in self._bench_seen_ever
            first_seen = self._bench_first_seen.get(target_id)
            cs_entered = self._cs_entered_at or now
            was_prio = target_id in self._bench_was_priority
            was_global_locked = self._bench_was_locked_global
            armed_at = self._bench_target_armed_at or now

        if target_id not in bench_set:
            if seen_before:
                self.clear_bench_target()
                notify(f"【{target_name}】已被队友换走，已取消预约")
            return

        # STRICT PROTECTION GUARDS: never send a swap request while locked!
        if global_locked:
            return
        if target_id in priority_set:
            return

        # Mid-select newly dropped bench hero has a 3-second cooldown unless unlocked via explicit lock transition
        if (
            first_seen is not None
            and not was_prio
            and not was_global_locked
            and (first_seen - cs_entered) >= 1.5
            and (now - first_seen) < BENCH_DROP_COOLDOWN_S
        ):
            return

        with self._lock:
            if self._bench_unlock_ready_at is None:
                jitter = max(0.0, min(0.5, float(self._jitter_fn())))
                self._bench_unlock_ready_at = now + jitter
            ready_at = self._bench_unlock_ready_at
            next_retry = self._bench_next_retry_at
            attempts = self._bench_attempts

        if now < ready_at or now < next_retry:
            return

        if attempts >= BENCH_MAX_SWAP_ATTEMPTS or (now - armed_at) > BENCH_ARMED_TIMEOUT_S:
            self.clear_bench_target()
            notify(f"【{target_name}】等待超时，已取消预约")
            return

        if not re.fullmatch(r"[1-9][0-9]{0,5}", target_id) or getattr(lcu, "_client", None) is None:
            return

        try:
            resp = lcu._client.post(f"{BENCH_SWAP_PREFIX}{target_id}")
            status = int(getattr(resp, "status_code", 200) or 200)
            if 200 <= status < 300:
                self.clear_bench_target()
                notify(f"已自动换到【{target_name}】")
                return
            # Still cooling down or briefly busy: bounded retry with backoff, never spam
            with self._lock:
                self._bench_attempts += 1
                self._bench_next_retry_at = now + BENCH_RETRY_BACKOFF_S
                exhausted = self._bench_attempts >= BENCH_MAX_SWAP_ATTEMPTS
            if exhausted:
                self.clear_bench_target()
                notify(f"未能换到【{target_name}】（可能仍在冷却或已被换走）")
        except Exception as exc:
            log.debug("Bench swap attempt for %s failed: %s", target_id, exc)
            with self._lock:
                self._bench_attempts += 1
                self._bench_next_retry_at = now + BENCH_RETRY_BACKOFF_S
                exhausted = self._bench_attempts >= BENCH_MAX_SWAP_ATTEMPTS
            if exhausted:
                self.clear_bench_target()
                notify(f"换取【{target_name}】失败，已取消预约")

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
        self._tick_bench_snipe(phase, cs, cfg, lcu, notify, now)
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
        data_sets = build_item_sets(store, hid, alias, cfg.data_band_mode)
        if not data_sets:
            return
        self.last_set = key
        try:
            if not cfg.shop_sets_enabled:
                return
            if not cfg.lol_install_dir:
                raise ValueError("请先设置 LOL 安装目录")
            written = write_item_sets(Path(cfg.lol_install_dir), alias, data_sets)
            if written:
                notify(f"已生成 {alias} 的 {len(written)} 套装备预设 · 在装备组中选择 HexHelper")
        except (OSError, ValueError, AttributeError) as exc:
            log.warning("Item set skipped: %s", exc)
            notify("生成商店方案失败，请检查安装目录和写入权限")
