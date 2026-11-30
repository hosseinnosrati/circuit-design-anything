---
name: circuit-design-anything
description: Analog design tools for agents. Modified-nodal AC sweeps, IEC 60063 part snapping (E12, E24, E96), Monte Carlo yield, an L-section match, grounded two-port S-parameters, Schemdraw SVGs, and a KiCad netlist plus JLCPCB BOM.
tags: [eda, spice, kicad, electronics, hardware, circuit-simulation, mcp]
version: 0.2.0
---

# Circuit Design Anything (CDA)

Use the registered tool names below. A call returns `status: SUCCESS` only when the solver or the closed loop met its check.

## When to use it

* Design an RC lowpass or highpass, a Sallen-Key lowpass, a twin-T notch, a parallel-LC bandpass, or an instrumentation-amp gain.
* Sweep a netlist of R, L, C, V, I, E, or an op-amp. Do not expect diodes, transistors, or arbitrary subcircuits to simulate.
* Snap a value onto E12, E24, or E96. E96 is a 1% grid.
* Ask for yield, an L-match, S-parameters, an SVG, or a KiCad netlist.

## Tools

| Name | Role |
| :--- | :--- |
| `synthesize_active_filter` | Snap, simulate, adjust. `frequency_hz` is the gain for `instrumentation_amp`. |
| `simulate_spice_netlist` | Modified-nodal AC sweep. Optional output node and `.ac` override. |
| `snap_component_to_standard` | One value onto an IEC grid. |
| `render_schematic_to_file` | SVG for RC, Sallen-Key, or twin-T. Overwrites the path. |
| `run_monte_carlo` | Yield of the real solve under component tolerances. |
| `design_l_network_match` | L-section between two real resistances, checked by the solver. |
| `compute_s_parameters` | Grounded two-port S-parameters. Device only, no port terminations. |

There is no `simulate_ac`, `pick_standard_parts`, or `export_kicad` tool. KiCad export is part of synthesis (netlist and JLCPCB CSV). No `.kicad_sch` file is written.

## Loop

1. Call `synthesize_active_filter` or snap parts yourself with `snap_component_to_standard`.
2. Read `status`, the simulated frequency or gain, and `spice_netlist`.
3. If you need a different probe or node, call `simulate_spice_netlist` on that netlist.
4. Call `run_monte_carlo` with an explicit `spec_min` / `spec_max` when the yield window matters.

SPICE suffix rule the solver enforces: `1M` is milli, `1meg` is 1e6.
