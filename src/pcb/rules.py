"""Design Rule Check (DRC) engine.

Validates a generated Board against configurable design constraints.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from src.pcb.generator import Board, Pad, TraceSegment, Via, pad_edge_gap, rotate_local
from src.utils.logger import get_logger

log = get_logger("pcb.rules")


@dataclass
class DRCViolation:
    """A single design rule violation."""
    rule: str
    message: str
    severity: str = "error"      # error, warning
    x_mm: float = 0.0
    y_mm: float = 0.0

    def __repr__(self) -> str:
        return f"[DRC {self.severity.upper()}] {self.rule}: {self.message} @ ({self.x_mm:.2f}, {self.y_mm:.2f})"


class DRCEngine:
    """Run design rule checks on a Board."""

    def __init__(self, board: Board):
        self.board = board
        self.violations: list[DRCViolation] = []

    def run_all(self) -> list[DRCViolation]:
        """Execute all DRC checks and return violations."""
        self.violations.clear()

        self._check_trace_width()
        self._check_clearance_pad_to_pad()
        self._check_clearance_trace_to_pad()
        self._check_clearance_trace_to_trace()
        self._check_via_drill()
        self._check_board_boundary()
        self._check_unconnected_pads()
        self._check_routing_complete()

        if self.violations:
            log.warning("DRC found %d violation(s).", len(self.violations))
            for v in self.violations:
                log.warning("  %s", v)
        else:
            log.info("DRC passed — no violations.")

        return self.violations

    @property
    def has_errors(self) -> bool:
        return any(v.severity == "error" for v in self.violations)

    # ------------------------------------------------------------------
    # Individual checks
    # ------------------------------------------------------------------

    def _check_trace_width(self) -> None:
        """Verify all traces meet the minimum width."""
        min_w = self.board.constraints.min_trace_width_mm
        for t in self.board.traces:
            if t.width_mm < min_w - 1e-6:
                self.violations.append(DRCViolation(
                    rule="min_trace_width",
                    message=f"Trace width {t.width_mm:.3f}mm < minimum {min_w:.3f}mm",
                    x_mm=t.start_x,
                    y_mm=t.start_y,
                ))

    def _check_clearance_pad_to_pad(self) -> None:
        """Check minimum clearance between pads of different nets."""
        min_clr = self.board.constraints.min_clearance_mm
        pads = self.board.get_all_pads()

        for i in range(len(pads)):
            for j in range(i + 1, len(pads)):
                a, b = pads[i], pads[j]
                if a.net_name == b.net_name:
                    continue  # Same net — skip
                if a.component_ref == b.component_ref:
                    continue  # Same component — handled by footprint

                edge_dist = pad_edge_gap(a, b)
                if edge_dist < min_clr - 1e-6:
                    self.violations.append(DRCViolation(
                        rule="pad_clearance",
                        message=(
                            f"Pad {a.component_ref}:{a.number} ↔ {b.component_ref}:{b.number} "
                            f"clearance {edge_dist:.3f}mm < {min_clr:.3f}mm"
                        ),
                        severity="error",
                        x_mm=(a.x_mm + b.x_mm) / 2,
                        y_mm=(a.y_mm + b.y_mm) / 2,
                    ))

    def _check_clearance_trace_to_pad(self) -> None:
        """Check clearance between routed traces and pads of different nets."""
        min_clr = self.board.constraints.min_clearance_mm
        pad_layer = {
            id(pad): comp.layer for comp in self.board.components for pad in comp.pads
        }
        pads = self.board.get_all_pads()

        for trace in self.board.traces:
            if trace.is_ratsnest:
                continue  # Skip unrouted guide lines
            for pad in pads:
                if pad.net_name and pad.net_name == trace.net_name:
                    continue
                # SMD pads only exist on their component's layer
                if pad.drill_mm <= 0 and pad_layer.get(id(pad), "F.Cu") != trace.layer:
                    continue
                edge_dist = self._segment_pad_distance(trace, pad) - trace.width_mm / 2
                if edge_dist < min_clr - 1e-6:
                    self.violations.append(DRCViolation(
                        rule="trace_pad_clearance",
                        message=(
                            f"Trace (net={trace.net_name}) ↔ Pad {pad.component_ref}:{pad.number} "
                            f"clearance {edge_dist:.3f}mm < {min_clr:.3f}mm"
                        ),
                        severity="error",
                        x_mm=pad.x_mm,
                        y_mm=pad.y_mm,
                    ))

    def _check_routing_complete(self) -> None:
        """Say so when nets have no routed copper: trace checks then cover nothing."""
        unrouted = self.board.unrouted_nets()
        if not unrouted:
            return
        shown = ", ".join(unrouted[:5]) + (" …" if len(unrouted) > 5 else "")
        self.violations.append(DRCViolation(
            rule="unrouted",
            message=(
                f"{len(unrouted)} net(s) not routed ({shown}); trace clearance and "
                "width checks only cover routed copper."
            ),
            severity="warning",
        ))

    def _check_clearance_trace_to_trace(self) -> None:
        """Check clearance between routed traces of different nets on the same layer."""
        min_clr = self.board.constraints.min_clearance_mm
        traces = [t for t in self.board.traces if not t.is_ratsnest]

        for i in range(len(traces)):
            a = traces[i]
            for j in range(i + 1, len(traces)):
                b = traces[j]
                if a.layer != b.layer or (a.net_name and a.net_name == b.net_name):
                    continue
                gap = self._segment_distance(a, b) - (a.width_mm + b.width_mm) / 2
                if gap < min_clr - 1e-6:
                    self.violations.append(DRCViolation(
                        rule="trace_clearance",
                        message=(
                            f"Trace (net={a.net_name}) ↔ Trace (net={b.net_name}) on {a.layer} "
                            f"clearance {gap:.3f}mm < {min_clr:.3f}mm"
                        ),
                        severity="error",
                        x_mm=(a.start_x + a.end_x + b.start_x + b.end_x) / 4,
                        y_mm=(a.start_y + a.end_y + b.start_y + b.end_y) / 4,
                    ))

    @classmethod
    def _segment_distance(cls, a: TraceSegment, b: TraceSegment) -> float:
        """Shortest distance between two trace centrelines (0 if they cross)."""
        p1, p2 = (a.start_x, a.start_y), (a.end_x, a.end_y)
        q1, q2 = (b.start_x, b.start_y), (b.end_x, b.end_y)
        if cls._segments_intersect(p1, p2, q1, q2):
            return 0.0
        return min(
            cls._point_to_segment_distance(*p1, *q1, *q2),
            cls._point_to_segment_distance(*p2, *q1, *q2),
            cls._point_to_segment_distance(*q1, *p1, *p2),
            cls._point_to_segment_distance(*q2, *p1, *p2),
        )

    @classmethod
    def _segment_pad_distance(cls, trace: TraceSegment, pad: Pad) -> float:
        """Distance from a trace centreline to a pad's copper edge (0 if it touches).

        Every pad shape is a rounded rectangle in the pad's own frame: rect
        (corner radius 0), roundrect (0.25 × the short side, as exported to
        KiCad), oval (half the short side) and circle (half the width). The
        distance is taken to the inner rectangle (shrunk by that radius) and
        the radius subtracted, so rounded corners are not treated as square.
        """
        w, h = pad.width_mm, pad.height_mm or pad.width_mm
        short = min(w, h)
        radius = {"circle": w / 2, "oval": short / 2, "roundrect": 0.25 * short}.get(pad.shape, 0.0)
        if pad.shape == "circle":
            w = h = 2 * radius
        # Segment end points in the pad's unrotated frame, centred on the pad
        p1 = rotate_local(trace.start_x - pad.x_mm, trace.start_y - pad.y_mm, -pad.rotation_deg)
        p2 = rotate_local(trace.end_x - pad.x_mm, trace.end_y - pad.y_mm, -pad.rotation_deg)
        hw, hh = max(w / 2 - radius, 0.0), max(h / 2 - radius, 0.0)
        return max(0.0, cls._segment_box_distance(p1, p2, -hw, -hh, hw, hh) - radius)

    @classmethod
    def _segment_box_distance(cls, p1, p2, x0, y0, x1, y1) -> float:
        """Distance from segment p1–p2 to an axis-aligned box (which may be a line or a point)."""

        def inside(p):
            return x0 <= p[0] <= x1 and y0 <= p[1] <= y1

        corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        edges = list(zip(corners, corners[1:] + corners[:1]))
        if inside(p1) or inside(p2) or any(cls._segments_intersect(p1, p2, e1, e2) for e1, e2 in edges):
            return 0.0

        def point_box(p):
            dx = max(x0 - p[0], 0.0, p[0] - x1)
            dy = max(y0 - p[1], 0.0, p[1] - y1)
            return math.hypot(dx, dy)

        return min(
            point_box(p1), point_box(p2),
            *(cls._point_to_segment_distance(cx, cy, *p1, *p2) for cx, cy in corners),
        )

    @staticmethod
    def _segments_intersect(p1, p2, q1, q2) -> bool:
        def orient(a, b, c):
            v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            return 0 if abs(v) < 1e-12 else (1 if v > 0 else -1)

        def on_segment(a, b, c):
            return (min(a[0], b[0]) - 1e-12 <= c[0] <= max(a[0], b[0]) + 1e-12
                    and min(a[1], b[1]) - 1e-12 <= c[1] <= max(a[1], b[1]) + 1e-12)

        o1, o2 = orient(p1, p2, q1), orient(p1, p2, q2)
        o3, o4 = orient(q1, q2, p1), orient(q1, q2, p2)
        if o1 != o2 and o3 != o4:
            return True
        return ((o1 == 0 and on_segment(p1, p2, q1)) or (o2 == 0 and on_segment(p1, p2, q2))
                or (o3 == 0 and on_segment(q1, q2, p1)) or (o4 == 0 and on_segment(q1, q2, p2)))

    def _check_via_drill(self) -> None:
        """Ensure via drills are within tolerance."""
        for via in self.board.vias:
            if via.drill_mm < 0.2:
                self.violations.append(DRCViolation(
                    rule="via_drill",
                    message=f"Via drill {via.drill_mm:.3f}mm is below 0.2mm manufacturing limit.",
                    x_mm=via.x_mm,
                    y_mm=via.y_mm,
                ))
            if via.drill_mm >= via.diameter_mm:
                self.violations.append(DRCViolation(
                    rule="via_annular_ring",
                    message=f"Via drill ({via.drill_mm}mm) ≥ diameter ({via.diameter_mm}mm) — no annular ring.",
                    x_mm=via.x_mm,
                    y_mm=via.y_mm,
                ))

    def _check_board_boundary(self) -> None:
        """Ensure all pads are within the board outline."""
        o = self.board.outline
        for pad in self.board.get_all_pads():
            margin = 0.5  # mm from edge
            if (
                pad.x_mm < o.x_mm + margin
                or pad.x_mm > o.x_mm + o.width_mm - margin
                or pad.y_mm < o.y_mm + margin
                or pad.y_mm > o.y_mm + o.height_mm - margin
            ):
                self.violations.append(DRCViolation(
                    rule="board_boundary",
                    message=f"Pad {pad.component_ref}:{pad.number} is outside or too close to board edge.",
                    severity="warning",
                    x_mm=pad.x_mm,
                    y_mm=pad.y_mm,
                ))

    def _check_unconnected_pads(self) -> None:
        """Warn about pads with no net assigned."""
        for pad in self.board.get_all_pads():
            if not pad.net_name:
                self.violations.append(DRCViolation(
                    rule="unconnected",
                    message=f"Pad {pad.component_ref}:{pad.number} has no net assignment.",
                    severity="warning",
                    x_mm=pad.x_mm,
                    y_mm=pad.y_mm,
                ))

    # ------------------------------------------------------------------
    # Geometry helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _point_to_segment_distance(
        px: float, py: float,
        ax: float, ay: float,
        bx: float, by: float,
    ) -> float:
        """Calculate the shortest distance from point (px,py) to segment (ax,ay)-(bx,by)."""
        dx, dy = bx - ax, by - ay
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq < 1e-12:
            return math.hypot(px - ax, py - ay)

        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
        proj_x = ax + t * dx
        proj_y = ay + t * dy
        return math.hypot(px - proj_x, py - proj_y)
