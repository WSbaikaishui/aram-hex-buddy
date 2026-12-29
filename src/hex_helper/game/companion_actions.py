"""Optional personal-edition actions. Only run on the telemetry worker."""
from __future__ import annotations

import json
import random
import re
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from hex_helper.game.lol_locator import validate_lol_install_dir
from hex_helper.game.lcu_client import MAYHEM_QUEUE_IDS
from hex_helper.data.aramhex_sync import atomic_write_bytes
from hex_helper.data.playstyles import base_profile
from hex_helper.scoring.build_synergy import normalize_item_id
from hex_helper.scoring.matchup_optimizer import (
    _classify_items_profile,
    build_style_identity,
    get_hero_build_templates,
    items_mutually_exclusive_in_plan,
    selected_template,
)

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


@dataclass(frozen=True)
class ShopRoute:
    items: tuple[str, ...]
    choice_id: str
    label: str
    games: int = 0
    wins: int = 0
    pick_rate: float = 0.0
    preset: bool = False
    required_augment_id: str = ""

    @property
    def profile(self) -> str:
        return base_profile(self.choice_id)

    @property
    def stats(self) -> str:
        if self.preset:
            return "玩法预设"
        if self.games <= 0:
            return "样本不足"
        return f"{self.wins / self.games:.1%} / {self.games}场"


def shop_routes(store, hid: str, band: str, preferred_profile: str = "") -> list[ShopRoute]:
    """Give each available profile a slot before filling any remaining pages with variants."""
    builds = store.get_core_builds(hid, band_mode=band) or []
    catalog = getattr(getattr(store, "static", None), "items", None)
    has_catalog = isinstance(catalog, Mapping) and bool(catalog)
    templates = get_hero_build_templates(store, hid, data_band_mode=band) if has_catalog else []
    ranked = sorted(builds, key=lambda b: (
        _smoothed_rate(b.games, b.wins), int(b.games), float(b.pick_rate)
    ), reverse=True)
    # Compare normalized ids, but write the actual mode-specific id, e.g. 126697.
    candidates: dict[frozenset[str], ShopRoute] = {}
    template_orders = {t.items for t in templates if t.source == "bigdata"}
    for build in ranked:
        items = tuple(str(i) for i in build.items if i)
        order = tuple(normalize_item_id(i) for i in items)
        key = frozenset(order)
        if not items or len(items) != len(key) or len(items) != len(build.items):
            continue
        if key in candidates:
            previous = candidates[key]
            if order not in template_orders or order == tuple(normalize_item_id(i) for i in previous.items):
                continue
        choice_id, label = "", ""
        if has_catalog:
            if any(not store.get_item_info(i).aram_available or any(
                items_mutually_exclusive_in_plan(i, other, store=store) for other in items[:n]
            ) for n, i in enumerate(items)):
                continue
            profile = _classify_items_profile(store, items)
            style = build_style_identity(store, profile, items)
            choice_id, label = style.key, style.label
        candidates[key] = ShopRoute(items, choice_id, label, build.games, build.wins, build.pick_rate)
    for template in templates:
        if template.source != "preset" or not all(store.get_item_info(i).aram_available for i in template.items):
            continue
        key = frozenset(normalize_item_id(i) for i in template.items)
        candidates.setdefault(key, ShopRoute(template.items, template.choice_id, template.label, preset=True,
                                              required_augment_id=template.required_augment_id))

    # Keep the same representative core as the drawer, even if one purchase permutation
    # has slightly better statistics. A player's choice takes priority over all defaults.
    chosen = selected_template(templates, preferred_profile)
    preferred_key = frozenset(chosen.items) if chosen else None
    representatives = {frozenset(t.items) for t in templates}
    ordered = sorted(candidates, key=lambda k: (k != preferred_key, k not in representatives))
    return [candidates[k] for k in ordered[:len(PRESET_FILENAMES)]]


# Conditional options, never claims about an enemy team that has not been revealed yet.
_COUNTER_OPTIONS = {
    "AP": (("对面回血多", "3165"), ("防物理爆发", "3157"), ("防魔法爆发", "3102")),
    "AD": (("对面回血多", "3033"), ("对面护盾多", "6695"), ("防魔法爆发", "3156")),
    "TANK": (("对面回血多", "3075"), ("对面暴击多", "3143"), ("对面魔伤多", "4401")),
    "SUPPORT": (("对面回血多", "3165"), ("对面控制多", "3222")),
}


def _build_item_set_for_build(store, hid: str, alias: str, build: ShopRoute | None, recs, *, title: str) -> dict | None:
    seen: set[str] = set()
    blocks = []
    profile = build.profile if build else ""
    core = build.items if build else ()

    def add(title, ids, limit, *, check_core=False):
        items = []
        for key in ids:
            key = str(key)
            nid = normalize_item_id(key)
            if not re.fullmatch(r"[1-9][0-9]{2,6}", key) or nid in seen:
                continue
            info = store.get_item_info(key)
            if not info.aram_available or not info.name or info.name.startswith("装备#"):
                continue
            if check_core and any(items_mutually_exclusive_in_plan(key, i, store=store) for i in core):
                continue
            seen.add(nid)
            items.append({"id": key, "count": 1})
            if len(items) == limit:
                break
        if items:
            blocks.append({"type": title, "items": items})

    if core:
        components = store.get_item_info(core[0]).components
        add("首件散件", (i for i in components if 0 < store.get_item_info(i).gold <= 1400), 4)
        add("核心出装", core, 6)
    # Put well-observed items first. A rare item in a few won games should not
    # push the regular path out of the six available slots.
    sample_floor = max(30, max((r.games for r in recs.values()), default=0) // 50)
    ranked = sorted(recs.values(), key=lambda r: (
        r.games >= sample_floor, _smoothed_rate(r.games, r.wins)
    ), reverse=True)
    boots, later = [], []
    for rec in ranked:
        meta = store.get_item_info(rec.item_id)
        if "Boots" in meta.tags or meta.category == "boots":
            boots.append(rec.item_id)
        elif meta.gold >= 1800 and (not profile or (
            rec.games >= 30 and _classify_items_profile(store, [rec.item_id]) == profile
        )):
            later.append(rec.item_id)
    if hid != "69":
        options = ["3047", "3111"]
        if profile == "AP":
            options.insert(0, "3020")
        elif profile == "SUPPORT":
            options.insert(0, "3158")
        elif any("AttackSpeed" in store.get_item_info(i).tags for i in core):
            options.insert(0, "3006")
        scoped_boots = [i for i in boots if not profile or normalize_item_id(i) in options]
        add("鞋子" if scoped_boots else "鞋子备选（按属性）", scoped_boots or options, 3)
    # Reserve the situational items so they are not also offered as unconditional purchases.
    counters = _COUNTER_OPTIONS.get(profile, ())
    reserved = {i for _, i in counters}
    add("后续备选", (i for i in later if normalize_item_id(i) not in reserved), 6, check_core=True)
    for condition, item in counters:
        add(condition, [item], 1, check_core=True)
    if not blocks:
        return None
    return {"title": title, "type": "custom", "map": "any",
            "mode": "any", "champion": alias, "priority": False, "blocks": blocks}


def build_item_sets(store, hid: str, alias: str, band: str, preferred_profile: str = "") -> list[dict]:
    routes = shop_routes(store, hid, band, preferred_profile)
    recs = store.get_hero_item_recs(hid, band_mode=band) or {}
    plans = []
    labels: set[str] = set()
    for index, route in enumerate(routes):
        if route.label:
            name = route.label
            if index == 0 and preferred_profile in (route.choice_id, route.profile):
                name = "首选 " + name
            elif route.label in labels:
                name += "备选" + str(index)
            labels.add(route.label)
            title = f"HexHelper · {name} · {route.stats}"
        else:
            # A dataset without item metadata cannot establish a playstyle.
            name = ("推荐出装", "稳健备选", "另一套高胜率")[index]
            title = f"HexHelper · {name} · {_smoothed_rate(route.games, route.wins):.1%} / {route.games}场"
        data = _build_item_set_for_build(store, hid, alias, route, recs, title=title)
        if data:
            plans.append(data)
    if not plans and recs:
        data = _build_item_set_for_build(store, hid, alias, None, recs, title="HexHelper · 推荐出装")
        if data:
            plans.append(data)
    return plans


def build_item_set(store, hid: str, alias: str, band: str) -> dict | None:
    """Backward-compatible first preset helper."""
    return next(iter(build_item_sets(store, hid, alias, band)), None)


def _shop_dir(root: Path, alias: str) -> Path:
    info = validate_lol_install_dir(root)
    if info is None or not re.fullmatch(r"[A-Za-z0-9]{1,40}", alias):
        raise ValueError("未能确认 LOL 安装目录或英雄代号")
    target = info.install_dir.resolve() / "Config" / "Champions" / alias / "Recommended"
    if target.resolve() != target:
        raise ValueError("装备方案路径重定向，已跳过")
    return target


def _read_managed_set(target: Path, alias: str) -> dict | None:
    if target.is_symlink() or target.resolve() != target:
        raise ValueError("装备方案路径重定向，已跳过")
    if not target.exists():
        return None
    existing = json.loads(target.read_text(encoding="utf-8"))
    if (not isinstance(existing, dict) or existing.get("champion") != alias
            or not str(existing.get("title", "")).startswith("HexHelper · ")
            or existing.get("type") != "custom" or not isinstance(existing.get("blocks"), list)):
        raise ValueError("同名装备方案已存在，已保留")
    return existing


def write_item_set(root: Path, alias: str, data: dict) -> Path:
    return write_item_sets(root, alias, [data], prune=False)[0]


def write_item_sets(root: Path, alias: str, data_sets: list[dict], *, prune: bool = True) -> list[Path]:
    """Never enumerate the player's directory. Only rotate our three fixed names."""
    if not data_sets:
        return []
    directory = _shop_dir(root, alias)
    written = []
    for index, filename in enumerate(PRESET_FILENAMES):
        target = directory / filename
        try:
            existing = _read_managed_set(target, alias)
        except (ValueError, OSError):
            if index == 0:
                raise
            continue
        if index >= len(data_sets):
            # A previous three-page export may have shrunk after combining permutations.
            if (prune and existing and len(written) == len(data_sets)
                    and set(existing) == {"title", "type", "map", "mode", "champion", "priority", "blocks"}
                    and re.fullmatch(r"HexHelper · .+ · (?:玩法预设|样本不足|[0-9.]+% / [0-9]+场)", existing["title"])):
                target.unlink(missing_ok=True)
            continue
        data = data_sets[index]
        if not data:
            continue
        if existing != data:
            directory.mkdir(parents=True, exist_ok=True)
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
        self._shop_choice: tuple[int, str, str] | None = None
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

    def set_shop_choice(self, game_id: int, hero_id: str, profile: str) -> None:
        """The UI publishes a temporary choice. Only the telemetry worker writes files."""
        with self._lock:
            self._shop_choice = (game_id, hero_id, profile)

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
        if phase != "ChampSelect":
            with self._lock:
                self._shop_choice = None
            self.last_set = None
            return
        if not cfg.shop_sets_enabled:
            self.last_set = None
            return
        if not cs or not cs.is_mayhem or not cs.my_hero_id or not store.is_loaded:
            return
        if cs.queue_id not in MAYHEM_QUEUE_IDS and cs.game_mode.upper() not in {"KIWI", "MAYHEM"}:
            return
        hid = str(cs.my_hero_id)
        game_id = int(getattr(cs, "game_id", 0) or 0)
        with self._lock:
            choice = self._shop_choice
            if choice and (choice[1] != hid or (choice[0] and game_id and choice[0] != game_id)):
                choice = self._shop_choice = None
        profile = choice[2] if choice else getattr(cfg, "hero_playstyles", {}).get(hid, "")
        key = (game_id, hid, cfg.data_band_mode, cfg.lol_install_dir, profile)
        if key == self.last_set:
            return
        alias = store.static.get_champion_alias(hid)
        if not alias:
            return
        data_sets = build_item_sets(store, hid, alias, cfg.data_band_mode, profile)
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
