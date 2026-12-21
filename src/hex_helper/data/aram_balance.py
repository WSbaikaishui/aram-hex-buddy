"""Official ARAM champion hidden balance modifiers & Hex Mayhem ceiling tags (0ms offline lookup)."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
import logging
from pathlib import Path

from hex_helper.data.aramhex_sync import atomic_write_bytes, http_get_bytes


@dataclass(frozen=True)
class AramBalanceMod:
    hero_id: str
    dmg_dealt: float = 1.0
    dmg_taken: float = 1.0
    healing: float = 1.0
    shielding: float = 1.0
    ability_haste: int = 0
    tenacity: float = 1.0
    total_as: float = 1.0
    energyregen_mod: float = 1.0

    def format_badge(self, max_tokens: int = 3) -> tuple[str, str]:
        """Return `(compact_text, sentiment)` where sentiment is buff | nerf | mixed | neutral."""
        parts: list[str] = []
        buff_score = 0.0
        nerf_score = 0.0

        def _pct(val: float) -> str:
            delta = int(round((val - 1.0) * 100))
            return f"{delta:+d}%"

        if abs(self.dmg_dealt - 1.0) > 1e-4:
            parts.append(f"伤{_pct(self.dmg_dealt)}")
            if self.dmg_dealt > 1.0:
                buff_score += (self.dmg_dealt - 1.0) * 100
            else:
                nerf_score += (1.0 - self.dmg_dealt) * 100
        if abs(self.dmg_taken - 1.0) > 1e-4:
            parts.append(f"承{_pct(self.dmg_taken)}")
            if self.dmg_taken < 1.0:
                buff_score += (1.0 - self.dmg_taken) * 100
            else:
                nerf_score += (self.dmg_taken - 1.0) * 100
        if self.ability_haste != 0:
            parts.append(f"极{self.ability_haste:+d}")
            if self.ability_haste > 0:
                buff_score += self.ability_haste * 0.4
            else:
                nerf_score += abs(self.ability_haste) * 0.4
        if abs(self.healing - 1.0) > 1e-4:
            parts.append(f"治{_pct(self.healing)}")
            if self.healing > 1.0:
                buff_score += (self.healing - 1.0) * 60
            else:
                nerf_score += (1.0 - self.healing) * 60
        if abs(self.shielding - 1.0) > 1e-4:
            parts.append(f"盾{_pct(self.shielding)}")
            if self.shielding > 1.0:
                buff_score += (self.shielding - 1.0) * 60
            else:
                nerf_score += (1.0 - self.shielding) * 60
        if abs(self.tenacity - 1.0) > 1e-4:
            parts.append(f"韧{_pct(self.tenacity)}")
            if self.tenacity > 1.0:
                buff_score += (self.tenacity - 1.0) * 40
            else:
                nerf_score += (1.0 - self.tenacity) * 40
        if abs(self.total_as - 1.0) > 1e-4:
            parts.append(f"攻速{_pct(self.total_as)}")
            if self.total_as > 1.0:
                buff_score += (self.total_as - 1.0) * 100
            else:
                nerf_score += (1.0 - self.total_as) * 100

        if self.energyregen_mod != 1.0:
            parts.append(f"回能{_pct(self.energyregen_mod)}")
            buff_score += max(0, self.energyregen_mod - 1)
            nerf_score += max(0, 1 - self.energyregen_mod)
        if not parts:
            return "", "neutral"
        if buff_score > 0 and nerf_score == 0:
            sentiment = "buff"
        elif nerf_score > 0 and buff_score == 0:
            sentiment = "nerf"
        elif buff_score >= nerf_score * 1.5:
            sentiment = "buff"
        elif nerf_score >= buff_score * 1.5:
            sentiment = "nerf"
        else:
            sentiment = "mixed"
        return " ".join(parts[:max_tokens]), sentiment


BALANCE_URL = "https://raw.githubusercontent.com/WSbaikaishui/aram-hex-buddy/main/src/hex_helper/assets/aram_balance.json"
BUNDLED = Path(__file__).resolve().parents[1] / "assets" / "aram_balance.json"
log = logging.getLogger(__name__)


def parse_balance(raw: bytes) -> dict:
    if len(raw) > 250_000:
        raise ValueError("平衡表过大")
    data = json.loads(raw)
    if (not isinstance(data, dict) or data.get("mode") != "aram"
            or type(data.get("revision")) is not int or not 0 < data["revision"] < 10**12):
        raise ValueError("无效的平衡表版本或模式")
    rows = data.get("heroes")
    if not isinstance(rows, dict) or not 80 <= len(rows) <= 300:
        raise ValueError("平衡表不完整")
    for hid, mods in rows.items():
        if not hid.isdecimal() or not isinstance(mods, dict):
            raise ValueError("无效的英雄记录")
        for field, value in mods.items():
            if field == "ability_haste":
                valid = type(value) is int and -100 <= value <= 100
            else:
                valid = (field in AramBalanceMod.__dataclass_fields__ and field != "hero_id"
                         and type(value) in (int, float) and 0.25 <= value <= 3)
            if not valid:
                raise ValueError("无效的平衡参数")
    return data


_snapshot = parse_balance(BUNDLED.read_bytes())


def load_balance(cache: Path, *, fetch=None) -> bool:
    """Accept newer complete snapshots only. Never overwrite good data on a failed fetch."""
    global _snapshot
    path = cache / "static" / "aram_balance.json"
    try:
        raw = fetch(BALANCE_URL) if fetch else path.read_bytes()
        candidate = parse_balance(raw)
        if candidate["revision"] <= _snapshot["revision"]:
            return False
        if fetch:
            atomic_write_bytes(path, raw)
        _snapshot = candidate
        get_aram_balance.cache_clear()
        return True
    except Exception as exc:
        log.debug("Retaining local balance data: %s", exc)
        return False


def sync_balance(cache: Path, proxy_url: str = "") -> bool:
    def fetch(url):
        try:
            return http_get_bytes(url, timeout=6, proxy_url=proxy_url)
        except Exception:
            mirror = url.replace("raw.githubusercontent.com/WSbaikaishui/aram-hex-buddy/main/",
                                 "cdn.jsdelivr.net/gh/WSbaikaishui/aram-hex-buddy@main/")
            return http_get_bytes(mirror, timeout=6, proxy_url=proxy_url)

    return load_balance(cache, fetch=fetch)


def balance_detail(hid: str) -> str:
    mod = get_aram_balance(hid)
    if not mod:
        return ""
    labels = {"dmg_dealt": "造成伤害", "dmg_taken": "承受伤害", "healing": "治疗",
              "shielding": "护盾", "tenacity": "韧性", "total_as": "攻速", "energyregen_mod": "能量回复"}
    parts = [f"{label} {getattr(mod, key)-1:+.0%}" for key, label in labels.items()
             if getattr(mod, key) != 1]
    if mod.ability_haste:
        parts.append(f"技能急速 {mod.ability_haste:+d}")
    return "大乱斗基础调整 · " + "  ".join(parts) if parts else ""


@lru_cache(maxsize=256)
def get_aram_balance(hero_id: str | int) -> AramBalanceMod | None:
    hid = str(hero_id).strip()
    raw = _snapshot["heroes"].get(hid)
    if not raw:
        return None
    return AramBalanceMod(
        hero_id=hid,
        dmg_dealt=float(raw.get("dmg_dealt", 1.0)),
        dmg_taken=float(raw.get("dmg_taken", 1.0)),
        healing=float(raw.get("healing", 1.0)),
        shielding=float(raw.get("shielding", 1.0)),
        ability_haste=int(raw.get("ability_haste", 0)),
        tenacity=float(raw.get("tenacity", 1.0)),
        total_as=float(raw.get("total_as", 1.0)),
        energyregen_mod=float(raw.get("energyregen_mod", 1.0)),
    )


@lru_cache(maxsize=256)
def get_hero_ceiling_tag(hero_id: str | int) -> str:
    """Return a crisp 4-6 char Hex Mayhem ceiling tag for champions featured in curated high-ceiling combos."""
    hid = str(hero_id).strip()
    if not hid:
        return ""
    try:
        from hex_helper.scoring.augment_combo import get_augment_combo_db

        db = get_augment_combo_db()
    except Exception:
        return ""
    matches = [r for r in db.entries if hid in r.hero_bonus]
    if not matches:
        return ""
    # Prefer signature gamble ceiling combos first, then shortest/cleanest combo name
    matches.sort(key=lambda r: (0 if r.gamble else 1, len(r.name)))
    top = matches[0]
    name = top.name.replace(" ", "")
    return name[:8] if len(name) > 8 else name
