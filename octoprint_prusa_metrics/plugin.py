"""OctoPrint plugin exposing printer telemetry as Prometheus metrics, plus the
printer firmware version parsed out of the M115 handshake.

Read-only towards the printer by design: the plugin observes the gcode stream and
the public PrinterInterface, and never sends a command to the printer. Two things
reach OctoPrint itself: a heartbeat event every 30 s, to measure event delivery, and
an opt-in restart of OctoPrint when that delivery has stalled and no print is active
(``event_stall_restart``, off by default).
"""

import json
import os
import platform
import shlex
import socket
import subprocess  # nosec B404
import sys
import threading
import time

import flask
import octoprint.plugin
from octoprint.access import READONLY_GROUP
from octoprint.access.permissions import Permissions
from octoprint.events import Events, eventManager
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest

from .collector import build_metrics
from .heartbeat import EventHeartbeat
from .layers import current_layer
from .parsing import (
    FANS,
    BusyTracker,
    ExtrusionTracker,
    MmuTracker,
    MovementTracker,
    firmware_labels,
    is_resend_request,
    parse_fan_error,
    parse_fan_speed,
    parse_heater_pwm,
    parse_m115,
)

__plugin_name__ = "Prusa Metrics"
__plugin_pythoncompat__ = ">=3.7,<4"

HEARTBEAT_EVENT = "plugin_prusa_metrics_heartbeat"
# How often the heartbeat thread wakes to fire a heartbeat and check for a stall.
HEARTBEAT_TICK = 5.0
# A layer analysis of a very large file still finishes well inside this; past it
# something is wrong and the layer metrics are left out for that print.
LAYER_ANALYSIS_TIMEOUT = 1800
# Helper another plugin can offer to veto a restart while an interrupted print may
# still be resumed (octoprint-power-panic offers it).
RECOVERY_PENDING_HELPER = "print_recovery_pending"


class _SnapshotCollector:
    """Adapter letting prometheus_client pull a fresh snapshot per scrape."""

    def __init__(self, plugin):
        self._plugin = plugin

    def collect(self):
        return build_metrics(self._plugin.build_snapshot())


class PrusaMetricsPlugin(
    octoprint.plugin.StartupPlugin,
    octoprint.plugin.ShutdownPlugin,
    octoprint.plugin.EventHandlerPlugin,
    octoprint.plugin.ProgressPlugin,
    octoprint.plugin.BlueprintPlugin,
    octoprint.plugin.SettingsPlugin,
    octoprint.plugin.TemplatePlugin,
):
    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._registry = CollectorRegistry()
        self._firmware = None
        self._mmu = MmuTracker()
        self._busy = BusyTracker()
        self._heater_pwm = {}
        self._clients = 0
        self._fan_speed = 0.0
        self._extrusion = ExtrusionTracker()
        self._movement = MovementTracker()
        self._prints = {"started": 0, "done": 0, "failed": 0, "cancelled": 0}
        self._print_time_total = 0.0
        self._last_print_time = None
        self._timelapse_captures = 0
        self._timelapse_renders = 0
        self._slice_progress = None
        self._lines_sent = 0
        self._resend_requests = 0
        self._fan_errors = dict.fromkeys(FANS, 0)
        # Per-print figures are derived by diffing the lifetime totals against
        # a baseline captured at PrintStarted, so there is only ever one source
        # of truth for each quantity.
        self._printing = False
        self._print_baseline = self._totals()
        self._last_print_totals = None
        self._heartbeat = EventHeartbeat()
        self._stopping = threading.Event()
        # Layer lookup for the file being printed (layers.py); keyed by
        # (path, date, size) so a re-upload under the same name is re-read.
        self._layer_key = None
        self._layer_lookup = None

    # ~~ SettingsPlugin

    def get_settings_defaults(self):
        return {
            # Restart OctoPrint when its event delivery has stalled this long and no
            # print is active. Off by default: it changes more than metrics.
            "event_stall_restart": False,
            "event_stall_restart_minutes": 15,
            # Not in a UI; tests shorten it.
            "heartbeat_interval_seconds": 30,
            # Current layer / layer count: reads each printed file once in a
            # separate process. A checkbox in Settings, for slow hosts.
            "layer_metrics": True,
        }

    # ~~ TemplatePlugin

    def get_template_configs(self):
        # Bound to OctoPrint's settings view model: templates/prusa_metrics_settings.jinja2
        return [{"type": "settings", "name": "Prusa Metrics", "custom_bindings": False}]

    def is_template_autoescaped(self):
        # The settings page interpolates nothing; opt in ahead of OctoPrint 1.13
        # making autoescape mandatory.
        return True

    def get_template_folder(self):
        # The entry point is this submodule, so OctoPrint's default (_basefolder,
        # derived from the entry point's file) would be ".../plugin.py/templates".
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")

    # ~~ StartupPlugin / ShutdownPlugin

    def on_after_startup(self):
        self._registry.register(_SnapshotCollector(self))
        threading.Thread(
            target=self._heartbeat_loop, name="prusa-metrics-heartbeat", daemon=True
        ).start()
        self._logger.info(
            "Prusa Metrics ready; scrape /plugin/prusa_metrics/metrics. "
            "Firmware info appears after the next printer connect."
        )

    def on_shutdown(self):
        self._stopping.set()

    # ~~ Event-delivery heartbeat

    def _heartbeat_loop(self):
        while not self._stopping.wait(self._heartbeat_tick_seconds()):
            try:
                self._heartbeat_tick(time.time())
            except Exception:
                self._logger.exception("Event heartbeat failed")

    def _heartbeat_tick_seconds(self):
        try:
            interval = self._settings.get_float(["heartbeat_interval_seconds"]) or HEARTBEAT_TICK
        except Exception:
            interval = HEARTBEAT_TICK
        return max(0.2, min(HEARTBEAT_TICK, interval / 2))

    def _heartbeat_tick(self, now):
        interval = self._settings.get_float(["heartbeat_interval_seconds"])
        if self._heartbeat.due(now, interval):
            self._heartbeat.fired(now)
            # Queued behind whatever OctoPrint is delivering; on_event records its arrival.
            eventManager().fire(HEARTBEAT_EVENT, {"sent": now})

        enabled = self._settings.get_boolean(["event_stall_restart"])
        threshold = self._settings.get_float(["event_stall_restart_minutes"]) * 60
        lag = self._heartbeat.lag(now)
        if not enabled or lag < threshold:
            return
        print_active = self._print_active()
        recovery_pending = self._recovery_pending()
        if self._heartbeat.should_restart(now, enabled, threshold, print_active, recovery_pending):
            self._restart_octoprint(lag)

    def _print_active(self):
        """True unless the printer is certainly not printing (errs towards True)."""
        try:
            p = self._printer
            return any(
                getattr(p, name)()
                for name in ("is_printing", "is_paused", "is_pausing", "is_cancelling")
                if hasattr(p, name)
            )
        except Exception:
            self._logger.exception("Could not read the printer state; not restarting")
            return True

    def _recovery_pending(self):
        """True if any plugin reports an interrupted print that may still be resumed."""
        for identifier in list(self._plugin_manager.enabled_plugins):
            helpers = self._plugin_manager.get_helpers(identifier, RECOVERY_PENDING_HELPER)
            helper = (helpers or {}).get(RECOVERY_PENDING_HELPER)
            if not callable(helper):
                continue
            try:
                if helper():
                    return True
            except Exception:
                self._logger.exception(
                    "%s.%s failed; not restarting", identifier, RECOVERY_PENDING_HELPER
                )
                return True
        return False

    def _restart_octoprint(self, lag):
        command = self._settings.global_get(["server", "commands", "serverRestartCommand"])
        if not command:
            self._logger.error(
                "OctoPrint's event delivery has stalled for %ds, but no server restart "
                "command is configured (Settings > Server > Commands); not restarting",
                lag,
            )
            return
        self._logger.error(
            "OctoPrint's event delivery has stalled for %ds and no print is active; "
            "restarting OctoPrint with its configured restart command: %s",
            lag,
            command,
        )
        # The same command OctoPrint's own "Restart OctoPrint" runs (operator-configured),
        # without a shell.
        subprocess.Popen(shlex.split(command))  # nosec B603

    # ~~ BlueprintPlugin

    @octoprint.plugin.BlueprintPlugin.route("/metrics", methods=["GET"])
    def metrics_endpoint(self):
        # content_type, not mimetype: CONTENT_TYPE_LATEST already carries a
        # charset, and Flask appends another to a bare mimetype, yielding a
        # malformed "...; charset=utf-8; charset=utf-8" header.
        return flask.Response(generate_latest(self._registry), content_type=CONTENT_TYPE_LATEST)

    @octoprint.plugin.BlueprintPlugin.route("/gcode_scripts", methods=["GET"])
    @Permissions.PLUGIN_PRUSA_METRICS_GCODE_SCRIPTS.require(403)
    def gcode_scripts_endpoint(self):
        # OctoPrint 2.x's settings API shows these only to accounts that may
        # also change every setting. Sources, not rendered: they are Jinja templates.
        store = self._settings.settings
        return flask.jsonify(
            scripts={
                name: store.loadScript("gcode", name, source=True)
                for name in sorted(store.listScripts("gcode"))
            }
        )

    def is_blueprint_protected(self):
        # Prometheus scrapers have no way to present an OctoPrint API key, so
        # /metrics is open. Keep it on a trusted network. Other routes carry
        # their own permission check.
        return False

    def is_blueprint_csrf_protected(self):
        # GET-only and side-effect free.
        return False

    # ~~ Hooks

    def on_gcode_received(self, comm, line, *args, **kwargs):
        if not line:
            return line

        if "FIRMWARE_NAME:" in line:
            fields = parse_m115(line)
            if fields:
                with self._lock:
                    self._firmware = firmware_labels(fields)

        if "MMU" in line:
            with self._lock:
                self._mmu.feed(line)

        if is_resend_request(line):
            with self._lock:
                self._resend_requests += 1

        fan = parse_fan_error(line)
        if fan:
            self._logger.warning("The printer reports a fan error: %s", line.strip())
            with self._lock:
                self._fan_errors[fan] += 1

        if "busy:" in line:
            with self._lock:
                self._busy.feed(line, time.monotonic())

        # Heater PWM rides along in every temperature report.
        if "@:" in line:
            pwm = parse_heater_pwm(line)
            if pwm:
                with self._lock:
                    self._heater_pwm = pwm

        return line

    def on_gcode_sent(self, comm, phase, cmd, cmd_type, gcode, *args, **kwargs):
        if not cmd:
            return
        with self._lock:
            self._extrusion.feed(cmd)
            self._movement.feed(cmd)
            self._fan_speed = parse_fan_speed(cmd, self._fan_speed)
            self._lines_sent += 1

    # ~~ ProgressPlugin

    def on_slicing_progress(
        self,
        slicer,
        source_location,
        source_path,
        destination_location,
        destination_path,
        progress,
    ):
        # Deliberately unlabelled by path: a per-file label would add a new
        # timeseries for every model ever sliced, and leak model names.
        with self._lock:
            self._slice_progress = progress

    # ~~ EventHandlerPlugin

    def on_event(self, event, payload):
        if event == HEARTBEAT_EVENT:
            self._heartbeat.delivered((payload or {}).get("sent"), time.time())
            return
        with self._lock:
            if event == Events.CLIENT_OPENED:
                self._clients += 1
            elif event == Events.CLIENT_CLOSED:
                self._clients = max(0, self._clients - 1)
            elif event == Events.PRINT_STARTED:
                self._prints["started"] += 1
                self._printing = True
                self._print_baseline = self._totals()
            elif event == Events.PRINT_DONE:
                self._prints["done"] += 1
                self._record_print_finished(payload)
            elif event == Events.PRINT_FAILED:
                # OctoPrint fires PRINT_FAILED *as well as* PRINT_CANCELLED for
                # a cancelled job, from the same handler and with the same
                # payload, distinguished only by this reason field. Counting
                # both would book one job as two outcomes and add its elapsed
                # time to the running total twice.
                if (payload or {}).get("reason") != "cancelled":
                    self._prints["failed"] += 1
                    self._record_print_finished(payload)
            elif event == Events.PRINT_CANCELLED:
                self._prints["cancelled"] += 1
                self._record_print_finished(payload)
            elif event == Events.CAPTURE_DONE:
                # One timelapse *frame*, not a finished movie.
                self._timelapse_captures += 1
            elif event == Events.MOVIE_DONE:
                self._timelapse_renders += 1

    def _totals(self):
        """Lifetime counters that per-print figures are diffed against."""
        totals = {"extrusion": self._extrusion.total_mm}
        totals.update(self._movement.totals)
        return totals

    def _since_baseline(self):
        current = self._totals()
        return {k: current[k] - self._print_baseline.get(k, 0.0) for k in current}

    def _record_print_finished(self, payload):
        elapsed = (payload or {}).get("time")
        if elapsed is not None:
            self._last_print_time = elapsed
            self._print_time_total += elapsed
        self._last_print_totals = self._since_baseline()
        self._printing = False

    # ~~ Snapshot

    def build_snapshot(self):
        data = {}
        temperatures = {}
        try:
            data = self._printer.get_current_data() or {}
            temperatures = self._printer.get_current_temperatures() or {}
        except Exception:
            # A scrape must never take the endpoint down just because the
            # printer subsystem is mid-reconnect.
            self._logger.exception("Failed to read printer state for scrape")

        state = data.get("state") or {}
        progress = data.get("progress") or {}
        job = data.get("job") or {}
        layers = self._layer_snapshot(state, progress, job)

        with self._lock:
            return {
                "info": {
                    "octoprint_version": _octoprint_version(),
                    "plugin_version": _plugin_version(),
                    "python_version": platform.python_version(),
                    "hostname": socket.gethostname(),
                    "os": platform.system(),
                },
                "firmware": dict(self._firmware) if self._firmware else None,
                "mmu": self._mmu.version_labels,
                "mmu_registers": self._mmu.named_registers,
                "mmu_error": self._mmu.error_labels,
                "mmu_progress": self._mmu.progress_labels,
                "mmu_seen": self._mmu.seen,
                "heater_pwm": dict(self._heater_pwm),
                "position": self._movement.position,
                "job_filament_mm": _job_filament_mm(job),
                "layers": layers,
                "flags": dict(state.get("flags") or {}),
                "state_text": state.get("text"),
                "busy_state": self._busy.state(time.monotonic()),
                "temperatures": _clean_temperatures(temperatures),
                "job": {
                    "completion": progress.get("completion"),
                    "print_time": progress.get("printTime"),
                    "print_time_left": progress.get("printTimeLeft"),
                    "estimated": job.get("estimatedPrintTime"),
                },
                "clients": self._clients,
                "fan_speed": self._fan_speed,
                "slice_progress": self._slice_progress,
                "prints": dict(self._prints),
                "print_time_total": self._print_time_total,
                "extrusion_total_mm": self._extrusion.total_mm,
                "travel_total_mm": dict(self._movement.totals),
                "timelapse_captures": self._timelapse_captures,
                "timelapse_renders": self._timelapse_renders,
                "lines_sent": self._lines_sent,
                "resend_requests": self._resend_requests,
                "fan_errors": dict(self._fan_errors),
                "event_delivery_lag": self._heartbeat.lag(time.time()),
                "event_heartbeat_last_delivered": self._heartbeat.last_delivered,
                "last_print_time": self._last_print_time,
                # Live per-print figures only while a print is running; the
                # frozen last_print_* set is what remains between prints.
                "current_print": self._since_baseline() if self._printing else None,
                "last_print": dict(self._last_print_totals) if self._last_print_totals else None,
            }

    # ~~ Layers

    def _layer_snapshot(self, state, progress, job):
        """Current layer and layer count, as OctoPrint's GCode Viewer shows them.

        The viewer's layer logic is the same in 1.11.8 and 2.0.2; only the
        progress figure it looks layers up with changed (_viewer_progress).

        Off with the layer_metrics setting. Only while a local file is printing
        or paused (the viewer doesn't load SD files either). The first scrape of
        a print starts the file analysis in the background; the metrics appear
        once it finishes.
        """
        if not self._settings.get_boolean(["layer_metrics"]):
            return None
        flags = state.get("flags") or {}
        if not (flags.get("printing") or flags.get("paused")):
            return None
        file_info = job.get("file") or {}
        if file_info.get("origin") != "local" or not file_info.get("path"):
            return None
        key = (file_info["path"], file_info.get("date"), file_info.get("size"))
        with self._lock:
            if self._layer_key != key:
                self._layer_key = key
                self._layer_lookup = None
                threading.Thread(
                    target=self._analyze_layers,
                    args=(key,),
                    name="prusa-metrics-layers",
                    daemon=True,
                ).start()
            lookup = self._layer_lookup
        if not lookup:
            return None
        index = current_layer(lookup, _viewer_progress(progress, file_info))
        return {
            "current": index + 1 if index is not None else None,
            "total": len(lookup),
        }

    def _analyze_layers(self, key):
        path = key[0]
        started = time.monotonic()
        try:
            disk_path = self._file_manager.path_on_disk("local", path)
            # A separate, low-priority process: parsing a large file in a thread
            # here would hold the GIL that OctoPrint's serial thread needs.
            result = subprocess.run(  # nosec B603
                [sys.executable, "-m", "octoprint_prusa_metrics.layers", "--nice", disk_path],
                capture_output=True,
                text=True,
                timeout=LAYER_ANALYSIS_TIMEOUT,
                check=True,
            )
            lookup = json.loads(result.stdout)
        except subprocess.CalledProcessError as exc:
            self._logger.error(
                "Layer analysis of %s failed: %s", path, (exc.stderr or "").strip()[-500:]
            )
            return
        except Exception:
            self._logger.exception("Layer analysis of %s failed", path)
            return
        with self._lock:
            if self._layer_key == key:
                self._layer_lookup = lookup
        self._logger.info(
            "Layer analysis of %s: %d layers in %.1f s",
            path,
            len(lookup),
            time.monotonic() - started,
        )


def _job_filament_mm(job):
    """Total estimated filament for the current job, summed across tools."""
    filament = (job or {}).get("filament")
    if not isinstance(filament, dict):
        return None
    total = 0.0
    found = False
    for entry in filament.values():
        if isinstance(entry, dict) and entry.get("length") is not None:
            total += entry["length"]
            found = True
    return total if found else None


# Fields Marlin emits on its M109/M190 heat-up progress line that are numbers
# but not temperatures: the active extruder index and the residency countdown
# in seconds. OctoPrint's temperature parser matches any "KEY:number" pair, so
# both arrive as sensors, and it never clears a sensor once seen -- they would
# otherwise sit in the temperature metric at their final heat-up value until
# the next restart.
NON_TEMPERATURE_SENSORS = frozenset({"E", "W"})


def _clean_temperatures(temperatures):
    """Keep only sensors OctoPrint reports as dicts with numeric readings."""
    cleaned = {}
    for sensor, values in (temperatures or {}).items():
        if sensor in NON_TEMPERATURE_SENSORS:
            continue
        if isinstance(values, dict):
            cleaned[sensor] = {
                "actual": values.get("actual"),
                "target": values.get("target"),
            }
    return cleaned


def _viewer_progress(progress, file_info):
    """The percentage the GCode Viewer looks the current layer up with.

    OctoPrint 2.x's viewer uses filepos * 100 / file size; 1.x used
    progress.completion. Same order of operations as the JS, so a layer
    boundary lands on the same side.
    """
    filepos = progress.get("filepos")
    size = file_info.get("size")
    if _octoprint_major() >= 2:
        if filepos is None or not size:
            return None
        return (filepos * 100.0) / size
    return progress.get("completion")


def _octoprint_major():
    try:
        return int(str(_octoprint_version()).split(".")[0])
    except ValueError:
        return 0


def _octoprint_version():
    try:
        from octoprint import __version__

        return __version__
    except Exception:
        return "unknown"


def _plugin_version():
    try:
        from importlib.metadata import version

        return version("octoprint-prusa-metrics")
    except Exception:
        return "unknown"


def __plugin_load__():
    plugin = PrusaMetricsPlugin()

    global __plugin_implementation__
    __plugin_implementation__ = plugin

    global __plugin_hooks__
    __plugin_hooks__ = {
        "octoprint.comm.protocol.gcode.received": plugin.on_gcode_received,
        "octoprint.comm.protocol.gcode.sent": plugin.on_gcode_sent,
        "octoprint.events.register_custom_events": _register_custom_events,
        "octoprint.access.permissions": _additional_permissions,
    }


def _register_custom_events(*args, **kwargs):
    # Registered as "plugin_prusa_metrics_heartbeat" (OctoPrint adds the prefix).
    return ["heartbeat"]


def _additional_permissions(*args, **kwargs):
    return [
        {
            # Becomes PLUGIN_PRUSA_METRICS_GCODE_SCRIPTS.
            "key": "GCODE_SCRIPTS",
            "name": "View G-code scripts",
            "description": "Allows to view OctoPrint's G-code scripts, but not to change them.",
            "roles": ["gcode_scripts"],
            "default_groups": [READONLY_GROUP],
        }
    ]
