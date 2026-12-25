"""Chargement réel dans Home Assistant, routeur éteint : rien ne reste après une suppression.

Ignoré si Home Assistant et pytest-homeassistant-custom-component ne sont pas installés
(lancé par le job CI « home-assistant », sous Linux).
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant import config_entries  # noqa: E402
from homeassistant.components import persistent_notification  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
)

DOMAIN = "f1atb_routeur"
REPO_COMPONENTS = str(Path(__file__).resolve().parent.parent / "custom_components")


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations, hass):
    """L'outil de test charge son propre paquet custom_components : on y ajoute le nôtre."""
    import custom_components
    from homeassistant import loader

    if REPO_COMPONENTS not in list(custom_components.__path__):
        custom_components.__path__.append(REPO_COMPONENTS)
    hass.data.pop(loader.DATA_CUSTOM_COMPONENTS, None)
    from custom_components.f1atb_routeur.api import F1atbClient, F1atbError

    async def _eteint(*_a, **_k):
        raise F1atbError("routeur éteint (test)")

    with patch.object(F1atbClient, "_get", _eteint), patch.object(F1atbClient, "_post", _eteint):
        yield


async def test_suppression_sans_reste(hass: HomeAssistant, hass_storage) -> None:
    """v1.2.4 : données, messages Réparations et notifications partent avec le routeur."""
    entry = MockConfigEntry(domain=DOMAIN, title="Routeur test", unique_id="TEST0001", data={"host": "192.0.2.20"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    cle = f"{DOMAIN}.{entry.entry_id}"

    # Rechargement (et donc mise à jour) : l'énergie comptée est gardée
    entry.runtime_data.state["energy_total_kwh"] = 12.5
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[cle]["data"]["energy_total_kwh"] == 12.5
    assert entry.runtime_data.state["energy_total_kwh"] == 12.5

    for nom in ("untested_firmware", "hygiene_planning"):
        ir.async_create_issue(
            hass, DOMAIN, f"{nom}_{entry.entry_id}", is_fixable=False,
            severity=ir.IssueSeverity.WARNING, translation_key="hygiene_planning",
            translation_placeholders={"minimum": "55"})
    for sorte in ("absence", "probe", "missed", "unreachable"):
        entry.runtime_data._notify(sorte, "Essai")
    persistent_notification.async_create(hass, "Essai", notification_id=f"{DOMAIN}_calibration_{entry.entry_id}")
    persistent_notification.async_create(hass, "Autre", notification_id="autre")

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=30))
    await hass.async_block_till_done()
    assert cle not in hass_storage
    assert not [i for d, i in ir.async_get(hass).issues if d == DOMAIN]
    assert set(persistent_notification._async_get_or_create_notifications(hass)) == {"autre"}
    assert not er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
