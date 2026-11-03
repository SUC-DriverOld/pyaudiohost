"""Demo-only audio file I/O. This module is not included in pyaudiohost wheels."""

from pathlib import Path

import numpy as np
import soundfile as sf


def read_audio(path):
    path = Path(path).expanduser().resolve()
    data, rate = sf.read(path, dtype="float32", always_2d=True)
    if data.shape[1] not in (1, 2) or len(data) == 0:
        raise ValueError("Choose a nonempty mono or stereo audio file")
    audio = np.ascontiguousarray(data.T)
    if len(audio) == 1:
        audio = np.repeat(audio, 2, axis=0)
    return audio, rate, path
