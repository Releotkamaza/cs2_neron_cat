from dataclasses import dataclass
import os
import json


class OffsetError(RuntimeError):
    """Отсутствует оффсет в дампе. Раньше здесь был print + exit(),
    молча убивавший процесс; теперь исключение с внятной причиной."""


@dataclass
class Offset:
    dwViewMatrix: int
    dwLocalPlayerPawn: int
    dwEntityList: int
    dwLocalPlayerController: int
    dwViewAngles: int
    dwGameRules: int
    dwSensitivity_sensitivity: int
    dwSensitivity: int
    ButtonJump: int
    ButtonLeft: int
    ButtonRight: int
    m_pMovementServices: int
    m_flLeftMove: int
    m_hViewEntity: int
    m_hObserverPawn: int
    m_hPlayerPawn: int
    m_iHealth: int
    m_lifeState: int
    m_iTeamNum: int
    m_vOldOrigin: int
    m_vecAbsOrigin: int
    m_pGameSceneNode: int
    m_modelState: int
    m_nodeToWorld: int
    m_sSanitizedPlayerName: int
    m_iIDEntIndex: int
    m_flFlashMaxAlpha: int
    m_fFlags: int
    m_iFOV: int
    m_pCameraServices: int
    m_bIsScoped: int
    m_vecViewOffset: int
    m_entitySpottedState: int
    m_bSpotted: int
    m_bBombPlanted: int
    m_iShotsFired: int
    m_pAimPunchServices: int
    m_predictableBaseAngle: int
    m_bSpottedByMask: int
    m_vecVelocity: int
    m_pObserverServices: int
    m_iObserverMode: int
    m_hObserverTarget: int
    m_bMatchWaitingForResume: int
    m_bGameRestart: int
    m_iDesiredFOV: int
    dwGlobalVars: int = 0
    # C_CSPlayerPawn::m_angEyeAngles - углы взгляда игрока (pitch,yaw,roll).
    # Нужны радару: стрелка направления взгляда.
    m_angEyeAngles: int = 0

    # m_boneArray удалён: кости = m_modelState + 0x80 (BONE_ARRAY_OFF в esp/core.py).
    m_hOriginalController: int = 0
    m_iCompTeammateColor: int = 0

    # Bhop (по образцу VESTA): «стоим на чём-то» и номер игрового тика. m_hGroundEntity - handle
    # сущности под ногами; 0xFFFFFFFF = в воздухе, нужен на склонах/краях, где m_fFlags…
    m_hGroundEntity: int = 0
    m_flSimulationTime: float = 0.0

    # Верхняя граница entity-листа (offsets.json): по ней ограничивается
    # скан оружия на земле (features/glow.py).
    dwGameEntitySystem_highestEntityIndex: int = 0

    # C_CSGameRules::m_gamePhase (client_dll.json): фаза игры для общего
    # пула features/game_state.py (лобби/матч/конец матча).
    m_gamePhase: int = 0

    # C_CSGameRules::m_nRoundStartCount (client_dll.json): растёт на каждый старт раунда - сигнал
    # «раунд начался» для автофокуса CS2.
    m_nRoundStartCount: int = 0

    # ESP: броня и носитель C4.
    m_ArmorValue: int = 0
    dwWeaponC4: int = 0


class Client:
    def __init__(self, prefer_local=True):
        # 1. Локальный дамп output/ (батник регенерит его при каждом запуске)
        if prefer_local and self._try_load_from_file():
            return

        # 2.
        if self._try_load_from_url():
            return

        raise OffsetError(
            "Не удалось загрузить оффсеты ни локально (output/), ни с сервера. "
            "Запусти CS2 и прогони cs2-dumper -f json в папке чита."
        )

    def _try_load_from_url(self):
        # Ленивый импорт: requests нужен только при реальном фоллбеке
        import requests
        try:
            self.offsets = self._get_json_from_url(
                'https://raw.githubusercontent.com/a2x/cs2-dumper/main/output/offsets.json',
                requests, 'offsets.json')
            self.clientdll = self._get_json_from_url(
                'https://raw.githubusercontent.com/a2x/cs2-dumper/main/output/client_dll.json',
                requests, 'client_dll.json')
            self.buttons = self._get_json_from_url(
                'https://raw.githubusercontent.com/a2x/cs2-dumper/main/output/buttons.json',
                requests, 'buttons.json')
            # Сохраняем свежий дамп в output/: иначе схемные модули
            # (noscopedot, fovchanger, glow, triggerbot, grenade_helper...)
            # читают client_dll.json с диска и при отсутствии output/ молча
            # остаются с пустой схемой - точка ноускопа и снятие чёрноты
            # скопа "умирают", хотя основные оффсеты в памяти есть.
            self._persist_url_dump((
                ('offsets.json', self.offsets),
                ('client_dll.json', self.clientdll),
                ('buttons.json', self.buttons),
            ))
            return True
        except Exception as e:
            print(f'[-] Ошибка при получении оффсетов по URL: {e}', flush=True)
            return False

    def _persist_url_dump(self, files):
        """Записать полученный по URL дамп в output/ (атомарно, не роняя
        запуск при ошибке записи)."""
        try:
            base_path = os.path.abspath(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'output'))
            os.makedirs(base_path, exist_ok=True)
            for filename, data in files:
                path = os.path.join(base_path, filename)
                tmp = f"{path}.{os.getpid()}.tmp"
                try:
                    with open(tmp, 'w', encoding='utf-8') as f:
                        json.dump(data, f, indent=4, ensure_ascii=False)
                    os.replace(tmp, path)
                except Exception:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
        except Exception:
            pass

    def _get_json_from_url(self, url, requests, filename="json"):
        # Таймаут обязателен: без него сетевой подвис вешал старт навсегда. raise_for_status + проверка
        # структуры: 404/403/rate-limit отдают JSON с ошибкой, и раньше такой ответ принимался…
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        return _validate_dump(resp.json(), filename)

    def _try_load_from_file(self):
        try:
            # Путь от файла модуля, не от cwd: запуск из другой директории
            # ("python C:\neron_cat\main.py") больше не ломает поиск output/
            base_path = os.path.abspath(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'output'))
            self.offsets = self._load_json_from_file(base_path, 'offsets.json')
            self.clientdll = self._load_json_from_file(base_path, 'client_dll.json')
            self.buttons = self._load_json_from_file(base_path, 'buttons.json')
            return True
        except Exception:
            # Фоллбек на URL молча: это штатная ситуация, когда дамп не снялся
            return False

    def _load_json_from_file(self, base_path, filename):
        with open(os.path.join(base_path, filename), 'r', encoding='utf-8') as f:
            return _validate_dump(json.load(f), filename)

    def offset(self, a):
        return self._get_value_from_dict(self.offsets, ['client.dll', a])

    def get(self, a, b):
        try:
            return self.clientdll["client.dll"]['classes'][a]['fields'][b]
        except (KeyError, TypeError):
            raise OffsetError(
                f"Поле {a}.{b} не найдено в client_dll.json - обнови output/ "
                f"(запусти CS2, потом cs2-dumper -f json в папке чита)"
            )

    def button(self, a):
        return self._get_value_from_dict(self.buttons, ['client.dll', a])

    def _get_value_from_dict(self, data, keys):
        try:
            for key in keys:
                data = data[key]
            return data
        except (KeyError, TypeError):
            raise OffsetError(
                f"Ключ {' -> '.join(keys)} не найден в offsets.json/buttons.json - "
                f"обнови output/"
            )


def _validate_dump(data, filename):
    """Проверить, что JSON-дамп - объект с секцией client.dll.

    Битый/пустой, но валидный JSON (например `{}` от оборванного дампера)
    раньше считался успешной локальной загрузкой - дальше падало без
    фоллбека на URL. client_dll.json дополнительно обязан иметь classes.
    """
    if not isinstance(data, dict):
        raise ValueError(f"{filename}: ожидался JSON-объект")
    root = data.get("client.dll")
    if not isinstance(root, dict):
        raise ValueError(f"{filename}: нет секции client.dll")
    if filename == "client_dll.json" and not isinstance(root.get("classes"), dict):
        raise ValueError(f"{filename}: нет client.dll.classes")
    return data


def _safe_offset(oc: Client, key: str) -> int:
    """Возвращает оффсет или 0, если ключа нет в дампе.
    Нужно для полей, которые могут отсутствовать в актуальных оффсетах,
    но код их ожидает (например, dwSensitivity)."""
    try:
        v = oc.offset(key)
        return 0 if v is None else v
    except OffsetError:
        return 0


def _safe_schema(oc: Client, class_name: str, field: str) -> int:
    """Оффсет поля схемы или 0, если класса/поля нет в дампе."""
    try:
        return oc.get(class_name, field)
    except OffsetError:
        return 0


def get_offsets() -> Offset:
    oc = Client(prefer_local=True)
    return Offset(
        dwViewMatrix=oc.offset("dwViewMatrix"),
        dwLocalPlayerPawn=oc.offset("dwLocalPlayerPawn"),
        dwEntityList=oc.offset("dwEntityList"),
        dwLocalPlayerController=oc.offset("dwLocalPlayerController"),
        dwViewAngles=oc.offset("dwViewAngles"),
        dwGameRules=oc.offset("dwGameRules"),
        dwSensitivity_sensitivity=_safe_offset(oc, "dwSensitivity_sensitivity"),
        dwSensitivity=_safe_offset(oc, "dwSensitivity"),
        ButtonJump=oc.button("jump"),
        ButtonLeft=oc.button("left"),
        ButtonRight=oc.button("right"),
        m_hObserverPawn=oc.get("CCSPlayerController", "m_hObserverPawn"),
        m_hViewEntity=oc.get("CPlayer_CameraServices", "m_hViewEntity"),
        m_hPlayerPawn=oc.get("CCSPlayerController", "m_hPlayerPawn"),
        m_iHealth=oc.get("C_BaseEntity", "m_iHealth"),
        m_lifeState=oc.get("C_BaseEntity", "m_lifeState"),
        m_iTeamNum=oc.get("C_BaseEntity", "m_iTeamNum"),
        m_vOldOrigin=oc.get("C_BasePlayerPawn", "m_vOldOrigin"),
        m_vecAbsOrigin=_safe_schema(oc, "CGameSceneNode", "m_vecAbsOrigin"),
        m_pGameSceneNode=oc.get("C_BaseEntity", "m_pGameSceneNode"),
        m_modelState=oc.get("CSkeletonInstance", "m_modelState"),
        m_nodeToWorld=oc.get("CGameSceneNode", "m_nodeToWorld"),
        m_sSanitizedPlayerName=oc.get("CCSPlayerController", "m_sSanitizedPlayerName"),
        m_iIDEntIndex=oc.get("C_CSPlayerPawn", "m_iIDEntIndex"),
        m_flFlashMaxAlpha=oc.get("C_CSPlayerPawnBase", "m_flFlashMaxAlpha"),
        m_fFlags=oc.get("C_BaseEntity", "m_fFlags"),
        m_iFOV=oc.get("CCSPlayerBase_CameraServices", "m_iFOV"),
        m_pCameraServices=oc.get("C_BasePlayerPawn", "m_pCameraServices"),
        m_bIsScoped=oc.get("C_CSPlayerPawn", "m_bIsScoped"),
        m_vecViewOffset=oc.get("C_BaseModelEntity", "m_vecViewOffset"),
        m_entitySpottedState=oc.get("C_CSPlayerPawn", "m_entitySpottedState"),
        m_bSpotted=oc.get("EntitySpottedState_t", "m_bSpotted"),
        m_bBombPlanted=oc.get("C_CSGameRules", "m_bBombPlanted"),
        m_iShotsFired=oc.get("C_CSPlayerPawn", "m_iShotsFired"),
        m_pAimPunchServices=oc.get("C_CSPlayerPawn", "m_pAimPunchServices"),
        m_predictableBaseAngle=oc.get("CCSPlayer_AimPunchServices", "m_predictableBaseAngle"),
        m_bSpottedByMask=oc.get("EntitySpottedState_t", "m_bSpottedByMask"),
        m_vecVelocity=oc.get("C_BaseEntity", "m_vecVelocity"),
        m_pMovementServices=oc.get("C_BasePlayerPawn", "m_pMovementServices"),
        m_flLeftMove=oc.get("CPlayer_MovementServices", "m_flLeftMove"),
        m_pObserverServices=oc.get("C_BasePlayerPawn", "m_pObserverServices"),
        m_iObserverMode=oc.get("CPlayer_ObserverServices", "m_iObserverMode"),
        m_hObserverTarget=oc.get("CPlayer_ObserverServices", "m_hObserverTarget"),
        m_bMatchWaitingForResume=oc.get("C_CSGameRules", "m_bMatchWaitingForResume"),
        m_bGameRestart=oc.get("C_CSGameRules", "m_bGameRestart"),
        m_iDesiredFOV=oc.get("CBasePlayerController", "m_iDesiredFOV"),
        dwGlobalVars=_safe_offset(oc, "dwGlobalVars"),
        m_angEyeAngles=_safe_schema(oc, "C_CSPlayerPawn", "m_angEyeAngles"),
        m_hOriginalController=_safe_schema(oc, "C_CSPlayerPawnBase", "m_hOriginalController"),
        m_iCompTeammateColor=_safe_schema(oc, "CCSPlayerController", "m_iCompTeammateColor"),
        m_hGroundEntity=_safe_schema(oc, "C_BaseEntity", "m_hGroundEntity"),
        m_flSimulationTime=_safe_schema(oc, "C_BaseEntity", "m_flSimulationTime"),
        dwGameEntitySystem_highestEntityIndex=_safe_offset(
            oc, "dwGameEntitySystem_highestEntityIndex"),
        m_gamePhase=_safe_schema(oc, "C_CSGameRules", "m_gamePhase"),
        m_nRoundStartCount=_safe_schema(oc, "C_CSGameRules", "m_nRoundStartCount"),
        m_ArmorValue=_safe_schema(oc, "C_CSPlayerPawn", "m_ArmorValue"),
        dwWeaponC4=_safe_offset(oc, "dwWeaponC4"),
    )