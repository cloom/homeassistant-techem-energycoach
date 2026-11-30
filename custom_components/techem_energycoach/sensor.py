"""Sensor platform for Techem EnergyCoach."""

from __future__ import annotations

import asyncio
from datetime import date
import logging
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import MeterReading
from .const import (
    CONF_ENABLED_METERS,
    DOMAIN,
    METER_TYPE_ALLOCATOR,
    METER_TYPE_COLD_WATER,
    METER_TYPE_HEAT,
    METER_TYPE_HOT_WATER,
)
from .coordinator import TechemCoordinator

_LOGGER = logging.getLogger(__name__)

TRANSLATED_METER_TYPES = {
    METER_TYPE_HOT_WATER,
    METER_TYPE_COLD_WATER,
    METER_TYPE_HEAT,
    METER_TYPE_ALLOCATOR,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Techem sensors based on a config entry."""
    coordinator: TechemCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    enabled_meters = entry.options.get(
        CONF_ENABLED_METERS,
        entry.data.get(CONF_ENABLED_METERS, None),
    )

    entities: list[SensorEntity] = []
    if coordinator.data and coordinator.data.meters:
        for m_type, meter in coordinator.data.meters.items():
            if enabled_meters is not None and m_type not in enabled_meters:
                _LOGGER.debug("Techem meter skipped (not enabled): %s", m_type)
                continue
            entities.append(TechemMeterSensor(coordinator, entry, meter, m_type))

    entities.append(TechemLastReadingDateSensor(coordinator, entry))
    async_add_entities(entities)


class TechemMeterSensor(CoordinatorEntity[TechemCoordinator], RestoreSensor):
    """Sensor representing a Techem meter's current-month consumption."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: TechemCoordinator,
        entry: ConfigEntry,
        meter: MeterReading,
        meter_type: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entry = entry
        self.meter_type = meter_type
        self.meter_id = meter.meter_id

        self._attr_unique_id = f"techem_{self.meter_id}_{meter_type}"
        self.entity_id = f"sensor.techem_{self.meter_id}_{meter_type}"

        if meter_type in TRANSLATED_METER_TYPES:
            self._attr_translation_key = meter_type
        else:
            self._attr_name = meter_type.replace("_", " ").title()

        # Labels & Device Classes
        if meter_type == METER_TYPE_HOT_WATER:
            self._attr_device_class = SensorDeviceClass.WATER
            self._attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
            self._attr_icon = "mdi:water-boiler"
        elif meter_type == METER_TYPE_COLD_WATER:
            self._attr_device_class = SensorDeviceClass.WATER
            self._attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
            self._attr_icon = "mdi:water"
        elif meter_type in (METER_TYPE_HEAT, METER_TYPE_ALLOCATOR):
            self._attr_native_unit_of_measurement = "units"
            self._attr_icon = "mdi:radiator"
        else:
            self._attr_native_unit_of_measurement = "units"
            self._attr_icon = "mdi:counter"

        self._attr_state_class = SensorStateClass.TOTAL_INCREASING

        # Rollover tracking to prevent losing end-of-month deltas or missing resets
        self._last_month: str | None = None
        self._last_value: float | None = None
        self._override_value: float | None = None
        self._rollover_task: asyncio.Task[None] | None = None

    @property
    def meter(self) -> MeterReading | None:
        """Return the current meter reading."""
        if not self.coordinator.data or not self.coordinator.data.meters:
            return None
        return self.coordinator.data.meters.get(self.meter_type)

    def _compute_rollover_steps(self, m: MeterReading) -> list[float]:
        """Compute intermediate values needed on a forward month rollover so HA never loses consumption.

        Returns an empty list during normal same-month updates or clean decreasing rollovers.
        """
        if (
            not self._last_month
            or not m.current_month
            or m.current_month <= self._last_month
        ):
            return []

        is_water = self.meter_type in (METER_TYPE_HOT_WATER, METER_TYPE_COLD_WATER)
        factor = 0.1 if is_water else 1.0
        current_seen = self._last_value if self._last_value is not None else 0.0

        steps: list[float] = []
        prev_raw = m.monthly_consumption.get(self._last_month)
        effective_prev = current_seen

        if prev_raw is not None:
            prev_final = round(prev_raw * factor, 3) if is_water else float(prev_raw)
            if prev_final > current_seen + 1e-6:
                steps.append(prev_final)
                effective_prev = prev_final

        new_val = m.current_value_m3_or_units
        # For TOTAL_INCREASING, HA only treats a transition as a reset when new_val < effective_prev.
        # If the new month starts >= effective_prev (e.g. summer heating 2 -> 5 or vacation 0.3 -> 0.5),
        # emit an explicit 0.0 reset step so HA credits the full new_val instead of (new_val - effective_prev).
        if effective_prev > 0.0 and new_val >= effective_prev:
            steps.append(0.0)

        return steps

    async def _run_rollover_sequence(
        self, remaining_steps: list[float], target_month: str, target_value: float
    ) -> None:
        """Emit remaining intermediate rollover states with small spacing before settling on target_value."""
        try:
            for val in remaining_steps:
                await asyncio.sleep(0.2)
                self._override_value = val
                self.async_write_ha_state()

            await asyncio.sleep(0.2)
            self._override_value = None
            self._last_month = target_month
            self._last_value = target_value
            self.async_write_ha_state()
        except asyncio.CancelledError:
            return

    def _start_rollover(self, steps: list[float], target_month: str, target_value: float) -> None:
        """Apply the first intermediate step immediately and schedule remaining steps."""
        if self._rollover_task and not self._rollover_task.done():
            self._rollover_task.cancel()
        self._override_value = steps[0]
        if self.hass is not None:
            self._rollover_task = self.hass.async_create_task(
                self._run_rollover_sequence(steps[1:], target_month, target_value)
            )
        else:
            self._override_value = None
            self._last_month = target_month
            self._last_value = target_value

    async def async_added_to_hass(self) -> None:
        """Restore previous month/value across Home Assistant restarts."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state not in (None, "unknown", "unavailable"):
            try:
                self._last_value = float(last_state.state)
            except (TypeError, ValueError):
                self._last_value = None
            last_month = last_state.attributes.get("current_month")
            if isinstance(last_month, str) and last_month:
                self._last_month = last_month

        m = self.meter
        if m is not None:
            steps = self._compute_rollover_steps(m)
            if steps:
                _LOGGER.debug(
                    "Detected offline month rollover for %s (%s -> %s); stepping through %s before %s",
                    self.entity_id,
                    self._last_month,
                    m.current_month,
                    steps,
                    m.current_value_m3_or_units,
                )
                self._start_rollover(steps, m.current_month, m.current_value_m3_or_units)
            else:
                self._last_month = m.current_month
                self._last_value = m.current_value_m3_or_units

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any pending rollover sequence on entity removal."""
        if self._rollover_task and not self._rollover_task.done():
            self._rollover_task.cancel()
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator with safe month-rollover transitions."""
        m = self.meter
        if m is not None:
            steps = self._compute_rollover_steps(m)
            if steps:
                _LOGGER.debug(
                    "Detected month rollover for %s (%s -> %s); stepping through %s before %s",
                    self.entity_id,
                    self._last_month,
                    m.current_month,
                    steps,
                    m.current_value_m3_or_units,
                )
                self._start_rollover(steps, m.current_month, m.current_value_m3_or_units)
                self.async_write_ha_state()
                return

            if self._rollover_task and not self._rollover_task.done():
                self._rollover_task.cancel()
            self._override_value = None
            self._last_month = m.current_month
            self._last_value = m.current_value_m3_or_units

        super()._handle_coordinator_update()

    @property
    def native_value(self) -> float | None:
        """Return the current month's cumulative consumption."""
        if self._override_value is not None:
            return self._override_value
        m = self.meter
        if m is None:
            return None
        return m.current_value_m3_or_units

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra attributes."""
        m = self.meter
        if m is None:
            return {}
        last_reading_date = (
            self.coordinator.data.last_reading_date
            if self.coordinator.data
            else None
        )
        attrs: dict[str, Any] = {
            "meter_id": m.meter_id,
            "meter_type": m.meter_type,
            "location": m.location,
            "current_month": m.current_month,
            "current_month_raw": m.current_value_raw,
            "exercise_total": m.exercise_total_m3_or_units,
            "exercise_total_raw": m.exercise_total_raw,
            "last_reading_date": last_reading_date,
            "monthly_history": m.monthly_consumption,
            "bimonthly_history": m.bimonthly_consumption,
            # Backward-compatible French aliases
            "compteur_id": m.meter_id,
            "type_compteur": m.meter_type,
            "localisation": m.location,
            "mois_en_cours": m.current_month,
            "consommation_mois_brute": m.current_value_raw,
            "total_exercice": m.exercise_total_m3_or_units,
            "total_exercice_brut": m.exercise_total_raw,
            "date_dernier_releve": last_reading_date,
            "historique_mensuel": m.monthly_consumption,
            "historique_bimensuel": m.bimonthly_consumption,
        }
        if m.sub_meters:
            attrs["sub_meters"] = m.sub_meters
        return attrs

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for the meter."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.entry_id)},
            name=f"Techem EnergyCoach ({self.entry.data.get('username', 'Occupant')})",
            manufacturer="Techem",
            model="EnergyCoach WebDev",
            suggested_area="Apartment",
        )


class TechemLastReadingDateSensor(CoordinatorEntity[TechemCoordinator], SensorEntity):
    """Diagnostic sensor exposing the exact date of Techem's latest tele-reading (typically J-3)."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_reading_date"
    _attr_device_class = SensorDeviceClass.DATE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: TechemCoordinator, entry: ConfigEntry) -> None:
        """Initialize diagnostic last reading date sensor."""
        super().__init__(coordinator)
        self.entry = entry
        self._attr_unique_id = f"techem_{entry.entry_id}_last_reading_date"

    @property
    def native_value(self) -> date | None:
        """Return Techem's latest tele-reading date."""
        if not self.coordinator.data or not self.coordinator.data.last_reading_date:
            return None
        try:
            return date.fromisoformat(self.coordinator.data.last_reading_date)
        except ValueError:
            return None

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.entry_id)},
            name=f"Techem EnergyCoach ({self.entry.data.get('username', 'Occupant')})",
            manufacturer="Techem",
            model="EnergyCoach WebDev",
            suggested_area="Apartment",
        )
