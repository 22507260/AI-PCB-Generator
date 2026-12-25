"""Built-in footprint pad geometry for common packages.

Pad positions are local to the footprint origin, in KiCad's Y-down frame, and
follow the KiCad standard libraries (origin at pin 1 for DIP, pin headers and
TO-220; at the package centre for SMD parts) so exported boards line up with
KiCad footprints and 3D models.

Only packages that can be recognised with confidence are generated; anything
else returns ``None`` and the caller falls back to generic through-hole pads.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class PadDef:
    """A footprint pad in local coordinates (mm, Y-down)."""
    number: str
    x_mm: float
    y_mm: float
    width_mm: float
    height_mm: float
    shape: str = "roundrect"
    drill_mm: float = 0.0  # 0 = SMD


# Two-terminal chip packages (imperial code -> pad centre x, pad width, pad height),
# matching KiCad's R/C/L/LED *_Metric footprints.
_CHIP = {
    "0402": (0.51, 0.54, 0.64),
    "0603": (0.825, 0.80, 0.95),
    "0805": (0.9125, 1.025, 1.40),
    "1206": (1.40, 1.25, 1.75),
}
_CHIP_METRIC = {"1005": "0402", "1608": "0603", "2012": "0805", "3216": "1206"}


def _chip(code: str) -> list[PadDef]:
    x, w, h = _CHIP[code]
    return [PadDef("1", -x, 0.0, w, h), PadDef("2", x, 0.0, w, h)]


def _sot23() -> list[PadDef]:
    w, h = 1.475, 0.60
    return [
        PadDef("1", -0.9375, 0.95, w, h),
        PadDef("2", -0.9375, -0.95, w, h),
        PadDef("3", 0.9375, 0.0, w, h),
    ]


def _sot223(pin_count: int) -> list[PadDef]:
    pads = [PadDef(str(i + 1), -3.15, (i - 1) * 2.3, 2.0, 1.5, "rect") for i in range(3)]
    # Tab: pin 4 on 4-pin parts, otherwise tied to pin 2 (KiCad SOT-223-3_TabPin2).
    tab_number = "4" if pin_count >= 4 else "2"
    pads.append(PadDef(tab_number, 3.15, 0.0, 2.0, 3.8, "rect"))
    return pads


def _dual_row_smd(n: int, pitch: float, x: float, w: float, h: float) -> list[PadDef]:
    """SOIC-style: pin 1 top-left, down the left side, up the right side."""
    half = n // 2
    y0 = -(half - 1) * pitch / 2
    pads = [PadDef(str(i + 1), -x, y0 + i * pitch, w, h) for i in range(half)]
    pads += [PadDef(str(half + i + 1), x, -y0 - i * pitch, w, h) for i in range(half)]
    return pads


def _quad(n: int, body: float, pitch: float) -> list[PadDef]:
    """QFP: pin 1 at the top of the left side, numbered counter-clockwise."""
    per_side = n // 4
    offset = body / 2 + 0.6625
    length = 1.475
    width = {0.8: 0.55, 0.65: 0.40, 0.5: 0.30, 0.4: 0.25}.get(pitch, round(pitch * 0.6, 3))
    start = -(per_side - 1) * pitch / 2
    pads: list[PadDef] = []
    num = 1
    for i in range(per_side):  # left, top to bottom
        pads.append(PadDef(str(num), -offset, start + i * pitch, length, width)); num += 1
    for i in range(per_side):  # bottom, left to right
        pads.append(PadDef(str(num), start + i * pitch, offset, width, length)); num += 1
    for i in range(per_side):  # right, bottom to top
        pads.append(PadDef(str(num), offset, -start - i * pitch, length, width)); num += 1
    for i in range(per_side):  # top, right to left
        pads.append(PadDef(str(num), -start - i * pitch, -offset, width, length)); num += 1
    return pads


def _dip(n: int, row: float = 7.62) -> list[PadDef]:
    """DIP: origin at pin 1, pins down the left column then up the right."""
    half = n // 2
    pads = []
    for i in range(half):
        pads.append(PadDef(str(i + 1), 0.0, i * 2.54, 1.6, 1.6, "rect" if i == 0 else "oval", 0.8))
    for i in range(half):
        pads.append(PadDef(str(half + i + 1), row, (half - 1 - i) * 2.54, 1.6, 1.6, "oval", 0.8))
    return pads


def _pin_header(n: int, pitch: float = 2.54) -> list[PadDef]:
    return [
        PadDef(str(i + 1), 0.0, i * pitch, 1.7, 1.7, "rect" if i == 0 else "oval", 1.0)
        for i in range(n)
    ]


def _to220_vertical() -> list[PadDef]:
    return [
        PadDef(str(i + 1), i * 2.54, 0.0, 1.905, 2.0, "rect" if i == 0 else "oval", 1.1)
        for i in range(3)
    ]


def _int(pattern: str, text: str) -> int | None:
    m = re.search(pattern, text)
    return int(m.group(1)) if m else None


def _float(pattern: str, text: str) -> float | None:
    m = re.search(pattern, text)
    return float(m.group(1)) if m else None


def lookup(package: str, footprint: str, pin_count: int) -> list[PadDef] | None:
    """Return pad geometry for a recognised package, or ``None``.

    *package* is the short package name (e.g. ``0805``, ``SOIC-8``) and
    *footprint* the KiCad footprint id (e.g. ``Package_SO:SOIC-8_3.9x4.9mm_P1.27mm``);
    either may be empty. *pin_count* is the number of pins in the circuit spec and
    must match what the package provides, otherwise ``None`` is returned.
    """
    text = f"{footprint} {package}".upper()
    name = text.split(":")[-1] if ":" in footprint else text

    def fits(pads: list[PadDef], pins: int | None = None) -> list[PadDef] | None:
        expected = pins if pins is not None else len({p.number for p in pads})
        return pads if expected == pin_count else None

    # Pin headers before chip codes ("PinHeader_1x02_P2.54mm")
    if "PINHEADER" in name or "PIN_HEADER" in name:
        n = _int(r"1X0*(\d+)", name)
        pitch = _float(r"_P(\d+(?:\.\d+)?)MM", name) or 2.54
        return fits(_pin_header(n, pitch)) if n else None

    if "SOT-223" in name or "SOT223" in name:
        return fits(_sot223(pin_count), pin_count if pin_count in (3, 4) else -1)
    if re.search(r"SOT-?23(?![0-9])", name) and "SOT-23-5" not in name and "SOT-23-6" not in name:
        return fits(_sot23())

    if "TO-220" in name or "TO220" in name:
        if "HORIZONTAL" in name:
            return None  # different pad layout; keep generic pads
        n = _int(r"TO-?220-(\d+)", name) or 3
        return fits(_to220_vertical()) if n == 3 else None

    soic = re.search(r"SOIC-?(\d+)", name)
    if soic:
        n = int(soic.group(1))
        wide = "7.5X" in name or "W" in name.split("SOIC")[1][:6]
        x = 4.65 if wide else 2.475
        return fits(_dual_row_smd(n, 1.27, x, 1.95 if not wide else 2.0, 0.6))

    qfp = re.search(r"[LT]?QFP-?(\d+)", name)
    if qfp:
        n = int(qfp.group(1))
        if n % 4:
            return None
        body = _float(r"_(\d+(?:\.\d+)?)X\d", name) or 7.0
        pitch = _float(r"_P(\d+(?:\.\d+)?)MM", name) or (0.8 if n <= 32 else 0.5)
        return fits(_quad(n, body, pitch))

    dip = re.search(r"DIP-?(\d+)", name)
    if dip:
        n = int(dip.group(1))
        row = 15.24 if ("W15.24" in name or n >= 24 and "W7.62" not in name) else 7.62
        return fits(_dip(n, row)) if n % 2 == 0 else None

    # Two-terminal chips: "0805", "R_0805_2012Metric", "LED_0805", "C_0603"
    for code in _CHIP:
        if re.search(rf"(?<![0-9]){code}(?![0-9])", name):
            return fits(_chip(code))
    for metric, code in _CHIP_METRIC.items():
        if re.search(rf"(?<![0-9]){metric}METRIC", name):
            return fits(_chip(code))

    return None
