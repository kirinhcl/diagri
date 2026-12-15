"""Synthetic AC5 used by tests and simulated runs."""

import asyncio
import copy

from growbridge.protocol import encode
from growbridge.transport import NoEdgeGuard

MODULES = (("light", 20), ("blower", 25), ("fan", 1))


class SimulatedTransport(NoEdgeGuard):
    """Synthetic device: never touches a radio or uses a captured device identity."""

    def __init__(self):
        self.connected = False
        self.commands = []
        self.ignore_writes = False  # acknowledge writes without changing state
        self.delay_pump_ack = False
        self.fail_off = False
        self.lose_replies = False  # apply writes but never answer: the result is unknown
        self.reject_keys: set[str] = set()  # configuration keys the device refuses to write
        self.ignore_keys: set[str] = set()  # keys whose writes are answered but not applied
        self.refuse_connect = False
        self.halt_confirmed = True  # what the transport layer reports about old writes
        # the real AC5 runs its blower at 25 when written 1-24 (2026-12-07); 0: no minimum
        self.blower_min_level = 0
        self.on_event = asyncio.Event()
        self.sensors = {"temp": 22.5, "humi": 55, "co2": 500}
        self.config = {
            "alarm": {"enabled": True},
            "device": {
                name: {
                    "modeType": 0,
                    "mOnOff": 1,
                    "mLevel": level,
                    "timePeriod": [{"weekmask": 42, "startTime": 123}],
                }
                for name, level in MODULES
            },
            "outlet": {f"O{n}": {"modeType": 0, "mOnOff": int(n <= 3)} for n in range(1, 6)},
        }

    def status(self):
        return {
            "sensor": dict(self.sensors),
            "outlet": {
                key: {"on": value["mOnOff"]} for key, value in self.config["outlet"].items()
            },
            **{
                key: {"on": value["mOnOff"], "level": self._running_level(key, value)}
                for key, value in self.config["device"].items()
            },
        }

    def _running_level(self, module, block):
        """The level a module runs at: 0 while off; the blower never under its minimum."""
        if not block["mOnOff"]:
            return 0
        if module == "blower":
            return max(block["mLevel"], self.blower_min_level)
        return block["mLevel"]

    def set_sensor(self, name, value):
        """Change a sensor reading; ``None`` makes the field disappear from telemetry."""
        if value is None:
            self.sensors.pop(name, None)
        else:
            self.sensors[name] = value

    def external_change(self, section, key, **fields):
        """Edit the device the way the AC5 panel or the vendor App would."""
        self.config[section][key] = {**self.config[section][key], **fields}

    def drop(self, refuse_connect=False):
        self.connected = False
        self.refuse_connect = refuse_connect

    def restore(self):
        self.refuse_connect = False

    def emit(self, message):
        for frame in encode(
            {
                "pid": "SYNTHETIC_DEVICE",
                "uid": "SYNTHETIC_USER",
                "pcode": 1002,
                "code": 200,
                **message,
            },
            chunk_size=80,
        ):
            self.callback(frame)

    async def connect(self, callback):
        if self.refuse_connect:
            raise ConnectionError("Simulated device unreachable")
        self.callback = callback
        self.connected = True
        self.emit({"method": "getDevSta", "data": self.status()})

    async def send(self, command):
        self.commands.append(copy.deepcopy(command))
        method = command["method"]
        data = {}
        if method == "getDevSta":
            data = self.status()
        elif method == "getConfigFile":
            data = {"configFile": copy.deepcopy(self.config)}
        elif method == "setConfigField":
            section, key = command["params"]["keyPath"]
            block = command["params"][key]
            if key in self.reject_keys:  # answered with an error code, nothing changed
                self.emit({"method": method, "msgId": command["msgId"], "code": 500, "data": {}})
                return
            if self.fail_off and key == "O4" and block["mOnOff"] == 0:
                raise ConnectionError("Simulated OFF failure")
            if not self.ignore_writes and key not in self.ignore_keys:
                self.config[section][key] = copy.deepcopy(block)
            if key == "O4" and block["mOnOff"]:
                self.on_event.set()
                if self.delay_pump_ack:
                    await asyncio.sleep(10)
            if self.lose_replies:
                return
        self.emit({"method": method, "msgId": command["msgId"], "data": data})

    async def halt(self):
        return self.halt_confirmed

    async def close(self):
        self.connected = False
