"""Regressions for the review: real MNA, parsing, yield, KiCad, RF, tools.

Every registered MCP tool is called by name. A result is SUCCESS only when the
circuit that was solved is the circuit that was asked for.
"""

from __future__ import annotations

import ast
import asyncio
import json
import math
import tempfile
import unittest
from pathlib import Path

from cda.engine.components import format_engineering_unit, snap_component_value
from cda.engine.kicad import KiCadExporter
from cda.engine.rf import design_l_network, s_parameters
from cda.engine.spice import CircuitSimulator, parse_spice_value
from cda.server import (
    compute_s_parameters,
    design_l_network_match,
    mcp,
    render_schematic_to_file,
    run_monte_carlo,
    simulate_spice_netlist,
    snap_component_to_standard,
    synthesize_active_filter,
)
from cda.templates import (
    synthesize_instrumentation_amp,
    synthesize_rc_highpass,
    synthesize_rc_lowpass,
    synthesize_sallen_key_lowpass,
    synthesize_twin_t_notch,
)
from cda.templates.library import closed_loop_value

ROOT = Path(__file__).resolve().parents[1]


class TestSpiceSuffixes(unittest.TestCase):
    def test_review_cases(self):
        cases = {
            "11.3 kΩ": 11.3e3,
            "20 nF": 20e-9,
            "10 µF": 10e-6,
            "10 μF": 10e-6,
            "1M": 1e-3,
            "1m": 1e-3,
            "1meg": 1e6,
            "1megohm": 1e6,
            "1MegOhm": 1e6,
            "4.7u": 4.7e-6,
            "100n": 100e-9,
            "2.2K": 2.2e3,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertAlmostEqual(parse_spice_value(text), expected, places=12)

    def test_unparseable_value_is_an_error(self):
        with self.assertRaises(ValueError):
            parse_spice_value("about ten")

    def test_formatter_round_trips_mega(self):
        text = format_engineering_unit(2.2e6, "resistor")
        self.assertIn("meg", text)
        self.assertNotIn(" MΩ", text)
        self.assertAlmostEqual(parse_spice_value(text), 2.2e6, places=6)


class TestModifiedNodalAnalysis(unittest.TestCase):
    def test_highpass_is_not_a_lowpass(self):
        result = CircuitSimulator.simulate_netlist(
            "Vin in 0 AC 1\nC1 in out 100n\nR1 out 0 10k\n",
            f_start=1,
            f_stop=1e5,
        )
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.response_type, "highpass")
        self.assertAlmostEqual(result.cutoff_freq_hz, 1 / (2 * math.pi * 10e3 * 100e-9), delta=2)
        self.assertGreater(result.rolloff_db_per_decade, 10)
        self.assertAlmostEqual(result.passband_gain_db, 0, delta=0.2)

    def test_resistor_divider_is_not_a_1khz_lowpass(self):
        result = CircuitSimulator.simulate_netlist(
            "Vin in 0 AC 1\nR1 in out 10k\nR2 out 0 10k\n",
            f_start=1,
            f_stop=1e5,
        )
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.response_type, "flat")
        self.assertIsNone(result.cutoff_freq_hz)
        self.assertAlmostEqual(result.passband_gain_db, -6.0206, places=2)
        self.assertAlmostEqual(result.gain_linear, 0.5, places=3)

    def test_gain_ten_opamp_is_not_a_1khz_lowpass(self):
        netlist = "\n".join([
            "Vin in 0 AC 1",
            "R1 out vm 9k",
            "R2 vm 0 1k",
            "E1 out 0 in vm 100000",
            ".ac dec 20 1 100k",
        ])
        result = CircuitSimulator.simulate_netlist(netlist)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.response_type, "flat")
        self.assertIsNone(result.cutoff_freq_hz)
        self.assertAlmostEqual(result.passband_gain_db, 20.0, delta=0.05)
        self.assertEqual(result.phase_margin_label(), "N/A")

    def test_opamp_single_pole_sets_a_real_bandwidth(self):
        netlist = "\n".join([
            "Vin in 0 AC 1",
            "R1 out vm 9k",
            "R2 vm 0 1k",
            "OA1 out in vm A0=1e5 FP=100",
            ".ac dec 25 1 1e8",
        ])
        result = CircuitSimulator.simulate_netlist(netlist)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.response_type, "lowpass")
        self.assertAlmostEqual(result.passband_gain_db, 20.0, delta=0.1)
        # Closed-loop bandwidth ≈ A0 * fp / gain = 1e5 * 100 / 10.
        self.assertAlmostEqual(result.cutoff_freq_hz, 1e6, delta=2e5)

    def test_node_names_and_output_selection(self):
        netlist = "\n".join([
            "Vsrc src 0 AC 1",
            "Cseries src hidden 100 nF",
            "Rshunt hidden 0 10 kΩ",
        ])
        result = CircuitSimulator.simulate_netlist(netlist, output_node="hidden", f_start=1, f_stop=1e5)
        self.assertEqual(result.response_type, "highpass")
        self.assertEqual(result.input_node, "src")
        self.assertEqual(result.output_node, "hidden")
        self.assertAlmostEqual(result.cutoff_freq_hz, 159.15, delta=2)

    def test_ac_lin_and_frequency_override(self):
        netlist = "Vin in 0 AC 1\nR1 in out 1k\nC1 out 0 1u\n.ac lin 5 100 500\n"
        on_directive = CircuitSimulator.simulate_netlist(netlist)
        self.assertEqual([round(f, 6) for f in on_directive.frequencies], [100, 200, 300, 400, 500])
        overridden = CircuitSimulator.simulate_netlist(netlist, f_start=10, f_stop=50)
        self.assertEqual([round(f, 6) for f in overridden.frequencies], [10, 20, 30, 40, 50])
        decade = CircuitSimulator.simulate_netlist(
            "Vin in 0 AC 1\nR1 in out 1k\nC1 out 0 1n\n.ac dec 1 10 1000\n"
        )
        self.assertEqual(decade.frequencies[0], 10)
        self.assertEqual(decade.frequencies[-1], 1000)
        self.assertGreater(len(decade.frequencies), 2)

    def test_unsupported_element_is_not_success(self):
        result = CircuitSimulator.simulate_netlist("Vin in 0 AC 1\nD1 in out DMOD\nR1 out 0 1k\n")
        self.assertEqual(result.status, "ERROR")
        self.assertIsNone(result.cutoff_freq_hz)
        self.assertEqual(result.magnitude_db, [])
        self.assertTrue(any("D1" in note for note in result.notes))
        self.assertNotEqual(result.cutoff_freq_hz, 1000)

    def test_sallen_key_subcircuit_opamp(self):
        netlist = "\n".join([
            "Vin in 0 AC 1",
            "R1 in n1 10 kΩ",
            "R2 n1 n2 10 kΩ",
            "C1 n1 out 20 nF",
            "C2 n2 0 10 nF",
            "X1 n2 out out OPAMP",
            ".ac dec 40 10 100k",
        ])
        result = CircuitSimulator.simulate_netlist(netlist)
        ideal = 1 / (2 * math.pi * math.sqrt(1e4 * 1e4 * 20e-9 * 10e-9))
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.response_type, "lowpass")
        self.assertAlmostEqual(result.cutoff_freq_hz, ideal, delta=ideal * 0.01)

    def test_bode_axis_increases_up_and_to_the_right(self):
        result = CircuitSimulator.simulate_netlist(
            "Vin in 0 AC 1\nR1 in out 10k\nC1 out 0 100n\n.ac dec 30 1 100k\n"
        )
        self.assertLess(result.frequencies[0], result.frequencies[-1])
        self.assertGreater(result.magnitude_db[0], result.magnitude_db[-1])
        lines = result.ascii_bode_plot.splitlines()
        top = float(lines[1].split()[0])
        bottom = float(next(line for line in lines if "└" in line).split()[0])
        self.assertGreater(top, bottom)
        prefix = "          │"
        body = [line for line in lines if line.startswith(prefix)]
        stars = []
        for row, line in enumerate(body):
            for column, char in enumerate(line[len(prefix):-1]):
                if char == "*":
                    stars.append((row, column))
        first_col = min(column for _, column in stars)
        last_col = max(column for _, column in stars)
        row_first = min(row for row, column in stars if column == first_col)
        row_last = min(row for row, column in stars if column == last_col)
        self.assertLess(row_first, row_last)
        self.assertIn("1 Hz", result.ascii_bode_plot)
        self.assertLess(
            result.ascii_bode_plot.index("1 Hz"),
            result.ascii_bode_plot.index("1e+05 Hz"),
        )

    def test_balanced_twin_t_matches_the_analytical_notch(self):
        netlist = "\n".join([
            "Vin in 0 AC 1",
            "R1 in mr 10k",
            "R2 mr nt 10k",
            "C3 mr 0 20n",
            "C1 in mc 10n",
            "C2 mc nt 10n",
            "R3 mc 0 5k",
            "OA1 out nt out A0=1e5",
            ".ac dec 30 100 20000",
        ])
        f0 = 1 / (2 * math.pi * 10e3 * 10e-9)
        result = CircuitSimulator.simulate_netlist(netlist, probe_hz=f0)
        self.assertEqual(result.response_type, "notch")
        self.assertAlmostEqual(result.notch_freq_hz, f0, delta=f0 * 0.01)
        self.assertLess(result.probe_magnitude_db, -45)
        self.assertLess(result.notch_depth_db, -45)

    def test_ngspice_backend_does_not_invent_a_result(self):
        result = CircuitSimulator.simulate_netlist(
            "Vin in 0 AC 1\nR1 in out 1k\n",
            backend="ngspice",
            f_start=10,
            f_stop=1000,
            points=5,
            sweep="lin",
        )
        # Either a real ngspice sweep or a clear error. Never a silent MNA labeled ngspice
        # that we did not ask to cross-check, and never a made-up 1 kHz lowpass.
        if result.status == "SUCCESS":
            self.assertEqual(result.solver, "ngspice")
            self.assertEqual(result.response_type, "flat")
        else:
            self.assertEqual(result.status, "ERROR")
            self.assertTrue(result.notes)
            self.assertIsNone(result.cutoff_freq_hz)


class TestClosedLoopAndMonteCarlo(unittest.TestCase):
    def test_closed_loop_steps_until_the_grid_is_inside_tolerance(self):
        # fc = 1e6 / R, so the target 1000 Hz wants 1000 ohm. Starting at the
        # E24 value 1100 ohm misses by ~9% and the loop has to step down.
        def measure(value: float):
            return 1.0e6 / value

        loop = closed_loop_value(1100, "E24", "resistor", measure, 1000, tolerance_percent=1.0)
        self.assertGreaterEqual(loop["iterations"], 2)
        self.assertTrue(loop["history"])
        self.assertTrue(loop["converged"])
        self.assertLess(abs(loop["error_percent"]), 1.0)

    def test_synthesizer_netlist_round_trips_within_one_percent(self):
        for fc, series in ((100.0, "E24"), (1000.0, "E96"), (2500.0, "E24")):
            with self.subTest(fc=fc, series=series):
                design = synthesize_sallen_key_lowpass(fc, series=series)
                self.assertIn(design["status"], {"SUCCESS", "TOLERANCE_NOT_MET"})
                self.assertIn("kΩ", design["spice_netlist"])
                again = CircuitSimulator.simulate_netlist(design["spice_netlist"])
                self.assertEqual(again.status, "SUCCESS")
                self.assertAlmostEqual(
                    again.cutoff_freq_hz,
                    design["actual_cutoff_hz"],
                    delta=abs(design["actual_cutoff_hz"]) * 0.01,
                )
                if design["status"] == "SUCCESS":
                    self.assertLess(abs(design["cutoff_error_percent"]), design["tolerance_percent"] + 0.05)

    def test_highpass_synthesis_reports_a_highpass(self):
        design = synthesize_rc_highpass(700, series="E24")
        self.assertEqual(design["simulation"]["response_type"], "highpass")
        again = CircuitSimulator.simulate_netlist(design["spice_netlist"])
        self.assertAlmostEqual(again.cutoff_freq_hz, design["actual_cutoff_hz"], delta=design["actual_cutoff_hz"] * 0.01)

    def test_twin_t_emits_a_netlist_and_a_simulated_notch(self):
        design = synthesize_twin_t_notch(50.0, series="E24")
        self.assertTrue(design["spice_netlist"].strip())
        self.assertEqual(design["simulation"]["response_type"], "notch")
        self.assertIsNotNone(design["actual_notch_hz"])
        self.assertLess(design["notch_depth_db"], -45)
        self.assertLess(design["attenuation_at_target_db"], -45)
        self.assertIn("Notch Center", design["simulation"]["ascii_plot"])
        again = CircuitSimulator.simulate_netlist(design["spice_netlist"], probe_hz=50)
        self.assertEqual(again.response_type, "notch")
        self.assertAlmostEqual(again.notch_freq_hz, design["actual_notch_hz"], delta=0.2)

    def test_every_topology_has_a_netlist_for_the_studio(self):
        designs = [
            synthesize_rc_lowpass(200, series="E24"),
            synthesize_rc_highpass(200, series="E24"),
            synthesize_twin_t_notch(60, series="E96"),
            synthesize_instrumentation_amp(50, series="E96"),
            synthesize_sallen_key_lowpass(200, series="E24"),
        ]
        for design in designs:
            with self.subTest(design["topology"]):
                self.assertTrue(design.get("spice_netlist"))
                self.assertIn("simulation", design)
                self.assertIn("kicad_netlist", design)
                self.assertIn('(export (version "E")', design["kicad_netlist"])

    def test_monte_carlo_yield_is_computed_from_mna(self):
        netlist = "Vin in 0 AC 1\nR1 in out 10k\nC1 out 0 100n\n.ac dec 20 1 100k\n"
        nominal = CircuitSimulator.simulate_netlist(netlist)
        wide = CircuitSimulator.simulate_monte_carlo(
            netlist, resistor_tolerance=0.01, capacitor_tolerance=0.05,
            num_runs=40, spec_min=nominal.cutoff_freq_hz * 0.5, spec_max=nominal.cutoff_freq_hz * 1.5,
        )
        tight = CircuitSimulator.simulate_monte_carlo(
            netlist, resistor_tolerance=0.01, capacitor_tolerance=0.05,
            num_runs=40, spec_min=nominal.cutoff_freq_hz * 1.0000001, spec_max=nominal.cutoff_freq_hz * 1.0000002,
        )
        self.assertEqual(wide["status"], "SUCCESS")
        self.assertEqual(wide["solver"], "mna")
        self.assertGreater(wide["yield_percent"], 90)
        self.assertGreater(wide["std_value"], 0)
        self.assertLess(tight["yield_percent"], 20)
        self.assertIn("yield_percent", wide)
        failed = CircuitSimulator.simulate_monte_carlo("D1 a b DMOD\n", num_runs=5)
        self.assertEqual(failed["status"], "ERROR")
        self.assertNotIn("yield_percent", failed)

    def test_instrumentation_amp_gain_comes_from_simulation(self):
        design = synthesize_instrumentation_amp(100, series="E96")
        self.assertEqual(design["status"], "SUCCESS")
        self.assertAlmostEqual(design["actual_gain"], 100, delta=1.0)
        self.assertIn("CDA_FIXED", design["spice_netlist"])
        self.assertNotIn("0.1%", design["components"]["IC"])


class TestKiCadAndRF(unittest.TestCase):
    def test_sallen_key_connectivity_and_jlcpcb_bom(self):
        design = synthesize_sallen_key_lowpass(100, series="E24")
        text = design["kicad_netlist"]
        self.assertIn('(export (version "E")', text)
        self.assertNotIn("(version D", text)
        self.assertNotIn(".kicad_sch", text)
        self.assertEqual(KiCadExporter.validate_text(text), [])
        # V- (pin 4) is on VEE, V+ (pin 8) is on VCC, neither is GND.
        self.assertIn('(net (code', text)
        vee = _net_block(text, "VEE")
        vcc = _net_block(text, "VCC")
        gnd = _net_block(text, "GND")
        self.assertIn('(pin "4")', vee)
        self.assertIn('(pin "8")', vcc)
        self.assertNotIn('(ref "U1") (pin "4")', gnd)
        self.assertNotIn('(ref "U1") (pin "8")', gnd)
        self.assertIn('(ref "J1")', text)
        csv_text = design["bom_csv"]
        self.assertTrue(csv_text.startswith("Comment,Designator,Footprint,LCSC Part #"))
        self.assertIn("E24", design["bom_table"])
        self.assertNotIn("0.1%", design["bom_table"])

    def test_capacitor_description_tracks_value_and_series(self):
        from cda.engine.components import capacitor_description, resistor_description
        self.assertIn("10%", resistor_description("E12"))
        self.assertNotIn("1%", resistor_description("E12"))
        self.assertIn("1%", resistor_description("E96"))
        big = capacitor_description(10e-6, "E24")
        self.assertNotIn("C0G", big)
        self.assertIn("E24", big)
        small = capacitor_description(100e-12, "E96")
        self.assertIn("C0G", small)
        self.assertIn("1%", small)

    def test_l_network_matches_and_s_parameters_of_a_series_resistor(self):
        for source, load in ((50, 200), (200, 50)):
            for kind in ("lowpass", "highpass"):
                design = design_l_network(source, load, 100e6, kind)
                self.assertEqual(design["status"], "SUCCESS", design)
                self.assertAlmostEqual(design["zin_ohm"]["re"], source, delta=source * 1e-3)
                self.assertAlmostEqual(design["zin_ohm"]["im"], 0, delta=source * 1e-3)
        params = s_parameters("R1 in out 50\n", 1e6, z0=50)
        self.assertEqual(params["status"], "SUCCESS")
        self.assertAlmostEqual(params["S11"]["re"], 1 / 3, places=3)
        self.assertAlmostEqual(params["S21"]["re"], 2 / 3, places=3)
        self.assertAlmostEqual(params["S12"]["re"], params["S21"]["re"], places=3)
        self.assertAlmostEqual(params["S11"]["im"], 0, places=3)


class TestMCPTools(unittest.TestCase):
    TOOL_NAMES = (
        "synthesize_active_filter",
        "simulate_spice_netlist",
        "snap_component_to_standard",
        "render_schematic_to_file",
        "run_monte_carlo",
        "design_l_network_match",
        "compute_s_parameters",
    )

    def test_registered_names_match_and_annotations_are_explicit(self):
        tools = asyncio.run(mcp.list_tools())
        by_name = {tool.name: tool for tool in tools}
        self.assertCountEqual(by_name, self.TOOL_NAMES)
        for name in self.TOOL_NAMES:
            ann = by_name[name].annotations
            self.assertIsNotNone(ann.title)
            for field in ("read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint"):
                self.assertIsInstance(getattr(ann, field), bool, name)
        render = by_name["render_schematic_to_file"].annotations
        self.assertFalse(render.read_only_hint)
        self.assertTrue(render.destructive_hint)
        self.assertFalse(render.open_world_hint)
        self.assertTrue(by_name["simulate_spice_netlist"].annotations.read_only_hint)
        self.assertFalse(by_name["simulate_spice_netlist"].annotations.open_world_hint)

    def test_each_tool_is_callable_by_name(self):
        snapped = snap_component_to_standard(4821, "resistor", "E24")
        self.assertAlmostEqual(snapped["standard_value"], 4700)
        simulated = simulate_spice_netlist(
            "Vin in 0 AC 1\nC1 in out 100n\nR1 out 0 10k\n",
            f_start_hz=1, f_stop_hz=1e5,
        )
        self.assertEqual(simulated["response_type"], "highpass")
        design = synthesize_active_filter("rc_lowpass", 500, series="E24")
        self.assertIn(design["status"], {"SUCCESS", "TOLERANCE_NOT_MET"})
        self.assertEqual(design["response_type"], "lowpass")
        monte = run_monte_carlo(design["spice_netlist"], num_runs=15)
        self.assertEqual(monte["status"], "SUCCESS")
        self.assertIn("yield_percent", monte)
        match = design_l_network_match(50, 200, 1e8, "lowpass")
        self.assertEqual(match["status"], "SUCCESS")
        params = compute_s_parameters("R1 in out 50\n", 1e6)
        self.assertEqual(params["status"], "SUCCESS")
        with tempfile.TemporaryDirectory() as directory:
            rendered = render_schematic_to_file(
                "rc_lowpass", "10 kΩ", "10 kΩ", "100 nF", "100 nF",
                output_filepath=str(Path(directory) / "cda-regression.svg"),
            )
            self.assertEqual(rendered["status"], "SUCCESS", rendered)
            self.assertTrue(Path(rendered["output_path"]).is_file())

    def test_skill_manifest_uses_registered_names(self):
        skill = json.loads((ROOT / "agensi" / "skill.json").read_text())
        names = {tool["name"] for tool in skill["tools"]}
        self.assertTrue(names, "skill.json lists no tools")
        self.assertTrue(names <= set(self.TOOL_NAMES))
        self.assertIn("run_monte_carlo", names)
        self.assertNotIn("simulate_ac", names)
        self.assertNotIn("pick_standard_parts", names)
        self.assertNotIn("export_kicad", names)

    def test_streamlit_source_and_studio_placeholders(self):
        app = (ROOT / "app.py").read_text()
        self.assertNotIn('"Stable"', app)
        self.assertNotIn("'Stable'", app)
        self.assertIn("phase_margin_label", app)
        self.assertIn("run_sim", app)
        self.assertIn("spice_netlist", app)
        studio = (ROOT / "studio.html").read_text()
        self.assertNotIn("{{ version }}", studio)
        self.assertNotIn("{{ user_config }}", studio)
        self.assertNotIn("{{ server_token }}", studio)
        self.assertIn("pyodide", studio.lower())
        notebook = (ROOT / "cda" / "wasm_notebook.py").read_text()
        tree = ast.parse(notebook)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        self.assertTrue(any(name.startswith("cda") for name in imported))
        self.assertFalse((ROOT / "assets").joinpath("postgresql-q8VEBKGg.svg").exists())
        self.assertFalse((ROOT / "assets").joinpath("trino-DFsJbQoT.svg").exists())


def _net_block(text: str, name: str) -> str:
    marker = f'(name "{name}")'
    start = text.index(marker)
    end = text.index("(net ", start + 1) if "(net " in text[start + 1:] else len(text)
    # end is relative if we searched a slice; recompute absolutely
    relative = text[start + 1:].find("(net ")
    end = len(text) if relative < 0 else start + 1 + relative
    return text[start:end]


if __name__ == "__main__":
    unittest.main()
