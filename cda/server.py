"""Circuit Design Anything (CDA) MCP server.

Tools are closed-loop analog design helpers: IEC 60063 snapping, a modified
nodal AC solver, Monte Carlo yield, L-section matching, two-port S-parameters,
Schemdraw SVG output, and a KiCad netlist plus JLCPCB BOM.

A tool returns ``status="SUCCESS"`` only when the underlying solver or the
closed loop actually met its check. Unsupported netlists and a missing ngspice
binary come back as ``status="ERROR"``.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from mcp.types import ToolAnnotations
from fastmcp import FastMCP

from cda.engine.components import snap_component_value
from cda.engine.rf import design_l_network, s_parameters
from cda.engine.schematic import SchematicRenderer
from cda.engine.spice import CircuitSimulator
from cda.templates.library import (
    synthesize_instrumentation_amp,
    synthesize_rc_highpass,
    synthesize_rc_lowpass,
    synthesize_rlc_bandpass,
    synthesize_sallen_key_lowpass,
    synthesize_twin_t_notch,
)

mcp = FastMCP("Circuit-Design-Anything")


def _annotations(
    title: str,
    *,
    read_only: bool,
    destructive: bool,
    idempotent: bool,
    open_world: bool,
) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=open_world,
    )


_READ_ONLY = dict(read_only=True, destructive=False, idempotent=True, open_world=False)


@mcp.tool(
    title="Synthesize Active Filter",
    annotations=_annotations("Synthesize Active Filter", **_READ_ONLY),
)
def synthesize_active_filter(
    topology: str = "sallen_key",
    frequency_hz: float = 100.0,
    q_factor: float = 0.7071,
    series: str = "E24",
    tolerance_percent: Optional[float] = None,
) -> Dict[str, Any]:
    """Synthesize a filter or amplifier from commercial IEC 60063 parts and simulate it.

    The loop snaps ideal values, solves the netlist with modified nodal analysis,
    and steps to a neighboring grid value while the simulated error is outside
    ``tolerance_percent``. The frequency or gain in the result is the simulated
    one. ``status`` is ``SUCCESS`` only when the tolerance was met.

    Args:
        topology: ``sallen_key`` (lowpass), ``twin_t_notch``, ``rc_lowpass``,
            ``rc_highpass``, ``rlc_bandpass``, or ``instrumentation_amp``.
        frequency_hz: Cutoff, notch, or bandpass center in hertz. For
            ``instrumentation_amp`` this argument is the voltage gain (V/V),
            which must be greater than 1.
        q_factor: Sallen-Key or RLC Q. 0.7071 is Butterworth.
        series: ``E12``, ``E24``, or ``E96``. E96 is a 1% grid, not 0.1%.
        tolerance_percent: Allowed simulated error. Omit it to use a window
            the selected grid can actually hit (about 12%, 6%, and 2%).

    Returns:
        Status, simulated frequency or gain, component values, SPICE netlist,
        ASCII Bode plot, Markdown BOM, and (inside the synthesis record) the
        KiCad netlist. No ``.kicad_sch`` file is produced.
    """
    topo = topology.lower().replace("-", "_").replace(" ", "_")
    try:
        if "sallen" in topo:
            result = synthesize_sallen_key_lowpass(
                fc_target_hz=frequency_hz, q_factor=q_factor, series=series,
                tolerance_percent=tolerance_percent,
            )
        elif "notch" in topo or "twin" in topo:
            result = synthesize_twin_t_notch(
                f_notch_hz=frequency_hz, series=series, tolerance_percent=tolerance_percent,
            )
        elif "high" in topo and "rc" in topo:
            result = synthesize_rc_highpass(
                fc_hz=frequency_hz, series=series, tolerance_percent=tolerance_percent,
            )
        elif "rlc" in topo or "band" in topo:
            result = synthesize_rlc_bandpass(
                f0_hz=frequency_hz, q_factor=q_factor, series=series,
                tolerance_percent=tolerance_percent,
            )
        elif "rc" in topo:
            result = synthesize_rc_lowpass(
                fc_hz=frequency_hz, series=series, tolerance_percent=tolerance_percent,
            )
        elif "inst" in topo or "inamp" in topo:
            result = synthesize_instrumentation_amp(
                gain=frequency_hz, series=series, tolerance_percent=tolerance_percent,
            )
        else:
            raise ValueError(
                f"Unknown topology {topology!r}. Choose sallen_key, twin_t_notch, "
                "rc_lowpass, rc_highpass, rlc_bandpass, or instrumentation_amp."
            )
    except (ValueError, KeyError) as exc:
        return {"status": "ERROR", "topology": topology, "notes": [str(exc)]}

    simulated = (
        result.get("actual_cutoff_hz")
        or result.get("actual_notch_hz")
        or result.get("actual_gain")
    )
    return {
        "status": result.get("status", "ERROR"),
        "topology": result.get("topology"),
        "target_frequency_hz": frequency_hz,
        "actual_frequency_hz": simulated,
        "actual_notch_hz": result.get("actual_notch_hz"),
        "notch_depth_db": result.get("notch_depth_db"),
        "attenuation_at_target_db": result.get("attenuation_at_target_db"),
        "actual_gain": result.get("actual_gain"),
        "error_percent": result.get("cutoff_error_percent", result.get("error_percent", result.get("gain_error_percent"))),
        "converged": result.get("converged"),
        "iterations": result.get("iterations"),
        "components": result.get("components"),
        "spice_netlist": result.get("spice_netlist", ""),
        "bode_plot": result.get("simulation", {}).get("ascii_plot", ""),
        "response_type": result.get("simulation", {}).get("response_type"),
        "bom_table": result.get("bom_table", ""),
        "notes": result.get("notes", []),
    }


@mcp.tool(
    title="Simulate SPICE Netlist",
    annotations=_annotations("Simulate SPICE Netlist", **_READ_ONLY),
)
def simulate_spice_netlist(
    netlist: str,
    f_start_hz: Optional[float] = None,
    f_stop_hz: Optional[float] = None,
    output_node: Optional[str] = None,
    input_node: Optional[str] = None,
    points: Optional[int] = None,
    sweep: Optional[str] = None,
    probe_hz: Optional[float] = None,
    backend: str = "mna",
) -> Dict[str, Any]:
    """Solve a SPICE netlist with modified nodal analysis.

    Supported elements are R, L, C, independent V and I sources, an E source
    (VCVS), and an op-amp (``OA`` or ``X... OPAMP``, finite gain, optional
    single pole ``FP``). A ``.ac dec|lin|oct`` line sets the sweep. Pass
    ``f_start_hz`` / ``f_stop_hz`` to override the frequency limits; omit them
    to keep the ``.ac`` limits. ``backend="ngspice"`` uses ngspice when it is
    installed and returns an error when it is not.

    SPICE suffixes: ``M`` and ``m`` are milli, ``meg`` is 1e6. ``11.3 kΩ``,
    ``20 nF``, and ``10 µF`` are accepted.

    The transfer is V(output)/V(input). The default output is a node named
    ``out``. An unsupported element returns ``status="ERROR"`` and no invented
    cutoff.
    """
    result = CircuitSimulator.simulate_netlist(
        netlist_text=netlist,
        f_start=f_start_hz,
        f_stop=f_stop_hz,
        points=points,
        sweep=sweep,
        input_node=input_node,
        output_node=output_node,
        probe_hz=probe_hz,
        backend=backend,
    )
    return result.to_dict()


@mcp.tool(
    title="Snap Component To Standard",
    annotations=_annotations("Snap Component To Standard", **_READ_ONLY),
)
def snap_component_to_standard(
    value: float,
    component_type: str = "resistor",
    series: str = "E24",
) -> Dict[str, Any]:
    """Snap an ideal ohms, farads, or henries value to the IEC 60063 grid.

    ``series`` is ``E12`` (±10% grid), ``E24`` (±5%), or ``E96`` (±1%).
    E96 is not a 0.1% grid.
    """
    try:
        return snap_component_value(value=value, series=series, component_type=component_type)
    except (ValueError, KeyError) as exc:
        return {"status": "ERROR", "notes": [str(exc)]}


@mcp.tool(
    title="Render Schematic To File",
    annotations=_annotations(
        "Render Schematic To File",
        read_only=False,
        destructive=True,
        idempotent=True,
        open_world=False,
    ),
)
def render_schematic_to_file(
    topology: str = "sallen_key",
    r1_formatted: str = "10 kΩ",
    r2_formatted: str = "10 kΩ",
    c1_formatted: str = "22 nF",
    c2_formatted: str = "10 nF",
    output_filepath: str = "circuit_schematic.svg",
) -> Dict[str, str]:
    """Write a Schemdraw SVG schematic, replacing ``output_filepath`` if it exists.

    This writes a file. It does not modify a KiCad board. ``destructive`` is
    true because an existing file at ``output_filepath`` is overwritten.
    Repeating the same call yields the same file.
    """
    topo = topology.lower()
    try:
        if "sallen" in topo:
            svg_data = SchematicRenderer.render_sallen_key(
                r1_val=r1_formatted,
                r2_val=r2_formatted,
                c1_val=c1_formatted,
                c2_val=c2_formatted,
                output_path=output_filepath,
            )
        elif "notch" in topo or "twin" in topo:
            svg_data = SchematicRenderer.render_twin_t_notch(
                r_val=r1_formatted,
                c_val=c1_formatted,
                r_shunt_val=r2_formatted,
                c_shunt_val=c2_formatted,
                output_path=output_filepath,
            )
        elif "high" in topo:
            return {
                "status": "ERROR",
                "notes": "No highpass schematic template is drawn. rc_lowpass, sallen_key, and twin_t_notch are.",
                "output_path": "",
                "file_size_bytes": "0",
            }
        else:
            svg_data = SchematicRenderer.render_rc_filter(
                r_val=r1_formatted,
                c_val=c1_formatted,
                output_path=output_filepath,
            )
    except OSError as exc:
        return {"status": "ERROR", "notes": str(exc), "output_path": "", "file_size_bytes": "0"}
    return {
        "status": "SUCCESS",
        "output_path": os.path.abspath(output_filepath),
        "file_size_bytes": str(len(svg_data)),
    }


@mcp.tool(
    title="Run Monte Carlo",
    annotations=_annotations("Run Monte Carlo", **_READ_ONLY),
)
def run_monte_carlo(
    netlist: str,
    resistor_tolerance_pct: float = 1.0,
    capacitor_tolerance_pct: float = 5.0,
    num_runs: int = 100,
    spec_min: Optional[float] = None,
    spec_max: Optional[float] = None,
    metric: str = "auto",
    probe_hz: Optional[float] = None,
) -> Dict[str, Any]:
    """Monte Carlo yield of a netlist, re-solved with modified nodal analysis.

    Each R, L, and C is multiplied by a Gaussian draw whose 3-sigma width is
    the tolerance. Parts named in a ``* CDA_FIXED`` comment are not perturbed.
    ``yield_percent`` is the share of runs whose metric falls in
    ``[spec_min, spec_max]``. Omit the spec to use the nominal value ± the
    root-sum-square of the resistor and capacitor tolerances (frequencies and
    linear gain) or ±1 dB (decibel metrics). A run that fails to solve is a
    miss. If the nominal netlist itself fails, the status is ``ERROR``.
    """
    return CircuitSimulator.simulate_monte_carlo(
        netlist=netlist,
        resistor_tolerance=resistor_tolerance_pct / 100.0,
        capacitor_tolerance=capacitor_tolerance_pct / 100.0,
        num_runs=num_runs,
        spec_min=spec_min,
        spec_max=spec_max,
        metric=metric,
        probe_hz=probe_hz,
    )


@mcp.tool(
    title="Design L Network",
    annotations=_annotations("Design L Network", **_READ_ONLY),
)
def design_l_network_match(
    r_source_ohm: float,
    r_load_ohm: float,
    frequency_hz: float,
    kind: str = "lowpass",
) -> Dict[str, Any]:
    """L-section match between two real resistances, checked with the MNA solver.

    ``kind`` is ``lowpass`` (series L, shunt C) or ``highpass`` (series C, shunt L).
    The shunt element sits across the larger resistance. ``status`` is
    ``SUCCESS`` only when the solved input impedance matches ``r_source_ohm``.
    """
    try:
        return design_l_network(r_source_ohm, r_load_ohm, frequency_hz, kind=kind)
    except ValueError as exc:
        return {"status": "ERROR", "notes": [str(exc)]}


@mcp.tool(
    title="Compute S-Parameters",
    annotations=_annotations("Compute S-Parameters", **_READ_ONLY),
)
def compute_s_parameters(
    netlist: str,
    frequency_hz: float,
    z0_ohm: float = 50.0,
    port1: str = "in",
    port2: str = "out",
) -> Dict[str, Any]:
    """Grounded two-port S-parameters from the modified nodal matrix.

    Pass the device only, with no port terminations and no independent sources.
    Both ports are referenced to ground. This is not a full-wave RF solver.
    """
    try:
        return s_parameters(netlist, frequency_hz, z0=z0_ohm, port1=port1, port2=port2)
    except ValueError as exc:
        return {"status": "ERROR", "notes": [str(exc)]}


def main() -> None:
    """Server entrypoint used by ``cda``, ``cda-mcp``, and ``circuit-design-anything``."""
    mcp.run()


if __name__ == "__main__":
    main()
