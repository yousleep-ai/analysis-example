"""Checks what the conformance check cannot: how the script reads a recording.

    make test        # builds the image and runs this file in it

YASA stages on amplitudes, so a night must get the same stages however its file
spells the unit, and a night whose amplitudes are not known, or that cannot be
read whole, must be refused.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import mne
import numpy as np
import yasa
from yousleep_common.utils.event_blocks import blocks_to_events, load_events_output

import analysis

NAMES = ["EEG Fpz-Cz", "EOG horizontal"]
RATE, RECORDS, SECONDS = 100, 20, 30  # ten minutes
RANGE_UV, DIGITAL = 500, 32767

# How a file writes a microvolt: its header's unit, and the value of 1 uV in it.
MICRO, MILLI, VOLT = (b"uV", 1), (b"mV", 1e-3), (b"V", 1e-6)


def night(eog_rate: int) -> list[np.ndarray]:
    """An EEG and an EOG channel of noise, with slow waves in the second half."""
    signals = []
    for seed, rate, share in [(1, RATE, 1), (2, eog_rate, 0.25)]:
        time = np.arange(rate * RECORDS * SECONDS) / rate
        slow = 60 * np.sin(2 * np.pi * time) * (time > 300)
        noise = np.random.default_rng(seed).normal(0, 12, time.size)
        signals.append(np.round((noise + share * slow) / RANGE_UV * DIGITAL).astype("<i2"))
    return signals


def write_edf(path: Path, written: list[tuple[bytes, float]], eog_rate: int = RATE) -> None:
    """Write the night as EDF, each channel in the unit ``written`` gives it."""
    limits = [f"{RANGE_UV * value:g}".encode() for _, value in written]
    fixed = [(8, b"0"), (80, b""), (80, b""), (8, b"01.01.26"), (8, b"22.00.00"), (8, b"768"),
             (44, b""), (8, b"%d" % RECORDS), (8, b"%d" % SECONDS), (4, b"2")]
    signals = [(16, [name.encode() for name in NAMES]), (80, [b""] * 2),
               (8, [unit for unit, _ in written]),
               (8, [b"-" + limit for limit in limits]), (8, limits),
               (8, [b"%d" % -DIGITAL] * 2), (8, [b"%d" % DIGITAL] * 2),
               (80, [b""] * 2), (8, [b"%d" % (rate * SECONDS) for rate in (RATE, eog_rate)]),
               (32, [b""] * 2)]
    header = b"".join(value.ljust(width) for width, value in fixed)
    header += b"".join(value.ljust(width) for width, values in signals for value in values)
    records = np.hstack([signal.reshape(RECORDS, -1) for signal in night(eog_rate)])
    path.write_bytes(header + records.tobytes())


def run(written, units, order=(0, 1), eog_rate=RATE, damage=lambda content: content):
    """Run the script on the night and return its stages and their probabilities.

    When it ends with an exit code, return that and whether it wrote any output.

    ``units`` are the manifest's, and ``order`` that of its channels.
    """
    with tempfile.TemporaryDirectory() as directory:
        recording, output = Path(directory, "night.edf"), Path(directory, "events.json.gz")
        write_edf(recording, written, eog_rate)
        recording.write_bytes(damage(recording.read_bytes()))
        channels = [{"index": i, "source_name": NAMES[i], "name": NAMES[i], "type": NAMES[i][:3],
                     "unit": units[i], "sample_rate": (RATE, eog_rate)[i]} for i in order]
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


class Recordings(unittest.TestCase):
    def test_a_night_gets_the_same_stages_in_any_unit(self):
        labels, probabilities = run([MICRO, MICRO], ["uV", "uV"])
        for written, units, order in [
            ([(b"\xb5V", 1)] * 2, ["uV"] * 2, (0, 1)),
            ([MILLI] * 2, ["mV"] * 2, (0, 1)),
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

    def test_a_channel_that_is_not_a_voltage_is_never_staged(self):
        # The configuration asks for a voltage, so the platform passes no such channel.
        for written, unit in [((b"", 1), "NONE"), ((b"xyz", 1), "UNKNOWN"), ((b"%", 1), "%"),
                              (MICRO, None)]:
            with self.subTest(unit=unit):
                with self.assertRaisesRegex(ValueError, "needs a unit of voltage"):
                    run([MICRO, written], ["uV", unit])

    def test_a_channel_is_resampled_as_yasa_does_it(self):
        for rate in (81, 128, 199.8, 250, 256, 500, 512, 1000):
            volts = np.random.default_rng(1).normal(0, 30e-6, (2, round(rate * 600)))
            channels = [SimpleNamespace(type=kind, sample_rate=rate, values=lambda _, v=v: v)
                        for kind, v in zip(("EEG", "EOG"), volts)]
            info = mne.create_info(["EEG", "EOG"], rate, "eeg")
            native = mne.io.RawArray(volts, info, verbose="ERROR")
            with self.subTest(rate=rate):
                ours, yasas = (yasa.SleepStaging(raw, eeg_name="EEG", eog_name="EOG").data
                               for raw in (analysis.as_raw(channels), native))
                np.testing.assert_array_equal(ours, yasas)

    def test_channels_may_differ_in_sampling_rate(self):
        for rate in (128, 256, 512):
            with self.subTest(rate=rate):
                labels, _ = run([MICRO, MICRO], ["uV", "uV"], eog_rate=rate)
                self.assertEqual(len(labels), 5 * RECORDS)  # five stages for each epoch

    def test_a_recording_that_cannot_be_read_is_refused(self):
        for what, damage in {
            "cut short": lambda content: content[:-2],
            "not a recording": lambda content: b"PK\x03\x04" + content[4:],
        }.items():
            with self.subTest(what):
                self.assertEqual(run([MICRO] * 2, ["uV"] * 2, damage=damage), (18, False))


if __name__ == "__main__":
    unittest.main()
