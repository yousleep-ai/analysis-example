"""YASA sleep staging on the youSleep platform.

Reads the manifest the platform writes, loads only the channels it selected,
runs YASA's pre-trained LightGBM staging classifier and writes one event per
30-second epoch: the predicted stage with its probability, or every stage's
probability when the store-all-probabilities parameter is set.

YASA: Vallat R. and Walker M.P. (2021), eLife 10:e70092,
https://github.com/raphaelvallat/yasa (BSD-3-Clause).
"""

import sys
from argparse import ArgumentParser
from pathlib import Path
from typing import NoReturn

import mne
import numpy as np
import yasa
from yousleep_common.edf.signals import EdfSignals
from yousleep_common.models.events import Event
from yousleep_common.utils.analysis import select_channels
from yousleep_common.utils.event_blocks import save_event_blocks
from yousleep_common.utils.manifest import load_manifest

# YASA's stage names -> the platform's label vocabulary.
STAGES = {
    "WAKE": "Sleep stage W",
    "N1": "Sleep stage N1",
    "N2": "Sleep stage N2",
    "N3": "Sleep stage N3",
    "REM": "Sleep stage R",
}

# The units YASA can stage on, as the manifest names them -> volts, MNE's unit.
VOLTS = {"V": 1.0, "mV": 1e-3, "uV": 1e-6}

# The sampling rate YASA stages at.
RATE = 100

# The exit codes for a channel in any other unit, and for a recording that cannot
# be read. docker.exit_codes in the configuration says what each means, and the
# platform shows its message.
NOT_A_VOLTAGE = 16
NOT_READABLE = 18


def refuse(code: int, reason: object) -> NoReturn:
    print(reason, file=sys.stderr)
    sys.exit(code)


def read_raw(recording: EdfSignals, channels: list) -> mne.io.RawArray:
    """The channels as YASA takes them: in volts, named by type, at most one of each.

    Each is brought from its own sampling rate to YASA's 100 Hz, the way YASA does it.
    """
    signals = recording.read([channel.index for channel in channels])
    data = []
    for channel in channels:
        volts = signals.pop(0) * VOLTS[channel.unit]
        rate = recording.signals[channel.index].sample_rate
        data.append(volts if rate == RATE else mne.filter.resample(volts, RATE, rate, npad="auto"))
    info = mne.create_info([channel.type for channel in channels], RATE, "eeg")
    return mne.io.RawArray(data, info, verbose="ERROR")


def main() -> None:
    parser = ArgumentParser()
    parser.add_argument("--manifest-file", required=True)
    manifest = load_manifest(parser.parse_args().manifest_file)

    with open(manifest.inputs.recording.path, "rb") as file:
        try:
            recording = EdfSignals(file)
        except ValueError as error:
            refuse(NOT_READABLE, error)
        labels = [signal.label for signal in recording.signals]
        selected = select_channels(manifest, header_labels=labels)  # refuses the wrong file
        # YASA stages on amplitudes, so a channel whose unit is unknown is refused. The
        # manifest's unit decides: the platform read it, or a person corrected it.
        for channel in selected:
            if channel.unit not in VOLTS:
                refuse(NOT_A_VOLTAGE, f"The unit of the {channel.type} channel at index "
                       f"{channel.index} is {channel.unit}, not a voltage ({', '.join(VOLTS)}).")
        try:
            raw = read_raw(recording, selected)
        except ValueError as error:
            refuse(NOT_READABLE, error)

    # YASA's classifiers with demographics need an age and a binary sex; any
    # other case (a value missing, "other", "unknown", an age YASA refuses)
    # runs the classifier without demographics.
    subject = manifest.inputs.metadata.subject if manifest.inputs.metadata else None
    metadata = None
    if subject and subject.age and 0 < subject.age < 120 and subject.sex in ("male", "female"):
        metadata = {"age": subject.age, "male": subject.sex == "male"}

    staging = yasa.SleepStaging(raw, eeg_name="EEG", metadata=metadata,
                                eog_name="EOG" if "EOG" in raw.ch_names else None,
                                emg_name="EMG" if "EMG" in raw.ch_names else None)
    # YASA chooses the classifier that matches the channels and demographics it
    # was given; the version pinned in requirements.txt fixes which ones it ships.
    hypnogram = staging.predict()  # stages per epoch, with .proba

    # One event per epoch for the predicted stage, or one per stage when the
    # user asks for every stage's probability.
    store_all = bool(manifest.parameters.get("store-all-probabilities", False))
    channels = [channel.name for channel in selected]
    events = []
    for i, stage in enumerate(hypnogram.hypno):
        probabilities = hypnogram.proba.iloc[i]
        for label in probabilities.index if store_all else [stage]:
            events.append(
                Event(start_time_ms=i * 30_000, end_time_ms=(i + 1) * 30_000,
                      label=STAGES[label], probability=float(probabilities[label]),
                      channels=channels)
            )

    output = Path(manifest.outputs.events.path)
    output.parent.mkdir(parents=True, exist_ok=True)
    save_event_blocks(output, events, device={"software": "yasa", "version": yasa.__version__})


if __name__ == "__main__":
    main()
