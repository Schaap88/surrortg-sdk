import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone

from .backend import BackendStatus, TcpRobotBackend
from .backend_registry import BackendRegistry
from .simulated_world import SimulatedWorld
from .drive_calibration import LEFT, RIGHT, CalibrationCalculationError, parse_calibration, valid_sides

PROTOCOL_VERSION = "2.0"
CONFIGURE = "controller.configure"
SNAPSHOT_REQUEST = "controller.status_snapshot_request"
NEUTRALIZE = "robot.neutralize"
CONFIRM_READINESS = "robot.confirm_readiness"
NEUTRALIZATION_STATUSES = {"succeeded", "failed", "rejected", "unsupported"}


class RuntimeConfigurationError(ValueError):
    pass


class ControllerRuntime:
    def __init__(self, controller_id, emit, backend_registry=None, clock=None, result_cache_ttl=300):
        self.controller_id = str(controller_id)
        self._emit = emit
        self.simulated_world = SimulatedWorld(publish=self._emit_world_snapshot)
        self._backends = backend_registry or BackendRegistry(simulated_world=self.simulated_world)
        self._clock = clock or (
            lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        self.robots = {}
        self.seats = {}
        self._observations = {}
        self.snapshot_seq = 0
        self.applied_config_revision = None
        self.applied_config_digest = None
        self.connection_epoch = None
        self.game_id = None
        self._last_operation = None
        self._neutralization_results = {}
        self._result_cache_ttl = result_cache_ttl
        self._peers = {}
        self._enabled_seats = set()
        self._telemetry_pending = {}
        self._telemetry_sequences = {}
        self._telemetry_task = None
        self._gameplay_bindings = {}
        self._gameplay_pending = {}
        self._gameplay_task = None
        self._development_completed = set()
        self.stations = []
        self._station_task = None
        self._station_sequences = {}
        self._station_totals = {}

    async def _emit_world_snapshot(self, snapshot):
        await self._emit("simulation.world_snapshot", snapshot)

    async def handle_message(self, message):
        if message.event == 'gameplay.ack' and message.src == 'gameEngine':
            payload = message.payload or {}
            if payload.get('status') in {'accepted', 'completed', 'rejected'}:
                self._gameplay_pending.pop(payload.get('event_id'), None)
                if payload.get('status') == 'rejected':
                    logging.warning('runtime > Objective rejected event_id=%s', payload.get('event_id'))
            return True
        if message.event in {"newPeer", "peerLeft", "enableRouting", "disableRouting", "gameControls"}:
            return await self._handle_controls(message)
        if message.event == CONFIGURE:
            return await self.apply_configuration(message.payload)
        if message.event == SNAPSHOT_REQUEST:
            if message.payload.get("connection_epoch") != self.connection_epoch:
                return False
            if message.payload.get("expected_config_revision") != self.applied_config_revision:
                return False
            await self.emit_snapshot()
            return True
        if message.event == NEUTRALIZE:
            return await self.neutralize(message.payload)
        if message.event == "robot.drive_trim":
            if message.src != "gameEngine" or message.dst != self.controller_id:
                return False
            return await self.apply_drive_trim(message.payload)
        if message.event == CONFIRM_READINESS:
            return await self.confirm_readiness(message.payload)
        return False

    async def _handle_controls(self, message):
        if message.dst != self.controller_id:
            return False
        payload = message.payload or {}
        if message.event == "gameControls":
            seat = self._peers.get(message.src)
            if seat is None or seat != message.seat or seat not in self._enabled_seats:
                return False
            robot_id = self.robot_id_for_seat(seat)
            if robot_id is None:
                return False
            robot = self.robots[robot_id]
            backend = robot["backend"]
            if robot.get("calibration_fault"):
                command = payload.get("command")
                if isinstance(command, dict) and command and all(
                    type(value) in (float, int) and value == 0 for value in command.values()
                ):
                    return await self._neutralize_backend(backend, reason="refused_robot_stop") == "succeeded"
                return False
            try:
                applied = await backend.apply_control(payload)
            except CalibrationCalculationError:
                robot["calibration_fault"] = True
                await self._neutralize_backend(backend, reason="calibration_invalid")
                await self.update_robot_status(robot_id, await backend.status())
                return False
            self.development_complete_objective(seat)
            return applied
        if message.src != "gameEngine":
            return False
        if message.event == "newPeer" and payload.get("seat") in self.seats:
            self._peers[payload["id"]] = payload["seat"]
            if (isinstance(payload.get('session_id'), str) and payload['session_id'] and
                    payload.get('session_id') == payload.get('allocation_id') and
                    str(payload.get('robot_id')) == self.robot_id_for_seat(payload['seat'])):
                self._gameplay_bindings[payload['seat']] = dict(payload)
        elif message.event == "peerLeft":
            seat = self._peers.pop(payload.get("id"), None)
            if seat is not None:
                binding = self._gameplay_bindings.pop(seat, None)
                if binding:
                    self._development_completed.discard(binding['session_id'])
                await self._neutralize_seats((seat,), reason="peer_left")
        elif message.event == "enableRouting":
            self._enabled_seats.update([payload["seat"]] if "seat" in payload else self.seats)
        elif message.event == "disableRouting":
            seats = [payload["seat"]] if "seat" in payload else list(self.seats)
            self._enabled_seats.difference_update(seats)
            await self._neutralize_seats(seats, reason="routing_disabled")
        return True

    def objective_completed(self, seat, objective_key):
        """Enqueue a trusted SDK objective observation; never called by player input."""
        binding = self._gameplay_bindings.get(seat)
        if not binding or seat not in self._enabled_seats or not self.connection_epoch:
            return None
        event_id = str(uuid.uuid4())
        self._gameplay_pending[event_id] = {
            'schema_version': 1, 'type': 'objective_completed', 'event_id': event_id,
            'objective_key': objective_key, 'game_id': self.game_id,
            'controller_id': self.controller_id, 'connection_epoch': self.connection_epoch,
            'config_revision': self.applied_config_revision, 'robot_id': str(binding['robot_id']),
            'session_id': binding['session_id'], 'allocation_id': binding['allocation_id'],
            'occurred_at': self._clock(),
        }
        if self._gameplay_task is None or self._gameplay_task.done():
            self._gameplay_task = asyncio.create_task(self._deliver_objectives())
        return event_id

    def development_complete_objective(self, seat):
        """Opt-in simulated construction task for local end-to-end development."""
        binding = self._gameplay_bindings.get(seat)
        robot = self.robots.get(self.robot_id_for_seat(seat), {})
        if (os.environ.get('GROUNDBREAKING_DEV_COMPLETE_OBJECTIVE') != '1' or
                robot.get('implementation_kind') != 'simulated' or not binding or
                binding['session_id'] in self._development_completed):
            return None
        event_id = self.objective_completed(seat, 'first_construction_task')
        if event_id:
            self._development_completed.add(binding['session_id'])
            logging.info('runtime > Development objective queued event_id=%s session_id=%s', event_id, binding['session_id'])
        return event_id

    async def _deliver_objectives(self):
        deadline = time.monotonic() + 30
        while self._gameplay_pending and time.monotonic() < deadline:
            for event_id, payload in list(self._gameplay_pending.items()):
                if payload['connection_epoch'] != self.connection_epoch:
                    self._gameplay_pending.pop(event_id, None)
                    continue
                try:
                    await asyncio.wait_for(self._emit('objective_completed', payload), 2)
                except Exception as error:
                    logging.warning('runtime > Objective delivery failed: %s', type(error).__name__)
            await asyncio.sleep(.5)
        for event_id in self._gameplay_pending:
            logging.warning('runtime > Objective delivery expired event_id=%s', event_id)
        self._gameplay_pending.clear()

    async def confirm_readiness(self, command):
        valid = self._valid_robot_command(command) and command.get("reservation_id")
        reachable = ready = False
        if valid:
            try:
                robot = self.robots[str(command["robot_id"])]
                status = await robot["backend"].status()
                reachable = status.reachable is True
                ready = reachable and status.ready is True and not status.faults and not robot.get("calibration_fault")
            except Exception:
                pass
        result = {key: command.get(key) for key in (
            "protocol_version", "game_id", "controller_id", "connection_epoch",
            "config_revision", "request_id", "reservation_id", "robot_id",
        )}
        result.update({"reachable": reachable, "ready": ready, "confirmed_at": self._clock()})
        await self._emit("robot.readiness_confirmation", result)
        return ready

    async def neutralize(self, command):
        self._expire_neutralization_results()
        request_id = command.get("request_id")
        signature = json.dumps(command, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        cached = self._neutralization_results.get(request_id)
        if cached:
            if cached["signature"] == signature:
                await self._emit("robot.neutralization_result", cached["result"])
                return cached["result"]["status"]
            result = self._neutralization_result(command, "rejected")
            await self._emit("robot.neutralization_result", result)
            return "rejected"
        status = "rejected"
        if self._valid_neutralization(command):
            try:
                status = await self._neutralize_backend(
                    self.robots[str(command["robot_id"])]["backend"],
                    reason=f"neutralization_command:{command['reason']}",
                    request_id=request_id,
                )
                if status not in NEUTRALIZATION_STATUSES:
                    status = "unsupported"
            except Exception:
                status = "failed"
        result = self._neutralization_result(command, status)
        if request_id:
            self._neutralization_results[request_id] = {
                "signature": signature, "result": result, "stored_at": time.monotonic(),
            }
        await self._emit("robot.neutralization_result", result)
        return status

    async def apply_drive_trim(self, command):
        if not isinstance(command, dict):
            return False
        robot = self.robots.get(str(command.get("robot_id")))
        backend = robot["backend"] if robot else None
        try:
            deadline = datetime.fromisoformat(command.get("deadline_at", "").replace("Z", "+00:00"))
            now = datetime.fromisoformat(self._clock().replace("Z", "+00:00"))
            deadline_valid = deadline > now
        except (ValueError, TypeError, AttributeError):
            deadline_valid = False

        status, reason = "rejected", "invalid_correlation"
        if (deadline_valid and self.connection_epoch and self._valid_robot_command(command)
                and all(isinstance(command.get(key), str) and command[key]
                        for key in ("request_id", "calibration_session_id"))):
            if not backend.supports_drive_calibration:
                status, reason = "unsupported", "unsupported_backend"
            elif robot["calibration_fault"]:
                reason = "calibration_invalid"
            elif command.get("action") == "clear":
                backend.drive_trim = None
                status = "applied"
            elif command.get("action") == "set":
                left, right = command.get(LEFT), command.get(RIGHT)
                previous_left, previous_right, *_ = backend.drive_values
                if valid_sides(left, right) and max(abs(left - previous_left), abs(right - previous_right)) <= 5:
                    backend.drive_trim = (left, right)
                    status = "applied"
                else:
                    reason = "invalid_trim"
            else:
                reason = "invalid_action"

        result = self._neutralization_result(command, status)
        result["calibration_session_id"] = command.get("calibration_session_id")
        if backend and backend.supports_drive_calibration:
            left, right, *_ = backend.drive_values
            result["applied"] = {LEFT: left, RIGHT: right}
        if status != "applied":
            result["reason"] = reason
        await self._emit("robot.drive_trim_result", result)
        return status == "applied"

    def _valid_neutralization(self, command):
        required = ("protocol_version", "game_id", "controller_id", "connection_epoch", "config_revision", "request_id", "robot_id", "reason", "deadline_at")
        return all(command.get(key) for key in required) and self._valid_robot_command(command)

    def _valid_robot_command(self, command):
        return command.get("protocol_version") == PROTOCOL_VERSION and str(command.get("game_id")) == self.game_id and str(command.get("controller_id")) == self.controller_id and command.get("connection_epoch") == self.connection_epoch and command.get("config_revision") == self.applied_config_revision and str(command.get("robot_id")) in self.robots

    def _neutralization_result(self, command, status):
        result = {key: command.get(key) for key in ("protocol_version", "game_id", "controller_id", "connection_epoch", "config_revision", "request_id", "robot_id")}
        return {**result, "status": status, "completed_at": self._clock()}

    def _expire_neutralization_results(self):
        cutoff = time.monotonic() - self._result_cache_ttl
        self._neutralization_results = {request_id: cached for request_id, cached in self._neutralization_results.items() if cached["stored_at"] >= cutoff}

    def disconnect(self):
        """Invalidate transport-scoped positive observations."""
        self._last_operation = None
        for robot in self.robots.values():
            robot["backend"].drive_trim = None
        try:
            asyncio.get_running_loop().create_task(
                self._neutralize_seats(tuple(self.seats), reason="signaling_disconnect")
            )
        except RuntimeError:
            pass
        for observation in self._observations.values():
            observation["reachable"] = False
            observation["ready"] = False
        self._peers.clear()
        self._gameplay_bindings.clear()
        self._gameplay_pending.clear()
        self._development_completed.clear()
        self._enabled_seats.clear()
        self.connection_epoch = None
        if self._station_task:
            self._station_task.cancel()
        self._telemetry_pending.clear()

    async def shutdown(self):
        """Fail safe and release all configured backends on orderly exit."""
        tasks = [
            task
            for task in (self._gameplay_task, self._telemetry_task, self._station_task)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        try:
            await self._neutralize_seats(tuple(self.seats), reason="shutdown")
            for robot in self.robots.values():
                await robot["backend"].stop()
        finally:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    raise result

    @staticmethod
    async def _neutralize_backend(backend, *, reason, request_id=None):
        backend.drive_trim = None
        # Diagnostic context is TCP-specific; preserve other backends' contract.
        if isinstance(backend, TcpRobotBackend):
            return await backend.neutralize(reason=reason, request_id=request_id)
        return await backend.neutralize()

    async def _neutralize_seats(self, seats, *, reason="direct"):
        for seat in set(seats):
            robot_id = self.robot_id_for_seat(seat)
            if robot_id is None:
                continue
            try:
                await self._neutralize_backend(
                    self.robots[robot_id]["backend"], reason=reason
                )
            except Exception:
                logging.exception(
                    "runtime > Robot %s neutralization attempt failed", robot_id
                )

    async def local_status(self, transport_connected=False):
        """Return sanitized observations; this is never Game authority."""
        robots = []
        for robot_id, robot in self.robots.items():
            observation = self._observations.get(robot_id, {})
            reachable = observation.get("reachable") is True
            faults = [
                {key: fault[key] for key in (
                    "fault_id", "code", "severity", "observed_at"
                ) if key in fault}
                for fault in observation.get("faults", {}).values()
            ]
            robots.append({
                "robot_id": robot_id,
                "seat": robot["seat"],
                "implementation_kind": robot.get("implementation_kind"),
                "backend_reachable": reachable,
                "ready": reachable and observation.get("ready") is True,
                "faults": faults,
            })
        return {
            "runtime": {"reachable": True, "state": "running"},
            "transport": {
                "connected": bool(transport_connected),
                "state": "connected" if transport_connected else "disconnected",
            },
            "admission": {
                "state": "admitted" if self.connection_epoch else (
                    "pending" if transport_connected else "not_admitted"
                ),
                "game_id": self.game_id,
                "controller_id": self.controller_id,
                "connection_epoch": self.connection_epoch,
            },
            "applied_configuration": {
                "revision": self.applied_config_revision,
                "digest": self.applied_config_digest,
            },
            "robots": robots,
        }

    async def apply_configuration(self, command):
        operation = self._operation_key(command)
        if operation == self._last_operation:
            await self._emit("controller.configuration_applied", self._calibration_ack(command))
            await self.emit_snapshot()
            return True

        candidates = {}
        try:
            config = self._validate(command)
            for robot in config["robots"]:
                backend = self._backends.create(robot)
                await backend.apply_configuration(robot["runtime_config"])
                report = None
                if "drive_calibration" in robot["runtime_config"]:
                    block = robot["runtime_config"]["drive_calibration"]
                    status = "applied"
                    try:
                        values = parse_calibration(block)
                    except ValueError:
                        status = "invalid"
                    else:
                        if backend.supports_drive_calibration:
                            backend.drive_calibration = values
                            logging.info("runtime > Robot %s drive calibration applied %s", robot["robot_id"], values)
                        else:
                            status = "unsupported"
                    report = {"robot_id": str(robot["robot_id"]),
                              "version": block.get("version") if isinstance(block, dict) else None,
                              "status": status}
                candidates[str(robot["robot_id"])] = {
                    "robot_id": str(robot["robot_id"]),
                    "seat": robot["seat"],
                    "implementation_kind": robot["implementation_kind"],
                    "backend": backend,
                    "calibration_report": report,
                    "calibration_fault": report is not None and report["status"] != "applied",
                }
        except Exception as error:
            for candidate in candidates.values():
                await candidate["backend"].stop()
            await self._emit("controller.configuration_rejected", {
                **self._ack(command),
                "reason": {"code": "invalid_configuration", "message": str(error)},
            })
            return False

        if self._station_task:
            self._station_task.cancel()
            await asyncio.gather(self._station_task, return_exceptions=True)
            self._station_task = None

        self._enabled_seats.clear()
        for old in self.robots.values():
            await old["backend"].stop()

        for candidate in candidates.values():
            try:
                await candidate["backend"].start()
                candidate["status"] = await candidate["backend"].status()
            except Exception as error:
                # Endpoint availability is a Robot fact, not config rejection.
                candidate["status"] = BackendStatus(faults=[{
                    "fault_id": "backend-unreachable",
                    "code": "backend_connection_failed",
                    "severity": "transient",
                    "message": str(error),
                }])

        self.robots = candidates
        self._peers.clear()
        self._gameplay_bindings.clear()
        self._gameplay_pending.clear()
        self._enabled_seats.clear()
        self.seats = {robot["seat"]: robot_id for robot_id, robot in candidates.items()}
        self.game_id = str(command["game_id"])
        self.simulated_world.configure(self.game_id, self._emit_world_snapshot)
        self.connection_epoch = command["connection_epoch"]
        self.applied_config_revision = command["config_revision"]
        self.applied_config_digest = command["config_digest"]
        self.stations = [dict(station) for station in config.get("stations", [])]
        self._last_operation = operation
        self._observations = {robot_id: {"seq": 0, "reachable": False, "ready": False, "faults": {}} for robot_id in candidates}
        initial_statuses = {}
        for robot_id, candidate in candidates.items():
            initial_statuses[robot_id] = candidate.pop("status")
            backend = candidate["backend"]

            async def observed(status, robot_id=robot_id, backend=backend):
                # Discard callbacks from replaced backends or disconnected epochs.
                if self.robots.get(robot_id, {}).get("backend") is backend and self.connection_epoch is not None:
                    await self.update_robot_status(robot_id, status)

            backend.subscribe(observed)

            def telemetry_observed(value, robot_id=robot_id, backend=backend):
                if self.robots.get(robot_id, {}).get("backend") is backend and self.connection_epoch is not None:
                    self._queue_telemetry(robot_id, value)

            subscribe_telemetry = getattr(backend, "subscribe_telemetry", None)
            if subscribe_telemetry:
                subscribe_telemetry(telemetry_observed)
        await self._emit("controller.configuration_applied", self._calibration_ack(command))
        logging.info("runtime > Controller %s configuration applied revision=%s", self.controller_id, self.applied_config_revision)
        for robot_id, status in initial_statuses.items():
            await self.update_robot_status(robot_id, status)
        await self.emit_snapshot()
        for robot_id, observation in self._observations.items():
            logging.info("runtime > Robot %s reachable=%s ready=%s", robot_id, observation["reachable"], observation["ready"])
        if any(robot["implementation_kind"] == "simulated" for robot in candidates.values()):
            stations = [station for station in self.stations
                        if station["simulated"] and station["module"] == "mass_flow"]
            if stations:
                self._station_task = asyncio.create_task(self._emit_stations(stations))
        return True

    async def _emit_stations(self, stations):
        # One owned task: cancellation also cancels an in-flight transport emit.
        rates = {station["key"]: 0.0 for station in stations}
        totals = self._station_totals.setdefault(self.game_id, {})
        for station in stations:
            totals.setdefault(station["key"], 0.0)
        last_sample = time.monotonic()
        while self.connection_epoch is not None:
            await asyncio.sleep(1)
            now = time.monotonic()
            dt, last_sample = now - last_sample, now
            moving = any(
                robot["implementation_kind"] == "simulated" and
                self.simulated_world.is_moving(robot_id)
                for robot_id, robot in self.robots.items()
            )
            for station in stations:
                key, maximum = station["key"], station["max_rate_g_per_s"]
                previous = rates[key]
                target = min(maximum, 2**31 - 1) if moving else 0.0
                # Exponential easing stays within full scale, even after delays.
                rates[key] += (target - rates[key]) * (1 - math.exp(-dt / 3))
                totals[key] = min(2**31 - 1, totals[key] + (previous + rates[key]) * dt / 2)
                seq = self._station_sequences.get(key, 0) + 1
                self._station_sequences[key] = seq
                try:
                    await self._emit("station.observation", {
                        "schema_version": 1, "game_id": self.game_id,
                        "controller_id": self.controller_id,
                        "connection_epoch": self.connection_epoch,
                        "config_revision": self.applied_config_revision,
                        "station_key": key, "seq": seq, "observed_at": self._clock(),
                        "mass_flow": {"rate_g_per_s": rates[key], "total_g": totals[key]},
                    })
                except Exception as error:
                    logging.warning("runtime > Station emit failed: %s", type(error).__name__)

    def _queue_telemetry(self, robot_id, value):
        """Coalesce observations per Robot without blocking control handling."""
        pending = self._telemetry_pending.setdefault(str(robot_id), {})
        kind = value.get("kind")
        if kind == "identity":
            pending["hardware_mac"] = value.get("hardware_mac")
        elif kind == "power":
            pending["power"] = value.get("power")
        else:
            return
        if self._telemetry_task is None or self._telemetry_task.done():
            self._telemetry_task = asyncio.create_task(self._flush_telemetry())

    async def _flush_telemetry(self):
        while self._telemetry_pending and self.connection_epoch is not None:
            robot_id, values = self._telemetry_pending.popitem()
            sequence = self._telemetry_sequences.get(robot_id, 0) + 1
            self._telemetry_sequences[robot_id] = sequence
            try:
                await self._emit("robot.telemetry_observed", {
                    "schema_version": 1,
                    "game_id": self.game_id,
                    "controller_id": self.controller_id,
                    "connection_epoch": self.connection_epoch,
                    "config_revision": self.applied_config_revision,
                    "robot_id": robot_id,
                    "seat": self.robots[robot_id]["seat"],
                    "telemetry_seq": sequence,
                    "observed_at": self._clock(),
                    **values,
                })
            except Exception as error:
                logging.warning(
                    "runtime > Robot %s telemetry emit failed: %s",
                    robot_id,
                    type(error).__name__,
                )

    async def update_robot_status(self, robot_id, status):
        robot_id = str(robot_id)
        if robot_id not in self.robots:
            return False
        old = self._observations[robot_id]
        reachable = status.reachable is True
        calibration_fault = self.robots[robot_id]["calibration_fault"]
        ready = reachable and status.ready is True and not calibration_fault
        previous_ready = old["ready"]
        if reachable != old["reachable"]:
            old["reachable"] = reachable
            await self._emit_robot("robot.reachability_changed", robot_id, {"reachable": reachable})
        if ready != previous_ready:
            old["ready"] = ready
            await self._emit_robot("robot.readiness_changed", robot_id, {"ready": ready})
        new_faults = {fault["fault_id"]: fault for fault in status.faults}
        if calibration_fault:
            new_faults["drive-calibration"] = {
                "fault_id": "drive-calibration", "code": "calibration_invalid",
                "severity": "blocking", "message": "Drive calibration cannot be applied",
            }
        for fault_id, fault in new_faults.items():
            if fault_id not in old["faults"]:
                await self._emit_robot("robot.fault_raised", robot_id, {"fault": self._normalize_fault(fault)})
        for fault_id in old["faults"].keys() - new_faults.keys():
            await self._emit_robot("robot.fault_cleared", robot_id, {"fault_id": fault_id})
        old["faults"] = new_faults
        logging.info(
            "runtime > Robot %s seat=%s kind=%s reachable=%s ready=%s faults=%s",
            robot_id,
            self.robots[robot_id]["seat"],
            self.robots[robot_id]["implementation_kind"],
            reachable,
            ready,
            sorted(
                fault.get("code", fault_id)
                for fault_id, fault in new_faults.items()
            ),
        )
        return True

    async def emit_snapshot(self):
        self.snapshot_seq += 1
        robots = []
        for robot_id, robot in self.robots.items():
            observation = self._observations[robot_id]
            robots.append({
                "robot_id": robot_id, "seat": robot["seat"],
                "reachable": observation["reachable"], "ready": observation["ready"],
                "active_faults": [self._normalize_fault(fault) for fault in observation["faults"].values()],
                "observation_seq": observation["seq"],
            })
        await self._emit("controller.status_snapshot", {
            "protocol_version": PROTOCOL_VERSION, "game_id": self.game_id,
            "controller_id": self.controller_id, "connection_epoch": self.connection_epoch,
            "config_revision": self.applied_config_revision,
            "config_digest": self.applied_config_digest,
            "snapshot_seq": self.snapshot_seq, "observed_at": self._clock(), "robots": robots,
        })

    def robot_id_for_seat(self, seat):
        return self.seats.get(seat)

    def _validate(self, command):
        required = ["protocol_version", "game_id", "controller_id", "connection_epoch", "request_id", "config_revision", "config_digest", "runtime_config"]
        if any(not command.get(key) for key in required):
            raise RuntimeConfigurationError("Missing configure field")
        if command["protocol_version"] != PROTOCOL_VERSION or str(command["controller_id"]) != self.controller_id:
            raise RuntimeConfigurationError("Unsupported protocol or Controller identity")
        config = command["runtime_config"]
        if str(config.get("game_id")) != str(command["game_id"]) or str(config.get("controller_id")) != self.controller_id:
            raise RuntimeConfigurationError("Runtime configuration identity mismatch")
        canonical = json.dumps(config, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        digest = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if digest != command["config_digest"] or command["config_revision"] != command["config_digest"]:
            raise RuntimeConfigurationError("Runtime configuration digest mismatch")
        robots = config.get("robots")
        if not isinstance(robots, list):
            raise RuntimeConfigurationError("robots must be a list")
        ids, seats = set(), set()
        for robot in robots:
            robot_id, seat = str(robot.get("robot_id", "")), robot.get("seat")
            if not robot_id or not isinstance(seat, int) or robot_id in ids or seat in seats:
                raise RuntimeConfigurationError("Invalid or duplicate Robot identity/routing")
            if robot.get("implementation_kind") not in ("physical", "simulated") or not isinstance(robot.get("runtime_config"), dict):
                raise RuntimeConfigurationError("Invalid Robot runtime configuration")
            ids.add(robot_id); seats.add(seat)
        stations = config.get("stations", [])
        if not isinstance(stations, list):
            raise RuntimeConfigurationError("stations must be a list")
        keys = set()
        for station in stations:
            if not isinstance(station, dict):
                raise RuntimeConfigurationError("Invalid station configuration")
            key, maximum = station.get("key"), station.get("max_rate_g_per_s")
            if (not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", key)
                    or key in keys or station.get("module") != "mass_flow"
                    or not isinstance(station.get("simulated"), bool)
                    or isinstance(maximum, bool) or not isinstance(maximum, int) or maximum <= 0):
                raise RuntimeConfigurationError("Invalid or duplicate station configuration")
            keys.add(key)
        return config

    def _install_status(self, robot_id, status):
        observation = self._observations[robot_id]
        observation["reachable"] = status.reachable is True
        observation["ready"] = observation["reachable"] and status.ready is True
        observation["faults"] = {fault["fault_id"]: fault for fault in status.faults}

    async def _emit_robot(self, event, robot_id, values):
        observation = self._observations[robot_id]
        observation["seq"] += 1
        await self._emit(event, {
            "game_id": self.game_id, "controller_id": self.controller_id,
            "connection_epoch": self.connection_epoch, "robot_id": robot_id,
            "config_revision": self.applied_config_revision,
            "observation_seq": observation["seq"], "observed_at": self._clock(), **values,
        })

    def _normalize_fault(self, fault):
        return {**fault, "observed_at": fault.get("observed_at", self._clock())}

    @staticmethod
    def _operation_key(command):
        return tuple(command.get(key) for key in ("connection_epoch", "request_id", "config_revision", "config_digest"))

    def _calibration_ack(self, command):
        return {
            **self._ack(command),
            "calibration": [robot["calibration_report"] for robot in self.robots.values()
                            if robot["calibration_report"] is not None],
            "drive_trim": {"version": 1, "robot_ids": [
                robot_id for robot_id, robot in self.robots.items()
                if robot["backend"].supports_drive_calibration and not robot["calibration_fault"]
            ]},
        }

    @staticmethod
    def _ack(command):
        return {key: command.get(key) for key in (
            "protocol_version", "game_id", "controller_id", "connection_epoch",
            "request_id", "config_revision", "config_digest",
        )}
