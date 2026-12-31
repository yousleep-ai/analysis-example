"""YASA sleep staging on the youSleep platform.

Reads the manifest the platform writes, takes the channels it chose, runs YASA's
pre-trained LightGBM staging classifier and writes one event per 30-second
epoch: the predicted stage with its probability, or every stage's probability
when the store-all-probabilities parameter is set.

YASA: Vallat R. and Walker M.P. (2021), eLife 10:e70092,
https://github.com/raphaelvallat/yasa (BSD-3-Clause).
"""

import sys
from argparse import ArgumentParser
from pathlib import Path

import mne
import yasa
from yousleep_common.models.events import Event
from yousleep_common.utils.analysis import (
    RecordingChannel,
    UnreadableRecordingError,
    read_channels,
)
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

# The sampling rate YASA stages at.
RATE = 100

# The exit code for a recording that cannot be read. docker.exit_codes in the
# configuration says what it means, and the platform tells the user.
UNREADABLE = 18


def as_raw(channels: list[RecordingChannel]) -> mne.io.RawArray:
    """The channels as YASA takes them: an MNE object in volts, each named by its type.

    YASA brings a recording to 100 Hz itself, but an MNE object has one sampling rate,
    and the channels of a recording may have several. So each is resampled here, the way
    YASA does it.
    """
    data = []
    for channel in channels:
        volts = channel.values("V")
        if channel.sample_rate != RATE:
            volts = mne.filter.resample(volts, RATE, channel.sample_rate, npad="auto")
        data.append(volts)
    info = mne.create_info([channel.type for channel in channels], RATE, "eeg")
    return mne.io.RawArray(data, info, verbose="ERROR")


def main() -> None:
    parser = ArgumentParser()
    parser.add_argument("--manifest-file", required=True)
    manifest = load_manifest(parser.parse_args().manifest_file)

    try:
        channels = read_channels(manifest)  # the ones the platform chose for this run
    except UnreadableRecordingError as error:
        print(error, file=sys.stderr)
        sys.exit(UNREADABLE)

    # As the configuration asks for them: one EEG, and an EOG and an EMG if the
    # recording has them. YASA computes other features from each, and picks the
    # classifier that was trained on the types it is given.
    eeg = channels.one("EEG")
    eog = channels.one_or_none("EOG")
    emg = channels.one_or_none("EMG")
    raw = as_raw([channel for channel in (eeg, eog, emg) if channel])

    # YASA's classifiers with demographics need an age and a binary sex; any
    # other case (a value missing, "other", "unknown", an age YASA refuses)
    # runs the classifier without demographics.
    subject = manifest.inputs.metadata.subject if manifest.inputs.metadata else None
    metadata = None
    if subject and subject.age and 0 < subject.age < 120 and subject.sex in ("male", "female"):
        metadata = {"age": subject.age, "male": subject.sex == "male"}

    # Each channel goes in under the name as_raw gave it, its type.
    staging = yasa.SleepStaging(raw, eeg_name="EEG",
                                eog_name="EOG" if eog else None,
                                emg_name="EMG" if emg else None, metadata=metadata)
    hypnogram = staging.predict()  # stages per epoch, with .proba

    # One event per epoch for the predicted stage, or one per stage when the
    # user asks for every stage's probability.
    store_all = bool(manifest.parameters.get("store-all-probabilities", False))
    names = [channel.name for channel in channels]  # what the user calls them
    events = []
    for i, stage in enumerate(hypnogram.hypno):
        probabilities = hypnogram.proba.iloc[i]
        for label in probabilities.index if store_all else [stage]:
            events.append(
                Event(start_time_ms=i * 30_000, end_time_ms=(i + 1) * 30_000,
                      label=STAGES[label], probability=float(probabilities[label]),
                      channels=names)
            )

    output = Path(manifest.outputs.events.path)
    output.parent.mkdir(parents=True, exist_ok=True)
    save_event_blocks(output, events, device={"software": "yasa", "version": yasa.__version__})


if __name__ == "__main__":
    main()
