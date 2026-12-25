"""Parse component value strings like '10kΩ', '100nF', '4.7µF' into floats."""

from __future__ import annotations

import re

# SI prefix multipliers. In component values "M" is mega and "m" milli; the
# SPICE netlist is always written with plain numbers, so this is unambiguous.
_SI_PREFIX: dict[str, float] = {
    "f": 1e-15,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,  # Greek mu
    "m": 1e-3,
    "k": 1e3,
    "K": 1e3,
    "meg": 1e6,
    "M": 1e6,
    "g": 1e9,
    "G": 1e9,
    "t": 1e12,
    "T": 1e12,
}

_PREFIX = r"(meg|[fpnuµμmkKMgGtT])"
_NUMBER = r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"

_STANDARD_RE = re.compile(rf"^{_NUMBER}{_PREFIX}?$", re.IGNORECASE)
# Prefix used as the decimal point: "4k7" → 4.7k, "2u2" → 2.2µ
_EMBEDDED_RE = re.compile(rf"^(\d+){_PREFIX}(\d+)$")
# "R" as the decimal point (resistors): "4R7" → 4.7, "0R1" → 0.1, "R47" → 0.47
_R_NOTATION_RE = re.compile(r"^(\d*)[Rr](\d*)$")

# Characters that separate a value from ratings/tolerances: "10uF 25V", "100n/50V"
_TOKEN_SPLIT_RE = re.compile(r"[\s,;/]+")


def _strip_unit(token: str) -> str:
    """Remove a trailing unit ("Ω", "ohm", "F", "Hz", ...) without eating a prefix."""
    if token.lower().endswith("ohms"):
        return token[:-4]
    if token.lower().endswith("ohm"):
        return token[:-3]
    if token.endswith("Ω"):
        return token[:-1]
    if token.lower().endswith("hz"):
        return token[:-2]
    # Lowercase "f" after a digit is femto ("10f"); after another prefix it is a
    # unit ("100nf"). Uppercase F/H/V/A/W and lowercase h/v/a/w are units.
    if token[-1:] == "f":
        return token[:-1] if len(token) > 1 and not token[-2].isdigit() else token
    if token[-1:] in "FHVAWhvaw":
        return token[:-1]
    return token


def _parse_token(token: str) -> float | None:
    """Parse one token such as "4k7", "10uF", "4R7" or "1meg"; None if it is not a value."""
    t = _strip_unit(token.strip())
    if not t:
        return None

    m = _R_NOTATION_RE.match(t)
    if m and (m.group(1) or m.group(2)):
        return float(f"{m.group(1) or 0}.{m.group(2) or 0}")

    m = _EMBEDDED_RE.match(t)
    if m:
        integer, prefix, frac = m.groups()
        return float(f"{integer}.{frac}") * _prefix_multiplier(prefix)

    m = _STANDARD_RE.match(t)
    if m:
        num_str, prefix = m.groups()
        return float(num_str) * (_prefix_multiplier(prefix) if prefix else 1.0)

    return None


def _prefix_multiplier(prefix: str) -> float:
    if prefix.lower() == "meg":
        return 1e6
    if prefix in _SI_PREFIX:  # exact case first: "M" mega vs "m" milli
        return _SI_PREFIX[prefix]
    return _SI_PREFIX.get(prefix.lower(), 1.0)  # "N" -> nano, "U" -> micro


def parse_value(text: str) -> float:
    """Convert a component value string to a float.

    The first token that is a value wins, so ratings and tolerances after it
    are ignored.

    Examples:
        >>> parse_value("10kΩ")
        10000.0
        >>> parse_value("100nF")
        1e-07
        >>> parse_value("4.7µF")
        4.7e-06
        >>> parse_value("4k7")
        4700.0
        >>> parse_value("1M")
        1000000.0
        >>> parse_value("0.1")
        0.1
        >>> parse_value("10uF 25V")
        1e-05
        >>> parse_value("4R7")
        4.7
    """
    if not text or not text.strip():
        return 0.0

    for token in _TOKEN_SPLIT_RE.split(text.strip()):
        if token:
            value = _parse_token(token)
            if value is not None:
                return value

    # Last resort: any leading number
    m = re.match(_NUMBER, text.strip())
    return float(m.group(1)) if m else 0.0
