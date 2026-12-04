"""Tests de l'hygiène du ballon (v1.2.0) : H1 à H9, avec un faux routeur (stubs Home Assistant).

Valeurs fictives uniquement. Lancer : python3 tests/test_hygiene.py
"""
import asyncio
import datetime as dt
import pathlib
import sys
import types

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "stubs"))
sys.path.insert(0, str(HERE.parent / "custom_components"))
sys.path.insert(0, str(HERE))

from homeassistant.components import persistent_notification as PN  # noqa: E402
from homeassistant.config_entries import ConfigEntry  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import ServiceValidationError  # noqa: E402
from homeassistant.helpers import issue_registry as IR  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402

_pkg = types.ModuleType("f1atb_routeur")
_pkg.__path__ = [str(HERE.parent / "custom_components" / "f1atb_routeur")]
sys.modules["f1atb_routeur"] = _pkg

from f1atb_routeur import api as A  # noqa: E402
from f1atb_routeur import hygiene as H  # noqa: E402
from f1atb_routeur import parsers as P  # noqa: E402
from f1atb_routeur.coordinator import F1atbCoordinator  # noqa: E402
import test_parsers as T  # noqa: E402
from test_logic import FakeClient  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=1))
D0 = dt.datetime(2026, 1, 12, tzinfo=TZ)  # un lundi fictif


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("ok -", msg)


def set_now(day, h, m=0):
    dt_util.NOW[0] = D0 + dt.timedelta(days=day, hours=h, minutes=m)


def now():
    return dt_util.NOW[0]


def pure_tests():
    t0 = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
    mins = lambda temps: [(t0 + dt.timedelta(minutes=i), v) for i, v in enumerate(temps)]  # noqa: E731
    check(H.held(mins([56] * 11), 55, 10) == t0 + dt.timedelta(minutes=10), "H2 : 56 °C tenus 10 min → minimum validé")
    check(H.held(mins([56] * 3), 55, 10) is None, "H2 : 56 °C tenus 2 min → ne compte pas")
    check(H.held(mins([56] * 6 + [54.9] + [56] * 6), 55, 10) is None, "H2 : une mesure sous le minimum remet à zéro")
    check(H.held(mins([56] * 6 + [None] + [56] * 6), 55, 10) is None, "H4 : une mesure manquante remet à zéro")
    gap = [(t0, 56), (t0 + dt.timedelta(minutes=4), 56), (t0 + dt.timedelta(minutes=11), 56)]
    check(H.held(gap, 55, 10) is None, "H2 : trou de mesures de plus de 5 min → durée remise à zéro")

    est = H.heat_minutes(150, 55, 45, 2000)
    check(abs(est - 150 * 1.163 * 10 / 2000 * 60) < 0.01, "H2 : durée de chauffe = volume × 1,163 × écart ÷ puissance")
    check(H.heat_minutes(150, 55, 45, 2000, [(10.5, 70.0), (25, 200)]) == 70.0, "H2 : jamais moins que la plus longue mesurée à écart comparable")
    check(H.heat_minutes(None, 55, 45, 2000) is None, "H2 : volume inconnu → pas d'estimation")
    dl = dt.datetime(2026, 1, 2, 5, 0, tzinfo=dt.timezone.utc)
    hc = dl - dt.timedelta(hours=7)
    check(H.latest_start(dl, 50, 10, hc) == dl - dt.timedelta(minutes=90), "H2 : départ au plus tard = limite − chauffe − maintien − 30 min")
    check(H.latest_start(dl, None, 10, hc) == hc, "H2 : volume inconnu → dès le début des heures creuses")
    check(H.latest_start(dl, 600, 10, hc) == hc, "H2 : chauffe plus longue que la nuit → dès le début des heures creuses")

    check(not H.target_ok(60, 55, 65), "H1 : cible de 60 °C avec un thermostat à 55 °C → refusée")
    check(H.target_ok(62, 65, 65) and not H.target_ok(62.5, 65, 65), "H1 : 3 °C sous la sécurité et le thermostat")
    check(not H.solar_target_ok(58, 55, False, 65, 65), "H1 : cible solaire au-delà de 55 °C sans mitigeur → refusée")
    check(H.solar_target_ok(60, 55, True, 65, 65), "H1 : cible solaire de 60 °C avec mitigeur → acceptée")
    check(not H.solar_target_ok(52, 55, True, 65, 65), "H1 : cible solaire sous le minimum quotidien → refusée")

    check(H.hot_latch(55, 55, 3, False, False), "H8 : « ballon chaud » à la cible")
    check(H.hot_latch(54.9, 55, 3, True, False), "H8 : 54,9 °C après une montée → reste « chaud »")
    check(not H.hot_latch(51.9, 55, 3, True, False), "H8 : sous cible − hystérésis → « froid »")
    check(not H.hot_latch(53, 55, 3, False, False), "H8 : 53 °C sans montée préalable → « froid »")
    check(not H.hot_latch(54.9, 55, 3, True, True), "H8 : hygiène à faire → sans hystérésis")
    check(not H.hot_latch(None, 55, 3, True, False), "H8 : sonde muette → « non »")
    check(H.solar_stop(55, 55, 3, False) and H.solar_stop(53, 55, 3, True) and not H.solar_stop(51.9, 55, 3, True),
          "H9 : arrêt à la cible solaire, reprise sous cible − hystérésis")
    check(not H.solar_stop(None, 55, 3, True), "H9 : sonde muette → pas d'arrêt à l'aveugle")

    slots = P.actions_from_parafixe(T.PARAFIXE_17)[0].slots  # plage ON 4:00-6:00 sous 50 °C
    check(not H.planning_covers(slots, 55, dt.time(23), dt.time(6)), "H5 : plage ON sous 50 °C → ne couvre pas 55 °C")
    check(H.planning_covers(slots, 50, dt.time(23), dt.time(6)), "H5 : plage ON sous 50 °C → couvre 50 °C")
    two = [P.Slot(1380, 1440, "on", 1, None, None, 100, 0, 60.0, None, None),
           P.Slot(0, 60, "on", 1, None, None, 100, 0, 60.0, None, None)]
    check(H.planning_covers(two[1:], 55, dt.time(23), dt.time(6)) and H.planning_covers(two[:1], 55, dt.time(23), dt.time(6)),
          "H5 : planning à deux plages (avant et après minuit) : chacune compte")

    tr = H.HygieneTracker(latched=True, absence_due=True, register=[{"day": "2026-01-01", "ok": True}])
    back = H.HygieneTracker.load(tr.dump())
    check(back.latched and back.absence_due and back.register == tr.register, "H8, H6 : état et registre conservés au redémarrage")


def make(hass, eid, **opts):
    cfg = A.RouterConfig(
        firmware=P.FirmwareInfo(P.FW_JSON, "17.30"), name="Routeur", source="ShellyPro",
        actions=P.actions_from_parafixe(T.PARAFIXE_17), temp_names=["Ballon", "", "", ""], known_ips=[],
    )
    options = {"offpeak_start": "23:00:00", "offpeak_end": "06:00:00", "deadline": "06:00:00",
               "target_temperature": 55, "tank_volume": 150}
    options.update(opts)
    entry = ConfigEntry({"host": "10.0.0.2", "water_heater_action": 0, "temp_source": "router", "temp_channel": 0,
                         "power_source": "declared", "declared_power": 2000, "hot_method": "temperature"},
                        options, entry_id=eid)
    client = FakeClient(cfg, cfg.firmware)
    return F1atbCoordinator(hass, entry, client), client


async def cycle(c):
    c.data = await c._async_update_data()
    return c.data


async def run(c, client, day, h, m, minutes, temp, opening=None, chef=False):
    """Un cycle par minute pendant `minutes`, à température fixe (ou suite de températures).
    chef=True : le Chef renouvelle son arrêt externe à chaque cycle, comme en vrai."""
    d = None
    for i in range(minutes):
        set_now(day, h, m + i)
        if chef:
            await chef_off(c)
        client.live["temperatures"][0] = temp[i] if isinstance(temp, list) else temp
        if opening is not None:
            client.live["actions"][0]["opening"] = opening
            client.live["grid_net_w"] = 20.0 * opening  # le ballon consomme au compteur quand il chauffe
        d = await cycle(c)
    return d


async def chef_off(c):
    """Le Chef verrouille le routeur (arrêt externe)."""
    await c.async_set_external_control(True, "Chef", ["mode"])
    await c.async_set_mode("off", controller="Chef")


async def scenarios():
    hass = HomeAssistant()

    # --- H2 : soleil, minimum tenu l'après-midi → pas de rattrapage la nuit suivante ; H8
    c, cl = make(hass, "a")
    await c.async_load()
    await run(c, cl, 0, 7, 0, 3, 45.0)
    check(c.data["hygiene"]["state"] == "due" and c.data["hygiene"]["known"], "journée commencée : hygiène à faire")
    await run(c, cl, 0, 14, 0, 16, 56.0)
    check(c.data["hygiene"]["state"] == "ok", "H2 : 56 °C tenus 15 min au soleil → minimum fait")
    d = await run(c, cl, 0, 23, 30, 2, 50.0)
    check(d["desired"] is None and d["hygiene"]["state"] == "ok", "H2 : aucun rattrapage la nuit suivante")
    d = await run(c, cl, 0, 23, 35, 1, 54.9)
    check(not d["reached"], "H8 : après le minimum, 50 °C ont fait retomber « ballon chaud »")

    # --- H2 : rattrapage en heures creuses, départ au plus tard ; H3 : avant un arrêt externe
    c, cl = make(hass, "b")
    await c.async_load()
    await run(c, cl, 0, 7, 0, 2, 45.0)
    d = await run(c, cl, 0, 7, 3, 2, 45.0, chef=True)
    check(d["desired"] == "off", "H3 : hygiène à faire en heures pleines → l'arrêt externe reste (jamais de prix fort)")
    d = await run(c, cl, 0, 23, 5, 2, 45.0, chef=True)
    start = dt.datetime.fromisoformat(c.hygiene_attrs()["planned_start"])
    check(d["desired"] == "off" and start.astimezone(TZ).strftime("%H:%M") == "04:27",
          "H2 : 150 L de 45 à 55 °C sous 2000 W → départ au plus tard 4 h 27 ; arrêt externe tenu avant")
    d = await run(c, cl, 1, 4, 28, 1, 45.0, chef=True)
    check(d["desired"] == "on" and d["reason"] == "hygiene" and d["status"] == "hygiene" and d["hygiene"]["state"] == "heating",
          "H3 : à 4 h 28, le rattrapage passe avant l'arrêt externe du Chef")
    check(d["boost_active"] and cl.commands[-1] == 30, "rattrapage : forçage 30 min, chauffe signalée")
    d = await run(c, cl, 1, 4, 29, 12, [50, 52, 54] + [55.5] * 9, opening=100)
    check(d["hygiene"]["state"] == "heating", "maintien en cours : 8 min à 55,5 °C ne suffisent pas")
    d = await run(c, cl, 1, 4, 40, 3, 55.6, opening=100, chef=True)
    check(d["hygiene"]["state"] == "ok" and d["desired"] == "off", "minimum tenu 10 min → fin du rattrapage, l'arrêt externe reprend")
    check(c.hyg.measured and c.hyg.measured[-1][0] == 10.0, "durée de chauffe mesurée et retenue")

    # --- H3 : « Arrêt » de l'utilisateur → rien n'est forcé ; alerte une fois à l'heure limite
    c, cl = make(hass, "c")
    await c.async_load()
    await run(c, cl, 0, 6, 30, 2, 45.0)
    await c.async_set_mode("off")
    d = await run(c, cl, 1, 4, 30, 2, 45.0)
    check(d["desired"] == "off" and d["hygiene"]["state"] == "due", "H3 : mode Arrêt, hygiène à faire → rien n'est forcé, état « à faire »")
    n_events = len(hass.bus.events)
    await run(c, cl, 1, 6, 0, 3, 45.0)
    missed = [e for e in hass.bus.events[n_events:] if e[0] == "f1atb_routeur_hygiene_missed"]
    check(len(missed) == 1 and missed[0][1]["minimum"] == 55, "H6 : heure limite passée → un événement « hygiène manquée », un seul")
    check(c.data["hygiene"]["state"] == "missed", "H6 : état « manqué » après l'heure limite")
    check(any(n[0] == "f1atb_routeur_hygiene_missed_c" for n in PN.CREATED), "H2 : alerte affichée même en mode Arrêt")

    # --- Première journée incomplète : pas d'alerte
    c, cl = make(hass, "c2")
    await c.async_load()
    n_events = len(hass.bus.events)
    await run(c, cl, 0, 5, 0, 2, 45.0)
    await run(c, cl, 0, 6, 0, 2, 45.0)
    check(not [e for e in hass.bus.events[n_events:] if e[0].endswith("hygiene_missed")], "installation à 5 h : journée incomplète, pas d'alerte")

    # --- H4 : sonde muette → inconnu, pas de forçage, arrêt externe levé
    c, cl = make(hass, "d")
    await c.async_load()
    await run(c, cl, 0, 23, 0, 2, 45.0)
    d = await run(c, cl, 1, 1, 0, 12, None, chef=True)
    check(d["hygiene"]["state"] == "unknown" and d["desired"] is None and d["reason"] == "probe_unknown",
          "H4 : sonde muette à 1 h → état inconnu, aucun forçage, arrêt externe levé")
    check(any(n[0] == "f1atb_routeur_hygiene_probe_d" for n in PN.CREATED), "H4 : alerte sonde")

    # --- H4 : sonde figée pendant une chauffe à pleine puissance
    c, cl = make(hass, "e")
    await c.async_load()
    await run(c, cl, 0, 23, 0, 2, 45.0)
    d = await run(c, cl, 1, 4, 28, 1, 45.0)
    check(d["reason"] == "hygiene", "rattrapage lancé")
    d = await run(c, cl, 1, 4, 29, 22, 45.0, opening=100)
    check(d["hygiene"]["state"] == "unknown" and d["hygiene"]["reason"] == "probe_frozen" and d["desired"] is None,
          "H4 : sonde figée 20 min en pleine chauffe → inconnu, plus de chauffe à l'aveugle")
    d = await run(c, cl, 1, 4, 50, 15, 56.0, opening=0)
    check(c.hyg.done_at is not None, "sonde revenue : un vrai minimum tenu compte de nouveau")

    # --- H4 : thermostat coupé avant la cible → non atteignable, sans insister
    c, cl = make(hass, "f")
    await c.async_load()
    await run(c, cl, 0, 23, 0, 2, 45.0)
    await run(c, cl, 1, 4, 28, 1, 45.0)
    c.state["thermostat_open"] = True
    d = await run(c, cl, 1, 4, 29, 1, 50.0)
    check(d["desired"] is None and any(n[0] == "f1atb_routeur_hygiene_unreachable_f" for n in PN.CREATED),
          "H4 : thermostat coupé à 50 °C → « cible non atteignable », chauffe arrêtée")
    c.state["thermostat_open"] = False
    d = await run(c, cl, 1, 4, 40, 1, 50.0)
    check(d["desired"] is None, "H4 : pas de nouvel essai toute la nuit")

    # --- H7 : retour d'absence → 60 °C pendant 60 min ; aucune autre montée à 60 °C
    c, cl = make(hass, "g")
    await c.async_load()
    await run(c, cl, 0, 12, 0, 1, 45.0)
    await c.async_set_mode("off")
    await run(c, cl, 0, 12, 1, 1, 45.0)
    await run(c, cl, 8, 12, 0, 1, 45.0)
    await c.async_set_mode("solar")
    d = await run(c, cl, 8, 12, 1, 1, 45.0)
    check(c.hyg.absence_due and d["hygiene"]["state"] == "due", "H7 : 8 jours en Arrêt → montée d'absence à faire")
    d = await run(c, cl, 8, 23, 1, 1, 45.0)
    check(d["reason"] == "absence" and d["desired"] == "on", "H7 : montée aux heures creuses suivantes")
    d = await run(c, cl, 8, 23, 2, 62, [60.5 + 0.05 * i for i in range(62)], opening=100)
    check(not c.hyg.absence_due and c.hyg.last_rise, "H7 : 60 °C tenus 60 min → montée faite")
    texts = [n[1] for n in PN.CREATED if n[0] == "f1atb_routeur_hygiene_absence_g"]
    check("robinet" in texts[-1] and "brûlure" in texts[-1], "H7 : rappel des robinets, avertissement de brûlure sans mitigeur")
    c2, cl2 = make(hass, "g2")
    await c2.async_load()
    await run(c2, cl2, 0, 23, 0, 2, 45.0)
    d = await run(c2, cl2, 1, 4, 28, 1, 45.0)
    check(d["reason"] == "hygiene" and not c2.hyg.absence_due, "H7 : sans absence, aucune montée à 60 °C")

    # --- H7 : montée d'absence impossible (thermostat à 60 °C) → abandonnée, le minimum quotidien se fait
    c, cl = make(hass, "g3", thermostat_max=60)
    await c.async_load()
    await run(c, cl, 0, 23, 0, 2, 45.0)
    c.hyg.absence_due = True
    d = await run(c, cl, 1, 4, 28, 1, 45.0)
    check(not c.hyg.absence_due and d["reason"] == "hygiene", "H7 : 60 °C impossible → alerte, et le rattrapage d'hygiène a lieu")

    # --- H9 : cible solaire, avec et sans le Chef
    c, cl = make(hass, "h")
    await c.async_load()
    d = await run(c, cl, 0, 12, 0, 1, 55.0)
    check(d["desired"] == "off" and d["reason"] == "solar_target" and d["status"] == "solar_target",
          "H9 : soleil, cible solaire 55 °C sans mitigeur → routage arrêté à 55 °C")
    d = await run(c, cl, 0, 12, 1, 1, 53.0)
    check(d["desired"] == "off", "H9 : 53 °C → toujours arrêté (hystérésis)")
    d = await run(c, cl, 0, 12, 2, 1, 51.9)
    check(d["desired"] is None and cl.commands[-1] == 0, "H9 : sous 52 °C → le surplus reprend")
    await c.async_set_external_control(True, "Chef", ["mode"])
    await c.async_set_mode("solar", controller="Chef")
    d = await run(c, cl, 0, 12, 3, 1, 55.2)
    check(d["desired"] == "off" and d["reason"] == "solar_target", "H9 : même règle quand le Chef laisse le routeur ouvert")
    c, cl = make(hass, "h2", mixer=True, solar_target=60, thermostat_max=65)
    await c.async_load()
    d = await run(c, cl, 0, 12, 0, 1, 57.0)
    check(d["desired"] is None, "H9 : mitigeur, cible solaire 60 °C → routage à 57 °C")
    d = await run(c, cl, 0, 12, 1, 1, 60.0)
    check(d["desired"] == "off", "H9 : 60 °C → arrêt, jamais au-delà")
    c, cl = make(hass, "h3", mixer=False, solar_target=60)
    await c.async_load()
    check(c.solar_target == 55, "H9 : sans mitigeur, la cible solaire reste à 55 °C")
    c, cl = make(hass, "h4", mixer=True, solar_target=62, thermostat_max=60)
    await c.async_load()
    check(c.solar_target == 57, "H1 : cible solaire ramenée 3 °C sous le thermostat")

    # --- H8 : sécurité toujours la première
    c, cl = make(hass, "i", safety_temperature=65)
    await c.async_load()
    await run(c, cl, 0, 23, 0, 2, 45.0)
    await c.async_heat_now()
    d = await run(c, cl, 0, 23, 2, 1, 66.0)
    check(d["desired"] is None and d["reason"] == "safety", "sécurité atteinte : arrêt immédiat, même pendant une chauffe demandée")

    # --- H8 : « Chauffer maintenant » à 53 °C, ballon « chaud » → jusqu'à 55 °C
    c, cl = make(hass, "j")
    await c.async_load()
    await run(c, cl, 0, 14, 0, 12, 56.0)
    d = await run(c, cl, 0, 18, 40, 1, 53.0)
    check(d["reached"] and d["hygiene"]["state"] == "ok", "H8 : 53 °C après une montée → « chaud »")
    await c.async_heat_now()
    d = await run(c, cl, 0, 18, 41, 1, 53.0)
    check(d["desired"] == "on" and d["reason"] == "boost", "H8 : « Chauffer maintenant » à 53 °C → chauffe")
    d = await run(c, cl, 0, 18, 42, 1, 55.0)
    check(d["desired"] is None and not c.state.get("boost"), "H8 : arrêt à 55 °C, la vraie cible")
    await c.async_set_mode("off")
    try:
        await c.async_heat_now()
        check(False, "refus attendu")
    except ServiceValidationError as err:
        check(err.translation_key == "mode_off", "« Chauffer maintenant » refusé en mode Arrêt")

    # --- H8 : hygiène à faire → « ballon chaud » sans hystérésis (avec le Chef, C9)
    c, cl = make(hass, "k")
    await c.async_load()
    c.hyg.latched = True
    d = await run(c, cl, 0, 7, 0, 1, 54.0)
    check(d["hygiene"]["due"] and not d["reached"], "H8 : hygiène à faire, 54 °C → « froid » malgré la mémoire")

    # --- H5 : planning qui ne couvre pas le minimum → réparation
    c, cl = make(hass, "l")
    await c.async_load()
    await run(c, cl, 0, 7, 0, 1, 45.0)
    check("hygiene_planning_l" in IR.ISSUES and IR.ISSUES["hygiene_planning_l"]["translation_key"] == "hygiene_planning",
          "H5 : plage ON sous 50 °C avec un minimum de 55 °C → réparation")
    c, cl = make(hass, "l2", hygiene_min_temperature=50)
    await c.async_load()
    await run(c, cl, 0, 7, 0, 1, 45.0)
    check("hygiene_planning_l2" not in IR.ISSUES, "H5 : minimum de 50 °C couvert → pas de réparation")

    # --- Désactivé : rien ne change, état « off »
    c, cl = make(hass, "m", hygiene_enabled=False)
    await c.async_load()
    await run(c, cl, 0, 23, 0, 2, 45.0)
    d = await run(c, cl, 1, 4, 30, 1, 45.0)
    check(d["hygiene"]["state"] == "off" and d["reason"] != "hygiene", "hygiène désactivée : aucun rattrapage, état « off »")

    # --- Redémarrage en plein rattrapage : durée tenue conservée
    c, cl = make(hass, "n")
    await c.async_load()
    await run(c, cl, 0, 23, 0, 2, 45.0)
    await run(c, cl, 1, 4, 28, 1, 45.0)
    await run(c, cl, 1, 4, 29, 6, 55.5, opening=100)
    await c.async_save()
    saved = c._store.saved
    c2, cl2 = make(hass, "n")

    async def _load():
        return saved

    c2._store.async_load = _load
    await c2.async_load()
    check(c2.hyg.samples and len(c2.hyg.samples) == len(c.hyg.samples), "redémarrage : mesures de la journée relues")
    d = await run(c2, cl2, 1, 4, 35, 5, 55.5, opening=100)
    check(d["hygiene"]["state"] == "ok", "redémarrage : la durée déjà tenue n'est pas perdue")


if __name__ == "__main__":
    pure_tests()
    asyncio.run(scenarios())
    print("\nTous les tests d'hygiène passent.")
