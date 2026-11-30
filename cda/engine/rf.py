"""Small-signal RF helpers built on the modified-nodal solver.

This is not a microwave field solver. It covers the two calculations that are
actually stamped from the same R/L/C matrix as the rest of the engine:

* a two-element L-section match between two real impedances
* grounded two-port S-parameters in a real reference impedance

Both are checked against the solver. A match that does not land on the
requested source resistance is not reported as a success.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional

from cda.engine.spice import CircuitSimulator, NetlistError, parse_netlist


def _complex_dict(value: complex) -> Dict[str, float]:
    return {
        "re": float(value.real),
        "im": float(value.imag),
        "mag": float(abs(value)),
        "mag_db": float(20.0 * math.log10(max(abs(value), 1e-15))),
        "phase_deg": float(math.degrees(math.atan2(value.imag, value.real))),
    }


def input_impedance(netlist: str, frequency_hz: float, node: str = "in") -> complex:
    """Impedance seen at ``node`` with a 1 A AC current injected from ground.

    The netlist must not already contain an independent AC source. The current
    source is added here: ``Iprobe 0 <node> AC 1`` (current into ``node``).
    """
    if frequency_hz <= 0:
        raise NetlistError("Impedance frequency must be > 0.")
    parsed = parse_netlist(netlist)
    for element in parsed.elements:
        name = element.name.upper()
        if name.startswith("V") or name.startswith("I"):
            ac = getattr(element, "ac_mag", 0.0)
            if ac:
                raise NetlistError(
                    f"{element.name} is already an AC source. "
                    "input_impedance drives the port itself; remove the source."
                )
    augmented = netlist.rstrip() + f"\nIprobe 0 {node} AC 1\n"
    return CircuitSimulator.ac_voltage(augmented, frequency_hz, node)


def design_l_network(
    r_source: float,
    r_load: float,
    frequency_hz: float,
    kind: str = "lowpass",
) -> Dict[str, Any]:
    """Match ``r_source`` to ``r_load`` with a two-element L network.

    The shunt element sits across the larger resistance. ``kind="lowpass"``
    is series L and shunt C. ``kind="highpass"`` is series C and shunt L.
    The result is accepted only when the solver's input impedance agrees with
    ``r_source``.
    """
    if r_source <= 0 or r_load <= 0 or frequency_hz <= 0:
        raise ValueError("r_source, r_load, and frequency_hz must be > 0.")
    kind = kind.lower().strip()
    if kind not in {"lowpass", "highpass"}:
        raise ValueError("kind must be 'lowpass' or 'highpass'.")
    if abs(r_source - r_load) / r_source < 1e-9:
        return {
            "status": "ERROR",
            "notes": ["Source and load resistances are already equal; an L network is not required."],
        }

    if r_load > r_source:
        q_factor = math.sqrt(r_load / r_source - 1.0)
        x_series = q_factor * r_source
        x_shunt = r_load / q_factor
        shunt_at = "load"
    else:
        q_factor = math.sqrt(r_source / r_load - 1.0)
        x_series = q_factor * r_load
        x_shunt = r_source / q_factor
        shunt_at = "source"

    omega = 2.0 * math.pi * frequency_hz
    if kind == "lowpass":
        inductance = x_series / omega
        capacitance = 1.0 / (omega * x_shunt)
        series_line = f"L1 n1 n2 {inductance:.12g}"
        if shunt_at == "load":
            shunt_line = f"C1 n2 0 {capacitance:.12g}"
        else:
            shunt_line = f"C1 n1 0 {capacitance:.12g}"
    else:
        capacitance = 1.0 / (omega * x_series)
        inductance = x_shunt / omega
        series_line = f"C1 n1 n2 {capacitance:.12g}"
        if shunt_at == "load":
            shunt_line = f"L1 n2 0 {inductance:.12g}"
        else:
            shunt_line = f"L1 n1 0 {inductance:.12g}"

    netlist = "\n".join(
        [
            "* L-section match, impedance looking into n1 with the load attached",
            series_line,
            shunt_line,
            f"Rload n2 0 {r_load:.12g}",
        ]
    )
    try:
        zin = input_impedance(netlist, frequency_hz, node="n1")
    except (NetlistError, ValueError) as exc:
        return {"status": "ERROR", "notes": [str(exc)], "spice_netlist": netlist}

    gamma = (zin - r_source) / (zin + r_source)
    relative = abs(zin - r_source) / r_source
    status = "SUCCESS" if relative < 1e-3 and abs(zin.imag) < 1e-3 * r_source else "ERROR"
    notes = [
        f"Q = {q_factor:.4f}. Shunt element is across the {shunt_at}.",
        f"Solved Zin = {zin.real:.6g}{zin.imag:+.6g}j ohm "
        f"(target {r_source:.6g} + 0j), |Gamma| = {abs(gamma):.4g}.",
    ]
    if status != "SUCCESS":
        notes.append("The L-network equations did not reproduce the requested source resistance.")
    return {
        "status": status,
        "kind": kind,
        "r_source_ohm": r_source,
        "r_load_ohm": r_load,
        "frequency_hz": frequency_hz,
        "q_factor": q_factor,
        "shunt_across": shunt_at,
        "inductance_h": inductance,
        "capacitance_f": capacitance,
        "x_series_ohm": x_series,
        "x_shunt_ohm": x_shunt,
        "zin_ohm": _complex_dict(zin),
        "reflection_mag": float(abs(gamma)),
        "spice_netlist": netlist,
        "notes": notes,
    }


def s_parameters(
    netlist: str,
    frequency_hz: float,
    z0: float = 50.0,
    port1: str = "in",
    port2: str = "out",
) -> Dict[str, Any]:
    """Grounded two-port S-parameters of ``netlist`` at one frequency.

    ``port1`` and ``port2`` are the port nodes, each referenced to ground.
    The netlist is the device under test only: no port terminations and no
    independent sources. Reference impedance ``z0`` is real and positive.

    With a source ``Vs = 2 V`` behind ``z0`` and the other port terminated in
    ``z0``, ``S11 = V1 - 1`` and ``S21 = V2``.
    """
    if frequency_hz <= 0 or z0 <= 0:
        raise ValueError("frequency_hz and z0 must be > 0.")
    if port1 == port2:
        raise ValueError("port1 and port2 must be different nodes.")
    try:
        parsed = parse_netlist(netlist)
    except (NetlistError, ValueError) as exc:
        return {"status": "ERROR", "notes": [str(exc)]}
    for element in parsed.elements:
        if element.name.upper()[:1] in {"V", "I"} and getattr(element, "ac_mag", 0):
            return {
                "status": "ERROR",
                "notes": [
                    f"{element.name} is an independent source. "
                    "Pass the bare two-port; the reference resistors are added here."
                ],
            }

    def column(driven: str, other: str, source_name: str) -> complex:
        driven_src = f"n_{source_name}"
        augmented = "\n".join(
            [
                netlist.rstrip(),
                f"V{source_name} {driven_src} 0 AC 2",
                f"R{source_name}s {driven_src} {driven} {z0:.12g}",
                f"R{source_name}l {other} 0 {z0:.12g}",
            ]
        )
        v_driven = CircuitSimulator.ac_voltage(augmented, frequency_hz, driven)
        v_other = CircuitSimulator.ac_voltage(augmented, frequency_hz, other)
        # Vs = 2 → S11 = V1 - 1, S21 = V2. See Pozar / the voltage-wave definition.
        return v_driven - 1.0, v_other

    try:
        s11, s21 = column(port1, port2, "p1")
        s22, s12 = column(port2, port1, "p2")
    except (NetlistError, ValueError) as exc:
        return {
            "status": "ERROR",
            "notes": [
                f"S-parameter solve failed: {exc}. "
                "Both port nodes need a path through the network; a floating port is rejected."
            ],
        }

    return {
        "status": "SUCCESS",
        "frequency_hz": frequency_hz,
        "z0_ohm": z0,
        "port1": port1,
        "port2": port2,
        "S11": _complex_dict(s11),
        "S21": _complex_dict(s21),
        "S12": _complex_dict(s12),
        "S22": _complex_dict(s22),
        "notes": [
            "S-parameters are referenced to ground at both ports. "
            "They are not generalized S-parameters of a floating series element with a separate return."
        ],
    }


def format_complex(value: complex, digits: int = 4) -> str:
    sign = "+" if value.imag >= 0 else "-"
    return f"{value.real:.{digits}g} {sign} {abs(value.imag):.{digits}g}j"
