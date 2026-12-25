"""PCB generation engine.

Converts a CircuitSpec into internal board representation
with placed components, pads, and nets ready for routing.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from src.ai.schemas import (
    BoardSpec,
    CircuitSpec,
    ComponentSpec,
    DesignConstraints,
    NetSpec,
    PinRef,
)
from src.pcb import footprints
from src.pcb.components import ComponentDB
from src.utils.logger import get_logger

log = get_logger("pcb.generator")


# ---------------------------------------------------------------------------
# Internal board model (lightweight, framework-agnostic)
# ---------------------------------------------------------------------------

@dataclass
class Pad:
    net_name: str = ""
    x_mm: float = 0.0
    y_mm: float = 0.0
    width_mm: float = 1.0
    height_mm: float = 1.0
    drill_mm: float = 0.0  # 0 = SMD
    shape: str = "circle"   # circle, rect, oval, roundrect
    number: str = ""
    component_ref: str = ""
    # Pad orientation on the board in degrees (KiCad convention: positive is
    # counter-clockwise as displayed). width_mm/height_mm are in the pad's own
    # frame; use world_size() for board-axis extents.
    rotation_deg: float = 0.0

    def world_size(self) -> tuple[float, float]:
        """Board-axis (width, height) of the pad's bounding box."""
        a = self.rotation_deg % 180
        if a < 1e-6 or abs(a - 180) < 1e-6:
            return self.width_mm, self.height_mm
        if abs(a - 90) < 1e-6:
            return self.height_mm, self.width_mm
        r = math.radians(a)
        c, s = abs(math.cos(r)), abs(math.sin(r))
        return (self.width_mm * c + self.height_mm * s,
                self.width_mm * s + self.height_mm * c)


def rotate_local(x: float, y: float, rotation_deg: float) -> tuple[float, float]:
    """Rotate a footprint-local offset into board orientation.

    Coordinates are Y-down; positive angles turn counter-clockwise as displayed,
    the same as a KiCad footprint ``(at x y angle)``.
    """
    if not rotation_deg:
        return x, y
    r = math.radians(rotation_deg)
    c, s = math.cos(r), math.sin(r)
    return x * c + y * s, -x * s + y * c


def pad_edge_gap(a: Pad, b: Pad) -> float:
    """Approximate edge-to-edge distance between two pads (negative = overlap).

    Round pads use their radii; other shapes use their board-axis bounding boxes.
    """
    if a.shape == "circle" and b.shape == "circle":
        return math.hypot(a.x_mm - b.x_mm, a.y_mm - b.y_mm) - (a.width_mm + b.width_mm) / 2
    aw, ah = a.world_size()
    bw, bh = b.world_size()
    gx = abs(a.x_mm - b.x_mm) - (aw + bw) / 2
    gy = abs(a.y_mm - b.y_mm) - (ah + bh) / 2
    if gx > 0 and gy > 0:
        return math.hypot(gx, gy)
    return max(gx, gy)


def pad_local_offset(comp: "PlacedComponent", pad: Pad) -> tuple[float, float]:
    """Pad position relative to its footprint origin, in the unrotated footprint frame."""
    return rotate_local(pad.x_mm - comp.x_mm, pad.y_mm - comp.y_mm, -comp.rotation_deg)


@dataclass
class PlacedComponent:
    ref: str = ""
    value: str = ""
    footprint: str = ""
    x_mm: float = 0.0
    y_mm: float = 0.0
    rotation_deg: float = 0.0
    layer: str = "F.Cu"
    pads: list[Pad] = field(default_factory=list)


@dataclass
class TraceSegment:
    net_name: str = ""
    start_x: float = 0.0
    start_y: float = 0.0
    end_x: float = 0.0
    end_y: float = 0.0
    width_mm: float = 0.25
    layer: str = "F.Cu"
    is_ratsnest: bool = False  # True for unrouted guide lines


@dataclass
class Via:
    net_name: str = ""
    x_mm: float = 0.0
    y_mm: float = 0.0
    diameter_mm: float = 0.8
    drill_mm: float = 0.4


@dataclass
class BoardOutline:
    x_mm: float = 0.0
    y_mm: float = 0.0
    width_mm: float = 100.0
    height_mm: float = 100.0


@dataclass
class Board:
    """Internal board representation holding all physical PCB data."""
    outline: BoardOutline = field(default_factory=BoardOutline)
    layers: int = 2
    thickness_mm: float = 1.6
    components: list[PlacedComponent] = field(default_factory=list)
    traces: list[TraceSegment] = field(default_factory=list)
    vias: list[Via] = field(default_factory=list)
    constraints: DesignConstraints = field(default_factory=DesignConstraints)

    def unrouted_nets(self) -> list[str]:
        """Nets with two or more pads but no routed copper (only guide lines)."""
        routed = {t.net_name for t in self.traces if not t.is_ratsnest}
        return [n for n in self.get_net_names()
                if n not in routed and len(self.get_pads_for_net(n)) >= 2]

    def get_all_pads(self) -> list[Pad]:
        pads = []
        for comp in self.components:
            pads.extend(comp.pads)
        return pads

    def get_pads_for_net(self, net_name: str) -> list[Pad]:
        return [p for p in self.get_all_pads() if p.net_name == net_name]

    def get_net_names(self) -> list[str]:
        names: set[str] = set()
        for pad in self.get_all_pads():
            if pad.net_name:
                names.add(pad.net_name)
        return sorted(names)


# ---------------------------------------------------------------------------
# PCB Generator
# ---------------------------------------------------------------------------

class PCBGenerator:
    """Converts CircuitSpec → Board with placed components and pad-net assignments."""

    def __init__(self, spec: CircuitSpec):
        self.spec = spec
        self._footprint_cache: dict[tuple[str, str], str] = {}

    def generate(self) -> Board:
        """Build a Board from the circuit specification."""
        board = Board(
            layers=self.spec.board.layers,
            thickness_mm=self.spec.board.thickness_mm,
            constraints=self.spec.constraints,
        )

        # 1. Place components
        for comp_spec in self.spec.components:
            placed = self._place_component(comp_spec)
            board.components.append(placed)

        # 2. Auto-fit board outline to component positions
        self._fit_board_outline(board)

        # 3. Assign nets to pads
        self._assign_nets(board)

        # 4. Generate L-shaped routed traces
        self._generate_traces(board)

        log.info(
            "Board generated: %d components, %d pads, %d traces",
            len(board.components),
            len(board.get_all_pads()),
            len(board.traces),
        )
        return board

    def _fit_board_outline(self, board: Board) -> None:
        """Set board outline to encompass all pads with margin."""
        pads = board.get_all_pads()
        if not pads:
            board.outline = BoardOutline(
                width_mm=self.spec.board.width_mm,
                height_mm=self.spec.board.height_mm,
            )
            return

        margin = 5.0  # mm from outermost pad to board edge
        min_x = min(p.x_mm - p.width_mm / 2 for p in pads)
        max_x = max(p.x_mm + p.width_mm / 2 for p in pads)
        min_y = min(p.y_mm - p.height_mm / 2 for p in pads)
        max_y = max(p.y_mm + p.height_mm / 2 for p in pads)

        board.outline = BoardOutline(
            x_mm=min_x - margin,
            y_mm=min_y - margin,
            width_mm=(max_x - min_x) + 2 * margin,
            height_mm=(max_y - min_y) + 2 * margin,
        )

    # ------------------------------------------------------------------

    def _place_component(self, comp: ComponentSpec) -> PlacedComponent:
        """Create a PlacedComponent with pads from a ComponentSpec."""
        placed = PlacedComponent(
            ref=comp.ref,
            value=comp.value,
            footprint=self._resolve_footprint(comp),
            x_mm=comp.x_mm,
            y_mm=comp.y_mm,
            rotation_deg=comp.rotation_deg,
            layer=comp.layer.value,
        )

        # Generate pads from pins — auto-generate defaults if pins list is empty
        if not comp.pins:
            from src.ai.schemas import PinSpec
            comp.pins = [PinSpec(number="1", name="1"), PinSpec(number="2", name="2")]
            log.warning("Component '%s' has no pins — generated 2 default pins", comp.ref)

        # Local pad geometry: explicit footprint pads, then the built-in package
        # library, then generic through-hole pads as a last resort.
        local = self._footprint_pads(comp, placed.footprint)
        if local is None:
            log.warning(
                "No pad geometry for %s (package %r, footprint %r) — using generic "
                "through-hole pads", comp.ref, comp.package, placed.footprint,
            )
            local = _generic_tht_pads(comp)

        for pin_number, lx, ly, w, h, shape, drill in local:
            dx, dy = rotate_local(lx, ly, comp.rotation_deg)
            placed.pads.append(Pad(
                number=pin_number,
                component_ref=comp.ref,
                x_mm=comp.x_mm + dx,
                y_mm=comp.y_mm + dy,
                width_mm=w,
                height_mm=h,
                shape=shape,
                drill_mm=drill,
                rotation_deg=comp.rotation_deg,
            ))

        return placed

    @staticmethod
    def _footprint_pads(
        comp: ComponentSpec, footprint: str,
    ) -> list[tuple[str, float, float, float, float, str, float]] | None:
        """Pad geometry for *comp* as (pin number, x, y, w, h, shape, drill), local frame.

        Pins are matched to footprint pads by number when the numbers agree,
        otherwise by order (pin i -> pad i+1). Extra footprint pads that share a
        number with a pin (e.g. a SOT-223 tab) are kept as additional pads.
        """
        pins = comp.pins
        if comp.footprint and comp.footprint.pads:
            defs = [
                footprints.PadDef(p.number, p.x_mm, p.y_mm, p.width_mm, p.height_mm,
                                  p.shape.value, p.drill_mm)
                for p in comp.footprint.pads
            ]
            if len({d.number for d in defs}) < len(pins):
                defs = None
        else:
            defs = footprints.lookup(comp.package or "", footprint or "", len(pins))
        if not defs:
            return None

        pin_numbers = [p.number for p in pins]
        def_numbers = list(dict.fromkeys(d.number for d in defs))
        if set(pin_numbers) <= set(def_numbers):
            mapping = {n: n for n in def_numbers}
        else:
            mapping = {dn: pin_numbers[i] for i, dn in enumerate(def_numbers[: len(pins)])}
        return [
            (mapping[d.number], d.x_mm, d.y_mm, d.width_mm, d.height_mm, d.shape, d.drill_mm)
            for d in defs if d.number in mapping
        ]

    def _resolve_footprint(self, comp: ComponentSpec) -> str:
        """Resolve the most useful KiCad footprint identifier for export."""
        if comp.footprint:
            name = comp.footprint.name.strip()
            library = comp.footprint.library.strip()
            if library and ":" not in name:
                return f"{library}:{name}"
            if name:
                return name

        package = (comp.package or "").strip()
        if ":" in package:
            return package
        if not package:
            return comp.ref

        category = comp.category.value
        cache_key = (category, package)
        if cache_key in self._footprint_cache:
            return self._footprint_cache[cache_key]

        resolved = package
        try:
            with ComponentDB() as db:
                db_footprint = db.get_footprint(category, package).strip()
                if db_footprint:
                    resolved = db_footprint
        except Exception:
            log.debug(
                "Footprint lookup failed for %s (%s / %s)",
                comp.ref,
                category,
                package,
                exc_info=True,
            )

        self._footprint_cache[cache_key] = resolved
        return resolved

    def _assign_nets(self, board: Board) -> None:
        """Assign net names to pads based on the netlist."""
        # Build lookup: (ref, pin_number) -> Pad
        pad_map: dict[tuple[str, str], Pad] = {}
        for comp in board.components:
            for pad in comp.pads:
                pad_map[(comp.ref, pad.number)] = pad

        # Secondary lookup: (ref, name_lower) -> pin_number from spec
        pin_name_map: dict[tuple[str, str], str] = {}
        for comp_spec in self.spec.components:
            for pin in comp_spec.pins:
                if pin.name:
                    pin_name_map[(comp_spec.ref, pin.name.lower())] = pin.number
                pin_name_map[(comp_spec.ref, pin.number.lower())] = pin.number

        matched = 0
        failed = 0
        for net in self.spec.nets:
            for pin_ref in net.connections:
                key = (pin_ref.ref, pin_ref.pin)
                pad = pad_map.get(key)
                if not pad:
                    # Fallback: resolve pin name → number
                    resolved = pin_name_map.get((pin_ref.ref, pin_ref.pin.lower()))
                    if resolved:
                        pad = pad_map.get((pin_ref.ref, resolved))
                if not pad:
                    # Last resort: first unassigned pad on this component
                    for p in board.get_all_pads():
                        if p.component_ref == pin_ref.ref and not p.net_name:
                            pad = p
                            break
                if pad:
                    pad.net_name = net.name
                    matched += 1
                else:
                    failed += 1
                    avail = [k[1] for k in pad_map if k[0] == pin_ref.ref]
                    log.warning(
                        "Net '%s': no pad for %s pin %s (available: %s)",
                        net.name, pin_ref.ref, pin_ref.pin, avail,
                    )

        # Pads sharing a number are one electrical pin (e.g. a SOT-223 tab and
        # pin 2); the lookup above reached only one of them, so copy its net.
        for comp in board.components:
            by_number: dict[str, str] = {p.number: p.net_name for p in comp.pads if p.net_name}
            for pad in comp.pads:
                if not pad.net_name and pad.number in by_number:
                    pad.net_name = by_number[pad.number]
        log.info("Net assignment: %d matched, %d failed", matched, failed)

    def _generate_traces(self, board: Board) -> None:
        """Create L-shaped routed traces between pads of the same net."""
        _POWER_NETS = {"VCC", "VDD", "GND", "VSS", "5V", "3V3", "3.3V", "12V",
                       "+5V", "+3.3V", "+12V", "VIN", "V+", "V-", "VOUT"}

        for net_name in board.get_net_names():
            pads = board.get_pads_for_net(net_name)
            if len(pads) < 2:
                continue

            is_power = net_name.upper() in _POWER_NETS
            tw = 0.5 if is_power else board.constraints.trace_width_mm

            # Chain: connect each pad to the next with L-shaped trace
            for i in range(len(pads) - 1):
                ax, ay = pads[i].x_mm, pads[i].y_mm
                bx, by = pads[i + 1].x_mm, pads[i + 1].y_mm

                # L-shaped: horizontal from A, then vertical to B
                # Use the midpoint X or corner at (bx, ay)
                if abs(bx - ax) < 0.01 or abs(by - ay) < 0.01:
                    # Pads are aligned — single straight ratsnest line
                    board.traces.append(TraceSegment(
                        net_name=net_name, start_x=ax, start_y=ay,
                        end_x=bx, end_y=by, width_mm=tw,
                        layer="F.Cu", is_ratsnest=True,
                    ))
                else:
                    # Two-segment L-shape ratsnest: A→corner→B
                    corner_x, corner_y = bx, ay
                    board.traces.append(TraceSegment(
                        net_name=net_name, start_x=ax, start_y=ay,
                        end_x=corner_x, end_y=corner_y, width_mm=tw,
                        layer="F.Cu", is_ratsnest=True,
                    ))
                    board.traces.append(TraceSegment(
                        net_name=net_name, start_x=corner_x, start_y=corner_y,
                        end_x=bx, end_y=by, width_mm=tw,
                        layer="F.Cu", is_ratsnest=True,
                    ))


def _generic_tht_pads(
    comp: ComponentSpec,
) -> list[tuple[str, float, float, float, float, str, float]]:
    """Fallback pads when the package is unknown: 1.6 mm round through-hole pads.

    Up to 3 pins sit in a row at 5.08 mm pitch; more pins form two rows 7.62 mm
    apart at 2.54 mm pitch (pin 1 top-left, counter-clockwise numbering).
    """
    pins = comp.pins
    n = len(pins)
    pads = []
    if n <= 3:
        for i, pin in enumerate(pins):
            pads.append((pin.number, (i - (n - 1) / 2) * 5.08, 0.0, 1.6, 1.6, "circle", 0.8))
        return pads
    half = n // 2
    for i, pin in enumerate(pins):
        if i < half:
            x, y = -3.81, (i - (half - 1) / 2) * 2.54
        else:
            j = i - half
            x, y = 3.81, ((half - 1) / 2 - j) * 2.54
        pads.append((pin.number, x, y, 1.6, 1.6, "circle", 0.8))
    return pads


def component_extent(comp: ComponentSpec, margin_mm: float = 0.25) -> tuple[float, float, float, float]:
    """Local (min_x, min_y, max_x, max_y) of a component's pads plus a courtyard margin.

    Uses the same pad geometry as the generator (explicit pads, the built-in
    package library or the generic fallback) and the component's rotation, in
    footprint-origin coordinates. Used to place components without overlap.
    """
    pins = comp.pins or []
    if not pins:
        return (-1.5, -1.0, 1.5, 1.0)
    fp_name = comp.footprint.name if comp.footprint else ""
    local = PCBGenerator._footprint_pads(comp, fp_name) or _generic_tht_pads(comp)
    xs0, ys0, xs1, ys1 = [], [], [], []
    for _, lx, ly, w, h, _, _ in local:
        x, y = rotate_local(lx, ly, comp.rotation_deg)
        pw, ph = Pad(width_mm=w, height_mm=h, rotation_deg=comp.rotation_deg).world_size()
        xs0.append(x - pw / 2)
        xs1.append(x + pw / 2)
        ys0.append(y - ph / 2)
        ys1.append(y + ph / 2)
    return (min(xs0) - margin_mm, min(ys0) - margin_mm,
            max(xs1) + margin_mm, max(ys1) + margin_mm)


def placed_extent(comp: PlacedComponent, margin_mm: float = 0.25) -> tuple[float, float, float, float]:
    """Board (min_x, min_y, max_x, max_y) of a placed component's pads plus a margin."""
    if not comp.pads:
        return (comp.x_mm - 1.5, comp.y_mm - 1.0, comp.x_mm + 1.5, comp.y_mm + 1.0)
    boxes = []
    for pad in comp.pads:
        w, h = pad.world_size()
        boxes.append((pad.x_mm - w / 2, pad.y_mm - h / 2, pad.x_mm + w / 2, pad.y_mm + h / 2))
    return (min(b[0] for b in boxes) - margin_mm, min(b[1] for b in boxes) - margin_mm,
            max(b[2] for b in boxes) + margin_mm, max(b[3] for b in boxes) + margin_mm)
