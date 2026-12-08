# -*- coding: utf-8 -*-
"""Валвидный VPK-чтение - порт reference valve-parsers (vpk.py + _io.py),
сохраняющий публичный API проекта (VPKFile / VPKEntry / get_file_data).

Главный фикс относительно старого vpk.py: для ОДНОФАЙЛОВОГО .vpk (например
de_mirage.vpk, у которого нет de_mirage_dir.vpk) встроенные данные начинаются
не с 0, а с `28 + tree_size` (заголовок + дерево). Старый код делал
`f.seek(entry_offset)` от начала файла -> мусор -> 0 треугольников. Порт
исправляет это через `_header_and_tree_offset`.

Поддерживает и _dir.vpk + многофайловые пакеты (pak01_dir.vpk + pak01_000.vpk).
"""
from __future__ import annotations

import io
import os
import re
import struct
from pathlib import Path
from typing import Dict, List, Optional, Union


class _RStream:
    """Мини-обёртка над BinaryIO для чтения null-строк (порт read_cstring_stream)."""

    def __init__(self, f):
        self.f = f

    def cstring(self) -> str:
        chunks: List[bytes] = []
        while True:
            chunk = self.f.read(256)
            if not chunk:
                break
            nul = chunk.find(b"\x00")
            if nul != -1:
                chunks.append(chunk[:nul])
                self.f.seek(-(len(chunk) - nul - 1), 1)
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("ascii", "ignore")


# Принимается только ASCII-печатаемая часть; битые байты фильтруются, чтобы
# повреждённая строка в дереве не срывала парсинг всего VPK.
_NON_PRINTABLE = bytes(b for b in range(256) if not (32 <= b <= 126))


def _read_cstring(f) -> str:
    """null-терминированная ASCII-строка; не-печатные байты фильтруются,
    чтобы повреждённая строка в дереве не срывала парсинг всего VPK."""
    raw = _RStream(f).cstring()
    return raw.translate({b: None for b in range(256) if not (32 <= b <= 126)})


class VPKEntry:
    __slots__ = ("crc", "preload_bytes", "archive_index", "entry_offset",
                 "entry_length", "preload_data")

    def __init__(self, crc, preload_bytes, archive_index, entry_offset,
                 entry_length, preload_data=None):
        self.crc = crc
        self.preload_bytes = preload_bytes
        self.archive_index = archive_index
        self.entry_offset = entry_offset
        self.entry_length = entry_length
        self.preload_data = preload_data


class VPKFile:
    def __init__(self, vpk_path: Union[str, Path], auto_parse: bool = True):
        self.vpk_path = str(vpk_path)
        self.directory: Dict[str, Dict[str, Dict[str, VPKEntry]]] = {}
        self._header_and_tree_offset = 0
        self._parsed = False
        self._open_archives: Dict[str, object] = {}
        self._bytes = None  # in-memory nested VPK (from_bytes)
        self._setup_paths()
        if not self._is_dir_vpk:
            self._calculate_header_and_tree_offset()
        if auto_parse:
            self.parse_directory()

    # ----- пути -----
    def _setup_paths(self):
        if self.vpk_path.endswith("_dir.vpk"):
            self._is_dir_vpk = True
            self._dir_path = self.vpk_path
            self._base_path = self.vpk_path[:-8]
        else:
            pwe = str(Path(self.vpk_path).with_suffix(""))
            if pwe[-3:].isdigit() and pwe[-4] == "_":
                pwe = pwe[:-4]
            candidate = pwe + "_dir.vpk"
            if os.path.exists(candidate):
                self._is_dir_vpk = True
                self._dir_path = candidate
                self._base_path = pwe
            else:
                self._is_dir_vpk = False
                self._dir_path = self.vpk_path
                self._base_path = pwe

    def _calculate_header_and_tree_offset(self):
        try:
            with open(self._dir_path, "rb") as f:
                header = f.read(28)
            if len(header) != 28:
                self._header_and_tree_offset = 0
                return
            tree_size = struct.unpack_from("<I", header, 8)[0]
            self._header_and_tree_offset = 28 + tree_size
        except Exception:
            self._header_and_tree_offset = 0

    # ----- парсинг дерева -----
    def parse_directory(self) -> "VPKFile":
        with open(self._dir_path, "rb") as f:
            f.seek(28)  # ѷаголовок версии 2 = 7 u32 = 28 байт
            self._walk_tree(f)
        self._parsed = True
        return self

    def _walk_tree(self, f):
        while True:
            ext = _read_cstring(f)
            if not ext:
                break
            while True:
                path = _read_cstring(f)
                if not path:
                    break
                while True:
                    name = _read_cstring(f)
                    if not name:
                        break
                    data = f.read(16)
                    if len(data) < 16:
                        self._parsed = True
                        return
                    crc, preload, arch, off, ln = struct.unpack_from("<IHHII", data)
                    preload_data = None
                    if preload > 0:
                        preload_data = f.read(preload)
                    f.read(2)  # терминатор 0xFFFF (просто пропускаем)
                    entry = VPKEntry(crc, preload, arch, off, ln, preload_data)
                    self.directory.setdefault(ext, {}).setdefault(path, {})[name] = entry

    @classmethod
    def from_bytes(cls, blob: bytes, label: str = "") -> "VPKFile":
        """In-memory single-file VPK (vesta vpk.cpp open_embedded parity):
        parse a nested maps/<name>.vpk blob without touching disk. Fail-open:
        a corrupt/truncated blob returns None instead of raising."""
        if not blob or len(blob) < 28:
            return None
        try:
            self = cls.__new__(cls)
            self.vpk_path = label or "embedded"
            self.directory = {}
            self._header_and_tree_offset = 0
            self._parsed = False
            self._open_archives = {}
            self._bytes = blob
            self._is_dir_vpk = False
            self._dir_path = label or "embedded"
            tree_size = struct.unpack_from("<I", blob, 8)[0]
            self._header_and_tree_offset = 28 + tree_size
            stream = io.BytesIO(blob)
            stream.seek(28)
            self._walk_tree(stream)
            self._parsed = True
            return self
        except Exception:
            return None

    # ----- разбор пути в (ext, dir, name) -----
    @staticmethod
    def _parse_vpk_path(filepath: str):
        filepath = filepath.replace("\\", "/").lower()
        last_slash = filepath.rfind("/")
        if last_slash >= 0:
            directory = filepath[:last_slash]
            filename_ext = filepath[last_slash + 1:]
        else:
            directory = " "
            filename_ext = filepath
        last_dot = filename_ext.rfind(".")
        if last_dot > 0:
            filename = filename_ext[:last_dot]
            extension = filename_ext[last_dot + 1:]
        else:
            filename = filename_ext
            extension = " "
        return extension, directory, filename

    def _get_entry(self, filepath: str) -> Optional[VPKEntry]:
        ext, directory, filename = self._parse_vpk_path(filepath)
        try:
            return self.directory[ext][directory][filename]
        except (KeyError, TypeError):
            return None

    def _get_archive_path(self, archive_index: int) -> str:
        if not self._is_dir_vpk:
            return self.vpk_path
        if archive_index == 0x7FFF:
            return self._dir_path
        return "%s_%03d.vpk" % (self._base_path, archive_index)

    def _read_from_archive(self, archive_index: int, offset: int, size: int) -> Optional[bytes]:
        if self._bytes is not None:
            try:
                adjusted = offset + (self._header_and_tree_offset
                                     if not self._is_dir_vpk else 0)
                if size <= 0 or adjusted + size > len(self._bytes):
                    return None
                return self._bytes[adjusted:adjusted + size]
            except Exception:
                return None
        archive_path = self._get_archive_path(archive_index)
        try:
            if archive_path not in self._open_archives:
                self._open_archives[archive_path] = open(archive_path, "rb")
            f = self._open_archives[archive_path]
            # ДЛЯ ОДНОФАЙЛОВОГО VPK offset относительно начала встроенных данных
            adjusted = offset + (self._header_and_tree_offset if not self._is_dir_vpk else 0)
            f.seek(adjusted)
            return f.read(size)
        except (IOError, OSError):
            return None

    # ----- публичный API -----
    def get_file_data(self, filepath: str) -> Optional[bytes]:
        if not self._parsed:
            self.parse_directory()
        entry = self._get_entry(filepath)
        if entry is None:
            return None
        file_data = self._read_from_archive(entry.archive_index, entry.entry_offset,
                                             entry.entry_length)
        if file_data is None:
            return None
        result = bytearray()
        if entry.preload_bytes > 0 and entry.preload_data:
            result.extend(entry.preload_data)
        result.extend(file_data)
        return bytes(result)

    def file_exists(self, filepath: str) -> bool:
        if not self._parsed:
            self.parse_directory()
        return self._get_entry(filepath) is not None

    def get_entry_info(self, filepath: str):
        """(crc32, size) записи без чтения данных; None - записи нет.

        CRC32 в VPK-дереве считается по содержимому файла, поэтому годится
        как версия/отпечаток источника (world_physics.vmdl_c): меняется
        только при изменении самого файла, а не при копировании/проверке
        Steam. size = entry_length + preload_bytes (полный размер файла).
        """
        if not self._parsed:
            self.parse_directory()
        entry = self._get_entry(filepath)
        if entry is None:
            return None
        return int(entry.crc), int(entry.entry_length) + int(entry.preload_bytes)

    def list_files(self, extension: Optional[str] = None,
                   path: Optional[str] = None) -> List[str]:
        if not self._parsed:
            self.parse_directory()
        files = []
        exts = [extension] if extension else self.directory.keys()
        for ext in exts:
            if ext not in self.directory:
                continue
            paths = [path] if path else self.directory[ext].keys()
            for p in paths:
                if p not in self.directory[ext]:
                    continue
                for filename in self.directory[ext][p]:
                    files.append("%s/%s.%s" % (p, filename, ext) if p != " "
                                 else "%s.%s" % (filename, ext))
        return files

    def close(self):
        for f in self._open_archives.values():
            try:
                f.close()
            except Exception:
                pass
        self._open_archives.clear()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
