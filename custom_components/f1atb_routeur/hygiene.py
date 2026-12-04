"""Hygiène du ballon (v1.2.0) : logique pure, sans Home Assistant, testée à part.

- H2 : minimum quotidien tenu (55 °C pendant 10 min par défaut) d'une heure limite à la suivante,
  par n'importe quel moyen (soleil compris), mesures continues à l'appui ; rattrapage en heures creuses.
- H4 : sonde muette ou figée : état « inconnu », rien n'est validé ni forcé à l'aveugle.
- H7 : montée à 60 °C pendant 60 min au retour d'une absence.
- H8 : « ballon chaud » tenu jusqu'à cible − hystérésis, sauf hygiène à faire.
- H9 : cible solaire : le surplus s'arrête à cette température.

L'intégration aide à tenir des températures ; elle ne garantit jamais l'absence de bactéries.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any

# États publiés (capteur hygiene_state)
ST_OK, ST_DUE, ST_HEATING, ST_MISSED, ST_UNKNOWN, ST_OFF = "ok", "due", "heating", "missed", "unknown", "off"
STATES = [ST_OK, ST_DUE, ST_HEATING, ST_MISSED, ST_UNKNOWN, ST_OFF]

PROBE_POSITIONS = ["unknown", "top", "middle", "bottom", "outlet"]

DEFAULT_MIN_C = 55.0
MIN_MIN_C, MAX_MIN_C = 50.0, 60.0
DEFAULT_HOLD_MIN = 10
DEFAULT_SOLAR_TARGET = 55.0
MAX_SOLAR_NO_MIXER = 55.0
ABSENCE_C, ABSENCE_HOLD_MIN = 60.0, 60
ABSENCE_DAYS = 7
COLD_C = 30.0  # sous 30 °C pendant 7 jours : ballon coupé ou en veille
THERMOSTAT_MARGIN = 3.0  # une cible reste 3 °C sous la sécurité et sous le thermostat
GAP_MAX = timedelta(minutes=5)  # trou de mesures plus long : la durée tenue repart de zéro
MUTE_AFTER = timedelta(minutes=10)
FROZEN_AFTER = timedelta(minutes=20)
FROZEN_DELTA = 0.2
SAFETY_MARGIN = timedelta(minutes=30)
WH_PER_L_K = 1.163
REGISTER_DAYS = 90


def day_start(now: datetime, deadline: time) -> datetime:
    """Début de la journée d'hygiène en cours : la dernière heure limite passée."""
    start = now.replace(hour=deadline.hour, minute=deadline.minute, second=0, microsecond=0)
    return start if start <= now else start - timedelta(days=1)


def next_deadline(now: datetime, deadline: time) -> datetime:
    return day_start(now, deadline) + timedelta(days=1)


def held(samples: list[tuple[datetime, float]], min_c: float, hold_min: float) -> datetime | None:
    """Moment où le minimum a été tenu `hold_min` minutes de suite, ou None.

    Mesures continues : un trou de plus de 5 minutes, ou une mesure sous le minimum,
    remet la durée à zéro."""
    run_start: datetime | None = None
    prev: datetime | None = None
    for ts, temp in samples:
        if temp is None or temp < min_c or (prev is not None and ts - prev > GAP_MAX):
            run_start = ts if (temp is not None and temp >= min_c) else None
        elif run_start is None:
            run_start = ts
        prev = ts
        if run_start is not None and ts - run_start >= timedelta(minutes=hold_min):
            return ts
    return None


def heat_minutes(volume_l: float | None, target: float, temp: float | None, power_w: float,
                 measured: list[tuple[float, float]] | None = None) -> float | None:
    """Durée de chauffe estimée (min) : volume × 1,163 Wh × écart ÷ puissance, jamais moins
    que la plus longue des chauffes mesurées à écart comparable (± 3 °C). None : volume inconnu."""
    if not volume_l or temp is None or power_w <= 0:
        return None
    delta = max(0.0, target - temp)
    est = volume_l * WH_PER_L_K * delta / power_w * 60
    comparable = [m for d, m in (measured or []) if abs(d - delta) <= 3.0]
    return max([est] + comparable)


def latest_start(deadline: datetime, heat_min: float | None, hold_min: float, offpeak_start: datetime) -> datetime:
    """H2 : heure limite − durée de chauffe − durée de maintien − 30 min ; volume inconnu :
    dès le début des heures creuses."""
    if heat_min is None:
        return offpeak_start
    start = deadline - timedelta(minutes=heat_min + hold_min) - SAFETY_MARGIN
    return max(offpeak_start, start)


def target_ok(target: float, thermostat_max: float | None, safety: float) -> bool:
    """Une cible doit rester 3 °C sous la sécurité et sous le thermostat (si connu)."""
    limit = safety - THERMOSTAT_MARGIN
    if thermostat_max:
        limit = min(limit, thermostat_max - THERMOSTAT_MARGIN)
    return target <= limit


def solar_target_ok(solar: float, daily_min: float, mixer: bool, thermostat_max: float | None, safety: float) -> bool:
    if solar < daily_min:
        return False
    if not mixer and solar > MAX_SOLAR_NO_MIXER:
        return False
    return target_ok(solar, thermostat_max, safety)


def hot_latch(temp: float | None, target: float, hyst: float, latched: bool, hygiene_due: bool) -> bool:
    """H8 : « ballon chaud » à la cible, tenu jusqu'à cible − hystérésis ; sans hystérésis
    quand l'hygiène est à faire ; sonde muette : non."""
    if temp is None:
        return False
    if temp >= target:
        return True
    if hygiene_due:
        return False
    return latched and temp >= target - hyst


def solar_stop(temp: float | None, solar_target: float, hyst: float, stopped: bool) -> bool:
    """H9 : surplus arrêté à la cible solaire, repris sous cible solaire − hystérésis."""
    if temp is None:
        return False
    if temp >= solar_target:
        return True
    return stopped and temp >= solar_target - hyst


def planning_covers(slots: list[Any], min_c: float, start: time, end: time) -> bool:
    """H5 : une plage ON en heures creuses dont le seuil atteint le minimum quotidien."""
    s0 = start.hour * 60 + start.minute
    e0 = end.hour * 60 + end.minute

    def in_hc(m: int) -> bool:
        if s0 == e0:
            return True
        return s0 <= m < e0 if s0 < e0 else (m >= s0 or m < e0)

    for sl in slots:
        if getattr(sl, "kind", None) != "on":
            continue
        t_below = getattr(sl, "t_below", None)
        if t_below is not None and t_below < min_c:
            continue
        a, b = int(sl.start), int(sl.end)
        if any(in_hc(m % 1440) for m in range(a, b if b > a else b + 1440, 5)):
            return True
    return False


@dataclass
class HygieneTracker:
    """Suivi conservé au redémarrage (dans le stockage du coordinateur)."""

    day: str | None = None  # début ISO de la journée d'hygiène en cours
    samples: list[list] = field(default_factory=list)  # [[ts ISO, temp]] de la journée, une par minute
    done_at: str | None = None  # minimum tenu dans la journée en cours
    last_minimum: str | None = None
    last_rise: str | None = None  # dernière montée à 60 °C
    register: list[dict] = field(default_factory=list)  # 90 jours
    measured: list[list] = field(default_factory=list)  # [[écart °C, minutes]] des 7 dernières chauffes
    missed_notified: str | None = None
    unreachable_day: str | None = None
    absence_due: bool = False
    absence_samples: list[list] = field(default_factory=list)
    off_since: str | None = None
    cold_since: str | None = None
    heat_start: list | None = None  # [ts ISO, temp] début d'une chauffe à pleine puissance (sonde figée)
    frozen_at: list | None = None  # [ts ISO, temp] sonde jugée figée
    catchup_start: list | None = None  # [ts ISO, temp] début du rattrapage d'hygiène (durée mesurée)
    latched: bool = False
    solar_stopped: bool = False

    @classmethod
    def load(cls, data: dict | None) -> HygieneTracker:
        data = data or {}
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})

    def dump(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}

    # -------------------------------------------------------------- journée
    def roll(self, now: datetime, deadline: time) -> dict | None:
        """Passe l'heure limite : la journée finie entre au registre. Retourne son bilan."""
        start = day_start(now, deadline).isoformat()
        if self.day == start:
            return None
        closed = None
        if self.day is not None:
            temps = [t for _, t in self.samples if t is not None]
            first = datetime.fromisoformat(self.samples[0][0]) if self.samples else None
            closed = {
                "day": self.day[:10],
                "ok": self.done_at is not None,
                "at": self.done_at,
                "max": round(max(temps), 1) if temps else None,
                # suivi commencé en cours de journée (installation) : pas d'alerte
                "partial": first is None or first - datetime.fromisoformat(self.day) > timedelta(hours=2),
            }
            self.register = (self.register + [closed])[-REGISTER_DAYS:]
        self.day = start
        self.samples = []
        self.done_at = None
        self.unreachable_day = None
        self.catchup_start = None
        return closed

    def add(self, now: datetime, temp: float | None) -> None:
        """Une mesure par minute au plus (les trous comptent : sonde muette)."""
        if self.samples:
            last = datetime.fromisoformat(self.samples[-1][0])
            if now - last < timedelta(seconds=55):
                return
        self.samples.append([now.isoformat(), temp])
        if len(self.samples) > 1600:
            self.samples = self.samples[-1600:]

    def parsed(self) -> list[tuple[datetime, float | None]]:
        return [(datetime.fromisoformat(ts), t) for ts, t in self.samples]

    def check(self, min_c: float, hold_min: float) -> datetime | None:
        if self.done_at is None:
            at = held([(ts, t) for ts, t in self.parsed()], min_c, hold_min)
            if at is not None:
                self.done_at = at.isoformat()
                self.last_minimum = self.done_at
        return datetime.fromisoformat(self.done_at) if self.done_at else None

    # -------------------------------------------------------------- sonde
    def mute(self, now: datetime) -> bool:
        """Aucune mesure valable depuis 10 min (H4)."""
        for ts, t in reversed(self.parsed()):
            if t is not None:
                return now - ts > MUTE_AFTER
        return True

    def frozen(self, now: datetime, heating_full: bool, temp: float | None) -> bool:
        """Figée : 20 min de chauffe à pleine puissance sans bouger de 0,2 °C (H4).

        Retenue ensuite tant que la mesure ne bouge pas : sinon, la chauffe arrêtée, plus rien
        ne permettrait de la juger et la chauffe à l'aveugle reprendrait."""
        if self.frozen_at is not None:
            if temp is not None and abs(temp - float(self.frozen_at[1])) < FROZEN_DELTA:
                return True
            self.frozen_at = None
        if not heating_full or temp is None:
            self.heat_start = None
            return False
        if self.heat_start is None or abs(temp - float(self.heat_start[1])) >= FROZEN_DELTA:
            self.heat_start = [now.isoformat(), temp]
            return False
        if now - datetime.fromisoformat(self.heat_start[0]) >= FROZEN_AFTER:
            self.frozen_at = [now.isoformat(), temp]
            self.heat_start = None
            return True
        return False

    # -------------------------------------------------------------- absence (H7)
    def track_absence(self, now: datetime, off: bool, temp: float | None) -> None:
        """Arrêt ou ballon froid (sous 30 °C) pendant plus de 7 jours : montée à 60 °C au retour."""
        if off:
            self.off_since = self.off_since or now.isoformat()
        elif self.off_since:
            if now - datetime.fromisoformat(self.off_since) >= timedelta(days=ABSENCE_DAYS):
                self.absence_due = True
            self.off_since = None
        if temp is not None and temp < COLD_C:
            self.cold_since = self.cold_since or now.isoformat()
        elif temp is not None:
            if self.cold_since and now - datetime.fromisoformat(self.cold_since) >= timedelta(days=ABSENCE_DAYS):
                self.absence_due = True
            self.cold_since = None

    def absence_progress(self, now: datetime, temp: float | None) -> bool:
        """Montée d'absence : True quand 60 °C ont été tenus 60 min."""
        if not self.absence_due:
            self.absence_samples = []
            return False
        last = self.absence_samples[-1][0] if self.absence_samples else None
        if last is None or now - datetime.fromisoformat(last) >= timedelta(seconds=55):
            self.absence_samples.append([now.isoformat(), temp])
            self.absence_samples = self.absence_samples[-200:]
        at = held([(datetime.fromisoformat(ts), t) for ts, t in self.absence_samples], ABSENCE_C, ABSENCE_HOLD_MIN)
        if at is not None:
            self.absence_due = False
            self.absence_samples = []
            self.last_rise = at.isoformat()
            return True
        return False

    # -------------------------------------------------------------- durées mesurées
    def learn_heat(self, delta_c: float, minutes: float) -> None:
        if delta_c >= 2 and minutes > 0:
            self.measured = (self.measured + [[round(delta_c, 1), round(minutes, 1)]])[-7:]
