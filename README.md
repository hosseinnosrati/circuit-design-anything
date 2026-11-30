# Circuit Design Anything (CDA)

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![CI](https://github.com/hosseinnosrati/circuit-design-anything/actions/workflows/ci.yml/badge.svg)](https://github.com/hosseinnosrati/circuit-design-anything/actions)
[![MCP](https://img.shields.io/badge/Protocol-Model%20Context%20Protocol-8A2BE2.svg)](https://modelcontextprotocol.io)
[![Python](https://img.shields.io/badge/Python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-brightgreen.svg)](https://python.org)
[![Architecture](https://img.shields.io/badge/Architecture-Closed--Loop%20EDA-orange.svg)](#what-the-closed-loop-actually-does)
[![Streamlit App](https://static.streamlit.io/badges/streamlit_badge_black_white.svg)](https://circuit-design-anything-sgsl7u3hcr76gy96xsltgg.streamlit.app/)
[![M8ven Score](https://m8ven.ai/badge/mcp/hosseinnosrati-circuit-design-anything)](https://m8ven.ai/mcp/hosseinnosrati-circuit-design-anything?s=readme)

> Analog design tools for Claude, Cursor, and other MCP clients: a modified-nodal AC solver, IEC 60063 part snapping, Monte Carlo yield, Schemdraw schematics, and a KiCad netlist plus JLCPCB BOM.

The package is not on PyPI yet. Install from git until a GitHub release runs the publish workflow. The Streamlit Cloud link stays on the badge; the app is usable only after the owner marks that deployment public (it currently sends visitors to a login page).

---

## Install

```bash
pip install "git+https://github.com/hosseinnosrati/circuit-design-anything.git"
# optional Streamlit studio
pip install "circuit-design-anything[studio] @ git+https://github.com/hosseinnosrati/circuit-design-anything.git"
```

From a checkout:

```bash
pip install -e ".[studio]"
cda-mcp          # MCP server on stdio
python -m cda    # same entrypoint, no PYTHONPATH required once installed
```

After the package is published, `uvx circuit-design-anything` runs the same server. Until then:

```bash
uvx --from git+https://github.com/hosseinnosrati/circuit-design-anything.git circuit-design-anything
```

### Claude Desktop

`claude_desktop_config.json`, once the package is on PyPI:

```json
{
  "mcpServers": {
    "circuit-design-anything": {
      "command": "uvx",
      "args": ["circuit-design-anything"]
    }
  }
}
```

From git, before that release:

```json
{
  "mcpServers": {
    "circuit-design-anything": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/hosseinnosrati/circuit-design-anything.git",
        "circuit-design-anything"
      ]
    }
  }
}
```

### Cursor

`.cursor/mcp.json` (Cursor Settings → MCP). Same command as Claude Desktop. A local checkout can point at the installed console script:

```json
{
  "mcpServers": {
    "circuit-design-anything": {
      "command": "cda-mcp"
    }
  }
}
```

---

## What the closed loop actually does

For each topology the library:

1. Computes an ideal R, L, or C.
2. Snaps it to the IEC 60063 grid you asked for (E12, E24, or E96).
3. Builds a SPICE netlist and solves it with modified nodal analysis.
4. If the simulated error is outside the tolerance, steps to the next grid value and solves again.

`status` is `SUCCESS` only when the simulated cutoff, notch, or gain is inside that tolerance. Otherwise the result is `TOLERANCE_NOT_MET` or `ERROR`, and the numbers are still the ones the solver produced. A netlist the solver does not support is an error. It is not replaced with a stock 1 kHz lowpass.

The AC solver stamps R, L, C, independent V and I sources, a VCVS (`E`), and a single-ended op-amp (`OA`, or `Xname vp vm out OPAMP`) with a finite gain and an optional single pole (`FP`). `backend="ngspice"` runs ngspice when it is on `PATH` and returns an error when it is not. Node names are the ones in the deck. `.ac dec|lin|oct` sets the sweep; `f_start` / `f_stop` override the frequency limits when you pass them.

Phase margin is filled in only when the plotted gain crosses 0 dB downward from a passband above +3 dB. That number is the phase of *this* transfer function at the crossing. It is a loop phase margin only if the netlist you passed is the loop gain. The Streamlit page shows `N/A` when the field is empty.

### SPICE suffixes

| Suffix | Factor | Example |
| :--- | :--- | :--- |
| `f` `p` `n` `u` | 1e-15 … 1e-6 | `20 nF` = 20e-9, `10 µF` = 10e-6 |
| `m` and `M` | **1e-3** | `1M` = 0.001 |
| `k` / `K` | 1e3 | `11.3 kΩ` = 11300 |
| `meg` | 1e6 | `1meg` and `1megohm` = 1e6 |
| `g` `t` | 1e9, 1e12 | |

A space between the number and the suffix is fine. `meg`, not a bare `M`, is mega: in SPICE `M` is milli. The value formatter writes `2.2 megΩ` so a netlist round-trips.

### RF helpers

Two calculations share the same matrix. They are not a microwave field solver.

* `design_l_network_match` — series L / shunt C, or series C / shunt L, between two real resistances. The result is kept only when the solved input impedance matches the source resistance.
* `compute_s_parameters` — grounded two-port S-parameters in a real Z0. Pass the device without port terminations or sources.

### KiCad

Synthesis writes a KiCad 6+ netlist (version `"E"`) and a JLCPCB CSV with the header `Comment,Designator,Footprint,LCSC Part #`. Op-amp pin 4 is VEE and pin 8 is VCC. The LCSC column is blank unless you supply a real part number. No `.kicad_sch` file is generated. Schematics that do exist are Schemdraw SVGs for the RC lowpass, Sallen-Key, and twin-T.

E12 / E24 / E96 in the BOM are the value grids, described with the tolerances those grids are stocked at (10% / 5% / 1%). E96 is not 0.1%. A 10 µF capacitor is not described as C0G.

---

## Example: 50 Hz ECG notch, E24

This block is the output of `examples/01_ecg_notch_filter.py` (E24, 50 Hz). The notch frequency and depth are from the AC solve. R/2 and 2C are two matched parts because a single E24 value cannot hold the twin-T ratios at this frequency.

```
Topology: Active Twin-T Notch Filter (50 Hz)
Target: 50.0 Hz
Simulated notch center: 49.7967 Hz (error -0.407%)
Notch depth: -96.51 dB
Attenuation at 50 Hz: -53.88 dB
status: SUCCESS

R  = 68 kΩ          (each series arm)
R/2 = 68 kΩ || 68 kΩ
C  = 47 nF          (each series arm)
2C = 47 nF || 47 nF
Buffer: OPA1612

Magnitude (dB) vs Frequency (Hz)
  -0.0 dB ┌────────────────────────────────────────────────────┐
          │*********************          *********************│
          │                     ***    ***                     │
          │                        *  *                        │
          │                         *                          │
          │                                                    │
          │                                                    │
          │                                                    │
          │                                                    │
          │                                                    │
          │                                                    │
          │                                                    │
          │                          *                         │
 -96.5 dB └────────────────────────────────────────────────────┘
           0.158 Hz                                 1.58e+04 Hz
           response: notch
           --> Detected Notch Center: 49.80 Hz
```

<p align="center">
  <img src="assets/ecg_notch_filter_50hz.svg" alt="E24 50 Hz twin-T notch" width="85%"/>
</p>

A single-part E24 twin-T (33 kΩ / 16 kΩ / 100 nF / 200 nF) does not meet a −45 dB spec at 50 Hz. The search above is what the tool returns for `series="E24"`.

---

## MCP tools

| Tool | What it does |
| :--- | :--- |
| `synthesize_active_filter` | Sallen-Key lowpass, twin-T notch, RC lowpass, RC highpass, parallel-LC bandpass, or an AD620-style in-amp. `frequency_hz` is the gain (V/V) for the in-amp. |
| `simulate_spice_netlist` | AC sweep. Optional `output_node`, `input_node`, `probe_hz`, and `backend` (`mna`, `ngspice`, `auto`). |
| `snap_component_to_standard` | One ideal value onto E12, E24, or E96. |
| `render_schematic_to_file` | Writes an SVG. Overwrites the path you pass. |
| `run_monte_carlo` | Re-solves the netlist under Gaussian tolerances and reports yield against a spec. |
| `design_l_network_match` | L-section match, checked by the solver. |
| `compute_s_parameters` | One-frequency grounded two-port S-parameters. |

Every tool sets MCP `ToolAnnotations`: `title`, `readOnlyHint`, `destructiveHint`, `idempotentHint`, and `openWorldHint`. Only `render_schematic_to_file` writes a file (`readOnlyHint` false, `destructiveHint` true). None of them call the network (`openWorldHint` false).

```python
from cda.templates import synthesize_sallen_key_lowpass

result = synthesize_sallen_key_lowpass(fc_target_hz=1000.0, series="E96")
print(result["status"], result["actual_cutoff_hz"], result["cutoff_error_percent"])
```

`actual_cutoff_hz` is the simulated −3 dB frequency of the netlist the function emitted.

---

## Studio

* `streamlit run app.py` after the `studio` extra is installed. Guided mode and the netlist editor both call `CircuitSimulator`. The Run button starts the custom solve. Monte Carlo uses the synthesized netlist for every topology, including the notch and the in-amp.
* `studio.html` is a Pyodide page. Serve the repo (`python -m http.server`) and open `/studio.html`. It fetches `cda/engine/*.py` and loads NumPy and SciPy in the browser. It does not load Schemdraw.
* `cda/wasm_notebook.py` is a marimo notebook that imports `cda`. It needs a normal Python install of this package and marimo.

---

## Tests

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

The suite covers the AC solver (highpass, divider, gain-of-10, op-amp pole, twin-T against the closed-form notch, `.ac` sweeps), SPICE suffixes, closed-loop synthesis, Monte Carlo yield, KiCad connectivity, the L-match, S-parameters, and every MCP tool name. CI runs that command on Python 3.10–3.13.

---

## Layout

```
cda/engine/spice.py       modified nodal AC solver and Monte Carlo
cda/engine/rf.py          L-section match and S-parameters
cda/engine/components.py  IEC 60063 snap and value formatting
cda/engine/realize.py     one- or two-part series/parallel realizations
cda/engine/kicad.py       KiCad netlist and JLCPCB CSV
cda/engine/schematic.py   Schemdraw SVG
cda/templates/library.py  closed-loop synthesizers
cda/server.py             MCP tools
```

## License

Apache-2.0. See [LICENSE](LICENSE).

**Author**: [Hossein Nosrati](https://github.com/hosseinnosrati) · [Portfolio](https://hosseinnosrati.github.io)
