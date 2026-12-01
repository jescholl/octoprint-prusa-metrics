"""Current layer and layer count, computed the way OctoPrint's GCode Viewer does.

The viewer (OctoPrint 1.11.8 and 2.0.2, ``plugins/gcodeviewer/static/js/viewer/``;
the parts ported here are the same in both) works
these out in the browser, so OctoPrint's server has no API for them. This module is
a line-for-line port of the parts that decide layers:

* ``worker.js`` ``doParse``: splits the file into layers. Every Z change starts a
  new layer, except that travel moves made with the nozzle lifted (a Z-hop) are
  moved back into the layer they were lifted from once the nozzle comes back down.
  Each command remembers how far through the file it is, as a percentage.
* ``worker.js`` ``analyzeModel``: a layer is empty unless one of its commands
  extrudes (and isn't an unretract).
* ``reader.js`` ``cleanModel`` / ``rebuildLayerPercentageLookup``: with "Hide empty
  layers" on (the default), empty layers are dropped; each remaining layer spans
  from its first command's percentage to the next layer's.
* ``reader.js`` ``searchInLayers``: during a print the viewer looks up how far
  through the file the print is (2.x: ``filepos * 100 / size``; 1.x:
  ``progress.completion``) in those spans, with its own binary search, ported
  here as is so the result matches what the viewer shows.

The viewer's "Layer #N" is that index + 1, out of the number of non-empty layers.

Parsing a large file takes a while in Python, and OctoPrint drives the printer
from Python threads, so the plugin runs this module in a separate process
(``python -m octoprint_prusa_metrics.layers <file>``) rather than in a thread that
would compete with serial communication for the GIL.
"""

import json
import math
import os
import re
import sys

_MOVE = re.compile(r"^(?:G0|G1|G2|G3|G00|G01|G02|G03)(\.\d+)?\s", re.IGNORECASE)
_M82 = re.compile(r"^(?:M82)(\.\d+)?", re.IGNORECASE)
_G91 = re.compile(r"^(?:G91)(\.\d+)?", re.IGNORECASE)
_G90 = re.compile(r"^(?:G90)(\.\d+)?", re.IGNORECASE)
_M83 = re.compile(r"^(?:M83)(\.\d+)?", re.IGNORECASE)
_M101 = re.compile(r"^(?:M101)(\.\d+)?", re.IGNORECASE)
_M103 = re.compile(r"^(?:M103)(\.\d+)?", re.IGNORECASE)
_G92 = re.compile(r"^(?:G92)(\.\d+)?", re.IGNORECASE)
_G28 = re.compile(r"^(?:G28)(\.\d+)?", re.IGNORECASE)
_TOOL = re.compile(r"^(?:T\d+)", re.IGNORECASE)
_COMMENT = re.compile(r"[\(;]")
_WHITESPACE = re.compile(r"\s")
_JS_NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


def _number(text):
    """JavaScript's Number() for the strings G-code arguments contain."""
    text = text.strip()
    if text == "":
        return 0.0
    if _JS_NUMBER.match(text):
        return float(text)
    return math.nan


def _key(tool):
    # JS indexes prev_extrude by String(tool); NaN can't be a Python dict key.
    return "NaN" if isinstance(tool, float) and math.isnan(tool) else tool


def _utf16_len(text):
    # The viewer counts JavaScript string length (UTF-16 code units).
    if text.isascii():
        return len(text)
    return len(text.encode("utf-16-le")) // 2


def _lines(path, total_size):
    """Yield (line, percentage) like worker.js gCodeLineGenerator.

    Each "\\r" or "\\n" ends a line on its own (so "\\r\\n" also yields an empty
    line, which the parser skips). A line's percentage is how far through the
    file its end, including that one terminator, is.
    """
    consumed = 0
    with open(path, encoding="utf-8", errors="replace", newline="") as handle:
        for raw in handle:
            content = raw.rstrip("\r\n")
            terminators = len(raw) - len(content)
            if terminators == 0:
                # Last line, no newline: counted without a terminator.
                if content:
                    consumed += _utf16_len(content)
                    yield content, 100 * consumed / total_size
                break
            consumed += _utf16_len(content) + 1
            yield content, 100 * consumed / total_size
            # "\r\n": the "\n" is an empty line of its own in the viewer.
            for _ in range(terminators - 1):
                consumed += 1


def parse_layers(lines):
    """Port of worker.js doParse, keeping only what decides layers.

    Returns the model in the viewer's index order. Each layer is a list of
    (extrude, retract, percentage) commands, or a _Summary once finished.
    """
    model = []
    layer = 0
    prev_z = 0.0
    relative_e = False
    relative_mode = False
    z_lift = False
    z_lift_z = None
    max_lift_z = None
    z_lift_layer = None
    z_lift_moves = []
    dc_extrude = False
    assume_non_dc = False
    tool = 0
    prev_extrude = {0: {"a": 0.0, "b": 0.0, "c": 0.0, "e": 0.0, "abs": 0.0}}
    prev_retract = {0: 0}
    g90_influences_extruder = False
    compacted = 0
    pending_min = None

    def ensure_tool(t):
        k = _key(t)
        if k not in prev_extrude:
            prev_extrude[k] = {"a": 0.0, "b": 0.0, "c": 0.0, "e": 0.0, "abs": 0.0}
        if not prev_retract.get(k):
            prev_retract[k] = 0
        return k

    for line, percentage in lines:
        z = None
        retract = 0
        extrude = False
        line = _COMMENT.split(line, 1)[0]
        if not line or line.strip() == "":
            continue

        add_to_model = False
        x_or_y = False
        tk = _key(tool)

        if _MOVE.match(line):
            args = _WHITESPACE.split(line)
            for arg in args:
                ch = arg[:1].lower()
                if ch in ("x", "y"):
                    x_or_y = True
                elif ch == "z":
                    value = _number(arg[1:])
                    z = prev_z + value if relative_mode else value
                elif ch in ("e", "a", "b", "c"):
                    assume_non_dc = True
                    value = _number(arg[1:])
                    pe = prev_extrude[tk]
                    if relative_mode or relative_e:
                        pe["abs"] = value
                        pe[ch] += value
                    else:
                        pe["abs"] = value - pe[ch]
                        pe[ch] = value
                    extrude = pe["abs"] > 0
                    if pe["abs"] < 0:
                        prev_retract[tk] = -1
                        retract = -1
                    elif pe["abs"] == 0:
                        retract = 0
                    elif pe["abs"] > 0 and prev_retract[tk] < 0:
                        prev_retract[tk] = 0
                        retract = 1
                    else:
                        retract = 0
            if dc_extrude and not assume_non_dc:
                extrude = True
            if x_or_y or z is not None or retract != 0:
                add_to_model = True
        elif _M82.match(line):
            relative_e = False
        elif _G91.match(line):
            relative_mode = True
            if g90_influences_extruder:
                relative_e = True
        elif _G90.match(line):
            relative_mode = False
            if g90_influences_extruder:
                relative_e = False
        elif _M83.match(line):
            relative_e = True
        elif _M101.match(line):
            dc_extrude = True
        elif _M103.match(line):
            dc_extrude = False
        elif _G92.match(line):
            args = _WHITESPACE.split(line)
            for arg in args:
                if not arg:
                    continue
                if len(args) == 1:
                    # Bare G92: every axis back to 0. Note z, not prevZ, so the
                    # viewer treats it as a Z change.
                    x_or_y = True
                    z = 0.0
                    for axis in ("e", "a", "b", "c"):
                        prev_extrude[tk][axis] = 0.0
                else:
                    ch = arg[:1].lower()
                    if ch in ("x", "y"):
                        x_or_y = True
                    elif ch == "z":
                        z = _number(arg[1:])
                        prev_z = z
                    elif ch in ("e", "a", "b", "c"):
                        value = _number(arg[1:])
                        prev_extrude[tk][ch] = value if (relative_mode or relative_e) else 0.0
            if x_or_y or z is not None:
                add_to_model = True
        elif _G28.match(line):
            args = _WHITESPACE.split(line)
            if len(args) == 1:
                x_or_y = True
                z = 0.0
            else:
                for arg in args:
                    ch = arg[:1].lower()
                    if ch in ("x", "y"):
                        x_or_y = True
                    elif ch == "z":
                        z = 0.0
            if layer == 0 and z is None:
                z = 0.0
            if x_or_y or z is not None or retract != 0:
                add_to_model = True
        elif _TOOL.match(line):
            tool = _number(_WHITESPACE.split(line)[0][1:])
            if not math.isnan(tool) and tool == int(tool):
                tool = int(tool)
            ensure_tool(tool)

        # `z !== prevZ`: NaN compares unequal to everything, as in JS.
        if z is not None and (z != prev_z or math.isnan(z)):
            if not extrude and not z_lift:
                # possible z-lift
                z_lift = True
                z_lift_z = max_lift_z = prev_z
                z_lift_layer = layer
            if z_lift and z > max_lift_z:
                max_lift_z = z
            layer = len(model)
            prev_z = z

        if extrude:
            # extrude = z-lift over
            z_lift = False

        if add_to_model:
            if layer >= len(model):
                model.extend([None] * (layer + 1 - len(model)))
            if model[layer] is None:
                model[layer] = []

            # (extrude, retract, percentage). A tuple per command, compared by
            # identity below like the JS objects are.
            command = (extrude, retract, percentage)

            if z_lift:
                z_lift_moves.append((command, layer))
                if pending_min is None or layer < pending_min:
                    pending_min = layer
            elif z_lift_moves:
                if prev_z < max_lift_z:
                    current = model[layer]
                    for lift_command, lift_layer in z_lift_moves:
                        # As in worker.js: the index is looked up in the *current*
                        # layer but spliced out of the lift move's own layer, and
                        # JS splice(-1, 1) removes the last element.
                        _js_splice_one(model[lift_layer], _index_of(current, lift_command))
                        if model[z_lift_layer] is None:
                            model[z_lift_layer] = []
                        model[z_lift_layer].append(lift_command)

                    # clean up empty layers at the end of the model
                    splice_from = None
                    for idx in range(len(model) - 1, 0, -1):
                        if model[idx]:
                            break
                        splice_from = idx
                    if splice_from is not None:
                        del model[splice_from:]

                    if prev_z == z_lift_z:
                        layer = z_lift_layer
                    else:
                        model.append([])
                        layer = len(model) - 1

                z_lift_moves = []
                pending_min = None
                z_lift_z = None
                max_lift_z = None
                z_lift_layer = None

            model[layer].append(command)

            # Layers below the current layer, any open Z-lift and every pending
            # lift move (a new lift can start before older moves are resolved)
            # are never touched again, so shrink each to what layer_lookup
            # needs. Keeps a 50 MB file's model from holding every command.
            floor = layer
            if z_lift_layer is not None:
                floor = min(floor, z_lift_layer)
            if pending_min is not None:
                floor = min(floor, pending_min)
            compacted = min(compacted, len(model))
            while compacted < floor:
                model[compacted] = _summarize(model[compacted])
                compacted += 1

    return model


class _Summary(tuple):
    """A finished layer: (first command's percentage, has extrusion)."""

    __slots__ = ()


def _summarize(cmds):
    if not cmds:
        # Keep an empty layer falsy, as the end-of-model cleanup relies on that.
        return cmds
    has_extrusion = any(e and not r > 0 for e, r, _ in cmds)
    return _Summary((cmds[0][2], has_extrusion))


def _js_splice_one(items, start):
    """JS ``items.splice(start, 1)``: a negative start counts from the end."""
    if not items:
        return
    if start < 0:
        start = max(len(items) + start, 0)
    if start < len(items):
        del items[start]


def _index_of(items, item):
    for i, candidate in enumerate(items):
        if candidate is item:
            return i
    return -1


def layer_lookup(model):
    """Per-layer [start, end] percentages after hiding empty layers.

    Port of analyzeModel's emptyLayers/percentageByLayer, reader.js cleanModel
    (purgeEmptyLayers on) and rebuildLayerPercentageLookup.
    """
    starts = []
    for cmds in model:
        if not cmds:
            # JS: holes are skipped, and an [] layer has no extruding command
            # so it is empty and purged too.
            continue
        if not isinstance(cmds, _Summary):
            cmds = _summarize(cmds)
        first_percentage, has_extrusion = cmds
        if has_extrusion:
            starts.append(first_percentage)
    lookup = []
    for i in range(len(starts) - 1):
        lookup.append([starts[i], starts[i + 1]])
    if starts:
        lookup.append([starts[-1], 100])
    return lookup


def current_layer(lookup, completion):
    """0-based layer the viewer shows for a completion percentage.

    Port of reader.js searchInLayers, including returning ``lower`` when the
    search runs out rather than checking that it contains the key.
    """
    if not lookup or completion is None:
        return None
    lower, upper = 0, len(lookup) - 1
    while lower < upper:
        middle = (lower + upper) // 2
        if lookup[middle][0] <= completion < lookup[middle][1]:
            return middle
        if lookup[middle][0] > completion:
            upper = middle - 1
        else:
            lower = middle + 1
    return lower


def analyze_file(path, size=None):
    """Layer lookup for a file on disk, as the viewer would build it."""
    if size is None:
        size = os.path.getsize(path)
    if not size:
        return []
    return layer_lookup(parse_layers(_lines(path, size)))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] == "--nice":
        # Run behind OctoPrint for CPU, which is driving a printer.
        argv.pop(0)
        try:
            os.nice(19)
        except (AttributeError, OSError):
            pass
    lookup = analyze_file(argv[0])
    json.dump(lookup, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
