"""Voice match (decision 0021): voiceprints, enrolment and who is speaking."""

from pathlib import Path
from typing import Any

import pytest

from arcee import voice_match
from arcee.voice import VoiceError
from arcee.voice_match import LOWEST, THRESHOLD, Person, Verifier, Voices


class Extractor:
    """sherpa-onnx's extractor: the voiceprint of a clip is its first samples."""

    class Stream:
        def __init__(self) -> None:
            self.samples: list[float] = []

        def accept_waveform(self, rate: int, samples: list[float]) -> None:
            self.samples = samples

        def input_finished(self) -> None:
            pass

    def create_stream(self) -> Any:
        return self.Stream()

    def compute(self, stream: Any) -> list[float]:
        return stream.samples[:3]


def test_a_person_is_enrolled_from_their_phrases() -> None:
    verifier = Verifier(Extractor())
    alike = [[1.0, 0.1, 0.0], [1.0, 0.0, 0.1], [0.9, 0.1, 0.1], [1.0, 0.05, 0.05]]

    person = verifier.enroll("Itesh", alike)

    assert person.name == "Itesh"
    assert person.samples == 4
    assert person.threshold == THRESHOLD  # their samples agree: the usual threshold
    assert sum(v * v for v in person.voiceprint) == pytest.approx(1.0)


def test_a_varied_voice_gets_a_lower_threshold_but_never_below_the_lowest() -> None:
    verifier = Verifier(Extractor())
    varied = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    assert verifier.enroll("Someone", varied).threshold == LOWEST


def test_one_phrase_is_not_enough() -> None:
    with pytest.raises(VoiceError):
        Verifier(Extractor()).enroll("Itesh", [[1.0, 0.0, 0.0]])


def test_only_a_close_voice_is_someone_s() -> None:
    verifier = Verifier(Extractor())
    voices = Voices(
        {
            "Itesh": Person("Itesh", [1.0, 0.0, 0.0], 0.4),
            "Asha": Person("Asha", [0.0, 1.0, 0.0], 0.4),
        }
    )

    assert verifier.who([0.9, 0.2, 0.0], voices)[0] == "Itesh"
    assert verifier.who([0.1, 0.9, 0.1], voices)[0] == "Asha"
    name, score = verifier.who([0.0, 0.0, 1.0], voices)  # someone else
    assert name is None
    assert score < 0.4
    assert verifier.who([1.0, 0.0, 0.0], Voices()) == (None, 0.0)  # no one enrolled


def test_voices_are_saved_loaded_and_forgotten(tmp_path: Path) -> None:
    path = tmp_path / "voices.json"
    assert not voice_match.load(path)  # nothing yet
    voice_match.save(Voices({"Itesh": Person("Itesh", [0.6, 0.8], 0.35, 4)}), path)

    loaded = voice_match.load(path)
    assert loaded.people["Itesh"] == Person("Itesh", [0.6, 0.8], 0.35, 4)

    voice_match.forget("Itesh", path)
    assert not voice_match.load(path)


def test_a_broken_voices_file_is_no_one(tmp_path: Path) -> None:
    path = tmp_path / "voices.json"
    path.write_text("{not json")
    assert not voice_match.load(path)


def test_without_the_model_downloaded_the_verifier_is_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(voice_match, "installed", lambda _model: False)
    verifier = Verifier()
    assert not verifier.ready
    with pytest.raises(VoiceError):
        verifier.voiceprint([0.0] * 16000)
