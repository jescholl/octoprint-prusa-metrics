# octoprint-prusa-metrics

Prometheus metrics and printer firmware-version reporting for OctoPrint.

Read-only towards the printer by design: the plugin observes the gcode stream and
the public `PrinterInterface`. It never sends a command to the printer and adds no
print or control surface. Two things reach OctoPrint itself: a heartbeat event every
30 s to measure event delivery, and an opt-in restart of OctoPrint when that delivery
has stalled (see *Event delivery*).

## Endpoint

```
GET /plugin/prusa_metrics/metrics
```

Unauthenticated, so that a Prometheus scraper with no way to present an
OctoPrint API key can reach it. Keep it on a trusted network; do not expose it
publicly.

```
GET /plugin/prusa_metrics/gcode_scripts
```

OctoPrint's G-code scripts (what it sends on pause, resume, cancel and so on) as
`{"scripts": {name: source}}`. OctoPrint 2.x's own settings API shows them only
to accounts that can also change every setting. Needs an API key or login with the
*View G-code scripts* permission, which the *Read-only Access* group gets by default.

## Metrics

| Metric | Type | Notes |
| --- | --- | --- |
| `octoprint_info` | gauge | OctoPrint/plugin/Python versions, hostname, OS |
| `octoprint_printer_firmware_info` | gauge | Firmware name/version, machine type, extruder count |
| `octoprint_heater_pwm{heater}` | gauge | Heater duty cycle, `tool`/`bed` |
| `octoprint_position_mm{axis}` | gauge | Current commanded position |
| `octoprint_job_filament_estimate_mm` | gauge | Slicer's filament estimate for the job |
| `octoprint_printer_flag{flag}` | gauge | `operational`, `printing`, `paused`, `error`, … |
| `octoprint_printer_state{state}` | gauge | Current state as a label |
| `octoprint_printer_busy{state}` | gauge | Firmware busy state from its host keepalive, 1 for the current one: `paused_for_user` (waiting for someone at the printer: an error screen, a filament change, a prompt), `paused_for_input`, `processing` (a command running long); all 0 when not busy |
| `octoprint_temperature_actual_celsius{sensor}` | gauge | Per tool and bed |
| `octoprint_temperature_target_celsius{sensor}` | gauge | Per tool and bed |
| `octoprint_job_completion_percent` | gauge | Omitted when idle |
| `octoprint_job_layer_current`, `octoprint_job_layer_total` | gauge | Layer being printed (from 1) and layers in the file, computed exactly as OctoPrint's GCode Viewer does (empty layers hidden). Local prints only; appear once the plugin has read the file, in a background low-priority process ([`layers.py`](octoprint_prusa_metrics/layers.py)). Turn off under *Settings → Prusa Metrics* (`layer_metrics`) to skip that work on a slow host |
| `octoprint_job_print_time_seconds` | gauge | Elapsed, current job |
| `octoprint_job_print_time_left_seconds` | gauge | Estimated remaining |
| `octoprint_job_estimated_print_time_seconds` | gauge | Sliced estimate |
| `octoprint_connected_clients` | gauge | Connected UI clients |
| `octoprint_fan_speed` | gauge | Last commanded part-cooling fan speed, 0-255 |
| `octoprint_slice_progress_percent` | gauge | Only while slicing |
| `octoprint_prints_total{result}` | counter | `started`/`done`/`failed`/`cancelled` |
| `octoprint_print_time_seconds_total` | counter | Cumulative print time |
| `octoprint_extrusion_mm_total` | counter | Cumulative extruded filament |
| `octoprint_travel_mm_total{axis}` | counter | Cumulative axis travel, `x`/`y`/`z` |
| `octoprint_timelapse_captures_total` | counter | Frames captured |
| `octoprint_timelapse_renders_total` | counter | Movies rendered |
| `octoprint_lines_sent_total` | counter | Gcode lines sent to the printer |
| `octoprint_resend_requests_total` | counter | Resend requests from the printer's line-numbering protocol; pair with `lines_sent` for a live resend ratio |
| `octoprint_fan_errors_total{fan}` | counter | Fan errors the printer reported, `hotend`/`print`: the fan turned too slowly or not at all. Prusa firmware only (always 0 elsewhere); it also asks OctoPrint to pause a running print, without giving the reason |
| `octoprint_print_extrusion_mm` | gauge | Filament used **this** print; only while printing |
| `octoprint_print_travel_mm{axis}` | gauge | Axis travel **this** print; only while printing |
| `octoprint_last_print_time_seconds` | gauge | Duration of last finished print |
| `octoprint_last_print_extrusion_mm` | gauge | Filament used by last finished print |
| `octoprint_last_print_travel_mm{axis}` | gauge | Axis travel of last finished print |
| `octoprint_event_delivery_lag_seconds` | gauge | How long the plugin's heartbeat event has waited to be delivered; 0 while OctoPrint's event delivery keeps up (see *Event delivery*) |
| `octoprint_event_heartbeat_last_delivered_timestamp_seconds` | gauge | Unix time the last heartbeat was delivered |

### MMU metrics (Prusa MMU only)

Every metric below is **absent entirely** on printers without an MMU, and on an
MMU that is powered off or unreachable. Nothing here is required for the rest of
the exposition to render.

| Metric | Type | Notes |
| --- | --- | --- |
| `octoprint_mmu_info` | gauge | MMU firmware version and build |
| `octoprint_mmu_finda` | gauge | FINDA filament sensor in the selector, 0/1 |
| `octoprint_mmu_selector_slot` | gauge | Slot the selector is on (`5` = parked) |
| `octoprint_mmu_idler_slot` | gauge | Slot the idler is engaged with (`5` = disengaged, which is its state for all of a normal print) |
| `octoprint_mmu_pulley_position` | gauge | Filament driven through the pulley, mm, signed and cumulative since the MMU powered on |
| `octoprint_mmu_drive_errors_total` | counter | MMU drive errors (motor power rail voltage loss); filament faults are not counted here |
| `octoprint_mmu_error{code,lcd_code,url,title,action}` | gauge | Current error. `title` names it ("FINDA: filament stuck") and `action` says what to do, in plain words; `url` links to Prusa's page for the code |
| `octoprint_mmu_progress{code,name}` | gauge | What the MMU is doing, e.g. `FeedingToFinda` |

All of this is read passively from the request/response chatter the printer
already exchanges with the MMU about once a second — the plugin never sends a
command to obtain it.

The **extruder** filament sensor (`FS` on the printer's LCD) is deliberately
**not** collected: the printer does not report it continuously, and reading MMU
register `0x09` would mean sending commands. FINDA and the extruder sensor
bracket the filament path, so having only FINDA means you can detect filament in
the selector but not localise a blockage between the two.

Counters reset when OctoPrint restarts; use `rate()`/`increase()`.

Cumulative axis travel is a useful wear proxy for belts, bearings, and
lubrication intervals.

Job file names are deliberately **not** exposed as labels: a per-file label
would create a new timeseries for every model ever printed, and leak model
names into metrics.

### Caveats

- **Firmware info appears only after the next printer connect.** OctoPrint
  issues `M115` as part of its own connection handshake and the plugin parses
  the reply as it streams past. It does not send `M115` itself, since that
  would break the read-only posture.
- **MMU firmware version appears only after an MMU initialisation** observed
  while OctoPrint is connected. It does not come from `M115` — the printer
  reads it from the MMU as four separate protocol queries (`S0`-`S3` for
  major/minor/revision/build) during MMU startup, and the plugin reassembles
  them from the responses. The build number is transmitted in hex, so
  `<S3 A380` is build 896. Verified against a real MK3S+/MMU3.
- **Not collected:** Raspberry Pi core temperature. That is a host metric, not
  an OctoPrint one — use node_exporter, which also works when OctoPrint runs
  somewhere other than a Pi.
- **Arc moves (`G2`/`G3`) are not counted** toward axis travel; PrusaSlicer
  emits linear moves. Homing resets the origin without being attributed any
  travel, since the distance covered is indeterminate.
- **One resend is normal on almost every connect.** OctoPrint's `M110` line-
  reset handshake commonly triggers exactly one `Resend:` from the firmware
  before streaming settles down. Watch the *rate* of
  `octoprint_resend_requests_total`, not a bare nonzero count.
- **`octoprint_printer_busy` comes from the firmware's host keepalive**
  (`echo:busy: ...`, every 2 s by default; on in Prusa firmware). OctoPrint
  keeps reporting *printing* while the printer sits on an error screen or a
  prompt, so this is the signal that it is waiting for someone. A state ends
  10 s after its last keepalive, so an interval set longer than that with
  `M113` makes it flicker. Firmware without the keepalive reports all 0.

## Event delivery

OctoPrint hands every event (print started, print done, file uploaded, ...) to every
plugin one at a time, on a single thread. A plugin whose event handler blocks stops
delivery to **every** plugin, with nothing logged: notifications stop, and plugins
that react to events (starting a print after an upload, tracking a print for
power-loss recovery) silently stop working. The plugin fires its own
`plugin_prusa_metrics_heartbeat` event every 30 s, at most one outstanding, and
`octoprint_event_delivery_lag_seconds` reports how long it has waited. A healthy
OctoPrint delivers it within a fraction of a second; a stalled one shows a steadily
climbing value. Alert on it, e.g. `octoprint_event_delivery_lag_seconds > 300`.

**Optional restart** (`plugins.prusa_metrics` in `config.yaml`; off by default):

| Setting | Default | |
|---|---|---|
| `event_stall_restart` | `false` | Restart OctoPrint when event delivery has stalled this long |
| `event_stall_restart_minutes` | `15` | |

It runs OctoPrint's own configured server restart command (*Settings → Server →
Commands*, the one *Restart OctoPrint* uses); with none configured it only logs an
error. It never restarts while a print is printing, paused, pausing or cancelling,
or while any plugin's `print_recovery_pending` helper reports an interrupted print
that may still be resumed (octoprint-power-panic offers one): every reconnect after a
restart resets the printer. It waits for those to clear, then restarts at most once
per OctoPrint run.

## Portability

The core metrics are firmware-agnostic and work on any Marlin-derived printer:
temperatures, heater PWM, state, busy state, job progress, print counters, travel,
extrusion, fan speed, position, and `M115` firmware info.

Printer-specific signals are strictly additive:

- **MMU metrics** appear only when MMU protocol traffic is observed.
- **Temperature sensors are enumerated, not hardcoded**, so a Prusa's ambient
  (`A`) and PINDA (`P`) sensors and all five MMU tool slots are picked up
  automatically, while a single-extruder printer simply reports fewer series.
  The two fields Marlin emits on its `M109`/`M190` heat-up line that are
  numbers but not temperatures -- `E`, the active extruder index, and `W`, the
  residency countdown -- are dropped.

## Install

Install from a pinned tag archive:

```
pip install https://github.com/jescholl/octoprint-prusa-metrics/archive/refs/tags/v0.4.0.zip
```

Inside the official `octoprint/octoprint` image, `PIP_USER=true` and
`PYTHONUSERBASE=/octoprint/plugins` mean this lands on the persistent volume.

## Development

```
python -m venv .venv
.venv/bin/pip install -e ".[dev]" "octoprint==1.11.8"
.venv/bin/pytest
```

OctoPrint is a test-only dependency: `tests/test_plugin.py` runs against the
real plugin API so mixin/hook/event drift is caught, while `parsing.py`,
`collector.py` and `heartbeat.py` import without it.
`tests/test_event_stall_integration.py` starts a real OctoPrint server with the virtual
printer and `tests/support/stall_events.py`, which blocks its event thread on demand.

Releases are tagged from the `version` in `pyproject.toml`, so bump it in the
same commit as the change being released.
