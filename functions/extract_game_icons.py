# -*- coding: utf-8 -*-
"""Выгрузка иконок оружия/гранат из паков CS2 в PNG/SVG (инструмент разработчика).

Рабочий кэш панели - `cache/icons/icons.bin` (`functions/gameicons.py`), этот
скрипт нужен, чтобы посмотреть иконки глазами: после обновления игры, при
подборе новых иконок, для сравнения «до/после». Парсер и декодеры берутся
из `functions/gameicons.py` - одна кодовая база, не две.

Запуск (из корня проекта):
    python -X utf8 functions/extract_game_icons.py --list
    python -X utf8 functions/extract_game_icons.py
    python -X utf8 functions/extract_game_icons.py --only ak47 --out D:\\tmp\\icons
"""
from __future__ import annotations

import json
import os
import sys
from typing import Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from functions.gameicons import (  # noqa: E402
    EQUIP_DIR, Vtex, WEAPON_DIR, decode_rgba, extract_svg, game_dir, write_png,
)
from features.bvh.vpk import VPKFile  # noqa: E402

DEFAULT_OUT = os.path.join(ROOT, "cache", "icons", "png")


def main(argv: list) -> int:
    out_dir = DEFAULT_OUT
    game = None
    only = []
    list_only = False
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg == "--out" and args:
            out_dir = args.pop(0)
        elif arg == "--game" and args:
            game = args.pop(0)
        elif arg == "--only" and args:
            only = [s.strip().lower() for s in args.pop(0).split(",") if s.strip()]
        elif arg == "--list":
            list_only = True
        elif arg in ("-h", "--help"):
            print(__doc__)
            return 0
        else:
            print("неизвестный аргумент:", arg)
            return 2

    game_path = game or os.environ.get("NERON_CS2_DIR") or game_dir()
    if not game_path:
        print("CS2 не найдена. Укажи путь: --game <каталог игры>")
        return 1
    vpk_path = os.path.join(game_path, "game", "csgo", "pak01_dir.vpk")
    print("игра:", game_path)
    vpk = VPKFile(vpk_path)
    try:
        return _run(vpk, out_dir, only, list_only)
    finally:
        try:
            vpk.close()
        except Exception:
            pass


def _run(vpk, out_dir, only, list_only):
    files = vpk.list_files()
    weapons = sorted(f for f in files
                     if f.startswith(WEAPON_DIR) and f.endswith(".vtex_c"))
    equipment = sorted(f for f in files
                       if f.startswith(EQUIP_DIR) and f.endswith(".vsvg_c"))
    if only:
        weapons = [f for f in weapons
                   if any(s in os.path.basename(f).lower() for s in only)]
        equipment = [f for f in equipment
                     if any(s in os.path.basename(f).lower() for s in only)]

    print("иконок оружия: %d, снаряжения: %d" % (len(weapons), len(equipment)))
    if list_only:
        for path in weapons:
            print("  W", os.path.basename(path))
        for path in equipment:
            print("  E", os.path.basename(path))
        return 0

    manifest = {"weapons": {}, "equipment": {}, "failed": []}
    made = 0

    for path in weapons:
        name = os.path.basename(path)[:-len(".vtex_c")]
        if name.endswith("_png"):
            name = name[:-4]
        try:
            blob = vpk.get_file_data(path)
            if blob is None:
                raise ValueError("нет данных")
            vtex = Vtex(blob)
            rgba = decode_rgba(vtex, blob)
            rel = os.path.join("weapons", name + ".png")
            dst = os.path.join(out_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            write_png(dst, vtex.width, vtex.height, rgba)
            manifest["weapons"][name] = rel.replace("\\", "/")
            made += 1
        except Exception as exc:  # noqa: BLE001 - отчёт, не падение.
            manifest["failed"].append({"file": path, "error": str(exc)})
            print("  ПРОПУСК %s: %s" % (name, exc))

    for path in equipment:
        name = os.path.basename(path)[:-len(".vsvg_c")]
        try:
            blob = vpk.get_file_data(path)
            svg = extract_svg(blob) if blob else None
            if not svg:
                raise ValueError("SVG внутри не найден")
            rel = os.path.join("equipment", name + ".svg")
            dst = os.path.join(out_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as fh:
                fh.write(svg)
            manifest["equipment"][name] = rel.replace("\\", "/")
            made += 1
        except Exception as exc:  # noqa: BLE001
            manifest["failed"].append({"file": path, "error": str(exc)})
            print("  ПРОПУСК %s: %s" % (name, exc))

    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "manifest.json"), "w",
              encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1, sort_keys=True)

    print("записано файлов: %d" % made)
    print("каталог:", out_dir)
    if manifest["failed"]:
        print("ошибок: %d (см. manifest.json -> failed)" % len(manifest["failed"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
