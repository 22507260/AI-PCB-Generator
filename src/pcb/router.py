"""Freerouting integration and internal A* maze router for PCB trace routing.

Exports board data to Specctra DSN format, invokes Freerouting CLI,
and imports the routed SES result back into the Board model.
When Freerouting is not available, falls back to an internal grid-based
A* maze router.
"""

from __future__ import annotations

import heapq
import math
import subprocess
import tempfile
from pathlib import Path

from src.pcb.generator import Board, TraceSegment, Via
from src.config import get_settings
from src.vendor import find_freerouting_jar
from src.utils.logger import get_logger

log = get_logger("pcb.router")


class RoutingError(Exception):
    """Raised when auto-routing fails."""


class FreeroutingRouter:
    """Manages the Freerouting auto-router lifecycle."""

    def __init__(self, board: Board, jar_path: str | None = None):
        self.board = board
        self._jar = jar_path or find_freerouting_jar() or ""

    def route(self, timeout_seconds: int = 300) -> Board:
        """Run Freerouting and return the board with routed traces.

        Falls back to internal A* maze router if Freerouting is unavailable
        or if the Freerouting run/import fails.
        """
        if not self._jar or not Path(self._jar).exists():
            log.warning(
                "Freerouting JAR not found at '%s'. Using internal A* router.",
                self._jar,
            )
            return _maze_route(self.board)

        # Check Java availability
        if not self._java_available():
            log.warning("Java runtime not found. Using internal A* router.")
            return _maze_route(self.board)

        with tempfile.TemporaryDirectory(prefix="aipcb_") as tmpdir:
            dsn_path = Path(tmpdir) / "board.dsn"
            ses_path = Path(tmpdir) / "board.ses"

            try:
                self._export_dsn(dsn_path)
                self._run_freerouting(dsn_path, ses_path, timeout_seconds)

                if ses_path.exists():
                    self._import_ses(ses_path)
                    log.info("Auto-routing completed successfully.")
                    return self.board

                log.warning(
                    "Freerouting did not produce SES output. Falling back to internal A* router."
                )
            except Exception as exc:
                log.warning(
                    "Freerouting failed (%s). Falling back to internal A* router.",
                    exc,
                )
                log.debug("Freerouting failure details", exc_info=True)

        return _maze_route(self.board)

    # ------------------------------------------------------------------
    # DSN Export
    # ------------------------------------------------------------------

    def _export_dsn(self, path: Path) -> None:
        """Write the board in Specctra DSN format."""
        b = self.board
        o = b.outline
        lines: list[str] = []

        lines.append("(pcb board.dsn")
        lines.append("  (parser (string_quote \") (host_cad KiCad) (host_version ai-pcb))")
        lines.append(f"  (resolution mm 1000)")
        lines.append(f"  (unit mm)")

        # Structure
        lines.append("  (structure")
        for layer_idx in range(b.layers):
            name = f"F.Cu" if layer_idx == 0 else (f"B.Cu" if layer_idx == b.layers - 1 else f"In{layer_idx}.Cu")
            lines.append(f'    (layer "{name}" (type signal))')
        lines.append(f"    (boundary (rect pcb {o.x_mm} {o.y_mm} {o.x_mm + o.width_mm} {o.y_mm + o.height_mm}))")
        lines.append(f"    (rule (width {b.constraints.trace_width_mm}) (clearance {b.constraints.clearance_mm}))")
        lines.append("  )")

        # Placement
        lines.append("  (placement")
        for comp in b.components:
            lines.append(f'    (component "{comp.footprint}"')
            lines.append(f'      (place "{comp.ref}" {comp.x_mm} {comp.y_mm} {comp.layer} {comp.rotation_deg})')
            lines.append("    )")
        lines.append("  )")

        # Library (simplified)
        lines.append("  (library")
        for comp in b.components:
            lines.append(f'    (image "{comp.footprint}"')
            for pad in comp.pads:
                lines.append(
                    f'      (pin round_pad "{pad.number}" {pad.x_mm - comp.x_mm} {pad.y_mm - comp.y_mm})'
                )
            lines.append("    )")
        lines.append("  )")

        # Network
        lines.append("  (network")
        net_names = b.get_net_names()
        for net_name in net_names:
            pads = b.get_pads_for_net(net_name)
            pins_str = " ".join(f'"{p.component_ref}"-"{p.number}"' for p in pads)
            lines.append(f'    (net "{net_name}" (pins {pins_str}))')
        lines.append("  )")

        lines.append(")")

        path.write_text("\n".join(lines), encoding="utf-8")
        log.debug("Exported DSN to %s", path)

    # ------------------------------------------------------------------
    # Run Freerouting
    # ------------------------------------------------------------------

    def _run_freerouting(self, dsn: Path, ses: Path, timeout: int) -> None:
        """Invoke Freerouting CLI as a subprocess."""
        cmd = ["java", "-jar", self._jar, "-de", str(dsn), "-do", str(ses)]
        log.info("Running Freerouting: %s", " ".join(cmd))

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if result.returncode != 0:
                log.error("Freerouting stderr: %s", result.stderr)
                raise RoutingError(f"Freerouting exited with code {result.returncode}")
        except subprocess.TimeoutExpired:
            raise RoutingError(f"Freerouting timed out after {timeout}s")
        except FileNotFoundError:
            raise RoutingError("Java executable not found. Install Java 11+.")

    # ------------------------------------------------------------------
    # SES Import
    # ------------------------------------------------------------------

    def _import_ses(self, path: Path) -> None:
        """Parse Specctra SES file and update board traces.

        SES parsing is simplified — handles basic wiring structures.
        """
        content = path.read_text(encoding="utf-8")

        # Clear ratsnest traces (they'll be replaced by routed traces)
        self.board.traces.clear()

        # Basic SES wire extraction
        # Full parser would use a proper S-expression parser;
        # this handles the common `(wire (path …))` pattern.
        import re

        wire_pattern = re.compile(
            r'\(wire\s+\(path\s+"?([^")\s]+)"?\s+([\d.]+)\s+'
            r'([\d.\s-]+)\)',
            re.DOTALL,
        )
        for match in wire_pattern.finditer(content):
            layer = match.group(1)
            width = float(match.group(2))
            coords = match.group(3).strip().split()

            # Coordinates come in pairs (x y x y …)
            points = []
            for i in range(0, len(coords) - 1, 2):
                try:
                    points.append((float(coords[i]), float(coords[i + 1])))
                except (ValueError, IndexError):
                    continue

            for i in range(len(points) - 1):
                self.board.traces.append(TraceSegment(
                    start_x=points[i][0],
                    start_y=points[i][1],
                    end_x=points[i + 1][0],
                    end_y=points[i + 1][1],
                    width_mm=width,
                    layer=layer,
                ))

        # Extract vias
        via_pattern = re.compile(
            r'\(via\s+"?[^")\s]+"?\s+([\d.]+)\s+([\d.]+)',
        )
        for match in via_pattern.finditer(content):
            self.board.vias.append(Via(
                x_mm=float(match.group(1)),
                y_mm=float(match.group(2)),
                diameter_mm=self.board.constraints.via_diameter_mm,
                drill_mm=self.board.constraints.via_drill_mm,
            ))

        log.info(
            "Imported %d trace segments and %d vias from SES.",
            len(self.board.traces),
            len(self.board.vias),
        )

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    @staticmethod
    def _java_available() -> bool:
        try:
            result = subprocess.run(
                ["java", "-version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            return result.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False


# ======================================================================
# Internal A* Maze Router (fallback when Freerouting is unavailable)
# ======================================================================

def _maze_route(board: Board) -> Board:
    """Route all nets on one copper layer with an A* grid router.

    Each grid cell records which nets' copper (pads and routed traces, grown
    by clearance and half a trace width) covers it. A cell is blocked for a
    net only if another net covers it, so routes can always leave and enter
    their own pads. Connections that cannot be routed are left as unrouted
    guide lines (``is_ratsnest=True``) and logged, never drawn as copper.
    """
    o = board.outline
    clearance = board.constraints.clearance_mm
    default_w = board.constraints.trace_width_mm

    # Keep each net's width (power nets are generated wider than signal nets).
    net_width: dict[str, float] = {}
    for t in board.traces:
        if t.net_name:
            net_width[t.net_name] = max(net_width.get(t.net_name, 0.0), t.width_mm)

    # Widest trace any net will use: keep-outs must clear it, not just the default.
    max_w = max([default_w, *net_width.values()])

    grid_step = max(min(default_w, clearance), 0.1)
    cols = max(1, int(math.ceil(o.width_mm / grid_step)) + 1)
    rows = max(1, int(math.ceil(o.height_mm / grid_step)) + 1)
    MAX_CELLS = 500_000
    if cols * rows > MAX_CELLS:
        grid_step *= math.sqrt(cols * rows / MAX_CELLS)
        cols = max(1, int(math.ceil(o.width_mm / grid_step)) + 1)
        rows = max(1, int(math.ceil(o.height_mm / grid_step)) + 1)
    log.info("A* router: grid %d×%d (step=%.3fmm)", cols, rows, grid_step)

    def to_grid(x_mm: float, y_mm: float) -> tuple[int, int]:
        gc = int(round((x_mm - o.x_mm) / grid_step))
        gr = int(round((y_mm - o.y_mm) / grid_step))
        return (max(0, min(gc, cols - 1)), max(0, min(gr, rows - 1)))

    def to_mm(cell: tuple[int, int]) -> tuple[float, float]:
        return (o.x_mm + cell[0] * grid_step, o.y_mm + cell[1] * grid_step)

    # cell -> nets whose copper keeps other nets' trace centrelines out of it
    owners: dict[tuple[int, int], set[str]] = {}

    def claim_box(owner: str, cx: float, cy: float, half_w: float, half_h: float) -> None:
        c0, r0 = to_grid(cx - half_w, cy - half_h)
        c1, r1 = to_grid(cx + half_w, cy + half_h)
        for gc in range(c0, c1 + 1):
            for gr in range(r0, r1 + 1):
                x, y = to_mm((gc, gr))
                if abs(x - cx) <= half_w + 1e-9 and abs(y - cy) <= half_h + 1e-9:
                    owners.setdefault((gc, gr), set()).add(owner)

    def claim_segment(owner: str, x1: float, y1: float, x2: float, y2: float, keep: float) -> None:
        c0, r0 = to_grid(min(x1, x2) - keep, min(y1, y2) - keep)
        c1, r1 = to_grid(max(x1, x2) + keep, max(y1, y2) + keep)
        for gc in range(c0, c1 + 1):
            for gr in range(r0, r1 + 1):
                x, y = to_mm((gc, gr))
                if _point_segment_distance(x, y, x1, y1, x2, y2) <= keep + 1e-9:
                    owners.setdefault((gc, gr), set()).add(owner)

    def blocked_for(net: str):
        def is_blocked(cell: tuple[int, int]) -> bool:
            nets = owners.get(cell)
            return bool(nets) and any(n != net for n in nets)
        return is_blocked

    # Pads: another net's trace centreline must stay clearance + half its width
    # away from the pad edge. Unconnected pads get a unique owner.
    for comp in board.components:
        for i, pad in enumerate(comp.pads):
            owner = pad.net_name or f"\0{comp.ref}:{pad.number}:{i}"
            pw, ph = pad.world_size()
            keep = clearance + max_w / 2
            claim_box(owner, pad.x_mm, pad.y_mm, pw / 2 + keep, ph / 2 + keep)

    routed: list[TraceSegment] = []
    unrouted = 0
    for net_name in board.get_net_names():
        pads = board.get_pads_for_net(net_name)
        if len(pads) < 2:
            continue
        width = net_width.get(net_name, default_w)
        layer = "F.Cu"
        is_blocked = blocked_for(net_name)

        # Connect pads one by one to the nearest pad already in the tree.
        tree = [pads[0]]
        remaining = pads[1:]
        while remaining:
            target = min(remaining, key=lambda p: min(
                math.hypot(p.x_mm - q.x_mm, p.y_mm - q.y_mm) for q in tree))
            source = min(tree, key=lambda q: math.hypot(target.x_mm - q.x_mm, target.y_mm - q.y_mm))
            remaining.remove(target)
            tree.append(target)

            path = _astar(to_grid(source.x_mm, source.y_mm), to_grid(target.x_mm, target.y_mm),
                          is_blocked, cols, rows)
            if len(path) >= 2:
                points = [(source.x_mm, source.y_mm)] + [to_mm(c) for c in path[1:-1]] \
                    + [(target.x_mm, target.y_mm)]
                for (x1, y1), (x2, y2) in zip(points, points[1:]):
                    if abs(x1 - x2) < 1e-9 and abs(y1 - y2) < 1e-9:
                        continue
                    routed.append(TraceSegment(
                        net_name=net_name, start_x=x1, start_y=y1, end_x=x2, end_y=y2,
                        width_mm=width, layer=layer,
                    ))
                    # Keep other nets' centrelines clearance + both half-widths away.
                    claim_segment(net_name, x1, y1, x2, y2, width / 2 + clearance + max_w / 2)
            elif path:  # source and target share a grid cell
                routed.append(TraceSegment(
                    net_name=net_name, start_x=source.x_mm, start_y=source.y_mm,
                    end_x=target.x_mm, end_y=target.y_mm, width_mm=width, layer=layer,
                ))
            else:
                unrouted += 1
                log.warning(
                    "A* router: no path for net %s (%s:%s → %s:%s); left unrouted.",
                    net_name, source.component_ref, source.number,
                    target.component_ref, target.number,
                )
                routed.append(TraceSegment(
                    net_name=net_name, start_x=source.x_mm, start_y=source.y_mm,
                    end_x=target.x_mm, end_y=target.y_mm, width_mm=width, layer=layer,
                    is_ratsnest=True,
                ))

    board.traces = routed
    log.info(
        "A* router complete: %d trace segments, %d unrouted connection(s).",
        sum(not t.is_ratsnest for t in routed), unrouted,
    )
    return board


def _point_segment_distance(px: float, py: float,
                            x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq == 0:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / length_sq))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _astar(
    start: tuple[int, int],
    goal: tuple[int, int],
    is_blocked,
    cols: int,
    rows: int,
) -> list[tuple[int, int]]:
    """A* pathfinding on a 2D grid.

    *is_blocked* is a predicate on (col, row) cells. Returns the simplified
    list of cells from start to goal, or an empty list if no path exists.
    Uses 8-directional movement; diagonal moves may not cut blocked corners.
    """
    if start == goal:
        return [start]

    def h(c: tuple[int, int]) -> float:
        dx, dy = abs(c[0] - goal[0]), abs(c[1] - goal[1])
        return max(dx, dy) + (math.sqrt(2) - 1) * min(dx, dy)

    open_set: list[tuple[float, int, tuple[int, int]]] = []
    counter = 0
    heapq.heappush(open_set, (h(start), counter, start))
    came_from: dict[tuple[int, int], tuple[int, int]] = {}
    g_score: dict[tuple[int, int], float] = {start: 0.0}
    closed: set[tuple[int, int]] = set()

    SQRT2 = math.sqrt(2)
    _DIRS = [
        (1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
        (1, 1, SQRT2), (-1, 1, SQRT2), (1, -1, SQRT2), (-1, -1, SQRT2),
    ]

    while open_set:
        _, _, current = heapq.heappop(open_set)
        if current in closed:
            continue
        if current == goal:
            path = [current]
            while current in came_from:
                current = came_from[current]
                path.append(current)
            path.reverse()
            return _simplify_path(path)
        closed.add(current)

        for dc, dr, cost in _DIRS:
            neighbor = (current[0] + dc, current[1] + dr)
            if not (0 <= neighbor[0] < cols and 0 <= neighbor[1] < rows):
                continue
            if neighbor in closed or is_blocked(neighbor):
                continue
            if dc and dr and (is_blocked((current[0] + dc, current[1]))
                              or is_blocked((current[0], current[1] + dr))):
                continue
            tentative_g = g_score[current] + cost
            if tentative_g < g_score.get(neighbor, float("inf")):
                came_from[neighbor] = current
                g_score[neighbor] = tentative_g
                counter += 1
                heapq.heappush(open_set, (tentative_g + h(neighbor), counter, neighbor))

    return []  # No path found


def _simplify_path(path: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Remove collinear intermediate points to reduce trace segments."""
    if len(path) <= 2:
        return path
    result = [path[0]]
    for i in range(1, len(path) - 1):
        # Check if direction changes
        dx1 = path[i][0] - path[i - 1][0]
        dy1 = path[i][1] - path[i - 1][1]
        dx2 = path[i + 1][0] - path[i][0]
        dy2 = path[i + 1][1] - path[i][1]
        if (dx1, dy1) != (dx2, dy2):
            result.append(path[i])
    result.append(path[-1])
    return result
