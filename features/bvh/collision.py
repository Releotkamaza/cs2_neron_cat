# -*- coding: utf-8 -*-
"""Внешний мир коллизий для ray-trace (видимость/триггер/аим/урон).

BVH собирается в фоне (map_loader.load_map пушит сборку в поток), поэтому
`ensure_map_loaded` (зовётся main.py раз в 5 с в оверлей-цикле) синхронизирует
`self.bvh` из LOADER на каждом попадании: как только фоновая сборка готова,
трейсеры начинают работать, без перезапуска и без блокировки оверлея.
"""
from __future__ import annotations

import time
from typing import Optional

from .math3 import Vec3
from .bvh import BVH, ray_trace_bvh
from . import native as _native
from .map_loader import LOADER


class CollisionWorld:
    def __init__(self):
        self.bvh: Optional[BVH] = None
        self.map_name: Optional[str] = None
        self.last_reload = 0.0

    def set_map(self, map_name: str):
        if not map_name:
            return
        # Не повторяем сборку той же карты; LOADER сам решит кэш/фоновый поток.
        if self.map_name == map_name:
            self.bvh = LOADER.current_bvh()
            return
        self.map_name = map_name
        LOADER.load_map(map_name)
        self.bvh = LOADER.current_bvh()
        self.last_reload = time.time()

    def reload(self, map_name: Optional[str] = None, force: bool = False):
        mn = map_name or self.map_name
        if not mn:
            return
        self.map_name = mn
        LOADER.load_map(mn, force=force)
        self.bvh = LOADER.current_bvh()
        self.last_reload = time.time()

    def sync(self):
        """Подтянуть готовую BVH из LOADER (после фоновой сборки)."""
        if self.map_name:
            b = LOADER.current_bvh()
            if b is not None and b is not self.bvh:
                self.bvh = b

    def _current(self):
        """Актуальный BVH: свой или только что собранный загрузчиком.

        Сборка идёт в фоне, а ensure_map_loaded вызывает sync() раз в 5 с.
        Без этого fallback'а проверка видимости до 5 секунд после готовности
        BVH считала бы геометрию отсутствующей (fail-open - все видимы).
        """
        b = self.bvh
        if b is None:
            b = LOADER.current_bvh()
        return b

    def trace_ray(self, start: Vec3, end: Vec3):
        b = self._current()
        if b is None:
            return None
        try:
            if _native.available():
                res = _native.trace_ray(b, start, end)
                if res is not None:
                    return res
                # None от native - это либо реально нет попадания, либо
                # внутренний сбой (вернёт None и при наличии геометрии).
                # Проверяем: пустой луч/нет хита native -> None корректен;
                # сбой индекса (get_index вернул None) откатываем в Python.
                if _native.get_index(b) is not None:
                    return None
        except Exception:
            pass
        return ray_trace_bvh(b, start, end)

    def valid(self):
        return self._current() is not None


_WORLD = CollisionWorld()


def trace_ray(start, end):
    """Луч по BVH. Принимает tuple, math3.Vec3 и любой объект с x/y/z."""
    # type(x) is not Vec3 быстрее isinstance; прямая индексация быстрее *unpack.
    # Вложенная функция _v убрана: экономия call overhead на каждый луч.
    if type(start) is not Vec3:
        if hasattr(start, "x"):
            start = Vec3(float(start.x), float(start.y), float(start.z))
        else:
            start = Vec3(float(start[0]), float(start[1]), float(start[2]))
    if type(end) is not Vec3:
        if hasattr(end, "x"):
            end = Vec3(float(end.x), float(end.y), float(end.z))
        else:
            end = Vec3(float(end[0]), float(end[1]), float(end[2]))
    return _WORLD.trace_ray(start, end)


def get_collision():
    return _WORLD


def ensure_map_loaded(force: bool = False):
    try:
        mn = _WORLD.map_name
        detected = LOADER.get_map_name_from_process()
        if detected and detected != mn:
            if LOADER.need_bvh:
                _WORLD.set_map(detected)
            else:
                # Геометрия сейчас не нужна (радар берёт лёгкий кэш картинки) -
                # не поднимаем тяжёлый pickle, он вешает оверлей. НО при смене
                # карты старую BVH обязательно забываем: иначе после
                # включения проверки видимости current_bvh() != None и сборка
                # новой карты не запустится - лучи пойдут по геометрии
                # прошлой карты.
                if detected != LOADER.map_name:
                    LOADER.forget_map(detected)
                    _WORLD.bvh = None
                _WORLD.map_name = detected
        elif detected and LOADER.need_bvh and LOADER.current_bvh() is None:
            # Карта та же, а геометрия не поднята (первый запуск на этой карте
            # или лёгкий кэш картинки удалили). sync() только ЗАБИРАЕТ готовый
            # BVH - сборку запускает load_map, его и зовём (в фоне).
            try:
                LOADER.load_map(detected)
            except Exception:
                pass
            _WORLD.map_name = detected
        elif force and mn:
            _WORLD.reload(mn, force=True)
        else:
            # тот же (или ещё неопознанный) мир: просто подтянуть готовую BVH
            _WORLD.sync()
    except Exception:
        pass


def get_map_name():
    return _WORLD.map_name
