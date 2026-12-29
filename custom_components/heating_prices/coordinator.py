"""Coordinator that keeps the prices of one config entry up to date."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .client import SOURCE_ERRORS, PriceClient
from .const import (
    BULLETIN_FUELS,
    COMPARABLE_FUELS,
    CONF_ANNUAL_CONSUMPTION,
    CONF_COUNTRY,
    CONF_CURRENT_FUEL,
    CONF_FUELS,
    CONF_GAS_BAND,
    CONF_LAST_PURCHASES,
    CONF_PELLET_QUANTITY,
    CONF_PELLET_REGION,
    DAILY_OIL_COUNTRY,
    DAILY_OIL_MAX_AGE,
    DEFAULT_GAS_BAND,
    DEFAULT_PELLET_QUANTITY,
    DOMAIN,
    FUEL_GAS,
    FUEL_LPG,
    FUEL_OIL,
    FUEL_PELLETS,
    OIL_BULLETIN_INTERVAL,
    OIL_HISTORY_MAX_AGE,
    OWN_PRICE_KEYS,
    PELLET_REGION_NATIONAL,
    UPDATE_INTERVAL,
)
from .models import (
    AnnualCosts,
    FuelPrice,
    PurchaseComparison,
    annual_costs,
    purchase_comparison,
)
from .providers.tecson import DailyPrice

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
_DAILY_OIL = "daily_oil"

type HeatingPricesConfigEntry = ConfigEntry[HeatingPricesCoordinator]


def _merge(
    older: list[tuple[date, float]], newer: list[tuple[date, float]]
) -> list[tuple[date, float]]:
    """Merge two series; values from the newer one win."""
    merged = dict(older)
    merged.update(newer)
    return sorted(merged.items())


class HeatingPricesCoordinator(DataUpdateCoordinator[dict[str, FuelPrice]]):
    """Fetch all enabled fuels and keep their history."""

    config_entry: HeatingPricesConfigEntry

    def __init__(self, hass: HomeAssistant, entry: HeatingPricesConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = PriceClient(hass)
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self._cache: dict[str, Any] = {}
        self._history_task: asyncio.Task[None] | None = None
        self.last_fetched: datetime | None = None

    @property
    def settings(self) -> dict[str, Any]:
        """Entry data with options applied on top."""
        return {**self.config_entry.data, **self.config_entry.options}

    @property
    def country(self) -> str:
        """Configured country."""
        return self.settings[CONF_COUNTRY]

    @property
    def fuels(self) -> list[str]:
        """Enabled fuels."""
        return list(self.settings[CONF_FUELS])

    @property
    def comparable_fuels(self) -> list[str]:
        """Enabled fuels that are part of the heating cost comparison."""
        return [fuel for fuel in self.fuels if fuel in COMPARABLE_FUELS]

    def own_price(self, fuel: str) -> float | None:
        """What the user pays for a fuel, if they entered it."""
        key = OWN_PRICE_KEYS.get(fuel)
        return self.settings.get(key) if key else None

    @property
    def annual_costs(self) -> AnnualCosts | None:
        """Yearly costs per fuel, when the user entered their consumption."""
        settings = self.settings
        fuel = settings.get(CONF_CURRENT_FUEL)
        consumption = settings.get(CONF_ANNUAL_CONSUMPTION)
        if not fuel or not consumption or not self.data:
            return None
        return annual_costs(fuel, float(consumption), self.data, self.own_price(fuel))

    def last_purchase(self, fuel: str) -> PurchaseComparison | None:
        """The last purchase of a fuel against today's price, if the user entered it."""
        purchase = self.settings.get(CONF_LAST_PURCHASES, {}).get(fuel)
        price = (self.data or {}).get(fuel)
        if not purchase or price is None:
            return None
        return purchase_comparison(price, purchase)

    @property
    def has_daily_oil(self) -> bool:
        """Whether TECSON's daily heating oil price applies to this entry."""
        return self.country == DAILY_OIL_COUNTRY and FUEL_OIL in self.fuels

    @property
    def daily_oil(self) -> DailyPrice | None:
        """TECSON's latest daily price, unless it is too old to be of use."""
        stored = self._cache.get(_DAILY_OIL, {}).get("price")
        if not stored or not self.has_daily_oil:
            return None
        daily = DailyPrice.from_dict(stored)
        if dt_util.now().date() - daily.day > DAILY_OIL_MAX_AGE:
            return None
        return daily

    async def _async_update_daily_oil(self) -> None:
        """Read TECSON's daily price, no more often than TECSON was promised.

        The request was allowed at one fetch per six hours per installation. The
        time is stored so that restarts, reloads and failed attempts count as well.
        """
        if not self.has_daily_oil:
            return
        stored = self._cache.get(_DAILY_OIL, {})
        now = dt_util.utcnow()
        fetched = dt_util.parse_datetime(stored.get("fetched", ""))
        if fetched is not None and now - fetched < UPDATE_INTERVAL:
            return
        self._cache[_DAILY_OIL] = {**stored, "fetched": now.isoformat()}
        try:
            if not await self.client.daily_oil_allowed():
                # TECSON can ask for this to stop at any time, also for older versions.
                self._cache[_DAILY_OIL].pop("price", None)
                return
            daily = await self.client.daily_oil(dt_util.now().date())
        except SOURCE_ERRORS as err:
            _LOGGER.warning("Could not update the TECSON price: %s", err)
            return
        self._cache[_DAILY_OIL]["price"] = daily.as_dict()

    def _signature(self, fuel: str) -> str:
        """Identify the settings a cached series belongs to."""
        settings = self.settings
        if fuel == FUEL_PELLETS:
            return "/".join(
                (
                    settings.get(CONF_PELLET_REGION, PELLET_REGION_NATIONAL),
                    settings.get(CONF_PELLET_QUANTITY, DEFAULT_PELLET_QUANTITY),
                )
            )
        if fuel == FUEL_GAS:
            return f"{self.country}/{settings.get(CONF_GAS_BAND, DEFAULT_GAS_BAND)}"
        return self.country

    def _cached(self, fuel: str) -> FuelPrice | None:
        entry = self._cache.get("fuels", {}).get(fuel)
        if not entry or entry.get("signature") != self._signature(fuel):
            return None
        return FuelPrice.from_dict(entry["data"])

    def _remember(self, price: FuelPrice) -> None:
        self._cache.setdefault("fuels", {})[price.fuel] = {
            "signature": self._signature(price.fuel),
            "data": price.as_dict(),
        }

    async def _async_setup(self) -> None:
        """Load cached prices so sensors have values right after a restart."""
        self._cache = await self._store.async_load() or {}

    async def _fetch(self, fuel: str) -> FuelPrice:
        settings = self.settings
        if fuel == FUEL_OIL:
            series = await self.client.heating_oil_latest(self.country)
        elif fuel == FUEL_LPG:
            series = await self.client.lpg_latest(self.country)
        elif fuel == FUEL_PELLETS:
            series = await self.client.pellets(
                settings.get(CONF_PELLET_REGION, PELLET_REGION_NATIONAL),
                settings.get(CONF_PELLET_QUANTITY, DEFAULT_PELLET_QUANTITY),
            )
        else:
            series = await self.client.natural_gas(
                self.country, settings.get(CONF_GAS_BAND, DEFAULT_GAS_BAND)
            )
        price = FuelPrice.from_series(fuel, series)

        cached = self._cached(fuel)
        if cached and fuel != FUEL_GAS:
            # Oil, LPG and pellet prices are final once published, so the history
            # can grow beyond what the source still lists. Gas values are
            # estimates that are recalculated, so they are always replaced.
            price.history = _merge(cached.history, price.history)
        return price

    async def _async_update_data(self) -> dict[str, FuelPrice]:
        fuels = self.fuels
        results = await asyncio.gather(
            *(self._fetch(fuel) for fuel in fuels), return_exceptions=True
        )

        data: dict[str, FuelPrice] = {}
        failed: list[str] = []
        for fuel, result in zip(fuels, results, strict=True):
            if isinstance(result, FuelPrice):
                data[fuel] = result
                self._remember(result)
                continue
            if not isinstance(result, SOURCE_ERRORS):
                raise result
            _LOGGER.warning("Could not update %s prices: %s", fuel, result)
            if (cached := self._cached(fuel)) is not None:
                cached.stale = True
                data[fuel] = cached
            else:
                failed.append(fuel)

        if not data:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"fuels": ", ".join(failed)},
            )

        await self._async_update_daily_oil()
        self.last_fetched = dt_util.utcnow()
        await self._store.async_save(self._cache)
        bulletin = {fuel: data[fuel] for fuel in BULLETIN_FUELS if fuel in data}
        if bulletin and self._history_outdated(bulletin):
            self._schedule_history(bulletin)
        return data

    def _history_outdated(self, prices: dict[str, FuelPrice]) -> bool:
        stored = self._cache.get("oil_history")
        if not stored or stored.get("country") != self.country:
            return True
        # Caches written before LPG was added only cover heating oil.
        if not set(prices) <= set(stored.get("fuels", [FUEL_OIL])):
            return True
        fetched = dt_util.parse_datetime(stored.get("fetched", ""))
        if fetched is None or dt_util.utcnow() - fetched > OIL_HISTORY_MAX_AGE:
            return True
        # Without the week before, the change would refer to an older price. A
        # history read since then has that week, unless there was no bulletin.
        return any(
            price.missed_period(OIL_BULLETIN_INTERVAL) and fetched.date() < price.period
            for price in prices.values()
        )

    def _schedule_history(self, prices: dict[str, FuelPrice]) -> None:
        """Load the long Oil Bulletin history in the background, it takes a while."""
        if self._history_task is not None and not self._history_task.done():
            return
        self._history_task = self.config_entry.async_create_background_task(
            self.hass, self._async_load_history(prices), f"{DOMAIN}_oil_history"
        )

    async def _async_load_history(self, prices: dict[str, FuelPrice]) -> None:
        try:
            histories = await self.client.bulletin_history(self.country, list(prices))
        except SOURCE_ERRORS as err:
            _LOGGER.warning("Could not load the Oil Bulletin price history: %s", err)
            return

        # The task may finish before the refresh that started it has stored its
        # result, so merge into the objects that are (or will be) in self.data;
        # a later refresh may already have replaced them.
        current = self.data or {}
        for fuel, series in histories.items():
            price = current.get(fuel, prices[fuel])
            price.history = _merge(series.points, price.history)
            self._remember(price)
        # Remember when the full file was read so it is not downloaded again
        # too soon; the merged histories themselves are cached with the prices.
        self._cache["oil_history"] = {
            "country": self.country,
            "fuels": list(prices),
            "fetched": dt_util.utcnow().isoformat(),
        }
        await self._store.async_save(self._cache)

        if any(fuel in current for fuel in histories):
            self.async_set_updated_data(dict(current))

    async def async_remove_store(self) -> None:
        """Delete the cache when the entry is removed."""
        await self._store.async_remove()
