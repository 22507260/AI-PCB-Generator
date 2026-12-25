"""Value parsing and netlist generation fixes (regulators, sources, nodes, AC)."""

from __future__ import annotations

import pytest

from src.ai.schemas import (
    CircuitSpec,
    ComponentCategory as Cat,
    ComponentSpec,
    NetSpec,
    PinRef,
    PinSpec,
)
from src.simulation.netlist_writer import (
    SpiceNetlistWriter,
    _detect_voltage,
    _net_to_node,
    _regulator_info,
)
from src.simulation.results import AnalysisConfig
from src.simulation.value_parser import parse_value


# ── Value parsing ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("10uF 25V", 10e-6),
    ("10kΩ 1%", 10e3),
    ("100nF/50V", 100e-9),
    ("4R7", 4.7),
    ("0R1", 0.1),
    ("R47", 0.47),
    ("10R", 10.0),
    ("4k7", 4700.0),
    ("2u2", 2.2e-6),
    ("1M", 1e6),
    ("1meg", 1e6),
    ("1MEG", 1e6),
    ("10m", 10e-3),
    ("10KOhm", 10e3),
    ("4.7uH", 4.7e-6),
    ("100nf", 100e-9),
    ("10N", 10e-9),
    ("22pF", 22e-12),
    ("0.1", 0.1),
    ("1A", 1.0),
])
def test_parse_value(text, expected):
    assert parse_value(text) == pytest.approx(expected)


def test_parse_value_non_values():
    assert parse_value("") == 0.0
    assert parse_value("LM7805") == 0.0


# ── Node names and voltage detection ──────────────────────────────────

def test_plus_minus_nets_stay_distinct():
    assert _net_to_node("D+") != _net_to_node("D-")
    assert _net_to_node("V+") != _net_to_node("V-")


@pytest.mark.parametrize("name,volts", [
    ("+5V", 5.0), ("+12V", 12.0), ("+3.3V", 3.3), ("3V3", 3.3), ("5V0", 5.0),
    ("-12V", -12.0), ("VCC", 5.0), ("12V", 12.0),
])
def test_detect_voltage(name, volts):
    assert _detect_voltage(name) == pytest.approx(volts)


def test_colliding_net_names_get_unique_nodes():
    spec = CircuitSpec(name="t", components=[_r("R1"), _r("R2")], nets=[
        NetSpec(name="A.B", connections=[PinRef(ref="R1", pin="1"), PinRef(ref="R2", pin="1")]),
        NetSpec(name="A_B", connections=[PinRef(ref="R1", pin="2"), PinRef(ref="R2", pin="2")]),
    ])
    nodes = SpiceNetlistWriter(spec).get_all_nodes()
    assert len(nodes) == 2


# ── Helpers ───────────────────────────────────────────────────────────

def _pins(*names):
    return [PinSpec(number=str(i + 1), name=n) for i, n in enumerate(names)]


def _r(ref, value="1k"):
    return ComponentSpec(ref=ref, value=value, category=Cat.RESISTOR, pins=_pins("1", "2"))


def _net(name, *conns):
    return NetSpec(name=name, connections=[PinRef(ref=r, pin=p) for r, p in conns])


def _regulator_spec(value="LM7805", pins=("IN", "GND", "OUT"), vin_net="12V", load="1k"):
    return CircuitSpec(name="reg", components=[
        ComponentSpec(ref="J1", value="in", category=Cat.CONNECTOR, pins=_pins("1", "2")),
        ComponentSpec(ref="U1", value=value, category=Cat.REGULATOR, pins=_pins(*pins)),
        _r("R1", load),
    ], nets=[
        _net(vin_net, ("J1", "1"), ("U1", "1")),
        _net("GND", ("J1", "2"), ("U1", "2"), ("R1", "2")),
        _net("VOUT", ("U1", "3"), ("R1", "1")),
    ])


# ── Regulators and ICs ────────────────────────────────────────────────

@pytest.mark.parametrize("value,vout,pins", [
    ("LM7805", 5.0, (1, 2, 3)),
    ("78L12", 12.0, (1, 2, 3)),
    ("AMS1117-3.3", 3.3, (3, 1, 2)),
    ("LD1117V33", 3.3, (3, 1, 2)),
    ("MCP1700-3V3", 3.3, (1, 2, 3)),
])
def test_regulator_part_numbers(value, vout, pins):
    info = _regulator_info(value)
    assert info.vout == pytest.approx(vout) and info.default_pins == pins


def test_lm7805_is_a_5v_source_not_an_input_short():
    netlist = SpiceNetlistWriter(_regulator_spec()).generate(AnalysisConfig())
    assert "RU1_int" not in netlist
    assert "VU1_reg U1_reg_int 0 DC 5" in netlist
    assert "RU1_reg U1_reg_int VOUT 0.01" in netlist


def test_regulator_dropout_when_input_too_low():
    writer = SpiceNetlistWriter(_regulator_spec(vin_net="5V"))
    netlist = writer.generate(AnalysisConfig())
    assert "VU1_reg U1_reg_int 0 DC 3" in netlist       # 5 V in − 2 V dropout
    assert any("dropout" in w for w in writer.warnings)


def test_regulator_output_net_gets_no_second_source():
    spec = _regulator_spec()
    spec.nets[2].name = "5V"           # output net named like a supply
    netlist = SpiceNetlistWriter(spec).generate(AnalysisConfig())
    assert "Vauto" not in netlist


def test_regulator_pins_by_default_pinout_without_names():
    spec = _regulator_spec(value="AMS1117-3.3", pins=("1", "2", "3"))
    # SOT-223 pinout: 1=GND, 2=OUT, 3=IN; rewire the nets to match it
    spec.nets = [
        _net("12V", ("J1", "1"), ("U1", "3")),
        _net("GND", ("J1", "2"), ("U1", "1"), ("R1", "2")),
        _net("VOUT", ("U1", "2"), ("R1", "1")),
    ]
    netlist = SpiceNetlistWriter(spec).generate(AnalysisConfig())
    assert "VU1_reg U1_reg_int 0 DC 3.3" in netlist and "RU1_reg U1_reg_int VOUT" in netlist


def test_microcontroller_is_reported_not_faked():
    spec = CircuitSpec(name="t", components=[
        ComponentSpec(ref="U2", value="ATmega328P", category=Cat.MICROCONTROLLER, pins=_pins("VCC", "GND", "PB0")),
        _r("R1"),
    ], nets=[_net("VCC", ("U2", "1"), ("R1", "1")), _net("GND", ("U2", "2"), ("R1", "2"))])
    writer = SpiceNetlistWriter(spec)
    netlist = writer.generate(AnalysisConfig())
    assert "RU2_int" not in netlist
    assert any("U2" in w and "not simulated" in w for w in writer.warnings)


# ── Sources ───────────────────────────────────────────────────────────

def _vcc_divider():
    return CircuitSpec(name="t", components=[_r("R1"), _r("R2")], nets=[
        _net("VCC", ("R1", "1"), ("R2", "1")), _net("GND", ("R1", "2"), ("R2", "2"))])


def test_netlist_is_identical_on_every_generate():
    writer = SpiceNetlistWriter(_vcc_divider())
    first = writer.generate(AnalysisConfig())
    assert "Vauto_1 VCC 0 DC 5" in first
    assert writer.generate(AnalysisConfig()) == first


def test_voltage_sources_listed_before_generate():
    assert SpiceNetlistWriter(_vcc_divider()).get_voltage_sources() == ["Vauto_1"]


def test_two_connector_pins_on_one_supply_make_one_source():
    spec = CircuitSpec(name="t", components=[
        ComponentSpec(ref="J1", value="hdr", category=Cat.CONNECTOR, pins=_pins("1", "2", "3")),
        _r("R1"),
    ], nets=[_net("5V", ("J1", "1"), ("J1", "2"), ("R1", "1")), _net("GND", ("J1", "3"), ("R1", "2"))])
    netlist = SpiceNetlistWriter(spec).generate(AnalysisConfig())
    assert sum(line.startswith("VJ1_") for line in netlist.splitlines()) == 1


def test_ac_analysis_adds_stimulus_to_first_source():
    netlist = SpiceNetlistWriter(_vcc_divider()).generate(AnalysisConfig(analysis_type="ac"))
    assert "Vauto_1 VCC 0 DC 5.0 AC 1" in netlist


def test_led_with_named_pins_is_connected():
    spec = CircuitSpec(name="t", components=[
        ComponentSpec(ref="D1", value="red", category=Cat.LED,
                      pins=[PinSpec(number="K", name="K"), PinSpec(number="A", name="A")]),
        _r("R1"),
    ], nets=[_net("VCC", ("R1", "1"), ("D1", "A")),
             _net("GND", ("D1", "K"), ("R1", "2"))])
    netlist = SpiceNetlistWriter(spec).generate(AnalysisConfig())
    assert "DD1 VCC 0 DLED" in netlist      # anode first even though K is listed first
