"""Hydrate latest aramhex-data (normal + first-prismatic) and static assets into a seed cache directory."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from hex_helper.data.aramhex_sync import AramHexSyncer
from hex_helper.data.static_assets import StaticAssetsManager


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def prepare_seed_cache(out_dir: Path, *, proxy_url: str = "") -> Path:
    _configure_utf8_stdio()
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    syncer = AramHexSyncer(out_dir, proxy_url=proxy_url)
    try:
        desc_normal, dir_normal = syncer.sync_dataset(
            patch="latest",
            mode="normal",
            progress_cb=lambda msg: print(f"[seed] {msg}"),
        )
        print(f"[seed] Synced latest normal dataset: {desc_normal.patch}/{desc_normal.mode} -> {dir_normal}")
        try:
            desc_prism, dir_prism = syncer.sync_dataset(
                patch="latest",
                mode="first-prismatic",
                progress_cb=lambda msg: print(f"[seed] {msg}"),
            )
            print(f"[seed] Synced first-prismatic dataset: {desc_prism.patch}/{desc_prism.mode} -> {dir_prism}")
        except Exception as exc:
            print(f"[seed] Skipping optional first-prismatic dataset: {exc}")
    finally:
        syncer.close()

    static = StaticAssetsManager(out_dir, proxy_url=proxy_url)
    try:
        static.sync_all(progress_cb=lambda msg: print(f"[seed] {msg}"))
        print("[seed] Synced static champion/item/augment catalogs")
    except Exception as exc:
        print(f"[seed] Warning: static catalog sync partial ({exc})")
    finally:
        static.close()
    return out_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="Download latest aramhex-data into a local seed cache directory")
    parser.add_argument(
        "--out-dir",
        default="build/seed_cache",
        help="Target cache directory containing datasets/ and static/ (default: build/seed_cache)",
    )
    parser.add_argument("--proxy-url", default="", help="Optional HTTP proxy URL")
    args = parser.parse_args()
    prepare_seed_cache(Path(args.out_dir), proxy_url=args.proxy_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
