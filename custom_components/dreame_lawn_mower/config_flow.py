"""Config flow for Dreame lawn mower."""

from __future__ import annotations

from collections import Counter
from typing import Any, Literal

import voluptuous as vol
from aiohttp import ClientSession
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    DreameLawnMowerAuthError,
    DreameLawnMowerClient,
    DreameLawnMowerConnectionError,
    DreameLawnMowerDescriptor,
    DreameLawnMowerTwoFactorRequiredError,
)
from .const import (
    ACCOUNT_TYPE_DREAME,
    ACCOUNT_TYPE_OPTIONS,
    CONF_ACCOUNT_TYPE,
    CONF_COUNTRY,
    CONF_DID,
    CONF_GEOREFERENCE,
    CONF_HOST,
    CONF_MAC,
    CONF_MAP_BACKGROUND,
    CONF_MAP_LABEL_SCALE,
    CONF_MAP_MARKER_IMAGE,
    CONF_MAP_MARKER_SCALE,
    CONF_MAP_MOWING_PATH_STYLE,
    CONF_MAP_ROTATION,
    CONF_MAP_ROTATIONS,
    CONF_MAP_SPOT_AREA_STYLE,
    CONF_MAP_STROKE_SCALE,
    CONF_MAP_THEME,
    CONF_MODEL,
    CONF_NAME,
    CONF_NOTIFICATION_MODE,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_USERNAME,
    CONF_VIDEO_RETENTION,
    CONF_VIDEO_TRANSPORT,
    CONF_XP2P_LIBRARY_PATH,
    CONF_XP2P_RUNNER_COMMAND,
    CONF_XP2P_RUNNER_MODE,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    COUNTRY_OPTIONS,
    DEFAULT_COUNTRY,
    DEFAULT_MAP_BACKGROUND,
    DEFAULT_MAP_LABEL_SCALE,
    DEFAULT_MAP_MARKER_SCALE,
    DEFAULT_MAP_MOWING_PATH_STYLE,
    DEFAULT_MAP_ROTATION,
    DEFAULT_MAP_SPOT_AREA_STYLE,
    DEFAULT_MAP_STROKE_SCALE,
    DEFAULT_MAP_THEME,
    DEFAULT_NOTIFICATION_MODE,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DEFAULT_VIDEO_RETENTION,
    DEFAULT_VIDEO_TRANSPORT,
    DOMAIN,
    MAP_BACKGROUND_OPTIONS,
    MAP_MOWING_PATH_STYLE_OPTIONS,
    MAP_ROTATION_OPTIONS,
    MAP_SPOT_AREA_STYLE_OPTIONS,
    MAP_THEME_OPTIONS,
    MAX_MAP_LABEL_SCALE,
    MAX_SCAN_INTERVAL_SECONDS,
    MIN_MAP_LABEL_SCALE,
    MIN_SCAN_INTERVAL_SECONDS,
    NOTIFICATION_MODE_OPTIONS,
    VIDEO_RETENTION_OPTIONS,
    VIDEO_TRANSPORT_OPTIONS,
    XP2P_RUNNER_MODE_OPTIONS,
    XP2P_RUNNER_MODE_PROCESS,
)
from .map_preview import CONF_MAP_RESTART_PREVIEW, async_remove_restart_preview
from .mowing_automation_config import CONF_MOWING_AUTOMATION
from .mowing_automation_flow import MowingAutomationOptionsFlow
from .runtime_data import DreameLawnMowerConfigEntry

CONF_DEVICE = "device"


async def async_discover_devices(
    *,
    username: str,
    password: str,
    country: str,
    account_type: str,
    session: ClientSession,
) -> list[DreameLawnMowerDescriptor]:
    """Helper for device discovery, separated for easier testing."""
    return list(
        await DreameLawnMowerClient.async_discover_devices(
            username=username,
            password=password,
            country=country,
            account_type=account_type,
            session=session,
        )
    )


def auth_error_key(err: Exception) -> str:
    """Return a non-secret Home Assistant config-flow error key."""
    text = str(err).casefold()
    if "unsupported account type" in text:
        return "invalid_account_type"
    if any(marker in text for marker in ("country", "region", "location")):
        return "invalid_region"
    if any(
        marker in text
        for marker in (
            "connection",
            "connect",
            "dns",
            "host",
            "network",
            "ssl",
            "timeout",
            "timed out",
        )
    ):
        return "cannot_connect"
    return "cannot_auth"


class DreameLawnMowerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the Dreame lawn mower config flow."""

    VERSION = CONFIG_ENTRY_VERSION
    MINOR_VERSION = CONFIG_ENTRY_MINOR_VERSION

    def __init__(self) -> None:
        self._devices: dict[str, DreameLawnMowerDescriptor] = {}
        self._username = ""
        self._password = ""
        self._country = DEFAULT_COUNTRY
        self._account_type = ACCOUNT_TYPE_DREAME
        self._errors: dict[str, str] = {}

    @staticmethod
    def async_get_options_flow(
        config_entry: DreameLawnMowerConfigEntry,
    ) -> DreameLawnMowerOptionsFlow:
        """Return the options flow."""
        return DreameLawnMowerOptionsFlow(config_entry)

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle the initial config flow."""
        self._errors = {}

        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            self._country = user_input[CONF_COUNTRY]
            self._account_type = user_input[CONF_ACCOUNT_TYPE]

            try:
                devices = await async_discover_devices(
                    username=self._username,
                    password=self._password,
                    country=self._country,
                    account_type=self._account_type,
                    session=async_get_clientsession(self.hass),
                )
            except DreameLawnMowerTwoFactorRequiredError:
                self._errors["base"] = "2fa_required"
            except DreameLawnMowerAuthError as err:
                self._errors["base"] = auth_error_key(err)
            except DreameLawnMowerConnectionError:
                self._errors["base"] = "cannot_connect"
            else:
                if not devices:
                    self._errors["base"] = "no_devices"
                else:
                    configured_ids = self._async_current_ids()
                    self._devices = {
                        device.unique_id: device
                        for device in devices
                        if device.unique_id not in configured_ids
                    }
                    if not self._devices:
                        return self.async_abort(reason="already_configured")
                    if len(self._devices) == 1:
                        return await self._async_create_entry(
                            next(iter(self._devices.values()))
                        )
                    return await self.async_step_device()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACCOUNT_TYPE, default=self._account_type): vol.In(
                        ACCOUNT_TYPE_OPTIONS
                    ),
                    vol.Required(CONF_USERNAME, default=self._username): str,
                    vol.Required(CONF_PASSWORD, default=self._password): str,
                    vol.Required(
                        CONF_COUNTRY,
                        default=self._country,
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=COUNTRY_OPTIONS,
                            translation_key=CONF_COUNTRY,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            errors=self._errors,
        )

    async def async_step_device(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle selection when multiple mowers are discovered."""
        if user_input is not None:
            return await self._async_create_entry(
                self._devices[user_input[CONF_DEVICE]]
            )

        title_counts = Counter(device.title for device in self._devices.values())
        options = [
            selector.SelectOptionDict(
                value=unique_id,
                label=(
                    device.title
                    if title_counts[device.title] == 1
                    else f"{device.title} - {unique_id}"
                ),
            )
            for unique_id, device in self._devices.items()
        ]

        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_DEVICE): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=options)
                    )
                }
            ),
        )

    async def async_step_reauth(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle credential refresh."""
        return await self._async_connection_step(
            self._get_reauth_entry(), "reauth", user_input
        )

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Update the configured mower's connection without replacing its entry."""
        return await self._async_connection_step(
            self._get_reconfigure_entry(), "reconfigure", user_input
        )

    async def _async_connection_step(
        self,
        entry: DreameLawnMowerConfigEntry,
        step_id: Literal["reauth", "reconfigure"],
        user_input: dict[str, Any] | None,
    ) -> ConfigFlowResult:
        """Validate replacement credentials against the entry's existing mower."""
        self._errors = {}

        if user_input is not None:
            try:
                devices = await async_discover_devices(
                    username=user_input[CONF_USERNAME],
                    password=user_input[CONF_PASSWORD],
                    country=user_input[CONF_COUNTRY],
                    account_type=entry.data[CONF_ACCOUNT_TYPE],
                    session=async_get_clientsession(self.hass),
                )
            except DreameLawnMowerTwoFactorRequiredError:
                self._errors["base"] = "2fa_required"
            except DreameLawnMowerAuthError as err:
                self._errors["base"] = auth_error_key(err)
            except DreameLawnMowerConnectionError:
                self._errors["base"] = "cannot_connect"
            else:
                selected = next(
                    (item for item in devices if item.did == entry.data[CONF_DID]),
                    None,
                )
                if selected is None:
                    self._errors["base"] = "no_devices"
                else:
                    await self.async_set_unique_id(selected.unique_id)
                    self._abort_if_unique_id_mismatch(reason="wrong_device")
                    changed = self.hass.config_entries.async_update_entry(
                        entry,
                        data={
                            **entry.data,
                            CONF_USERNAME: user_input[CONF_USERNAME],
                            CONF_PASSWORD: user_input[CONF_PASSWORD],
                            CONF_COUNTRY: user_input[CONF_COUNTRY],
                            CONF_HOST: selected.host,
                            CONF_MAC: selected.mac,
                            CONF_MODEL: selected.model,
                            CONF_NAME: selected.name,
                            CONF_TOKEN: selected.token,
                        },
                    )
                    # The registered update listener owns changed-data reloads.
                    # Re-enabled accounts with unchanged credentials, and entries
                    # without a loaded listener, still need one explicit reload.
                    if not changed or not entry.update_listeners:
                        self.hass.config_entries.async_schedule_reload(entry.entry_id)
                    return self.async_abort(reason=f"{step_id}_successful")

        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME, default=entry.data[CONF_USERNAME]): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Required(
                        CONF_COUNTRY,
                        default=entry.data[CONF_COUNTRY],
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=COUNTRY_OPTIONS,
                            translation_key=CONF_COUNTRY,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            errors=self._errors,
        )

    async def _async_create_entry(
        self,
        descriptor: DreameLawnMowerDescriptor,
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(descriptor.unique_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=descriptor.title,
            description="default",
            description_placeholders={
                "guide": (
                    "https://github.com/EvotecIT/homeassistant-dreamelawnmower/"
                    "blob/main/docs/dashboard.md"
                ),
                "card": (
                    "https://my.home-assistant.io/redirect/marketplace_repository/"
                    "?owner=EvotecIT&repository=lovelace-lawn-mower-card&category=plugin"
                ),
            },
            data={
                CONF_ACCOUNT_TYPE: descriptor.account_type,
                CONF_COUNTRY: descriptor.country,
                CONF_DID: descriptor.did,
                CONF_HOST: descriptor.host,
                CONF_MAC: descriptor.mac,
                CONF_MODEL: descriptor.model,
                CONF_NAME: descriptor.name,
                CONF_PASSWORD: self._password,
                CONF_TOKEN: descriptor.token,
                CONF_USERNAME: self._username,
            },
        )


class DreameLawnMowerOptionsFlow(MowingAutomationOptionsFlow):
    """Handle integration options."""

    def __init__(self, config_entry: DreameLawnMowerConfigEntry) -> None:
        self._source_entry = config_entry
        self._entry_options = dict(config_entry.options)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Separate ordinary mower settings from the optional automation wizard."""
        return self.async_show_menu(
            step_id="init", menu_options=["settings", "mowing_automation"],
        )

    async def async_step_settings(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        if user_input is not None:
            options = dict(user_input)
            if CONF_MAP_ROTATION in options:
                options[CONF_MAP_ROTATION] = int(options[CONF_MAP_ROTATION])
            if CONF_MAP_ROTATIONS in self._entry_options:
                options[CONF_MAP_ROTATIONS] = self._entry_options[CONF_MAP_ROTATIONS]
            if self._entry_options.get(CONF_MAP_RESTART_PREVIEW) and not options.get(
                CONF_MAP_RESTART_PREVIEW
            ):
                await async_remove_restart_preview(
                    self.hass, self._source_entry
                )
            # Actions may change alignment while this form is open or while
            # preview cleanup awaits storage. Read after the final suspension
            # so saving options preserves the latest value, including absence.
            options.pop(CONF_GEOREFERENCE, None)
            current_options = self._source_entry.options
            if CONF_GEOREFERENCE in current_options:
                options[CONF_GEOREFERENCE] = current_options[CONF_GEOREFERENCE]
            if CONF_MOWING_AUTOMATION in current_options:
                options[CONF_MOWING_AUTOMATION] = current_options[
                    CONF_MOWING_AUTOMATION
                ]
            return self.async_create_entry(title="", data=options)

        video_transport = self._entry_options.get(
            CONF_VIDEO_TRANSPORT,
            DEFAULT_VIDEO_TRANSPORT,
        )
        if video_transport not in VIDEO_TRANSPORT_OPTIONS:
            video_transport = DEFAULT_VIDEO_TRANSPORT
        video_retention = self._entry_options.get(
            CONF_VIDEO_RETENTION,
            DEFAULT_VIDEO_RETENTION,
        )
        if video_retention not in VIDEO_RETENTION_OPTIONS:
            video_retention = DEFAULT_VIDEO_RETENTION
        notification_mode = self._entry_options.get(
            CONF_NOTIFICATION_MODE,
            DEFAULT_NOTIFICATION_MODE,
        )
        if notification_mode not in NOTIFICATION_MODE_OPTIONS:
            notification_mode = DEFAULT_NOTIFICATION_MODE

        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SCAN_INTERVAL,
                        default=self._entry_options.get(
                            CONF_SCAN_INTERVAL,
                            DEFAULT_SCAN_INTERVAL_SECONDS,
                        ),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(
                            min=MIN_SCAN_INTERVAL_SECONDS,
                            max=MAX_SCAN_INTERVAL_SECONDS,
                        ),
                    ),
                    vol.Optional(
                        CONF_MAP_LABEL_SCALE,
                        default=self._entry_options.get(
                            CONF_MAP_LABEL_SCALE,
                            DEFAULT_MAP_LABEL_SCALE,
                        ),
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(
                            min=MIN_MAP_LABEL_SCALE,
                            max=MAX_MAP_LABEL_SCALE,
                        ),
                    ),
                    vol.Optional(
                        CONF_MAP_RESTART_PREVIEW,
                        default=self._entry_options.get(
                            CONF_MAP_RESTART_PREVIEW, False
                        ),
                    ): bool,
                    vol.Optional(
                        CONF_MAP_ROTATION,
                        default=str(
                            self._entry_options.get(
                                CONF_MAP_ROTATION,
                                DEFAULT_MAP_ROTATION,
                            )
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[str(value) for value in MAP_ROTATION_OPTIONS],
                            translation_key=CONF_MAP_ROTATION,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_MAP_THEME,
                        default=self._entry_options.get(
                            CONF_MAP_THEME,
                            DEFAULT_MAP_THEME,
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(MAP_THEME_OPTIONS),
                            translation_key=CONF_MAP_THEME,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_MAP_BACKGROUND,
                        default=self._entry_options.get(
                            CONF_MAP_BACKGROUND,
                            DEFAULT_MAP_BACKGROUND,
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(MAP_BACKGROUND_OPTIONS),
                            translation_key=CONF_MAP_BACKGROUND,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_MAP_STROKE_SCALE,
                        default=self._entry_options.get(
                            CONF_MAP_STROKE_SCALE,
                            DEFAULT_MAP_STROKE_SCALE,
                        ),
                    ): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=3.0)),
                    vol.Optional(
                        CONF_MAP_MARKER_SCALE,
                        default=self._entry_options.get(
                            CONF_MAP_MARKER_SCALE,
                            DEFAULT_MAP_MARKER_SCALE,
                        ),
                    ): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=3.0)),
                    vol.Optional(
                        CONF_MAP_MARKER_IMAGE,
                        default=self._entry_options.get(CONF_MAP_MARKER_IMAGE, ""),
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.TEXT,
                        )
                    ),
                    vol.Optional(
                        CONF_MAP_SPOT_AREA_STYLE,
                        default=self._entry_options.get(
                            CONF_MAP_SPOT_AREA_STYLE,
                            DEFAULT_MAP_SPOT_AREA_STYLE,
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(MAP_SPOT_AREA_STYLE_OPTIONS),
                            translation_key=CONF_MAP_SPOT_AREA_STYLE,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_MAP_MOWING_PATH_STYLE,
                        default=self._entry_options.get(
                            CONF_MAP_MOWING_PATH_STYLE,
                            DEFAULT_MAP_MOWING_PATH_STYLE,
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(MAP_MOWING_PATH_STYLE_OPTIONS),
                            translation_key=CONF_MAP_MOWING_PATH_STYLE,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_NOTIFICATION_MODE,
                        default=notification_mode,
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(NOTIFICATION_MODE_OPTIONS),
                            translation_key=CONF_NOTIFICATION_MODE,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_VIDEO_RETENTION,
                        default=video_retention,
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(VIDEO_RETENTION_OPTIONS),
                            translation_key=CONF_VIDEO_RETENTION,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_VIDEO_TRANSPORT,
                        default=video_transport,
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(VIDEO_TRANSPORT_OPTIONS),
                            translation_key=CONF_VIDEO_TRANSPORT,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_XP2P_LIBRARY_PATH,
                        default=self._entry_options.get(
                            CONF_XP2P_LIBRARY_PATH,
                            "",
                        ),
                    ): str,
                    vol.Optional(
                        CONF_XP2P_RUNNER_COMMAND,
                        default=self._entry_options.get(
                            CONF_XP2P_RUNNER_COMMAND,
                            "",
                        ),
                    ): str,
                    vol.Optional(
                        CONF_XP2P_RUNNER_MODE,
                        default=self._entry_options.get(
                            CONF_XP2P_RUNNER_MODE,
                            XP2P_RUNNER_MODE_PROCESS,
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(XP2P_RUNNER_MODE_OPTIONS),
                            translation_key=CONF_XP2P_RUNNER_MODE,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )
