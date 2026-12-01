"""Layer counting, checked against what OctoPrint 1.11.8's GCode Viewer shows.

The expected values come from running the viewer's own worker.js/reader.js on the
same G-code (Node harness, 2026-12-01: 1,340 generated files, no mismatches). These
cases pin the behaviours that matter for a Prusa MMU print.
"""

import pytest

from octoprint_prusa_metrics.layers import (
    analyze_file,
    current_layer,
    layer_lookup,
    main,
    parse_layers,
)


def lookup_for(text, tmp_path, newline="\n"):
    path = tmp_path / "print.gcode"
    path.write_text(newline.join(text.strip().splitlines()) + newline, encoding="utf-8", newline="")
    return analyze_file(str(path))


PRUSA_LAYER_CHANGES = """
M83
G28 W
G1 Z.2 F720
G1 X10 Y10 E1
G1 X20 Y10 E1
;LAYER_CHANGE
;Z:0.35
G1 E-.8 F2100
G1 Z.55 F720
G1 X50 Y50 F10800
G1 Z.35
G1 E.8
G1 X60 Y50 E1
;LAYER_CHANGE
;Z:0.5
G1 E-.8 F2100
G1 Z.7 F720
G1 X50 Y50 F10800
G1 Z.5
G1 E.8
G1 X60 Y50 E1
G1 E-1
G1 Z10
G1 X0 Y200
"""


class TestLayerCount:
    def test_z_hops_do_not_add_layers(self, tmp_path):
        # Each layer change lifts to Z+0.2 before travelling: the viewer folds
        # those lifts back in, leaving the three printed layers.
        assert len(lookup_for(PRUSA_LAYER_CHANGES, tmp_path)) == 3

    def test_moves_without_extrusion_are_not_layers(self, tmp_path):
        # The final lift to Z10 and park only travel, so "Hide empty layers"
        # (on by default) drops them.
        text = PRUSA_LAYER_CHANGES + "G1 Z20\nG1 X5 Y5\n"
        assert len(lookup_for(text, tmp_path)) == 3

    def test_crlf_files_count_the_same(self, tmp_path):
        assert len(lookup_for(PRUSA_LAYER_CHANGES, tmp_path, "\r\n")) == 3

    def test_relative_z_moves(self, tmp_path):
        text = (
            "M83\nG28\nG1 Z.2\nG1 X1 E1\nG91\nG1 Z.2\nG90\nG1 X2 E1\nG91\nG1 Z.2\nG90\nG1 X3 E1\n"
        )
        assert len(lookup_for(text, tmp_path)) == 3

    def test_absolute_extrusion_counts_only_forward_moves(self, tmp_path):
        # M82: E is a position, so E2 -> E2 extrudes nothing; that layer is empty.
        text = "M82\nG28\nG1 Z.2\nG1 X1 E2\nG1 Z.4\nG1 X2 E2\nG1 Z.6\nG1 X3 E3\n"
        assert len(lookup_for(text, tmp_path)) == 2

    def test_empty_file(self, tmp_path):
        path = tmp_path / "empty.gcode"
        path.write_text("")
        assert analyze_file(str(path)) == []


class TestCurrentLayer:
    def test_layer_spans_are_file_percentages(self, tmp_path):
        lookup = lookup_for(PRUSA_LAYER_CHANGES, tmp_path)
        assert lookup[0][0] < lookup[1][0] < lookup[2][0]
        assert lookup[-1][1] == 100
        for (_, end), (start, _) in zip(lookup, lookup[1:]):
            assert end == start

    @pytest.mark.parametrize(
        "completion, expected",
        [(0.0, 0), (39.9, 0), (40.0, 1), (69.9, 1), (70.0, 2), (100.0, 2)],
    )
    def test_lookup_by_completion(self, completion, expected):
        lookup = [[10.0, 40.0], [40.0, 70.0], [70.0, 100]]
        assert current_layer(lookup, completion) == expected

    def test_no_completion_or_no_layers(self):
        assert current_layer([[0.0, 100]], None) is None
        assert current_layer([], 50.0) is None

    def test_before_first_layer_reports_first(self):
        # The start G-code (homing, purge line on Z.2) precedes layer 1's first
        # command; the viewer still shows layer 1 there.
        assert current_layer([[5.0, 50.0], [50.0, 100]], 1.0) == 0


class TestParserDetails:
    def test_unretract_after_lift_belongs_to_new_layer(self):
        lines = [
            ("G28", 1.0),
            ("G1 Z.2", 2.0),
            ("G1 X1 E1", 3.0),
            ("G1 E-.8", 4.0),
            ("G1 Z.55", 5.0),
            ("G1 X5 Y5", 6.0),
            ("G1 Z.35", 7.0),
            ("G1 E.8", 8.0),
            ("G1 X6 E1", 9.0),
        ]
        lookup = layer_lookup(parse_layers(iter(lines)))
        # Layer 2 starts at the unretract, not at the lift: the lift and travel
        # were moved back into layer 1.
        assert [start for start, _ in lookup] == [2.0, 8.0]

    def test_comments_and_blank_lines_are_ignored(self):
        lines = [("G28", 1.0), ("; G1 Z5", 2.0), ("", 3.0), ("G1 Z.2 ; c", 4.0), ("G1 X1 E1", 5.0)]
        assert len(layer_lookup(parse_layers(iter(lines)))) == 1


def test_main_prints_lookup_as_json(tmp_path, capsys):
    path = tmp_path / "p.gcode"
    path.write_text(PRUSA_LAYER_CHANGES)
    assert main(["--nice", str(path)]) == 0
    assert capsys.readouterr().out.startswith("[[")
