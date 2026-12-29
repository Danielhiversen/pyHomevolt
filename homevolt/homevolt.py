"""Main Homevolt class for connecting to EMS devices."""

from __future__ import annotations

import asyncio
import base64
import logging
import types
from typing import Any

import aiohttp

from .const import (
    CONTROLLABLE_SCHEDULE_TYPE,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_READ_TIMEOUT,
    ENDPOINT_CONSOLE,
    ENDPOINT_EMS,
    ENDPOINT_PARAMS,
    ENDPOINT_SCHEDULE,
    RETRY_BACKOFF_FACTOR,
    RETRY_COUNT,
    RETRY_STATUS_CODES,
    SCHEDULE_TYPE,
    WRITABLE_BATTERY_PARAMETERS,
)
from .exceptions import (
    HomevoltAuthenticationError,
    HomevoltCommandOutcomeUnknownError,
    HomevoltCommandRejectedError,
    HomevoltCommandVerificationError,
    HomevoltConnectionError,
    HomevoltDataError,
)
from .models import DeviceMetadata, Sensor

_LOGGER = logging.getLogger(__name__)


def _basic_auth_header(user: str, password: str) -> str:
    """Return the value of an HTTP Basic Authorization header.

    aiohttp 3.14 deprecates aiohttp.BasicAuth and the auth argument, so the
    header is built here instead, which also works on older aiohttp releases.
    """
    credentials = f"{user}:{password}".encode("latin1")
    return "Basic " + base64.b64encode(credentials).decode("ascii")


def _sum_phase_power(phases: list[dict[str, Any]]) -> int | float:
    """Sum available phase power readings."""
    return sum(phase.get("power") or 0 for phase in phases)


def _coerce_optional_int(value: Any) -> int | None:
    """Coerce a device value to int, returning None for missing or invalid data."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _coerce_schedule_mode(value: Any) -> int | None:
    """Coerce a device schedule mode when it matches a known mode identifier."""
    mode = _coerce_optional_int(value)
    return mode if mode in SCHEDULE_TYPE else None


def _coerce_caller_int(name: str, value: Any) -> int:
    """Validate and coerce a caller-provided whole-number parameter."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or (isinstance(value, float) and not value.is_integer())
    ):
        raise HomevoltDataError(f"{name} is invalid")
    return int(value)


_SUPPORTED_MANUAL_PARAMETERS = frozenset(
    {
        "setpoint",
        "max_charge",
        "max_discharge",
        "min",
        "max",
        "min_soc",
        "max_soc",
        "import_limit",
        "export_limit",
        "grid_import_limit",
        "grid_export_limit",
        "offline",
    }
)


class Homevolt:
    """Main class for interacting with Homevolt EMS devices."""

    def __init__(
        self,
        host: str,
        password: str | None = None,
        websession: aiohttp.ClientSession | None = None,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
    ) -> None:
        """Initialize the Homevolt connection.

        Args:
            host: Hostname or IP address of the Homevolt device
            password: Optional password for authentication
            websession: Optional aiohttp ClientSession. If not provided, one will be created.
            connect_timeout: Seconds to wait for establishing a connection.
            read_timeout: Seconds to wait for reading response data.
        """
        if not host.startswith("http"):
            host = f"http://{host}"
        self.base_url = host
        self._password = password
        self._websession = websession
        self._own_session = websession is None
        self._headers = (
            {"Authorization": _basic_auth_header("admin", password)} if password else None
        )
        self._timeout = aiohttp.ClientTimeout(
            total=connect_timeout + read_timeout,
            connect=connect_timeout,
            sock_read=read_timeout,
        )
        self._control_lock = asyncio.Lock()

        self.unique_id: str | None = None
        self.sensors: dict[str, Sensor] = {}
        self.device_metadata: dict[str, DeviceMetadata] = {}
        self.current_schedule: dict[str, Any] | None = None

        self.schedule: dict[str, int | None] = {
            "mode": None,
            "setpoint": None,
            "max_charge": None,
            "max_discharge": None,
            "min_soc": None,
            "max_soc": None,
            "grid_import_limit": None,
            "grid_export_limit": None,
            "threshold_high": None,
            "threshold_low": None,
            "freq_reg_droop_up": None,
            "freq_reg_droop_down": None,
        }

    @property
    def schedule_mode(self) -> int | None:
        """Get current schedule mode (0-9), or None for an unknown mode."""
        return self.schedule["mode"]

    @property
    def local_mode_enabled(self) -> bool:
        """Check if local mode is enabled."""
        if self.current_schedule is None:
            return False
        return bool(self.current_schedule.get("local_mode", False))

    @property
    def battery_parameters_writable(self) -> bool:
        """Check whether the current manual entry supports partial parameter writes."""
        return bool(self.writable_battery_parameters)

    @property
    def writable_battery_parameters(self) -> frozenset[str]:
        """Return parameters independently writable for the current schedule."""
        if not self.local_mode_enabled or self.current_schedule is None:
            return frozenset()
        if self.current_schedule.get("schedule_id") != "Manual Schedule":
            return frozenset()
        schedule_entries = self.current_schedule.get("schedule")
        if not isinstance(schedule_entries, list) or len(schedule_entries) != 1:
            return frozenset()
        schedule_entry = schedule_entries[0]
        if not isinstance(schedule_entry, dict):
            return frozenset()
        mode = _coerce_schedule_mode(schedule_entry.get("type"))
        if mode is None:
            return frozenset()
        params = schedule_entry.get("params")
        if not isinstance(params, dict):
            return frozenset()
        if any(
            value is not None and key not in _SUPPORTED_MANUAL_PARAMETERS
            for key, value in params.items()
        ):
            return frozenset()
        return WRITABLE_BATTERY_PARAMETERS.get(mode, frozenset())

    @property
    def schedule_setpoint(self) -> int | None:
        """Get current schedule power setpoint."""
        return self.schedule["setpoint"]

    @property
    def schedule_max_charge(self) -> int | None:
        """Get current schedule max charge power."""
        return self.schedule["max_charge"]

    @property
    def schedule_max_discharge(self) -> int | None:
        """Get current schedule max discharge power."""
        return self.schedule["max_discharge"]

    @property
    def schedule_min_soc(self) -> int | None:
        """Get current schedule minimum state of charge."""
        return self.schedule["min_soc"]

    @property
    def schedule_max_soc(self) -> int | None:
        """Get current schedule maximum state of charge."""
        return self.schedule["max_soc"]

    @property
    def schedule_grid_import_limit(self) -> int | None:
        """Get current grid import limit."""
        return self.schedule["grid_import_limit"]

    @property
    def schedule_grid_export_limit(self) -> int | None:
        """Get current grid export limit."""
        return self.schedule["grid_export_limit"]

    async def update_info(self) -> None:
        """Fetch and update all device information."""
        await self._ensure_session()
        await self.fetch_ems_data()
        await self.fetch_schedule_data()

    async def close_connection(self) -> None:
        """Close the connection and clean up resources."""
        if self._own_session and self._websession:
            await self._websession.close()
            self._websession = None

    async def _ensure_session(self) -> None:
        """Ensure a websession exists."""
        if self._websession is None:
            self._websession = aiohttp.ClientSession()
            self._own_session = True

    async def __aenter__(self) -> Homevolt:
        """Async context manager entry."""
        await self._ensure_session()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Async context manager exit."""
        await self.close_connection()

    async def _get_json(self, url: str) -> Any:
        """GET a URL with retries and return the parsed JSON body.

        Retries on timeouts, client errors, and transient HTTP status codes
        (502/503/504) with exponential backoff. Never retries 401.
        """
        await self._ensure_session()
        assert self._websession is not None
        last_err: Exception | None = None
        for attempt in range(RETRY_COUNT + 1):
            try:
                async with self._websession.get(
                    url, headers=self._headers, timeout=self._timeout
                ) as response:
                    if response.status == 401:
                        raise HomevoltAuthenticationError("Authentication failed")
                    response.raise_for_status()
                    try:
                        return await response.json()
                    except (aiohttp.ContentTypeError, ValueError) as err:
                        raise HomevoltDataError(f"Failed to parse data: {err}") from err
            except HomevoltAuthenticationError:
                raise
            except HomevoltDataError:
                raise
            except (TimeoutError, aiohttp.ClientError) as err:
                if (
                    isinstance(err, aiohttp.ClientResponseError)
                    and err.status not in RETRY_STATUS_CODES
                ):
                    raise HomevoltConnectionError(f"Failed to connect to device: {err}") from err
                last_err = err
                if attempt < RETRY_COUNT:
                    delay = RETRY_BACKOFF_FACTOR * (2**attempt)
                    _LOGGER.debug(
                        "Request to %s failed (%s), retrying in %.1fs (attempt %d/%d)",
                        url,
                        err,
                        delay,
                        attempt + 1,
                        RETRY_COUNT,
                    )
                    await asyncio.sleep(delay)
        raise HomevoltConnectionError(f"Failed to connect to device: {last_err}") from last_err

    async def _post(self, url: str, data: dict[str, str]) -> str:
        """POST one mutation without risking an ambiguous duplicate."""
        await self._ensure_session()
        assert self._websession is not None
        try:
            async with self._websession.post(
                url, data=data, headers=self._headers, timeout=self._timeout
            ) as response:
                if response.status == 401:
                    raise HomevoltAuthenticationError("Authentication failed")
                response.raise_for_status()
                return await response.text()
        except HomevoltAuthenticationError:
            raise
        except (TimeoutError, aiohttp.ClientConnectionError) as err:
            raise HomevoltCommandOutcomeUnknownError(f"Mutation outcome is unknown: {err}") from err
        except aiohttp.ClientError as err:
            raise HomevoltConnectionError(f"Failed to connect to device: {err}") from err

    async def fetch_ems_data(self) -> None:
        """Fetch EMS data from the device."""
        url = f"{self.base_url}{ENDPOINT_EMS}"
        ems_data = await self._get_json(url)
        _LOGGER.debug("EMS Data: %s", ems_data)
        self._parse_ems_data(ems_data)

    async def fetch_schedule_data(self) -> None:
        """Fetch schedule data from the device."""
        url = f"{self.base_url}{ENDPOINT_SCHEDULE}"
        schedule_data = await self._get_json(url)
        _LOGGER.debug("Schedule Data: %s", schedule_data)
        self._parse_schedule_data(schedule_data)

    async def _fetch_schedule_after_mutation(self) -> None:
        """Refresh state after a mutation whose acceptance may be ambiguous."""
        try:
            await self.fetch_schedule_data()
        except (HomevoltConnectionError, HomevoltDataError) as err:
            raise HomevoltCommandOutcomeUnknownError(
                f"Command was sent but schedule read-back failed: {err}"
            ) from err

    async def set_battery_parameters(
        self,
        setpoint: int | float | None = None,
        max_charge: int | float | None = None,
        max_discharge: int | float | None = None,
        min_soc: int | float | None = None,
        max_soc: int | float | None = None,
        grid_import_limit: int | float | None = None,
        grid_export_limit: int | float | None = None,
    ) -> None:
        """Update one or more parameters on the current manual schedule entry.

        Local mode must already be enabled and exactly one schedule entry must exist.
        Only parameters independently writable in the current mode are accepted.
        Omitted writable parameters retain their current values.

        Args:
            setpoint: Power setpoint (W)
            max_charge: Max charging power (W)
            max_discharge: Max discharging power (W)
            min_soc: Minimum state of charge (%)
            max_soc: Maximum state of charge (%)
            grid_import_limit: Optional grid import limit (W)
            grid_export_limit: Optional grid export limit (W)
        """
        async with self._control_lock:
            await self._set_battery_parameters(
                setpoint=setpoint,
                max_charge=max_charge,
                max_discharge=max_discharge,
                min_soc=min_soc,
                max_soc=max_soc,
                grid_import_limit=grid_import_limit,
                grid_export_limit=grid_export_limit,
            )

    async def _set_battery_parameters(
        self,
        setpoint: int | float | None = None,
        max_charge: int | float | None = None,
        max_discharge: int | float | None = None,
        min_soc: int | float | None = None,
        max_soc: int | float | None = None,
        grid_import_limit: int | float | None = None,
        grid_export_limit: int | float | None = None,
    ) -> None:
        """Update battery parameters while holding the control lock.

        Args:
            setpoint: Power setpoint (W)
            max_charge: Max charging power (W)
            max_discharge: Max discharging power (W)
            min_soc: Minimum state of charge (%)
            max_soc: Maximum state of charge (%)
            grid_import_limit: Optional grid import limit (W)
            grid_export_limit: Optional grid export limit (W)
        """
        await self._ensure_session()
        assert self._websession is not None

        if not self.local_mode_enabled:
            raise HomevoltDataError("Local mode must be enabled before battery control")
        assert self.current_schedule is not None
        schedule_entries = self.current_schedule.get("schedule")
        if (
            self.current_schedule.get("schedule_id") != "Manual Schedule"
            or not isinstance(schedule_entries, list)
            or len(schedule_entries) != 1
        ):
            raise HomevoltDataError("Battery parameters require exactly one Manual Schedule entry")
        schedule_entry = schedule_entries[0]
        if not isinstance(schedule_entry, dict):
            raise HomevoltDataError("Manual Schedule entry is invalid")
        mode_int = _coerce_schedule_mode(schedule_entry.get("type"))
        if mode_int is None:
            raise HomevoltDataError("Manual Schedule mode is invalid")
        if mode_int == 0:
            raise HomevoltDataError("Battery parameters are ignored in idle mode")
        requested_parameters = {
            name
            for name, value in {
                "setpoint": setpoint,
                "max_charge": max_charge,
                "max_discharge": max_discharge,
                "min_soc": min_soc,
                "max_soc": max_soc,
                "grid_import_limit": grid_import_limit,
                "grid_export_limit": grid_export_limit,
            }.items()
            if value is not None
        }
        invalid_for_mode = sorted(
            requested_parameters - WRITABLE_BATTERY_PARAMETERS.get(mode_int, frozenset())
        )
        if invalid_for_mode:
            raise HomevoltDataError(
                f"{', '.join(invalid_for_mode)} cannot be written independently in mode {mode_int}"
            )
        writable_parameters = WRITABLE_BATTERY_PARAMETERS.get(mode_int, frozenset())
        params = schedule_entry.get("params")
        if not isinstance(params, dict):
            raise HomevoltDataError("Manual Schedule parameters are missing")
        unsupported_parameters = sorted(
            key
            for key, value in params.items()
            if value is not None and key not in _SUPPORTED_MANUAL_PARAMETERS
        )
        if unsupported_parameters:
            raise HomevoltDataError(
                "Cannot preserve unsupported Manual Schedule parameters: "
                f"{', '.join(unsupported_parameters)}"
            )

        setpoint_val = (
            (
                _coerce_caller_int("setpoint", setpoint)
                if setpoint is not None
                else _coerce_optional_int(self.schedule["setpoint"])
            )
            if "setpoint" in writable_parameters
            else None
        )

        max_charge_val = (
            (
                _coerce_caller_int("max_charge", max_charge)
                if max_charge is not None
                else _coerce_optional_int(self.schedule["max_charge"])
            )
            if "max_charge" in writable_parameters
            else None
        )

        max_discharge_val = (
            (
                _coerce_caller_int("max_discharge", max_discharge)
                if max_discharge is not None
                else _coerce_optional_int(self.schedule["max_discharge"])
            )
            if "max_discharge" in writable_parameters
            else None
        )

        min_soc_val = (
            (
                _coerce_caller_int("min_soc", min_soc)
                if min_soc is not None
                else _coerce_optional_int(self.schedule["min_soc"])
            )
            if "min_soc" in writable_parameters
            else None
        )

        max_soc_val = (
            (
                _coerce_caller_int("max_soc", max_soc)
                if max_soc is not None
                else _coerce_optional_int(self.schedule["max_soc"])
            )
            if "max_soc" in writable_parameters
            else None
        )

        grid_import_limit_val = (
            (
                _coerce_caller_int("grid_import_limit", grid_import_limit)
                if grid_import_limit is not None
                else _coerce_optional_int(self.schedule["grid_import_limit"])
            )
            if "grid_import_limit" in writable_parameters
            else None
        )

        grid_export_limit_val = (
            (
                _coerce_caller_int("grid_export_limit", grid_export_limit)
                if grid_export_limit is not None
                else _coerce_optional_int(self.schedule["grid_export_limit"])
            )
            if "grid_export_limit" in writable_parameters
            else None
        )

        nonnegative_parameters = {
            "setpoint": setpoint_val,
            "max_charge": max_charge_val,
            "max_discharge": max_discharge_val,
            "grid_import_limit": grid_import_limit_val,
            "grid_export_limit": grid_export_limit_val,
        }
        invalid_parameters = sorted(
            key for key, value in nonnegative_parameters.items() if value is not None and value < 0
        )
        if min_soc_val is not None and not 0 <= min_soc_val <= 100:
            invalid_parameters.append("min_soc")
        if max_soc_val is not None and not 0 <= max_soc_val <= 100:
            invalid_parameters.append("max_soc")
        if invalid_parameters:
            raise HomevoltDataError(
                f"Battery control parameters are invalid: {', '.join(invalid_parameters)}"
            )
        if min_soc_val is not None and max_soc_val is not None and min_soc_val > max_soc_val:
            raise HomevoltDataError("Minimum state of charge cannot exceed maximum state of charge")

        command = self._build_sched_set_command(
            mode_int=mode_int,
            setpoint=setpoint_val,
            max_charge=max_charge_val,
            max_discharge=max_discharge_val,
            min_soc=min_soc_val,
            max_soc=max_soc_val,
            grid_import_limit=grid_import_limit_val,
            grid_export_limit=grid_export_limit_val,
        )
        _LOGGER.debug("Sending battery control command: %s", command)
        outcome_unknown: HomevoltCommandOutcomeUnknownError | None = None
        try:
            await self._post_console_command(command)
        except HomevoltCommandOutcomeUnknownError as err:
            outcome_unknown = err
            try:
                await self.fetch_schedule_data()
            except (HomevoltConnectionError, HomevoltDataError):
                raise err
        else:
            await self._fetch_schedule_after_mutation()
        expected_parameters = {
            "setpoint": setpoint_val,
            "max_charge": max_charge_val,
            "max_discharge": max_discharge_val,
            "min_soc": min_soc_val,
            "max_soc": max_soc_val,
            "grid_import_limit": grid_import_limit_val,
            "grid_export_limit": grid_export_limit_val,
        }
        for name in requested_parameters:
            observed = self.schedule[name]
            expected = expected_parameters[name]
            if observed != expected:
                if outcome_unknown is not None:
                    raise outcome_unknown
                raise HomevoltCommandVerificationError(
                    f"Device reported {name} {observed}; requested {expected}"
                )

    async def set_battery_mode(
        self,
        mode: str,
    ) -> None:
        """Replace the current schedule with an immediate operational mode.

        Local mode must already be enabled. Parameters independently writable in the
        target mode are carried into the replacement schedule on a best-effort basis.

        Args:
            mode: Operational mode string such as ``idle`` or ``inverter_charge``.
        """
        async with self._control_lock:
            await self._set_battery_mode(mode)

    async def _set_battery_mode(self, mode: str) -> None:
        """Set battery mode while holding the control lock."""
        await self._ensure_session()
        assert self._websession is not None

        if not self.local_mode_enabled:
            raise HomevoltDataError("Local mode must be enabled before battery control")

        # Create reverse mapping for validation
        valid_modes = {v: k for k, v in CONTROLLABLE_SCHEDULE_TYPE.items()}
        if mode not in valid_modes:
            raise HomevoltDataError(
                f"Invalid mode '{mode}'. Must be one of: {', '.join(valid_modes.keys())}"
            )
        mode_int = valid_modes[mode]
        writable_parameters = WRITABLE_BATTERY_PARAMETERS[mode_int]
        expected_parameters = {
            name: _coerce_optional_int(self.schedule[name]) for name in writable_parameters
        }
        command = self._build_sched_set_command(
            mode_int=mode_int,
            setpoint=expected_parameters.get("setpoint"),
            max_charge=expected_parameters.get("max_charge"),
            max_discharge=expected_parameters.get("max_discharge"),
            min_soc=expected_parameters.get("min_soc"),
            max_soc=expected_parameters.get("max_soc"),
            grid_import_limit=expected_parameters.get("grid_import_limit"),
            grid_export_limit=expected_parameters.get("grid_export_limit"),
        )
        _LOGGER.debug("Sending battery control command: %s", command)
        outcome_unknown: HomevoltCommandOutcomeUnknownError | None = None
        try:
            await self._post_console_command(command)
        except HomevoltCommandOutcomeUnknownError as err:
            outcome_unknown = err
            try:
                await self.fetch_schedule_data()
            except (HomevoltConnectionError, HomevoltDataError):
                raise err
        else:
            await self._fetch_schedule_after_mutation()
        if self.schedule["mode"] != mode_int:
            if outcome_unknown is not None:
                raise outcome_unknown
            raise HomevoltCommandVerificationError(
                f"Device reported mode {self.schedule['mode']} after requesting {mode_int}"
            )

    async def enable_local_mode(self) -> None:
        """Enable local mode for battery control."""
        async with self._control_lock:
            await self._set_local_mode(1)

    async def disable_local_mode(self) -> None:
        """Disable local mode for battery control."""
        async with self._control_lock:
            await self._set_local_mode(0)

    async def _set_local_mode(self, value: int) -> None:
        """Set local mode parameter.

        Args:
            value: 1 to enable, 0 to disable
        """
        await self._ensure_session()
        assert self._websession is not None

        url = f"{self.base_url}{ENDPOINT_PARAMS}"
        data = {
            "k": "settings_local",
            "v": "true" if value else "false",
            "store": "0",
        }

        expected = bool(value)
        outcome_unknown: HomevoltCommandOutcomeUnknownError | None = None
        try:
            await self._post(url, data)
        except HomevoltCommandOutcomeUnknownError as err:
            outcome_unknown = err
            try:
                await self.fetch_schedule_data()
            except (HomevoltConnectionError, HomevoltDataError):
                raise err
        except HomevoltConnectionError as err:
            raise HomevoltConnectionError(f"Failed to set local mode: {err}") from err
        else:
            await self._fetch_schedule_after_mutation()
        _LOGGER.debug("Local mode set to %s", value)
        if self.local_mode_enabled is not expected:
            if outcome_unknown is not None:
                raise outcome_unknown
            raise HomevoltCommandVerificationError(
                f"Device reported local mode {self.local_mode_enabled}; requested {expected}"
            )

    def _build_sched_set_command(
        self,
        mode_int: int,
        setpoint: int | None,
        max_charge: int | None,
        max_discharge: int | None,
        min_soc: int | None,
        max_soc: int | None,
        grid_import_limit: int | None,
        grid_export_limit: int | None,
    ) -> str:
        """Build a sched_set console command."""
        cmd_parts = [f"sched_set {mode_int}"]
        if setpoint is not None:
            cmd_parts.append(f"-s {setpoint}")
        if max_charge is not None:
            cmd_parts.append(f"-c {max_charge}")
        if max_discharge is not None:
            cmd_parts.append(f"-d {max_discharge}")
        if min_soc is not None:
            cmd_parts.append(f"--min {min_soc}")
        if max_soc is not None:
            cmd_parts.append(f"--max {max_soc}")
        if grid_import_limit is not None:
            cmd_parts.append(f"-l {grid_import_limit}")
        if grid_export_limit is not None:
            cmd_parts.append(f"-x {grid_export_limit}")
        return " ".join(cmd_parts)

    async def _post_console_command(self, command: str) -> str:
        """Send a console command using the form payload expected by the device."""
        url = f"{self.base_url}{ENDPOINT_CONSOLE}"
        data = {"cmd": command}

        try:
            response = await self._post(url, data)
        except HomevoltCommandOutcomeUnknownError:
            raise
        except HomevoltConnectionError as err:
            raise HomevoltConnectionError(f"Failed to send console command: {err}") from err
        normalized_response = response.strip().casefold()
        if normalized_response.startswith(("error", "failed")) or any(
            marker in normalized_response
            for marker in ("invalid arguments", "unknown command", "not recognized")
        ):
            raise HomevoltCommandRejectedError(response.strip())
        _LOGGER.debug("Console command sent successfully")
        return response

    def _parse_ems_data(self, ems_data: dict[str, Any]) -> None:
        """Parse EMS JSON response."""
        if not ems_data.get("ems") or not ems_data["ems"]:
            raise HomevoltDataError("No EMS data found in response")

        device_id = str(ems_data["ems"][0]["ecu_id"])
        self.unique_id = device_id
        ems_device_id = f"ems_{device_id}"

        self.device_metadata = {
            ems_device_id: DeviceMetadata(name=f"EMS {device_id}", model="EMS"),
        }

        self.sensors = {}

        ems = ems_data["ems"][0]
        self.sensors.update(
            {
                "L1 Voltage": Sensor(
                    value=ems["ems_voltage"]["l1"] / 10,
                    type="l1_voltage",
                    device_identifier=ems_device_id,
                ),
                "L2 Voltage": Sensor(
                    value=ems["ems_voltage"]["l2"] / 10,
                    type="l2_voltage",
                    device_identifier=ems_device_id,
                ),
                "L3 Voltage": Sensor(
                    value=ems["ems_voltage"]["l3"] / 10,
                    type="l3_voltage",
                    device_identifier=ems_device_id,
                ),
                "L1_L2 Voltage": Sensor(
                    value=ems["ems_voltage"]["l1_l2"] / 10,
                    type="l1_l2_voltage",
                    device_identifier=ems_device_id,
                ),
                "L2_L3 Voltage": Sensor(
                    value=ems["ems_voltage"]["l2_l3"] / 10,
                    type="l2_l3_voltage",
                    device_identifier=ems_device_id,
                ),
                "L3_L1 Voltage": Sensor(
                    value=ems["ems_voltage"]["l3_l1"] / 10,
                    type="l3_l1_voltage",
                    device_identifier=ems_device_id,
                ),
                "L1 Current": Sensor(
                    value=ems["ems_current"]["l1"],
                    type="l1_current",
                    device_identifier=ems_device_id,
                ),
                "L2 Current": Sensor(
                    value=ems["ems_current"]["l2"],
                    type="l2_current",
                    device_identifier=ems_device_id,
                ),
                "L3 Current": Sensor(
                    value=ems["ems_current"]["l3"],
                    type="l3_current",
                    device_identifier=ems_device_id,
                ),
                "System Temperature": Sensor(
                    value=ems["ems_data"]["sys_temp"] / 10.0,
                    type="system_temperature",
                    device_identifier=ems_device_id,
                ),
                "Energy imported": Sensor(
                    value=ems["ems_aggregate"]["imported_kwh"],
                    type="energy_imported",
                    device_identifier=ems_device_id,
                ),
                "Energy exported": Sensor(
                    value=ems["ems_aggregate"]["exported_kwh"],
                    type="energy_exported",
                    device_identifier=ems_device_id,
                ),
                "Available Charging Power": Sensor(
                    value=ems["ems_prediction"]["avail_ch_pwr"],
                    type="available_charging_power",
                    device_identifier=ems_device_id,
                ),
                "Available Discharge Power": Sensor(
                    value=ems["ems_prediction"]["avail_di_pwr"],
                    type="available_discharge_power",
                    device_identifier=ems_device_id,
                ),
                "Available Charging Energy": Sensor(
                    value=ems["ems_prediction"]["avail_ch_energy"],
                    type="available_charging_energy",
                    device_identifier=ems_device_id,
                ),
                "Available Discharge Energy": Sensor(
                    value=ems["ems_prediction"]["avail_di_energy"],
                    type="available_discharge_energy",
                    device_identifier=ems_device_id,
                ),
                "Power": Sensor(
                    value=ems["ems_data"]["power"],
                    type="power",
                    device_identifier=ems_device_id,
                ),
                "Frequency": Sensor(
                    value=ems["ems_data"]["frequency"],
                    type="frequency",
                    device_identifier=ems_device_id,
                ),
                "State of Charge": Sensor(
                    value=ems["ems_data"]["soc_avg"] / 100,
                    type="state_of_charge",
                    device_identifier=ems_device_id,
                ),
            }
        )

        for bat_id, battery in enumerate(ems.get("bms_data", [])):
            battery_device_id = f"battery_{bat_id}"
            self.device_metadata[battery_device_id] = DeviceMetadata(
                name=f"Battery blade {bat_id}",
                model="Battery blade",
            )
            if "soc" in battery:
                self.sensors[f"Homevolt battery {bat_id}"] = Sensor(
                    value=battery["soc"] / 100,
                    type="state_of_charge",
                    device_identifier=battery_device_id,
                )
            if "tmin" in battery:
                self.sensors[f"Homevolt battery {bat_id} tmin"] = Sensor(
                    value=battery["tmin"] / 10,
                    type="tmin",
                    device_identifier=battery_device_id,
                )
            if "tmax" in battery:
                self.sensors[f"Homevolt battery {bat_id} tmax"] = Sensor(
                    value=battery["tmax"] / 10,
                    type="tmax",
                    device_identifier=battery_device_id,
                )
            if "cycle_count" in battery:
                self.sensors[f"Homevolt battery {bat_id} charge cycles"] = Sensor(
                    value=battery["cycle_count"],
                    type="charge_cycles",
                    device_identifier=battery_device_id,
                )
            if "voltage" in battery:
                self.sensors[f"Homevolt battery {bat_id} voltage"] = Sensor(
                    value=battery["voltage"] / 100,
                    type="voltage",
                    device_identifier=battery_device_id,
                )
            if "current" in battery:
                self.sensors[f"Homevolt battery {bat_id} current"] = Sensor(
                    value=battery["current"],
                    type="current",
                    device_identifier=battery_device_id,
                )
            if "power" in battery:
                self.sensors[f"Homevolt battery {bat_id} power"] = Sensor(
                    value=battery["power"],
                    type="power",
                    device_identifier=battery_device_id,
                )
            if "soh" in battery:
                self.sensors[f"Homevolt battery {bat_id} soh"] = Sensor(
                    value=battery["soh"] / 100,
                    type="soh",
                    device_identifier=battery_device_id,
                )

        for sensor in ems_data.get("sensors", []):
            if not sensor.get("available"):
                continue

            if sensor_type := sensor.get("sensor_type"):
                if sensor_type == "ems":
                    continue
                function = sensor.get("function", "")

            elif sensor_type := sensor.get("type"):
                function = ""
            else:
                continue

            sensor_device_id = sensor.get("euid")

            if not sensor_device_id:
                continue
            self.device_metadata[sensor_device_id] = DeviceMetadata(
                name=f"{str(sensor_type).title()} {function.title()} Sensor".replace(
                    "  ", " "
                ).replace("_", " "),
                model=sensor_type,
            )

            # Newer firmware reports the hardware ("pulse_ct", "virtual") as
            # sensor_type and the role ("grid", "solar", "load") as function. Key
            # the sensors by role so two clamps of the same hardware do not
            # overwrite each other and the keys match older firmware.
            key = function or sensor_type

            total_power = _sum_phase_power(sensor.get("phase", []))

            self.sensors[f"Power {key}"] = Sensor(
                value=total_power,
                type="power",
                device_identifier=sensor_device_id,
            )
            self.sensors[f"Energy imported {key}"] = Sensor(
                value=sensor.get("energy_imported", 0),
                type="energy_imported",
                device_identifier=sensor_device_id,
            )
            self.sensors[f"Energy exported {key}"] = Sensor(
                value=sensor.get("energy_exported", 0),
                type="energy_exported",
                device_identifier=sensor_device_id,
            )
            self.sensors[f"RSSI {key}"] = Sensor(
                value=sensor.get("rssi"),
                type="rssi",
                device_identifier=sensor_device_id,
            )
            self.sensors[f"Average RSSI {key}"] = Sensor(
                value=sensor.get("average_rssi"),
                type="average_rssi",
                device_identifier=sensor_device_id,
            )

            for phase_name, phase in zip(["L1", "L2", "L3"], sensor.get("phase", [])):
                phase_lower = phase_name.lower()
                self.sensors[f"{phase_name} Voltage {key}"] = Sensor(
                    value=phase.get("voltage"),
                    type=f"{phase_lower}_voltage",
                    device_identifier=sensor_device_id,
                )
                self.sensors[f"{phase_name} Current {key}"] = Sensor(
                    value=phase.get("amp"),
                    type=f"{phase_lower}_current",
                    device_identifier=sensor_device_id,
                )
                self.sensors[f"{phase_name} Power {key}"] = Sensor(
                    value=phase.get("power"),
                    type=f"{phase_lower}_power",
                    device_identifier=sensor_device_id,
                )

    def _parse_schedule_data(self, schedule_data: dict[str, Any]) -> None:
        """Parse schedule JSON response and track battery control state."""
        self.current_schedule = schedule_data

        schedule: dict[str, Any] = (
            schedule_data.get("schedule", [{}])[0]
            if schedule_data.get("schedule")
            else {"type": -1, "params": {}}
        )

        params: dict[str, Any] = schedule.get("params", {})

        # Track current battery control state
        schedule_mode = _coerce_schedule_mode(schedule.get("type"))
        self.schedule["mode"] = schedule_mode
        self.schedule["setpoint"] = _coerce_optional_int(params.get("setpoint"))
        self.schedule["max_charge"] = _coerce_optional_int(params.get("max_charge"))
        self.schedule["max_discharge"] = _coerce_optional_int(params.get("max_discharge"))
        min_soc = schedule.get("min")
        if min_soc is None:
            min_soc = params.get("min_soc", params.get("min"))
        self.schedule["min_soc"] = _coerce_optional_int(min_soc)

        max_soc = schedule.get("max")
        if max_soc is None:
            max_soc = params.get("max_soc", params.get("max"))
        self.schedule["max_soc"] = _coerce_optional_int(max_soc)

        grid_import_limit = params.get("import_limit")
        if grid_import_limit is None:
            grid_import_limit = params.get("grid_import_limit")
        self.schedule["grid_import_limit"] = _coerce_optional_int(grid_import_limit)

        grid_export_limit = params.get("export_limit")
        if grid_export_limit is None:
            grid_export_limit = params.get("grid_export_limit")
        self.schedule["grid_export_limit"] = _coerce_optional_int(grid_export_limit)
        self.schedule["threshold_high"] = params.get("threshold_high")
        self.schedule["threshold_low"] = params.get("threshold_low")
        self.schedule["freq_reg_droop_up"] = params.get("freq_reg_droop_up")
        self.schedule["freq_reg_droop_down"] = params.get("freq_reg_droop_down")

        if not self.unique_id:
            return

        ems_device_id = f"ems_{self.unique_id}"

        self.sensors["Schedule id"] = Sensor(
            value=schedule_data.get("schedule_id"),
            type="schedule_id",
            device_identifier=ems_device_id,
        )

        self.sensors["Schedule Type"] = Sensor(
            value=SCHEDULE_TYPE.get(schedule_mode) if schedule_mode is not None else None,
            type="schedule_type",
            device_identifier=ems_device_id,
        )
        self.sensors["Schedule Power Setpoint"] = Sensor(
            value=self.schedule["setpoint"],
            type="schedule_power_setpoint",
            device_identifier=ems_device_id,
        )
        self.sensors["Schedule Max Power"] = Sensor(
            value=self.schedule["max_charge"],
            type="schedule_max_power",
            device_identifier=ems_device_id,
        )
        self.sensors["Schedule Max Discharge"] = Sensor(
            value=self.schedule["max_discharge"],
            type="schedule_max_discharge",
            device_identifier=ems_device_id,
        )
