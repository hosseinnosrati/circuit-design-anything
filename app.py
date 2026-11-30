"""Streamlit studio for Circuit Design Anything.

Every plot and metric on this page comes from the modified-nodal engine.
The Run button is what starts a custom-netlist solve. A missing phase margin
is shown as N/A.
"""

from __future__ import annotations

import streamlit as st
import matplotlib.pyplot as plt

from cda.engine.spice import CircuitSimulator
from cda.templates import (
    synthesize_instrumentation_amp,
    synthesize_rc_highpass,
    synthesize_rc_lowpass,
    synthesize_rlc_bandpass,
    synthesize_sallen_key_lowpass,
    synthesize_twin_t_notch,
)

st.set_page_config(
    page_title="Circuit Design Anything (CDA) | Analog EDA Studio",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
<style>
    .main { background-color: #0b1120; }
    h1, h2, h3 { color: #f1f5f9; font-weight: 800; }
    .stMetric { background-color: rgba(15, 23, 42, 0.7); border: 1px solid rgba(56, 189, 248, 0.2); border-radius: 10px; padding: 12px; }
</style>
""",
    unsafe_allow_html=True,
)

st.title("⚡ Circuit Design Anything (CDA)")
st.caption(
    "Analog studio: modified nodal AC analysis, IEC 60063 snapping, "
    "Monte Carlo yield, and a KiCad netlist. By Hossein Nosrati."
)

st.sidebar.header("Studio")
studio_mode = st.sidebar.radio(
    "Mode",
    options=["Guided synthesizer", "SPICE netlist"],
    index=0,
)
st.sidebar.markdown("---")
st.sidebar.markdown(
    "The public Streamlit Cloud URL only works after the owner sets the app to public. "
    "Until then it redirects to a login page. Run this file locally with "
    "`streamlit run app.py` after `pip install -e \".[studio]\"`."
)


def _style_axis(ax) -> None:
    ax.set_facecolor("#0f172a")
    ax.grid(True, which="both", color="#1e293b", ls=":")
    ax.tick_params(colors="#94a3b8")
    for spine in ax.spines.values():
        spine.set_color("#334155")
    ax.xaxis.label.set_color("#94a3b8")
    ax.yaxis.label.set_color("#94a3b8")


def _plot_response(frequencies, magnitude_db, marker_hz=None, marker_label=""):
    fig, ax = plt.subplots(figsize=(10, 3.8), dpi=130)
    fig.patch.set_facecolor("#0b1120")
    _style_axis(ax)
    ax.semilogx(frequencies, magnitude_db, color="#38bdf8", lw=2.2)
    if marker_hz:
        ax.axvline(marker_hz, color="#22c55e", ls="--", lw=1.4, label=marker_label or f"{marker_hz:.2f} Hz")
        ax.legend(facecolor="#1e293b", edgecolor="#334155", labelcolor="#f1f5f9")
    ax.set_xlabel("Frequency (Hz)")
    ax.set_ylabel("Gain (dB)")
    # Frequency increases to the right. Gain increases upward.
    if frequencies[0] < frequencies[-1]:
        ax.set_xlim(frequencies[0], frequencies[-1])
    plt.tight_layout()
    return fig


if studio_mode == "Guided synthesizer":
    topology_choice = st.sidebar.selectbox(
        "Topology",
        options=[
            "Sallen-Key lowpass",
            "Twin-T notch",
            "RC lowpass",
            "RC highpass",
            "RLC bandpass",
            "Instrumentation amplifier",
        ],
        index=0,
    )
    if topology_choice == "Instrumentation amplifier":
        target_param = st.sidebar.slider("Voltage gain (V/V)", min_value=2, max_value=1000, value=100, step=1)
        param_unit = "x"
    else:
        target_param = st.sidebar.slider("Target frequency (Hz)", min_value=10, max_value=20000, value=100, step=5)
        param_unit = "Hz"
    series_choice = st.sidebar.selectbox(
        "IEC grid",
        options=["E12", "E24", "E96"],
        index=1,
    )

    builders = {
        "Sallen-Key lowpass": lambda: synthesize_sallen_key_lowpass(float(target_param), series=series_choice),
        "Twin-T notch": lambda: synthesize_twin_t_notch(float(target_param), series=series_choice),
        "RC lowpass": lambda: synthesize_rc_lowpass(float(target_param), series=series_choice),
        "RC highpass": lambda: synthesize_rc_highpass(float(target_param), series=series_choice),
        "RLC bandpass": lambda: synthesize_rlc_bandpass(float(target_param), series=series_choice),
        "Instrumentation amplifier": lambda: synthesize_instrumentation_amp(float(target_param), series=series_choice),
    }
    result = builders[topology_choice]()
    simulation = result.get("simulation") or {}

    if result.get("status") == "ERROR":
        st.error("Synthesis failed. " + " ".join(result.get("notes") or []))
    else:
        realized = (
            result.get("actual_cutoff_hz")
            or result.get("actual_notch_hz")
            or result.get("actual_gain")
        )
        error = result.get("cutoff_error_percent", result.get("error_percent", result.get("gain_error_percent")))
        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Request", f"{target_param} {param_unit}")
        col2.metric("Simulated", f"{realized} {param_unit}" if realized is not None else "n/a")
        col3.metric("Error", f"{error:+.2f} %" if error is not None else "n/a")
        col4.metric("Status", result.get("status", ""))
        if topology_choice == "Twin-T notch":
            st.caption(
                f"Simulated notch depth {result.get('notch_depth_db')} dB. "
                f"Attenuation at {target_param:g} Hz: {result.get('attenuation_at_target_db')} dB."
            )

        tab_schematic, tab_spice, tab_mc, tab_kicad = st.tabs(
            ["Schematic", "Simulated response", "Monte Carlo yield", "KiCad and BOM"]
        )

        with tab_schematic:
            if result.get("schematic_svg"):
                st.image(result["schematic_svg"], width="stretch")
            else:
                st.info("This topology has a netlist and a BOM. It does not have a Schemdraw drawing.")
            for name, comp in (result.get("components") or {}).items():
                if isinstance(comp, dict) and "formatted" in comp:
                    st.write(f"- **{name}**: `{comp['formatted']}`")
                else:
                    st.write(f"- **{name}**: `{comp}`")

        with tab_spice:
            frequencies = simulation.get("frequencies") or []
            magnitude = simulation.get("magnitude_db") or []
            if frequencies and magnitude and len(frequencies) == len(magnitude):
                marker = result.get("actual_notch_hz") or result.get("actual_cutoff_hz")
                label = "notch" if result.get("actual_notch_hz") else "corner"
                st.pyplot(_plot_response(frequencies, magnitude, marker, label))
            if simulation.get("ascii_plot"):
                st.code(simulation["ascii_plot"], language="text")
            st.write(f"Response: `{simulation.get('response_type')}`")
            for note in simulation.get("notes") or []:
                st.caption(note)

        with tab_mc:
            netlist = result.get("spice_netlist") or ""
            if not netlist:
                st.error("No SPICE netlist was produced, so Monte Carlo was not run.")
            else:
                r_tol = st.slider("Resistor tolerance (±%)", 0.1, 10.0, 1.0, 0.1)
                c_tol = st.slider("Capacitor tolerance (±%)", 0.5, 20.0, 5.0, 0.5)
                mc = CircuitSimulator.simulate_monte_carlo(
                    netlist,
                    resistor_tolerance=r_tol / 100.0,
                    capacitor_tolerance=c_tol / 100.0,
                    num_runs=80,
                )
                if mc.get("status") != "SUCCESS":
                    st.error(" ".join(mc.get("notes") or ["Monte Carlo failed."]))
                else:
                    m1, m2, m3, m4 = st.columns(4)
                    m1.metric("Metric", mc["metric"])
                    m2.metric("Nominal", f"{mc['nominal_value']:.4g}")
                    m3.metric("Std. dev.", f"{mc['std_value']:.4g}")
                    m4.metric(
                        "Yield",
                        f"{mc['yield_percent']:.1f}%",
                        help=f"Inside [{mc['spec_min']:.4g}, {mc['spec_max']:.4g}]",
                    )
                    st.caption(mc["notes"][0] if mc.get("notes") else "")
                    if mc.get("frequencies") and mc.get("mag_nominal_db"):
                        fig, ax = plt.subplots(figsize=(10, 3.6), dpi=120)
                        fig.patch.set_facecolor("#0b1120")
                        _style_axis(ax)
                        ax.fill_between(
                            mc["frequencies"], mc["mag_p10_db"], mc["mag_p90_db"],
                            color="#38bdf8", alpha=0.25, label="10th–90th percentile",
                        )
                        ax.plot(mc["frequencies"], mc["mag_median_db"], color="#a855f7", ls="--", label="Median")
                        ax.plot(mc["frequencies"], mc["mag_nominal_db"], color="#22c55e", label="Nominal")
                        ax.set_xscale("log")
                        ax.set_xlabel("Frequency (Hz)")
                        ax.set_ylabel("Magnitude (dB)")
                        ax.legend(facecolor="#1e293b", edgecolor="#334155", labelcolor="#f1f5f9")
                        plt.tight_layout()
                        st.pyplot(fig)

        with tab_kicad:
            st.markdown(result.get("bom_table") or "_No BOM._")
            if result.get("bom_csv"):
                st.download_button(
                    "Download JLCPCB BOM (.csv)",
                    data=result["bom_csv"],
                    file_name="bom.csv",
                    mime="text/csv",
                )
            if result.get("kicad_netlist"):
                st.code(result["kicad_netlist"], language="lisp")
                st.download_button(
                    "Download KiCad netlist (.net)",
                    data=result["kicad_netlist"],
                    file_name="circuit.net",
                    mime="text/plain",
                )
            st.caption("This is a KiCad netlist. CDA does not write a .kicad_sch schematic.")

else:
    st.markdown(
        "The solver stamps R, L, C, V, I, E, and an op-amp "
        "(`OA` or `Xname vp vm out OPAMP`). "
        "Anything else returns an error instead of a made-up response. "
        "`1M` is milli. `1meg` is 1e6."
    )
    samples = {
        "RC lowpass": "Vin in 0 AC 1\nR1 in out 10 kΩ\nC1 out 0 100 nF\n.ac dec 40 1 100k\n.end\n",
        "RC highpass": "Vin in 0 AC 1\nC1 in out 100 nF\nR1 out 0 10 kΩ\n.ac dec 40 1 100k\n.end\n",
        "Resistor divider": "Vin in 0 AC 1\nR1 in out 10k\nR2 out 0 10k\n.ac dec 10 1 100k\n.end\n",
        "Gain of 10": "Vin in 0 AC 1\nR1 out vm 9k\nR2 vm 0 1k\nE1 out 0 in vm 1e5\n.ac dec 20 1 100k\n.end\n",
        "Sallen-Key": (
            "Vin in 0 AC 1\nR1 in n1 10k\nR2 n1 n2 10k\nC1 n1 out 20n\nC2 n2 0 10n\n"
            "X1 n2 out out OPAMP\n.ac dec 40 10 100k\n.end\n"
        ),
        "Twin-T notch": (
            "Vin in 0 AC 1\nR1 in mr 10k\nR2 mr nt 10k\nC3 mr 0 20n\n"
            "C1 in mc 10n\nC2 mc nt 10n\nR3 mc 0 5k\nOA1 out nt out\n"
            ".ac dec 40 10 100k\n.end\n"
        ),
    }
    selected = st.selectbox("Example", list(samples))
    netlist_input = st.text_area("SPICE netlist", value=samples[selected], height=220)
    c1, c2, c3 = st.columns([1, 1, 1])
    f_start_val = c1.number_input("Start (Hz), 0 = use .ac", value=0.0, min_value=0.0)
    f_stop_val = c2.number_input("Stop (Hz), 0 = use .ac", value=0.0, min_value=0.0)
    output_node = c3.text_input("Output node (blank = out)", value="")
    run_sim = st.button("Run MNA simulation", type="primary")

    if "custom_result" not in st.session_state:
        st.session_state.custom_result = None
    if run_sim:
        st.session_state.custom_result = CircuitSimulator.simulate_netlist(
            netlist_input,
            f_start=f_start_val or None,
            f_stop=f_stop_val or None,
            output_node=output_node or None,
        )

    sim_res = st.session_state.custom_result
    if sim_res is None:
        st.info("Press Run MNA simulation. Editing the netlist does not solve it.")
    elif sim_res.status != "SUCCESS":
        st.error(sim_res.notes[0] if sim_res.notes else "Simulation failed.")
        for note in sim_res.notes[1:]:
            st.write(note)
    else:
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Response", sim_res.response_type or "")
        m2.metric(
            "-3 dB / center",
            f"{sim_res.cutoff_freq_hz:.2f} Hz" if sim_res.cutoff_freq_hz else "n/a",
        )
        m3.metric(
            "Passband",
            f"{sim_res.passband_gain_db:.2f} dB" if sim_res.passband_gain_db is not None else "n/a",
        )
        m4.metric("Phase margin", sim_res.phase_margin_label())
        if sim_res.notch_freq_hz:
            st.caption(
                f"Notch {sim_res.notch_freq_hz:.2f} Hz, depth {sim_res.notch_depth_db:.1f} dB."
            )
        if sim_res.frequencies:
            fig, (ax_mag, ax_phase) = plt.subplots(2, 1, figsize=(10, 5.2), dpi=130, sharex=True)
            fig.patch.set_facecolor("#0b1120")
            for ax in (ax_mag, ax_phase):
                _style_axis(ax)
            ax_mag.semilogx(sim_res.frequencies, sim_res.magnitude_db, color="#38bdf8", lw=2.0)
            ax_mag.set_ylabel("Magnitude (dB)")
            ax_phase.semilogx(sim_res.frequencies, sim_res.phase_deg, color="#f59e0b", lw=1.8)
            ax_phase.set_ylabel("Phase (deg)")
            ax_phase.set_xlabel("Frequency (Hz)")
            ax_mag.set_xlim(sim_res.frequencies[0], sim_res.frequencies[-1])
            plt.tight_layout()
            st.pyplot(fig)
        st.code(sim_res.ascii_bode_plot or "", language="text")
        for note in sim_res.notes:
            st.caption(note)
