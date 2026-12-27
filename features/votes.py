"""Голосования: агрегированный результат голосования, активного СЕЙЧАС.

Механизм. Серверный класс `CVoteController` (`LINK_ENTITY_TO_CLASS`
`vote_controller`) отдаёт клиенту send-таблицу
(`src/game/server/vote_controller.cpp`, `IMPLEMENT_SERVERCLASS_ST`):
  m_iActiveIssueIndex, m_iOnlyTeamToVote, m_nVoteOptionCount[5],
  m_nPotentialVotes, m_bIsYesNoVote.
Плюс `UpdateTransmitState()` возвращает `FL_EDICT_ALWAYS` - контроллер
транслируется ВСЕМ клиентам, включая наблюдателей и чужую команду.
Поэтому счётчики читаются из памяти клиента как обычные netvar'ы.

ЧЕГО НЕЛЬЗЯ ПОКАЗАТЬ: кто именно голосовал. Сервер хранит это в
`m_mapVotesBySteamID` - обычный `CUtlMap`, он НЕ в send-таблице, в
клиентскую память не попадает. Внешний читатель видит только суммы
по вариантам (и, для голосования, ограниченного одной командой,
эти суммы и есть голоса этой команды).

Модуль не пишет в память игры - только читает.
"""

import json
import os
import re
import struct
import threading
import time

from functions import logutil
from functions import memfuncs
from functions.process_watcher import ProcessConnector

# --- структурные константы entity-листа ---
# (те же, что во всей кодовой базе; в дампах их нет по определению)
ENT_BUCKET_STEP = 0x8
ENT_IDENTITY = 0x10
ENT_STRIDE = 112
HANDLE_IDX_MASK = 0x1FF

MASK64 = 0xFFFFFFFFFFFFFFFF
USER_LOW = 0x0000000000100000
USER_HIGH = 0x00007FFFFFFFFFFF

VOTE_CLASS_NAME = "vote_controller"
SCAN_INTERVAL_SEC = 0.25   # период опроса счётчиков (голосование живо 15+ с)
RESCAN_SEC = 2.0           # период пересборки поиска контроллера в entity-листе
SCAN_MAX_INDEX = 512       # vote_controller - низкий индекс; больше не нужно

# В голосованиях CS участвуют только T (2) и CT (3); 0 - "любая команда".
TEAM_NAMES = {2: "T", 3: "CT"}


def _to_u64(x):
    try:
        return int(x) & MASK64
    except Exception:
        return 0


def _valid_ptr(p):
    p = _to_u64(p)
    return USER_LOW <= p <= USER_HIGH


def _rd_ptr(h, addr):
    try:
        p = memfuncs.ProcMemHandler.ReadPointer(h, addr)
        p = _to_u64(p)
        return p if _valid_ptr(p) else 0
    except Exception:
        return 0


def _rd_int(h, addr):
    try:
        return memfuncs.ProcMemHandler.ReadInt(h, addr) & 0xFFFFFFFF
    except Exception:
        return 0


def _rd_bytes(h, addr, n):
    try:
        return memfuncs.ProcMemHandler.ReadBytes(h, addr, n)
    except Exception:
        return b""


def _read_cstr(h, addr, maxlen=48):
    if not _valid_ptr(addr):
        return ""
    bs = _rd_bytes(h, addr, maxlen)
    if not bs:
        return ""
    try:
        return bs.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
    except Exception:
        return ""


# --- оффсеты полей из дампа ---
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _find_dump_dir():
    """Папка с client_dll.json: output -> репозиторий -> ext (как в glow)."""
    base = os.path.dirname(os.path.abspath(__file__))
    for c in (os.path.join(_REPO, "output"), _REPO, os.path.join(_REPO, "ext"), base):
        if os.path.exists(os.path.join(c, "client_dll.json")):
            return c
    return None


def _load_vote_offsets():
    """Оффсеты полей C_VoteController из client_dll.json (абсолютные).

    Пустой словарь - дамп не найден или в нём нет класса: панель просто
    не включается (никаких хардкодов вместо дампа)."""
    d = _find_dump_dir()
    if not d:
        return {}
    try:
        with open(os.path.join(d, "client_dll.json"), "r", encoding="utf-8") as f:
            jd = json.load(f)
        fields = (((jd.get("client.dll", {}) or {}).get("classes", {}) or {})
                  .get("C_VoteController", {}) or {}).get("fields") or {}
        out = {}
        for k in ("m_iActiveIssueIndex", "m_iOnlyTeamToVote",
                  "m_nVoteOptionCount", "m_nPotentialVotes",
                  "m_bIsYesNoVote"):
            v = int(fields.get(k) or 0)
            if v:
                out[k] = v
        return out
    except Exception:
        return {}


def _load_designer_off():
    """CEntityIdentity.m_designerName - имя класса сущности."""
    d = _find_dump_dir()
    if not d:
        return 0
    try:
        with open(os.path.join(d, "client_dll.json"), "r", encoding="utf-8") as f:
            jd = json.load(f)
        fields = (((jd.get("client.dll", {}) or {}).get("classes", {}) or {})
                  .get("CEntityIdentity", {}) or {}).get("fields") or {}
        return int(fields.get("m_designerName") or 0)
    except Exception:
        return 0


def _ent_by_index(h, entlist, i):
    entry = _rd_ptr(h, entlist + ENT_BUCKET_STEP * (i >> 9) + ENT_IDENTITY)
    if not entry:
        return 0
    e = _rd_ptr(h, entry + ENT_STRIDE * (i & HANDLE_IDX_MASK))
    return e if _valid_ptr(e) else 0


def _class_name(h, ent, o_designer):
    """Имя класса сущности из CEntityIdentity.m_designerName."""
    if not o_designer:
        return ""
    ident = _rd_ptr(h, ent + ENT_IDENTITY)
    if not ident:
        return ""
    return _read_cstr(h, _rd_ptr(h, ident + o_designer), 48)


def _find_vote_controllers(h, entlist, o_designer, cached):
    """СПИСОК всех vote_controller: [(idx, ptr), ...].

    Почему не первый попавшийся: в CS2 таких сущностей несколько (глобальный
    контроллер + по одному на команду, в замере на живой игре - 3). Активное
    голосование при этом живёт ТОЛЬКО в одном из них, чаще всего не в первом.
    Старая версия возвращала первый и вечно читала пустой - панель
    голосований не появлялась никогда (живой симптом пользователя).

    Кэш валиден, пока все запомненные указатели на месте (контроллеры живут
    весь матч); полный скан - при смене карты/рестарте."""
    if cached:
        ok = True
        for idx, ptr in cached:
            if _ent_by_index(h, entlist, idx) != ptr:
                ok = False
                break
        if ok:
            return cached
    found = []
    for i in range(1, SCAN_MAX_INDEX):
        e = _ent_by_index(h, entlist, i)
        if not e:
            continue
        if _class_name(h, e, o_designer) == VOTE_CLASS_NAME:
            found.append((i, e))
    return found


def _is_enemy_vote(data, local_team):
    """Показывать ли это голосование: только вражеские (пункт 6, 13.12).

    Пользователь не хочет видеть в оверлее голосования своей команды:
    в панели нужно только то, что голосует ПРОТИВНИК.

    Как решаем без текста вопроса (его в клиенте нет, только game event):
      * голосование ограничено командой (only_team=2/3) - показываем, если
        эта команда не наша;
      * голосование общее (only_team=0) - показываем (в нём голосуют все,
        включая врагов; скрывать его значило бы терять информацию);
      * своя команда неизвестна (нет pawn, спектатор до выбора) - показываем:
        лучше показать, чем молча скрыть.
    """
    try:
        only = int(data.get("only_team") or 0)
        local = int(local_team or 0)
    except Exception:
        return True
    if only in TEAM_NAMES and local in TEAM_NAMES:
        return only != local
    return True


def _read_vote(h, vc, voff):
    """Снимок контроллера: (active, dict) или (False, None)."""
    try:
        issue = _rd_int(h, vc + voff["m_iActiveIssueIndex"])
        if issue == 0xFFFFFFFF or issue > 64:
            # INVALID_ISSUE (-1) = голосование не идёт; мусор тоже не считаем.
            return False, None
        raw = _rd_bytes(h, vc + voff["m_nVoteOptionCount"], 20)
        if len(raw) != 20:
            return False, None
        counts = list(struct.unpack("<5i", raw))
        if any(c < 0 or c > 64 for c in counts):
            return False, None
        pot = _rd_int(h, vc + voff["m_nPotentialVotes"])
        # Порог "сколько имеют право голоса": сервер выставляет его при старте голосования, минимум 1. 0 =
        # голосования нет (или битые оффсеты) - пустую панель "0 из 0" не показываем.
        if not (1 <= pot <= 255):
            return False, None
        only = _rd_int(h, vc + voff["m_iOnlyTeamToVote"])
        if only not in (0, 2, 3):
            only = 0
        yes_no = bool(_rd_int(h, vc + voff["m_bIsYesNoVote"]) & 0xFF)
        return True, {
            "issue": int(issue),
            "counts": [int(c) for c in counts],
            "potential": int(pot),
            "only_team": int(only),
            "yes_no": yes_no,
        }
    except Exception:
        return False, None


def VoteThreadFunction(Options, Offsets, Runtime):
    """Воркер панели голосований: раз в SCAN_INTERVAL_SEC кладёт снимок в
    Runtime.votes (пустой словарь = активного голосования нет)."""
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])
    off = Offsets.offset

    def _need(n):
        try:
            return int(getattr(off, n, 0) or 0)
        except Exception:
            return 0

    o_entity_list = _need("dwEntityList")
    o_local_pawn = _need("dwLocalPlayerPawn")
    o_team = _need("m_iTeamNum")

    voff = _load_vote_offsets()
    o_designer = _load_designer_off()

    missing = [n for n, v in (("dwEntityList", o_entity_list),
                              ("m_iTeamNum", o_team)) if not v]
    if not o_designer:
        missing.append("CEntityIdentity.m_designerName")
    for k in ("m_iActiveIssueIndex", "m_iOnlyTeamToVote", "m_nVoteOptionCount",
              "m_nPotentialVotes", "m_bIsYesNoVote"):
        if k not in voff:
            missing.append("C_VoteController." + k)
    if missing:
        msg = ("[votes] OFF - нет оффсетов: " + ", ".join(missing) +
               ". Запусти CS2, потом 'cs2-dumper -f json' в папке чита, "
               "перезапусти чит.")
        print(msg)
        logutil.debug(msg)
        while True:
            time.sleep(5)

    cached = []          # [(idx, ptr)] все контроллеры голосования
    next_scan_ts = 0.0
    last_sig = None
    last_exc_ts = 0.0
    pub_last = None   # копия последнего опубликованного снимка (локально)

    def _publish(snap):
        """Записать снимок в SharedRuntime.votes, только если он изменился.

        Каждая запись снимка - RPC в Manager-процесс; голосование меняется
        редко, поэтому лишние записи давим. Отдельная метка времени
        votesTs пишется КАЖДЫЙ такт: по ней панель видит, что воркер жив
        (иначе после падения воркера на экране навсегда завис бы последний
        счёт - как было с карточкой бомбы)."""
        nonlocal pub_last
        try:
            Runtime.votesTs = time.time()
        except Exception:
            pass
        if snap == pub_last:
            return
        pub_last = snap
        try:
            Runtime.votes = snap
        except Exception:
            pub_last = None

    while True:
        try:
            try:
                if not bool(Options.get("EnableVotePanel", True)):
                    _publish({})
                    cached = []
                    next_scan_ts = 0.0
                    time.sleep(SCAN_INTERVAL_SEC)
                    continue
            except Exception:
                pass

            h = connector.ensure_process()
            client = connector.ensure_module("client.dll")
            if not h or not client:
                _publish({})
                cached = []
                next_scan_ts = 0.0
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            entlist = _rd_ptr(h, client + o_entity_list)
            if not entlist:
                _publish({})
                cached = []
                next_scan_ts = 0.0
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            now = time.time()
            if now >= next_scan_ts:
                next_scan_ts = now + RESCAN_SEC
                cached = _find_vote_controllers(h, entlist, o_designer, cached)

            local_team = 0
            lp = _rd_ptr(h, client + o_local_pawn) if o_local_pawn else 0
            if lp and o_team:
                local_team = _rd_int(h, lp + o_team)

            snap = {}
            # Активное голосование - в одном из контроллеров (появится
            # первым в списке), поэтому проверяем все, а не только первый.
            for _vc_idx, _vc_ptr in cached:
                active, data = _read_vote(h, _vc_ptr, voff)
                if active and data is not None:
                    data["local_team"] = int(local_team)
                    data["has_local"] = bool(lp)
                    # Пункт 6 (13.12): показываем только вражеские голосования - своя команда в панели не нужна.
                    if _is_enemy_vote(data, local_team):
                        snap = data
                    break

            # Пункт 7: за что голосование - по номеру issue (см. _ISSUE_TEXT).
            if snap:
                key = _issue_key(snap["issue"])
                snap["question"] = vote_text(key) if key else ""
                snap["question_key"] = key

            sig = None
            if snap:
                sig = (snap["issue"], tuple(snap["counts"]),
                       snap["potential"], snap["only_team"],
                       snap["yes_no"], snap["local_team"],
                       snap.get("question_key", ""))
            if sig != last_sig:
                if last_sig is not None or snap:
                    logutil.debug("[votes] " + repr(sig))
                last_sig = sig
            _publish(snap)
            time.sleep(SCAN_INTERVAL_SEC)

        except Exception as e:
            now = time.time()
            if now - last_exc_ts >= 1.0:
                last_exc_ts = now
                try:
                    logutil.debug(f"[votes] loop exception: {e}")
                except Exception:
                    pass
                try:
                    connector.invalidate()
                except Exception:
                    pass
            _publish({})
            cached = []
            next_scan_ts = 0.0
            time.sleep(0.5)


# --- за что голосование: тип issue ---
# Текста вопроса в памяти клиента НЕТ и появиться не может. Поэтому ловля «нового адреса строки»
# невозможна в принципе - механизм снят.
_ISSUE_TEXT = {
    0: '#SFUI_vote_kick_player_other',
    1: '#SFUI_vote_start_timeout',
    2: '#SFUI_vote_surrender',
}

# Русские тексты голосований: 96 ключей SFUI_vote* из resource/csgo_russian.txt (лежит в
# pak01_dir.vpk; в установленной игре распакованной копии нет).
_LOC_CACHE_PATH = os.path.join(_REPO, "cache", "votes_loc.json")
_LOC_VPK_ENTRY = "resource/csgo_russian.txt"
_LOC_CACHE = {}
_LOC_LOCK = threading.Lock()


def _norm_key(k):
    """Ключ в канонический вид: '#SFUI_vote_kick_player_other'."""
    if not k:
        return ""
    k = k.strip()
    if not k.startswith('#'):
        k = '#' + k
    return k


def _clean_loc_value(val):
    return (val.replace('\\n', ' ').replace('\\"', '"')
            .replace("<font color='#ff0000'>", '')
            .replace("<font color='#00ff12'>", '')
            .replace('</font>', ''))


def _loc_parse(txt):
    """Текст локализации (KV) -> {ключ: русская строка} только sfui_vote*."""
    out = {}
    for m in re.finditer(r'"([^"]+)"\s+"((?:[^"\\]|\\.)*)"', txt):
        key, val = m.group(1), m.group(2)
        if not key.lower().startswith('sfui_vote'):
            continue
        out[_norm_key(key)] = _clean_loc_value(val)
    return out


def _loc_read_cache():
    try:
        with open(_LOC_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data:
            return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    return None


def _loc_extract_from_vpk():
    """Достать resource/csgo_russian.txt из pak01_dir.vpk и сохранить срез
    sfui_vote* в cache/votes_loc.json (VPK читается с диска, игра не нужна)."""
    try:
        from functions import gameicons
        from features.bvh.vpk import VPKFile
        game = gameicons.game_dir()
        if not game:
            return None
        vpk_path = os.path.join(game, "game", "csgo", "pak01_dir.vpk")
        if not os.path.isfile(vpk_path):
            return None
        blob = VPKFile(vpk_path).get_file_data(_LOC_VPK_ENTRY)
        if not blob:
            return None
        out = _loc_parse(blob.decode("utf-8-sig", errors="replace"))
        if not out:
            return None
        try:
            os.makedirs(os.path.dirname(_LOC_CACHE_PATH), exist_ok=True)
            tmp = _LOC_CACHE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=0, sort_keys=True)
            os.replace(tmp, _LOC_CACHE_PATH)
        except Exception:
            pass
        return out
    except Exception as e:
        try:
            logutil.debug("[votes] VPK-локализация: %s" % e)
        except Exception:
            pass
        return None


def _loc_load():
    """Словарь русских строк по ключам #SFUI_vote* (читается один раз:
    cache/votes_loc.json, при отсутствии - сборка из pak01_dir.vpk)."""
    if _LOC_CACHE:
        return _LOC_CACHE
    with _LOC_LOCK:
        if _LOC_CACHE:
            return _LOC_CACHE
        out = _loc_read_cache()
        if out is None:
            out = _loc_extract_from_vpk()
        if out:
            _LOC_CACHE.update(out)
    return _LOC_CACHE


def _loc_prefetch():
    """Первый разбор VPK занимает ~2.6 с - греем срез в фоне при старте,
    чтобы первое голосование не ждало. Кэш уже есть - ничего не делаем."""
    try:
        if _loc_read_cache() is not None:
            return
        threading.Thread(target=_loc_load, name="votes-loc",
                         daemon=True).start()
    except Exception:
        pass


_loc_prefetch()


def vote_text(key):
    """Русский текст вопроса по ключу. Нет перевода - сам ключ без '#'."""
    k = _norm_key(key)
    if not k:
        return ""
    loc = _loc_load()
    val = loc.get(k)
    if val is None:
        # В файле регистр бывает разный (SFUI_Vote_pause_match), сервер
        # присылает свой - ищем без учёта регистра, но только если он один.
        low = k.lower()
        cand = [v for kk, v in loc.items() if kk.lower() == low]
        val = cand[0] if len(cand) == 1 else None
    if val is None:
        return k[1:]
    # {s:s1} - подстановка ника/карты, которой у нас нет. Многоточие честнее
    # пустоты: «Выгнать игрока …?» читается и не врёт про деталь.
    val = re.sub(r'\{s:s1\}', '…', val)
    val = re.sub(r'\s*…\s*', ' …', val)
    val = re.sub(r'[ \t]{2,}', ' ', val).strip()
    if len(val) > 90:
        val = val[:89].rstrip() + '…'
    return val


def _issue_key(issue):
    """Ключ локализации по номеру issue. Нет в таблице - '' (честно)."""
    try:
        return _ISSUE_TEXT.get(int(issue), "")
    except Exception:
        return ""


# --- отрисовка панели ---

QUESTION_WRAP = 46    # символов в строке вопроса (панель не растягивается)


def _wrap_question(text, width=QUESTION_WRAP, max_lines=3):
    """Длинный вопрос - по словам на несколько строк.

    Строка вопроса из локализации доходит до 50+ символов; одной строкой
    панель вышла бы на 400+ px и полезла на середину экрана. Переносим по
    словам, хвост сверх max_lines обрезаем - вопрос остаётся узнаваемым
    («Приостановить матч во время подготовки к раунду?» -> 2 строки).
    """
    text = " ".join((text or "").split())
    if not text:
        return []
    out = []
    cur = ""
    for word in text.split(' '):
        if not cur:
            cur = word
        elif len(cur) + 1 + len(word) <= width:
            cur += ' ' + word
        else:
            out.append(cur)
            cur = word
    if cur:
        out.append(cur)
    if len(out) > max_lines:
        out = out[:max_lines]
        out[-1] = out[-1].rstrip('.,;:!?') + '…'
    return out


def vote_lines(vote):
    """Текстовые строки панели по снимку контроллера.

    Пункт 6 (13.12): убраны строки «Проголосовало: N из M», «Команда: T/CT»
    и «Чужая команда». Счётчики по вариантам говорят сами за себя, а из
    контекста панели (её видят только при вражеском голосовании) понятно,
    что это голоса противника.

    Пункт 7: первой строкой - ЗА ЧТО голосование. Текст берётся из
    таблицы типов (см. _ISSUE_TEXT): m_iActiveIssueIndex -> ключ локализации ->
    русский текст. Длинный вопрос переносится по словам, чтобы панель не
    растягивалась. Неизвестный тип -> строки нет: выдумывать вопрос нельзя.
    """
    lines = []
    if not vote:
        return lines
    q = (vote.get("question") or "").strip()
    if q:
        lines.extend(_wrap_question(q))
    counts = list(vote.get("counts") or [])
    counts += [0] * (5 - len(counts))
    if vote.get("yes_no", True):
        lines.append("За: {}    Против: {}".format(counts[0], counts[1]))
    else:
        for i, c in enumerate(counts):
            if c:
                lines.append("Вариант {}: {}".format(i + 1, c))
    return lines


def render_vote_block(
    pme,
    vote,
    enabled=True,
    screen_size=None,
    pos_x_pct=None,
    pos_y_pct=None,
    font_size=16,
    bg_opacity=92,
    text_opacity=100,
    always=False,     # True: панель видна и без активного голосования
):
    """Панель активного голосования (стиль как у списка наблюдателей).
    Пустой снимок / выключено -> ничего не рисуем (кроме always=True:
    тогда панель висит постоянно с заглушкой)."""
    try:
        if not enabled:
            return
        if not vote or not vote_lines(vote):
            if not always:
                return
            lines = ["Нет активных голосований"]
        else:
            lines = vote_lines(vote)
        if not lines:
            return

        # Панель наблюдателей - тот же визуальный язык (рамка, акцент, шрифт).
        from features import spectator as _spec

        sw = sh = 0
        if isinstance(screen_size, (tuple, list)) and len(screen_size) >= 2:
            sw, sh = int(screen_size[0]), int(screen_size[1])
        else:
            try:
                sw, sh = pme.get_screen_size()
            except Exception:
                sw, sh = 1920, 1080

        title = "Голосование"
        cols = _spec._panel_colors(pme, bg_opacity, text_opacity)

        pad_x = 14
        pad_y = 10
        line_height = font_size + 4

        max_chars = max([len(title)] + [len(s) for s in lines])
        # Ширина по реальным метрикам шрифта, а не «8 px на символ»: кириллица шире, и заглушка «Нет
        # активных голосований» упиралась в правую рамку (обрезки не было, но выглядело как упор в…
        try:
            from functions.textrender import text_width as _tw
            text_w = max([_tw(title, font_size)]
                         + [_tw(s, font_size - 1) for s in lines])
        except Exception:
            text_w = max_chars * 8
        block_w = max(200, pad_x * 2 + int(text_w) + 8)
        block_h = pad_y * 2 + font_size + 6 + len(lines) * line_height

        x, y = _spec.panel_pos(sw, sh, block_w, block_h,
                               pos_x_pct, pos_y_pct,
                               sw - block_w - 24, sh // 2 - block_h // 2)

        pme.draw_rectangle(x, y, block_w, block_h, cols["bg"])
        pme.draw_rectangle_lines(x, y, block_w, block_h, cols["border"],
                                 lineThick=1)
        pme.draw_rectangle(x, y, 3, block_h, cols["accent"])

        from features.esp.fonts import draw_text as _fd
        _fd(title, x + pad_x, y + pad_y, size=font_size, color=cols["title"])
        cy = y + pad_y + font_size + 6
        for s in lines:
            _fd(s, x + pad_x, cy, size=font_size - 1, color=cols["name"])
            cy += line_height
    except Exception:
        pass
