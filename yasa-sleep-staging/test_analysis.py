"""Checks what the conformance check cannot: how the script reads a channel's unit.

    make test        # builds the image and runs this file in it

YASA stages on amplitudes, so a night must get the same stages however its file
spells the unit, and a night whose amplitudes are not known must be refused.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from yousleep_common.utils.event_blocks import blocks_to_events, load_events_output

import analysis

NAMES = ["EEG Fpz-Cz", "EOG horizontal"]
RATE, RECORDS, SECONDS = 100, 20, 30  # ten minutes
RANGE_UV, DIGITAL = 500, 32767

# How a file writes a microvolt: its header's unit, and the value of 1 uV in it.
MICRO, MILLI, VOLT = (b"uV", 1), (b"mV", 1e-3), (b"V", 1e-6)


def night() -> np.ndarray:
    """An EEG and an EOG channel of noise, with slow waves in the second half."""
    random = np.random.default_rng(1)
    time = np.arange(RATE * RECORDS * SECONDS) / RATE
    slow = 60 * np.sin(2 * np.pi * time) * (time > 300)
    signals = random.normal(0, 12, (2, time.size)) + [slow, slow / 4]
    return np.round(signals / RANGE_UV * DIGITAL).astype("<i2")


def write_edf(path: Path, written: list[tuple[bytes, float]]) -> None:
    """Write the night as EDF, each channel in the unit ``written`` gives it."""
    limits = [f"{RANGE_UV * value:g}".encode() for _, value in written]
    fixed = [(8, b"0"), (80, b""), (80, b""), (8, b"01.01.26"), (8, b"22.00.00"), (8, b"768"),
             (44, b""), (8, b"%d" % RECORDS), (8, b"%d" % SECONDS), (4, b"2")]
    signals = [(16, [name.encode() for name in NAMES]), (80, [b""] * 2),
               (8, [unit for unit, _ in written]),
               (8, [b"-" + limit for limit in limits]), (8, limits),
               (8, [b"%d" % -DIGITAL] * 2), (8, [b"%d" % DIGITAL] * 2),
               (80, [b""] * 2), (8, [b"%d" % (RATE * SECONDS)] * 2), (32, [b""] * 2)]
    header = b"".join(value.ljust(width) for width, value in fixed)
    header += b"".join(value.ljust(width) for width, values in signals for value in values)
    records = night().reshape(2, RECORDS, RATE * SECONDS).transpose(1, 0, 2)
    path.write_bytes(header + records.tobytes())


def run(written, units, order=(0, 1)):
    """Run the script on the night and return its exit code, stages and probabilities.

    ``units`` are the manifest's, and ``order`` that of its channels.
    """
    with tempfile.TemporaryDirectory() as directory:
        recording, output = Path(directory, "night.edf"), Path(directory, "events.json.gz")
        write_edf(recording, written)
        channels = [{"index": i, "source_name": NAMES[i], "name": NAMES[i], "type": NAMES[i][:3],
                     "unit": units[i], "sample_rate": RATE} for i in order]
        manifest = Path(directory, "manifest.json")
        manifest.write_text(json.dumps({
            "manifest_version": 1,
            "analysis": {"id": "test", "config_id": "yasa-sleep-staging"},
            "inputs": {"recording": {"path": str(recording), "channels": channels}},
            "parameters": {"store-all-probabilities": True},
            "resources": {"cpus": 1, "memory_mib": 600},
            "outputs": {"events": {"path": str(output)}},
        }))
        with mock.patch.object(sys, "argv", ["analysis.py", "--manifest-file", str(manifest)]):
            try:
                analysis.main()
            except SystemExit as stop:
                return stop.code, output.exists()
        events = blocks_to_events(load_events_output(output).blocks)
        return [event.label for event in events], [event.probability for event in events]


class Units(unittest.TestCase):
    def test_a_night_gets_the_same_stages_in_any_unit(self):
        labels, probabilities = run([MICRO, MICRO], ["uV", "uV"])
        for written, units, order in [
            ([(b"UV", 1)] * 2, ["uV"] * 2, (0, 1)),
            ([(b"microV", 1)] * 2, ["uV"] * 2, (0, 1)),
            ([(b"\xb5V", 1)] * 2, ["uV"] * 2, (0, 1)),
            ([MILLI] * 2, ["mV"] * 2, (0, 1)),
            ([(b"MV", 1e-3)] * 2, ["mV"] * 2, (0, 1)),
            ([VOLT] * 2, ["V"] * 2, (0, 1)),
            # Blank or wrong in the file, and corrected by a person.
            ([(b"", 1)] * 2, ["uV"] * 2, (0, 1)),
            ([(b"mV", 1)] * 2, ["uV"] * 2, (0, 1)),
            # Each channel by its own unit, whatever the manifest's order.
            ([(b"UV", 1), MILLI], ["uV", "mV"], (0, 1)),
            ([(b"UV", 1), MILLI], ["uV", "mV"], (1, 0)),
        ]:
            with self.subTest(written=written, units=units, order=order):
                got_labels, got_probabilities = run(written, units, order)
                self.assertEqual(got_labels, labels)
                np.testing.assert_allclose(got_probabilities, probabilities, atol=1e-3)

    def test_a_channel_that_is_not_a_voltage_is_refused(self):
        for written, unit in [((b"", 1), "NONE"), ((b"xyz", 1), "UNKNOWN"), ((b"%", 1), "%"),
                              (MICRO, None)]:
            with self.subTest(unit=unit):
                self.assertEqual(run([MICRO, written], ["uV", unit]), (16, False))


if __name__ == "__main__":
    unittest.main()
