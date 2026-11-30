"""Marimo notebook that calls the installed CDA package.

Run it with marimo from a machine that has this package installed
(``pip install -e .``). It is not a substitute for the Pyodide page in
``studio.html``, and it does not reimplement the E-series tables.
"""

import marimo

__generated_with = "0.25.2"
app = marimo.App(width="medium")


@app.cell
def __():
    import marimo as mo
    from cda.engine.spice import CircuitSimulator
    from cda.templates import synthesize_rc_lowpass, synthesize_twin_t_notch

    return CircuitSimulator, mo, synthesize_rc_lowpass, synthesize_twin_t_notch


@app.cell
def __(mo):
    mo.md(
        """
        # Circuit Design Anything
        This notebook imports `cda` and solves with the modified nodal engine.
        """
    )
    return


@app.cell
def __(mo):
    topology = mo.ui.dropdown(
        options=["RC lowpass", "Twin-T notch"],
        value="RC lowpass",
        label="Topology",
    )
    frequency = mo.ui.slider(start=10, stop=5000, step=10, value=100, label="Hertz")
    mo.hstack([topology, frequency])
    return frequency, topology


@app.cell
def __(frequency, mo, synthesize_rc_lowpass, synthesize_twin_t_notch, topology):
    if topology.value == "Twin-T notch":
        design = synthesize_twin_t_notch(f_notch_hz=float(frequency.value), series="E24")
        summary = (
            f"status {design['status']}, notch {design.get('actual_notch_hz')} Hz, "
            f"depth {design.get('notch_depth_db')} dB, "
            f"attenuation at target {design.get('attenuation_at_target_db')} dB"
        )
    else:
        design = synthesize_rc_lowpass(fc_hz=float(frequency.value), series="E24")
        summary = (
            f"status {design['status']}, cutoff {design.get('actual_cutoff_hz')} Hz, "
            f"error {design.get('error_percent')}%"
        )
    mo.md(f"**{summary}**\n\n```\n{design.get('spice_netlist', '')}\n```")
    return


if __name__ == "__main__":
    app.run()
