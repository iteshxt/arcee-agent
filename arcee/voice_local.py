# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportMissingTypeStubs=false
"""The wake word, the first of voice's two tiers (decisions 0015 and 0021).

Tier one runs here: `WakeListener` reads the microphone through `pw-record`, and until
it hears "hey Arcee" nothing leaves the computer. A loudness gate and Silero VAD decide
when someone is speaking; only then does the wake word model (wake_model, trained for
"hey Arcee" and "Arcee stop") score the speech, every 80 ms. A wake it hears is
confirmed by voice match when that is on (voice_match: only enrolled voices wake
Arcee), and more strictly while music or video plays. Then the VAD cuts out the request
that follows, which alone goes to tier two (Groq's Whisper). "Arcee stop" stops what is
running, with no transcription at all.
"""

import array
import asyncio
import bz2
import contextlib
import io
import json
import logging
import tarfile
import time
import wave
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

from arcee.context.store import data_dir
from arcee.voice import RATE, RECORD_COMMAND, VoiceError

log = logging.getLogger(__name__)

RELEASES: Final = "https://github.com/k2-fsa/sherpa-onnx/releases/download"


@dataclass(frozen=True, slots=True)
class VoiceModel:
    name: str
    purpose: str
    url: str
    # Files kept from the archive (the rest, other precisions and test audio, is not).
    files: tuple[str, ...]
    size_mb: int  # what is kept, to show before downloading


VAD: Final = VoiceModel(
    "vad",
    "finds where you start and stop speaking",
    f"{RELEASES}/asr-models/silero_vad.onnx",
    ("silero_vad.onnx",),
    1,
)
# What listening needs downloaded (the wake word model itself ships in the package).
MODELS: Final = (VAD,)
FRAME: Final = 1280  # 80 ms at 16 kHz: one step of the wake word model
# After the wake word: the request ends after this much silence, or at most this long.
END_SILENCE_S: Final = 0.7
MAX_REQUEST_S: Final = 20.0
NO_REQUEST_S: Final = 6.0
# The wake word model starts from the last 2 s (it reads 2 s of context); it stops
# 0.6 s after speech does. The VAD is sure of speech a moment after it starts.
PRIME_FRAMES: Final = 25
HANGOVER_FRAMES: Final = 8
# The loudness gate before the VAD: a frame wakes it when it is GATE_RATIO times the
# room's level (its quietest frame of the last 10 s) and at least GATE_MIN; it sleeps
# after GATE_CALM_FRAMES (2 s) without speech or loudness.
GATE_RATIO: Final = 2.0
GATE_MIN: Final = 0.004
GATE_WINDOW_FRAMES: Final = 125
GATE_CALM_FRAMES: Final = 25
# For its first 10 s the room's level is at most this: started while someone talks, it
# would not take their voice for the room (a hiss, about 0.022 on the user's mic,
# still stays under the gate).
GATE_FIRST_MAX: Final = 0.015
# Logged as a near miss: speech that came within this share of the threshold.
NEAR_MISS: Final = 0.6
# A near miss's second chance (wake_model.Detector) carries over a pause this short.
SECOND_CHANCE_PAUSE_S: Final = 3.0
# The voice that woke Arcee, for voice match: the last 1.6 s.
VOICE_FRAMES: Final = 20
# While music or video plays, a wake must score this much closer to certain.
MEDIA_STRICTER: Final = 0.5
# Wakes kept as sound (Settings: "Keep the sound of wakes", off by default), at most.
KEPT_WAKES: Final = 200


def models_dir() -> Path:
    return data_dir() / "models"


# Where the .deb puts the models, read-only: used when a model is complete there.
BUNDLED: Final = Path("/usr/share/arcee/models")


def model_path(model: VoiceModel) -> Path:
    """The folder of `model`: the .deb's when it carries it, else the user's own."""
    bundled = BUNDLED / model.name
    if all((bundled / name).is_file() for name in model.files):
        return bundled
    return models_dir() / model.name


def installed(model: VoiceModel) -> bool:
    return all((model_path(model) / name).is_file() for name in model.files)


def missing() -> list[VoiceModel]:
    return [m for m in MODELS if not installed(m)]


async def download(
    model: VoiceModel,
    on_progress: Callable[[float], None] = lambda fraction: None,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Fetch `model`, keep its files in the models folder; reports the fraction done."""
    target = models_dir() / model.name
    target.mkdir(parents=True, exist_ok=True)
    data = bytearray()
    own = client is None
    client = client or httpx.AsyncClient(timeout=httpx.Timeout(30, read=120), follow_redirects=True)
    try:
        async with client.stream("GET", model.url) as response:
            response.raise_for_status()
            total = int(response.headers.get("content-length") or 0)
            async for chunk in response.aiter_bytes():
                data += chunk
                if total:
                    on_progress(min(1.0, len(data) / total))
    except httpx.HTTPError as exc:
        raise VoiceError(f"could not download {model.name}: {type(exc).__name__}") from exc
    finally:
        if own:
            await client.aclose()
    await asyncio.to_thread(_unpack, model, bytes(data), target)


async def download_missing(on_progress: Callable[[float], None] = lambda fraction: None) -> None:
    """Fetch whichever of the models is missing; reports the fraction of all of it."""
    needed = missing()
    total = sum(m.size_mb for m in needed) or 1
    done = 0
    for model in needed:

        def progress(fraction: float, model: VoiceModel = model, done: int = done) -> None:
            on_progress((done + fraction * model.size_mb) / total)

        await download(model, progress)
        done += model.size_mb
    on_progress(1.0)


def _unpack(model: VoiceModel, data: bytes, target: Path) -> None:
    if not model.url.endswith(".tar.bz2"):
        (target / model.files[0]).write_bytes(data)
        return
    wanted = set(model.files)
    with tarfile.open(fileobj=io.BytesIO(bz2.decompress(data)), mode="r:") as archive:
        for member in archive.getmembers():
            name = Path(member.name).name
            if member.isfile() and name in wanted:
                source = archive.extractfile(member)
                if source is not None:
                    (target / name).write_bytes(source.read())
    if not installed(model):
        raise VoiceError(f"{model.name}: the download did not hold the expected files")


def samples(pcm: bytes) -> list[float]:
    """16-bit little-endian PCM to floats in [-1, 1]."""
    return [s / 32768 for s in array.array("h", pcm)]


def make_vad() -> Any:
    import sherpa_onnx

    config = sherpa_onnx.VadModelConfig()
    config.silero_vad.model = str(model_path(VAD) / "silero_vad.onnx")
    config.silero_vad.min_silence_duration = END_SILENCE_S
    config.silero_vad.max_speech_duration = MAX_REQUEST_S
    config.sample_rate = RATE
    return sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=MAX_REQUEST_S + 10)


@dataclass(frozen=True, slots=True)
class Burst:
    """One stretch of sound the listener judged, for `arcee-cli voice-watch`."""

    kind: str  # "wake", "stop", "speech" (neither phrase), "noise" (loud, not speech), "refused"
    seconds: float
    loudness: float  # its loudest frame, 0..1
    room: float  # the room's level the gate had learnt
    wake: float  # the wake word model's highest score for "hey Arcee", 0..1
    stop: float  # and for "Arcee stop"
    pcm: bytes = b""
    why: str = ""  # a refused wake: why


def wakes_dir() -> Path:
    return data_dir() / "wakes"


def keep_wake(pcm: bytes, info: dict[str, Any]) -> None:
    """A wake's sound and verdict, kept on this computer for judging the wake word
    (`arcee-cli wake-log`); the oldest go beyond KEPT_WAKES."""
    folder = wakes_dir()
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    with wave.open(str(folder / f"{stamp}.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    with (folder / "wakes.jsonl").open("a") as f:
        f.write(json.dumps({"id": stamp, **info}) + "\n")
    for old in sorted(folder.glob("*.wav"))[:-KEPT_WAKES]:
        old.unlink(missing_ok=True)


class WakeListener:
    """Listens for the wake word for as long as it runs.

    `on_wake()` when it hears "hey Arcee", `on_request(pcm)` with what was said after
    it (b"" when nothing was), `on_stop()` for "Arcee stop", `on_level(loudness)` while
    a request is being heard.
    """

    def __init__(
        self,
        *,
        on_wake: Callable[[], None],
        on_request: Callable[[bytes], None],
        on_stop: Callable[[], None],
        on_level: Callable[[float], None] = lambda loudness: None,
        command: tuple[str, ...] = RECORD_COMMAND,
        on_burst: Callable[[Burst], None] | None = None,
        model: Any = None,
        verifier: Any = None,
    ) -> None:
        # Each stretch of sound judged, with its audio (voice-watch); arceed has none.
        self._on_burst = on_burst
        self._on_wake = on_wake
        self._on_request = on_request
        self._on_stop = on_stop
        self._on_level = on_level
        self._command = command
        self.paused = False  # the mic button records on its own meanwhile
        self.model = model  # wake_model.WakeModel, loaded by run() when not given
        self.verifier = verifier  # voice_match.Verifier, made by reload() when not given
        self.voices: Any = None  # voice_match.Voices: who may wake Arcee
        self.voice_match = False  # only they may (Settings → Voice)
        self.keep = False  # keep each wake's sound (Settings → Voice)
        # Whether music or video is playing, asked when a wake is heard (arceed: MPRIS).
        self.media_playing: Callable[[], Awaitable[bool]] | None = None
        self._hearing = False
        self._drop = False

    def drop(self) -> bool:
        """Throw away the request being heard (Esc, Stop); whether there was one."""
        if self._hearing:
            self._drop = True
        return self._hearing

    def reload(self) -> None:
        """Take up who is enrolled and the voice settings (after enrolling, or a switch)."""
        from arcee import voice_match
        from arcee.settings import load

        settings = load()
        self.voices = voice_match.load()
        self.voice_match = settings.voice_match
        self.keep = settings.keep_wakes
        if self.verifier is None:
            self.verifier = voice_match.Verifier()

    async def run(self) -> None:
        if not installed(VAD):
            raise VoiceError("voice models not downloaded: vad")
        if self.model is None:
            from arcee import wake_model

            if not wake_model.installed():
                raise VoiceError("the wake word model is missing from this installation")
            self.model = await asyncio.to_thread(wake_model.WakeModel)
        self.reload()
        vad = await asyncio.to_thread(make_vad)
        try:
            process = await asyncio.create_subprocess_exec(
                *self._command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
            )
        except FileNotFoundError as exc:
            raise VoiceError("pw-record is missing (PipeWire's tools)") from exc
        assert process.stdout is not None
        try:
            await self._listen(process.stdout, vad)
        finally:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            await process.wait()

    async def _confirm(
        self, recent: list[bytes], score: float, threshold: float
    ) -> tuple[bool, str, str]:
        """Whether a wake the model heard stands: (accepted, why not, who)."""
        if self.media_playing is not None:
            try:
                playing = await asyncio.wait_for(self.media_playing(), 0.5)
            except Exception:
                playing = False
            stricter = threshold + (1 - threshold) * MEDIA_STRICTER
            if playing and score < stricter:
                return False, f"media playing: {score:.2f} under {stricter:.2f}", ""
        if self.voice_match and self.voices and self.verifier is not None and self.verifier.ready:
            voice = samples(b"".join(recent[-VOICE_FRAMES:]))
            try:
                who, close = await asyncio.to_thread(self.verifier.who, voice, self.voices)
            except Exception as exc:  # the model failed: do not wake on an unchecked voice
                log.warning("voice match failed: %s", exc)
                return False, "voice match failed", ""
            if who is None:
                return False, f"not an enrolled voice ({close:.2f})", ""
            return True, "", who
        return True, "", ""

    async def _listen(self, audio: asyncio.StreamReader, vad: Any) -> None:
        import numpy as np

        from arcee.voice import level
        from arcee.wake_model import Detector

        model = self.model
        heads = model.heads
        hey = Detector(heads["hey_arcee"].threshold, heads["hey_arcee"].patience)
        stop = Detector(heads["arcee_stop"].threshold, heads["arcee_stop"].patience)
        hearing: bytearray | None = None  # the request after the wake word
        heard_for = 0.0
        recent: deque[bytes] = deque(maxlen=PRIME_FRAMES)
        spotting = False
        quiet = 0
        # The loudness gate: the VAD sleeps while the room is at its usual level.
        levels: deque[float] = deque(maxlen=GATE_WINDOW_FRAMES)
        floor = 0.0
        awake = False
        calm = 0
        # For voice-watch: each stretch's loudest frame, speech in it and its audio.
        peak, any_speech, sound = 0.0, False, bytearray()
        top_hey = top_stop = 0.0  # this stretch's highest scores
        spoke_until = 0.0  # when the last stretch of speech ended (time.monotonic)
        while True:
            try:
                chunk = await audio.readexactly(FRAME * 2)
            except asyncio.IncompleteReadError:
                return  # the recorder ended (the mic went away)
            if self.paused:
                continue
            if hearing is not None and self._drop:
                hearing, self._hearing, self._drop = None, False, False
                vad.reset()
                continue
            if hearing is not None:
                hearing += chunk
                heard_for += FRAME / RATE
                self._on_level(level(chunk))
                vad.accept_waveform(samples(chunk))
                if not vad.empty():  # a whole utterance has ended
                    pcm = _pcm(vad.front.samples)
                    vad.pop()
                    hearing, self._hearing = None, False
                    self._on_request(pcm)
                elif heard_for >= NO_REQUEST_S and not vad.is_speech_detected():
                    hearing, self._hearing = None, False
                    vad.reset()
                    self._on_request(b"")
                elif heard_for >= MAX_REQUEST_S:
                    vad.flush()
                    pcm = _pcm(vad.front.samples) if not vad.empty() else bytes(hearing)
                    vad.reset()
                    hearing, self._hearing = None, False
                    self._on_request(pcm)
                continue
            # Tier one's own gates. First the room's loudness: the VAD (1.4% of a core)
            # wakes only when a frame is clearly louder than the room's own level (a
            # steady hiss included), and sleeps again after GATE_CALM_FRAMES quiet.
            loudness = level(chunk)
            # The room's level is its quietest moment of the last GATE_WINDOW_FRAMES: a
            # steady hiss or fan sets it; talk, typing or a knock on the laptop cannot.
            levels.append(loudness)
            floor = min(levels)
            if len(levels) < GATE_WINDOW_FRAMES:  # just started: maybe mid-sentence
                floor = min(floor, GATE_FIRST_MAX)
            loud = loudness > max(floor * GATE_RATIO, GATE_MIN)
            recent.append(chunk)
            if self._on_burst is not None and (awake or loud):
                peak = max(peak, loudness)
                if spotting:
                    sound += chunk
            if not awake:
                if not loud:
                    continue
                # It slept only after 2 s with no speech: its state is silence, kept.
                awake, calm, any_speech, peak = True, 0, False, loudness
                for earlier in list(recent)[-PRIME_FRAMES // 3 : -1]:  # "hey" before it was loud
                    vad.accept_waveform(samples(earlier))
            # Then the VAD: the wake word model runs only while someone speaks.
            vad.accept_waveform(samples(chunk))
            while not vad.empty():  # speech before any wake word is not kept
                vad.pop()
            speech = vad.is_speech_detected()
            any_speech = any_speech or speech
            calm = 0 if (speech or spotting or loud) else calm + 1
            if calm > GATE_CALM_FRAMES:
                awake = False
                if not any_speech:
                    self._burst("noise", 0.0, peak, floor, 0.0, 0.0, b"")
            step = np.frombuffer(chunk, np.int16).astype(np.float32)
            if speech:
                quiet = 0
                if not spotting:  # from 2 s back: the model reads that much context
                    spotting = True
                    scores = model.start(
                        np.frombuffer(b"".join(recent), np.int16).astype(np.float32)
                    )
                    again = time.monotonic() - spoke_until < SECOND_CHANCE_PAUSE_S
                    hey.reset(keep_second_chance=again)
                    stop.reset()
                    top_hey = top_stop = 0.0
                    sound = bytearray(b"".join(recent))
                else:
                    scores = model.push(step)
            elif spotting:
                quiet += 1
                scores = model.push(step)
                if quiet > HANGOVER_FRAMES:
                    spotting = False
                    spoke_until = time.monotonic()
                    model.stop()
                    self._near_miss(top_hey, hey.threshold)
                    self._burst(
                        "speech",
                        len(sound) / 2 / RATE,
                        peak,
                        floor,
                        top_hey,
                        top_stop,
                        bytes(sound),
                    )
                    peak = 0.0
                    continue
            else:
                continue
            top_hey, top_stop = (
                max(top_hey, scores["hey_arcee"]),
                max(top_stop, scores["arcee_stop"]),
            )
            if stop.step(scores["arcee_stop"]):
                log.info("“Arcee stop” heard: %.2f (stops at %.2f)", top_stop, stop.threshold)
                self._burst(
                    "stop", len(sound) / 2 / RATE, peak, floor, top_hey, top_stop, bytes(sound)
                )
                peak, sound = 0.0, bytearray()
                self._on_stop()
                continue
            if not hey.step(scores["hey_arcee"]):
                continue
            score = top_hey
            accepted, why, who = await self._confirm(list(recent), score, hey.threshold)
            info = {
                "score": round(score, 3),
                "threshold": hey.threshold,
                "accepted": accepted,
                "why": why,
                "who": who,
            }
            if self.keep:
                with contextlib.suppress(OSError):
                    keep_wake(b"".join(recent), info)
            if not accepted:
                log.info("wake word refused: %.2f (wakes at %.2f): %s", score, hey.threshold, why)
                self._burst(
                    "refused",
                    len(sound) / 2 / RATE,
                    peak,
                    floor,
                    score,
                    top_stop,
                    bytes(sound),
                    why,
                )
                continue
            log.info(
                "wake word heard: %.2f (wakes at %.2f)%s",
                score,
                hey.threshold,
                f", {who}" if who else "",
            )
            self._burst("wake", len(sound) / 2 / RATE, peak, floor, score, top_stop, bytes(sound))
            peak, sound = 0.0, bytearray()
            self._on_wake()
            hearing, heard_for, spotting = bytearray(), 0.0, False
            model.stop()
            self._hearing, self._drop = True, False
            vad.reset()

    def _burst(
        self,
        kind: str,
        seconds: float,
        peak: float,
        room: float,
        wake: float,
        stop: float,
        pcm: bytes,
        why: str = "",
    ) -> None:
        if self._on_burst is not None:
            self._on_burst(Burst(kind, seconds, peak, room, wake, stop, pcm, why))

    @staticmethod
    def _near_miss(top: float, threshold: float) -> None:
        """Speech that came close to the wake word without reaching it: logged, so a
        voice that is missed can be seen (journalctl --user -u arceed)."""
        if threshold * NEAR_MISS <= top < threshold:
            log.info("near miss: %.2f (wakes at %.2f)", top, threshold)


# Enrolling a voice (voice_match) waits this long for each phrase to start.
PHRASE_WAIT_S: Final = 8.0


async def record_phrase(
    on_level: Callable[[float], None] = lambda loudness: None,
    command: tuple[str, ...] = RECORD_COMMAND,
    vad: Any = None,
) -> list[float]:
    """One spoken phrase from the microphone, cut out by the VAD, as samples."""
    from arcee.voice import level

    vad = vad if vad is not None else await asyncio.to_thread(make_vad)
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except FileNotFoundError as exc:
        raise VoiceError("pw-record is missing (PipeWire's tools)") from exc
    assert process.stdout is not None
    waited = 0.0
    try:
        while True:
            try:
                chunk = await process.stdout.readexactly(FRAME * 2)
            except asyncio.IncompleteReadError as exc:
                raise VoiceError("the microphone stopped") from exc
            on_level(level(chunk))
            vad.accept_waveform(samples(chunk))
            if not vad.empty():
                phrase = list(vad.front.samples)
                vad.pop()
                vad.reset()
                return phrase
            waited += FRAME / RATE
            if waited >= PHRASE_WAIT_S and not vad.is_speech_detected():
                raise VoiceError("I did not hear anything")
            if waited >= PHRASE_WAIT_S + MAX_REQUEST_S:
                raise VoiceError("that went on too long")
    finally:
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        await process.wait()


def _pcm(values: Any) -> bytes:
    return array.array("h", (max(-32768, min(32767, int(v * 32767))) for v in values)).tobytes()


async def hold_wake(hold: bool) -> None:
    """Ask arceed to stop hearing the wake word while a voice is enrolled (or to hear it
    again, with who was enrolled). Nothing to do when arceed is not running."""
    from dbus_fast import BusType, Message, MessageFlag
    from dbus_fast.aio import MessageBus
    from dbus_fast.errors import DBusError

    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
    except OSError, DBusError:
        return
    try:
        await bus.call(
            Message(
                destination="me.iteshxt.Arcee.Agent",
                path="/me/iteshxt/Arcee/Agent",
                interface="me.iteshxt.Arcee.Agent",
                member="HoldWake",
                signature="b",
                body=[hold],
                flags=MessageFlag.NO_AUTOSTART,  # not running: nothing to hold
            )
        )
    finally:
        bus.disconnect()
