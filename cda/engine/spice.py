"""AC circuit solver: modified nodal analysis, with an optional ngspice backend.

The solver stamps a complex admittance matrix at each frequency and solves it
with ``numpy.linalg.solve``. Supported elements are R, L, C, independent
voltage and current sources, a voltage-controlled voltage source (SPICE ``E``),
and a single-ended op-amp (finite gain, optional single pole).

Anything else — diodes, transistors, behavioral sources, subcircuits other than
the op-amp model — is rejected. The solver returns ``status="ERROR"`` and does
not invent a transfer function.

SPICE scale suffixes
--------------------
Parsing follows SPICE, not the SI prefix a schematic caption sometimes uses:

===========  ==========
Suffix       Multiplier
===========  ==========
``f``        1e-15
``p``        1e-12
``n``        1e-9
``u`` / ``µ`` 1e-6
``m`` or ``M`` 1e-3  (both mean milli)
``k`` / ``K``  1e3
``meg``      1e6
``g``        1e9
``t``        1e12
===========  ==========

``1M`` is 0.001. ``1meg`` and ``1megohm`` are 1e6. A space between the number
and the suffix is allowed (``11.3 kΩ``, ``20 nF``, ``10 µF``). Trailing unit
words ``ohm`` / ``farad`` / ``henry`` are not scale factors; a bare ``F`` after
a number is the femto prefix, so write ``100nF`` or ``1e-7``, not ``1F``, for
one farad.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import scipy.signal as signal

# Magnitudes below this are reported at the floor. A transmission zero that
# lands on a frequency bin would otherwise print a meaningless -300 dB.
_MAG_FLOOR_DB = -120.0
_MAG_FLOOR_LIN = 10 ** (_MAG_FLOOR_DB / 20.0)

_GROUND_NAMES = {"0", "gnd", "ground"}
_OUTPUT_NAMES = {"out", "vout", "output", "vo"}
_UNSUPPORTED_PREFIXES = (
    "K", "F", "G", "H", "B", "D", "Q", "M", "J", "Z", "T", "O", "U", "S", "W", "Y", "P", "N",
)
_IGNORED_DIRECTIVES = {
    "end", "ends", "endc", "title", "print", "plot", "probe", "save", "options", "global",
}
_TRANSIENT_SOURCES = {"SIN", "PULSE", "EXP", "PWL", "SFFM", "AM", "TRNOISE", "TRRANDOM"}


class NetlistError(ValueError):
    """The netlist cannot be solved as written. Never turned into a fake SUCCESS."""


def parse_spice_value(val_str: Any) -> float:
    """Parse a SPICE numeric token. See the module docstring for suffixes.

    Raises ``ValueError`` on text that is not a value. Never returns a
    stand-in such as ``1.0``.
    """
    if isinstance(val_str, bool):
        raise ValueError(f"Cannot parse SPICE value {val_str!r}")
    if isinstance(val_str, (int, float)):
        value = float(val_str)
        if not math.isfinite(value):
            raise ValueError(f"Non-finite SPICE value {val_str!r}")
        return value

    raw = str(val_str).strip()
    if not raw:
        raise ValueError("Empty SPICE value")
    s = (
        raw.replace("Ω", "")
        .replace("Ω", "")
        .replace("ω", "")
        .replace("µ", "u")
        .replace("μ", "u")
        .strip()
    )
    try:
        return float(s)
    except ValueError:
        pass

    match = re.fullmatch(
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)[\s]*([A-Za-z]+)?",
        s,
    )
    if not match:
        raise ValueError(
            f"Cannot parse SPICE value {raw!r}. "
            "Expected a number with an optional SPICE suffix (k, meg, m, u, n, p, ...)."
        )
    number = float(match.group(1))
    suffix = (match.group(2) or "").lower()
    if not suffix:
        return number
    # Whole words are unit names. They must be tested before the prefix scan:
    # "farad" starts with the femto prefix.
    if suffix in {"ohm", "ohms", "farad", "farads", "henry", "henries"}:
        return number
    scales = (
        ("meg", 1e6),
        ("t", 1e12),
        ("g", 1e9),
        ("k", 1e3),
        ("m", 1e-3),
        ("u", 1e-6),
        ("n", 1e-9),
        ("p", 1e-12),
        ("f", 1e-15),
    )
    for prefix, multiplier in scales:
        if suffix.startswith(prefix):
            return number * multiplier
    raise ValueError(
        f"Unknown SPICE suffix {suffix!r} in {raw!r}. "
        "Use f, p, n, u, m, k, meg, g, or t. In SPICE, 'M' is milli and 'meg' is 1e6."
    )


def _is_suffix_token(token: str) -> bool:
    """True for a scale/unit word that was split from its number (``kΩ``, ``nF``, ``Ω``)."""
    if token in {"Ω", "Ω", "ω"}:
        return True
    text = (
        token.replace("Ω", "")
        .replace("Ω", "")
        .replace("ω", "")
        .replace("µ", "u")
        .replace("μ", "u")
    )
    return re.fullmatch(
        r"(?:meg|f|p|n|u|m|k|g|t)(?:ohm|ohms|farad|farads|henry|henries|f|h)?|(?:ohm|ohms|farad|farads|henry|henries)",
        text,
        flags=re.IGNORECASE,
    ) is not None


def _join_after(tokens: Sequence[str], skip: int) -> List[str]:
    """Join a spaced suffix only in the value tail, never across node names.

    ``I1 0 n AC 1`` must keep node ``n``. ``R1 in out 10 kΩ`` joins the value.
    """
    head = list(tokens[:skip])
    return head + _join_spaced_values(tokens[skip:])


def _join_spaced_values(tokens: Sequence[str]) -> List[str]:
    """Join ``10`` ``kΩ`` into ``10kΩ``. Node names are not suffixes, so they stay."""
    joined: List[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if (
            index + 1 < len(tokens)
            and _looks_like_value(token)
            and not any(char.isalpha() for char in token)
            and _is_suffix_token(tokens[index + 1])
        ):
            joined.append(token + tokens[index + 1])
            index += 2
            continue
        joined.append(token)
        index += 1
    return joined


def _looks_like_value(token: str) -> bool:
    if not token:
        return False
    head = token[0]
    if head in "+-." or head.isdigit():
        return True
    return False


def _canonical_node(name: str) -> str:
    if name.strip().lower() in _GROUND_NAMES:
        return "0"
    return name


def _strip_comment(line: str) -> str:
    # SPICE end-of-line comments: ';' or an unquoted '$'.
    for marker in (";", "$"):
        idx = line.find(marker)
        if idx >= 0:
            line = line[:idx]
    return line.strip()


def _logical_lines(netlist_text: str) -> List[str]:
    logical: List[str] = []
    buffer = ""
    for raw in netlist_text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("+") and buffer:
            buffer = f"{buffer} {stripped[1:].strip()}"
            continue
        if buffer:
            logical.append(buffer)
        buffer = stripped
    if buffer:
        logical.append(buffer)
    return logical


@dataclass(frozen=True)
class Resistor:
    name: str
    n1: str
    n2: str
    value: float


@dataclass(frozen=True)
class Capacitor:
    name: str
    n1: str
    n2: str
    value: float


@dataclass(frozen=True)
class Inductor:
    name: str
    n1: str
    n2: str
    value: float


@dataclass(frozen=True)
class VoltageSource:
    name: str
    np: str
    nm: str
    dc: float
    ac_mag: float
    ac_phase_deg: float


@dataclass(frozen=True)
class CurrentSource:
    name: str
    np: str
    nm: str
    dc: float
    ac_mag: float
    ac_phase_deg: float


@dataclass(frozen=True)
class VCVS:
    """SPICE E: V(np) - V(nm) = gain * (V(ncp) - V(ncm)). Gain is real."""

    name: str
    np: str
    nm: str
    ncp: str
    ncm: str
    gain: float


@dataclass(frozen=True)
class OpAmp:
    """Single-ended op-amp. V(out) - V(out_ref) = A(jω) * (V(vp) - V(vm)).

    ``A(jω) = A0 / (1 + jω/ωp)`` when ``fp_hz`` is set, otherwise ``A0``.
    """

    name: str
    out: str
    vp: str
    vm: str
    a0: float = 1.0e5
    fp_hz: Optional[float] = None
    out_ref: str = "0"


Element = Resistor | Capacitor | Inductor | VoltageSource | CurrentSource | VCVS | OpAmp


@dataclass
class AcDirective:
    sweep: str
    points: int
    f_start: float
    f_stop: float


@dataclass
class ParsedNetlist:
    elements: List[Element]
    ac: Optional[AcDirective]
    fixed: set
    raw: str


@dataclass
class AcSolution:
    frequency_hz: float
    node_voltage: Dict[str, complex]
    branch_current: Dict[str, complex]


def _parse_params(tokens: Sequence[str]) -> Tuple[List[str], Dict[str, str]]:
    positional: List[str] = []
    params: Dict[str, str] = {}
    for token in tokens:
        if "=" in token:
            key, value = token.split("=", 1)
            params[key.strip().lower()] = value.strip()
        else:
            positional.append(token)
    return positional, params


def _require_positive(name: str, kind: str, value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise NetlistError(f"{name}: {kind} value must be finite and > 0, got {value}")
    return value


def _parse_source(kind: str, name: str, tokens: Sequence[str]) -> VoltageSource | CurrentSource:
    if len(tokens) < 2:
        raise NetlistError(f"{name}: a source needs two nodes")
    np_ = _canonical_node(tokens[0])
    nm = _canonical_node(tokens[1])
    dc = 0.0
    ac_mag = 0.0
    ac_phase = 0.0
    rest = list(tokens[2:])
    index = 0
    while index < len(rest):
        token = rest[index]
        upper = token.upper()
        if upper in _TRANSIENT_SOURCES:
            raise NetlistError(
                f"{name}: {upper} is a transient specification. "
                "AC analysis needs an AC magnitude (for example 'AC 1')."
            )
        if upper == "DC":
            if index + 1 >= len(rest):
                raise NetlistError(f"{name}: DC is missing a value")
            dc = parse_spice_value(rest[index + 1])
            index += 2
            continue
        if upper == "AC":
            index += 1
            if index < len(rest) and rest[index].upper() not in {"DC", "AC"} and _looks_like_value(rest[index]):
                ac_mag = parse_spice_value(rest[index])
                index += 1
                if (
                    index < len(rest)
                    and rest[index].upper() not in {"DC", "AC"}
                    and _looks_like_value(rest[index])
                ):
                    ac_phase = parse_spice_value(rest[index])
                    index += 1
            else:
                ac_mag = 1.0
            continue
        if _looks_like_value(token):
            dc = parse_spice_value(token)
            index += 1
            continue
        raise NetlistError(f"{name}: unrecognized source token {token!r}")
    if kind == "V":
        return VoltageSource(name, np_, nm, dc, ac_mag, ac_phase)
    return CurrentSource(name, np_, nm, dc, ac_mag, ac_phase)


def _parse_opamp_gain(params: Dict[str, str], positional_extra: Sequence[str], name: str) -> Tuple[float, Optional[float]]:
    a0 = 1.0e5
    fp: Optional[float] = None
    if "a0" in params:
        a0 = parse_spice_value(params["a0"])
    elif "gain" in params:
        a0 = parse_spice_value(params["gain"])
    elif positional_extra:
        a0 = parse_spice_value(positional_extra[0])
    if "fp" in params:
        fp = parse_spice_value(params["fp"])
    elif "pole" in params:
        fp = parse_spice_value(params["pole"])
    elif len(positional_extra) >= 2:
        fp = parse_spice_value(positional_extra[1])
    if not math.isfinite(a0) or a0 <= 0:
        raise NetlistError(f"{name}: op-amp A0 must be finite and > 0")
    if fp is not None and (not math.isfinite(fp) or fp <= 0):
        raise NetlistError(f"{name}: op-amp pole frequency must be finite and > 0")
    if len(positional_extra) > 2:
        raise NetlistError(f"{name}: unexpected extra tokens {list(positional_extra[2:])}")
    unknown = set(params) - {"a0", "gain", "fp", "pole"}
    if unknown:
        raise NetlistError(f"{name}: unsupported op-amp parameters {sorted(unknown)}")
    return a0, fp


def _element_prefix(name: str) -> str:
    letters = []
    for char in name:
        if char.isalpha():
            letters.append(char.upper())
        else:
            break
    if not letters:
        raise NetlistError(
            f"Unrecognized netlist line starting with {name!r}. "
            "Component names must start with a SPICE element letter."
        )
    return "".join(letters)


def parse_netlist(netlist_text: str) -> ParsedNetlist:
    """Parse a SPICE deck. The first line is not discarded (it is not a title).

    A title may be a ``*`` comment or a ``.title`` directive. Dropping the
    first line, the way a SPICE program does, would silently delete a
    component when the caller omitted a title.
    """
    if not netlist_text or not str(netlist_text).strip():
        raise NetlistError("Netlist is empty.")

    elements: List[Element] = []
    fixed: set = set()
    ac: Optional[AcDirective] = None
    names: set = set()
    in_control = False

    for line in _logical_lines(netlist_text):
        if not line:
            continue
        if in_control:
            if line.lower().startswith(".endc"):
                in_control = False
            continue
        if line.startswith("*"):
            body = line[1:].strip()
            parts = body.split()
            if parts and parts[0].upper() == "CDA_FIXED":
                fixed.update(parts[1:])
            continue

        code = _strip_comment(line)
        if not code:
            continue
        if code.startswith("."):
            directive = code[1:].split()
            if not directive:
                continue
            key = directive[0].lower()
            if key == "control":
                in_control = True
                continue
            if key in _IGNORED_DIRECTIVES:
                continue
            if key == "ac":
                if ac is not None:
                    raise NetlistError("Only one .ac directive is supported.")
                if len(directive) != 5:
                    raise NetlistError(
                        f"Expected '.ac dec|lin|oct <points> <fstart> <fstop>', got {code!r}"
                    )
                sweep = directive[1].lower()
                if sweep not in {"dec", "lin", "oct"}:
                    raise NetlistError(f"Unsupported .ac sweep {directive[1]!r}. Use dec, lin, or oct.")
                try:
                    points = int(round(float(directive[2])))
                except ValueError as exc:
                    raise NetlistError(f".ac point count is not a number: {directive[2]!r}") from exc
                if points < 1 or (sweep == "lin" and points < 2):
                    raise NetlistError(".ac needs at least 1 point per decade/octave, or 2 linear points.")
                f_start = parse_spice_value(directive[3])
                f_stop = parse_spice_value(directive[4])
                if f_start <= 0 or f_stop <= f_start:
                    raise NetlistError(".ac frequencies must satisfy 0 < fstart < fstop.")
                ac = AcDirective(sweep, points, f_start, f_stop)
                continue
            raise NetlistError(
                f"Unsupported directive '.{key}'. This solver runs AC modified nodal analysis only. "
                "Transient, DC, .model, .subckt, .include, and .param are not applied, "
                "so they are rejected instead of ignored."
            )

        tokens = code.split()
        name = tokens[0]
        # SPICE element type is the first letter (Rload, Vin, Cout). OA / OPAMP
        # is the op-amp device and is recognized before the letter O, which
        # would otherwise be a lossy transmission line.
        if name in names:
            raise NetlistError(f"Duplicate component name {name}")
        names.add(name)
        args = tokens[1:]
        upper_name = name.upper()
        if upper_name.startswith("OPAMP") or upper_name.startswith("OA"):
            kind = "OA"
        else:
            kind = upper_name[0]

        if kind in {"R", "C", "L"}:
            positional, params = _parse_params(_join_after(args, 2))
            if params:
                raise NetlistError(
                    f"{name}: temperature coefficients and model parameters are not supported ({params})."
                )
            if len(positional) != 3:
                raise NetlistError(
                    f"{name}: expected '<node> <node> <value>', got {positional!r}"
                )
            n1 = _canonical_node(positional[0])
            n2 = _canonical_node(positional[1])
            value = _require_positive(name, kind, parse_spice_value(positional[2]))
            if n1 == n2:
                raise NetlistError(f"{name}: both terminals are the same node ({n1})")
            cls = {"R": Resistor, "C": Capacitor, "L": Inductor}[kind]
            elements.append(cls(name, n1, n2, value))
            continue

        if kind in {"V", "I"}:
            elements.append(_parse_source(kind, name, _join_after(args, 2)))
            continue

        if kind == "E":
            positional, params = _parse_params(_join_after(args, 4))
            if params or len(positional) != 5:
                raise NetlistError(
                    f"{name}: a VCVS is 'Ename n+ n- nc+ nc- gain' "
                    "(POLY and VALUE forms are not supported)."
                )
            gain = parse_spice_value(positional[4])
            if not math.isfinite(gain):
                raise NetlistError(f"{name}: gain is not finite")
            elements.append(
                VCVS(
                    name,
                    _canonical_node(positional[0]),
                    _canonical_node(positional[1]),
                    _canonical_node(positional[2]),
                    _canonical_node(positional[3]),
                    gain,
                )
            )
            continue

        if kind == "X":
            positional, params = _parse_params(args)
            if len(positional) < 2:
                raise NetlistError(f"{name}: subcircuit call is missing a model name")
            model = positional[-1]
            nodes = positional[:-1]
            if model.upper() not in {"OPAMP", "IDEAL_OPAMP"}:
                raise NetlistError(
                    f"{name}: subcircuit {model!r} is not supported. "
                    "The only subcircuit model is OPAMP, called as "
                    "'Xname vp vm out OPAMP [A0=1e5] [FP=10]'."
                )
            if len(nodes) not in {3, 4}:
                raise NetlistError(
                    f"{name}: OPAMP expects pins (vp vm out) or (vp vm out out_ref), got {nodes}"
                )
            extra: List[str] = []
            a0, fp = _parse_opamp_gain(params, extra, name)
            out_ref = _canonical_node(nodes[3]) if len(nodes) == 4 else "0"
            elements.append(
                OpAmp(
                    name,
                    _canonical_node(nodes[2]),
                    _canonical_node(nodes[0]),
                    _canonical_node(nodes[1]),
                    a0,
                    fp,
                    out_ref,
                )
            )
            continue

        if kind == "OA":
            positional, params = _parse_params(_join_after(args, 3))
            if len(positional) < 3:
                raise NetlistError(f"{name}: op-amp is 'OAname out vp vm [A0] [fp_hz]'")
            extra = positional[3:]
            a0, fp = _parse_opamp_gain(params, extra, name)
            out_ref = "0"
            elements.append(
                OpAmp(
                    name,
                    _canonical_node(positional[0]),
                    _canonical_node(positional[1]),
                    _canonical_node(positional[2]),
                    a0,
                    fp,
                    out_ref,
                )
            )
            continue

        raise NetlistError(
            f"Unsupported element {name}. "
            "Supported: R, L, C, V, I, E (VCVS), OA / X...OPAMP. "
            f"{name} was not simulated."
        )

    if in_control:
        raise NetlistError("Netlist has a .control block without .endc.")
    if not elements:
        raise NetlistError("Netlist has no components.")
    return ParsedNetlist(elements, ac, fixed, netlist_text)


def _phasor(magnitude: float, phase_deg: float) -> complex:
    if magnitude == 0:
        return 0j
    radians = math.radians(phase_deg)
    return magnitude * complex(math.cos(radians), math.sin(radians))


def _collect_nodes(elements: Sequence[Element]) -> List[str]:
    nodes: List[str] = []
    seen = set()

    def add(node: str) -> None:
        if node == "0" or node in seen:
            return
        seen.add(node)
        nodes.append(node)

    for element in elements:
        if isinstance(element, (Resistor, Capacitor, Inductor)):
            add(element.n1)
            add(element.n2)
        elif isinstance(element, (VoltageSource, CurrentSource)):
            add(element.np)
            add(element.nm)
        elif isinstance(element, VCVS):
            add(element.np)
            add(element.nm)
            add(element.ncp)
            add(element.ncm)
        elif isinstance(element, OpAmp):
            add(element.out)
            add(element.vp)
            add(element.vm)
            add(element.out_ref)
    return nodes


def solve_ac(parsed: ParsedNetlist, frequency_hz: float) -> AcSolution:
    """Solve one AC frequency. ``frequency_hz`` may be 0 (capacitors open, inductors shorted)."""
    if frequency_hz < 0 or not math.isfinite(frequency_hz):
        raise NetlistError(f"Frequency must be finite and >= 0, got {frequency_hz}")

    nodes = _collect_nodes(parsed.elements)
    if not nodes:
        raise NetlistError("The circuit has no nodes other than ground.")
    index = {node: i for i, node in enumerate(nodes)}
    extras: List[VoltageSource | VCVS | OpAmp] = [
        element
        for element in parsed.elements
        if isinstance(element, (VoltageSource, VCVS, OpAmp))
    ]
    size = len(nodes) + len(extras)
    matrix = np.zeros((size, size), dtype=np.complex128)
    rhs = np.zeros(size, dtype=np.complex128)
    omega = 2.0 * math.pi * frequency_hz

    def stamp_admittance(n1: str, n2: str, admittance: complex) -> None:
        for node_a, sign_a in ((n1, 1.0), (n2, -1.0)):
            if node_a == "0":
                continue
            row = index[node_a]
            for node_b, sign_b in ((n1, 1.0), (n2, -1.0)):
                if node_b == "0":
                    continue
                matrix[row, index[node_b]] += sign_a * sign_b * admittance

    def stamp_branch(row: int, positive: str, negative: str, coefficient: complex, into_rhs: complex) -> None:
        """Voltage constraint row, and the branch current into the KCL rows.

        The unknown at ``row`` is the current leaving ``positive`` through the
        branch and entering ``negative``.
        """
        if positive != "0":
            matrix[index[positive], row] += 1.0
            matrix[row, index[positive]] += coefficient
        if negative != "0":
            matrix[index[negative], row] -= 1.0
            matrix[row, index[negative]] -= coefficient
        rhs[row] += into_rhs

    for element in parsed.elements:
        if isinstance(element, Resistor):
            stamp_admittance(element.n1, element.n2, 1.0 / element.value)
        elif isinstance(element, Capacitor):
            stamp_admittance(element.n1, element.n2, 1j * omega * element.value)
        elif isinstance(element, Inductor):
            if omega == 0.0:
                # DC short. A finite stamp keeps the unknown a voltage; 0 V
                # would require an extra branch. A large conductance is the
                # short, and a singular result is still reported as an error.
                stamp_admittance(element.n1, element.n2, 1e9)
            else:
                stamp_admittance(element.n1, element.n2, 1.0 / (1j * omega * element.value))
        elif isinstance(element, CurrentSource):
            current = _phasor(element.ac_mag, element.ac_phase_deg)
            # Current leaves np through the source and arrives at nm.
            if element.np != "0":
                rhs[index[element.np]] -= current
            if element.nm != "0":
                rhs[index[element.nm]] += current

    for offset, element in enumerate(extras):
        row = len(nodes) + offset
        if isinstance(element, VoltageSource):
            stamp_branch(row, element.np, element.nm, 1.0 + 0j, _phasor(element.ac_mag, element.ac_phase_deg))
        elif isinstance(element, VCVS):
            stamp_branch(row, element.np, element.nm, 1.0 + 0j, 0j)
            gain = element.gain
            if element.ncp != "0":
                matrix[row, index[element.ncp]] -= gain
            if element.ncm != "0":
                matrix[row, index[element.ncm]] += gain
        elif isinstance(element, OpAmp):
            gain: complex = element.a0
            if element.fp_hz:
                pole = 2.0 * math.pi * element.fp_hz
                gain = element.a0 / (1.0 + 1j * omega / pole)
            stamp_branch(row, element.out, element.out_ref, 1.0 + 0j, 0j)
            if element.vp != "0":
                matrix[row, index[element.vp]] -= gain
            if element.vm != "0":
                matrix[row, index[element.vm]] += gain

    try:
        solution = np.linalg.solve(matrix, rhs)
    except np.linalg.LinAlgError as exc:
        raise NetlistError(
            "Modified nodal matrix is singular. A node is floating, or a loop of "
            "voltage sources has no impedance. No transfer function was invented."
        ) from exc

    residual = float(np.linalg.norm(matrix @ solution - rhs))
    scale = float(np.linalg.norm(rhs)) + float(np.linalg.norm(matrix)) * 1e-12 + 1e-18
    if not math.isfinite(residual) or residual > 1e-6 * scale:
        raise NetlistError(
            f"Modified nodal solution failed a residual check ({residual:.3e}). "
            "The circuit was not reported as a successful simulation."
        )
    if not np.all(np.isfinite(solution)):
        raise NetlistError("Modified nodal solution is not finite.")

    voltages = {"0": 0j}
    for node, row in index.items():
        voltages[node] = complex(solution[row])
    currents: Dict[str, complex] = {}
    for offset, element in enumerate(extras):
        currents[element.name] = complex(solution[len(nodes) + offset])
    return AcSolution(frequency_hz, voltages, currents)


def _frequency_grid(
    sweep: str,
    points: int,
    f_start: float,
    f_stop: float,
) -> np.ndarray:
    if f_start <= 0 or f_stop <= f_start:
        raise NetlistError("Frequency sweep must satisfy 0 < f_start < f_stop.")
    sweep = sweep.lower()
    if sweep == "lin":
        if points < 2:
            raise NetlistError("A linear sweep needs at least 2 points.")
        return np.linspace(f_start, f_stop, int(points))
    if points < 1:
        raise NetlistError("A sweep needs at least 1 point per decade or octave.")
    if sweep == "dec":
        decades = math.log10(f_stop / f_start)
        count = max(2, int(round(points * decades)) + 1)
        return np.logspace(math.log10(f_start), math.log10(f_stop), count)
    if sweep == "oct":
        octaves = math.log2(f_stop / f_start)
        count = max(2, int(round(points * octaves)) + 1)
        return np.logspace(math.log2(f_start), math.log2(f_stop), count, base=2.0)
    raise NetlistError(f"Unknown sweep {sweep!r}. Use dec, lin, or oct.")


def _ac_sources(parsed: ParsedNetlist) -> List[VoltageSource | CurrentSource]:
    return [
        element
        for element in parsed.elements
        if isinstance(element, (VoltageSource, CurrentSource)) and abs(element.ac_mag) > 0
    ]


def _default_input_node(parsed: ParsedNetlist, explicit: Optional[str]) -> Tuple[str, str]:
    """Return (input node, quantity). Quantity is 'voltage' or 'transimpedance'."""
    sources = _ac_sources(parsed)
    if not sources:
        raise NetlistError(
            "No AC excitation. Add a source with a non-zero AC magnitude "
            "(for example 'Vin in 0 AC 1'). DC values are shorts or opens at AC "
            "and are not used as the stimulus."
        )
    voltage_sources = [source for source in sources if isinstance(source, VoltageSource)]
    chosen = voltage_sources[0] if voltage_sources else sources[0]
    if explicit:
        node = _canonical_node(explicit)
        known = set(_collect_nodes(parsed.elements)) | {"0"}
        if node not in known:
            raise NetlistError(f"Input node {explicit!r} is not in the netlist. Nodes: {sorted(known)}")
        return node, "voltage" if voltage_sources else "transimpedance"
    if isinstance(chosen, VoltageSource):
        if chosen.np == "0":
            raise NetlistError(
                f"{chosen.name} has its positive node at ground. "
                "Pass input_node to choose the voltage used as the reference."
            )
        return chosen.np, "voltage"
    return chosen.nm if chosen.nm != "0" else chosen.np, "transimpedance"


def _default_output_node(parsed: ParsedNetlist, explicit: Optional[str], input_node: str) -> str:
    known = _collect_nodes(parsed.elements)
    known_set = set(known) | {"0"}
    if explicit:
        node = _canonical_node(explicit)
        if node not in known_set:
            raise NetlistError(
                f"Output node {explicit!r} is not in the netlist. Nodes: {sorted(known_set)}"
            )
        return node
    by_lower = {node.lower(): node for node in known}
    for candidate in _OUTPUT_NAMES:
        if candidate in by_lower:
            return by_lower[candidate]
    others = [node for node in known if node != input_node]
    if len(others) == 1:
        return others[0]
    raise NetlistError(
        "Cannot tell which node is the output. Name a node 'out' or pass output_node. "
        f"Nodes: {known}"
    )


def _db(linear: np.ndarray) -> np.ndarray:
    magnitude = np.abs(np.asarray(linear, dtype=np.complex128))
    safe = np.maximum(magnitude, _MAG_FLOOR_LIN)
    return 20.0 * np.log10(safe)


def _crossing(freqs: np.ndarray, mag_db: np.ndarray, level: float, direction: str) -> Optional[float]:
    """Log-frequency interpolation of a magnitude crossing.

    ``direction`` is ``down`` (magnitude falling through ``level``), ``up``,
    or ``any``. Returns the last match for ``up`` and the first for ``down``.
    """
    found: Optional[float] = None
    for i in range(len(mag_db) - 1):
        left, right = float(mag_db[i]), float(mag_db[i + 1])
        if left == right:
            continue
        if (left - level) * (right - level) > 0:
            continue
        falling = right < left
        if direction == "down" and not falling:
            continue
        if direction == "up" and falling:
            continue
        span = right - left
        fraction = (level - left) / span
        log_f = math.log(float(freqs[i])) + fraction * (
            math.log(float(freqs[i + 1])) - math.log(float(freqs[i]))
        )
        found = math.exp(log_f)
        if direction == "down":
            return found
    return found


def _slope_db_per_decade(freqs: np.ndarray, mag_db: np.ndarray, which: str) -> Optional[float]:
    if len(freqs) < 5:
        return None
    log_f = np.log10(freqs)
    if which == "high":
        mask = log_f >= (log_f[-1] - 1.0)
        if int(mask.sum()) < 5:
            mask = np.zeros(len(freqs), dtype=bool)
            mask[-max(5, len(freqs) // 5) :] = True
    else:
        mask = log_f <= (log_f[0] + 1.0)
        if int(mask.sum()) < 5:
            mask = np.zeros(len(freqs), dtype=bool)
            mask[: max(5, len(freqs) // 5)] = True
    if float(log_f[mask][-1] - log_f[mask][0]) < 1e-6:
        return None
    slope = float(np.polyfit(log_f[mask], mag_db[mask], 1)[0])
    if not math.isfinite(slope):
        return None
    return slope


def _band_level(mag_db: np.ndarray, which: str) -> float:
    count = max(1, len(mag_db) // 10)
    if which == "low":
        return float(np.median(mag_db[:count]))
    if which == "high":
        return float(np.median(mag_db[-count:]))
    return float(np.median(mag_db))


@dataclass
class ResponseMetrics:
    response_type: str
    cutoff_freq_hz: Optional[float]
    center_freq_hz: Optional[float]
    lower_cutoff_hz: Optional[float]
    upper_cutoff_hz: Optional[float]
    passband_gain_db: float
    gain_linear: float
    peak_gain_db: float
    bandwidth_hz: Optional[float]
    rolloff_db_per_decade: Optional[float]
    phase_margin_deg: Optional[float]
    notch_freq_hz: Optional[float]
    notch_depth_db: Optional[float]
    notch_magnitude_db: Optional[float]
    notes: List[str]


def analyze_response(freqs: np.ndarray, h: np.ndarray) -> ResponseMetrics:
    """Classify a transfer function and extract corners from simulated samples."""
    mag_db = _db(h)
    phase_deg = np.angle(h, deg=True)
    low = _band_level(mag_db, "low")
    high = _band_level(mag_db, "high")
    peak_index = int(np.argmax(mag_db))
    dip_index = int(np.argmin(mag_db))
    peak = float(mag_db[peak_index])
    dip = float(mag_db[dip_index])
    n = len(mag_db)
    peak_interior = 0 < peak_index < n - 1
    dip_interior = 0 < dip_index < n - 1

    notch = dip_interior and dip < low - 6.0 and dip < high - 6.0 and (low - dip) >= (peak - max(low, high) - 1.0)
    bandpass = (
        peak_interior
        and peak > low + 6.0
        and peak > high + 6.0
        and abs(low - high) <= 6.0
    )
    if notch and bandpass:
        # A deep dip wins when both features exist; the dip test is the notch.
        bandpass = (peak - max(low, high)) > (min(low, high) - dip)

    if notch and not bandpass:
        response = "notch"
    elif bandpass:
        response = "bandpass"
    elif high > low + 3.0:
        response = "highpass"
    elif low > high + 3.0:
        response = "lowpass"
    else:
        response = "flat"

    cutoff: Optional[float] = None
    center: Optional[float] = None
    lower: Optional[float] = None
    upper: Optional[float] = None
    bandwidth: Optional[float] = None
    notch_freq: Optional[float] = None
    notch_depth: Optional[float] = None
    notch_mag: Optional[float] = None
    rolloff_which = "high"
    notes: List[str] = []

    if response == "lowpass":
        passband = low
        cutoff = _crossing(freqs, mag_db, passband - 3.0103, "down")
        bandwidth = cutoff
        rolloff_which = "high"
    elif response == "highpass":
        passband = high
        cutoff = _crossing(freqs, mag_db, passband - 3.0103, "up")
        rolloff_which = "low"
    elif response == "bandpass":
        passband = peak
        center = float(freqs[peak_index])
        lower = _crossing(freqs[: peak_index + 1], mag_db[: peak_index + 1], peak - 3.0103, "up")
        upper = None
        if peak_index < n - 1:
            upper = _crossing(freqs[peak_index:], mag_db[peak_index:], peak - 3.0103, "down")
        if lower is not None and upper is not None:
            bandwidth = upper - lower
        cutoff = center
        notes.append("cutoff_freq_hz is the bandpass center (frequency of peak gain), not a lowpass corner.")
        rolloff_which = "high"
    elif response == "notch":
        passband = max(low, high)
        notch_freq = float(freqs[dip_index])
        notch_mag = dip
        notch_depth = dip - passband
        center = notch_freq
        notes.append("cutoff_freq_hz is empty for a notch; notch_freq_hz is the frequency of minimum gain.")
        rolloff_which = "high"
    else:
        passband = float(np.median(mag_db))
        notes.append("Response is flat across the sweep; there is no -3 dB corner.")

    if np.any(np.abs(h) <= _MAG_FLOOR_LIN * 1.01):
        notes.append(
            f"One or more bins are at the {_MAG_FLOOR_DB:.0f} dB numerical floor. "
            "A deeper transmission zero is reported at that floor rather than as an exact zero."
        )
        if notch_depth is not None and notch_mag is not None and notch_mag <= _MAG_FLOOR_DB + 0.05:
            notch_depth = _MAG_FLOOR_DB - passband
            notch_mag = _MAG_FLOOR_DB

    rolloff = _slope_db_per_decade(freqs, mag_db, rolloff_which)
    gain_linear = float(10 ** (passband / 20.0))

    phase_margin: Optional[float] = None
    # A 0 dB filter sits on the crossing, so a phase reading there is not a margin.
    if low > 3.0:
        cross = _crossing(freqs, mag_db, 0.0, "down")
        if cross is not None:
            phase_at = float(np.interp(math.log(cross), np.log(freqs), phase_deg))
            margin = 180.0 + phase_at
            phase_margin = float((margin + 180.0) % 360.0 - 180.0)
            notes.append(
                "phase_margin_deg is 180° plus the phase of this transfer function at its "
                "downward 0 dB crossing. It is the loop phase margin only when the netlist "
                "is the loop gain, which this solver does not infer."
            )

    return ResponseMetrics(
        response_type=response,
        cutoff_freq_hz=None if cutoff is None else float(cutoff),
        center_freq_hz=None if center is None else float(center),
        lower_cutoff_hz=None if lower is None else float(lower),
        upper_cutoff_hz=None if upper is None else float(upper),
        passband_gain_db=float(passband),
        gain_linear=gain_linear,
        peak_gain_db=peak,
        bandwidth_hz=None if bandwidth is None else float(bandwidth),
        rolloff_db_per_decade=None if rolloff is None else float(rolloff),
        phase_margin_deg=phase_margin,
        notch_freq_hz=notch_freq,
        notch_depth_db=None if notch_depth is None else float(notch_depth),
        notch_magnitude_db=None if notch_mag is None else float(notch_mag),
        notes=notes,
    )


def _refine_extremum(
    parsed: ParsedNetlist,
    input_node: str,
    output_node: str,
    f_center: float,
    span: float,
    find: str,
    reference_current: Optional[CurrentSource] = None,
) -> Tuple[float, complex]:
    """Re-solve a linear neighborhood and return (frequency, H) at the extremum."""
    f_lo = max(f_center * (1.0 - span), f_center / 50.0, 1e-6)
    f_hi = f_center * (1.0 + span)
    if f_hi <= f_lo:
        f_hi = f_lo * 1.1
    grid = np.linspace(f_lo, f_hi, 121)
    values = np.array(
        [
            _transfer_at(parsed, float(f), input_node, output_node, reference_current)
            for f in grid
        ]
    )
    mags = np.abs(values)
    pick = int(np.argmin(mags) if find == "min" else np.argmax(mags))
    return float(grid[pick]), complex(values[pick])


def _reference_current(parsed: ParsedNetlist) -> Optional[CurrentSource]:
    """When the stimulus is only a current source, H is V(out)/I, not V/V."""
    voltages = [
        element
        for element in parsed.elements
        if isinstance(element, VoltageSource) and abs(element.ac_mag) > 0
    ]
    currents = [
        element
        for element in parsed.elements
        if isinstance(element, CurrentSource) and abs(element.ac_mag) > 0
    ]
    if voltages or not currents:
        return None
    return currents[0]


def _transfer_at(
    parsed: ParsedNetlist,
    frequency: float,
    input_node: str,
    output_node: str,
    reference_current: Optional[CurrentSource] = None,
) -> complex:
    solution = solve_ac(parsed, frequency)
    vout = solution.node_voltage.get(output_node, 0j)
    if reference_current is not None:
        current = _phasor(reference_current.ac_mag, reference_current.ac_phase_deg)
        if abs(current) < 1e-30:
            raise NetlistError(f"{reference_current.name} has zero AC current.")
        return vout / current
    vin = solution.node_voltage.get(input_node, 0j)
    if abs(vin) < 1e-18:
        raise NetlistError(
            f"Input node {input_node!r} is ~0 V at {frequency:.6g} Hz, so Vout/Vin is undefined. "
            "Choose the source's positive node as input_node, or add a source resistance and "
            "measure after it on purpose."
        )
    return vout / vin


def _render_ascii_bode(
    freqs: Sequence[float],
    mag_db: Sequence[float],
    response_type: str,
    cutoff_hz: Optional[float],
    notch_hz: Optional[float],
    height: int = 12,
    width: int = 52,
) -> str:
    """Magnitude plot. Top row is the highest dB; the left column is the lowest frequency."""
    if len(freqs) == 0:
        return ""
    order = np.argsort(np.asarray(freqs, dtype=float))
    freqs_a = np.asarray(freqs, dtype=float)[order]
    mag_a = np.asarray(mag_db, dtype=float)[order]
    columns = np.linspace(0, len(mag_a) - 1, width, dtype=int)
    sampled_mag = mag_a[columns].astype(float)
    sampled_f = freqs_a[columns]
    # A narrow notch or peak can fall between uniform columns. Pin the extreme
    # into the nearest column so the axis scale and the trace show it.
    for extreme in (int(np.argmin(mag_a)), int(np.argmax(mag_a))):
        nearest = int(np.argmin(np.abs(np.log(sampled_f) - math.log(float(freqs_a[extreme])))))
        if abs(float(mag_a[extreme]) - float(sampled_mag[nearest])) > 3.0:
            sampled_mag[nearest] = float(mag_a[extreme])
    high = float(np.max(sampled_mag))
    low = float(np.min(sampled_mag))
    if high - low < 1e-3:
        high += 1.0
        low -= 1.0
    grid = [[" " for _ in range(width)] for _ in range(height)]
    for column, mag in enumerate(sampled_mag):
        fraction = (float(mag) - low) / (high - low)
        row_from_bottom = int(round(fraction * (height - 1)))
        row_from_bottom = min(max(row_from_bottom, 0), height - 1)
        grid[height - 1 - row_from_bottom][column] = "*"
    lines = [
        "Magnitude (dB) vs Frequency (Hz)",
        f"{high:+6.1f} dB ┌" + "─" * width + "┐",
    ]
    for row in grid:
        lines.append("          │" + "".join(row) + "│")
    lines.append(f"{low:+6.1f} dB └" + "─" * width + "┘")
    left = f"{sampled_f[0]:.3g} Hz"
    right = f"{sampled_f[-1]:.3g} Hz"
    gap = max(1, width - len(left) - len(right))
    lines.append("           " + left + " " * gap + right)
    lines.append(f"           response: {response_type}")
    if response_type == "notch" and notch_hz:
        lines.append(f"           --> Detected Notch Center: {notch_hz:.2f} Hz")
    elif cutoff_hz:
        lines.append(f"           --> Detected -3dB Cutoff: {cutoff_hz:.2f} Hz")
    return "\n".join(lines)


@dataclass
class SimulationResult:
    """AC sweep telemetry. ``status`` is ``SUCCESS`` only when the solve is real."""

    frequencies: List[float]
    magnitude_db: List[float]
    phase_deg: List[float]
    cutoff_freq_hz: Optional[float] = None
    passband_gain_db: Optional[float] = None
    peak_gain_db: Optional[float] = None
    bandwidth_hz: Optional[float] = None
    rolloff_db_per_decade: Optional[float] = None
    phase_margin_deg: Optional[float] = None
    ascii_bode_plot: str = ""
    netlist_echo: str = ""
    status: str = "SUCCESS"
    notes: List[str] = field(default_factory=list)
    response_type: Optional[str] = None
    center_freq_hz: Optional[float] = None
    lower_cutoff_hz: Optional[float] = None
    upper_cutoff_hz: Optional[float] = None
    gain_linear: Optional[float] = None
    notch_freq_hz: Optional[float] = None
    notch_depth_db: Optional[float] = None
    notch_magnitude_db: Optional[float] = None
    probe_hz: Optional[float] = None
    probe_magnitude_db: Optional[float] = None
    quantity: str = "voltage"
    solver: str = "mna"
    input_node: Optional[str] = None
    output_node: Optional[str] = None

    def phase_margin_label(self) -> str:
        """UI label. Missing phase margin is ``N/A``, never ``Stable``."""
        if self.phase_margin_deg is None:
            return "N/A"
        return f"{self.phase_margin_deg:.1f}°"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "response_type": self.response_type,
            "solver": self.solver,
            "quantity": self.quantity,
            "input_node": self.input_node,
            "output_node": self.output_node,
            "cutoff_freq_hz": self.cutoff_freq_hz,
            "center_freq_hz": self.center_freq_hz,
            "lower_cutoff_hz": self.lower_cutoff_hz,
            "upper_cutoff_hz": self.upper_cutoff_hz,
            "passband_gain_db": self.passband_gain_db,
            "gain_linear": self.gain_linear,
            "peak_gain_db": self.peak_gain_db,
            "bandwidth_hz": self.bandwidth_hz,
            "rolloff_db_per_decade": self.rolloff_db_per_decade,
            "phase_margin_deg": self.phase_margin_deg,
            "phase_margin_label": self.phase_margin_label(),
            "notch_freq_hz": self.notch_freq_hz,
            "notch_depth_db": self.notch_depth_db,
            "notch_magnitude_db": self.notch_magnitude_db,
            "probe_hz": self.probe_hz,
            "probe_magnitude_db": self.probe_magnitude_db,
            "ascii_plot": self.ascii_bode_plot,
            "notes": self.notes,
            "frequencies": self.frequencies,
            "magnitude_db": self.magnitude_db,
            "phase_deg": self.phase_deg,
        }


def _error_result(message: str, echo: str = "", solver: str = "mna") -> SimulationResult:
    return SimulationResult(
        frequencies=[],
        magnitude_db=[],
        phase_deg=[],
        status="ERROR",
        notes=[message],
        netlist_echo=echo,
        solver=solver,
        ascii_bode_plot="",
    )


def _result_from_transfer(
    freqs: np.ndarray,
    h: np.ndarray,
    *,
    echo: str,
    solver: str,
    quantity: str,
    input_node: Optional[str],
    output_node: Optional[str],
    probe_hz: Optional[float],
    probe_h: Optional[complex],
    extra_notes: Optional[List[str]] = None,
) -> SimulationResult:
    metrics = analyze_response(freqs, h)
    mag_db = _db(h)
    phase = np.angle(h, deg=True)
    probe_db = None
    if probe_h is not None:
        probe_db = float(_db(np.array([probe_h]))[0])
    notes = list(metrics.notes)
    if extra_notes:
        notes.extend(extra_notes)
    if quantity == "transimpedance":
        notes.append(
            "The only AC stimulus is a current source. Magnitudes are 20·log10(|Vout/Iin|) "
            "in dB(ohm), not a voltage gain."
        )
    notes.append(f"Passband level: {metrics.passband_gain_db:.2f} dB")
    if metrics.cutoff_freq_hz and metrics.response_type in {"lowpass", "highpass"}:
        notes.append(f"Identified -3 dB corner: {metrics.cutoff_freq_hz:.2f} Hz")
    if metrics.notch_freq_hz:
        notes.append(
            f"Notch center {metrics.notch_freq_hz:.3f} Hz, "
            f"depth {metrics.notch_depth_db:.1f} dB relative to the passband"
        )
    plot = _render_ascii_bode(
        freqs.tolist(),
        mag_db.tolist(),
        metrics.response_type,
        metrics.cutoff_freq_hz,
        metrics.notch_freq_hz,
    )
    return SimulationResult(
        frequencies=[float(f) for f in freqs],
        magnitude_db=[float(m) for m in mag_db],
        phase_deg=[float(p) for p in phase],
        cutoff_freq_hz=metrics.cutoff_freq_hz,
        passband_gain_db=round(metrics.passband_gain_db, 4),
        peak_gain_db=round(metrics.peak_gain_db, 4),
        bandwidth_hz=None if metrics.bandwidth_hz is None else float(metrics.bandwidth_hz),
        rolloff_db_per_decade=None
        if metrics.rolloff_db_per_decade is None
        else round(metrics.rolloff_db_per_decade, 2),
        phase_margin_deg=None if metrics.phase_margin_deg is None else round(metrics.phase_margin_deg, 2),
        ascii_bode_plot=plot,
        netlist_echo=echo,
        status="SUCCESS",
        notes=notes,
        response_type=metrics.response_type,
        center_freq_hz=metrics.center_freq_hz,
        lower_cutoff_hz=metrics.lower_cutoff_hz,
        upper_cutoff_hz=metrics.upper_cutoff_hz,
        gain_linear=metrics.gain_linear,
        notch_freq_hz=metrics.notch_freq_hz,
        notch_depth_db=None if metrics.notch_depth_db is None else round(metrics.notch_depth_db, 2),
        notch_magnitude_db=None if metrics.notch_magnitude_db is None else round(metrics.notch_magnitude_db, 2),
        probe_hz=probe_hz,
        probe_magnitude_db=None if probe_db is None else round(probe_db, 3),
        quantity=quantity,
        solver=solver,
        input_node=input_node,
        output_node=output_node,
    )


def _ngspice_available() -> bool:
    return shutil.which("ngspice") is not None


def _strip_directives_for_ngspice(netlist_text: str) -> str:
    kept: List[str] = []
    in_control = False
    for line in _logical_lines(netlist_text):
        if in_control:
            if line.lower().startswith(".endc"):
                in_control = False
            continue
        if not line or line.startswith("*"):
            continue
        if line.startswith("."):
            key = line[1:].split()[0].lower() if line[1:].split() else ""
            if key == "control":
                in_control = True
            # Drop .ac, .end, .control. Elements only.
            continue
        kept.append(_strip_comment(line))
    return "\n".join(kept)


def _parse_ngspice_print(stdout: str, node: str) -> Tuple[np.ndarray, np.ndarray]:
    """Parse ``print v(node)`` complex columns from an ngspice batch log."""
    freqs: List[float] = []
    values: List[complex] = []
    number = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    pattern = re.compile(
        rf"(?:^\s*\d+\s+)?({number})\s+({number})\s*,\s*({number})\s*$"
    )
    for line in stdout.splitlines():
        match = pattern.match(line.strip())
        if not match:
            continue
        freqs.append(float(match.group(1)))
        values.append(complex(float(match.group(2)), float(match.group(3))))
    if len(freqs) < 2:
        raise NetlistError(
            f"ngspice did not return a complex sweep for v({node}). "
            f"Output started: {stdout[:500]!r}"
        )
    return np.array(freqs), np.array(values, dtype=np.complex128)


def _simulate_ngspice(
    parsed: ParsedNetlist,
    freqs_request: np.ndarray,
    sweep: str,
    points: int,
    f_start: float,
    f_stop: float,
    input_node: str,
    output_node: str,
    probe_hz: Optional[float],
) -> SimulationResult:
    if not _ngspice_available():
        return _error_result(
            "ngspice is not installed on PATH. Refusing to pretend an ngspice run succeeded. "
            "Use backend='mna' for the built-in modified nodal solver.",
            echo=parsed.raw,
            solver="ngspice",
        )
    body = _strip_directives_for_ngspice(parsed.raw)
    ac_line = f"ac {sweep} {int(points)} {f_start} {f_stop}"
    # ngspice node names are case-insensitive. Quote nothing; our nodes are plain.
    deck = "\n".join(
        [
            "* CDA ngspice deck",
            body,
            ".control",
            "set nobreak",
            ac_line,
            f"print v({output_node}) v({input_node})",
            ".endc",
            ".end",
            "",
        ]
    )
    try:
        with tempfile.TemporaryDirectory(prefix="cda-ngspice-") as directory:
            path = os.path.join(directory, "circuit.cir")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(deck)
            completed = subprocess.run(
                ["ngspice", "-b", path],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _error_result(f"ngspice failed to run: {exc}", echo=parsed.raw, solver="ngspice")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        return _error_result(
            f"ngspice exited {completed.returncode}: {detail[:800]}",
            echo=parsed.raw,
            solver="ngspice",
        )
    try:
        # print emits the vectors in order. ngspice batches them as separate
        # tables; split on the legend line and take the two complex tables.
        stdout = completed.stdout
        chunks = re.split(r"(?i)(?=^\s*index\s+frequency)", stdout, flags=re.M)
        tables = [chunk for chunk in chunks if re.search(r"(?i)frequency", chunk)]
        if len(tables) < 2:
            freq_o, vout = _parse_ngspice_print(stdout, output_node)
            vin = np.ones_like(vout)
        else:
            freq_o, vout = _parse_ngspice_print(tables[0], output_node)
            freq_i, vin = _parse_ngspice_print(tables[1], input_node)
            if len(freq_o) != len(freq_i) or np.max(np.abs(freq_o - freq_i)) > 1e-6 * np.max(freq_o):
                raise NetlistError("ngspice input and output sweeps are not on the same frequency grid.")
        if np.any(np.abs(vin) < 1e-18):
            raise NetlistError(f"ngspice reports ~0 V at input node {input_node!r}.")
        h = vout / vin
    except NetlistError as exc:
        return _error_result(str(exc), echo=parsed.raw, solver="ngspice")
    probe_h = None
    if probe_hz is not None and len(freq_o):
        # Nearest bin. The MNA backend solves the probe frequency exactly;
        # ngspice's batch print is whatever grid .ac produced.
        nearest = int(np.argmin(np.abs(freq_o - probe_hz)))
        probe_h = complex(h[nearest])
    return _result_from_transfer(
        freq_o,
        h,
        echo=parsed.raw,
        solver="ngspice",
        quantity="voltage",
        input_node=input_node,
        output_node=output_node,
        probe_hz=probe_hz,
        probe_h=probe_h,
        extra_notes=["Solved by ngspice (batch mode), not by the built-in MNA solver."],
    )


class CircuitSimulator:
    """AC simulation of SPICE netlists and rational transfer functions."""

    parse_value = staticmethod(parse_spice_value)

    @classmethod
    def simulate_transfer_function(
        cls,
        num_coeffs: List[float],
        den_coeffs: List[float],
        f_start: float = 1.0,
        f_stop: float = 100000.0,
        points_per_decade: int = 50,
        netlist_name: str = "Transfer function",
    ) -> SimulationResult:
        """Frequency response of H(s) = N(s) / D(s), highest power first."""
        try:
            if f_start <= 0 or f_stop <= f_start:
                raise NetlistError("Transfer-function sweep must satisfy 0 < f_start < f_stop.")
            decades = math.log10(f_stop / f_start)
            total = max(2, int(round(decades * points_per_decade)) + 1)
            freqs = np.logspace(math.log10(f_start), math.log10(f_stop), total)
            _w, h = signal.freqs(num_coeffs, den_coeffs, worN=2.0 * np.pi * freqs)
        except (NetlistError, ValueError, np.linalg.LinAlgError) as exc:
            return _error_result(str(exc), echo=netlist_name, solver="transfer-function")
        return _result_from_transfer(
            freqs,
            np.asarray(h, dtype=np.complex128),
            echo=netlist_name,
            solver="transfer-function",
            quantity="voltage",
            input_node=None,
            output_node=None,
            probe_hz=None,
            probe_h=None,
        )

    @classmethod
    def simulate_netlist(
        cls,
        netlist_text: str,
        f_start: Optional[float] = None,
        f_stop: Optional[float] = None,
        points: Optional[int] = None,
        sweep: Optional[str] = None,
        input_node: Optional[str] = None,
        output_node: Optional[str] = None,
        probe_hz: Optional[float] = None,
        backend: str = "mna",
    ) -> SimulationResult:
        """AC sweep of a SPICE netlist.

        Parameters
        ----------
        f_start, f_stop, points, sweep:
            Override the netlist ``.ac`` line. When an argument is omitted, the
            ``.ac`` value is used. When the netlist has no ``.ac`` line the
            default is a decade sweep from 1 Hz to 100 kHz with 40 points per
            decade. Passing ``f_start`` / ``f_stop`` always replaces the
            frequency limits; it does not replace ``dec`` vs ``lin`` unless
            ``sweep`` is set too.
        input_node, output_node:
            Nodes used for H = V(output) / V(input). Defaults are the positive
            node of the first AC voltage source, and a node named ``out`` when
            one exists.
        backend:
            ``mna`` (default) is this module's solver. ``ngspice`` runs ngspice
            and returns an error if it is not installed or its output cannot be
            parsed. ``auto`` uses ngspice when it is installed and its result
            agrees with MNA at the band edges; otherwise it uses MNA and says so.
        """
        try:
            parsed = parse_netlist(netlist_text)
            in_node, quantity = _default_input_node(parsed, input_node)
            out_node = _default_output_node(parsed, output_node, in_node)
            directive = parsed.ac
            sweep_name = (sweep or (directive.sweep if directive else "dec")).lower()
            point_count = points if points is not None else (directive.points if directive else 40)
            start = f_start if f_start is not None else (directive.f_start if directive else 1.0)
            stop = f_stop if f_stop is not None else (directive.f_stop if directive else 1.0e5)
            grid = _frequency_grid(sweep_name, int(point_count), float(start), float(stop))
            reference_current = _reference_current(parsed)
        except (NetlistError, ValueError) as exc:
            return _error_result(str(exc), echo=netlist_text, solver=backend)

        backend_name = backend.lower().strip()
        if backend_name not in {"mna", "ngspice", "auto"}:
            return _error_result(
                f"Unknown backend {backend!r}. Use 'mna', 'ngspice', or 'auto'.",
                echo=netlist_text,
            )
        if backend_name == "ngspice":
            return _simulate_ngspice(
                parsed, grid, sweep_name, int(point_count), float(start), float(stop), in_node, out_node, probe_hz
            )

        try:
            h = np.array(
                [
                    _transfer_at(parsed, float(freq), in_node, out_node, reference_current)
                    for freq in grid
                ],
                dtype=np.complex128,
            )
            probe_h = None
            if probe_hz is not None:
                if probe_hz <= 0:
                    raise NetlistError("probe_hz must be > 0")
                probe_h = _transfer_at(parsed, float(probe_hz), in_node, out_node, reference_current)
            # Refine notch / bandpass centers so the reported frequency is not
            # just the nearest coarse bin. A second, tighter pass locates a
            # transmission zero that sits between the first-pass bins.
            preliminary = analyze_response(grid, h)
            if preliminary.response_type == "notch" and preliminary.notch_freq_hz:
                refined_f, refined_h = _refine_extremum(
                    parsed, in_node, out_node, preliminary.notch_freq_hz, span=0.08, find="min",
                    reference_current=reference_current,
                )
                refined_f, refined_h = _refine_extremum(
                    parsed, in_node, out_node, refined_f, span=0.004, find="min",
                    reference_current=reference_current,
                )
                # Splice the refined sample in so analyze_response sees the true minimum.
                grid = np.append(grid, refined_f)
                h = np.append(h, refined_h)
                order = np.argsort(grid)
                grid = grid[order]
                h = h[order]
            elif preliminary.response_type == "bandpass" and preliminary.center_freq_hz:
                refined_f, refined_h = _refine_extremum(
                    parsed, in_node, out_node, preliminary.center_freq_hz, span=0.08, find="max",
                    reference_current=reference_current,
                )
                grid = np.append(grid, refined_f)
                h = np.append(h, refined_h)
                order = np.argsort(grid)
                grid = grid[order]
                h = h[order]
        except (NetlistError, ValueError, np.linalg.LinAlgError) as exc:
            return _error_result(str(exc), echo=netlist_text, solver="mna")

        result = _result_from_transfer(
            grid,
            h,
            echo=netlist_text,
            solver="mna",
            quantity=quantity,
            input_node=in_node,
            output_node=out_node,
            probe_hz=probe_hz,
            probe_h=probe_h,
        )
        if backend_name == "auto":
            if not _ngspice_available():
                result.notes.append("backend=auto: ngspice is not installed; solved with MNA.")
            else:
                ng = _simulate_ngspice(
                    parsed, grid, sweep_name, int(point_count), float(start), float(stop), in_node, out_node, probe_hz
                )
                if ng.status != "SUCCESS" or not ng.frequencies:
                    result.notes.append(
                        "backend=auto: ngspice did not return a usable sweep; solved with MNA. "
                        + (ng.notes[0] if ng.notes else "")
                    )
                else:
                    # Compare the two solvers at the ends and the middle. Disagree
                    # → keep MNA and say so, rather than return a bad ngspice parse.
                    mags = []
                    for frac in (0.0, 0.5, 1.0):
                        target = result.frequencies[int(frac * (len(result.frequencies) - 1))]
                        i_m = int(np.argmin(np.abs(np.array(result.frequencies) - target)))
                        i_n = int(np.argmin(np.abs(np.array(ng.frequencies) - target)))
                        mags.append(abs(result.magnitude_db[i_m] - ng.magnitude_db[i_n]))
                    if max(mags) <= 1.0:
                        ng.notes.append("backend=auto: ngspice agrees with MNA within 1 dB at the checked bins.")
                        return ng
                    result.notes.append(
                        "backend=auto: ngspice disagreed with MNA by more than 1 dB; "
                        "returning the MNA solution."
                    )
        return result

    @classmethod
    def ac_voltage(
        cls,
        netlist_text: str,
        frequency_hz: float,
        node: str,
    ) -> complex:
        """Complex node voltage at one frequency, for impedance and S-parameter helpers."""
        parsed = parse_netlist(netlist_text)
        solution = solve_ac(parsed, frequency_hz)
        key = _canonical_node(node)
        if key not in solution.node_voltage:
            raise NetlistError(f"Node {node!r} is not in the netlist.")
        return solution.node_voltage[key]

    @classmethod
    def simulate_monte_carlo(
        cls,
        netlist: str,
        resistor_tolerance: float = 0.01,
        capacitor_tolerance: float = 0.05,
        num_runs: int = 100,
        f_start: Optional[float] = None,
        f_stop: Optional[float] = None,
        points: Optional[int] = None,
        inductor_tolerance: float = 0.05,
        spec_min: Optional[float] = None,
        spec_max: Optional[float] = None,
        metric: str = "auto",
        probe_hz: Optional[float] = None,
        seed: int = 42,
    ) -> Dict[str, Any]:
        """Monte Carlo over the MNA solver.

        Each run multiplies every R, L, and C by an independent Gaussian sample
        with standard deviation ``tolerance / 3`` (so the tolerance is the
        3-sigma half-width) and re-solves the same matrix. Components named in
        a ``* CDA_FIXED ref ...`` comment are left alone (on-chip resistors).

        ``yield_percent`` is the fraction of runs whose metric lies inside
        ``[spec_min, spec_max]``. When the spec is omitted the window is the
        nominal value ± the root-sum-square of the resistor and capacitor
        tolerances (a frequency window) or ±1 dB (a gain window). A run that
        fails to solve counts as a miss, not as a silent pass.
        """
        if num_runs < 1:
            return {"status": "ERROR", "notes": ["num_runs must be >= 1"]}
        for label, tol in (
            ("resistor_tolerance", resistor_tolerance),
            ("capacitor_tolerance", capacitor_tolerance),
            ("inductor_tolerance", inductor_tolerance),
        ):
            if tol < 0:
                return {"status": "ERROR", "notes": [f"{label} must be >= 0"]}

        nominal = cls.simulate_netlist(
            netlist,
            f_start=f_start,
            f_stop=f_stop,
            points=points,
            probe_hz=probe_hz,
            backend="mna",
        )
        if nominal.status != "SUCCESS":
            return {
                "status": "ERROR",
                "notes": ["Nominal solve failed; Monte Carlo was not run.", *nominal.notes],
                "nominal_status": nominal.status,
            }

        if metric == "auto":
            if nominal.response_type == "notch":
                metric = "notch_freq_hz"
            elif nominal.response_type == "flat":
                metric = "gain_linear"
            elif nominal.cutoff_freq_hz is not None:
                metric = "cutoff_freq_hz"
            else:
                metric = "passband_gain_db"

        nominal_value = getattr(nominal, metric, None)
        if nominal_value is None:
            return {
                "status": "ERROR",
                "notes": [f"Nominal result has no metric {metric!r} to score yield against."],
                "response_type": nominal.response_type,
            }

        if spec_min is None or spec_max is None:
            if metric in {"cutoff_freq_hz", "notch_freq_hz", "center_freq_hz", "gain_linear"}:
                window = math.sqrt(resistor_tolerance**2 + capacitor_tolerance**2)
                window = max(window, 0.01)
                spec_min = float(nominal_value) * (1.0 - window)
                spec_max = float(nominal_value) * (1.0 + window)
            else:
                spec_min = float(nominal_value) - 1.0
                spec_max = float(nominal_value) + 1.0
        if spec_min > spec_max:
            return {"status": "ERROR", "notes": ["spec_min is greater than spec_max"]}

        try:
            parsed = parse_netlist(netlist)
        except (NetlistError, ValueError) as exc:
            return {"status": "ERROR", "notes": [str(exc)]}

        rng = np.random.default_rng(seed)
        fixed_lower = {name.lower() for name in parsed.fixed}
        samples: List[float] = []
        failed = 0
        mag_rows: List[List[float]] = []
        frequencies = nominal.frequencies

        for _ in range(num_runs):
            perturbed: List[Element] = []
            for element in parsed.elements:
                if element.name.lower() in fixed_lower:
                    perturbed.append(element)
                    continue
                if isinstance(element, Resistor):
                    scale = _positive_scale(rng, resistor_tolerance)
                    perturbed.append(replace(element, value=element.value * scale))
                elif isinstance(element, Capacitor):
                    scale = _positive_scale(rng, capacitor_tolerance)
                    perturbed.append(replace(element, value=element.value * scale))
                elif isinstance(element, Inductor):
                    scale = _positive_scale(rng, inductor_tolerance)
                    perturbed.append(replace(element, value=element.value * scale))
                else:
                    perturbed.append(element)
            trial = replace_elements(parsed, perturbed)
            try:
                href = _reference_current(trial)
                h = np.array(
                    [
                        _transfer_at(
                            trial,
                            freq,
                            nominal.input_node or "out",
                            nominal.output_node or "out",
                            href,
                        )
                        for freq in frequencies
                    ],
                    dtype=np.complex128,
                )
                metrics = analyze_response(np.array(frequencies, dtype=float), h)
                mag_rows.append(_db(h).tolist())
                value = getattr(metrics, metric, None)
                if metric == "gain_linear" and value is None:
                    value = metrics.gain_linear
                if value is None or not math.isfinite(float(value)):
                    failed += 1
                    continue
                samples.append(float(value))
            except (NetlistError, ValueError, np.linalg.LinAlgError):
                failed += 1

        passes = sum(1 for sample in samples if spec_min <= sample <= spec_max)
        yield_percent = 100.0 * passes / float(num_runs)
        arr = np.array(samples) if samples else np.array([float(nominal_value)])
        mag_arr = np.array(mag_rows) if mag_rows else np.array([nominal.magnitude_db])
        return {
            "status": "SUCCESS",
            "solver": "mna",
            "num_runs": num_runs,
            "failed_runs": failed,
            "metric": metric,
            "nominal_value": float(nominal_value),
            "nominal_cutoff_hz": nominal.cutoff_freq_hz,
            "nominal_notch_hz": nominal.notch_freq_hz,
            "nominal_gain_linear": nominal.gain_linear,
            "mean_value": float(np.mean(arr)),
            "std_value": float(np.std(arr)),
            "mean_cutoff_hz": float(np.mean(arr)) if metric == "cutoff_freq_hz" else nominal.cutoff_freq_hz,
            "std_cutoff_hz": float(np.std(arr)) if metric == "cutoff_freq_hz" else 0.0,
            "ci_95_percent": [float(np.percentile(arr, 2.5)), float(np.percentile(arr, 97.5))]
            if len(samples)
            else [float(nominal_value), float(nominal_value)],
            "spec_min": float(spec_min),
            "spec_max": float(spec_max),
            "passes": passes,
            "yield_percent": float(yield_percent),
            "cutoff_samples": samples[:20],
            "samples": samples[:50],
            "frequencies": frequencies,
            "mag_nominal_db": nominal.magnitude_db,
            "mag_median_db": np.median(mag_arr, axis=0).tolist() if mag_arr.size else [],
            "mag_p10_db": np.percentile(mag_arr, 10, axis=0).tolist() if mag_arr.size else [],
            "mag_p90_db": np.percentile(mag_arr, 90, axis=0).tolist() if mag_arr.size else [],
            "resistor_tolerance_pct": resistor_tolerance * 100.0,
            "capacitor_tolerance_pct": capacitor_tolerance * 100.0,
            "response_type": nominal.response_type,
            "notes": [
                f"Yield is {yield_percent:.1f}% of {num_runs} MNA runs with "
                f"{metric} inside [{spec_min:.6g}, {spec_max:.6g}]. "
                f"{failed} runs failed to solve and count as misses."
            ],
        }


def replace_elements(parsed: ParsedNetlist, elements: List[Element]) -> ParsedNetlist:
    return ParsedNetlist(elements, parsed.ac, parsed.fixed, parsed.raw)


def _positive_scale(rng: np.random.Generator, tolerance: float) -> float:
    if tolerance == 0:
        return 1.0
    for _ in range(16):
        draw = float(1.0 + rng.normal(0.0, tolerance / 3.0))
        if draw > 0.05:
            return draw
    return 1.0


def element_nodes(element: Element) -> Iterable[str]:
    if isinstance(element, (Resistor, Capacitor, Inductor)):
        return (element.n1, element.n2)
    if isinstance(element, (VoltageSource, CurrentSource)):
        return (element.np, element.nm)
    if isinstance(element, VCVS):
        return (element.np, element.nm, element.ncp, element.ncm)
    return (element.out, element.vp, element.vm, element.out_ref)
