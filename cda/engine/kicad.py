"""KiCad netlist and JLCPCB BOM export.

The netlist is the KiCad 6+ s-expression export (version "E"), the form
``pcbnew`` imports. It is a netlist, not a ``.kicad_sch`` schematic: CDA does
not generate a schematic file, and the ``source`` field says so.

Every ``(node (ref ...))`` refers to a component in the same file. Dual
op-amp power pins are on VCC and VEE, not on the signal ground.
"""

from __future__ import annotations

import csv
import io
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


_FOOTPRINT_TOKENS = ("0201", "0402", "0603", "0805", "1206", "1210", "SOIC-8", "SOT-23")


def jlc_footprint_name(kicad_footprint: str) -> str:
    """Short footprint name used by the JLCPCB assembly BOM."""
    for token in _FOOTPRINT_TOKENS:
        if token in kicad_footprint:
            return token
    if "1x03" in kicad_footprint:
        return "PinHeader_1x3"
    if "1x02" in kicad_footprint or "1x2" in kicad_footprint:
        return "PinHeader_1x2"
    if ":" in kicad_footprint:
        return kicad_footprint.split(":")[-1]
    return kicad_footprint


@dataclass
class ComponentItem:
    designator: str
    value: str
    footprint: str
    description: str
    manufacturer_pn: str = ""
    lcsc: str = ""
    jlc_footprint: str = ""
    pins: int = 2
    lib: str = "Device"
    part: str = ""

    def __post_init__(self) -> None:
        if not self.jlc_footprint:
            self.jlc_footprint = jlc_footprint_name(self.footprint)
        if not self.part:
            ref = self.designator
            letter = ref[0].upper() if ref else "R"
            self.part = {"R": "R", "C": "C", "L": "L", "U": "OpAmp", "J": "Conn"}.get(letter, "R")
            if letter == "U":
                self.lib = "Amplifier_Operational"


# Standard dual op-amp (TL072, OPA1612, and the same SOIC-8 pinout).
DUAL_OPAMP_PINS = {
    "out1": "1",
    "in-": "2",
    "in+": "3",
    "v-": "4",
    "in2+": "5",
    "in2-": "6",
    "out2": "7",
    "v+": "8",
}

# AD620 / INA128 SOIC-8 and DIP-8.
AD620_PINS = {
    "rg1": "1",
    "in-": "2",
    "in+": "3",
    "v-": "4",
    "ref": "5",
    "out": "6",
    "v+": "7",
    "rg2": "8",
}

RES_0805 = "Resistor_SMD:R_0805_2012Metric"
RES_0603 = "Resistor_SMD:R_0603_1608Metric"
CAP_0805 = "Capacitor_SMD:C_0805_2012Metric"
CAP_0603 = "Capacitor_SMD:C_0603_1608Metric"
SOIC8 = "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
IND_0805 = "Inductor_SMD:L_0805_2012Metric"
HDR2 = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
HDR3 = "Connector_PinHeader_2.54mm:PinHeader_1x03_P2.54mm_Vertical"


class KiCadExporter:
    """Exports a KiCad netlist and a JLCPCB assembly BOM."""

    @classmethod
    def generate_bom_csv(cls, components: List[ComponentItem]) -> str:
        """JLCPCB assembly BOM: Comment, Designator, Footprint, LCSC Part #.

        One row per designator. The LCSC column is left empty unless a real
        part number was supplied — a guessed number would order the wrong part.
        """
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
        for comp in components:
            writer.writerow([
                comp.value,
                comp.designator,
                comp.jlc_footprint or jlc_footprint_name(comp.footprint),
                comp.lcsc,
            ])
        return output.getvalue()

    @classmethod
    def generate_bom_markdown(cls, components: List[ComponentItem]) -> str:
        """Human-readable Markdown table, including the tolerance description."""
        lines = [
            "| Designator | Value | Footprint | Description |",
            "| :--- | :--- | :--- | :--- |",
        ]
        for comp in components:
            lines.append(
                f"| **{comp.designator}** | {comp.value} | `{comp.jlc_footprint}` | {comp.description} |"
            )
        return "\n".join(lines)

    @classmethod
    def generate_kicad_netlist(
        cls,
        project_name: str,
        components: List[ComponentItem],
        nets: Dict[str, List[str]],
    ) -> str:
        """KiCad 6+ netlist. ``nets`` maps a net name to ``Designator:Pin`` entries.

        Raises ``ValueError`` if a net names a designator that is not in
        ``components`` — that is the failure mode of a netlist that references
        a connector which was never declared.
        """
        problems = cls.validate(components, nets)
        if problems:
            raise ValueError("Refusing to write a malformed KiCad netlist: " + "; ".join(problems))

        timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        lines = [
            '(export (version "E")',
            "  (design",
            f'    (source "{project_name}.net")',
            f'    (date "{timestamp}")',
            '    (tool "Circuit Design Anything (CDA) netlist export")',
            "  )",
            "  (components",
        ]
        for comp in components:
            lines.extend([
                f'    (comp (ref "{comp.designator}")',
                f'      (value "{comp.value}")',
                f'      (footprint "{comp.footprint}")',
                '      (datasheet "~")',
                f'      (description "{_escape(comp.description)}")',
                "      (fields",
                f'        (field (name "Description") "{_escape(comp.description)}")',
                "      )",
                f'      (libsource (lib "{comp.lib}") (part "{comp.part}") (description "{_escape(comp.description)}"))',
                '      (sheetpath (names "/") (tstamps "/"))',
                "    )",
            ])
        lines.append("  )")

        # libparts: one per (lib, part, pin count) so pin numbers in the nets exist.
        seen_parts = set()
        lines.append("  (libparts")
        for comp in components:
            key = (comp.lib, comp.part, comp.pins)
            if key in seen_parts:
                continue
            seen_parts.add(key)
            lines.append(f'    (libpart (lib "{comp.lib}") (part "{comp.part}")')
            lines.append(f'      (description "{_escape(comp.description)}")')
            lines.append("      (pins")
            for pin in range(1, comp.pins + 1):
                lines.append(f'        (pin (num "{pin}") (name "{pin}") (type passive))')
            lines.append("      )")
            lines.append("    )")
        lines.append("  )")

        lines.append("  (nets")
        for code, (net_name, pins) in enumerate(nets.items(), start=1):
            lines.append(f'    (net (code {code}) (name "{net_name}")')
            for pin_desc in pins:
                ref, pin = pin_desc.split(":", 1)
                lines.append(f'      (node (ref "{ref}") (pin "{pin}") (pintype "passive"))')
            lines.append("    )")
        lines.append("  )")
        lines.append(")")
        return "\n".join(lines)

    @classmethod
    def validate(
        cls,
        components: Sequence[ComponentItem],
        nets: Dict[str, List[str]],
    ) -> List[str]:
        """Return a list of structural problems. Empty means the netlist is usable."""
        problems: List[str] = []
        refs = {comp.designator: comp for comp in components}
        if len(refs) != len(list(components)):
            problems.append("duplicate designators")
        for net_name, pins in nets.items():
            if not pins:
                problems.append(f"net {net_name} has no nodes")
            for pin_desc in pins:
                if ":" not in pin_desc:
                    problems.append(f"net {net_name} entry {pin_desc!r} is not REF:PIN")
                    continue
                ref, pin = pin_desc.split(":", 1)
                comp = refs.get(ref)
                if comp is None:
                    problems.append(f"net {net_name} references {ref}, which is not a component")
                    continue
                if not pin.isdigit() or not (1 <= int(pin) <= comp.pins):
                    problems.append(
                        f"net {net_name} uses {ref} pin {pin}, outside 1..{comp.pins}"
                    )
        return problems

    @classmethod
    def validate_text(cls, netlist_text: str) -> List[str]:
        """Checks that can be done on the exported text alone."""
        problems: List[str] = []
        if '(export (version "E")' not in netlist_text:
            problems.append('version token is not the quoted KiCad 6+ value "E"')
        if "(version D" in netlist_text or "(version E)" in netlist_text and '(version "E")' not in netlist_text:
            problems.append("version token is unquoted")
        if netlist_text.count("(") != netlist_text.count(")"):
            problems.append("parentheses are not balanced")
        return problems


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', "'")
