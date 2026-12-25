"""Design for Manufacturing (DFM) analysis engine.

Validates a Board against real-world manufacturing constraints
and provides actionable recommendations.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum

from src.pcb.generator import (
    Board, Pad, PlacedComponent, TraceSegment, Via, pad_edge_gap, placed_extent,
)
from src.utils.logger import get_logger

log = get_logger("pcb.dfm")


# ======================================================================
# DFM Issue Model
# ======================================================================

class DFMCategory(str, Enum):
    MANUFACTURING = "manufacturing"
    THERMAL = "thermal"
    ELECTRICAL = "electrical"
    ASSEMBLY = "assembly"
    SIGNAL_INTEGRITY = "signal_integrity"


class DFMSeverity(str, Enum):
    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"


@dataclass
class DFMIssue:
    category: DFMCategory
    severity: DFMSeverity
    code: str
    title: str
    description: str
    recommendation: str = ""
    refs: list[str] = field(default_factory=list)
    x_mm: float = 0.0
    y_mm: float = 0.0


# ======================================================================
# Current Capacity Tables (IPC-2221)
# ======================================================================

# Approximate max current (A) for 1oz copper at 10°C rise, external layer
# Key = trace width in mm, Value = max current in amps
_TRACE_CURRENT_CAPACITY: list[tuple[float, float]] = [
    (0.10, 0.3),
    (0.15, 0.4),
    (0.20, 0.5),
    (0.25, 0.7),
    (0.30, 0.8),
    (0.40, 1.0),
    (0.50, 1.2),
    (0.75, 1.6),
    (1.00, 2.0),
    (1.50, 2.8),
    (2.00, 3.5),
    (3.00, 4.8),
    (5.00, 7.0),
]


# Copper wedges narrower than this at a trace junction are reported as acid
# traps (DFM-003). Slightly under 90° so grid-snapped right angles pass.
_ACID_TRAP_MAX_DEG = 85.0


def _max_current_for_width(width_mm: float) -> float:
    """Interpolate max current for a given trace width."""
    if width_mm <= _TRACE_CURRENT_CAPACITY[0][0]:
        return _TRACE_CURRENT_CAPACITY[0][1]
    if width_mm >= _TRACE_CURRENT_CAPACITY[-1][0]:
        return _TRACE_CURRENT_CAPACITY[-1][1]
    for i in range(len(_TRACE_CURRENT_CAPACITY) - 1):
        w0, c0 = _TRACE_CURRENT_CAPACITY[i]
        w1, c1 = _TRACE_CURRENT_CAPACITY[i + 1]
        if w0 <= width_mm <= w1:
            t = (width_mm - w0) / (w1 - w0)
            return c0 + t * (c1 - c0)
    return _TRACE_CURRENT_CAPACITY[-1][1]


# Power net names that carry significant current
_POWER_NETS = {"VCC", "VDD", "GND", "VSS", "5V", "3V3", "3.3V", "12V",
               "+5V", "+3.3V", "+12V", "VIN", "V+", "V-", "VOUT", "VBAT"}


# ======================================================================
# DFM Engine
# ======================================================================

class DFMEngine:
    """Run Design-for-Manufacturing analysis on a Board."""

    def __init__(self, board: Board):
        self.board = board

    def run_all(self) -> list[DFMIssue]:
        """Execute all DFM checks and return issues."""
        issues: list[DFMIssue] = []

        unrouted = self.board.unrouted_nets()
        if unrouted:
            total = sum(1 for n in self.board.get_net_names()
                        if len(self.board.get_pads_for_net(n)) >= 2)
            issues.append(DFMIssue(
                category=DFMCategory.MANUFACTURING,
                severity=DFMSeverity.INFO,
                code="DFM-000",
                title="Board not fully routed",
                description=(
                    f"{len(unrouted)} of {total} nets have no routed copper. Trace checks "
                    "(DFM-001 current capacity, DFM-003 acid traps, DFM-012 length "
                    "matching) only cover routed traces."
                ),
                recommendation="Route the board, then run the design review again.",
            ))

        issues.extend(self._check_trace_current_capacity())
        issues.extend(self._check_annular_ring())
        issues.extend(self._check_acid_traps())
        issues.extend(self._check_thermal_relief())
        issues.extend(self._check_silkscreen_over_pads())
        issues.extend(self._check_component_spacing())
        issues.extend(self._check_board_size())
        issues.extend(self._check_via_aspect_ratio())
        issues.extend(self._check_copper_balance())
        issues.extend(self._check_solder_bridge_risk())
        issues.extend(self._check_minimum_drill())
        issues.extend(self._check_trace_length_mismatch())

        if issues:
            log.info("DFM analysis found %d issue(s).", len(issues))
        else:
            log.info("DFM analysis passed — no issues.")

        return issues

    # ------------------------------------------------------------------
    # DFM-001: Power trace current capacity
    # ------------------------------------------------------------------

    def _check_trace_current_capacity(self) -> list[DFMIssue]:
        """Check if power traces can handle expected current."""
        issues: list[DFMIssue] = []
        for trace in self.board.traces:
            if trace.is_ratsnest:
                continue
            if not trace.net_name or trace.net_name.upper() not in _POWER_NETS:
                continue
            max_a = _max_current_for_width(trace.width_mm)
            if trace.width_mm < 0.4:
                issues.append(DFMIssue(
                    category=DFMCategory.ELECTRICAL,
                    severity=DFMSeverity.WARNING,
                    code="DFM-001",
                    title="Narrow power trace",
                    description=(
                        f"Power trace on net '{trace.net_name}' is "
                        f"{trace.width_mm:.2f}mm wide (max ~{max_a:.1f}A). "
                        f"Recommend ≥0.5mm for power lines."
                    ),
                    recommendation=f"Increase trace width to ≥0.5mm for reliable current capacity.",
                    x_mm=trace.start_x,
                    y_mm=trace.start_y,
                ))
        return issues

    # ------------------------------------------------------------------
    # DFM-002: Annular ring
    # ------------------------------------------------------------------

    def _check_annular_ring(self) -> list[DFMIssue]:
        """Verify annular ring is sufficient for manufacturing."""
        issues: list[DFMIssue] = []
        min_ring = 0.15  # mm — typical fab minimum

        for via in self.board.vias:
            ring = (via.diameter_mm - via.drill_mm) / 2
            if ring < min_ring:
                issues.append(DFMIssue(
                    category=DFMCategory.MANUFACTURING,
                    severity=DFMSeverity.CRITICAL,
                    code="DFM-002",
                    title="Insufficient annular ring (via)",
                    description=(
                        f"Via at ({via.x_mm:.1f}, {via.y_mm:.1f}) has "
                        f"{ring:.3f}mm annular ring (min {min_ring}mm)."
                    ),
                    recommendation=f"Increase via diameter or decrease drill size.",
                    x_mm=via.x_mm,
                    y_mm=via.y_mm,
                ))

        for pad in self.board.get_all_pads():
            if pad.drill_mm <= 0:
                continue
            ring = (min(pad.width_mm, pad.height_mm) - pad.drill_mm) / 2
            if ring < min_ring:
                issues.append(DFMIssue(
                    category=DFMCategory.MANUFACTURING,
                    severity=DFMSeverity.WARNING,
                    code="DFM-002",
                    title="Insufficient annular ring (pad)",
                    description=(
                        f"Pad {pad.component_ref}:{pad.number} has "
                        f"{ring:.3f}mm annular ring (min {min_ring}mm)."
                    ),
                    recommendation="Increase pad size or decrease drill.",
                    refs=[pad.component_ref],
                    x_mm=pad.x_mm,
                    y_mm=pad.y_mm,
                ))
        return issues

    # ------------------------------------------------------------------
    # DFM-003: Acid traps (acute-angle trace junctions)
    # ------------------------------------------------------------------

    def _check_acid_traps(self) -> list[DFMIssue]:
        """Detect acute-angle trace junctions that trap etchant.

        At every point where two routed segments on the same layer meet, the
        angle is measured between the two segments' directions pointing away
        from that point, i.e. the angle of the copper wedge. A wedge clearly
        below 90° (under 85°, allowing for grid snapping near pads) is acute and
        can trap etchant; a straight run (180°), a 45° bend (135°) and a right
        angle (90°) are fine.
        """
        issues: list[DFMIssue] = []
        traces = [t for t in self.board.traces if not t.is_ratsnest]
        if len(traces) < 2:
            return issues

        # (layer, rounded point) -> unit vectors pointing away from the point
        ends: dict[tuple[str, int, int], list[tuple[float, float]]] = {}
        for t in traces:
            dx, dy = t.end_x - t.start_x, t.end_y - t.start_y
            length = math.hypot(dx, dy)
            if length < 0.01:
                continue
            ux, uy = dx / length, dy / length
            for (px, py), away in (((t.start_x, t.start_y), (ux, uy)),
                                   ((t.end_x, t.end_y), (-ux, -uy))):
                key = (t.layer, round(px * 100), round(py * 100))  # 0.01 mm
                ends.setdefault(key, []).append(away)

        for (layer, kx, ky), vectors in ends.items():
            if len(vectors) < 2:
                continue
            sharpest = 180.0
            for i in range(len(vectors)):
                for j in range(i + 1, len(vectors)):
                    (ax, ay), (bx, by) = vectors[i], vectors[j]
                    cos_angle = max(-1.0, min(1.0, ax * bx + ay * by))
                    angle = math.degrees(math.acos(cos_angle))
                    if angle < 2.0:
                        continue  # overlapping copper (e.g. a wire doubling into a via): no wedge
                    sharpest = min(sharpest, angle)
            if sharpest < _ACID_TRAP_MAX_DEG:
                x, y = kx / 100, ky / 100
                issues.append(DFMIssue(
                    category=DFMCategory.MANUFACTURING,
                    severity=DFMSeverity.WARNING,
                    code="DFM-003",
                    title="Acid trap detected",
                    description=(
                        f"Trace junction at ({x:.1f}, {y:.1f}) on {layer} "
                        f"has a {sharpest:.0f}° angle — etchant may pool."
                    ),
                    recommendation="Use 45° or 90° trace junctions.",
                    x_mm=x,
                    y_mm=y,
                ))
        return issues

    # ------------------------------------------------------------------
    # DFM-004: Thermal relief on power pads
    # ------------------------------------------------------------------

    def _check_thermal_relief(self) -> list[DFMIssue]:
        """Check large power pads that may need thermal relief for soldering."""
        issues: list[DFMIssue] = []
        for pad in self.board.get_all_pads():
            if not pad.net_name:
                continue
            if pad.net_name.upper() not in _POWER_NETS:
                continue
            # Large THT pads on power nets should have thermal relief
            if pad.drill_mm > 0 and pad.width_mm >= 2.0:
                issues.append(DFMIssue(
                    category=DFMCategory.THERMAL,
                    severity=DFMSeverity.INFO,
                    code="DFM-004",
                    title="Thermal relief recommended",
                    description=(
                        f"Pad {pad.component_ref}:{pad.number} on power net "
                        f"'{pad.net_name}' is large ({pad.width_mm:.1f}mm). "
                        f"Thermal relief improves solderability."
                    ),
                    recommendation="Add thermal relief pattern to power plane connection.",
                    refs=[pad.component_ref],
                    x_mm=pad.x_mm,
                    y_mm=pad.y_mm,
                ))
        return issues

    # ------------------------------------------------------------------
    # DFM-005: Silkscreen over pads
    # ------------------------------------------------------------------

    def _check_silkscreen_over_pads(self) -> list[DFMIssue]:
        """Detect silkscreen outlines that cross other components' exposed pads.

        The exported front silkscreen is a rectangle around each component,
        kept 0.5 mm clear of its own pads (see exporter._component_silk_bounds).
        It can still run across a neighbour's pads, where the fab clips it or
        prints ink on solderable copper. Front-side SMD pads and all
        through-hole pads are checked.
        """
        from src.pcb.exporter import _component_silk_bounds
        from src.pcb.rules import DRCEngine

        issues: list[DFMIssue] = []
        reach = 0.15 / 2 + 0.05  # half the silk line width + solder-mask expansion
        front_pads = [
            (comp.ref, pad) for comp in self.board.components for pad in comp.pads
            if pad.drill_mm > 0 or comp.layer == "F.Cu"
        ]
        for comp in self.board.components:
            x0, y0, x1, y1 = _component_silk_bounds(comp)
            edges = [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)),
                     ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))]
            hit: dict[str, Pad] = {}
            for ref, pad in front_pads:
                if ref == comp.ref or ref in hit:
                    continue
                for (ax, ay), (bx, by) in edges:
                    line = TraceSegment(start_x=ax, start_y=ay, end_x=bx, end_y=by)
                    if DRCEngine._segment_pad_distance(line, pad) < reach:
                        hit[ref] = pad
                        break
            for ref, pad in hit.items():
                issues.append(DFMIssue(
                    category=DFMCategory.MANUFACTURING,
                    severity=DFMSeverity.WARNING,
                    code="DFM-005",
                    title="Silkscreen over pad",
                    description=(
                        f"The silkscreen outline of {comp.ref} crosses pad "
                        f"{ref}:{pad.number}."
                    ),
                    recommendation="Move the components apart so outlines clear exposed copper.",
                    refs=[comp.ref, ref],
                    x_mm=pad.x_mm,
                    y_mm=pad.y_mm,
                ))
        return issues

    # ------------------------------------------------------------------
    # DFM-006: Component spacing for assembly
    # ------------------------------------------------------------------

    def _check_component_spacing(self) -> list[DFMIssue]:
        """Check minimum spacing between components for pick-and-place."""
        issues: list[DFMIssue] = []
        min_spacing = 1.0  # mm edge-to-edge minimum for assembly
        comps = self.board.components

        boxes = [placed_extent(c, margin_mm=0.0) for c in comps]

        for i in range(len(comps)):
            for j in range(i + 1, len(comps)):
                a, b = comps[i], comps[j]
                if a.layer != b.layer and all(p.drill_mm <= 0 for p in (*a.pads, *b.pads)):
                    continue  # SMD parts on opposite sides cannot collide
                (ax0, ay0, ax1, ay1), (bx0, by0, bx1, by1) = boxes[i], boxes[j]
                gap_x = max(bx0 - ax1, ax0 - bx1)
                gap_y = max(by0 - ay1, ay0 - by1)
                if gap_x < 0 and gap_y < 0:
                    issues.append(DFMIssue(
                        category=DFMCategory.ASSEMBLY,
                        severity=DFMSeverity.CRITICAL,
                        code="DFM-006",
                        title="Components overlap",
                        description=(
                            f"{a.ref} and {b.ref} overlap by "
                            f"{min(-gap_x, -gap_y):.2f}mm — their pads collide."
                        ),
                        recommendation="Move the components apart.",
                        refs=[a.ref, b.ref],
                        x_mm=(max(ax0, bx0) + min(ax1, bx1)) / 2,
                        y_mm=(max(ay0, by0) + min(ay1, by1)) / 2,
                    ))
                    continue
                # Edge-to-edge distance between the two pad outlines
                edge_dist = (math.hypot(gap_x, gap_y) if gap_x > 0 and gap_y > 0
                             else max(gap_x, gap_y))

                if edge_dist < min_spacing:
                    issues.append(DFMIssue(
                        category=DFMCategory.ASSEMBLY,
                        severity=DFMSeverity.WARNING,
                        code="DFM-006",
                        title="Tight component spacing",
                        description=(
                            f"{a.ref} ↔ {b.ref} edge distance ~{edge_dist:.2f}mm "
                            f"(min {min_spacing}mm for assembly)."
                        ),
                        recommendation="Increase spacing for pick-and-place machines.",
                        refs=[a.ref, b.ref],
                        x_mm=(a.x_mm + b.x_mm) / 2,
                        y_mm=(a.y_mm + b.y_mm) / 2,
                    ))
        return issues

    # ------------------------------------------------------------------
    # DFM-007: Board dimensions
    # ------------------------------------------------------------------

    def _check_board_size(self) -> list[DFMIssue]:
        """Validate board size is within common fab limits."""
        issues: list[DFMIssue] = []
        o = self.board.outline

        if o.width_mm < 5 or o.height_mm < 5:
            issues.append(DFMIssue(
                category=DFMCategory.MANUFACTURING,
                severity=DFMSeverity.WARNING,
                code="DFM-007",
                title="Very small board",
                description=(
                    f"Board is {o.width_mm:.1f}×{o.height_mm:.1f}mm. "
                    f"Many fabs require minimum 10×10mm."
                ),
                recommendation="Consider panelization for very small boards.",
            ))
        elif o.width_mm > 500 or o.height_mm > 500:
            issues.append(DFMIssue(
                category=DFMCategory.MANUFACTURING,
                severity=DFMSeverity.WARNING,
                code="DFM-007",
                title="Large board",
                description=(
                    f"Board is {o.width_mm:.1f}×{o.height_mm:.1f}mm — "
                    f"exceeds standard panel (450×600mm)."
                ),
                recommendation="Check manufacturer's maximum board size.",
            ))
        return issues

    # ------------------------------------------------------------------
    # DFM-008: Via aspect ratio
    # ------------------------------------------------------------------

    def _check_via_aspect_ratio(self) -> list[DFMIssue]:
        """Check via aspect ratio (depth/diameter) for plating reliability."""
        issues: list[DFMIssue] = []
        board_thickness = self.board.thickness_mm or 1.6
        max_aspect = 8.0  # typical fab limit

        for via in self.board.vias:
            if via.drill_mm <= 0:
                continue
            aspect = board_thickness / via.drill_mm
            if aspect > max_aspect:
                issues.append(DFMIssue(
                    category=DFMCategory.MANUFACTURING,
                    severity=DFMSeverity.CRITICAL,
                    code="DFM-008",
                    title="High via aspect ratio",
                    description=(
                        f"Via at ({via.x_mm:.1f}, {via.y_mm:.1f}) has "
                        f"aspect ratio {aspect:.1f}:1 (max {max_aspect:.0f}:1). "
                        f"Plating may be unreliable."
                    ),
                    recommendation="Increase drill size or reduce board thickness.",
                    x_mm=via.x_mm,
                    y_mm=via.y_mm,
                ))
        return issues

    # ------------------------------------------------------------------
    # DFM-009: Copper balance
    # ------------------------------------------------------------------

    def _check_copper_balance(self) -> list[DFMIssue]:
        """Check copper distribution balance between layers."""
        issues: list[DFMIssue] = []
        if self.board.layers < 2:
            return issues

        # Copper area per outer layer (mm²): routed traces, SMD pads on their
        # component's side, through-hole pads on both sides.
        area = {"F.Cu": 0.0, "B.Cu": 0.0}
        for trace in self.board.traces:
            if trace.is_ratsnest or trace.layer not in area:
                continue
            length = math.hypot(trace.end_x - trace.start_x, trace.end_y - trace.start_y)
            area[trace.layer] += length * trace.width_mm
        for comp in self.board.components:
            for pad in comp.pads:
                pad_area = pad.width_mm * pad.height_mm
                if pad.drill_mm > 0:
                    pad_area -= math.pi * (pad.drill_mm / 2) ** 2
                    area["F.Cu"] += pad_area
                    area["B.Cu"] += pad_area
                elif comp.layer in area:
                    area[comp.layer] += pad_area

        o = self.board.outline
        board_area = o.width_mm * o.height_mm
        if board_area <= 0:
            return issues

        # Traces and pads cover a few percent of a board, so one-sided routing
        # is normal; warping comes from large copper areas on one side only.
        top, bottom = area["F.Cu"] / board_area, area["B.Cu"] / board_area
        if abs(top - bottom) > 0.25:
            heavy = "F.Cu" if top > bottom else "B.Cu"
            issues.append(DFMIssue(
                category=DFMCategory.MANUFACTURING,
                severity=DFMSeverity.INFO,
                code="DFM-009",
                title="Unbalanced copper distribution",
                description=(
                    f"Copper covers {top:.0%} of F.Cu and {bottom:.0%} of B.Cu "
                    f"({heavy} is much heavier). Unbalanced copper can cause board warping."
                ),
                recommendation="Balance large copper areas, e.g. with a pour on the lighter layer.",
            ))
        return issues

    # ------------------------------------------------------------------
    # DFM-010: Solder bridge risk
    # ------------------------------------------------------------------

    def _check_solder_bridge_risk(self) -> list[DFMIssue]:
        """Detect SMD pads too close together risking solder bridges."""
        issues: list[DFMIssue] = []
        min_gap = 0.2  # mm between SMD pads

        pads = [p for p in self.board.get_all_pads() if p.drill_mm == 0]
        checked: set[tuple[str, str]] = set()

        for i in range(len(pads)):
            for j in range(i + 1, len(pads)):
                a, b = pads[i], pads[j]
                if a.component_ref == b.component_ref:
                    continue
                if a.net_name == b.net_name and a.net_name:
                    continue

                pair_key = tuple(sorted([
                    f"{a.component_ref}:{a.number}",
                    f"{b.component_ref}:{b.number}",
                ]))
                if pair_key in checked:
                    continue
                checked.add(pair_key)

                edge_dist = pad_edge_gap(a, b)
                if edge_dist < min_gap - 1e-6 and edge_dist >= 0:
                    issues.append(DFMIssue(
                        category=DFMCategory.ASSEMBLY,
                        severity=DFMSeverity.WARNING,
                        code="DFM-010",
                        title="Solder bridge risk",
                        description=(
                            f"SMD pads {a.component_ref}:{a.number} ↔ "
                            f"{b.component_ref}:{b.number} gap is "
                            f"{edge_dist:.3f}mm (min {min_gap}mm)."
                        ),
                        recommendation="Increase pad spacing or use solder mask dam.",
                        refs=[a.component_ref, b.component_ref],
                        x_mm=(a.x_mm + b.x_mm) / 2,
                        y_mm=(a.y_mm + b.y_mm) / 2,
                    ))
        return issues

    # ------------------------------------------------------------------
    # DFM-011: Minimum drill size
    # ------------------------------------------------------------------

    def _check_minimum_drill(self) -> list[DFMIssue]:
        """Verify drill sizes meet fab capabilities."""
        issues: list[DFMIssue] = []
        min_drill = 0.2  # mm — typical CNC minimum

        for pad in self.board.get_all_pads():
            if pad.drill_mm > 0 and pad.drill_mm < min_drill:
                issues.append(DFMIssue(
                    category=DFMCategory.MANUFACTURING,
                    severity=DFMSeverity.CRITICAL,
                    code="DFM-011",
                    title="Drill too small",
                    description=(
                        f"Pad {pad.component_ref}:{pad.number} has "
                        f"{pad.drill_mm:.3f}mm drill (min {min_drill}mm)."
                    ),
                    recommendation=f"Increase drill to ≥{min_drill}mm.",
                    refs=[pad.component_ref],
                    x_mm=pad.x_mm,
                    y_mm=pad.y_mm,
                ))
        return issues

    # ------------------------------------------------------------------
    # DFM-012: Trace length mismatch on differential pairs
    # ------------------------------------------------------------------

    def _check_trace_length_mismatch(self) -> list[DFMIssue]:
        """Detect significant length mismatches in signal groups."""
        issues: list[DFMIssue] = []
        traces = [t for t in self.board.traces if not t.is_ratsnest]

        # Group trace lengths by net
        net_lengths: dict[str, float] = {}
        for t in traces:
            length = math.hypot(t.end_x - t.start_x, t.end_y - t.start_y)
            net_lengths[t.net_name] = net_lengths.get(t.net_name, 0) + length

        if len(net_lengths) < 2:
            return issues

        # Check for differential pair naming patterns (D+/D-, TX+/TX-)
        pairs: list[tuple[str, str]] = []
        names = list(net_lengths.keys())
        for name in names:
            if name.endswith("+"):
                partner = name[:-1] + "-"
                if partner in net_lengths:
                    pairs.append((name, partner))
            elif name.upper().endswith("_P"):
                partner = name[:-2] + ("_N" if name[-1] == "P" else "_n")
                if partner in net_lengths:
                    pairs.append((name, partner))

        for p, n in pairs:
            lp, ln = net_lengths[p], net_lengths[n]
            mismatch = abs(lp - ln)
            if mismatch > 2.0:  # mm
                issues.append(DFMIssue(
                    category=DFMCategory.SIGNAL_INTEGRITY,
                    severity=DFMSeverity.WARNING,
                    code="DFM-012",
                    title="Differential pair length mismatch",
                    description=(
                        f"Net pair {p}/{n} length difference is "
                        f"{mismatch:.1f}mm. Match within ±0.5mm for high-speed."
                    ),
                    recommendation="Add serpentine tuning to shorter net.",
                ))
        return issues


# ======================================================================
# Summary Score
# ======================================================================

def compute_dfm_score(issues: list[DFMIssue]) -> int:
    """Compute a DFM score 0-100 (100 = perfect)."""
    if not issues:
        return 100
    score = 100
    for issue in issues:
        if issue.severity == DFMSeverity.CRITICAL:
            score -= 15
        elif issue.severity == DFMSeverity.WARNING:
            score -= 5
        else:
            score -= 1
    return max(0, score)
