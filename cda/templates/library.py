"""Parametric synthesis closed on the modified-nodal solver.

Each topology does the same loop: compute an ideal part, snap it to the IEC
grid, simulate the netlist, and move to a neighboring grid value while the
simulated error is outside the requested tolerance. The cutoff, notch, or gain
in the result is the simulated value. ``status`` is ``SUCCESS`` only when that
value is inside tolerance. A design that cannot get there is
``TOLERANCE_NOT_MET`` and still carries the real simulation.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Tuple

from cda.engine.components import (
    ESeries,
    capacitor_description,
    format_engineering_unit,
    resistor_description,
    series_tolerance_percent,
    snap_component_value,
    standard_neighbors,
)
from cda.engine.kicad import (
    AD620_PINS,
    CAP_0603,
    CAP_0805,
    DUAL_OPAMP_PINS,
    HDR2,
    HDR3,
    IND_0805,
    RES_0603,
    RES_0805,
    SOIC8,
    ComponentItem,
    KiCadExporter,
)
from cda.engine.realize import Realization, realize_value, stamp_realization
from cda.engine.schematic import SchematicRenderer
from cda.engine.spice import CircuitSimulator


def _as_series(series: ESeries | str) -> str:
    if isinstance(series, ESeries):
        return series.value
    key = str(series).upper()
    if key not in {"E12", "E24", "E96"}:
        raise ValueError(f"Unknown IEC series {series!r}. Use E12, E24, or E96.")
    return key


def _default_tolerance(series: str) -> float:
    """Percent. Slightly wider than a single grid step so a nearest part can pass.

    E96 steps are about 2.4% apart, so a 1% window is not always reachable.
    The customary stock tolerance is still what the BOM description says.
    """
    return {"E12": 12.0, "E24": 6.0, "E96": 2.0}[series]


def _fmt(value: float, kind: str) -> str:
    return format_engineering_unit(value, kind)


def _snap(value: float, series: str, kind: str) -> float:
    return float(snap_component_value(value, series=series, component_type=kind)["standard_value"])


def _ac_line(center_hz: float, decades: float = 2.0) -> str:
    start = max(center_hz / (10 ** decades), 0.01)
    stop = center_hz * (10 ** decades)
    return f".ac dec 40 {start:.8g} {stop:.8g}"


def closed_loop_value(
    ideal: float,
    series: str,
    component_type: str,
    measure: Callable[[float], Optional[float]],
    target: float,
    tolerance_percent: float,
    *,
    inverse: bool = True,
    max_iterations: int = 8,
) -> Dict[str, Any]:
    """Snap, measure, and step along the E-series until ``measure`` is in tolerance.

    ``inverse=True`` means the measured quantity scales as ``1 / value``
    (a cutoff set by a resistor or a capacitor). The returned value is a grid
    value that was actually simulated, never an ideal number that was not built.
    """
    if target == 0:
        raise ValueError("target must be non-zero")
    guess = ideal
    seen: List[float] = []
    history: List[Dict[str, Any]] = []
    best: Optional[Dict[str, Any]] = None
    for _ in range(max_iterations):
        snapped = _snap(guess, series, component_type)
        if snapped in seen:
            neighbors = [v for v in standard_neighbors(snapped, series, radius=1) if v not in seen]
            if best is None or not neighbors:
                break
            want_larger = (best["measured"] > target) if inverse else (best["measured"] < target)
            stepped = [v for v in neighbors if (v > snapped) == want_larger]
            if not stepped:
                break
            snapped = stepped[0]
        seen.append(snapped)
        measured = measure(snapped)
        if measured is None or not math.isfinite(measured):
            history.append({"value": snapped, "measured": None, "error_percent": None})
            break
        error = (measured - target) / target * 100.0
        record = {
            "value": snapped,
            "measured": measured,
            "error_percent": error,
            "iteration": len(history) + 1,
        }
        history.append(record)
        if best is None or abs(error) < abs(best["error_percent"]):
            best = record
        if abs(error) <= tolerance_percent:
            break
        if measured == 0:
            break
        if inverse:
            guess = snapped * (measured / target)
        else:
            guess = snapped * (target / measured)
    if best is None:
        return {
            "value": None,
            "measured": None,
            "error_percent": None,
            "converged": False,
            "iterations": len(history),
            "history": history,
        }
    best["converged"] = abs(best["error_percent"]) <= tolerance_percent
    best["iterations"] = len(history)
    best["history"] = history
    return best


def _resistor_item(ref: str, value: float, series: str, footprint: str = RES_0805) -> ComponentItem:
    return ComponentItem(ref, _fmt(value, "resistor"), footprint, resistor_description(series))


def _capacitor_item(
    ref: str,
    value: float,
    series: str,
    footprint: str = CAP_0805,
    dielectric: Optional[str] = None,
) -> ComponentItem:
    return ComponentItem(
        ref,
        _fmt(value, "capacitor"),
        footprint,
        capacitor_description(value, series, dielectric),
    )


def _header(ref: str, pins: int, value: str) -> ComponentItem:
    return ComponentItem(
        ref,
        value,
        HDR2 if pins == 2 else HDR3,
        f"{pins}-pin header",
        pins=pins,
        part=f"Conn_01x{pins:02d}",
        lib="Connector",
    )


def _opamp_item(ref: str, value: str, description: str) -> ComponentItem:
    return ComponentItem(
        ref,
        value,
        SOIC8,
        description,
        pins=8,
        lib="Amplifier_Operational",
        part="OpAmp_Dual" if "620" not in value else "Instrumentation_Amp",
    )


def _finish(
    *,
    status: str,
    topology: str,
    components_bom: List[ComponentItem],
    nets: Dict[str, List[str]],
    project: str,
    extra: Dict[str, Any],
) -> Dict[str, Any]:
    result = {
        "status": status,
        "topology": topology,
        "bom_table": KiCadExporter.generate_bom_markdown(components_bom),
        "bom_csv": KiCadExporter.generate_bom_csv(components_bom),
        "kicad_netlist": KiCadExporter.generate_kicad_netlist(project, components_bom, nets),
    }
    result.update(extra)
    return result


def _group_nets(terminals: List[Tuple[str, str, str]], extra: Optional[Dict[str, List[str]]] = None) -> Dict[str, List[str]]:
    nets: Dict[str, List[str]] = {}
    for ref, pin, node in terminals:
        name = "GND" if node == "0" else node
        nets.setdefault(name, []).append(f"{ref}:{pin}")
    for name, pins in (extra or {}).items():
        key = "GND" if name in {"0", "GND"} else name
        nets.setdefault(key, []).extend(pins)
    return nets


def synthesize_rc_lowpass(
    fc_hz: float,
    c_preferred: float = 100e-9,
    series: ESeries | str = ESeries.E24,
    tolerance_percent: Optional[float] = None,
) -> Dict[str, Any]:
    """1st-order passive RC lowpass. The reported cutoff is simulated."""
    series = _as_series(series)
    tolerance = _default_tolerance(series) if tolerance_percent is None else tolerance_percent
    capacitor = _snap(c_preferred, series, "capacitor")

    def measure(resistance: float) -> Optional[float]:
        sim = CircuitSimulator.simulate_netlist(_rc_netlist(resistance, capacitor, fc_hz, highpass=False))
        if sim.status != "SUCCESS":
            return None
        return sim.cutoff_freq_hz

    ideal_r = 1.0 / (2.0 * math.pi * fc_hz * capacitor)
    loop = closed_loop_value(ideal_r, series, "resistor", measure, fc_hz, tolerance, inverse=True)
    return _rc_result(loop, capacitor, fc_hz, series, tolerance, highpass=False)


def synthesize_rc_highpass(
    fc_hz: float,
    c_preferred: float = 100e-9,
    series: ESeries | str = ESeries.E24,
    tolerance_percent: Optional[float] = None,
) -> Dict[str, Any]:
    """1st-order passive RC highpass (series C, shunt R). The reported cutoff is simulated."""
    series = _as_series(series)
    tolerance = _default_tolerance(series) if tolerance_percent is None else tolerance_percent
    capacitor = _snap(c_preferred, series, "capacitor")

    def measure(resistance: float) -> Optional[float]:
        sim = CircuitSimulator.simulate_netlist(_rc_netlist(resistance, capacitor, fc_hz, highpass=True))
        if sim.status != "SUCCESS":
            return None
        return sim.cutoff_freq_hz

    ideal_r = 1.0 / (2.0 * math.pi * fc_hz * capacitor)
    loop = closed_loop_value(ideal_r, series, "resistor", measure, fc_hz, tolerance, inverse=True)
    return _rc_result(loop, capacitor, fc_hz, series, tolerance, highpass=True)


def _rc_netlist(resistance: float, capacitor: float, fc_hz: float, highpass: bool) -> str:
    r_text = _fmt(resistance, "resistor")
    c_text = _fmt(capacitor, "capacitor")
    if highpass:
        body = f"C1 in out {c_text}\nR1 out 0 {r_text}"
        title = "1st-order RC highpass"
    else:
        body = f"R1 in out {r_text}\nC1 out 0 {c_text}"
        title = "1st-order RC lowpass"
    return f"* {title}\nVin in 0 AC 1\n{body}\n{_ac_line(fc_hz)}\n.end\n"


def _rc_result(loop, capacitor, fc_hz, series, tolerance, highpass: bool) -> Dict[str, Any]:
    if loop["value"] is None:
        return {"status": "ERROR", "topology": "RC", "notes": ["Closed loop produced no solvable netlist."]}
    resistance = float(loop["value"])
    netlist = _rc_netlist(resistance, capacitor, fc_hz, highpass)
    sim = CircuitSimulator.simulate_netlist(netlist)
    simulated = sim.cutoff_freq_hz
    error = None if simulated is None else (simulated - fc_hz) / fc_hz * 100.0
    status = "SUCCESS" if loop["converged"] and sim.status == "SUCCESS" else (
        "ERROR" if sim.status != "SUCCESS" else "TOLERANCE_NOT_MET"
    )
    r_item = _resistor_item("R1", resistance, series, RES_0603)
    c_item = _capacitor_item("C1", capacitor, series, CAP_0603)
    j_in = _header("J1", 2, "Input")
    j_out = _header("J2", 2, "Output")
    if highpass:
        terminals = [("C1", "1", "Vin"), ("C1", "2", "Vout"), ("R1", "1", "Vout"), ("R1", "2", "GND")]
    else:
        terminals = [("R1", "1", "Vin"), ("R1", "2", "Vout"), ("C1", "1", "Vout"), ("C1", "2", "GND")]
    nets = _group_nets(terminals, {"Vin": ["J1:1"], "Vout": ["J2:1"], "GND": ["J1:2", "J2:2"]})
    kind = "highpass" if highpass else "lowpass"
    svg = SchematicRenderer.render_rc_filter(r_val=r_item.value, c_val=c_item.value) if not highpass else ""
    return _finish(
        status=status,
        topology=f"1st-Order Passive RC {kind}",
        components_bom=[j_in, r_item, c_item, j_out],
        nets=nets,
        project=f"RC_{kind}",
        extra={
            "target_cutoff_hz": fc_hz,
            "actual_cutoff_hz": None if simulated is None else round(simulated, 4),
            "error_percent": None if error is None else round(error, 3),
            "cutoff_error_percent": None if error is None else round(error, 3),
            "tolerance_percent": tolerance,
            "converged": bool(loop["converged"]),
            "iterations": loop["iterations"],
            "components": {
                "R": snap_component_value(resistance, series=series, component_type="resistor"),
                "C": snap_component_value(capacitor, series=series, component_type="capacitor"),
            },
            "spice_netlist": netlist,
            "simulation": sim.to_dict(),
            "schematic_svg": svg,
            "notes": [
                "actual_cutoff_hz is the simulated -3 dB frequency of the netlist, after the snap/simulate loop.",
                *sim.notes,
            ],
        },
    )


def synthesize_sallen_key_lowpass(
    fc_target_hz: float,
    q_factor: float = 0.7071,
    c_preferred: float = 10e-9,
    series: ESeries | str = ESeries.E24,
    tolerance_percent: Optional[float] = None,
) -> Dict[str, Any]:
    """Unity-gain Sallen-Key lowpass. Cutoff is the simulated -3 dB frequency."""
    if q_factor <= 0:
        raise ValueError("q_factor must be > 0")
    series = _as_series(series)
    tolerance = _default_tolerance(series) if tolerance_percent is None else tolerance_percent
    c2 = _snap(c_preferred, series, "capacitor")
    c1 = _snap(4.0 * (q_factor ** 2) * c2, series, "capacitor")

    def measure(resistance: float) -> Optional[float]:
        sim = CircuitSimulator.simulate_netlist(_sallen_netlist(resistance, c1, c2, fc_target_hz))
        if sim.status != "SUCCESS":
            return None
        return sim.cutoff_freq_hz

    ideal_r = 1.0 / (2.0 * math.pi * fc_target_hz * math.sqrt(c1 * c2))
    loop = closed_loop_value(ideal_r, series, "resistor", measure, fc_target_hz, tolerance, inverse=True)
    if not loop["converged"]:
        # The capacitor ratio sets Q. Try the neighboring capacitors and keep the best.
        best_loop = loop
        best_pair = (c1, c2)
        for c2_try in standard_neighbors(c2, series, radius=2):
            c1_try = _snap(4.0 * (q_factor ** 2) * c2_try, series, "capacitor")
            ideal = 1.0 / (2.0 * math.pi * fc_target_hz * math.sqrt(c1_try * c2_try))

            def measure_try(resistance: float, c1_fixed=c1_try, c2_fixed=c2_try) -> Optional[float]:
                sim = CircuitSimulator.simulate_netlist(
                    _sallen_netlist(resistance, c1_fixed, c2_fixed, fc_target_hz)
                )
                return None if sim.status != "SUCCESS" else sim.cutoff_freq_hz

            trial = closed_loop_value(ideal, series, "resistor", measure_try, fc_target_hz, tolerance)
            if trial["value"] is None:
                continue
            if best_loop["value"] is None or abs(trial["error_percent"]) < abs(best_loop["error_percent"]):
                best_loop = trial
                best_pair = (c1_try, c2_try)
            if trial["converged"]:
                best_loop = trial
                best_pair = (c1_try, c2_try)
                break
        loop = best_loop
        c1, c2 = best_pair
    if loop["value"] is None:
        return {"status": "ERROR", "topology": "Sallen-Key", "notes": ["No solvable Sallen-Key candidate."]}
    resistance = float(loop["value"])
    netlist = _sallen_netlist(resistance, c1, c2, fc_target_hz)
    sim = CircuitSimulator.simulate_netlist(netlist)
    simulated = sim.cutoff_freq_hz
    error = None if simulated is None else (simulated - fc_target_hz) / fc_target_hz * 100.0
    status = "SUCCESS" if sim.status == "SUCCESS" and loop["converged"] else (
        "ERROR" if sim.status != "SUCCESS" else "TOLERANCE_NOT_MET"
    )
    r1 = _resistor_item("R1", resistance, series)
    r2 = _resistor_item("R2", resistance, series)
    c1_item = _capacitor_item("C1", c1, series)
    c2_item = _capacitor_item("C2", c2, series)
    opamp = _opamp_item("U1", "TL072", "Dual JFET op-amp, unity-gain Sallen-Key section on pins 1-3")
    parts = [ _header("J1", 2, "Input"), r1, r2, c1_item, c2_item, opamp, _header("J2", 2, "Output"), _header("J3", 3, "Power") ]
    nets = {
        "Vin": ["J1:1", "R1:1"],
        "N1": ["R1:2", "R2:1", "C1:1"],
        "N2": ["R2:2", "C2:1", f"U1:{DUAL_OPAMP_PINS['in+']}"],
        "Vout": ["C1:2", f"U1:{DUAL_OPAMP_PINS['out1']}", f"U1:{DUAL_OPAMP_PINS['in-']}", "J2:1"],
        "GND": ["C2:2", "J1:2", "J2:2", "J3:3", f"U1:{DUAL_OPAMP_PINS['in2+']}"],
        "VCC": ["J3:1", f"U1:{DUAL_OPAMP_PINS['v+']}"],
        "VEE": ["J3:2", f"U1:{DUAL_OPAMP_PINS['v-']}"],
        "NC_U1B": [f"U1:{DUAL_OPAMP_PINS['in2-']}", f"U1:{DUAL_OPAMP_PINS['out2']}"],
    }
    svg = SchematicRenderer.render_sallen_key(r1.value, r2.value, c1_item.value, c2_item.value)
    return _finish(
        status=status,
        topology="Sallen-Key Active Lowpass (2nd Order)",
        components_bom=parts,
        nets=nets,
        project="Sallen_Key_Lowpass",
        extra={
            "target_cutoff_hz": fc_target_hz,
            "actual_cutoff_hz": None if simulated is None else round(simulated, 4),
            "cutoff_error_percent": None if error is None else round(error, 3),
            "error_percent": None if error is None else round(error, 3),
            "tolerance_percent": tolerance,
            "converged": bool(loop["converged"]),
            "iterations": loop["iterations"],
            "q_factor": q_factor,
            "components": {
                "R1": snap_component_value(resistance, series=series, component_type="resistor"),
                "R2": snap_component_value(resistance, series=series, component_type="resistor"),
                "C1": snap_component_value(c1, series=series, component_type="capacitor"),
                "C2": snap_component_value(c2, series=series, component_type="capacitor"),
                "OpAmp": "TL072 (section A, unity-gain buffer)",
            },
            "spice_netlist": netlist,
            "simulation": sim.to_dict(),
            "schematic_svg": svg,
            "notes": [
                "The op-amp is a finite-gain follower (A0 = 1e5), not an ideal equation.",
                "U1 pin 4 is VEE and pin 8 is VCC. The signal ground is a separate net.",
                "The unused amplifier (pins 5, 6, 7) is tied as a unity follower on ground.",
            ],
        },
    )


def _sallen_netlist(resistance: float, c1: float, c2: float, fc_hz: float) -> str:
    return "\n".join([
        f"* Sallen-Key unity-gain lowpass, target {fc_hz:.8g} Hz",
        "Vin in 0 AC 1",
        f"R1 in n1 {_fmt(resistance, 'resistor')}",
        f"R2 n1 n2 {_fmt(resistance, 'resistor')}",
        f"C1 n1 out {_fmt(c1, 'capacitor')}",
        f"C2 n2 0 {_fmt(c2, 'capacitor')}",
        "OA1 out n2 out A0=1e5",
        _ac_line(fc_hz),
        ".end",
        "",
    ])


def synthesize_twin_t_notch(
    f_notch_hz: float = 50.0,
    c_target: float = 100e-9,
    series: ESeries | str = ESeries.E24,
    tolerance_percent: Optional[float] = None,
    min_attenuation_db: float = -45.0,
) -> Dict[str, Any]:
    """Active twin-T notch. Center and depth come from the MNA sweep.

    R/2 and 2C are realized with one part or two matched parts when a single
    grid value cannot keep the bridge balanced. The design succeeds when the
    simulated notch is within ``tolerance_percent`` of the target and the
    simulated attenuation at the target frequency is at least ``min_attenuation_db``.
    """
    series = _as_series(series)
    tolerance = _default_tolerance(series) if tolerance_percent is None else tolerance_percent
    candidates = []
    for capacitor in standard_neighbors(c_target, series, radius=12):
        ideal_r = 1.0 / (2.0 * math.pi * f_notch_hz * capacitor)
        for resistance in standard_neighbors(ideal_r, series, radius=4):
            shunt_r = realize_value(resistance / 2.0, series, prefer="exact", component_type="resistor")
            shunt_c = realize_value(2.0 * capacitor, series, prefer="exact", component_type="capacitor")
            f_est = 1.0 / (2.0 * math.pi * resistance * capacitor)
            freq_err = abs(f_est - f_notch_hz) / f_notch_hz
            ratio_r = abs(shunt_r.equivalent - resistance / 2.0) / (resistance / 2.0)
            ratio_c = abs(shunt_c.equivalent - 2.0 * capacitor) / (2.0 * capacitor)
            candidates.append({
                "R": resistance,
                "C": capacitor,
                "shunt_r": shunt_r,
                "shunt_c": shunt_c,
                "score": freq_err + 8.0 * (ratio_r + ratio_c),
                "parts": _part_count(shunt_r) + _part_count(shunt_c),
            })
    candidates.sort(key=lambda item: (item["score"], item["parts"]))
    best: Optional[Dict[str, Any]] = None
    iterations = 0
    seen_keys = set()
    for candidate in candidates:
        key = (
            candidate["R"], candidate["C"],
            candidate["shunt_r"].parts, candidate["shunt_c"].parts,
            candidate["shunt_r"].connection, candidate["shunt_c"].connection,
        )
        if key in seen_keys:
            continue
        seen_keys.add(key)
        if iterations >= 10:
            break
        iterations += 1
        netlist = _twin_t_netlist(candidate, f_notch_hz)
        sim = CircuitSimulator.simulate_netlist(netlist, probe_hz=f_notch_hz, points=24)
        if sim.status != "SUCCESS" or sim.response_type != "notch" or sim.notch_freq_hz is None:
            continue
        attenuation = sim.probe_magnitude_db
        if attenuation is None:
            continue
        relative = attenuation - (sim.passband_gain_db or 0.0)
        freq_error = (sim.notch_freq_hz - f_notch_hz) / f_notch_hz * 100.0
        rank = (relative, abs(freq_error), candidate["parts"])
        record = {
            "candidate": candidate,
            "sim": sim,
            "netlist": netlist,
            "attenuation_db": relative,
            "freq_error": freq_error,
            "rank": rank,
        }
        if best is None or rank < best["rank"]:
            best = record
        if relative <= min_attenuation_db and abs(freq_error) <= tolerance:
            break
    if best is None:
        return {
            "status": "ERROR",
            "topology": "Twin-T",
            "notes": ["No twin-T candidate simulated as a notch. Nothing was reported as a success."],
            "iterations": iterations,
        }
    # Re-simulate the winner on the netlist's own .ac grid so the stored plot is the fine sweep.
    sim = CircuitSimulator.simulate_netlist(best["netlist"], probe_hz=f_notch_hz)
    candidate = best["candidate"]
    attenuation = (sim.probe_magnitude_db or 0.0) - (sim.passband_gain_db or 0.0)
    freq_error = None if sim.notch_freq_hz is None else (sim.notch_freq_hz - f_notch_hz) / f_notch_hz * 100.0
    meets = (
        sim.status == "SUCCESS"
        and sim.response_type == "notch"
        and freq_error is not None
        and abs(freq_error) <= tolerance
        and attenuation <= min_attenuation_db
    )
    status = "SUCCESS" if meets else ("ERROR" if sim.status != "SUCCESS" else "TOLERANCE_NOT_MET")
    bom, nets = _twin_t_manufacturing(candidate, series)
    series_r = _fmt(candidate["R"], "resistor")
    series_c = _fmt(candidate["C"], "capacitor")
    svg = SchematicRenderer.render_twin_t_notch(
        r_val=series_r,
        c_val=series_c,
        r_shunt_val=_realization_label(candidate["shunt_r"], "resistor"),
        c_shunt_val=_realization_label(candidate["shunt_c"], "capacitor"),
    )
    return _finish(
        status=status,
        topology=f"Active Twin-T Notch Filter ({f_notch_hz:g} Hz)",
        components_bom=bom,
        nets=nets,
        project="Twin_T_Notch",
        extra={
            "target_notch_hz": f_notch_hz,
            "actual_notch_hz": None if sim.notch_freq_hz is None else round(sim.notch_freq_hz, 4),
            "error_percent": None if freq_error is None else round(freq_error, 3),
            "notch_depth_db": sim.notch_depth_db,
            "attenuation_at_target_db": None if sim.probe_magnitude_db is None else round(attenuation, 2),
            "min_attenuation_db": min_attenuation_db,
            "tolerance_percent": tolerance,
            "converged": meets,
            "iterations": iterations,
            "components": _twin_t_component_dict(candidate, series),
            "spice_netlist": best["netlist"],
            "simulation": sim.to_dict(),
            "schematic_svg": svg,
            "notes": [
                "actual_notch_hz and notch_depth_db are read from the MNA sweep, not from 1/(2πRC).",
                "attenuation_at_target_db is the simulated gain at the requested frequency, relative to the passband.",
                "A balanced notch can sit on the numerical floor (deeper than -120 dB). That floor is reported as-is.",
                *sim.notes,
            ],
        },
    )


def _part_count(realization: Realization) -> int:
    return len(realization.parts)


def _realization_label(realization: Realization, kind: str) -> str:
    texts = [_fmt(part, kind) for part in realization.parts]
    if realization.connection == "single":
        return texts[0]
    joiner = " || " if realization.connection == "parallel" else " + "
    return joiner.join(texts)


def _twin_t_netlist(candidate: Dict[str, Any], f_notch_hz: float) -> str:
    resistance = candidate["R"]
    capacitor = candidate["C"]
    lines = [
        f"* Active twin-T notch, target {f_notch_hz:.8g} Hz",
        "Vin in 0 AC 1",
        f"R1 in mr {_fmt(resistance, 'resistor')}",
        f"R2 mr nt {_fmt(resistance, 'resistor')}",
    ]
    lines.extend(_spice_realization("C3", candidate["shunt_c"], "mr", "0", "capacitor"))
    lines.append(f"C1 in mc {_fmt(capacitor, 'capacitor')}")
    lines.append(f"C2 mc nt {_fmt(capacitor, 'capacitor')}")
    lines.extend(_spice_realization("R3", candidate["shunt_r"], "mc", "0", "resistor"))
    lines.append("OA1 out nt out A0=1e5")
    lines.append(_ac_line(f_notch_hz, decades=2.5))
    lines.append(".end")
    return "\n".join(lines) + "\n"


def _spice_realization(ref: str, realization: Realization, n1: str, n2: str, kind: str) -> List[str]:
    formatted = [_fmt(part, kind) for part in realization.parts]
    return stamp_realization(ref, realization, n1, n2, formatted, letter=kind[:1].upper())


def _bom_realization(ref: str, realization: Realization, series: str, kind: str, footprint: str, dielectric: Optional[str] = None) -> List[ComponentItem]:
    refs = [ref] if realization.connection == "single" else [f"{ref}a", f"{ref}b"]
    items = []
    for name, value in zip(refs, realization.parts):
        if kind == "resistor":
            items.append(_resistor_item(name, value, series, footprint))
        else:
            items.append(_capacitor_item(name, value, series, footprint, dielectric=dielectric))
    return items


def _terminals_for(ref: str, realization: Realization, n1: str, n2: str) -> List[Tuple[str, str, str]]:
    if realization.connection == "single":
        return [(ref, "1", n1), (ref, "2", n2)]
    if realization.connection == "parallel":
        return [
            (f"{ref}a", "1", n1), (f"{ref}a", "2", n2),
            (f"{ref}b", "1", n1), (f"{ref}b", "2", n2),
        ]
    mid = f"n_{ref}"
    return [
        (f"{ref}a", "1", n1), (f"{ref}a", "2", mid),
        (f"{ref}b", "1", mid), (f"{ref}b", "2", n2),
    ]


def _twin_t_manufacturing(candidate: Dict[str, Any], series: str) -> Tuple[List[ComponentItem], Dict[str, List[str]]]:
    film = "film"
    items: List[ComponentItem] = [
        _header("J1", 2, "Input"),
        _resistor_item("R1", candidate["R"], series),
        _resistor_item("R2", candidate["R"], series),
        _capacitor_item("C1", candidate["C"], series, dielectric=film),
        _capacitor_item("C2", candidate["C"], series, dielectric=film),
    ]
    items.extend(_bom_realization("R3", candidate["shunt_r"], series, "resistor", RES_0805))
    items.extend(_bom_realization("C3", candidate["shunt_c"], series, "capacitor", CAP_0805, dielectric=film))
    items.append(_opamp_item("U1", "OPA1612", "Dual audio op-amp used as a unity-gain buffer on pins 1-3"))
    items.append(_header("J2", 2, "Output"))
    items.append(_header("J3", 3, "Power"))
    terminals: List[Tuple[str, str, str]] = [
        ("R1", "1", "Vin"), ("R1", "2", "mr"),
        ("R2", "1", "mr"), ("R2", "2", "nt"),
        ("C1", "1", "Vin"), ("C1", "2", "mc"),
        ("C2", "1", "mc"), ("C2", "2", "nt"),
    ]
    terminals.extend(_terminals_for("R3", candidate["shunt_r"], "mc", "GND"))
    terminals.extend(_terminals_for("C3", candidate["shunt_c"], "mr", "GND"))
    extra = {
        "Vin": ["J1:1"],
        "nt": [f"U1:{DUAL_OPAMP_PINS['in+']}"],
        "Vout": [f"U1:{DUAL_OPAMP_PINS['out1']}", f"U1:{DUAL_OPAMP_PINS['in-']}", "J2:1"],
        "GND": ["J1:2", "J2:2", "J3:3", f"U1:{DUAL_OPAMP_PINS['in2+']}"],
        "VCC": ["J3:1", f"U1:{DUAL_OPAMP_PINS['v+']}"],
        "VEE": ["J3:2", f"U1:{DUAL_OPAMP_PINS['v-']}"],
        "NC_U1B": [f"U1:{DUAL_OPAMP_PINS['in2-']}", f"U1:{DUAL_OPAMP_PINS['out2']}"],
    }
    return items, _group_nets(terminals, extra)


def _twin_t_component_dict(candidate: Dict[str, Any], series: str) -> Dict[str, Any]:
    return {
        "R": snap_component_value(candidate["R"], series=series, component_type="resistor"),
        "R_shunt": {
            "connection": candidate["shunt_r"].connection,
            "parts": [_fmt(part, "resistor") for part in candidate["shunt_r"].parts],
            "equivalent": candidate["shunt_r"].equivalent,
            "formatted": _realization_label(candidate["shunt_r"], "resistor"),
        },
        "C": snap_component_value(candidate["C"], series=series, component_type="capacitor"),
        "C_shunt": {
            "connection": candidate["shunt_c"].connection,
            "parts": [_fmt(part, "capacitor") for part in candidate["shunt_c"].parts],
            "equivalent": candidate["shunt_c"].equivalent,
            "formatted": _realization_label(candidate["shunt_c"], "capacitor"),
        },
        "OpAmp": "OPA1612 unity-gain buffer",
    }


def synthesize_rlc_bandpass(
    f0_hz: float,
    q_factor: float = 10.0,
    c_preferred: float = 10e-9,
    series: ESeries | str = ESeries.E24,
    tolerance_percent: Optional[float] = None,
) -> Dict[str, Any]:
    """Series-R, parallel-LC bandpass. Center frequency is the simulated peak."""
    if q_factor <= 0:
        raise ValueError("q_factor must be > 0")
    series = _as_series(series)
    tolerance = _default_tolerance(series) if tolerance_percent is None else tolerance_percent
    capacitor = _snap(c_preferred, series, "capacitor")
    omega = 2.0 * math.pi * f0_hz
    # R sets Q of the parallel tank: Q = R * sqrt(C/L) = R / (ω0 L), and L = 1/(ω0^2 C).
    inductance_ideal = 1.0 / (omega ** 2 * capacitor)

    def measure(inductance: float) -> Optional[float]:
        resistance = _snap(q_factor * omega * inductance, series, "resistor")
        sim = CircuitSimulator.simulate_netlist(_rlc_netlist(resistance, inductance, capacitor, f0_hz))
        if sim.status != "SUCCESS":
            return None
        return sim.center_freq_hz or sim.cutoff_freq_hz

    loop = closed_loop_value(
        inductance_ideal, series, "inductor", measure, f0_hz, tolerance, inverse=True
    )
    if loop["value"] is None:
        return {"status": "ERROR", "topology": "RLC bandpass", "notes": ["No solvable RLC candidate."]}
    inductance = float(loop["value"])
    resistance = _snap(q_factor * omega * inductance, series, "resistor")
    netlist = _rlc_netlist(resistance, inductance, capacitor, f0_hz)
    sim = CircuitSimulator.simulate_netlist(netlist)
    center = sim.center_freq_hz or sim.cutoff_freq_hz
    error = None if center is None else (center - f0_hz) / f0_hz * 100.0
    converged = error is not None and abs(error) <= tolerance and sim.response_type == "bandpass"
    status = "SUCCESS" if sim.status == "SUCCESS" and converged else (
        "ERROR" if sim.status != "SUCCESS" else "TOLERANCE_NOT_MET"
    )
    items = [
        _header("J1", 2, "Input"),
        _resistor_item("R1", resistance, series),
        ComponentItem("L1", _fmt(inductance, "inductor"), IND_0805, f"inductor, IEC {series} grid"),
        _capacitor_item("C1", capacitor, series),
        _header("J2", 2, "Output"),
    ]
    nets = {
        "Vin": ["J1:1", "R1:1"],
        "Vout": ["R1:2", "L1:1", "C1:1", "J2:1"],
        "GND": ["L1:2", "C1:2", "J1:2", "J2:2"],
    }
    return _finish(
        status=status,
        topology="Parallel-LC Bandpass (series feed resistor)",
        components_bom=items,
        nets=nets,
        project="RLC_Bandpass",
        extra={
            "target_cutoff_hz": f0_hz,
            "actual_cutoff_hz": None if center is None else round(center, 4),
            "center_freq_hz": None if center is None else round(center, 4),
            "error_percent": None if error is None else round(error, 3),
            "cutoff_error_percent": None if error is None else round(error, 3),
            "bandwidth_hz": sim.bandwidth_hz,
            "q_factor": q_factor,
            "tolerance_percent": tolerance,
            "converged": converged,
            "iterations": loop["iterations"],
            "components": {
                "R": snap_component_value(resistance, series=series, component_type="resistor"),
                "L": snap_component_value(inductance, series=series, component_type="inductor"),
                "C": snap_component_value(capacitor, series=series, component_type="capacitor"),
            },
            "spice_netlist": netlist,
            "simulation": sim.to_dict(),
            "schematic_svg": "",
            "notes": [
                "Center frequency is the frequency of peak |Vout/Vin| from the MNA sweep.",
                *sim.notes,
            ],
        },
    )


def _rlc_netlist(resistance: float, inductance: float, capacitor: float, f0_hz: float) -> str:
    return "\n".join([
        f"* Parallel LC bandpass, target {f0_hz:.8g} Hz",
        "Vin in 0 AC 1",
        f"R1 in out {_fmt(resistance, 'resistor')}",
        f"L1 out 0 {_fmt(inductance, 'inductor')}",
        f"C1 out 0 {_fmt(capacitor, 'capacitor')}",
        _ac_line(f0_hz),
        ".end",
        "",
    ])


def synthesize_instrumentation_amp(
    gain: float = 100.0,
    r_internal: float = 49400.0,
    series: ESeries | str = ESeries.E96,
    tolerance_percent: Optional[float] = None,
) -> Dict[str, Any]:
    """AD620-style 3-op-amp instrumentation amplifier.

    The gain ``1 + 49.4 kΩ / Rg`` is not trusted on its own. Rg is snapped, the
    discrete equivalent (two input op-amps plus a unity difference amplifier)
    is solved, and Rg is walked along the grid until the simulated gain is
    inside tolerance. The internal 24.7 kΩ resistors are marked ``CDA_FIXED``
    so a Monte Carlo run perturbs only the external gain resistor.
    """
    if gain <= 1.0:
        raise ValueError("Instrumentation amplifier gain must be strictly > 1.0.")
    series = _as_series(series)
    tolerance = _default_tolerance(series) if tolerance_percent is None else tolerance_percent
    ideal = r_internal / (gain - 1.0)

    def measure(rg: float) -> Optional[float]:
        sim = CircuitSimulator.simulate_netlist(_inamp_netlist(rg, r_internal))
        if sim.status != "SUCCESS":
            return None
        return sim.gain_linear

    guess = ideal
    seen: List[float] = []
    history: List[Dict[str, Any]] = []
    best: Optional[Dict[str, Any]] = None
    for _ in range(8):
        snapped = _snap(guess, series, "resistor")
        if snapped in seen:
            break
        seen.append(snapped)
        measured = measure(snapped)
        if measured is None:
            break
        error = (measured - gain) / gain * 100.0
        record = {"value": snapped, "measured": measured, "error_percent": error}
        history.append(record)
        if best is None or abs(error) < abs(best["error_percent"]):
            best = record
        if abs(error) <= tolerance:
            break
        if measured <= 1.0:
            break
        guess = snapped * (measured - 1.0) / (gain - 1.0)
    if best is None:
        return {"status": "ERROR", "topology": "Instrumentation amplifier", "notes": ["In-amp solve failed."]}
    rg = float(best["value"])
    netlist = _inamp_netlist(rg, r_internal)
    sim = CircuitSimulator.simulate_netlist(netlist)
    simulated = sim.gain_linear
    error = None if simulated is None else (simulated - gain) / gain * 100.0
    converged = error is not None and abs(error) <= tolerance
    status = "SUCCESS" if sim.status == "SUCCESS" and converged else (
        "ERROR" if sim.status != "SUCCESS" else "TOLERANCE_NOT_MET"
    )
    rg_item = _resistor_item("Rg", rg, series)
    # Supply decoupling is on the board netlist. It is not in the signal model.
    decap = ComponentItem("C1", "100 nF", CAP_0603, capacitor_description(100e-9, series))
    decap2 = ComponentItem("C2", "100 nF", CAP_0603, capacitor_description(100e-9, series))
    ic = ComponentItem(
        "U1", "AD620", SOIC8,
        "Instrumentation amplifier, G = 1 + 49.4 kΩ/Rg. Pins follow the AD620.",
        pins=8, lib="Amplifier_Instrumentation", part="AD620",
    )
    items = [
        _header("J1", 2, "In+"),
        _header("J2", 2, "In-"),
        ic,
        rg_item,
        decap,
        decap2,
        _header("J3", 2, "Output"),
        _header("J4", 3, "Power"),
    ]
    nets = {
        "IN+": ["J1:1", f"U1:{AD620_PINS['in+']}"],
        "IN-": ["J2:1", f"U1:{AD620_PINS['in-']}"],
        "RG_A": [f"U1:{AD620_PINS['rg1']}", "Rg:1"],
        "RG_B": [f"U1:{AD620_PINS['rg2']}", "Rg:2"],
        "VOUT": [f"U1:{AD620_PINS['out']}", "J3:1"],
        "GND": [
            "J1:2", "J2:2", "J3:2", "J4:3",
            f"U1:{AD620_PINS['ref']}",
            "C1:2", "C2:2",
        ],
        "VCC": ["J4:1", f"U1:{AD620_PINS['v+']}", "C1:1"],
        "VEE": ["J4:2", f"U1:{AD620_PINS['v-']}", "C2:1"],
    }
    return _finish(
        status=status,
        topology=f"Precision Instrumentation Amplifier (Gain={gain:g}x)",
        components_bom=items,
        nets=nets,
        project="Instrumentation_Amp",
        extra={
            "target_gain": gain,
            "actual_gain": None if simulated is None else round(simulated, 4),
            "gain_error_percent": None if error is None else round(error, 3),
            "error_percent": None if error is None else round(error, 3),
            "tolerance_percent": tolerance,
            "converged": converged,
            "iterations": len(history),
            "components": {
                "Rg": snap_component_value(rg, series=series, component_type="resistor"),
                "IC": "AD620 (G = 1 + 49.4 kΩ/Rg). E96 is the 1% value grid.",
            },
            "spice_netlist": netlist,
            "simulation": sim.to_dict(),
            "schematic_svg": "",
            "notes": [
                "actual_gain is |Vout/Vin+| from the 3-op-amp MNA model with 24.7 kΩ internal resistors.",
                "Those internal resistors are marked CDA_FIXED; Monte Carlo perturbs Rg only.",
                "C1 and C2 are supply decoupling in the KiCad netlist and are not in the signal model.",
                "No .kicad_sch schematic is generated.",
            ],
        },
    )


def _inamp_netlist(rg: float, r_internal: float) -> str:
    half = r_internal / 2.0
    return "\n".join([
        "* 3-op-amp instrumentation amplifier. Internal resistors are fixed.",
        "* CDA_FIXED Rfb1 Rfb2 Rin1 Rin2 Rfb Rgnd",
        "Vinp vp 0 AC 1",
        "Vinm vm 0 AC 0",
        "OA1 vo1 vp n1 A0=1e6",
        f"Rfb1 vo1 n1 {_fmt(half, 'resistor')}",
        "OA2 vo2 vm n2 A0=1e6",
        f"Rfb2 vo2 n2 {_fmt(half, 'resistor')}",
        f"Rg n1 n2 {_fmt(rg, 'resistor')}",
        "Rin1 vo1 nb 10 kΩ",
        "Rgnd nb 0 10 kΩ",
        "Rin2 vo2 na 10 kΩ",
        "Rfb vout na 10 kΩ",
        "OA3 vout nb na A0=1e6",
        ".ac lin 5 10 1000",
        ".end",
        "",
    ])
