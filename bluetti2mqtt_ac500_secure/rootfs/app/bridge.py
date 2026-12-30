"""AC500 Hybrid Secure preview. Do not run together with the legacy bridge."""
import asyncio
import json
import logging
import os
import re
import secrets
import signal
import time
import struct
import sys
from pathlib import Path

import paho.mqtt.client as mqtt
from patch_module import prepare
from bluetooth_recovery import reset_adapter

LOG = logging.getLogger("ac500_secure")

FIELDS = {
    "grid_charge_amps": (3019, 0, 25),
    "ups_mode": (3001, 1, 4),
    "ctrl_ups_mode": (3001, 1, 4),
    "auto_sleep_mode": (3061, 2, 5),
    "ctrl_display_timeout": (3061, 2, 5),
    "ac_output_on": (3007, 0, 1),
    "ctrl_ac": (3007, 0, 1),
    "dc_output_on": (3008, 0, 1),
    "ctrl_dc": (3008, 0, 1),
    "grid_charge_on": (3011, 0, 1),
    "time_control_on": (3013, 0, 1),
    "battery_range_start": (3015, 0, 100),
    "battery_range_end": (3016, 0, 100),
}
BOOLEANS = {"ac_output_on","ctrl_ac","dc_output_on","ctrl_dc",
            "grid_charge_on","time_control_on"}
UPS = {"CUSTOMIZED":1, "PV_PRIORITY":2, "STANDARD":3, "TIME_CONTROL":4}
DISPLAY = {"THIRTY_SECONDS":2, "ONE_MINUTE":3, "FIVE_MINUTES":4, "NEVER":5,
           "30 S":2, "1 MIN":3, "5 MIN":4, "30 SECONDS":2, "1 MINUTE":3, "5 MINUTES":4}
DISPLAY_NAMES = {2:"THIRTY_SECONDS",3:"ONE_MINUTE",4:"FIVE_MINUTES",5:"NEVER"}
BLE_READS = [(43,1),(41,1),(39,1),
             (70,3),(73,3),(76,3),(79,2),
             (86,3),(91,2),(170,3),
             (3001,1),(3007,2),(3011,1),(3013,1),
             (3015,2),(3019,1),(3061,1),(3004,2)]
LEGACY = {
    "dc_output_power":(39,0),
    "internal_ac_voltage":(71,1),
    "internal_ac_frequency":(74,2),
    "ac_input_frequency":(80,2),
    "dc_input_current1":(88,1),
    "ac_input_voltage":(77,1),
    "power_generation":(41,1), "internal_current_one":(72,1),
    "internal_power_one":(73,0), "internal_current_two":(75,1),
    "internal_power_two":(76,0), "internal_current_three":(78,1),
    "internal_power_three":(79,0), "internal_dc_input_voltage":(86,1),
    "internal_dc_input_power":(87,0), "internal_dc_input_current":(88,1),
    "pack_num_max":(91,0), "total_battery_voltage":(92,1)
}

class Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.serial = str(cfg["device_serial"])
        self.prefix = f"bluetti/state/AC500-{self.serial}/"
        self.command_prefix = f"bluetti/command/AC500-{self.serial}/"
        self.recovery_topic = f"bluetti/event/AC500-{self.serial}/ble_recovery"
        self.reset_command_topic = (
            f"bluetti/maintenance/AC500-{self.serial}/reset_bluetooth"
        )
        self.loop = asyncio.get_running_loop()
        self.queue = asyncio.Queue(maxsize=100)
        self.ble_io_lock = asyncio.Lock()
        self.ble_ready = False
        self.ble_wake = asyncio.Event()
        self.pending = {}
        self.last_drop_log = -60.0
        self.stop = asyncio.Event()
        self.power_refresh_requested = asyncio.Event()
        self.tcp_io_lock = asyncio.Lock()
        self.ble_failures = 0
        self.recovery_token = None
        self.recovery_issued = 0.0
        self.recovery_last_reset = 0.0
        self.recovery_resetting = False
        self.recovery_open = False
        self.writer_busy = False
        self.values = {}
        self.ble = None
        self.mqtt = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                client_id="bluetti-secure-" + self.serial)
        if cfg.get("mqtt_username"):
            self.mqtt.username_pw_set(cfg["mqtt_username"], cfg.get("mqtt_password",""))
        self.mqtt.will_set(self.prefix + "ble_available", "OFF", qos=1, retain=True)
        self.mqtt.on_connect = self.on_connect
        self.mqtt.on_message = self.on_message

    def recovery_event(self, event, **details):
        payload = {"event": event, **details}
        self.mqtt.publish(self.recovery_topic, json.dumps(payload),
                          qos=1, retain=False)

    def ble_failure(self):
        self.ble_ready = False
        self.state("ble_available", "OFF")
        self.pending.clear()
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()
        self.ble_failures += 1
        now = time.monotonic()
        if self.ble_failures < 3 or self.recovery_resetting or self.recovery_open:
            return
        # One alert per outage. Token remains valid until recovery or use.
        self.recovery_token = secrets.token_hex(12)
        self.recovery_open = True
        self.recovery_issued = now
        self.recovery_event(
            "reset_available", token=self.recovery_token,
            failures=self.ble_failures,
            reset_allowed=self.cfg.get("allow_bluetooth_reset") is True,
        )
        LOG.error("BLE unavailable after %d failed polls; "
                  "recovery authorization requested", self.ble_failures)

    def ble_success(self):
        self.ble_ready = True
        self.state("ble_available", "ON")
        self.ble_failures = 0
        if self.recovery_open:
            self.recovery_open = False
            self.recovery_token = None
            self.recovery_issued = 0.0
            self.recovery_event("recovered")
            LOG.info("BLE connection restored; recovery request invalidated")

    async def requested_adapter_reset(self, token):
        now = time.monotonic()
        if self.cfg.get("allow_bluetooth_reset") is not True:
            LOG.warning("Bluetooth reset denied: add-on option disabled")
            self.recovery_event("reset_denied", reason="disabled")
            return
        if (self.recovery_resetting or self.recovery_token is None
                or not secrets.compare_digest(token, self.recovery_token)
                or now - self.recovery_last_reset < 600):
            LOG.warning("Bluetooth reset request denied: stale/invalid token or cooldown")
            self.recovery_event("reset_denied", reason="expired_or_cooldown")
            return
        if not self.recovery_open:
            return
        if self.writer_busy:
            LOG.warning("Bluetooth reset deferred: pending BLE write")
            self.recovery_event("reset_denied", reason="pending_write")
            return
        self.recovery_resetting = True
        self.recovery_token = None  # Consume before any await; one-shot.
        self.recovery_last_reset = now
        self.recovery_event("reset_started")
        try:
            async with self.ble_io_lock:
                await reset_adapter(self.cfg.get("bluetooth_adapter", "hci0"), self.ble)
            self.recovery_event("reset_completed")
            LOG.info("User-approved Bluetooth adapter power cycle completed; "
                     "waiting for successful BLE poll")
        except Exception as exc:
            LOG.exception("User-approved Bluetooth adapter reset failed")
            self.recovery_event("reset_failed", reason=type(exc).__name__)
        finally:
            self.recovery_resetting = False
            self.ble_wake.set()

    def state(self, field, value):
        self.mqtt.publish(self.prefix + field, str(value), qos=1, retain=True)

    def on_connect(self, client, _userdata, _flags, code, _properties):
        if code != 0:
            LOG.error("MQTT connection error: %s", code)
            return
        client.subscribe(self.command_prefix + "+", qos=1)
        client.subscribe(self.reset_command_topic, qos=1)
        self.loop.call_soon_threadsafe(self.discovery)
        self.loop.call_soon_threadsafe(lambda: self.state("ble_available", "ON" if self.ble_ready else "OFF"))

    def on_message(self, _client, _userdata, message):
        if message.retain:
            return
        if message.topic == self.reset_command_topic:
            try:
                token = message.payload.decode("ascii")
            except UnicodeDecodeError:
                return
            if not re.fullmatch(r"[a-f0-9]{24}", token):
                LOG.warning("Invalid BLE reset token format")
                return
            self.loop.call_soon_threadsafe(
                lambda: asyncio.create_task(self.requested_adapter_reset(token))
            )
            return
        if not message.topic.startswith(self.command_prefix):
            return
        field = message.topic[len(self.command_prefix):]
        if field not in FIELDS:
            return
        try:
            payload = message.payload.decode("utf-8").strip()
        except UnicodeDecodeError:
            return
        if self.cfg.get("allow_writes") is not True:
            LOG.warning("Write blocked by allow_writes=false")
            return
        self.loop.call_soon_threadsafe(self.enqueue, field, payload)

    def enqueue(self, field, payload):
        if not self.ble_ready or self.recovery_resetting:
            now = time.monotonic()
            if now - self.last_drop_log >= 60:
                LOG.warning("BLE unavailable; discarding new commands (including %s)", field)
                self.last_drop_log = now
            return
        address = FIELDS[field][0]
        if address not in self.pending:
            self.queue.put_nowait(address)
        self.pending[address] = (field, payload, time.monotonic())

    def discovery(self):
        if self.cfg.get("ha_config") == "none":
            return
        device = {"identifiers":[self.serial], "manufacturer":"Bluetti",
                  "model":"AC500", "name":"AC500 " + self.serial}
        self.mqtt.publish(
            f"homeassistant/binary_sensor/{self.serial}_ble_available/config",
            json.dumps({"name": "BLE Available", "unique_id": f"{self.serial}_ble_available",
                        "object_id": "AC500_ble_available", "device": device,
                        "device_class": "connectivity", "state_topic": self.prefix + "ble_available",
                        "payload_on": "ON", "payload_off": "OFF"}), qos=1, retain=True)
        for field, (addr, lo, hi) in FIELDS.items():
            if field.startswith("ctrl_"):
                continue
            domain = ("switch" if field in BOOLEANS else
                      "select" if field in ("ups_mode","auto_sleep_mode") else "number")
            item = {"name":field.replace("_"," ").title(),
                    "unique_id":f"{self.serial}_{field}",
                    "object_id":"AC500_"+field, "device":device,
                    "state_topic":self.prefix+field,
                    "command_topic":self.command_prefix+field}
            if domain == "number":
                item.update(min=lo,max=hi,step=1,mode="box")
            if field == "grid_charge_amps":
                item["unit_of_measurement"] = "A"
            if field == "ups_mode":
                item["options"] = list(UPS)
            if field == "auto_sleep_mode":
                item["options"] = list(DISPLAY_NAMES.values())
            self.mqtt.publish(
                f"homeassistant/{domain}/{self.serial}_{field}/config",
                json.dumps(item), qos=1, retain=True)

    def parse(self, field, text):
        address, low, high = FIELDS[field]
        value = text.strip().upper()
        if field in BOOLEANS:
            parsed = {"ON":1, "OFF":0, "TRUE":1, "FALSE":0, "1":1, "0":0}[value]
        elif field in ("ups_mode", "ctrl_ups_mode"):
            parsed = UPS[value] if value in UPS else int(value)
        elif field in ("auto_sleep_mode","ctrl_display_timeout"):
            parsed = DISPLAY[value] if value in DISPLAY else int(value)
        else:
            parsed = int(value)
        if not low <= parsed <= high:
            raise ValueError(f"{field}: outside {low}..{high}")
        if address == 3015 and 3016 in self.values and parsed > self.values[3016]:
            raise ValueError("SOC start exceeds SOC end")
        if address == 3016 and 3015 in self.values and parsed < self.values[3015]:
            raise ValueError("SOC end below SOC start")
        return address, parsed

    def control_state(self, address, value):
        self.values[address] = value
        for field, (addr,_,_) in FIELDS.items():
            if addr != address:
                continue
            if field in BOOLEANS:
                result = "ON" if value else "OFF"
            elif field in ("ups_mode","ctrl_ups_mode"):
                result = next((name for name, val in UPS.items() if val == value), str(value))
            elif field == "auto_sleep_mode":
                result = DISPLAY_NAMES.get(value,str(value))
            elif field == "ctrl_display_timeout":
                result = {2:"30 s",3:"1 min",4:"5 min",5:"Never"}.get(value,str(value))
            else:
                result = value
            self.state(field, result)

    async def writer(self):
        while True:
            key = await self.queue.get()
            item = self.pending.pop(key, None)
            if item is None:
                self.queue.task_done()
                continue
            field, payload, queued_at = item
            self.writer_busy = True
            try:
                async with self.ble_io_lock:
                    if not self.ble_ready or self.recovery_resetting or time.monotonic() - queued_at > 30:
                        LOG.warning("Discarded unavailable or expired BLE command %s", field)
                        continue
                    address, value = self.parse(field,payload)
                    LOG.info("FC16 %s -> %s", field, value)
                    confirmed = await self.ble.write_and_verify(
                        address, value, FIELDS[field][1], FIELDS[field][2])
                self.control_state(address, confirmed)
                self.ble_success()
                if address in (3015, 3019) and self.cfg.get("modbus_host"):
                    # Both the minimum SOC threshold (charge start/stop) and
                    # grid charge current change the real AC input power.
                    # Refresh only after hardware confirmation; never publish
                    # the requested setpoint as measured power.
                    self.power_refresh_requested.set()
            except Exception as exc:
                LOG.warning("Secure command %s rejected or unconfirmed (%s: %s)", field, type(exc).__name__, exc, exc_info=bool(self.cfg.get("debug")))
                # A failed BLE connect/read is a link outage, whereas a
                # device-rejected FC16 value is not necessarily one.
                if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
                    self.ble_failure()
                    self.ble_wake.set()
            finally:
                self.writer_busy = False
                self.queue.task_done()

    async def ble_poll(self):
        interval = max(1, int(self.cfg.get("poll_sec", 120)))
        failures = 0
        while True:
            raw = {}
            unavailable = False
            try:
                for start, count in BLE_READS:
                    # Give pending writes priority; they use the same BLE link.
                    if self.ble_ready and not self.queue.empty():
                        break
                    try:
                        async with self.ble_io_lock:
                            if self.recovery_resetting:
                                break
                            values = await self.ble.read(start, count)
                        raw.update({start+i: n for i, n in enumerate(values)})
                    except Exception as exc:
                        # A connection/handshake/read failure typically affects
                        # the entire encrypted session, not just this register.
                        # Do not attempt all remaining registers against a
                        # disconnected AC500 (each attempt may take 25 s).
                        LOG.warning("BLE unavailable at FC03 %d x%d (%s: %s)",
                                    start, count, type(exc).__name__, exc)
                        unavailable = True
                        break
                for name, (addr, places) in LEGACY.items():
                    if addr in raw and not (name == "total_battery_voltage"
                                           and self.cfg.get("modbus_host")):
                        self.state(name, raw[addr] / (10**places) if places else raw[addr])
                if 3004 in raw:
                    self.state("split_phase_on", "ON" if raw[3004] else "OFF")
                if 3005 in raw:
                    self.state("split_phase_machine_mode", {0:"SLAVE",1:"MASTER"}.get(raw[3005], str(raw[3005])))
                if 70 in raw:
                    modes = {0:"STOP",1:"INVERTER_OUTPUT",2:"BYPASS_OUTPUT_C",3:"BYPASS_OUTPUT_D",4:"LOAD_MATCHING"}
                    self.state("ac_output_mode", modes.get(raw[70], str(raw[70])))
                if 43 in raw and not self.cfg.get("modbus_host"):
                    self.state("total_battery_percent", raw[43])
                    self.state("battery_soc", raw[43])
                if 170 in raw and 172 in raw:
                    self.state("dc_input_voltage2", raw[170] / 10)
                    self.state("dc_input_power2", raw[172])
                for address in sorted({a for a, _, _ in FIELDS.values()}):
                    if address in raw:
                        self.control_state(address, raw[address])
                if raw:
                    LOG.info("BLE poll completed (%d registers)", len(raw))
            except Exception:
                LOG.exception("BLE poll error")
                unavailable = True
            if unavailable:
                failures += 1
                self.ble_failure()
                delay = min(120, 15 * (2 ** min(failures - 1, 3)))
                LOG.warning("BLE poll recovery pause: %d s (failure %d); "
                            "Modbus TCP remains active", delay, failures)
                await self.wait_ble(delay)
            else:
                # Only a full, nonempty read proves the BLE link recovered.
                if len(raw) == sum(count for _, count in BLE_READS):
                    failures = 0
                    self.ble_success()
                await self.wait_ble(interval)

    async def wait_ble(self, delay):
        try:
            await asyncio.wait_for(self.ble_wake.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
        finally:
            self.ble_wake.clear()

    async def tcp_read(self, address, count):
        # AC500 allows few Modbus connections; never overlap our own reads.
        async with self.tcp_io_lock:
            reader,writer = await asyncio.wait_for(
                asyncio.open_connection(self.cfg["modbus_host"],
                                        int(self.cfg.get("modbus_port",502))), 4)
            try:
                request = struct.pack(">HHHBBHH",1,0,6,1,3,address,count)
                writer.write(request)
                await asyncio.wait_for(writer.drain(),4)
                header = await asyncio.wait_for(reader.readexactly(7),4)
                tx,proto,length,unit = struct.unpack(">HHHB",header)
                if (tx,proto,unit) != (1,0,1) or not 3 <= length <= 253:
                    raise ValueError("Invalid TCP MBAP response")
                pdu = await asyncio.wait_for(reader.readexactly(length-1),4)
                if pdu[0] != 3 or pdu[1] != count*2 or len(pdu) != 2+count*2:
                    raise ValueError("Invalid TCP Modbus FC03 response")
                return struct.unpack(">"+"H"*count,pdu[2:])
            finally:
                writer.close()
                await writer.wait_closed()

    async def tcp_poll(self):
        interval = max(2,int(self.cfg.get("modbus_poll_sec",5)))
        while True:
            try:
                freq = (await self.tcp_read(50214,1))[0]
                pv = (await self.tcp_read(50004,1))[0]
                battery = await self.tcp_read(51002,3)
                pv1 = await self.tcp_read(50269,2)
                pv2 = (await self.tcp_read(50273,1))[0]
                ac_switch = (await self.tcp_read(57001,1))[0]
                dc_switch = (await self.tcp_read(57005,1))[0]
                soc = await self.tcp_read(57016,2)
                if not (0 <= battery[2] <= 100 and 250 <= battery[0] <= 700
                        and 0 <= soc[0] <= soc[1] <= 100):
                    raise ValueError("Implausible Modbus readings")
                states = {"dc_input_power":pv, "total_battery_percent":battery[2],
                          "battery_soc":battery[2], "total_battery_voltage":battery[0]/10,
                          "total_battery_current":battery[1]/10,
                          "dc_input_power1":pv1[0], "dc_input_voltage1":pv1[1]/10,
                          "dc_input_power2":pv2}
                for field,value in states.items():
                    self.state(field,value)
                for address,value in ((3007,ac_switch),(3008,dc_switch),
                                      (3015,soc[0]),(3016,soc[1])):
                    self.control_state(address,value)
            except Exception as exc:
                LOG.warning("Modbus TCP poll failed: %s",exc)
            await asyncio.sleep(interval)

    async def tcp_power_poll(self):
        # Dedicated, BLE-independent fast polling. Both power sensors are
        # real AC500 readings; no values are inferred from charging settings.
        interval = 2.0
        while True:
            self.power_refresh_requested.clear()
            try:
                ac_input = (await self.tcp_read(50215, 1))[0]
                ac_output = (await self.tcp_read(50217, 1))[0]
                self.state("ac_input_power", ac_input)
                self.state("ac_output_power", ac_output)
                if self.cfg.get("debug"):
                    LOG.debug("Fast Modbus AC input=%d W, output=%d W",
                              ac_input, ac_output)
            except Exception as exc:
                LOG.warning("Fast Modbus power poll failed: %s", exc)
            # A confirmed FC16 wakes the next reading immediately; otherwise
            # sample both powers every 2 s plus network read duration.
            try:
                await asyncio.wait_for(self.power_refresh_requested.wait(),
                                       timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def run(self):
        module_dir = Path("/run/bluetti_secure_module")
        digest = prepare(Path("/config/bluetti_secure"),module_dir)
        LOG.info("Prepared authorized module (SHA256 %s)",digest)
        os.chdir(module_dir)
        sys.path.insert(0,str(module_dir))
        from secure_ble import SecureBLE
        self.ble = SecureBLE(self.cfg["bt_mac"])
        self.mqtt.connect(self.cfg.get("mqtt_host") or "core-mosquitto",
                          int(self.cfg.get("mqtt_port") or 1883),60)
        self.mqtt.loop_start()
        jobs = [asyncio.create_task(self.writer()),asyncio.create_task(self.ble_poll())]
        if self.cfg.get("modbus_host"):
            jobs.append(asyncio.create_task(self.tcp_poll()))
            jobs.append(asyncio.create_task(self.tcp_power_poll()))
        try:
            await self.stop.wait()
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs,return_exceptions=True)
            await self.ble.close()
            self.state("ble_available", "OFF")
            self.mqtt.loop_stop()
            self.mqtt.disconnect()

async def main():
    config = json.loads(Path("/data/options.json").read_text())
    logging.basicConfig(level=logging.DEBUG if config.get("debug") else logging.INFO)
    if not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", config.get("bt_mac","")):
        raise ValueError("Invalid bt_mac")
    if not re.fullmatch(r"\d{5,20}",str(config.get("device_serial",""))):
        raise ValueError("Invalid device_serial")
    bridge = Bridge(config)
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM,bridge.stop.set)
    asyncio.get_running_loop().add_signal_handler(signal.SIGINT,bridge.stop.set)
    await bridge.run()

if __name__ == "__main__":
    asyncio.run(main())
