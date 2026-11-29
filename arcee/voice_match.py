# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportMissingTypeStubs=false
"""Voice match (decision 0021): only the voices enrolled here wake Arcee.

Each person enrolled says "hey Arcee" a few times; a speaker-verification network
(3D-Speaker's CAM++, run by sherpa-onnx, a 30 MB download when voice match is first
turned on) turns each into a voiceprint of 512 numbers, and their average is kept with
the person's name, in the models folder. No audio is kept.

When the wake word is heard, the second and a half of it is turned into a voiceprint
the same way and compared with each person's (cosine similarity, 1 is the same): Arcee
wakes only for the closest person, and only when they are close enough. On LibriSpeech
(40 speakers, 1.5 s clips) the network told people apart with 1.1% equal error rate,
so other people, the TV and a crowd do not wake Arcee; it cannot stop the enrolled
person's own chatter, which the wake word model itself must reject.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from arcee.voice import RATE, VoiceError
from arcee.voice_local import RELEASES, VoiceModel, installed, model_path, models_dir

SPEAKER: Final = VoiceModel(
    "speaker",
    "recognises the voices allowed to wake Arcee",
    f"{RELEASES}/speaker-recongition-models/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx",
    ("3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx",),
    30,
)
SAMPLES: Final = 4  # "hey Arcee"s asked of each person
# A voice is someone's when it is at least this close to their voiceprint. On short
# clips, 0.36 let 1 other speaker in 100 through and turned away 1.7% of the person's
# own; a person's own threshold may be lower when their samples vary more (`enroll`).
THRESHOLD: Final = 0.40
LOWEST: Final = 0.30
MARGIN: Final = 0.05


@dataclass(frozen=True, slots=True)
class Person:
    name: str
    voiceprint: list[float]
    threshold: float = THRESHOLD
    samples: int = 0


@dataclass(slots=True)
class Voices:
    """Everyone enrolled."""

    people: dict[str, Person] = field(default_factory=dict[str, Person])

    def __bool__(self) -> bool:
        return bool(self.people)


def voices_path() -> Path:
    return models_dir() / "voices.json"


def load(path: Path | None = None) -> Voices:
    try:
        data = json.loads((path or voices_path()).read_text())
        people = {
            p["name"]: Person(
                p["name"],
                [float(v) for v in p["voiceprint"]],
                float(p["threshold"]),
                int(p.get("samples", 0)),
            )
            for p in data.get("people", [])
        }
        return Voices(people)
    except OSError, ValueError, KeyError, TypeError:
        return Voices()


def save(voices: Voices, path: Path | None = None) -> None:
    path = path or voices_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "version": 1,
        "people": [
            {
                "name": p.name,
                "voiceprint": [round(v, 5) for v in p.voiceprint],
                "threshold": p.threshold,
                "samples": p.samples,
            }
            for p in voices.people.values()
        ],
    }
    path.write_text(json.dumps(data))


def forget(name: str, path: Path | None = None) -> None:
    voices = load(path)
    voices.people.pop(name, None)
    save(voices, path)


def _unit(v: list[float]) -> list[float]:
    norm = sum(x * x for x in v) ** 0.5 or 1.0
    return [x / norm for x in v]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


class Verifier:
    """Voiceprints of speech, and whose voice it is. The network loads on first use."""

    def __init__(self, extractor: Any = None) -> None:
        self._extractor = extractor

    @property
    def ready(self) -> bool:
        return self._extractor is not None or installed(SPEAKER)

    def _model(self) -> Any:
        if self._extractor is None:
            if not installed(SPEAKER):
                raise VoiceError("the voice match model is not downloaded")
            import sherpa_onnx

            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(model_path(SPEAKER) / SPEAKER.files[0]), num_threads=1
            )
            self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
        return self._extractor

    def voiceprint(self, samples: list[float]) -> list[float]:
        """`samples`: speech at 16 kHz, -1..1."""
        model = self._model()
        stream = model.create_stream()
        stream.accept_waveform(RATE, samples)
        stream.input_finished()
        return _unit(list(model.compute(stream)))

    def who(self, samples: list[float], voices: Voices) -> tuple[str | None, float]:
        """The enrolled person whose voice this is, or None; and how close the closest
        came."""
        if not voices:
            return None, 0.0
        print_ = self.voiceprint(samples)
        name, person = max(voices.people.items(), key=lambda kv: _cosine(print_, kv[1].voiceprint))
        score = _cosine(print_, person.voiceprint)
        return (name if score >= person.threshold else None), score

    def enroll(self, name: str, phrases: list[list[float]]) -> Person:
        """`name`'s voiceprint from their "hey Arcee"s. Their threshold is the default,
        or lower when their own samples were further apart (each against the others'
        average, less a margin), never under LOWEST."""
        if len(phrases) < 2:
            raise VoiceError("say it at least twice")
        prints = [self.voiceprint(p) for p in phrases]
        mean = _unit([sum(col) / len(prints) for col in zip(*prints, strict=True)])
        own: list[float] = []
        for k, p in enumerate(prints):
            rest = _unit(
                [
                    sum(col) / (len(prints) - 1)
                    for col in zip(*(q for j, q in enumerate(prints) if j != k), strict=True)
                ]
            )
            own.append(_cosine(p, rest))
        threshold = max(LOWEST, min(THRESHOLD, min(own) - MARGIN))
        return Person(name, mean, round(threshold, 3), len(phrases))
