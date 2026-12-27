# -*- coding: utf-8 -*-
"""Чистые (stdlib) цвета полос ESP - общие для main (core.py) и GUI
(редактор положения ESP). Без pyMeow: GUI-процесс не должен тянуть
features.esp.

Два режима полос брони/патронов (по аналогии с полосой HP):
  * синхронизация выкл - обычный однотонный цвет:
        броня  - синий #4DA2FF
        патроны - белый #FFFFFF
  * синхронизация вкл - градиент по заполнению (frac 0..1):
        броня  - тёмно-синий (0) -> ярко-голубой (1)
        патроны - тёмно-серый (0) -> белый (1)
"""

ARMOR_BAR_HEX = "#4DA2FF"
AMMO_BAR_HEX = "#FFFFFF"
ARMOR_SYNC_LOW_HEX = "#0B3A8F"     # тёмно-синий (пусто)
ARMOR_SYNC_HIGH_HEX = "#5CE1FF"    # ярко-голубой (полная броня)
AMMO_SYNC_LOW_HEX = "#555555"      # тёмно-серый (низ, но число ещё читаемо)
AMMO_SYNC_HIGH_HEX = "#FFFFFF"     # белый (полный боезапас)


def clamp_frac(v):
    try:
        f = float(v)
    except Exception:
        return 0.0
    if f != f:
        return 0.0
    return max(0.0, min(1.0, f))


def _hex_to_rgb(hexstr):
    h = str(hexstr or "").lstrip("#")
    if len(h) < 6:
        return 255, 255, 255
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except Exception:
        return 255, 255, 255


def hex_to_rgb(hexstr):
    """'#RRGGBB' -> (r, g, b) 0..255 (для drawlist редактора)."""
    return _hex_to_rgb(hexstr)


def lerp_hex(hex_a, hex_b, t):
    t = clamp_frac(t)
    ra, ga, ba = _hex_to_rgb(hex_a)
    rb, gb, bb = _hex_to_rgb(hex_b)
    r = int(round(ra + (rb - ra) * t))
    g = int(round(ga + (gb - ga) * t))
    b = int(round(ba + (bb - ba) * t))
    return "#%02X%02X%02X" % (max(0, min(255, r)),
                              max(0, min(255, g)),
                              max(0, min(255, b)))


def armor_bar_hex(frac, sync=True):
    if not sync:
        return ARMOR_BAR_HEX
    return lerp_hex(ARMOR_SYNC_LOW_HEX, ARMOR_SYNC_HIGH_HEX, frac)


def ammo_bar_hex(frac, sync=True):
    if not sync:
        return AMMO_BAR_HEX
    return lerp_hex(AMMO_SYNC_LOW_HEX, AMMO_SYNC_HIGH_HEX, frac)


def armor_color(frac, sync=True):
    return resolve_tuple(armor_bar_hex(frac, sync))


def ammo_color(frac, sync=True):
    return resolve_tuple(ammo_bar_hex(frac, sync))


def resolve_tuple(hexstr):
    return hex_to_rgb(hexstr)
