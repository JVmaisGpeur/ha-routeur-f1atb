"""Boutons : calibration de la puissance du ballon, « Chauffer maintenant »."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import F1atbCoordinator
from .entity import F1atbEntity


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([F1atbCalibrate(entry.runtime_data), F1atbHeatNow(entry.runtime_data)])


class F1atbCalibrate(F1atbEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: F1atbCoordinator) -> None:
        super().__init__(coordinator, "calibrate")

    @property
    def available(self) -> bool:
        return super().available and not self.coordinator.calibrating and not self.coordinator.read_only

    async def async_press(self) -> None:
        await self.coordinator.async_calibrate()


class F1atbHeatNow(F1atbEntity, ButtonEntity):
    """Chauffe tout de suite jusqu'à la vraie cible (H8), au minimum d'hygiène tenu et, au retour
    d'une absence, à la montée à 60 °C (H7). Seule chauffe possible aux heures pleines : c'est
    toujours l'utilisateur qui la demande."""

    def __init__(self, coordinator: F1atbCoordinator) -> None:
        super().__init__(coordinator, "heat_now")

    @property
    def available(self) -> bool:
        c = self.coordinator
        return super().available and c.control_enabled and not c.read_only

    async def async_press(self) -> None:
        await self.coordinator.async_heat_now()
