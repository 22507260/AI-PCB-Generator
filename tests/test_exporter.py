"""Tests for KiCad PCB exporter in src/pcb/exporter.py."""

import pytest
from pathlib import Path

from src.pcb.exporter import export_gerber, export_kicad_pcb, ExportError
from src.pcb.generator import (
    Board,
    BoardOutline,
    Pad,
    PlacedComponent,
    TraceSegment,
    Via,
)


class TestExportKicadPcb:
    def test_creates_file(self, board_with_components, tmp_path):
        out = tmp_path / "test.kicad_pcb"
        result = export_kicad_pcb(board_with_components, out)
        assert result.exists()
        assert result.suffix == ".kicad_pcb"

    def test_creates_parent_dirs(self, board_with_components, tmp_path):
        out = tmp_path / "sub" / "deep" / "board.kicad_pcb"
        result = export_kicad_pcb(board_with_components, out)
        assert result.exists()

    def test_header(self, board_with_components, tmp_path):
        out = tmp_path / "h.kicad_pcb"
        export_kicad_pcb(board_with_components, out)
        content = out.read_text(encoding="utf-8")
        assert "(kicad_pcb" in content
        assert '"ai-pcb-generator"' in content

    def test_net_declarations(self, board_with_components, tmp_path):
        out = tmp_path / "n.kicad_pcb"
        export_kicad_pcb(board_with_components, out)
        content = out.read_text(encoding="utf-8")
        assert '(net 0 "")' in content
        assert '"VCC"' in content
        assert '"GND"' in content
        assert '"VOUT"' in content

    def test_footprint_sections(self, board_with_components, tmp_path):
        out = tmp_path / "f.kicad_pcb"
        export_kicad_pcb(board_with_components, out)
        content = out.read_text(encoding="utf-8")
        assert '(footprint "R_0805"' in content
        assert '"R1"' in content
        assert '"R2"' in content

    def test_footprints_include_visible_text_and_body(self, board_with_components, tmp_path):
        out = tmp_path / "visible.kicad_pcb"
        export_kicad_pcb(board_with_components, out)
        content = out.read_text(encoding="utf-8")
        assert '(fp_text reference "R1"' in content
        assert '(fp_text value "10k"' in content
        assert "(fp_rect " in content

    def test_board_outline(self, board_with_components, tmp_path):
        out = tmp_path / "o.kicad_pcb"
        export_kicad_pcb(board_with_components, out)
        content = out.read_text(encoding="utf-8")
        assert '(gr_rect' in content
        assert '"Edge.Cuts"' in content

    def test_traces_exported(self, board_with_traces, tmp_path):
        out = tmp_path / "t.kicad_pcb"
        export_kicad_pcb(board_with_traces, out)
        content = out.read_text(encoding="utf-8")
        assert "(segment" in content

    def test_vias_exported(self, board_with_vias, tmp_path):
        out = tmp_path / "v.kicad_pcb"
        export_kicad_pcb(board_with_vias, out)
        content = out.read_text(encoding="utf-8")
        assert "(via (at" in content

    def test_empty_board(self, empty_board, tmp_path):
        out = tmp_path / "e.kicad_pcb"
        result = export_kicad_pcb(empty_board, out)
        assert result.exists()
        content = out.read_text(encoding="utf-8")
        assert "(kicad_pcb" in content

    def test_layer_definitions(self, board_with_components, tmp_path):
        out = tmp_path / "l.kicad_pcb"
        export_kicad_pcb(board_with_components, out)
        content = out.read_text(encoding="utf-8")
        assert '"F.Cu"' in content
        assert '"B.Cu"' in content
        assert '"Edge.Cuts"' in content


class TestExportGerber:
    def test_exports_silkscreen_for_components_without_explicit_body_size(self, board_with_components, tmp_path):
        out_dir = tmp_path / "gerber"
        files = export_gerber(board_with_components, out_dir)

        assert files
        silk_path = out_dir / "F_SilkS.gbr"
        assert silk_path.exists()

        content = silk_path.read_text(encoding="ascii")
        assert "Legend,Top" in content
        assert "D01*" in content


class TestGerberOrientation:
    """Gerber/Excellon/CPL are Y-up; the board model and KiCad are Y-down."""

    @staticmethod
    def _board():
        # Pad 1 at the top (y=10), pad 2 below it (y=20) in board/KiCad coordinates.
        return Board(
            outline=BoardOutline(x_mm=0, y_mm=0, width_mm=50, height_mm=40),
            components=[PlacedComponent(
                ref="U1", value="X", x_mm=10, y_mm=15,
                pads=[
                    Pad(number="1", x_mm=10, y_mm=10, width_mm=1.6, height_mm=1.6, drill_mm=0.8),
                    Pad(number="2", x_mm=10, y_mm=20, width_mm=1.6, height_mm=1.6, drill_mm=0.8),
                ],
            )],
        )

    def test_drill_file_keeps_pad_order(self, tmp_path):
        export_gerber(self._board(), tmp_path)
        hits = [l for l in (tmp_path / "drill.drl").read_text().splitlines() if l.startswith("X")]
        assert hits == ["X10.000Y-10.000", "X10.000Y-20.000"]
        # Pad 1 (top of the board) must have the larger Y in Y-up coordinates.
        assert float(hits[0].split("Y")[1]) > float(hits[1].split("Y")[1])

    def test_copper_flashes_are_flipped(self, tmp_path):
        export_gerber(self._board(), tmp_path)
        content = (tmp_path / "F_Cu.gbr").read_text()
        assert "X10000000Y-10000000D03*" in content
        assert "X10000000Y-20000000D03*" in content

    def test_outline_is_flipped(self, tmp_path):
        export_gerber(self._board(), tmp_path)
        content = (tmp_path / "Edge_Cuts.gbr").read_text()
        assert "X0Y0D02*" in content
        assert "Y-40000000D01*" in content
        assert "Y40000000" not in content

    def test_traces_are_flipped(self, tmp_path):
        board = self._board()
        board.traces.append(TraceSegment(net_name="N", start_x=1, start_y=2, end_x=3, end_y=4, width_mm=0.25))
        export_gerber(board, tmp_path)
        content = (tmp_path / "F_Cu.gbr").read_text()
        assert "X1000000Y-2000000D02*" in content
        assert "X3000000Y-4000000D01*" in content

    def test_cpl_matches_gerber_orientation(self, tmp_path):
        from src.pcb.manufacturing import generate_cpl_csv
        path = generate_cpl_csv(self._board(), tmp_path / "cpl.csv")
        row = path.read_text(encoding="utf-8").splitlines()[1].split(",")
        assert row[3] == "10.0000" and row[4] == "-15.0000"
