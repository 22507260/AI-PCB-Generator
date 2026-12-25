"""Convert a CircuitSpec into a SPICE netlist (.cir) string."""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.simulation.value_parser import parse_value
from src.simulation.results import AnalysisConfig

if TYPE_CHECKING:
    from src.ai.schemas import CircuitSpec, ComponentSpec, PinSpec

log = logging.getLogger(__name__)

# Net names that map to SPICE ground node "0"
_GND_NAMES = {"gnd", "0v", "vss", "gnd_net", "ground", "0", "agnd", "dgnd", "pgnd"}

# Heuristic voltage detection from net names
_VOLTAGE_MAP: dict[str, float] = {
    "vcc": 5.0,
    "vdd": 3.3,
    "5v": 5.0,
    "3v3": 3.3,
    "3.3v": 3.3,
    "12v": 12.0,
    "9v": 9.0,
    "24v": 24.0,
    "1v8": 1.8,
    "1.8v": 1.8,
    "2v5": 2.5,
    "2.5v": 2.5,
}

# Characters with a meaning that must survive in node names ("D+" vs "D-")
_NODE_CHAR_MAP = {"+": "_p", "-": "_n"}


def _net_to_node(net_name: str) -> str:
    """Convert a net name to a SPICE node name. GND variants → '0'.

    '+' and '-' become '_p' and '_n' so that nets such as D+/D- or V+/V- stay
    distinct; other characters SPICE cannot use become '_'.
    """
    lower = net_name.lower().strip()
    if lower in _GND_NAMES:
        return "0"
    safe = "".join(_NODE_CHAR_MAP.get(ch, ch) for ch in net_name.strip())
    safe = re.sub(r"[^a-zA-Z0-9_]", "_", safe)
    return safe if safe else "n_unknown"


def _detect_voltage(net_name: str) -> float | None:
    """Try to detect a DC voltage from a net name ("VCC", "+5V", "3V3", "-12V")."""
    lower = net_name.lower().strip()
    sign = 1.0
    if lower.startswith("+"):
        lower = lower[1:]
    elif lower.startswith("-"):
        sign, lower = -1.0, lower[1:]
    if lower in _VOLTAGE_MAP:
        return sign * _VOLTAGE_MAP[lower]
    m = re.match(r"^(\d+(?:\.\d+)?)v$", lower)          # "15v", "3.3v"
    if m:
        return sign * float(m.group(1))
    m = re.match(r"^(\d+)v(\d+)$", lower)               # "3v3", "5v0"
    if m:
        return sign * float(f"{m.group(1)}.{m.group(2)}")
    return None


@dataclass(frozen=True)
class _Regulator:
    """A fixed-output linear regulator recognised from its part number."""
    vout: float
    dropout: float
    default_pins: tuple[int, int, int]  # (in, gnd, out) pin positions, 1-based


def _regulator_info(value: str) -> _Regulator | None:
    """Output voltage, dropout and default pinout for common regulator part numbers."""
    v = value.upper().replace(" ", "")
    m = re.search(r"78[LM]?(\d{2})", v)                     # 7805, 78L05, LM7812
    if m and int(m.group(1)) > 0:
        return _Regulator(float(int(m.group(1))), 2.0, (1, 2, 3))
    m = re.search(r"(?:AMS|LM|LD|AZ)?1117[A-Z]*-?(\d+(?:\.\d+)?)", v)   # AMS1117-3.3
    if m:
        out = float(m.group(1))
        if out >= 10 and "." not in m.group(1):       # LD1117V33 -> 3.3
            out = out / 10
        return _Regulator(out, 1.1, (3, 1, 2))
    # Generic LDOs with the voltage as a suffix: "MCP1700-3V3", "LP2985-5.0"
    m = re.search(r"(\d+)V(\d+)$", v)
    out = float(f"{m.group(1)}.{m.group(2)}") if m else None
    if out is None:
        m = re.search(r"-(\d+(?:\.\d+)?)V?$", v)
        out = float(m.group(1)) if m else None
    if out is not None and 0 < out < 60:
        return _Regulator(out, 0.5, (1, 2, 3))
    return None


_IN_NAMES = {"in", "vin", "vi", "input", "ip"}
_OUT_NAMES = {"out", "vout", "vo", "output", "op"}
_GND_PIN_NAMES = {"gnd", "adj", "com", "ground", "gnd/adj", "adj/gnd", "common"}
_ANODE_NAMES = {"a", "anode", "+"}
_CATHODE_NAMES = {"k", "c", "cathode", "-"}


class SpiceNetlistWriter:
    """Generates a SPICE netlist from a CircuitSpec.

    ``generate()`` can be called any number of times; every call produces the
    same netlist for the same configuration.
    """

    def __init__(self, spec: CircuitSpec):
        self._spec = spec
        # Build pin→net mapping: (ref, pin_number) → net_name
        self._pin_net: dict[tuple[str, str], str] = {}
        for net in spec.nets:
            for conn in net.connections:
                self._pin_net[(conn.ref, conn.pin)] = net.name

        # Net name → unique SPICE node name
        self._nodes: dict[str, str] = {}
        used: set[str] = {"0"}
        for net in spec.nets:
            if net.name in self._nodes:
                continue
            node = _net_to_node(net.name)
            if node != "0":
                base, n = node, 2
                while node in used:
                    node = f"{base}_{n}"
                    n += 1
                used.add(node)
            self._nodes[net.name] = node

        self._reset()

    def _reset(self) -> None:
        self._sourced_nets: set[str] = set()   # lower-case net names with a source
        self._sources: list[str] = []          # user-visible source names, in order
        self._vsrc_count = 0
        self.warnings: list[str] = []
        self._regulated_nets: set[str] = set()

    # ------------------------------------------------------------------

    def generate(self, config: AnalysisConfig) -> str:
        """Generate a complete SPICE netlist string."""
        self._reset()
        lines: list[str] = []
        lines.append(f"* {self._spec.name}")
        lines.append(f"* {self._spec.description}")
        lines.append("")

        # Regulator outputs are driven by the regulator, never by a connector
        # or an auto-generated supply on the same net.
        self._regulated_nets = {
            net.lower() for comp in self._spec.components
            if self._category(comp) == "regulator"
            for net in [self._regulator_nets(comp)[2]] if net
        }

        models: list[str] = []
        subcircuits: list[str] = []
        for comp in self._spec.components:
            card, mdl, sub = self._component_card(comp)
            if card:
                lines.append(card)
            if mdl:
                models.append(mdl)
            if sub:
                subcircuits.append(sub)

        # Auto-generate voltage sources for power nets without explicit sources
        auto_vs = self._auto_voltage_sources()
        if auto_vs:
            lines.append("")
            lines.append("* Auto-generated power supplies")
            lines.extend(auto_vs)

        if config.analysis_type == "ac":
            self._add_ac_stimulus(lines, config)

        if models:
            lines.append("")
            lines.append("* Device models")
            for m in dict.fromkeys(models):  # deduplicate preserving order
                lines.append(m)

        if subcircuits:
            lines.append("")
            for s in dict.fromkeys(subcircuits):
                lines.append(s)

        lines.append("")
        lines.append("* Analysis")
        lines.append(self._analysis_card(config))

        lines.append("")
        lines.append("* Output")
        lines.extend(self._output_cards(config))

        lines.append("")
        lines.append(".end")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Nodes and pins

    def _node_for_net(self, net_name: str) -> str:
        return self._nodes.get(net_name) or _net_to_node(net_name)

    def _get_node(self, ref: str, pin: str) -> str:
        """Get the SPICE node name for a component pin."""
        net_name = self._pin_net.get((ref, pin))
        if net_name:
            return self._node_for_net(net_name)
        # Try matching by pin name in component spec
        comp = self._spec.get_component(ref)
        if comp:
            for p in comp.pins:
                if p.name.lower() == pin.lower() or p.number == pin:
                    net_name = self._pin_net.get((ref, p.number))
                    if net_name:
                        return self._node_for_net(net_name)
        # Unconnected — create a floating node
        return f"nc_{ref}_{pin}"

    @staticmethod
    def _find_pin(pins: list[PinSpec], names: set[str]) -> PinSpec | None:
        for p in pins:
            if p.name.lower() in names or p.number.lower() in names:
                return p
        return None

    def _pin_at(self, comp: ComponentSpec, position: int) -> str:
        """Pin number at a 1-based position, falling back to the number itself."""
        if 0 < position <= len(comp.pins):
            return comp.pins[position - 1].number
        return str(position)

    def _two_terminals(self, comp: ComponentSpec, first: set[str] | None = None,
                       second: set[str] | None = None) -> tuple[str, str]:
        """Nodes for a two-terminal part, matching pin names, else pin order."""
        pins = list(comp.pins)
        p1 = self._find_pin(pins, first) if first else None
        p2 = self._find_pin([p for p in pins if p is not p1], second) if second else None
        rest = [p for p in pins if p is not p1 and p is not p2]
        if p1 is None:
            p1 = rest.pop(0) if rest else None
        if p2 is None:
            p2 = rest.pop(0) if rest else None
        n1 = self._get_node(comp.ref, p1.number if p1 else "1")
        n2 = self._get_node(comp.ref, p2.number if p2 else "2")
        return n1, n2

    @staticmethod
    def _category(comp: ComponentSpec) -> str:
        return comp.category.value if hasattr(comp.category, "value") else str(comp.category)

    # ------------------------------------------------------------------
    # Component cards

    def _component_card(
        self, comp: ComponentSpec
    ) -> tuple[str, str, str]:
        """Return (card, model_line, subcircuit) for a component."""
        cat = self._category(comp)
        ref = comp.ref
        val = parse_value(comp.value)

        if cat == "resistor":
            n1, n2 = self._two_terminals(comp)
            r_val = val if val > 0 else 1e3
            return f"R{ref} {n1} {n2} {r_val:.6g}", "", ""

        if cat == "capacitor":
            n1, n2 = self._two_terminals(comp, {"+", "1"}, {"-", "2"})
            c_val = val if val > 0 else 100e-9
            return f"C{ref} {n1} {n2} {c_val:.6g}", "", ""

        if cat == "inductor":
            n1, n2 = self._two_terminals(comp)
            l_val = val if val > 0 else 1e-3
            return f"L{ref} {n1} {n2} {l_val:.6g}", "", ""

        if cat in ("diode", "led"):
            n1, n2 = self._two_terminals(comp, _ANODE_NAMES, _CATHODE_NAMES)
            model = "DLED" if cat == "led" else "D1N4148"
            card = f"D{ref} {n1} {n2} {model}"
            if cat == "led":
                mdl = ".model DLED D(IS=1e-20 N=1.8 RS=5 BV=5)"
            else:
                mdl = ".model D1N4148 D(IS=2.52e-9 RS=0.568 N=1.752 BV=100 IBV=100u)"
            return card, mdl, ""

        if cat == "transistor":
            # NPN BJT: pin1=C, pin2=B, pin3=E (or use names)
            nc = self._get_node(ref, self._pin_at(comp, 1))
            nb = self._get_node(ref, self._pin_at(comp, 2))
            ne = self._get_node(ref, self._pin_at(comp, 3))
            card = f"Q{ref} {nc} {nb} {ne} Q2N2222"
            mdl = ".model Q2N2222 NPN(IS=14.34f BF=255.9 VAF=74.03 RB=10 RC=1 RE=0)"
            return card, mdl, ""

        if cat == "mosfet":
            # NMOS: pin1=D, pin2=G, pin3=S
            nd = self._get_node(ref, self._pin_at(comp, 1))
            ng = self._get_node(ref, self._pin_at(comp, 2))
            ns = self._get_node(ref, self._pin_at(comp, 3))
            card = f"M{ref} {nd} {ng} {ns} {ns} NMOS_DEFAULT W=10u L=1u"
            mdl = ".model NMOS_DEFAULT NMOS(VTO=1.5 KP=2e-3 LAMBDA=0.01)"
            return card, mdl, ""

        if cat == "opamp":
            # Ideal opamp subcircuit: pin1=+in, pin2=-in, pin3=out
            np_node = self._get_node(ref, self._pin_at(comp, 1))
            nn_node = self._get_node(ref, self._pin_at(comp, 2))
            no_node = self._get_node(ref, self._pin_at(comp, 3))
            card = f"X{ref} {np_node} {nn_node} no_conn no_conn {no_node} IDEAL_OPAMP"
            sub = (
                ".subckt IDEAL_OPAMP inp inn vp vn out\n"
                "E1 out 0 inp inn 100000\n"
                "Rout out 0 1e12\n"
                ".ends IDEAL_OPAMP"
            )
            return card, "", sub

        if cat == "regulator":
            return self._regulator_card(comp), "", ""

        if cat in ("ic", "microcontroller", "sensor"):
            msg = f"{ref} ({comp.value}, {cat}) is not simulated; its pins are left open."
            self.warnings.append(msg)
            return f"* {msg}", "", ""

        if cat == "connector":
            # Connectors with power pins become voltage sources
            card_parts = []
            for pin in comp.pins:
                net_name = self._pin_net.get((ref, pin.number), "")
                v = _detect_voltage(net_name)
                lower = net_name.lower()
                if v is None or lower in _GND_NAMES:
                    continue
                if lower in self._sourced_nets or lower in self._regulated_nets:
                    continue  # one source per net; regulator outputs drive themselves
                vs_name = f"V{ref}_{pin.number}"
                card_parts.append(f"{vs_name} {self._node_for_net(net_name)} 0 DC {v}")
                self._sourced_nets.add(lower)
                self._sources.append(vs_name)
            return "\n".join(card_parts) if card_parts else f"* {ref}: connector (no power)", "", ""

        if cat == "crystal":
            # Model as parallel LC
            n1, n2 = self._two_terminals(comp)
            freq = val if val > 0 else 16e6
            # f = 1/(2π√(LC)), choose C=10pF → L = 1/(4π²f²C)
            c_val = 10e-12
            l_val = 1.0 / (4.0 * math.pi**2 * freq**2 * c_val)
            card = f"L{ref}_x {n1} {n2} {l_val:.6g}\nC{ref}_x {n1} {n2} {c_val:.6g}"
            return card, "", ""

        if cat == "relay":
            # Coil as inductor
            n1, n2 = self._two_terminals(comp)
            return f"L{ref}_coil {n1} {n2} 0.05", "", ""

        if cat == "fuse":
            n1, n2 = self._two_terminals(comp)
            return f"R{ref}_fuse {n1} {n2} 0.01", "", ""

        if cat == "switch":
            n1, n2 = self._two_terminals(comp)
            # Closed switch = low resistance
            return f"R{ref}_sw {n1} {n2} 0.01", "", ""

        if cat == "transformer":
            n1 = self._get_node(ref, self._pin_at(comp, 1))
            n2 = self._get_node(ref, self._pin_at(comp, 2))
            n3 = self._get_node(ref, self._pin_at(comp, 3)) if len(comp.pins) > 2 else "nc_sec1"
            n4 = self._get_node(ref, self._pin_at(comp, 4)) if len(comp.pins) > 3 else "nc_sec2"
            card = (
                f"L{ref}_pri {n1} {n2} 10m\n"
                f"L{ref}_sec {n3} {n4} 10m\n"
                f"K{ref} L{ref}_pri L{ref}_sec 0.99"
            )
            return card, "", ""

        # Fallback: treat as comment
        return f"* {ref}: {comp.value} ({cat} — not modeled)", "", ""

    def _regulator_nets(self, comp: ComponentSpec) -> tuple[str, str, str]:
        """Net names on the regulator's (input, ground, output) pins ('' if unknown)."""
        info = _regulator_info(comp.value)
        pins = list(comp.pins)
        p_in = self._find_pin(pins, _IN_NAMES)
        p_out = self._find_pin(pins, _OUT_NAMES)
        p_gnd = self._find_pin(pins, _GND_PIN_NAMES)
        if len(pins) >= 3 and not (p_in and p_out and p_gnd):
            d_in, d_gnd, d_out = info.default_pins if info else (1, 2, 3)
            p_in = p_in or pins[d_in - 1]
            p_gnd = p_gnd or pins[d_gnd - 1]
            p_out = p_out or pins[d_out - 1]
        net = lambda p: self._pin_net.get((comp.ref, p.number), "") if p else ""  # noqa: E731
        return net(p_in), net(p_gnd), net(p_out)

    def _regulator_card(self, comp: ComponentSpec) -> str:
        """Fixed linear regulator: ideal source at the rated output via 10 mΩ.

        If the input net's supply voltage is known (from its name) and too low,
        the output drops to input minus dropout. Dropout is not tracked during a
        DC sweep, and the load current is not drawn from the input.
        """
        ref = comp.ref
        info = _regulator_info(comp.value)
        in_net, gnd_net, out_net = self._regulator_nets(comp)
        vout = info.vout if info else (_detect_voltage(out_net) if out_net else None)
        if not out_net or vout is None:
            msg = (f"{ref} ({comp.value}) regulator: output voltage or pins not recognised; "
                   "not simulated.")
            self.warnings.append(msg)
            return f"* {msg}"

        dropout = info.dropout if info else 0.5
        vin = _detect_voltage(in_net) if in_net else None
        note = "ideal regulator"
        if vin is not None and vin - dropout < vout:
            new_v = max(0.0, vin - dropout)
            msg = (f"{ref}: input {vin:g} V is below {vout:g} V + {dropout:g} V dropout; "
                   f"output modelled as {new_v:g} V.")
            self.warnings.append(msg)
            note = msg
            vout = new_v
        gnd_node = self._node_for_net(gnd_net) if gnd_net else "0"
        out_node = self._node_for_net(out_net)
        self._sourced_nets.add(out_net.lower())
        return (
            f"* {ref} {comp.value}: {note}\n"
            f"V{ref}_reg {ref}_reg_int {gnd_node} DC {vout:g}\n"
            f"R{ref}_reg {ref}_reg_int {out_node} 0.01"
        )

    def _auto_voltage_sources(self) -> list[str]:
        """Generate voltage sources for power nets that have no explicit source."""
        sources: list[str] = []
        for net in self._spec.nets:
            lower = net.name.lower()
            if lower in self._sourced_nets or lower in _GND_NAMES or lower in self._regulated_nets:
                continue
            v = _detect_voltage(net.name)
            if v is not None:
                self._vsrc_count += 1
                name = f"Vauto_{self._vsrc_count}"
                sources.append(f"{name} {self._node_for_net(net.name)} 0 DC {v}")
                self._sourced_nets.add(lower)
                self._sources.append(name)
        return sources

    def _add_ac_stimulus(self, lines: list[str], config: AnalysisConfig) -> None:
        """Give one source a 1 V AC magnitude so the sweep has an input."""
        target = config.ac_source if config.ac_source in self._sources else (
            self._sources[0] if self._sources else "")
        if not target:
            self.warnings.append("AC analysis: no voltage source to apply the AC stimulus to.")
            return
        for i, line in enumerate(lines):
            if line.split(" ", 1)[0] == target:
                lines[i] = f"{line} AC 1"
                return

    # ------------------------------------------------------------------

    def _analysis_card(self, config: AnalysisConfig) -> str:
        """Generate the SPICE analysis card."""
        t = config.analysis_type
        if t == "op":
            return ".op"
        if t == "tran":
            return f".tran {config.tran_step:.6g} {config.tran_stop:.6g} {config.tran_start:.6g}"
        if t == "ac":
            return f".ac {config.ac_sweep_type} {config.ac_n_points} {config.ac_f_start:.6g} {config.ac_f_stop:.6g}"
        if t == "dc":
            return f".dc {config.dc_source} {config.dc_start:.6g} {config.dc_stop:.6g} {config.dc_step:.6g}"
        return ".op"

    def _output_cards(self, config: AnalysisConfig) -> list[str]:
        """Generate output request cards."""
        cards: list[str] = []
        nodes = self.get_all_nodes()
        if not nodes:
            return [".print dc v(all)"]

        if config.analysis_type == "op":
            for node in nodes:
                cards.append(f".print dc v({node})")
        elif config.analysis_type == "tran":
            cards.append(f".print tran {' '.join(f'v({n})' for n in nodes)}")
        elif config.analysis_type == "ac":
            cards.append(f".print ac {' '.join(f'v({n})' for n in nodes)}")
        elif config.analysis_type == "dc":
            cards.append(f".print dc {' '.join(f'v({n})' for n in nodes)}")
        return cards

    def get_voltage_sources(self) -> list[str]:
        """Names of the circuit's voltage sources (connector and auto supplies).

        Regulator outputs are internal and not listed. Works before or after
        ``generate()``.
        """
        self.generate(AnalysisConfig())
        return list(self._sources)

    def get_all_nodes(self) -> list[str]:
        """Return all non-ground SPICE node names."""
        return sorted({n for n in self._nodes.values() if n != "0"})
