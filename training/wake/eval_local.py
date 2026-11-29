"""An independent check of the wake word heads, on things they were not trained on.

    uv run --with scipy python training/wake/eval_local.py HEADS_DIR [--libri PATH.npz]

- Recall: "hey Arcee" and "Arcee stop" said by Kitten TTS's eight voices (a different
  engine from the Piper voices of training) at three speeds, clean, with pink noise at
  10 dB, with other speech (LibriSpeech) at 10 dB, and in a reverberant room.
- Near misses: the same voices saying phrases that sound like the wake word.
- False alarms per hour: LibriSpeech test-clean (5.4 h of read speech by 40 people,
  none of it in training), each speaker's chapters run end to end as one stream.

HEADS_DIR holds hey_arcee.npz and arcee_stop.npz; features.npz is taken from the
package. Results go to HEADS_DIR/eval_local.json.
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # as arcee does: see its __init__

import numpy as np
from scipy.signal import fftconvolve, resample_poly

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from phrases import NEAR_ARCEE_STOP, NEAR_HEY_ARCEE

from arcee import wake_model
from arcee.voice_local import models_dir
from arcee.voice_reply import VOICES

HEY = ["Hey Arcee.", "Hey Arcee!", "Hey, Arcee.", "Hey RC."]
STOP = ["Arcee, stop.", "Arcee stop!", "RC stop."]
SPEEDS = (0.85, 1.0, 1.2)
RNG = np.random.default_rng(7)


def model_dir(heads: Path) -> Path:
    folder = heads / "_model"
    folder.mkdir(exist_ok=True)
    for name in ("features", *wake_model.PHRASES):
        link = folder / f"{name}.npz"
        link.unlink(missing_ok=True)
        source = wake_model.DATA / "features.npz" if name == "features" else heads / f"{name}.npz"
        link.symlink_to(source.resolve())
    return folder


class Kitten:
    def __init__(self) -> None:
        import sherpa_onnx

        from arcee.phonemes import symbols

        folder = models_dir() / "voice"
        self._symbols = symbols
        self._tts = sherpa_onnx.OfflineTts(
            sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    kitten=sherpa_onnx.OfflineTtsKittenModelConfig(
                        model=str(folder / "model.onnx"),
                        voices=str(folder / "voices.bin"),
                        tokens=str(folder / "tokens.txt"),
                    ),
                    num_threads=4,
                )
            )
        )
        self._config = sherpa_onnx.GenerationConfig

    def say(self, text: str, voice: int, speed: float) -> np.ndarray:
        config = self._config()
        config.sid = voice
        config.speed = VOICES[voice].pace * speed
        config.tokens = [self._symbols(text)]
        audio = np.array(self._tts.generate(text, config).samples, np.float32)
        audio = resample_poly(audio, 2, 3).astype(np.float32)  # 24 kHz -> 16 kHz
        return audio / (np.abs(audio).max() + 1e-6) * 0.3 * 32767


def pink(n: int) -> np.ndarray:
    spectrum = np.fft.rfft(RNG.normal(size=n))
    spectrum /= np.sqrt(np.maximum(np.arange(len(spectrum)), 1))
    return np.fft.irfft(spectrum, n).astype(np.float32)


def room() -> np.ndarray:
    t = np.arange(int(0.5 * 16000)) / 16000
    rir = RNG.normal(size=len(t)) * np.exp(-6.9 * t / 0.6)  # RT60 0.6 s
    rir[0] = 3.0
    return (rir / np.sqrt((rir**2).sum())).astype(np.float32)


def at_snr(clip: np.ndarray, noise: np.ndarray, snr: float) -> np.ndarray:
    speech = np.sqrt((clip**2).mean() + 1e-9)
    level = np.sqrt((noise**2).mean() + 1e-9)
    return clip + noise * (speech / level / 10 ** (snr / 20))


def scene(clip: np.ndarray, condition: str, babble: np.ndarray) -> np.ndarray:
    pad = np.zeros(16000, np.float32)
    audio = np.concatenate([pad, clip, pad])
    if condition == "pink 10 dB":
        audio = at_snr(audio, pink(len(audio)), 10)
    elif condition == "speech 10 dB":
        start = RNG.integers(0, len(babble) - len(audio))
        audio = at_snr(audio, babble[start : start + len(audio)].astype(np.float32), 10)
    elif condition == "room":
        audio = fftconvolve(audio, room())[: len(audio)].astype(np.float32)
    return audio


def recall(folder: Path, libri: dict[str, np.ndarray]) -> dict[str, object]:
    kitten = Kitten()
    model = wake_model.WakeModel(folder)
    babble = np.concatenate(list(libri.values())[:5])
    out: dict[str, object] = {}
    for phrase, texts in (("hey_arcee", HEY), ("arcee_stop", STOP)):
        clips = [
            (VOICES[v].name, s, kitten.say(t, v, s))
            for v in range(len(VOICES))
            for t in texts
            for s in SPEEDS
        ]
        by_condition: dict[str, object] = {}
        for condition in ("clean", "pink 10 dB", "speech 10 dB", "room"):
            hits, wrong, missed_by = 0, 0, {}
            for name, _speed, clip in clips:
                heard, _ = wake_model.scan(scene(clip, condition, babble), model)
                phrases = {h.phrase for h in heard}
                hits += phrase in phrases
                wrong += bool(phrases - {phrase})
                if phrase not in phrases:
                    missed_by[name] = missed_by.get(name, 0) + 1
            by_condition[condition] = {
                "recall": round(hits / len(clips), 3),
                "clips": len(clips),
                "other_phrase_fired": wrong,
                "missed_by_voice": missed_by,
            }
        out[phrase] = by_condition
    # Near misses, clean, every voice at its own pace.
    near: dict[str, object] = {}
    for phrase, texts in (("hey_arcee", NEAR_HEY_ARCEE), ("arcee_stop", NEAR_ARCEE_STOP)):
        fired: dict[str, int] = {}
        total = 0
        for text in texts:
            for v in range(len(VOICES)):
                heard, _ = wake_model.scan(scene(kitten.say(text, v, 1.0), "clean", babble), model)
                total += 1
                if any(h.phrase == phrase for h in heard):
                    fired[text] = fired.get(text, 0) + 1
        near[phrase] = {
            "said": total,
            "fired": sum(fired.values()),
            "rate": round(sum(fired.values()) / total, 4),
            "by_phrase": dict(sorted(fired.items(), key=lambda kv: -kv[1])),
        }
    out["near_misses"] = near
    return out


def _false_alarms(
    job: tuple[str, str, np.ndarray],
) -> tuple[str, float, list[dict[str, object]], float]:
    folder, speaker, audio = job
    model = wake_model.WakeModel(Path(folder))
    started = time.process_time()
    heard, _ = wake_model.scan(audio.astype(np.float32), model)
    cpu = time.process_time() - started
    hours = len(audio) / 16000 / 3600
    return (
        speaker,
        hours,
        [{"at": h.seconds, "phrase": h.phrase, "score": round(h.score, 3)} for h in heard],
        cpu,
    )


def false_alarms(folder: Path, libri: dict[str, np.ndarray]) -> dict[str, object]:
    jobs = [(str(folder), speaker, audio) for speaker, audio in libri.items()]
    with ProcessPoolExecutor(4) as pool:
        results = list(pool.map(_false_alarms, jobs))
    hours = sum(r[1] for r in results)
    cpu = sum(r[3] for r in results)
    events = {f"{r[0]}@{e['at']:.1f}s": e for r in results for e in r[2]}
    counts = {p: sum(e["phrase"] == p for e in events.values()) for p in wake_model.PHRASES}
    return {
        "hours": round(hours, 2),
        "false_alarms": counts,
        "per_hour": {p: round(c / hours, 3) for p, c in counts.items()},
        "events": events,
        "cpu_ms_per_step": round(cpu / (hours * 3600 / 0.08) * 1000, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("heads", type=Path)
    parser.add_argument(
        "--libri", type=Path, default=Path.home() / ".cache/arcee-wake/data/libri_test_clean.npz"
    )
    args = parser.parse_args()
    folder = model_dir(args.heads)
    with np.load(args.libri) as data:
        libri = {k: data[k] for k in data.files}
    report = {
        "thresholds": {
            n: wake_model.Head(folder / f"{n}.npz").threshold for n in wake_model.PHRASES
        },
        "recall": recall(folder, libri),
        "librispeech": false_alarms(folder, libri),
    }
    (args.heads / "eval_local.json").write_text(json.dumps(report, indent=1))
    short = {
        **report,
        "librispeech": {k: v for k, v in report["librispeech"].items() if k != "events"},
    }
    print(json.dumps(short, indent=1))


if __name__ == "__main__":
    main()
