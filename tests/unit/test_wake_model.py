"""The trained wake word (decision 0021): the numpy model and the detector."""

import json
from pathlib import Path

import numpy as np
import pytest

from arcee import wake_model
from arcee.wake_model import DATA, STEP, WINDOW, Detector, Embedding, WakeModel, scan


def _head(path: Path, name: str, threshold: float = 0.5, bias: float = -4.0) -> None:
    """A small head that scores about sigmoid(bias) whatever it hears."""
    rng = np.random.default_rng(0)
    np.savez(
        path,
        w0=rng.normal(0, 0.01, (16 * 96, 8)).astype(np.float32),
        b0=np.zeros(8, np.float32),
        g0=np.ones(8, np.float32),
        beta0=np.zeros(8, np.float32),
        w1=np.zeros((8, 1), np.float32),
        b1=np.array([bias], np.float32),
        meta=np.array(json.dumps({"name": name, "threshold": threshold, "patience": 1})),
    )


@pytest.fixture
def data(tmp_path: Path) -> Path:
    (tmp_path / "features.npz").symlink_to(DATA / "features.npz")
    for name in wake_model.PHRASES:
        _head(tmp_path / f"{name}.npz", name)
    return tmp_path


def test_the_streamed_embedding_is_the_embedding_of_each_window() -> None:
    with np.load(DATA / "features.npz") as weights:
        network = Embedding({k: weights[k] for k in weights.files})
    spec = np.random.default_rng(1).normal(2, 1, (WINDOW + 8 * 4, 32)).astype(np.float32)

    streamed = [network.start(spec[:WINDOW])]
    streamed += [network.push(spec[WINDOW + 8 * k : WINDOW + 8 * (k + 1)]) for k in range(4)]
    alone = [network.start(spec[8 * k : 8 * k + WINDOW]) for k in range(5)]

    assert all(s.shape == (1, 96) for s in streamed)
    np.testing.assert_allclose(np.concatenate(streamed), np.concatenate(alone), atol=1e-4)


def test_the_model_scores_each_step_from_two_seconds_of_audio(data: Path) -> None:
    model = WakeModel(data)
    audio = np.random.default_rng(2).normal(0, 300, wake_model.PRIME_STEPS * STEP)

    first = model.start(audio.astype(np.float32))
    after = model.push(np.zeros(STEP, np.float32))

    assert set(first) == set(after) == set(wake_model.PHRASES)
    assert all(0.0 < v < 0.1 for v in (*first.values(), *after.values()))


def test_scanning_a_recording_reports_what_was_heard(data: Path) -> None:
    quiet = WakeModel(data)
    heard, top = scan(np.zeros(16000, np.float32), quiet)
    assert heard == []
    assert top["hey_arcee"] < 0.1

    _head(data / "hey_arcee.npz", "hey_arcee", bias=4.0)  # hears it everywhere
    heard, _ = scan(np.zeros(16000, np.float32), WakeModel(data))
    assert [h.phrase for h in heard] == ["hey_arcee"]  # once: then the cooldown


def test_the_bundled_model_is_installed() -> None:
    assert (DATA / "features.npz").is_file()


# --- the detector -------------------------------------------------------------------


def test_the_score_must_stay_above_the_threshold_for_its_patience() -> None:
    detector = Detector(0.5, patience=2)
    assert [detector.step(s) for s in (0.9, 0.1, 0.9, 0.9)] == [False, False, False, True]


def test_nothing_fires_during_the_cooldown_after_a_wake() -> None:
    detector = Detector(0.5, cooldown_steps=3)
    assert [detector.step(0.9) for _ in range(5)] == [True, False, False, False, True]


def test_a_near_miss_gives_a_second_chance_for_a_few_seconds() -> None:
    detector = Detector(0.5, second_steps=5)
    assert not detector.step(0.35)  # a near miss (above 0.6 of the threshold)
    assert detector.step(0.4)  # said again, a little clearer: heard (0.375 now)

    strict = Detector(0.5, second_steps=2)
    assert not strict.step(0.35)
    assert not strict.step(0.1)
    assert not strict.step(0.1)  # the chance has gone
    assert not strict.step(0.4)  # this one is a new near miss, not a wake


def test_a_second_chance_can_carry_over_a_pause() -> None:
    detector = Detector(0.5)
    detector.step(0.35)
    detector.reset(keep_second_chance=True)  # a short pause between two tries
    assert detector.step(0.4)

    detector = Detector(0.5)
    detector.step(0.35)
    detector.reset()  # a long pause: the chance has gone
    assert not detector.step(0.4)


def test_far_off_scores_give_no_second_chance() -> None:
    detector = Detector(0.5)
    assert not detector.step(0.2)
    assert not detector.step(0.4)


def test_a_stricter_detector_while_media_plays() -> None:
    stricter = Detector(0.5, patience=2, cooldown_steps=7).stricter(0.5)
    assert stricter.threshold == pytest.approx(0.75)
    assert (stricter.patience, stricter.cooldown_steps) == (2, 7)


def test_the_peak_is_read_and_cleared() -> None:
    detector = Detector(0.5)
    for s in (0.2, 0.4, 0.1):
        detector.step(s)
    assert detector.peak() == pytest.approx(0.4)
    assert detector.peak() == 0.0
