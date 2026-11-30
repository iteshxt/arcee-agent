"""The trained wake word (decision 0021): "hey Arcee" and "Arcee stop", heard by a small
model trained for them, in numpy alone.

Every 80 ms of audio becomes a spectrogram of 8 frames (`Melspec`) and one 96-number
embedding of the last 0.76 s (`Embedding`, Google's speech_embedding network, as
openWakeWord uses it). A head per phrase (`Head`, ~100k numbers) scores the last 16
embeddings (1.28 s): the chance the phrase has just been said. The embedding network
is streamed: each layer keeps the few rows of time it needs and computes only new
ones, so a step costs about 2 ms on a laptop core, and nothing at all while the room is
quiet (the listener only feeds it while someone speaks).

`Detector` turns scores into decisions: the score must stay above the threshold for
`patience` steps; a near miss lowers the threshold for a few seconds (a "second
chance": say it again and it is heard, while the threshold stays strict); and after a
wake nothing fires for a moment (a cooldown).
"""

import json
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import numpy as np
from numpy.typing import NDArray

Array = NDArray[np.float32]

DATA: Final = Path(__file__).parent / "data" / "wake"
STEP: Final = 1280  # 80 ms at 16 kHz: one embedding
CONTEXT: Final = 480  # earlier samples the spectrogram of a step also reads
WINDOW: Final = 76  # spectrogram frames per embedding
FEATURES: Final = 16  # embeddings a head reads (1.28 s)
EMBEDDING: Final = 96
# Steps of audio to start from (2 s): enough for one window and 16 embeddings.
PRIME_STEPS: Final = 25
PHRASES: Final = ("hey_arcee", "arcee_stop")


def _load(path: Path) -> dict[str, Any]:
    with np.load(path) as data:
        return {k: data[k] for k in data.files}


class Melspec:
    """|STFT|^2 -> 32 mel bands -> dB, the loudest 80 dB of each call kept, scaled as
    openWakeWord does (x / 10 + 2)."""

    def __init__(self, weights: dict[str, Any]) -> None:
        self.real: Array = weights["stft_real"]
        self.imag: Array = weights["stft_imag"]
        self.mel: Array = weights["mel"]
        self.floor = float(weights["power_floor"])

    def __call__(self, audio: Array) -> Array:
        """`audio`: samples at 16-bit scale (a step and its context); its frames."""
        n = (len(audio) - 512) // 160 + 1
        if n <= 0:
            return np.zeros((0, 32), np.float32)
        frames = np.lib.stride_tricks.sliding_window_view(audio, 512)[::160][:n]
        power = (frames @ self.real) ** 2 + (frames @ self.imag) ** 2
        db = 10 * np.log10(np.maximum(power @ self.mel, self.floor))
        db = np.maximum(db, db.max() - 80)
        return (db / 10 + 2).astype(np.float32)


@dataclass(slots=True)
class _Stage:
    kind: str
    w: Array | None = None  # conv: (M, offsets * C), the kernel's offsets side by side
    b: Array | None = None
    offsets: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])
    kt: int = 1
    kf: int = 1
    pf: int = 0
    k: Array | None = None  # affine
    s: Array | None = None
    value: float = 0.0  # leaky: alpha; max: the floor
    st: int = 1  # pool strides (time, frequency)
    sf: int = 1


class Embedding:
    """The embedding network, streamed: `start` with one 76-frame window, then `push`
    8 frames for each new embedding."""

    def __init__(self, weights: dict[str, Any]) -> None:
        self.stages: list[_Stage] = []
        for spec in json.loads(str(weights["stages"])):
            kind = spec["kind"]
            if kind == "conv":
                w: Array = weights[spec["w"]]
                kt, kf = int(w.shape[2]), int(w.shape[3])
                offsets = [(i, j) for i in range(kt) for j in range(kf)]
                wide = np.concatenate([w[:, :, i, j] for i, j in offsets], axis=1)
                bias: Array | None = weights[spec["b"]] if spec["b"] else None
                self.stages.append(
                    _Stage(
                        kind,
                        np.ascontiguousarray(wide),
                        None if bias is None else bias[:, None, None],
                        offsets,
                        kt,
                        kf,
                        int(spec["pf"]),
                    )
                )
            elif kind == "affine":
                self.stages.append(
                    _Stage(
                        kind,
                        k=weights[spec["k"]][:, None, None],
                        s=weights[spec["s"]][:, None, None],
                    )
                )
            elif kind in ("leaky", "max"):
                self.stages.append(
                    _Stage(kind, value=float(spec["alpha" if kind == "leaky" else "c"]))
                )
            elif kind == "pool":
                self.stages.append(_Stage(kind, st=int(spec["st"]), sf=int(spec["sf"])))
            else:
                self.stages.append(_Stage(kind))
        self._cache: dict[int, Array] = {}

    def start(self, window: Array) -> Array:
        self._cache = {}
        return self.push(window)

    def push(self, rows: Array) -> Array:
        """`rows`: (T, 32) new frames; the new embeddings, (n, 96)."""
        x: Array = rows.astype(np.float32)[None]  # channels, time, frequency
        empty = np.zeros((0, EMBEDDING), np.float32)
        for n, stage in enumerate(self.stages):
            kind = stage.kind
            if kind == "conv":
                if stage.kt > 1:  # valid in time: the last kt - 1 rows carry over
                    if (prev := self._cache.get(n)) is not None:
                        x = np.concatenate([prev, x], axis=1)
                    self._cache[n] = x[:, -(stage.kt - 1) :]
                    if x.shape[1] < stage.kt:
                        return empty
                if stage.pf:
                    x = np.pad(x, ((0, 0), (0, 0), (stage.pf, stage.pf)))
                c, t, f = x.shape
                ot, of = t - stage.kt + 1, f - stage.kf + 1
                cols = np.concatenate([x[:, i : i + ot, j : j + of] for i, j in stage.offsets])
                assert stage.w is not None
                x = (stage.w @ cols.reshape(len(stage.offsets) * c, ot * of)).reshape(-1, ot, of)
                if stage.b is not None:
                    x += stage.b
            elif kind == "relu":
                np.maximum(x, 0, out=x)
            elif kind == "affine":
                assert stage.k is not None
                assert stage.s is not None
                x = x * stage.k + stage.s
            elif kind == "leaky":
                np.maximum(x, x * np.float32(stage.value), out=x)
            elif kind == "max":
                np.maximum(x, np.float32(stage.value), out=x)
            else:  # pool
                if stage.st > 1:  # an odd row waits for its pair
                    if (prev := self._cache.get(n)) is not None:
                        x = np.concatenate([prev, x], axis=1)
                    even = x.shape[1] // stage.st * stage.st
                    self._cache[n] = x[:, even:]
                    if even == 0:
                        return empty
                    x = x[:, :even]
                c, t, f = x.shape
                x = x.reshape(c, t // stage.st, stage.st, f // stage.sf, stage.sf).max(axis=(2, 4))
        return x[:, :, 0].T


class Head:
    """One phrase's scorer: 16 embeddings in, the chance the phrase was just said."""

    def __init__(self, path: Path) -> None:
        weights = _load(path)
        meta = json.loads(str(weights["meta"]))
        self.name: str = meta["name"]
        self.threshold: float = float(meta["threshold"])
        self.patience: int = int(meta.get("patience", 1))
        self.layers: list[tuple[Array, Array, Array | None, Array | None]] = []
        n = 0
        while f"w{n}" in weights:
            gamma = weights.get(f"g{n}")
            beta = weights.get(f"beta{n}")
            self.layers.append((weights[f"w{n}"], weights[f"b{n}"], gamma, beta))
            n += 1

    def __call__(self, features: Array) -> float:
        x = features.reshape(1, -1).astype(np.float32)
        last = len(self.layers) - 1
        for n, (w, b, gamma, beta) in enumerate(self.layers):
            x = x @ w + b
            if n < last:
                if gamma is not None and beta is not None:
                    mean = x.mean(axis=-1, keepdims=True)
                    var = ((x - mean) ** 2).mean(axis=-1, keepdims=True)
                    x = (x - mean) / np.sqrt(var + 1e-5) * gamma + beta
                x = np.maximum(x, 0)
        return float(1 / (1 + np.exp(-x[0, 0])))


def installed() -> bool:
    return all((DATA / f"{name}.npz").is_file() for name in ("features", *PHRASES))


class WakeModel:
    """The features and heads, streamed: `start(audio)` from about 2 s of audio, then
    `push(step)` for each 80 ms; each returns {phrase: score} for the newest step."""

    def __init__(self, data: Path = DATA) -> None:
        weights = _load(data / "features.npz")
        self.melspec = Melspec(weights)
        self.embedding = Embedding(weights)
        self.heads = {name: Head(data / f"{name}.npz") for name in PHRASES}
        self._raw: Array = np.zeros(0, np.float32)
        self._embeddings: deque[Array] = deque(maxlen=FEATURES)
        self.started = False

    def start(self, audio: Array) -> dict[str, float]:
        """Begin on `audio` (samples at 16-bit scale, ideally PRIME_STEPS steps long)."""
        self._embeddings.clear()
        steps = len(audio) // STEP
        audio = audio[len(audio) - steps * STEP :]
        frames = [
            self.melspec(audio[max(0, s * STEP - CONTEXT) : (s + 1) * STEP]) for s in range(steps)
        ]
        spec = np.concatenate(frames) if frames else np.zeros((0, 32), np.float32)
        if len(spec) < WINDOW:  # too little: pad as openWakeWord starts, with ones
            spec = np.concatenate([np.ones((WINDOW - len(spec), 32), np.float32), spec])
        first = len(spec) - WINDOW - (len(spec) - WINDOW) // 8 * 8
        out = [self.embedding.start(spec[first : first + WINDOW])]
        rest = spec[first + WINDOW :]
        if len(rest):
            out.append(self.embedding.push(rest))
        for row in np.concatenate(out):
            self._embeddings.append(row)
        self._raw = audio[-(STEP + CONTEXT) :]
        self.started = True
        return self.scores()

    def push(self, step: Array) -> dict[str, float]:
        if not self.started:
            return self.start(step)
        self._raw = np.concatenate([self._raw, step])[-(STEP + CONTEXT) :]
        for row in self.embedding.push(self.melspec(self._raw)):
            self._embeddings.append(row)
        return self.scores()

    def scores(self) -> dict[str, float]:
        if len(self._embeddings) < FEATURES:
            return dict.fromkeys(self.heads, 0.0)
        features = np.stack(list(self._embeddings))
        return {name: head(features) for name, head in self.heads.items()}

    def stop(self) -> None:
        """The room went quiet: the next speech starts afresh."""
        self.started = False


@dataclass(slots=True)
class Detector:
    """Scores to decisions, for one phrase."""

    threshold: float
    patience: int = 1
    # A near miss (score above `near` of the threshold) lowers it to `second` of
    # itself for `second_steps` (Apple's "second chance"): said again, it is heard.
    near: float = 0.6
    second: float = 0.75
    second_steps: int = 38  # 3 s
    cooldown_steps: int = 25  # 2 s after a wake
    _above: int = 0
    _second_left: int = 0
    _cool: int = 0
    _peak: float = 0.0

    def stricter(self, factor: float) -> Detector:
        """This detector with a threshold `factor` closer to 1 (while media plays)."""
        threshold = self.threshold + (1 - self.threshold) * factor
        return Detector(
            threshold, self.patience, self.near, self.second, self.second_steps, self.cooldown_steps
        )

    def step(self, score: float) -> bool:
        """One 80 ms step's score; whether the phrase was heard."""
        self._peak = max(self._peak, score)
        if self._cool:
            self._cool -= 1
            return False
        if self._second_left:
            self._second_left -= 1
        threshold = self.threshold * (self.second if self._second_left else 1.0)
        if score >= threshold:
            self._above += 1
            if self._above >= self.patience:
                self._above, self._second_left, self._cool = 0, 0, self.cooldown_steps
                return True
            return False
        if not self._second_left and score >= self.threshold * self.near:
            self._second_left = self.second_steps  # a near miss: a second chance
        self._above = 0
        return False

    def peak(self) -> float:
        """The highest score since the last call (for the near-miss log)."""
        peak, self._peak = self._peak, 0.0
        return peak

    def reset(self, keep_second_chance: bool = False) -> None:
        """A new stretch of speech. A second chance carries over a short pause: "hey
        Arcee"... "hey Arcee!" are two stretches of speech."""
        self._above = 0
        self._peak = 0.0
        if not keep_second_chance:
            self._second_left = 0


@dataclass(frozen=True, slots=True)
class Heard:
    seconds: float  # when, from the start of the audio
    phrase: str  # "hey_arcee" or "arcee_stop"
    score: float


def scan(audio: Array, model: WakeModel | None = None) -> tuple[list[Heard], dict[str, float]]:
    """Run the wake word model over a recording (samples at 16-bit scale) as the
    listener would over continuous speech: what it heard, and each phrase's highest
    score. For testing and measuring (`arcee-cli voice-test`, `wake-eval`)."""
    model = model or WakeModel()
    detectors = {name: Detector(h.threshold, h.patience) for name, h in model.heads.items()}
    top = dict.fromkeys(model.heads, 0.0)
    heard: list[Heard] = []
    prime = PRIME_STEPS * STEP
    # Two seconds of silence first: the model starts from as much context as live, and
    # a phrase at the very start is still heard.
    audio = np.concatenate([np.zeros(prime, np.float32), audio.astype(np.float32)])
    model.start(audio[:prime])
    for s in range(prime, len(audio) - STEP + 1, STEP):
        scores = model.push(audio[s : s + STEP])
        for name, value in scores.items():
            top[name] = max(top[name], value)
            if detectors[name].step(value):
                heard.append(Heard((s + STEP - prime) / 16000, name, value))
    model.stop()
    return heard, top
