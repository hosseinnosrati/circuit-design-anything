"""Parameterized Golden Circuit Synthesis Library."""

from cda.templates.library import (
    synthesize_instrumentation_amp,
    synthesize_rc_highpass,
    synthesize_rc_lowpass,
    synthesize_rlc_bandpass,
    synthesize_sallen_key_lowpass,
    synthesize_twin_t_notch,
)

__all__ = [
    "synthesize_sallen_key_lowpass",
    "synthesize_twin_t_notch",
    "synthesize_rc_lowpass",
    "synthesize_rc_highpass",
    "synthesize_rlc_bandpass",
    "synthesize_instrumentation_amp",
]

