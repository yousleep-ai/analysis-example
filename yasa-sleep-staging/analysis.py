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

import mne
import yasa
from yousleep_common.cli.manifest import read_edf_header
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

# The exit code for a channel in any other unit. docker.exit_codes in the
# configuration says what it means, and the platform shows its message.
NOT_A_VOLTAGE = 16


def main() -> None:
    parser = ArgumentParser()
    parser.add_argument("--manifest-file", required=True)
    manifest = load_manifest(parser.parse_args().manifest_file)

    path = manifest.inputs.recording.path
    labels = [signal.label for signal in read_edf_header(path).signals]
    selected = select_channels(manifest, header_labels=labels)  # refuses the wrong file
    # YASA stages on amplitudes, so a channel whose unit is unknown is refused.
    for channel in selected:
        if channel.unit not in VOLTS:
            print(f"The unit of the {channel.type} channel at index {channel.index} is "
                  f"{channel.unit}, not a voltage ({', '.join(VOLTS)}).", file=sys.stderr)
            sys.exit(NOT_A_VOLTAGE)
    # Open the selected channels alone: MNE gives every channel it opens the
    # highest sample rate among them, a channel dropped later included.
    wanted = {channel.source_name for channel in selected}
    raw = mne.io.read_raw_edf(path, include=sorted(wanted), preload=False, verbose="ERROR")
    opened = [index for index, label in enumerate(labels) if label in wanted]
    # What MNE, pinned in requirements.txt, takes one unit of each channel to be, in volts.
    read_as = raw._raw_extras[0]["units"]
    corrections = [VOLTS[channel.unit] / read_as[opened.index(channel.index)]
                   for channel in selected]
    raw.pick([opened.index(channel.index) for channel in selected])
    header = {}
    for channel, name in zip(selected, raw.ch_names):  # at most one EEG, one EOG and one EMG
        header.setdefault(channel.type, name)
    raw.load_data()
    # MNE knows a voltage by three spellings, uV, µV and mV, and reads any other
    # as volts, a million times too large for UV or a blank. The manifest's unit
    # is the one the platform read, or a person corrected, so it decides.
    for position, correction in enumerate(corrections):
        if correction != 1:
            raw.apply_function(lambda signal: signal * correction, picks=[position])

    # YASA's classifiers with demographics need an age and a binary sex; any
    # other case (a value missing, "other", "unknown", an age YASA refuses)
    # runs the classifier without demographics.
    subject = manifest.inputs.metadata.subject if manifest.inputs.metadata else None
    metadata = None
    if subject and subject.age and 0 < subject.age < 120 and subject.sex in ("male", "female"):
        metadata = {"age": subject.age, "male": subject.sex == "male"}

    staging = yasa.SleepStaging(raw, eeg_name=header["EEG"], eog_name=header.get("EOG"),
                                emg_name=header.get("EMG"), metadata=metadata)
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
