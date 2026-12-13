import asyncio
import logging
import math
import re
import struct
import time
from copy import deepcopy
from dataclasses import dataclass, field
from dataclasses import asdict

from .drive_calibration import (
    CalibrationCalculationError, DRIVE_INPUTS, IDENTITY, STEERING_PERCENT, calibrated_drive,
)

from surrortg.device_identity import parse_device_identity_payload
from surrortg.power_telemetry import parse_power_status_payload


@dataclass
class BackendStatus:
    reachable: bool = False
    ready: bool = False
    faults: list[dict] = field(default_factory=list)


class Backend:
    """Minimal implementation-neutral Robot backend contract."""

    supports_drive_calibration = False

    def __init__(self, robot_id: str, seat: int):
        self.robot_id = robot_id
        self.seat = seat
        self._status = BackendStatus()
        self.drive_calibration = IDENTITY
        self.drive_trim = None

    async def apply_configuration(self, runtime_config: dict) -> None:
        self.runtime_config = dict(runtime_config)

    @property
    def drive_values(self):
        return (*self.drive_trim, *self.drive_calibration[2:]) if self.drive_trim is not None else self.drive_calibration

    def drive_targets(self, x, y):
        try:
            return calibrated_drive(x, y, self.drive_values)
        except Exception as error:
            raise CalibrationCalculationError("Drive calibration calculation failed") from error

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def status(self) -> BackendStatus:
        return self._status

    async def reconnect(self) -> None:
        await self.stop()
        await self.start()

    async def neutralize(self) -> str:
        """Return a truthful terminal status; generic backends cannot prove it."""
        return "unsupported"

    async def apply_control(self, control: dict) -> bool:
        """Optional normalized input sink; legacy physical inputs remain in GameIO."""
        return False

    def subscribe(self, callback) -> None:
        self._status_callback = callback


class TcpRobotBackend(Backend):
    """Canonical owner of an ESP32 SRTG TCP command connection.

    Readiness requires a validated firmware PING response.  Neutralization is
    deliberately transport-level: a drained STOP frame is success, not proof
    that physical actuators reached neutral.
    """

    supports_drive_calibration = True

    PING = bytes((200, 0))
    STOP = bytes((0xFF, 0))
    POWER_STATUS = 101
    POWER_REQUEST = bytes((POWER_STATUS, 0))
    DEVICE_IDENTITY = 102
    IDENTITY_REQUEST = bytes((DEVICE_IDENTITY, 0))
    COMMANDS = {"lift": 5, "tilt": 7}
    MULTIPLIERS = {
        "steering": 0.2,
        "throttle": 1.0,
        "lift": 1.0,
        "tilt": 1.0,
    }
    CONTROL_DIAGNOSTIC_INTERVAL = 0.5

    def __init__(
        self,
        robot_id: str,
        seat: int,
        connector=None,
        *,
        connect_timeout=5,
        response_timeout=2,
        heartbeat_interval=2,
        telemetry_interval=1,
        reconnect_initial=0.1,
        reconnect_max=5,
    ):
        super().__init__(robot_id, seat)
        if connector is None:
            async def connector(address):
                from surrortg.tcp_transport import (
                    BOT_TCP_PORT,
                    open_tcp_endpoint,
                )

                return await open_tcp_endpoint(address, BOT_TCP_PORT)

        self._connector = connector
        self._endpoint = None
        self._running = False
        self._monitor_task = None
        self._write_lock = asyncio.Lock()
        self._connect_timeout = connect_timeout
        self._response_timeout = response_timeout
        self._heartbeat_interval = heartbeat_interval
        self._telemetry_interval = telemetry_interval
        self._next_telemetry_poll = None
        self._last_control_diagnostic = 0.0
        self._reconnect_initial = reconnect_initial
        self._reconnect_max = reconnect_max
        self.power_status = None
        self.hardware_id = None
        self._identity_pending = True
        self._telemetry_callback = None

    def subscribe_telemetry(self, callback) -> None:
        """Subscribe to low-priority normalized hardware observations."""
        self._telemetry_callback = callback

    async def apply_configuration(self, runtime_config: dict) -> None:
        await super().apply_configuration(runtime_config)
        if "telemetry_interval" in runtime_config:
            interval = runtime_config["telemetry_interval"]
            if (isinstance(interval, bool) or not isinstance(interval, (int, float))
                    or not math.isfinite(interval) or interval <= 0):
                raise ValueError("telemetry_interval must be finite and positive")
            self._telemetry_interval = interval
        self.address = runtime_config.get("address")
        if not isinstance(self.address, str) or not self.address:
            raise ValueError("TCP Robot requires runtime_config.address")

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        await self._connect_and_validate()
        self._monitor_task = asyncio.create_task(self._monitor())

    async def stop(self) -> None:
        self.drive_trim = None
        self._running = False
        task, self._monitor_task = self._monitor_task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._endpoint is not None and self._status.ready:
            await self.neutralize(reason="backend_stop")
        await self._close_endpoint()
        self._endpoint = None
        await self._set_status(False, False)

    async def apply_control(self, control: dict) -> bool:
        if not self._running or not self._status.ready or self._endpoint is None:
            return False
        try:
            input_id = control["id"]
            command = control["command"]
            if input_id in DRIVE_INPUTS:
                frames = (
                    self._frame(3, command["x"], "steering"),
                    self._frame(1, command["y"], "throttle"),
                )
                if self.drive_values != IDENTITY:
                    throttle, steering = self.drive_targets(command["x"], command["y"])
                    frames = (bytes((3, 100 + steering)), bytes((1, 100 + throttle)))
                now = time.monotonic()
                if now - self._last_control_diagnostic >= self.CONTROL_DIAGNOSTIC_INTERVAL:
                    logging.info(
                        "runtime > TCP motor control robot=%s seat=%s "
                        "steering=%.6f steering_multiplier=%.3f steering_frame=%s "
                        "throttle=%.6f throttle_multiplier=%.3f throttle_frame=%s",
                        self.robot_id,
                        self.seat,
                        float(command["x"]),
                        self._steering_multiplier(command["y"]),
                        frames[0].hex(),
                        float(command["y"]),
                        self.MULTIPLIERS["throttle"],
                        frames[1].hex(),
                    )
                    self._last_control_diagnostic = now
            elif input_id in self.COMMANDS:
                frames = (
                    self._frame(
                        self.COMMANDS[input_id], command["val"], input_id
                    ),
                )
            else:
                return False
        except (KeyError, TypeError, ValueError):
            return False
        return await self._write(b"".join(frames))

    def _steering_multiplier(self, y):
        spot = self.drive_values[3]
        return (spot - (spot - STEERING_PERCENT) * abs(float(y))) / 100

    async def neutralize(self, *, reason="direct", request_id=None) -> str:
        self.drive_trim = None
        if self._endpoint is None or not self._status.ready:
            result = "rejected"
        else:
            result = "succeeded" if await self._write(self.STOP) else "failed"
        # Keep diagnostics after the STOP write, including formatting/redaction.
        logging.info(
            "runtime > Robot %s seat=%s neutralization %s reason=%s request_id=%s",
            self.robot_id, self.seat, result,
            self._diagnostic_text(reason), self._diagnostic_text(request_id),
        )
        return result

    async def _connect_and_validate(self):
        try:
            endpoint = await asyncio.wait_for(
                self._connector(self.address), self._connect_timeout
            )
            if endpoint is None:
                raise ConnectionError("TCP connection failed")
            self._endpoint = endpoint
            if not await self._write(self.PING, mark_failed=False):
                raise ConnectionError("PING write failed")
            response = await asyncio.wait_for(
                endpoint.receive_exactly(2), self._response_timeout
            )
            if response != self.PING:
                raise ValueError("invalid PING response")
            self.hardware_id = None
            self._identity_pending = True
            self._next_telemetry_poll = (
                asyncio.get_running_loop().time() + self._telemetry_interval
            )
            await self._set_status(True, True)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            diagnostic = self._exception_diagnostic(error)
            logging.warning(
                "runtime > Robot %s seat=%s TCP connection failed: %s",
                self.robot_id,
                self.seat,
                diagnostic,
            )
            await self._close_endpoint()
            await self._set_status(
                False,
                False,
                self._fault("backend_connection_failed", diagnostic),
            )
            return False

    async def _monitor(self):
        delay = self._reconnect_initial
        while self._running:
            if not self._status.ready:
                await asyncio.sleep(delay)
                if await self._connect_and_validate():
                    delay = self._reconnect_initial
                else:
                    delay = min(self._reconnect_max, max(delay * 2, delay))
                continue
            try:
                await asyncio.sleep(self._heartbeat_interval)
                now = asyncio.get_running_loop().time()
                request = self.PING
                if self._identity_pending:
                    request = self.IDENTITY_REQUEST + request
                    self._identity_pending = False
                if now >= self._next_telemetry_poll:
                    request = self.POWER_REQUEST + request
                    self._next_telemetry_poll = now + self._telemetry_interval
                if not await self._write(request):
                    continue
                await self._read_until_ping()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                await self._connection_lost(str(error))

    async def _read_until_ping(self):
        while True:
            command = await asyncio.wait_for(
                self._endpoint.receive_exactly(1), self._response_timeout
            )
            command_id = command[0]
            if command_id == self.POWER_STATUS:
                payload = await asyncio.wait_for(
                    self._endpoint.receive_exactly(19), self._response_timeout
                )
                self.power_status = parse_power_status_payload(payload)
                self._publish_telemetry({
                    "kind": "power",
                    "power": {
                        **asdict(self.power_status),
                        "validity": int(self.power_status.validity),
                        "dock_state": self.power_status.dock_state.name.lower(),
                    },
                })
                continue
            if command_id == self.DEVICE_IDENTITY:
                payload = await asyncio.wait_for(
                    self._endpoint.receive_exactly(7), self._response_timeout
                )
                self.hardware_id = parse_device_identity_payload(payload)
                self._publish_telemetry({
                    "kind": "identity",
                    "hardware_mac": self.hardware_id,
                })
                continue
            if command_id != self.PING[0]:
                # An unknown command has unknown framing. Closing is the only
                # safe way to guarantee it cannot desynchronize this stream.
                raise ValueError(f"unsupported response command {command_id}")
            value = await asyncio.wait_for(
                self._endpoint.receive_exactly(1), self._response_timeout
            )
            if command_id != self.PING[0] or value != self.PING[1:]:
                raise ValueError("invalid PING response")
            return

    def _publish_telemetry(self, observation):
        callback = self._telemetry_callback
        if callback is None:
            return
        try:
            result = callback(deepcopy(observation))
        except Exception as error:
            logging.warning(
                "runtime > Robot %s telemetry publication failed: %s",
                self.robot_id,
                self._exception_diagnostic(error),
            )
            return
        if asyncio.iscoroutine(result):
            async def publish():
                try:
                    await result
                except Exception as error:
                    logging.warning(
                        "runtime > Robot %s telemetry publication failed: %s",
                        self.robot_id,
                        self._exception_diagnostic(error),
                    )
            asyncio.create_task(publish())

    async def _write(self, data, mark_failed=True):
        endpoint = self._endpoint
        if endpoint is None:
            return False
        try:
            async with self._write_lock:
                result = await endpoint.send(data)
            if result is False:
                raise ConnectionError("TCP write failed")
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if mark_failed:
                await self._connection_lost(str(error))
            return False

    async def _connection_lost(self, message):
        self.drive_trim = None
        await self._close_endpoint()
        await self._set_status(
            False,
            False,
            self._fault("backend_connection_lost", message),
        )

    async def _close_endpoint(self):
        endpoint, self._endpoint = self._endpoint, None
        if endpoint is not None:
            try:
                await endpoint.close()
            except Exception:
                pass

    async def _set_status(self, reachable, ready, fault=None):
        new = BackendStatus(
            reachable=reachable,
            ready=reachable and ready,
            faults=[fault] if fault else [],
        )
        changed = new != self._status
        self._status = new
        callback = getattr(self, "_status_callback", None)
        if changed and callback:
            result = callback(deepcopy(new))
            if asyncio.iscoroutine(result):
                await result

    @staticmethod
    def _fault(code, message):
        return {
            "fault_id": "physical-tcp",
            "code": code,
            "severity": "transient",
            "message": message,
        }

    @staticmethod
    def _exception_diagnostic(error):
        """Return bounded error detail without common credential forms."""
        return f"{type(error).__name__}: {TcpRobotBackend._diagnostic_text(error)}"

    @staticmethod
    def _diagnostic_text(value):
        message = " ".join(str(value).split()) or "no detail"
        message = re.sub(
            r"(?i)\b(password|token|secret|credential)\s*[=:]\s*\S+",
            r"\1=<redacted>",
            message,
        )
        message = re.sub(
            r"(?i)([a-z][a-z0-9+.-]*://)[^\s/@:]+:[^\s/@]+@",
            r"\1<redacted>@",
            message,
        )
        return message[:300]

    @classmethod
    def _frame(cls, command_id, value, multiplier):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("control value must be numeric")
        value = float(value)
        if not math.isfinite(value) or value < -1 or value > 1:
            raise ValueError("control value outside normalized range")
        scaled = value * cls.MULTIPLIERS[multiplier]
        return bytes((command_id, int(round(100 + scaled * 100))))
