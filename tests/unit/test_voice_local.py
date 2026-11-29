"""Local voice (decisions 0015, 0021): model downloads, and the wake-word listener's flow."""

import array
import asyncio
import bz2
import io
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from arcee import voice_local
from arcee.voice import VoiceError
from arcee.voice_local import FRAME, VoiceModel, WakeListener, installed, samples


@pytest.fixture(autouse=True)
def data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("ARCEE_DATA_DIR", str(tmp_path))
    return tmp_path


def archive(files: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(f"model-dir/{name}")
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return bz2.compress(raw.getvalue())


MODEL = VoiceModel(
    "test", "for tests", "https://example.test/m.tar.bz2", ("a.onnx", "tokens.txt"), 1
)


async def test_a_download_keeps_only_the_files_used() -> None:
    body = archive({"a.onnx": b"A", "tokens.txt": b"T", "a.fp32.onnx": b"big", "test.wav": b"W"})
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=body))
    )
    seen: list[float] = []

    await voice_local.download(MODEL, seen.append, client=client)

    folder = voice_local.model_path(MODEL)
    assert sorted(p.name for p in folder.iterdir()) == ["a.onnx", "tokens.txt"]
    assert installed(MODEL)
    assert seen[-1] == 1.0
    await client.aclose()


async def test_an_archive_without_the_files_is_refused() -> None:
    body = archive({"other.onnx": b"X"})
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=body))
    )

    with pytest.raises(VoiceError, match="did not hold the expected files"):
        await voice_local.download(MODEL, client=client)
    await client.aclose()


def test_samples_are_scaled_to_one() -> None:
    pcm = array.array("h", [0, 16384, -32768]).tobytes()
    assert samples(pcm) == [0.0, 0.5, -1.0]


# --- the listener, with stand-ins for the wake word model and the voice detector -------


class Model:
    """The wake word model: scores 0.9 for a phrase at the steps given (its calls to
    start or push, counted from 0), 0.05 otherwise."""

    def __init__(self, at: dict[int, str] | None = None, score: float = 0.9) -> None:
        self.heads = {
            "hey_arcee": SimpleNamespace(threshold=0.5, patience=1),
            "arcee_stop": SimpleNamespace(threshold=0.5, patience=1),
        }
        self.at = at or {}
        self.score = score
        self.steps = 0
        self.started_with: list[int] = []  # samples given to start()

    def _scores(self) -> dict[str, float]:
        phrase = self.at.get(self.steps)
        self.steps += 1
        return {name: (self.score if name == phrase else 0.05) for name in self.heads}

    def start(self, audio: Any) -> dict[str, float]:
        self.started_with.append(len(audio))
        return self._scores()

    def push(self, step: Any) -> dict[str, float]:
        return self._scores()

    def stop(self) -> None:
        pass


class Segment:
    def __init__(self, values: list[float]) -> None:
        self.samples = values


class Vad:
    """Ends an utterance after `speech_frames` frames of the request, if any."""

    def __init__(self, speech_frames: int | None, talking: bool = True) -> None:
        self.speech_frames = speech_frames
        self.seen: list[float] = []
        self.done = False
        self.talking = talking  # before the wake word: does the room hold speech?

    def accept_waveform(self, frame: list[float]) -> None:
        self.seen += frame
        if self.speech_frames is not None and len(self.seen) >= self.speech_frames * FRAME:
            self.done = True

    def empty(self) -> bool:
        return not self.done

    @property
    def front(self) -> Segment:
        return Segment(self.seen)

    def pop(self) -> None:
        self.done = False
        self.seen = []

    def is_speech_detected(self) -> bool:
        return self.talking

    def reset(self) -> None:
        self.seen = []
        self.talking = self.speech_frames is not None  # after the wake word: a request?

    def flush(self) -> None:
        pass


def audio(frames: int) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(array.array("h", [1000] * FRAME * frames).tobytes())
    reader.feed_eof()
    return reader


def listener(events: list[Any], model: Model | None = None) -> WakeListener:
    return WakeListener(
        on_wake=lambda: events.append("wake"),
        on_request=lambda pcm: events.append(("request", len(pcm))),
        on_stop=lambda: events.append("stop"),
        model=model or Model(),
    )


async def test_hey_arcee_then_a_request() -> None:
    events: list[Any] = []

    await listener(events, Model({2: "hey_arcee"}))._listen(audio(10), Vad(speech_frames=3))

    assert events == ["wake", ("request", 3 * FRAME * 2)]


async def test_arcee_stop_needs_no_request() -> None:
    events: list[Any] = []

    await listener(events, Model({3: "arcee_stop"}))._listen(audio(5), Vad(speech_frames=None))

    assert events == ["stop"]


async def test_waking_and_saying_nothing_ends_the_request_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(voice_local, "NO_REQUEST_S", 2 * FRAME / 16000)
    events: list[Any] = []

    await listener(events, Model({1: "hey_arcee"}))._listen(audio(6), Vad(speech_frames=None))

    assert events == ["wake", ("request", 0)]


async def test_a_paused_listener_hears_nothing() -> None:
    events: list[Any] = []
    paused = listener(events, Model({2: "hey_arcee"}))
    paused.paused = True  # the mic button is recording

    await paused._listen(audio(5), Vad(speech_frames=1))

    assert events == []


async def test_the_model_sleeps_while_no_one_speaks() -> None:
    # The VAD gates the model: in a quiet room it is never run.
    events: list[Any] = []
    model = Model({0: "hey_arcee"})

    await listener(events, model)._listen(audio(10), Vad(speech_frames=3, talking=False))

    assert model.steps == 0
    assert events == []


async def test_speech_starts_the_model_on_what_came_just_before() -> None:
    model = Model()
    vad = Vad(speech_frames=None, talking=False)
    reader = asyncio.StreamReader()
    reader.feed_data(array.array("h", [1000] * FRAME * 4).tobytes())

    task = asyncio.ensure_future(listener([], model)._listen(reader, vad))
    await asyncio.sleep(0.01)
    vad.talking = True  # the VAD becomes sure of speech on the fifth frame
    reader.feed_data(array.array("h", [1000] * FRAME).tobytes())
    reader.feed_eof()
    await task

    assert model.started_with == [5 * FRAME]  # the four quiet frames before it, and the fifth


async def test_a_request_being_heard_can_be_dropped() -> None:
    events: list[Any] = []
    woken = listener(events, Model({2: "hey_arcee"}))
    reader = asyncio.StreamReader()
    reader.feed_data(array.array("h", [1000] * FRAME * 3).tobytes())
    task = asyncio.ensure_future(woken._listen(reader, Vad(speech_frames=6)))
    await asyncio.sleep(0.01)
    assert woken.drop()  # Esc while the request is being said

    reader.feed_data(array.array("h", [1000] * FRAME * 8).tobytes())
    reader.feed_eof()
    await task

    assert events == ["wake"]  # no request: nothing is transcribed or run
    assert not woken.drop()  # nothing being heard now


class Verifier:
    """Voice match's verifier: the voice is `who`'s (None: no one enrolled)."""

    ready = True

    def __init__(self, who: str | None) -> None:
        self.who_is = who

    def who(self, samples: list[float], voices: Any) -> tuple[str | None, float]:
        return self.who_is, 0.7 if self.who_is else 0.1


@pytest.mark.parametrize(("who", "woke"), [("Itesh", True), (None, False)])
async def test_voice_match_lets_only_enrolled_voices_wake(who: str | None, woke: bool) -> None:
    events: list[Any] = []
    bursts: list[voice_local.Burst] = []
    matched = listener(events, Model({2: "hey_arcee"}))
    matched._on_burst = bursts.append  # pyright: ignore[reportPrivateUsage]
    matched.voice_match, matched.voices, matched.verifier = True, ["someone"], Verifier(who)

    await matched._listen(audio(8), Vad(speech_frames=3))

    assert ("wake" in events) is woke
    if not woke:
        assert [b.kind for b in bursts if b.kind == "refused"] == ["refused"]
        assert "not an enrolled voice" in next(b.why for b in bursts if b.kind == "refused")


@pytest.mark.parametrize(("score", "woke"), [(0.6, False), (0.9, True)])
async def test_a_wake_must_be_surer_while_media_plays(score: float, woke: bool) -> None:
    events: list[Any] = []
    playing = listener(events, Model({2: "hey_arcee"}, score=score))

    async def media() -> bool:
        return True

    playing.media_playing = media  # threshold 0.5 becomes 0.75

    await playing._listen(audio(8), Vad(speech_frames=3))

    assert ("wake" in events) is woke


async def test_kept_wakes_are_saved_with_their_verdict(data: Path) -> None:
    keeping = listener([], Model({2: "hey_arcee"}))
    keeping.keep = True

    await keeping._listen(audio(8), Vad(speech_frames=3))

    folder = voice_local.wakes_dir()
    assert len(list(folder.glob("*.wav"))) == 1
    row = (folder / "wakes.jsonl").read_text().strip()
    assert '"accepted": true' in row


class Counting(Vad):
    """A VAD that counts the frames it is given."""

    def __init__(self, speech_frames: int | None, talking: bool = True) -> None:
        super().__init__(speech_frames, talking)
        self.fed = 0

    def accept_waveform(self, frame: list[float]) -> None:
        self.fed += 1
        super().accept_waveform(frame)


def frames_of(level: int, n: int) -> bytes:
    return array.array("h", [level, -level] * (FRAME // 2) * n).tobytes()


async def test_the_vad_sleeps_through_a_steady_hiss_and_wakes_for_speech() -> None:
    # 8 s of the user's mic hiss (about 0.02): the gate learns it in a few seconds and
    # the VAD sleeps; then speech ten times louder wakes it.
    hiss = Counting(speech_frames=None, talking=False)
    reader = asyncio.StreamReader()
    reader.feed_data(frames_of(700, 100))
    reader.feed_eof()
    await listener([])._listen(reader, hiss)
    assert hiss.fed < 75  # the last seconds of hiss were not heard by the VAD

    both = Counting(speech_frames=None, talking=False)
    reader = asyncio.StreamReader()
    reader.feed_data(frames_of(700, 100) + frames_of(9000, 5))
    reader.feed_eof()
    await listener([])._listen(reader, both)
    assert both.fed - hiss.fed >= 5  # the speech reached it


async def test_knocks_and_typing_do_not_raise_the_room_level() -> None:
    # The user adjusting the laptop raised the old room level to 0.4, and a normal
    # "hey Arcee" no longer reached the VAD. The level is now the quietest moment.
    before = frames_of(700, 130) + frames_of(20000, 60) + frames_of(700, 30)  # 5 s of knocks
    counted: list[int] = []
    for tail in (b"", frames_of(2100, 5)):  # then a voice three times the hiss
        vad = Counting(speech_frames=None, talking=False)
        reader = asyncio.StreamReader()
        reader.feed_data(before + tail)
        reader.feed_eof()
        await listener([])._listen(reader, vad)
        counted.append(vad.fed)
    assert counted[1] - counted[0] >= 5  # the voice still woke the VAD


def test_a_near_miss_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    with caplog.at_level(logging.INFO, logger="arcee.voice_local"):
        WakeListener._near_miss(0.4, 0.5)  # pyright: ignore[reportPrivateUsage]
        WakeListener._near_miss(0.1, 0.5)  # nowhere near: not logged  # pyright: ignore[reportPrivateUsage]
    assert [r.getMessage() for r in caplog.records] == ["near miss: 0.40 (wakes at 0.50)"]


async def test_a_phrase_is_recorded_until_the_speaker_stops() -> None:
    script = "import sys; sys.stdout.buffer.write(b'\\x10\\x00' * 1280 * 6)"
    vad = Vad(speech_frames=4)
    levels: list[float] = []

    phrase = await voice_local.record_phrase(
        levels.append, command=("python3", "-c", script), vad=vad
    )

    assert len(phrase) == 4 * FRAME
    assert len(levels) == 4


async def test_no_phrase_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_local, "PHRASE_WAIT_S", 2 * FRAME / 16000)
    script = "import sys; sys.stdout.buffer.write(b'\\x00\\x00' * 1280 * 6)"

    with pytest.raises(VoiceError, match="did not hear anything"):
        await voice_local.record_phrase(
            command=("python3", "-c", script), vad=Vad(speech_frames=None, talking=False)
        )


async def test_the_missing_models_download_with_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[str] = []

    async def download(model: VoiceModel, on_progress: Any) -> None:
        on_progress(0.5)
        fetched.append(model.name)

    monkeypatch.setattr(voice_local, "download", download)
    seen: list[float] = []

    await voice_local.download_missing(seen.append)

    assert fetched == ["vad"]  # the wake word model ships in the package
    assert seen[-1] == 1.0
