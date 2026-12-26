"""Coordinateur : lecture du routeur, calculs et logique de pilotage.

Toute la logique tient ici :
- lecture des mesures (chaque cycle), du système (chaque minute), de la configuration
  et du planning (toutes les 5 minutes, et dès qu'on le demande) ;
- puissance routée (mesurée par un compteur dédié, sinon estimée), énergies du jour ;
- température du ballon, détection du thermostat, « ballon chaud » ;
- modes autonomes (Arrêt, Solaire seul, Solaire + garantie, Marche forcée) ;
- pilotage externe générique (prise de main qui expire au bout de 30 min) ;
- sécurité thermique.
Les seules commandes envoyées au routeur sont des forçages temporaires de 30 min,
décomptés par le routeur lui-même : si Home Assistant s'arrête, le routeur reprend
seul son planning au plus tard 30 min après.
"""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, time, timedelta
import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import hygiene as H
from . import parsers as P
from .api import F1atbClient, F1atbError, RouterConfig
from .const import (
    ALL_MODES,
    CONF_ACTION,
    CONF_ALLOW_EXTERNAL,
    CONF_DEADLINE,
    CONF_DECLARED_POWER,
    CONF_FORCE_API,
    CONF_GRID_ENTITY,
    CONF_HC_END,
    CONF_HC_ENTITY,
    CONF_HC_START,
    CONF_HOT_ENERGY,
    CONF_HOT_METHOD,
    CONF_HYGIENE,
    CONF_HYGIENE_MIN,
    CONF_HYSTERESIS,
    CONF_MAX_MANUAL_MIN,
    CONF_METER_ENTITY,
    CONF_MIXER,
    CONF_POWER_SOURCE,
    CONF_PROBE_POSITION,
    CONF_SAFETY_TEMP,
    CONF_SCAN_INTERVAL,
    CONF_SOLAR_TARGET,
    CONF_TARGET_TEMP,
    CONF_TEMP_CHANNEL,
    CONF_TEMP_ENTITY,
    CONF_TEMP_SOURCE,
    CONF_THERMOSTAT_MAX,
    CONF_VOLUME,
    DEFAULT_DEADLINE,
    DEFAULT_DECLARED_POWER,
    DEFAULT_HC_END,
    DEFAULT_HC_START,
    DEFAULT_HOT_ENERGY,
    DEFAULT_HYSTERESIS,
    DEFAULT_MAX_MANUAL_MIN,
    DEFAULT_SAFETY_TEMP,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TARGET_TEMP,
    DOMAIN,
    EVENT_EXTERNAL_EXPIRED,
    EVENT_HYGIENE_MISSED,
    EVENT_TARGET_MISSED,
    EVENT_THERMOSTAT,
    EXTERNAL_KEYS,
    EXTERNAL_TIMEOUT_S,
    FORCE_CHUNK_MIN,
    FORCE_RENEW_BELOW_MIN,
    MODE_EXTERNAL,
    MODE_FORCED,
    MODE_GUARANTEE,
    MODE_OFF,
    MODE_SOLAR,
    STORAGE_VERSION,
    THERMO_HOLD_S,
    THERMO_JUMP_RATIO,
    THERMO_METER_RATIO,
    THERMO_OPEN_MIN,
    USER_MODES,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_EVERY_S = 300
SYSTEM_EVERY_S = 60
SAVE_EVERY_S = 300


def _opt(entry: ConfigEntry, key: str, default: Any = None) -> Any:
    if key in entry.options:
        return entry.options[key]
    return entry.data.get(key, default)


def _parse_time(value: Any, default: str) -> time:
    for raw in (value, default):
        try:
            parts = [int(x) for x in str(raw).split(":")[:2]]
            return time(parts[0], parts[1])
        except (TypeError, ValueError, IndexError):
            continue
    return time(0, 0)


def _in_window(now: time, start: time, end: time) -> bool:
    if start == end:
        return False
    if start < end:
        return start <= now < end
    return now >= start or now < end


# Notifications d'hygiène : absence en cours ou finie, sonde muette, minimum manqué, cible impossible
HYGIENE_NOTIFICATIONS = ("absence", "probe", "missed", "unreachable")


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}")


def _hygiene_notification(kind: str, entry_id: str) -> str:
    return f"{DOMAIN}_hygiene_{kind}_{entry_id}"


def _calibration_notification(entry_id: str) -> str:
    return f"{DOMAIN}_calibration_{entry_id}"


async def async_clean_up(hass: HomeAssistant, entry_id: str) -> None:
    """Routeur supprimé de Home Assistant : rien de lui ne reste (v1.2.4)."""
    await _store(hass, entry_id).async_remove()
    for issue in ("untested_firmware", "hygiene_planning"):
        ir.async_delete_issue(hass, DOMAIN, f"{issue}_{entry_id}")
    for kind in HYGIENE_NOTIFICATIONS:
        persistent_notification.async_dismiss(hass, _hygiene_notification(kind, entry_id))
    persistent_notification.async_dismiss(hass, _calibration_notification(entry_id))


class F1atbCoordinator(DataUpdateCoordinator[dict]):
    """Un coordinateur par routeur."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: F1atbClient) -> None:
        scan = int(_opt(entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=max(2, scan)),
        )
        self.entry = entry
        self.client = client
        self.config: RouterConfig | None = None
        self.system: dict = {}
        self.read_only = False
        self.read_only_reason: str | None = None
        self.action_index: int = int(entry.data.get(CONF_ACTION, 0))

        self._store: Store = _store(hass, entry.entry_id)
        self.state: dict[str, Any] = {}
        self._last_config_at: datetime | None = None
        self._last_system_at: datetime | None = None
        self._last_save_at: datetime | None = None
        self._last_sample: tuple[datetime, float] | None = None
        self._net_history: deque[tuple[datetime, float | None, int | None]] = deque(maxlen=6)
        self._meter_low_since: datetime | None = None
        self._commanded: str | None = None  # "on" / "off" / None : forçage posé par nous
        self._deadline_done_for: str | None = None
        self.calibrating = False
        self.last_error: str | None = None
        self.hyg = H.HygieneTracker()
        self._probe_alert: str | None = None

    # ------------------------------------------------------------------ stockage
    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        defaults = {
            "mode": None,
            "prev_mode": MODE_GUARANTEE,
            "manual_until": None,
            "target_temp": float(_opt(self.entry, CONF_TARGET_TEMP, DEFAULT_TARGET_TEMP)),
            "power_w": float(self.entry.data.get(CONF_DECLARED_POWER) or DEFAULT_DECLARED_POWER),
            "power_origin": "declared",
            "energy_total_kwh": 0.0,
            "energy_today_kwh": 0.0,
            "grid_today_kwh": 0.0,
            "day": dt_util.now().date().isoformat(),
            "hot_day": None,
            "thermostat_open": False,
            "boost": None,
            "external": None,
            "control_enabled": True,
            "commanded": None,
        }
        defaults.update(stored)
        self.hyg = H.HygieneTracker.load(defaults.pop("hygiene", None))
        self.state = defaults
        self._restore_command(known="commanded" in stored)

    def _restore_command(self, known: bool) -> None:
        """v1.2.5 : après un redémarrage, reprend le forçage posé par nous et encore décompté par le routeur.

        Sans lui, un arrêt forcé restait actif jusqu'à 30 min après le retour au mode solaire.
        `known` : faux au premier démarrage après une version qui ne l'enregistrait pas ; un
        arrêt demandé par le mode ou par un pilote est alors tenu pour le nôtre."""
        cmd = self.state.get("commanded")
        if known:
            if cmd and dt_util.utcnow().timestamp() < float(cmd.get("until_ts") or 0):
                self._commanded = cmd.get("what")
            else:
                self.state["commanded"] = None
        elif MODE_OFF in (self.state.get("mode"), (self.state.get("external") or {}).get("mode")):
            self._commanded = "off"

    async def _async_mark_command(self, what: str | None) -> None:
        """Retient, même après un redémarrage, le forçage posé par nous (None : plus aucun)."""
        self._commanded = what
        self.state["commanded"] = (
            {"what": what, "until_ts": dt_util.utcnow().timestamp() + FORCE_CHUNK_MIN * 60} if what else None
        )
        await self.async_save()

    async def async_save(self) -> None:
        self._last_save_at = dt_util.utcnow()
        await self._store.async_save({**self.state, "hygiene": self.hyg.dump()})

    # ------------------------------------------------------------------ propriétés
    @property
    def power_source(self) -> str:
        return self.entry.data.get(CONF_POWER_SOURCE, "declared")

    @property
    def hot_method(self) -> str:
        method = self.entry.data.get(CONF_HOT_METHOD)
        if method:
            return method
        return "temperature" if self.entry.data.get(CONF_TEMP_SOURCE, "none") != "none" else "thermostat"

    @property
    def ballon_power_w(self) -> float:
        return float(self.state.get("power_w") or DEFAULT_DECLARED_POWER)

    @property
    def safety_temp(self) -> float:
        return float(_opt(self.entry, CONF_SAFETY_TEMP, DEFAULT_SAFETY_TEMP))

    @property
    def has_probe(self) -> bool:
        return self.entry.data.get(CONF_TEMP_SOURCE, "none") != "none"

    @property
    def hygiene_enabled(self) -> bool:
        """Suivi de l'hygiène : activé par défaut dès qu'une sonde existe."""
        return self.has_probe and bool(_opt(self.entry, CONF_HYGIENE, True))

    @property
    def hygiene_min(self) -> float:
        val = float(_opt(self.entry, CONF_HYGIENE_MIN, H.DEFAULT_MIN_C) or H.DEFAULT_MIN_C)
        return min(H.MAX_MIN_C, max(H.MIN_MIN_C, val))

    @property
    def hysteresis(self) -> float:
        return float(_opt(self.entry, CONF_HYSTERESIS, DEFAULT_HYSTERESIS))

    @property
    def mixer(self) -> bool:
        return bool(_opt(self.entry, CONF_MIXER, False))

    @property
    def thermostat_max(self) -> float | None:
        val = _opt(self.entry, CONF_THERMOSTAT_MAX)
        return float(val) if val else None

    @property
    def volume_l(self) -> float | None:
        val = _opt(self.entry, CONF_VOLUME)
        return float(val) if val else None

    @property
    def solar_target(self) -> float:
        """H9 : 55 °C sans mitigeur ; avec mitigeur, ce qui est réglé ; toujours 3 °C sous la
        sécurité et sous le thermostat."""
        val = float(_opt(self.entry, CONF_SOLAR_TARGET, H.DEFAULT_SOLAR_TARGET) or H.DEFAULT_SOLAR_TARGET)
        if not self.mixer:
            val = min(val, H.MAX_SOLAR_NO_MIXER)
        limit = self.safety_temp - H.THERMOSTAT_MARGIN
        if self.thermostat_max:
            limit = min(limit, self.thermostat_max - H.THERMOSTAT_MARGIN)
        return min(val, limit)

    @property
    def action_config(self) -> P.ActionConfig | None:
        if not self.config:
            return None
        for a in self.config.actions:
            if a.index == self.action_index:
                return a
        return None

    @property
    def external(self) -> dict | None:
        ext = self.state.get("external")
        if not ext:
            return None
        if dt_util.utcnow().timestamp() >= float(ext.get("expires_ts", 0)):
            return None
        return ext

    @property
    def control_enabled(self) -> bool:
        """« Piloter le routeur » (True) ou « Affichage seulement » (False)."""
        return bool(self.state.get("control_enabled", True))

    def _require_control(self) -> None:
        if not self.control_enabled:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="control_disabled")

    @property
    def user_mode(self) -> str:
        mode = self.state.get("mode")
        return mode if mode in USER_MODES else self._default_mode()

    @property
    def effective_mode(self) -> str:
        ext = self.external
        if ext and "mode" in ext.get("keys", []):
            return MODE_EXTERNAL
        return self.user_mode

    @property
    def target_temp(self) -> float:
        ext = self.external
        if ext and "target_temperature" in ext.get("keys", []) and ext.get("target_temperature") is not None:
            return float(ext["target_temperature"])
        return float(self.state.get("target_temp") or DEFAULT_TARGET_TEMP)

    def _default_mode(self) -> str:
        """« Solaire seul » si le planning fait déjà un rattrapage (plage ON), sinon garantie."""
        act = self.action_config
        if act and any(s.kind == "on" for s in act.slots):
            return MODE_SOLAR
        return MODE_GUARANTEE

    # ------------------------------------------------------------------ cycle
    async def _async_update_data(self) -> dict:
        now = dt_util.utcnow()
        try:
            if self.config is None or self._due(self._last_config_at, CONFIG_EVERY_S, now):
                await self._async_read_config()
            live = await self.client.async_get_live()
            if self._due(self._last_system_at, SYSTEM_EVERY_S, now):
                try:
                    self.system = await self.client.async_get_system()
                except F1atbError as err:
                    _LOGGER.debug("Système illisible : %s", err)
                self._last_system_at = now
        except F1atbError as err:
            self._last_sample = None
            raise UpdateFailed(str(err)) from err

        data = self._compute(live)
        try:
            await self._async_control(data)
        except F1atbError as err:
            self.last_error = str(err)
            _LOGGER.warning("Commande de forçage refusée par le routeur : %s", err)
        data["hygiene"]["state"] = self._hygiene_state(data)
        data["status"], data["status_info"] = self._status(data)
        if self._due(self._last_save_at, SAVE_EVERY_S, now):
            await self.async_save()
        return data

    @staticmethod
    def _due(last: datetime | None, every: int, now: datetime) -> bool:
        return last is None or (now - last).total_seconds() >= every

    async def async_refresh_config(self) -> None:
        self._last_config_at = None
        await self.async_request_refresh()

    async def _async_read_config(self) -> None:
        forced = _opt(self.entry, CONF_FORCE_API, "auto")
        if forced in (P.FW_JSON, P.FW_TEXT) and self.client.firmware is None:
            self.client.firmware = P.FirmwareInfo(forced, "?")
        if self.client.firmware is None:
            await self.client.async_detect()
        self.config = await self.client.async_get_config()
        self._last_config_at = dt_util.utcnow()
        fw = self.config.firmware
        manual = forced in (P.FW_JSON, P.FW_TEXT)
        if not fw.tested and not manual:
            self.read_only = True
            self.read_only_reason = f"firmware {fw.version}"
            ir.async_create_issue(
                self.hass, DOMAIN, f"untested_firmware_{self.entry.entry_id}",
                is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key="untested_firmware",
                translation_placeholders={"name": self.config.name, "version": fw.version},
            )
        else:
            self.read_only = False
            self.read_only_reason = None
            ir.async_delete_issue(self.hass, DOMAIN, f"untested_firmware_{self.entry.entry_id}")
        self._check_planning()

    # ------------------------------------------------------------------ calculs
    def _state_float(self, entity_id: str | None) -> float | None:
        if not entity_id:
            return None
        st = self.hass.states.get(entity_id)
        if st is None or st.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return None
        try:
            val = float(st.state)
        except ValueError:
            return None
        unit = str(st.attributes.get("unit_of_measurement") or "")
        if unit == "kW":
            val *= 1000
        return val

    def _compute(self, live: dict) -> dict:
        now = dt_util.now()
        today = now.date().isoformat()
        if self.state.get("day") != today:
            self.state.update(day=today, energy_today_kwh=0.0, grid_today_kwh=0.0)
            self.state["thermostat_open"] = False
            self._deadline_done_for = None

        act_live = (live.get("actions") or {}).get(self.action_index) or {}
        act_cfg = self.action_config
        opening = act_live.get("opening")
        force_min = int(act_live.get("force_min") or 0)
        on_off = bool(act_cfg and act_cfg.on_off)

        # -- température du ballon
        temp = None
        src = self.entry.data.get(CONF_TEMP_SOURCE, "none")
        if src == "router":
            ch = int(self.entry.data.get(CONF_TEMP_CHANNEL, 0))
            temps = live.get("temperatures") or []
            temp = temps[ch] if ch < len(temps) else None
        elif src == "entity":
            temp = self._state_float(self.entry.data.get(CONF_TEMP_ENTITY))

        # -- réseau (pour la calibration et la détection du thermostat)
        grid_net = self._state_float(_opt(self.entry, CONF_GRID_ENTITY))
        if grid_net is None:
            grid_net = live.get("grid_net_w")

        # -- puissance routée : mesurée (compteur dédié) ou estimée
        meter = None
        if self.power_source == "meter":
            meter = self._state_float(self.entry.data.get(CONF_METER_ENTITY))
            if meter is not None and (opening or 0) >= 95 and meter > 100:
                learned = max(meter, self.ballon_power_w * 0.9) if self.state.get("power_origin") == "meter" else meter
                self.state["power_w"] = round(learned)
                self.state["power_origin"] = "meter"
        self._detect_thermostat(now, opening, grid_net, meter)
        if meter is not None:
            routed = max(0.0, meter)
            measured = True
        else:
            measured = False
            if opening is None:
                routed = 0.0
            elif self.state.get("thermostat_open"):
                routed = 0.0
            elif on_off:
                routed = self.ballon_power_w if opening > 0 else 0.0
            else:
                routed = self.ballon_power_w * max(0, min(100, opening)) / 100

        # -- créneau du planning en cours
        slot = None
        if act_cfg:
            slot = P.slot_at(act_cfg.slots, now.hour * 60 + now.minute)

        # -- énergies (méthode des trapèzes)
        ts = dt_util.utcnow()
        if self._last_sample is not None:
            t0, p0 = self._last_sample
            dt_h = (ts - t0).total_seconds() / 3600
            if 0 < dt_h < 0.1:
                kwh = (p0 + routed) / 2 * dt_h / 1000
                self.state["energy_total_kwh"] = float(self.state.get("energy_total_kwh") or 0) + kwh
                self.state["energy_today_kwh"] = float(self.state.get("energy_today_kwh") or 0) + kwh
                grid_part = force_min > 0 or (slot is not None and slot.kind == "on")
                if grid_part:
                    self.state["grid_today_kwh"] = float(self.state.get("grid_today_kwh") or 0) + kwh
        self._last_sample = (ts, routed)

        # -- hygiène (H2, H4, H7), « ballon chaud » mémorisé (H8), cible solaire (H9)
        heating_full = self._commanded == "on" and (opening or 0) >= 95 and not self.state.get("thermostat_open")
        frozen = self.has_probe and self.hyg.frozen(ts, heating_full, temp)
        probe = None if frozen else temp
        hyg = self._hygiene_track(now, ts, probe, frozen)
        if self.hot_method == "temperature":
            reached_raw = probe is not None and probe >= self.target_temp
            self.hyg.latched = H.hot_latch(probe, self.target_temp, self.hysteresis, self.hyg.latched, hyg["due"])
            reached = self.hyg.latched
        else:
            reached = reached_raw = self._is_hot(temp)
        self.hyg.solar_stopped = (
            H.solar_stop(probe, self.solar_target, self.hysteresis, self.hyg.solar_stopped) if self.has_probe else False
        )
        if reached and self.state.get("hot_day") != today:
            self.state["hot_day"] = today

        ext = self.external
        if self.state.get("external") and ext is None:
            expired = self.state["external"]
            self.state["external"] = None
            self.hass.bus.async_fire(
                EVENT_EXTERNAL_EXPIRED,
                {"device_id": self.device_id, "controller": expired.get("controller")},
            )
            _LOGGER.info("Pilotage externe par %s expiré : retour au mode %s", expired.get("controller"), self.user_mode)

        return {
            "connected": True,
            "firmware": self.config.firmware.version if self.config else None,
            "firmware_api": self.config.firmware.api if self.config else None,
            "router_name": self.config.name if self.config else None,
            "tariff": live.get("tariff"),
            "temperatures": live.get("temperatures"),
            "temp_names": self.config.temp_names if self.config else [],
            "water_temperature": temp,
            "opening": opening,
            "force_min": force_min,
            "on_off": on_off,
            "is_triac": bool(act_cfg and act_cfg.is_triac),
            "routed_power_w": round(routed, 1),
            "routed_measured": measured,
            "grid_net_w": grid_net,
            "slot": slot.as_dict() if slot else None,
            "slots": [s.as_dict() for s in act_cfg.slots] if act_cfg else [],
            "action_title": act_cfg.title if act_cfg else None,
            "action_mode": act_cfg.mode if act_cfg else None,
            "force_opening": act_cfg.force_opening if act_cfg else None,
            "reached": reached,
            "reached_raw": reached_raw,
            "probe": probe,
            "hygiene": hyg,
            "solar_stopped": self.hyg.solar_stopped,
            "thermostat_open": bool(self.state.get("thermostat_open")),
            "external": ext,
            "system": self.system,
            "desired": None,
            "reason": None,
            "boost_active": False,
        }

    def _detect_thermostat(self, now: datetime, opening: int | None, grid_net: float | None, meter: float | None) -> None:
        """Coupure du thermostat : compteur dédié à ~0 W, ou saut d'injection au compteur
        de l'ordre de la puissance du ballon alors que la sortie reste ouverte."""
        was = bool(self.state.get("thermostat_open"))
        is_open = was
        if meter is not None:
            if (opening or 0) >= THERMO_OPEN_MIN and meter < self.ballon_power_w * THERMO_METER_RATIO:
                self._meter_low_since = self._meter_low_since or now
                if (now - self._meter_low_since).total_seconds() >= THERMO_HOLD_S:
                    is_open = True
            else:
                self._meter_low_since = None
                if (opening or 0) >= THERMO_OPEN_MIN and meter >= self.ballon_power_w * 0.5:
                    is_open = False
        else:
            self._net_history.append((now, grid_net, opening))
            pts = [p for p in self._net_history if p[1] is not None and p[2] is not None]
            if len(pts) >= 3:
                (_, n0, o0), (_, n1, o1), (_, n2, o2) = pts[-3], pts[-2], pts[-1]
                jump = self.ballon_power_w * THERMO_JUMP_RATIO
                steady = min(o0, o1, o2) >= THERMO_OPEN_MIN
                if steady and (n0 - n2) >= jump:
                    is_open = True  # la consommation chute d'un coup, sortie toujours ouverte
                elif steady and (n2 - n0) >= jump:
                    is_open = False  # le thermostat se referme
                elif o0 < 30 and min(o1, o2) >= THERMO_OPEN_MIN:
                    # Mise en marche : la consommation doit monter d'au moins la moitié
                    # de la puissance du ballon, sinon le thermostat est déjà coupé
                    is_open = (n2 - n0) < self.ballon_power_w * 0.5
        if is_open != was:
            self.state["thermostat_open"] = is_open
            if is_open:
                self.hass.bus.async_fire(EVENT_THERMOSTAT, {"device_id": self.device_id})

    def _is_hot(self, temp: float | None) -> bool:
        method = self.hot_method
        if method == "temperature":
            return temp is not None and temp >= self.target_temp
        if method == "energy":
            return float(self.state.get("energy_today_kwh") or 0) >= float(
                self.entry.data.get(CONF_HOT_ENERGY, DEFAULT_HOT_ENERGY)
            )
        return bool(self.state.get("thermostat_open")) or self.state.get("hot_day") == dt_util.now().date().isoformat()

    def _needs_heat(self, temp: float | None) -> bool:
        """Faut-il chauffer ? (avec hystérésis en mode température)."""
        if self.hot_method == "temperature":
            if temp is None:
                return False  # sonde absente, muette ou figée : pas de rattrapage (sécurité)
            hyst = self.hysteresis
            boost = self.state.get("boost")
            limit = self.target_temp if boost else self.target_temp - hyst
            return temp < limit
        return not self._is_hot(temp)

    # ------------------------------------------------------------------ pilotage
    def _offpeak(self, now: datetime) -> bool:
        """Fenêtre de rattrapage : heures creuses ET entre leur début et l'heure limite.

        Avec une entité « heures creuses » qui reste active tout le week-end, le
        rattrapage ne démarre donc pas en pleine journée avant le soleil."""
        start = _parse_time(_opt(self.entry, CONF_HC_START), DEFAULT_HC_START)
        end = _parse_time(_opt(self.entry, CONF_HC_END), DEFAULT_HC_END)
        deadline = _parse_time(_opt(self.entry, CONF_DEADLINE), DEFAULT_DEADLINE)
        ent = _opt(self.entry, CONF_HC_ENTITY)
        if ent:
            st = self.hass.states.get(ent)
            if st is None or st.state != STATE_ON:
                return False
            return _in_window(now.time(), start, deadline) if start != deadline else True
        return _in_window(now.time(), start, end) and (
            _in_window(now.time(), start, deadline) if start != deadline else True
        )

    def _desired(self, data: dict) -> tuple[str | None, str]:
        """Forçage voulu (« on », « off » ou None = laisser le planning) et sa raison."""
        now = dt_util.now()
        temp = data.get("water_temperature")
        probe = data.get("probe")
        mode = self.effective_mode
        ext = self.external
        sub_mode = (ext or {}).get("mode") if mode == MODE_EXTERNAL else mode

        # Fin d'une marche forcée manuelle
        until = self.state.get("manual_until")
        if self.user_mode == MODE_FORCED and until and now.timestamp() >= float(until):
            self.state["mode"] = self.state.get("prev_mode") or self._default_mode()
            self.state["manual_until"] = None
            if mode != MODE_EXTERNAL:
                sub_mode = self.state["mode"]

        boost = self._update_boost(now, temp, data)
        hyg_heat = self._hygiene_heat(now, data)
        user_off = self.user_mode == MODE_OFF
        heat_now = boost and (self.state.get("boost") or {}).get("kind") == "heat_now"
        hyg = data.get("hygiene") or {}

        desired: str | None = None
        reason = sub_mode or MODE_SOLAR
        if sub_mode == MODE_OFF:
            # H3 : l'hygiène en heures creuses et « Chauffer maintenant » passent avant un arrêt
            # externe, jamais avant le choix « Arrêt » de l'utilisateur
            if hyg_heat and not user_off:
                desired, reason = "on", hyg_heat
            elif heat_now and not user_off:
                desired, reason = "on", "boost"
            elif mode == MODE_EXTERNAL and not user_off and hyg.get("enabled") and not hyg.get("known"):
                desired, reason = None, "probe_unknown"  # H4 : arrêt externe levé, le planning agit
            else:
                desired, reason = "off", "off"
        elif sub_mode == MODE_FORCED:
            desired, reason = "on", "forced"
        elif boost:
            desired, reason = "on", "boost"
        elif hyg_heat:
            desired, reason = "on", hyg_heat
        elif sub_mode == MODE_GUARANTEE and self._offpeak(now) and self._needs_heat(probe):
            self.state["boost"] = {"kind": "auto", "started": now.timestamp()}
            desired, reason = "on", "boost"

        # Échéance de garantie : prévenir si le ballon n'est pas chaud
        if sub_mode == MODE_GUARANTEE:
            deadline = _parse_time(_opt(self.entry, CONF_DEADLINE), DEFAULT_DEADLINE)
            today = now.date().isoformat()
            if (
                self._deadline_done_for != today
                and now.time() >= deadline
                and (now - timedelta(minutes=10)).time() < deadline
            ):
                self._deadline_done_for = today
                if not data.get("reached"):
                    self.hass.bus.async_fire(
                        EVENT_TARGET_MISSED,
                        {"device_id": self.device_id, "temperature": temp, "target": self.target_temp},
                    )

        # H9 : cible solaire atteinte, le surplus n'est plus envoyé au ballon (plages de routage seulement)
        if (
            desired is None
            and reason != "probe_unknown"
            and data.get("solar_stopped")
            and (data.get("slot") or {}).get("kind") == "route"
        ):
            desired, reason = "off", "solar_target"

        if reason == "hygiene" and self.hyg.catchup_start is None:
            self.hyg.catchup_start = [dt_util.utcnow().isoformat(), probe]

        # Sécurité thermique : jamais de marche forcée au-delà de la température de sécurité
        if desired == "on" and temp is not None and temp >= self.safety_temp:
            desired, reason = None, "safety"
            self.state["boost"] = None
        return desired, reason

    def _update_boost(self, now: datetime, temp: float | None, data: dict) -> bool:
        boost = self.state.get("boost")
        if not boost:
            return False
        done = False
        kind = boost.get("kind")
        if kind == "auto":
            if not self._offpeak(now) or not self._needs_heat(data.get("probe")) or self.effective_mode not in (
                MODE_GUARANTEE, MODE_EXTERNAL
            ):
                done = True
        else:
            if boost.get("until_ts") and now.timestamp() >= float(boost["until_ts"]):
                done = True
            if boost.get("until_temperature") is not None and temp is not None and temp >= float(boost["until_temperature"]):
                done = True
            if boost.get("energy_kwh") is not None:
                start_e = float(boost.get("start_energy", 0))
                if float(self.state.get("energy_total_kwh") or 0) - start_e >= float(boost["energy_kwh"]):
                    done = True
            # Chauffe demandée : toujours jusqu'à la vraie cible, sans hystérésis (H8)
            hot = data.get("reached_raw", data.get("reached"))
            if kind == "heat_now":
                hyg = data.get("hygiene") or {}
                if hot and not hyg.get("due") and not self.hyg.absence_due:
                    done = True
            elif boost.get("until_hot") and hot:
                done = True
        if done:
            self.state["boost"] = None
            return False
        return True

    def _ours(self, force: int) -> bool:
        """Le forçage en cours dans le routeur va dans le sens de notre dernier ordre."""
        return force > 0 if self._commanded == "on" else force < 0

    async def _async_control(self, data: dict) -> None:
        if not self.control_enabled:
            # Affichage seulement : on lève une seule fois un forçage posé par nous, puis plus rien
            force = int(data.get("force_min") or 0)
            if self._commanded is not None:
                if self._ours(force) and self.action_config:
                    await self.client.async_force(self.action_index, 0, force)
                await self._async_mark_command(None)
            data["desired"], data["reason"] = None, "display_only"
            return
        if self.read_only or self.calibrating or not self.action_config:
            data["desired"], data["reason"] = None, "read_only" if self.read_only else "idle"
            return
        desired, reason = self._desired(data)
        data["desired"], data["reason"] = desired, reason
        data["boost_active"] = reason in ("boost", "hygiene", "absence")
        force = int(data.get("force_min") or 0)
        idx = self.action_index
        if desired == "on":
            if force < FORCE_RENEW_BELOW_MIN:  # rien, presque fini, ou arrêt forcé à remplacer
                await self.client.async_force(idx, FORCE_CHUNK_MIN, force)
                await self._async_mark_command("on")
        elif desired == "off":
            if force > -FORCE_RENEW_BELOW_MIN:
                await self.client.async_force(idx, -FORCE_CHUNK_MIN, force)
                await self._async_mark_command("off")
        elif self._commanded is not None:
            if self._ours(force):
                await self.client.async_force(idx, 0, force)
            await self._async_mark_command(None)

    def _status(self, data: dict) -> tuple[str, dict]:
        """État lisible par la carte et les automatisations (capteur « status »)."""
        now = dt_util.now()
        ext = data.get("external")
        slot = data.get("slot") or {}
        force = int(data.get("force_min") or 0)
        power = float(data.get("routed_power_w") or 0)
        reason = data.get("reason")
        info: dict[str, Any] = {
            "power_w": round(power),
            "temperature": data.get("water_temperature"),
            "target": self.target_temp,
            "controller": (ext or {}).get("controller"),
            "reason": (ext or {}).get("reason"),
            "slot_kind": slot.get("kind"),
            "slot_end": slot.get("end"),
            "force_min": force,
            "until": None,
        }
        if ext:
            info["until"] = datetime.fromtimestamp(float(ext["expires_ts"]), tz=dt_util.UTC).isoformat()
        # Affichage seulement / lecture seule : on décrit quand même ce que fait le routeur
        info["display_only"] = not self.control_enabled
        info["read_only"] = self.read_only
        info["hygiene"] = (data.get("hygiene") or {}).get("state")
        if reason == "safety":
            return "safety", info
        if reason in ("hygiene", "absence"):
            return "hygiene", info
        if reason == "solar_target":
            return "solar_target", info
        if ext and data.get("desired") == "off":
            return "blocked", info
        if reason == "boost":
            return "boost", info
        if reason == "forced" or (force > 0 and data.get("desired") is None):
            until = self.state.get("manual_until")
            if reason == "forced" and until and self.effective_mode != MODE_EXTERNAL:
                info["until"] = datetime.fromtimestamp(float(until), tz=dt_util.UTC).isoformat()
            elif force > 0:
                info["until"] = (now + timedelta(minutes=force)).isoformat()
            return "forced", info
        if data.get("desired") == "off" or force < 0:
            return "off", info
        if slot.get("kind") == "on" and power > 0:
            return "on_slot", info
        if power > 0:
            return "solar", info
        if data.get("reached"):
            return "hot", info
        if slot.get("kind") == "route":
            return "waiting_surplus", info
        return "idle", info

    # ------------------------------------------------------------------ hygiène
    def _deadline_time(self) -> time:
        return _parse_time(_opt(self.entry, CONF_DEADLINE), DEFAULT_DEADLINE)

    def _hygiene_track(self, now: datetime, ts: datetime, probe: float | None, frozen: bool) -> dict:
        """Journée d'hygiène, mesures continues, sonde, absence. Ne commande rien."""
        hyg = self.hyg
        closed = hyg.roll(now, self._deadline_time())
        if self.has_probe:
            hyg.add(ts, probe)
        enabled = self.hygiene_enabled
        min_c = self.hygiene_min
        had = hyg.done_at
        done = hyg.check(min_c, H.DEFAULT_HOLD_MIN) if enabled else None
        if done is not None and had is None and hyg.catchup_start:
            start = datetime.fromisoformat(hyg.catchup_start[0])
            start_temp = hyg.catchup_start[1]
            if start_temp is not None:
                minutes = (done - start).total_seconds() / 60 - H.DEFAULT_HOLD_MIN
                hyg.learn_heat(min_c - float(start_temp), minutes)
            hyg.catchup_start = None
        if closed is not None and enabled:
            self._hygiene_day_closed(closed)
        reason = None
        if not self.has_probe:
            reason = "no_probe"
        elif frozen:
            reason = "probe_frozen"
        elif hyg.mute(ts):
            reason = "probe_mute"
        known = enabled and reason is None
        if enabled:
            was = hyg.absence_due
            hyg.track_absence(ts, self.user_mode == MODE_OFF, probe)
            if hyg.absence_due and not was:
                self._notify("absence", self._absence_text())
            if known and hyg.absence_due and hyg.absence_progress(ts, probe):
                self._notify("absence", self._absence_done_text())
        if reason and enabled and reason != "no_probe" and self._probe_alert != reason:
            self._probe_alert = reason
            self._notify(
                "probe",
                "Sonde du ballon muette ou figée : l'hygiène n'est plus suivie et rien n'est forcé "
                "à l'aveugle ; le planning du routeur reste actif. / Water heater probe silent or "
                "frozen: hygiene not tracked, nothing forced.",
            )
        elif reason is None and self._probe_alert:
            self._probe_alert = None
            persistent_notification.async_dismiss(self.hass, self._notif_id("probe"))
        return {
            "enabled": enabled,
            "known": known,
            "due": bool(known and done is None),
            "done_at": done.isoformat() if done else None,
            "reason": reason,
            "minimum": min_c,
        }

    def _notif_id(self, kind: str) -> str:
        return _hygiene_notification(kind, self.entry.entry_id)

    def _notify(self, kind: str, message: str) -> None:
        persistent_notification.async_create(
            self.hass, message, title="Routeur F1ATB · hygiène du ballon", notification_id=self._notif_id(kind)
        )

    def _absence_text(self) -> str:
        return (
            "Retour d'absence : avant de réutiliser l'eau chaude, le ballon montera à 60 °C pendant "
            "60 min aux prochaines heures creuses (ou tout de suite avec « Chauffer maintenant »). "
            "/ Back from absence: 60 °C for 60 min at the next off-peak hours."
        )

    def _absence_done_text(self) -> str:
        text = (
            "Montée à 60 °C pendant 60 min faite. Laissez couler quelques minutes chaque robinet "
            "d'eau chaude avant de vous en servir. / 60 °C held for 60 min: run each hot tap for a few minutes."
        )
        if not self.mixer:
            text += " Attention : eau très chaude, risque de brûlure. / Warning: very hot water, scald risk."
        return text

    def _hygiene_day_closed(self, closed: dict) -> None:
        """Heure limite passée sans le minimum : une alerte par jour au plus (H2, H6)."""
        if closed["ok"] or closed.get("partial") or self.hyg.missed_notified == closed["day"]:
            return
        self.hyg.missed_notified = closed["day"]
        self.hass.bus.async_fire(
            EVENT_HYGIENE_MISSED,
            {"device_id": self.device_id, "day": closed["day"], "max_temperature": closed["max"], "minimum": self.hygiene_min},
        )
        highest = "inconnue" if closed["max"] is None else f"{closed['max']:g} °C"
        self._notify(
            "missed",
            f"Le minimum d'hygiène ({self.hygiene_min:g} °C pendant {H.DEFAULT_HOLD_MIN} min) n'a pas été "
            f"tenu avant l'heure limite (température la plus haute : {highest}). Le rattrapage se fera "
            "aux prochaines heures creuses, ou tout de suite avec « Chauffer maintenant ». "
            "/ Daily hygiene minimum not held before the deadline.",
        )

    def _reachable(self, goal: float, data: dict) -> bool:
        """Cible atteignable : sous la sécurité et le thermostat, thermostat pas coupé avant (H4)."""
        probe = data.get("probe")
        if not H.target_ok(goal, self.thermostat_max, self.safety_temp):
            # Réglage du ballon : impossible quel que soit le jour. Une montée d'absence impossible
            # est abandonnée (alerte) pour ne pas bloquer le minimum quotidien.
            if goal == H.ABSENCE_C:
                self.hyg.absence_due = False
            self._notify(
                "unreachable",
                f"Cible non atteignable : {goal:g} °C dépasse la limite du ballon (sécurité ou thermostat, "
                "moins 3 °C). / Target not reachable with this water heater.",
            )
            return False
        why = None
        if self.state.get("thermostat_open") and probe is not None and probe < goal:
            why = f"le thermostat du ballon a coupé à {probe:g} °C, sous {goal:g} °C"
        if why is None:
            return self.hyg.unreachable_day != self.hyg.day
        if self.hyg.unreachable_day != self.hyg.day:
            self.hyg.unreachable_day = self.hyg.day
            self._notify(
                "unreachable",
                f"Cible non atteignable : {why}. La chauffe d'hygiène s'arrête jusqu'à la prochaine "
                "heure limite. / Target not reachable: hygiene heating stopped until the next deadline.",
            )
        return False

    def _latest_start(self, now: datetime, probe: float | None) -> datetime:
        """H2 : départ au plus tard du rattrapage (calculé en UTC : juste aux changements d'heure)."""
        deadline = H.next_deadline(now, self._deadline_time())
        hc = _parse_time(_opt(self.entry, CONF_HC_START), DEFAULT_HC_START)
        start = deadline.replace(hour=hc.hour, minute=hc.minute)
        if start >= deadline:
            start -= timedelta(days=1)
        heat = H.heat_minutes(
            self.volume_l, self.hygiene_min, probe, self.ballon_power_w, [tuple(m) for m in self.hyg.measured]
        )
        return H.latest_start(deadline.astimezone(dt_util.UTC), heat, H.DEFAULT_HOLD_MIN, start.astimezone(dt_util.UTC))

    def _hygiene_heat(self, now: datetime, data: dict) -> str | None:
        """Chauffe d'hygiène voulue (« hygiene », « absence ») : en heures creuses seulement."""
        hyg = data.get("hygiene") or {}
        if not hyg.get("known") or self.user_mode == MODE_OFF or not self._offpeak(now):
            return None
        if self.hyg.absence_due and self._reachable(H.ABSENCE_C, data):
            return "absence"
        # Une fois lancé, le rattrapage continue jusqu'au minimum tenu : le départ au plus tard
        # recule à mesure que l'eau chauffe, il ne doit pas l'interrompre.
        started = self.hyg.catchup_start is not None
        if (
            hyg.get("due")
            and (started or dt_util.utcnow() >= self._latest_start(now, data.get("probe")))
            and self._reachable(self.hygiene_min, data)
        ):
            return "hygiene"
        return None

    def _hygiene_state(self, data: dict) -> str:
        hyg = data.get("hygiene") or {}
        if not hyg.get("enabled"):
            return H.ST_OFF
        if not hyg.get("known"):
            return H.ST_UNKNOWN
        heat_now = (self.state.get("boost") or {}).get("kind") == "heat_now" and data.get("reason") == "boost"
        if data.get("reason") in ("hygiene", "absence") or (heat_now and (hyg.get("due") or self.hyg.absence_due)):
            return H.ST_HEATING
        if self.hyg.absence_due or hyg.get("due"):
            last = self.hyg.register[-1] if self.hyg.register else None
            if hyg.get("due") and last and not last.get("ok") and not last.get("partial"):
                return H.ST_MISSED
            return H.ST_DUE
        return H.ST_OK

    def hygiene_attrs(self) -> dict:
        """Attributs du capteur hygiene_state (H6)."""
        data = self.data or {}
        hyg = data.get("hygiene") or {}
        now = dt_util.now()
        probe = data.get("probe")
        deadline = H.next_deadline(now, self._deadline_time())
        energy = None
        if self.volume_l and probe is not None:
            energy = round(self.volume_l * H.WH_PER_L_K * max(0.0, self.hygiene_min - probe) / 1000, 2)
        return {
            "minimum": self.hygiene_min,
            "hold_minutes": H.DEFAULT_HOLD_MIN,
            "done_at": hyg.get("done_at"),
            "last_minimum": self.hyg.last_minimum,
            "last_rise": self.hyg.last_rise,
            "deadline": deadline.isoformat(),
            "planned_start": self._latest_start(now, probe).isoformat() if hyg.get("due") else None,
            "planned_end": deadline.isoformat() if hyg.get("due") else None,
            "energy_kwh": energy,
            "reason": hyg.get("reason"),
            "absence_due": self.hyg.absence_due,
            "volume": self.volume_l,
            "probe_position": _opt(self.entry, CONF_PROBE_POSITION, "unknown"),
            "mixer": self.mixer,
            "thermostat_max": self.thermostat_max,
            "solar_target": self.solar_target,
            "solar_stopped": self.hyg.solar_stopped,
            "large_tank": bool(self.volume_l and self.volume_l >= 400),
            "register": list(self.hyg.register),
        }

    def _check_planning(self) -> None:
        """H5 : sans plage ON en heures creuses assez chaude, une réparation l'explique."""
        issue = f"hygiene_planning_{self.entry.entry_id}"
        act = self.action_config
        start = _parse_time(_opt(self.entry, CONF_HC_START), DEFAULT_HC_START)
        if not self.hygiene_enabled or not act or H.planning_covers(act.slots, self.hygiene_min, start, self._deadline_time()):
            ir.async_delete_issue(self.hass, DOMAIN, issue)
            return
        ir.async_create_issue(
            self.hass, DOMAIN, issue,
            is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key="hygiene_planning",
            translation_placeholders={"minimum": f"{self.hygiene_min:g}"},
        )

    async def async_heat_now(self) -> None:
        """Bouton « Chauffer maintenant » : jusqu'à la vraie cible, au minimum d'hygiène tenu et
        à la montée d'absence s'il en faut une ; 4 h au plus (6 h pour une absence)."""
        self._require_control()
        if self.read_only:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="read_only",
                translation_placeholders={"reason": str(self.read_only_reason)},
            )
        if self.user_mode == MODE_OFF:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="mode_off")
        now = dt_util.now().timestamp()
        hours = 6 if self.hyg.absence_due else 4
        self.state["boost"] = {"kind": "heat_now", "started": now, "until_ts": now + hours * 3600, "until_hot": True}
        await self.async_save()
        await self.async_request_refresh()

    # ------------------------------------------------------------------ actions
    @property
    def device_id(self) -> str | None:
        from homeassistant.helpers import device_registry as dr

        # Recherche parmi les appareils de cette entrée : async_get_device(identifiers=...)
        # est obsolète depuis HA 2026.12 (les identifiants ne sont plus uniques entre entrées).
        ident = (DOMAIN, self.entry.unique_id or self.entry.entry_id)
        reg = dr.async_get(self.hass)
        for dev in dr.async_entries_for_config_entry(reg, self.entry.entry_id):
            if ident in dev.identifiers:
                return dev.id
        return None

    def _check_owner(self, key: str, controller: str | None, override: bool) -> None:
        ext = self.external
        if not ext or key not in ext.get("keys", []):
            if controller and not override:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="not_controller",
                    translation_placeholders={"controller": controller},
                )
            return
        if controller and controller == ext.get("controller"):
            return
        if override:
            _LOGGER.info("Action de l'utilisateur prioritaire : fin du pilotage par %s", ext.get("controller"))
            self.state["external"] = None
            return
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="externally_controlled",
            translation_placeholders={"controller": str(ext.get("controller"))},
        )

    async def async_set_mode(
        self,
        mode: str,
        *,
        duration_min: int | None = None,
        controller: str | None = None,
        override: bool = False,
        reason: str | None = None,
    ) -> None:
        self._require_control()
        if mode not in ALL_MODES or mode == MODE_EXTERNAL:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="invalid_mode")
        self._check_owner("mode", controller, override)
        ext = self.external
        if controller and ext and controller == ext.get("controller"):
            if mode == MODE_GUARANTEE:
                mode = MODE_SOLAR  # un pilote décide lui-même des rattrapages
            ext["mode"] = mode
            if reason is not None:
                ext["reason"] = reason[:80] or None
        else:
            if mode == MODE_FORCED:
                max_min = int(_opt(self.entry, CONF_MAX_MANUAL_MIN, DEFAULT_MAX_MANUAL_MIN))
                minutes = max(1, min(int(duration_min or max_min), max_min))
                if self.user_mode != MODE_FORCED:
                    self.state["prev_mode"] = self.user_mode
                self.state["manual_until"] = dt_util.now().timestamp() + minutes * 60
            else:
                self.state["manual_until"] = None
            self.state["mode"] = mode
            if mode != MODE_GUARANTEE and (self.state.get("boost") or {}).get("kind") == "auto":
                self.state["boost"] = None
        await self.async_save()
        await self.async_request_refresh()

    async def async_boost(
        self,
        *,
        duration_min: int | None = None,
        energy_kwh: float | None = None,
        until_temperature: float | None = None,
        controller: str | None = None,
        override: bool = False,
    ) -> None:
        self._require_control()
        self._check_owner("boost", controller, override)
        boost: dict[str, Any] = {"kind": "manual", "started": dt_util.now().timestamp(), "controller": controller}
        if duration_min:
            boost["until_ts"] = dt_util.now().timestamp() + int(duration_min) * 60
        if energy_kwh:
            boost["energy_kwh"] = float(energy_kwh)
            boost["start_energy"] = float(self.state.get("energy_total_kwh") or 0)
        if until_temperature is not None:
            boost["until_temperature"] = float(until_temperature)
        if not (duration_min or energy_kwh or until_temperature is not None):
            boost["until_hot"] = True
            boost["until_ts"] = dt_util.now().timestamp() + 4 * 3600
        self.state["boost"] = boost
        await self.async_save()
        await self.async_request_refresh()

    async def async_cancel_boost(self, *, controller: str | None = None, override: bool = False) -> None:
        self._check_owner("boost", controller, override)
        self.state["boost"] = None
        await self.async_save()
        await self.async_request_refresh()

    async def async_set_target(self, value: float, *, controller: str | None = None, override: bool = False) -> None:
        ext = self.external
        if controller and ext and controller == ext.get("controller") and "target_temperature" in ext.get("keys", []):
            ext["target_temperature"] = float(value)
        else:
            self._check_owner("target_temperature", controller, override)
            self.state["target_temp"] = float(value)
        await self.async_save()
        await self.async_request_refresh()

    async def async_set_control_enabled(self, enabled: bool) -> None:
        """Interrupteur control_enabled : à l'arrêt, plus aucune commande vers le routeur."""
        self.state["control_enabled"] = bool(enabled)
        if not enabled:
            if self.state.get("external"):
                _LOGGER.info("Affichage seulement : fin du pilotage par %s", self.state["external"].get("controller"))
            self.state["external"] = None
            self.state["boost"] = None
        await self.async_save()
        await self.async_request_refresh()

    async def async_set_power(self, value: float, origin: str = "declared") -> None:
        self.state["power_w"] = float(value)
        self.state["power_origin"] = origin
        await self.async_save()
        await self.async_request_refresh()

    async def async_set_force_opening(self, value: float) -> None:
        """Réglage utilisateur uniquement : jamais appelé par le pilotage automatique."""
        self._require_control()
        if not self.config or self.config.firmware.api != P.FW_JSON:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="needs_v17")
        if self.read_only:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="read_only",
                translation_placeholders={"reason": str(self.read_only_reason)},
            )
        try:
            await self.client.async_set_force_opening(self.action_index, int(value))
        except F1atbError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        await self.async_refresh_config()

    async def async_set_external_control(
        self, active: bool, controller: str, keys: list[str] | None, reason: str | None = None
    ) -> None:
        if active:
            self._require_control()
        if not _opt(self.entry, CONF_ALLOW_EXTERNAL, True):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="external_disabled")
        if self.read_only:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="read_only",
                translation_placeholders={"reason": str(self.read_only_reason)},
            )
        current = self.external
        if not active:
            if current and current.get("controller") == controller:
                self.state["external"] = None
        else:
            if current and current.get("controller") != controller:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="externally_controlled",
                    translation_placeholders={"controller": str(current.get("controller"))},
                )
            keys = [k for k in (keys or EXTERNAL_KEYS) if k in EXTERNAL_KEYS] or list(EXTERNAL_KEYS)
            ext = current or {"controller": controller, "mode": MODE_SOLAR, "since": dt_util.utcnow().isoformat()}
            ext.update(
                controller=controller,
                keys=keys,
                expires_ts=dt_util.utcnow().timestamp() + EXTERNAL_TIMEOUT_S,
            )
            if reason is not None:
                ext["reason"] = reason[:80] or None
            self.state["external"] = ext
        await self.async_save()
        await self.async_request_refresh()

    async def async_calibrate(self) -> None:
        """Mesure la puissance du ballon : écart au compteur pendant un court forçage."""
        if self.calibrating:
            return
        self._require_control()
        if self.read_only:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="read_only",
                translation_placeholders={"reason": str(self.read_only_reason)},
            )
        if self.external:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="externally_controlled",
                translation_placeholders={"controller": str(self.external.get("controller"))},
            )
        self.calibrating = True
        self.async_update_listeners()
        idx = self.action_index
        notif = _calibration_notification(self.entry.entry_id)
        try:
            before = await self._avg_grid()
            live = await self.client.async_get_live()
            force = int(((live.get("actions") or {}).get(idx) or {}).get("force_min") or 0)
            fw = self.client.firmware
            await self.client.async_force(idx, 1 if fw and fw.api == P.FW_JSON else FORCE_CHUNK_MIN, force)
            await asyncio.sleep(8)
            after = await self._avg_grid()
            live = await self.client.async_get_live()
            force = int(((live.get("actions") or {}).get(idx) or {}).get("force_min") or 0)
            await self.client.async_force(idx, 0, force)
            frac = 1.0
            act = self.action_config
            if act and act.force_opening and fw and fw.api == P.FW_JSON:
                frac = max(0.05, act.force_opening / 100)
            if before is None or after is None:
                delta = None
            else:
                delta = (after - before) / frac
            if delta is None or delta < 100:
                persistent_notification.async_create(
                    self.hass,
                    (
                        "La calibration n'a pas vu le chauffe-eau consommer au compteur "
                        f"({'aucune mesure' if delta is None else f'{delta:.0f} W'}). "
                        "Ballon déjà chaud, batteries qui compensent la consommation, ou nuages ? "
                        "La puissance n'a pas été modifiée. / Calibration saw no consumption: "
                        "power left unchanged."
                    ),
                    title="Routeur F1ATB",
                    notification_id=notif,
                )
            else:
                persistent_notification.async_dismiss(self.hass, notif)
                self.state["power_w"] = round(delta)
                self.state["power_origin"] = "calibration"
                await self.async_save()
        finally:
            self.calibrating = False
            self._last_sample = None
            await self.async_request_refresh()

    async def _avg_grid(self) -> float | None:
        vals = []
        ent = _opt(self.entry, CONF_GRID_ENTITY)
        for _ in range(3):
            val = self._state_float(ent) if ent else None
            if val is None:
                live = await self.client.async_get_live()
                val = live.get("grid_net_w")
            if val is not None:
                vals.append(val)
            await asyncio.sleep(2)
        return sum(vals) / len(vals) if vals else None
