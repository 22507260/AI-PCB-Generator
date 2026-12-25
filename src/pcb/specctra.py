"""Specctra DSN export and SES import for the Freerouting auto-router.

The DSN follows the dialect KiCad writes: micrometre units, Y pointing up
(board Y is negated), one image per component with padstacks for every pad
shape, net classes with their own trace width, and a via definition.
"""

from __future__ import annotations

import math
import re

from src.pcb.generator import Board, Pad, PlacedComponent, TraceSegment, Via, pad_local_offset

_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.+@]+$")


def _q(token: str) -> str:
    """Quote a token unless it is a plain word."""
    return token if _SAFE_TOKEN.match(token) else '"' + token.replace('"', "'") + '"'


def _um(mm: float) -> str:
    return f"{mm * 1000:.1f}".rstrip("0").rstrip(".")


def _signal_layers(board: Board) -> list[str]:
    if board.layers <= 1:
        return ["F.Cu"]
    inner = [f"In{i}.Cu" for i in range(1, board.layers - 1)]
    return ["F.Cu", *inner, "B.Cu"]


def _padstack(pad: Pad, comp: PlacedComponent, layers: list[str]) -> tuple[str, str]:
    """(name, definition) of the padstack for one pad, in footprint orientation."""
    on = layers if pad.drill_mm > 0 else ["B.Cu" if comp.layer == "B.Cu" else "F.Cu"]
    w, h = pad.width_mm, pad.height_mm
    if pad.shape == "circle":
        shapes = [f"(shape (circle {layer} {_um(w)}))" for layer in on]
        kind = f"Round_{_um(w)}"
    elif pad.shape == "oval" and abs(w - h) > 1e-9:
        r = min(w, h)
        dx, dy = (max(w - h, 0) / 2, max(h - w, 0) / 2)
        shapes = [f"(shape (path {layer} {_um(r)} {_um(-dx)} {_um(-dy)} {_um(dx)} {_um(dy)}))"
                  for layer in on]
        kind = f"Oval_{_um(w)}x{_um(h)}"
    else:
        shapes = [f"(shape (rect {layer} {_um(-w / 2)} {_um(-h / 2)} {_um(w / 2)} {_um(h / 2)}))"
                  for layer in on]
        kind = f"Rect_{_um(w)}x{_um(h)}"
    where = "A" if pad.drill_mm > 0 else ("B" if on == ["B.Cu"] else "T")
    name = f"{kind}_{where}_um"
    return name, f"    (padstack {_q(name)} {' '.join(shapes)} (attach off))"


def _pin_ids(comp: PlacedComponent) -> list[str]:
    """Unique Specctra pin ids; repeated pad numbers get KiCad's '@n' suffix."""
    seen: dict[str, int] = {}
    ids = []
    for pad in comp.pads:
        n = seen.get(pad.number, 0)
        ids.append(pad.number if n == 0 else f"{pad.number}@{n}")
        seen[pad.number] = n + 1
    return ids


def _net_widths(board: Board) -> dict[str, float]:
    """Trace width per net, from the generator's guide lines (power nets are wider)."""
    widths: dict[str, float] = {}
    for t in board.traces:
        if t.net_name:
            widths[t.net_name] = max(widths.get(t.net_name, 0.0), t.width_mm)
    return widths


def export_dsn(board: Board) -> str:
    """Write *board* as a Specctra DSN design."""
    o = board.outline
    c = board.constraints
    layers = _signal_layers(board)
    via_name = f"Via[0-{len(layers) - 1}]_{_um(c.via_diameter_mm)}:{_um(c.via_drill_mm)}_um"

    lines = [
        "(pcb board",
        '  (parser (string_quote ") (space_in_quoted_tokens on) '
        '(host_cad "AI PCB Generator") (host_version "1"))',
        "  (resolution um 10)",
        "  (unit um)",
        "  (structure",
    ]
    for i, layer in enumerate(layers):
        lines.append(f"    (layer {layer} (type signal) (property (index {i})))")
    x0, x1 = o.x_mm, o.x_mm + o.width_mm
    y0, y1 = -o.y_mm, -(o.y_mm + o.height_mm)
    lines.append(
        f"    (boundary (path pcb 0 {_um(x0)} {_um(y0)} {_um(x1)} {_um(y0)} "
        f"{_um(x1)} {_um(y1)} {_um(x0)} {_um(y1)} {_um(x0)} {_um(y0)}))"
    )
    lines.append(f"    (via {_q(via_name)})")
    lines.append(f"    (rule (width {_um(c.trace_width_mm)}) (clearance {_um(c.clearance_mm)}))")
    lines.append("  )")

    # Placement: one image per component (geometry can differ per instance)
    lines.append("  (placement")
    for comp in board.components:
        side = "back" if comp.layer == "B.Cu" else "front"
        lines.append(f"    (component {_q(comp.ref + '_img')}")
        lines.append(
            f"      (place {_q(comp.ref)} {_um(comp.x_mm)} {_um(-comp.y_mm)} {side} "
            f"{comp.rotation_deg % 360:g})"
        )
        lines.append("    )")
    lines.append("  )")

    padstacks: dict[str, str] = {}
    lines.append("  (library")
    for comp in board.components:
        lines.append(f"    (image {_q(comp.ref + '_img')}")
        for pad, pin_id in zip(comp.pads, _pin_ids(comp)):
            name, definition = _padstack(pad, comp, layers)
            padstacks.setdefault(name, definition)
            lx, ly = pad_local_offset(comp, pad)
            lines.append(f"      (pin {_q(name)} {_q(pin_id)} {_um(lx)} {_um(-ly)})")
        lines.append("    )")
    lines.extend(padstacks.values())
    lines.append(
        f"    (padstack {_q(via_name)} "
        + " ".join(f"(shape (circle {layer} {_um(c.via_diameter_mm)}))" for layer in layers)
        + " (attach off))"
    )
    lines.append("  )")

    # Network: nets and one class per trace width
    widths = _net_widths(board)
    classes: dict[float, list[str]] = {}
    lines.append("  (network")
    for net in board.get_net_names():
        refs = []
        for comp in board.components:
            for pad, pin_id in zip(comp.pads, _pin_ids(comp)):
                if pad.net_name == net:
                    refs.append(f"{_q(comp.ref)}-{_q(pin_id)}")
        if len(refs) < 2:
            continue
        lines.append(f"    (net {_q(net)} (pins {' '.join(refs)}))")
        classes.setdefault(widths.get(net, c.trace_width_mm), []).append(net)
    for i, (width, nets) in enumerate(sorted(classes.items())):
        lines.append(
            f"    (class {'default' if i == 0 else f'w{_um(width)}'} "
            + " ".join(_q(n) for n in nets)
            + f" (circuit (use_via {_q(via_name)})) "
            f"(rule (width {_um(width)}) (clearance {_um(c.clearance_mm)})))"
        )
    lines.append("  )")
    lines.append("  (wiring)")
    lines.append(")")
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------
# SES import
# ----------------------------------------------------------------------

def _parse_sexpr(text: str):
    """Minimal S-expression reader: nested lists of string tokens."""
    tokens = re.findall(r'"[^"]*"|\(|\)|[^\s()"]+', text)
    stack: list[list] = [[]]
    for tok in tokens:
        if tok == "(":
            stack.append([])
        elif tok == ")":
            if len(stack) > 1:
                done = stack.pop()
                stack[-1].append(done)
        else:
            stack[-1].append(tok[1:-1] if tok.startswith('"') else tok)
    return stack[0]


def _find(node, key: str):
    """Depth-first search for lists starting with *key*."""
    if isinstance(node, list):
        if node and node[0] == key:
            yield node
        for child in node:
            if isinstance(child, list):
                yield from _find(child, key)


_UNIT_MM = {"um": 1e-3, "mm": 1.0, "mil": 0.0254, "inch": 25.4, "cm": 10.0}


def import_ses(text: str, board: Board) -> tuple[list[TraceSegment], list[Via]]:
    """Read routed wires and vias from a Freerouting SES session.

    Coordinates are scaled by the routes' (resolution UNIT N) and converted
    back to Y-down board millimetres; each wire keeps its net name.
    """
    tree = _parse_sexpr(text)
    routes = next(_find(tree, "routes"), None)
    if routes is None:
        return [], []
    scale = 1e-3 / 10  # default: (resolution um 10)
    res = next((n for n in routes if isinstance(n, list) and n and n[0] == "resolution"), None)
    if res and len(res) >= 3:
        scale = _UNIT_MM.get(res[1].lower(), 1e-3) / float(res[2])

    traces: list[TraceSegment] = []
    vias: list[Via] = []
    for net in _find(routes, "net"):
        if len(net) < 2 or isinstance(net[1], list):
            continue
        name = net[1]
        for wire in (n for n in net if isinstance(n, list) and n and n[0] == "wire"):
            path = next((n for n in wire if isinstance(n, list) and n and n[0] == "path"), None)
            if not path or len(path) < 7:
                continue
            layer, width = path[1], float(path[2]) * scale
            coords = [float(v) * scale for v in path[3:] if not isinstance(v, list)]
            points = list(zip(coords[0::2], coords[1::2]))
            for (xa, ya), (xb, yb) in zip(points, points[1:]):
                traces.append(TraceSegment(
                    net_name=name, start_x=xa, start_y=-ya, end_x=xb, end_y=-yb,
                    width_mm=width, layer=layer,
                ))
        for via in (n for n in net if isinstance(n, list) and n and n[0] == "via"):
            if len(via) >= 4:
                vias.append(Via(
                    net_name=name, x_mm=float(via[2]) * scale, y_mm=-float(via[3]) * scale,
                    diameter_mm=board.constraints.via_diameter_mm,
                    drill_mm=board.constraints.via_drill_mm,
                ))
    return traces, vias


def unconnected_pad_pairs(board: Board) -> list[tuple[Pad, Pad]]:
    """For each net, pairs of pads that the routed copper does not connect.

    Pads, segment endpoints and vias are joined when they touch; one guide pair
    is returned per extra connected group (nearest pads between groups).
    """
    pairs: list[tuple[Pad, Pad]] = []
    for net in board.get_net_names():
        pads = board.get_pads_for_net(net)
        if len(pads) < 2:
            continue
        segs = [t for t in board.traces if t.net_name == net and not t.is_ratsnest]
        vias = [v for v in board.vias if v.net_name == net]
        items = len(pads) + len(segs) + len(vias)
        parent = list(range(items))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(a: int, b: int) -> None:
            parent[find(a)] = find(b)

        def seg_touches_point(s: TraceSegment, x: float, y: float, reach: float) -> bool:
            dx, dy = s.end_x - s.start_x, s.end_y - s.start_y
            length_sq = dx * dx + dy * dy
            t = 0.0 if length_sq == 0 else max(0.0, min(1.0, ((x - s.start_x) * dx + (y - s.start_y) * dy) / length_sq))
            return math.hypot(x - (s.start_x + t * dx), y - (s.start_y + t * dy)) <= reach

        for si, s in enumerate(segs, start=len(pads)):
            for pi, p in enumerate(pads):
                w, h = p.world_size()
                for x, y in ((s.start_x, s.start_y), (s.end_x, s.end_y)):
                    if abs(x - p.x_mm) <= w / 2 + 1e-3 and abs(y - p.y_mm) <= h / 2 + 1e-3:
                        union(si, pi)
            for sj, other in enumerate(segs[si - len(pads) + 1:], start=si + 1):
                if other.layer != s.layer:
                    continue
                if any(seg_touches_point(s, x, y, s.width_mm / 2 + 1e-3)
                       for x, y in ((other.start_x, other.start_y), (other.end_x, other.end_y))) or \
                   any(seg_touches_point(other, x, y, other.width_mm / 2 + 1e-3)
                       for x, y in ((s.start_x, s.start_y), (s.end_x, s.end_y))):
                    union(si, sj)
            for vi, v in enumerate(vias, start=len(pads) + len(segs)):
                if seg_touches_point(s, v.x_mm, v.y_mm, v.diameter_mm / 2):
                    union(si, vi)

        groups: dict[int, list[Pad]] = {}
        for pi, p in enumerate(pads):
            groups.setdefault(find(pi), []).append(p)
        if len(groups) < 2:
            continue
        group_list = list(groups.values())
        joined = group_list[0]
        for group in group_list[1:]:
            a, b = min(((a, b) for a in joined for b in group),
                       key=lambda ab: math.hypot(ab[0].x_mm - ab[1].x_mm, ab[0].y_mm - ab[1].y_mm))
            pairs.append((a, b))
            joined = joined + group
    return pairs
