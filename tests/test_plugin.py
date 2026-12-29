"""Integration tests against the real OctoPrint plugin API.

These import octoprint proper, so they catch mixin/hook/event drift that a
stubbed test would silently pass over.
"""

import logging

import pytest
from octoprint.events import Events
from prometheus_client import CollectorRegistry, generate_latest

from octoprint_prusa_metrics import plugin as plugin_module
from octoprint_prusa_metrics.collector import build_metrics
from octoprint_prusa_metrics.plugin import PrusaMetricsPlugin


def render_snapshot(snapshot):
    """Render a snapshot through the real collector, as a scrape would."""
    registry = CollectorRegistry()

    class _Collector:
        def collect(self):
            return build_metrics(snapshot)

    registry.register(_Collector())
    return generate_latest(registry).decode()


PRUSA_M115 = (
    "FIRMWARE_NAME:Prusa-Firmware 3.14.1 based on Marlin "
    "FIRMWARE_URL:https://github.com/prusa3d/Prusa-Firmware "
    "PROTOCOL_VERSION:1.0 MACHINE_TYPE:Prusa i3 MK3S EXTRUDER_COUNT:1"
)


class FakePrinter:
    def __init__(self, data=None, temperatures=None, raises=False):
        self._data = data or {}
        self._temperatures = temperatures or {}
        self._raises = raises

    def get_current_data(self):
        if self._raises:
            raise RuntimeError("printer is reconnecting")
        return self._data

    def get_current_temperatures(self):
        if self._raises:
            raise RuntimeError("printer is reconnecting")
        return self._temperatures


class FakeSettings:
    """The plugin's own settings, as OctoPrint would hand them over."""

    def __init__(self, **overrides):
        self._values = {**PrusaMetricsPlugin().get_settings_defaults(), **overrides}

    def get_boolean(self, path):
        return bool(self._values[path[0]])

    def get_float(self, path):
        return float(self._values[path[0]])


@pytest.fixture
def plugin():
    instance = PrusaMetricsPlugin()
    instance._logger = logging.getLogger("test")
    instance._settings = FakeSettings()
    instance._printer = FakePrinter(
        data={
            "state": {"text": "Printing", "flags": {"operational": True, "printing": True}},
            "progress": {"completion": 50.0, "printTime": 600, "printTimeLeft": 600},
            "job": {"estimatedPrintTime": 1200},
        },
        temperatures={"tool0": {"actual": 215.0, "target": 215.0}},
    )
    return instance


class TestPluginRegistration:
    def test_plugin_load_wires_implementation_and_hooks(self):
        plugin_module.__plugin_load__()
        assert isinstance(plugin_module.__plugin_implementation__, PrusaMetricsPlugin)
        hooks = plugin_module.__plugin_hooks__
        assert "octoprint.comm.protocol.gcode.received" in hooks
        assert "octoprint.comm.protocol.gcode.sent" in hooks

    def test_metrics_route_is_registered_on_the_blueprint(self, plugin):
        rules = plugin.metrics_endpoint._blueprint_rules
        assert rules["metrics_endpoint"] == [("/metrics", {"methods": ["GET"]})]

    def test_endpoint_is_unauthenticated_for_prometheus(self, plugin):
        assert plugin.is_blueprint_protected() is False
        assert plugin.is_blueprint_csrf_protected() is False


class TestFirmwareCapture:
    def test_m115_response_populates_firmware(self, plugin):
        plugin.on_gcode_received(None, PRUSA_M115)
        assert plugin.build_snapshot()["firmware"]["firmware_version"] == "3.14.1"

    def test_hook_returns_line_unmodified(self, plugin):
        assert plugin.on_gcode_received(None, PRUSA_M115) == PRUSA_M115
        assert plugin.on_gcode_received(None, "ok") == "ok"

    def test_firmware_absent_before_any_m115(self, plugin):
        assert plugin.build_snapshot()["firmware"] is None

    def test_mmu_version_captured_from_protocol_reads(self, plugin):
        # Verbatim from the MK3S+/MMU3 init exchange.
        for line in (
            "echo:MMU2:<S0 A3*22.",
            "echo:MMU2:<S1 A0*34.",
            "echo:MMU2:<S2 A3*70.",
            "echo:MMU2:<S3 A380*d9.",
        ):
            plugin.on_gcode_received(None, line)
        assert plugin.build_snapshot()["mmu"] == {
            "mmu_version": "3.0.3",
            "mmu_build": "896",
        }

    def test_mmu_absent_before_init_exchange(self, plugin):
        assert plugin.build_snapshot()["mmu"] is None


class TestWithoutMmu:
    """A printer with no MMU, or one that is powered off/disconnected, must
    degrade to 'no MMU metric' rather than erroring anywhere."""

    # A plain MK3S reports one extruder and no PRUSA_MMU2 capability.
    NON_MMU_M115 = (
        "FIRMWARE_NAME:Prusa-Firmware 3.14.1 based on Marlin "
        "PROTOCOL_VERSION:1.0 MACHINE_TYPE:Prusa i3 MK3S EXTRUDER_COUNT:1"
    )

    @pytest.fixture
    def no_mmu_plugin(self):
        instance = PrusaMetricsPlugin()
        instance._logger = logging.getLogger("test")
        instance._settings = FakeSettings()
        instance._printer = FakePrinter(
            data={"state": {"text": "Operational", "flags": {"operational": True}}},
            # Single tool, no MMU slots.
            temperatures={
                "tool0": {"actual": 21.0, "target": 0.0},
                "bed": {"actual": 20.0, "target": 0.0},
            },
        )
        return instance

    def test_no_mmu_traffic_yields_no_mmu_metric_and_no_error(self, no_mmu_plugin):
        no_mmu_plugin.on_gcode_received(None, self.NON_MMU_M115)
        snapshot = no_mmu_plugin.build_snapshot()
        assert snapshot["mmu"] is None
        output = render_snapshot(snapshot)
        assert "octoprint_mmu_" not in output
        # Everything else still reports.
        assert 'firmware_version="3.14.1"' in output
        assert 'octoprint_temperature_actual_celsius{sensor="tool0"} 21.0' in output
        assert 'octoprint_printer_state{state="Operational"} 1.0' in output

    def test_mmu_erroring_does_not_produce_a_version(self, no_mmu_plugin):
        # An MMU that is present but faulted answers the state poll with an
        # error and never completes the S0-S3 version exchange.
        for line in (
            "echo:MMU2:<X0 E8008*1b.",
            "echo:MMU2:Command Error, last bytes: 00 00 58",
            "echo:MMU2:<R8 A1*98.",
        ):
            no_mmu_plugin.on_gcode_received(None, line)
        snapshot = no_mmu_plugin.build_snapshot()
        assert snapshot["mmu"] is None
        assert "octoprint_mmu_info" not in render_snapshot(snapshot)

    def test_partial_version_exchange_is_not_reported(self, no_mmu_plugin):
        # MMU powered off midway: some replies arrive, the rest never do.
        no_mmu_plugin.on_gcode_received(None, "echo:MMU2:<S0 A3*22.")
        no_mmu_plugin.on_gcode_received(None, "echo:MMU2:<S1 A0*34.")
        assert no_mmu_plugin.build_snapshot()["mmu"] is None

    def test_mmu_named_gcode_file_is_not_mistaken_for_a_version(self, no_mmu_plugin):
        # Real filenames on this printer embed "MMU3"; the M20 listing must not
        # be parsed as MMU protocol traffic.
        no_mmu_plugin.on_gcode_received(
            None, 'CUPHOL~1.GCO 10487787 0x50d94ec7 "cupholder_MK3SMMU3_7h56m.gcode"'
        )
        assert no_mmu_plugin.build_snapshot()["mmu"] is None

    def test_full_render_is_stable_with_no_mmu(self, no_mmu_plugin):
        # The whole exposition must render cleanly start to finish.
        output = render_snapshot(no_mmu_plugin.build_snapshot())
        for expected in (
            "octoprint_info",
            "octoprint_printer_flag",
            "octoprint_temperature_actual_celsius",
            "octoprint_prints_total",
            "octoprint_travel_mm_total",
            "octoprint_timelapse_captures_total",
        ):
            assert expected in output


class TestGcodeSent:
    def test_extrusion_accumulates(self, plugin):
        plugin.on_gcode_sent(None, "sending", "M83", None, "M83")
        plugin.on_gcode_sent(None, "sending", "G1 E4", None, "G1")
        assert plugin.build_snapshot()["extrusion_total_mm"] == 4.0

    def test_fan_speed_tracked(self, plugin):
        plugin.on_gcode_sent(None, "sending", "M106 S200", None, "M106")
        assert plugin.build_snapshot()["fan_speed"] == 200.0

    def test_empty_command_is_ignored(self, plugin):
        plugin.on_gcode_sent(None, "sending", None, None, None)
        assert plugin.build_snapshot()["extrusion_total_mm"] == 0.0

    def test_lines_sent_counts_every_command(self, plugin):
        plugin.on_gcode_sent(None, "sending", "M83", None, "M83")
        plugin.on_gcode_sent(None, "sending", "G1 E4", None, "G1")
        assert plugin.build_snapshot()["lines_sent"] == 2

    def test_lines_sent_ignores_empty_command(self, plugin):
        plugin.on_gcode_sent(None, "sending", None, None, None)
        assert plugin.build_snapshot()["lines_sent"] == 0


class TestResendTracking:
    def test_resend_request_is_counted(self, plugin):
        # Verbatim from a real MK3S+ connect handshake.
        plugin.on_gcode_received(None, "Error:Line Number is not Last Line Number+1, Last Line: 0")
        plugin.on_gcode_received(None, "Resend: 1")
        assert plugin.build_snapshot()["resend_requests"] == 1

    def test_multiple_resends_accumulate(self, plugin):
        plugin.on_gcode_received(None, "Resend: 1")
        plugin.on_gcode_received(None, "Resend: 2")
        assert plugin.build_snapshot()["resend_requests"] == 2

    def test_unrelated_lines_do_not_count(self, plugin):
        plugin.on_gcode_received(None, "ok")
        assert plugin.build_snapshot()["resend_requests"] == 0

    def test_fan_errors_start_at_zero_and_count_by_fan(self, plugin):
        assert plugin.build_snapshot()["fan_errors"] == {"hotend": 0, "print": 0}
        line = "Print fan speed is lower than expected"
        assert plugin.on_gcode_received(None, line) == line
        plugin.on_gcode_received(None, line)
        assert plugin.build_snapshot()["fan_errors"] == {"hotend": 0, "print": 2}

    def test_hook_returns_line_unmodified(self, plugin):
        # Read-only: observing a resend must never alter what OctoPrint sees.
        assert plugin.on_gcode_received(None, "Resend: 1") == "Resend: 1"


class TestEvents:
    def test_client_count_tracks_open_and_close(self, plugin):
        plugin.on_event(Events.CLIENT_OPENED, {})
        plugin.on_event(Events.CLIENT_OPENED, {})
        plugin.on_event(Events.CLIENT_CLOSED, {})
        assert plugin.build_snapshot()["clients"] == 1

    def test_client_count_never_goes_negative(self, plugin):
        plugin.on_event(Events.CLIENT_CLOSED, {})
        assert plugin.build_snapshot()["clients"] == 0

    def test_print_outcomes_counted(self, plugin):
        plugin.on_event(Events.PRINT_STARTED, {})
        plugin.on_event(Events.PRINT_DONE, {"time": 120})
        plugin.on_event(Events.PRINT_FAILED, {"time": 30})
        plugin.on_event(Events.PRINT_CANCELLED, {"time": 10})
        snapshot = plugin.build_snapshot()
        assert snapshot["prints"] == {
            "started": 1,
            "done": 1,
            "failed": 1,
            "cancelled": 1,
        }
        assert snapshot["print_time_total"] == 160
        assert snapshot["last_print_time"] == 10

    def test_a_cancelled_print_is_one_outcome_not_two(self, plugin):
        # OctoPrint's on_comm_print_job_cancelled fires PRINT_CANCELLED and
        # then PRINT_FAILED from the same handler, with one shared payload.
        payload = {"time": 23.4, "reason": "cancelled"}
        plugin.on_event(Events.PRINT_STARTED, {})
        plugin.on_event(Events.PRINT_CANCELLED, payload)
        plugin.on_event(Events.PRINT_FAILED, payload)
        snapshot = plugin.build_snapshot()
        assert snapshot["prints"] == {
            "started": 1,
            "done": 0,
            "failed": 0,
            "cancelled": 1,
        }
        assert snapshot["print_time_total"] == 23.4

    def test_a_genuine_failure_is_still_counted(self, plugin):
        plugin.on_event(Events.PRINT_STARTED, {})
        plugin.on_event(Events.PRINT_FAILED, {"time": 30, "reason": "error"})
        snapshot = plugin.build_snapshot()
        assert snapshot["prints"]["failed"] == 1
        assert snapshot["prints"]["cancelled"] == 0
        assert snapshot["print_time_total"] == 30

    def test_per_print_extrusion_is_scoped_to_the_print(self, plugin):
        plugin.on_gcode_sent(None, "sending", "M83", None, "M83")
        plugin.on_gcode_sent(None, "sending", "G1 E10", None, "G1")
        plugin.on_event(Events.PRINT_STARTED, {})
        plugin.on_gcode_sent(None, "sending", "G1 E7", None, "G1")
        plugin.on_event(Events.PRINT_DONE, {"time": 60})
        snapshot = plugin.build_snapshot()
        assert snapshot["extrusion_total_mm"] == 17.0
        assert snapshot["last_print"]["extrusion"] == 7.0
        # No longer printing, so the live set is withdrawn.
        assert snapshot["current_print"] is None

    def test_live_per_print_figures_while_printing(self, plugin):
        plugin.on_gcode_sent(None, "sending", "M83", None, "M83")
        plugin.on_gcode_sent(None, "sending", "G90", None, "G90")
        plugin.on_gcode_sent(None, "sending", "G1 X5 E2", None, "G1")
        plugin.on_event(Events.PRINT_STARTED, {})
        plugin.on_gcode_sent(None, "sending", "G1 X15 E3", None, "G1")
        snapshot = plugin.build_snapshot()
        assert snapshot["current_print"]["extrusion"] == 3.0
        assert snapshot["current_print"]["X"] == 10.0
        # Lifetime totals still include the pre-print movement.
        assert snapshot["extrusion_total_mm"] == 5.0
        assert snapshot["travel_total_mm"]["X"] == 15.0

    def test_timelapse_counters(self, plugin):
        plugin.on_event(Events.CAPTURE_DONE, {})
        plugin.on_event(Events.CAPTURE_DONE, {})
        plugin.on_event(Events.MOVIE_DONE, {})
        snapshot = plugin.build_snapshot()
        assert snapshot["timelapse_captures"] == 2
        assert snapshot["timelapse_renders"] == 1

    def test_slicing_progress_recorded(self, plugin):
        plugin.on_slicing_progress("cura", "local", "in.stl", "local", "out.gcode", 42)
        assert plugin.build_snapshot()["slice_progress"] == 42

    def test_print_done_without_time_payload(self, plugin):
        plugin.on_event(Events.PRINT_DONE, {})
        assert plugin.build_snapshot()["last_print_time"] is None


class TestSnapshot:
    def test_reads_printer_state(self, plugin):
        snapshot = plugin.build_snapshot()
        assert snapshot["state_text"] == "Printing"
        assert snapshot["flags"]["printing"] is True
        assert snapshot["job"]["completion"] == 50.0
        assert snapshot["temperatures"]["tool0"]["actual"] == 215.0

    def test_marlin_heatup_fields_are_not_reported_as_temperatures(self, plugin):
        # "T:210.0 E:0 W:4" from M109: E is the active extruder index and W the
        # residency countdown, both matched by OctoPrint's temperature regex.
        plugin._printer = FakePrinter(
            temperatures={
                "tool0": {"actual": 210.0, "target": 215.0},
                "A": {"actual": 38.7, "target": None},
                "E": {"actual": 0.0, "target": None},
                "W": {"actual": 4.0, "target": None},
            },
        )
        temperatures = plugin.build_snapshot()["temperatures"]
        assert set(temperatures) == {"tool0", "A"}

    def test_survives_printer_errors(self, plugin):
        plugin._printer = FakePrinter(raises=True)
        snapshot = plugin.build_snapshot()
        # Degrades to empty printer state rather than failing the scrape.
        assert snapshot["state_text"] is None
        assert snapshot["info"]["octoprint_version"] != ""

    def test_paused_for_user_keepalive_is_exported(self, plugin):
        plugin.on_gcode_received(None, "echo:busy: paused for user")
        snapshot = plugin.build_snapshot()
        assert snapshot["busy_state"] == "paused_for_user"
        assert 'octoprint_printer_busy{state="paused_for_user"} 1.0' in render_snapshot(snapshot)

    def test_not_busy_without_a_keepalive(self, plugin):
        plugin.on_gcode_received(None, "ok")
        assert plugin.build_snapshot()["busy_state"] is None

    def test_busy_hook_returns_line_unmodified(self, plugin):
        line = "echo:busy: paused for user"
        assert plugin.on_gcode_received(None, line) == line

    def test_reports_octoprint_version(self, plugin):
        assert plugin.build_snapshot()["info"]["octoprint_version"] == "1.11.8"


class FakeFileManager:
    def __init__(self, disk_path):
        self.disk_path = disk_path
        self.calls = []

    def path_on_disk(self, origin, path):
        self.calls.append((origin, path))
        return self.disk_path


LAYERED_GCODE = """M83
G28 W
G1 Z.2 F720
G1 X10 Y10 E1
G1 E-.8
G1 Z.55
G1 X50 Y50
G1 Z.35
G1 E.8
G1 X60 Y50 E1
G1 E-.8
G1 Z.7
G1 X50 Y50
G1 Z.5
G1 E.8
G1 X60 Y50 E1
G1 Z10
"""


def _printing_plugin(tmp_path, completion, flags=None, origin="local", **settings):
    gcode = tmp_path / "layers.gcode"
    gcode.write_text(LAYERED_GCODE)
    instance = PrusaMetricsPlugin()
    instance._logger = logging.getLogger("test")
    instance._settings = FakeSettings(**settings)
    instance._file_manager = FakeFileManager(str(gcode))
    instance._printer = FakePrinter(
        data={
            "state": {"flags": flags or {"operational": True, "printing": True}},
            # filepos/size gives the same percentage 2.x's viewer uses.
            "progress": {"completion": completion, "filepos": completion * 10},
            "job": {"file": {"origin": origin, "path": "layers.gcode", "date": 1, "size": 1000}},
        }
    )
    return instance


def _wait_for_layers(instance, timeout=30):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        layers = instance.build_snapshot()["layers"]
        if layers:
            return layers
        time.sleep(0.05)
    raise AssertionError("layer analysis never finished")


class TestLayers:
    def test_current_and_total_layer_after_analysis(self, tmp_path):
        instance = _printing_plugin(tmp_path, completion=99.0)
        assert _wait_for_layers(instance) == {"current": 3, "total": 3}
        output = render_snapshot(instance.build_snapshot())
        assert "octoprint_job_layer_current 3.0" in output
        assert "octoprint_job_layer_total 3.0" in output

    def test_early_completion_is_layer_one(self, tmp_path):
        instance = _printing_plugin(tmp_path, completion=1.0)
        assert _wait_for_layers(instance)["current"] == 1

    def test_file_is_analyzed_once_per_print(self, tmp_path):
        instance = _printing_plugin(tmp_path, completion=50.0)
        _wait_for_layers(instance)
        instance.build_snapshot()
        assert instance._file_manager.calls == [("local", "layers.gcode")]

    def test_octoprint_2_looks_up_by_file_position(self, tmp_path, monkeypatch):
        # 2.x's viewer ignores completion: filepos 990 of 1000 is the last layer
        # even though completion says otherwise.
        monkeypatch.setattr(plugin_module, "_octoprint_version", lambda: "2.0.2")
        instance = _printing_plugin(tmp_path, completion=1.0)
        instance._printer._data["progress"]["filepos"] = 990
        assert _wait_for_layers(instance)["current"] == 3

    def test_octoprint_1_looks_up_by_completion(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plugin_module, "_octoprint_version", lambda: "1.11.8")
        instance = _printing_plugin(tmp_path, completion=1.0)
        instance._printer._data["progress"]["filepos"] = 990
        assert _wait_for_layers(instance)["current"] == 1

    def test_setting_turns_layer_metrics_off(self, tmp_path):
        instance = _printing_plugin(tmp_path, 50.0, layer_metrics=False)
        assert instance.build_snapshot()["layers"] is None
        # Off means the file is never read, not just that the result is hidden.
        assert instance._file_manager.calls == []

    def test_layer_metrics_are_on_by_default(self):
        assert PrusaMetricsPlugin().get_settings_defaults()["layer_metrics"] is True

    def test_settings_page_is_bound_to_the_settings_view_model(self, plugin):
        import os

        assert plugin.get_template_configs() == [
            {"type": "settings", "name": "Prusa Metrics", "custom_bindings": False}
        ]
        template = os.path.join(plugin.get_template_folder(), "prusa_metrics_settings.jinja2")
        with open(template) as handle:
            assert "settings.plugins.prusa_metrics.layer_metrics" in handle.read()

    def test_absent_when_not_printing(self, tmp_path):
        instance = _printing_plugin(tmp_path, 50.0, flags={"operational": True})
        assert instance.build_snapshot()["layers"] is None
        assert instance._file_manager.calls == []

    def test_absent_for_sd_card_prints(self, tmp_path):
        instance = _printing_plugin(tmp_path, 50.0, origin="sdcard")
        assert instance.build_snapshot()["layers"] is None
        assert "job_layer" not in render_snapshot(instance.build_snapshot())

    def test_analysis_failure_leaves_metrics_out(self, tmp_path):
        instance = _printing_plugin(tmp_path, 50.0)
        instance._file_manager = FakeFileManager(str(tmp_path / "missing.gcode"))
        instance.build_snapshot()
        import time

        time.sleep(2)
        assert instance.build_snapshot()["layers"] is None
