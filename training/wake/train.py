"""Trains Arcee's wake word heads, "hey Arcee" and "Arcee stop" (decision 0021).

Runs on a free Kaggle T4 (training/wake/kaggle/push.sh); `SMOKE=1` runs a tiny version
anywhere to check the pipeline. Every source is permissively licensed, so the heads
carry no restriction:

- Positives and near misses: Piper's LibriTTS-R generator (CC BY 4.0 data), thousands
  of voices mixed from its 904 speakers, at several speeds; and Indian English voices
  from AI4Bharat's Indic Parler-TTS (Apache 2.0: 17 of its 21 named English speakers
  and voices described as Indian), each clip checked by Whisper to say the phrase.
- Negatives: LibriSpeech (read speech), AMI's distant-microphone meetings (people
  talking in a room), FLEURS Hindi, English and seven more Indian languages, MUSAN
  music and noise, synthetic crowds (several talkers at once) and synthetic humming.
  All CC BY 4.0, or made here.
- Measured, never trained on: openWakeWord's 11-hour validation set (CC BY-NC-SA:
  dinner parties, conversations, music), LibriSpeech test, AMI's validation meetings,
  Svarah (AI4Bharat's benchmark of Indian-accented English, 117 speakers), and Indian
  English "hey Arcee"s by four Indic Parler speakers kept out of training.

The features are the listener's own (features_torch.py = arcee/wake_model.py), so a
head trained here scores the same numbers it will see. Output (OUT): hey_arcee.npz,
arcee_stop.npz (what arcee/data/wake holds), report.json and train.log.
"""

import hashlib
import http.client
import io
import json
import math
import os
import random
import re
import shutil
import sys
import tarfile
import time
import urllib.request
import zlib
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from features_torch import FEATURES, STEP, WakeFeatures  # noqa: E402
from phrases import ARCEE_STOP, HEY_ARCEE, NEAR_ARCEE_STOP, NEAR_HEY_ARCEE  # noqa: E402

SMOKE = os.environ.get("SMOKE") == "1"
WORK = Path(os.environ.get("WAKE_WORK", "/tmp/wake"))
OUT = Path(os.environ.get("WAKE_OUT", "/kaggle/working"))
WEIGHTS = Path(os.environ.get("WAKE_FEATURES", HERE / "features.npz"))
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
SR = 16000
SEED = 1234

SIZES = {
    "per_positive": 2600,  # clips per positive spelling
    "per_near": 70,  # clips per near-miss phrase
    "val_positive": 300,  # held-out clips per positive spelling
    "augment": 3,  # augmented copies of each positive
    "libri_hours": 70.0,
    "fleurs_hours": 10.0,  # per language
    "musan_hours": 40.0,
    "ami_shards": 6,
    "crowd_hours": 12.0,
    "hum_hours": 6.0,
    "steps": 14000,
    "indian_positive": 520,  # Indian voices per positive spelling (before Whisper's check)
    "indian_val": 80,  # held-out Indian speakers, per positive spelling
    "indian_near": 10,  # Indian voices per near-miss phrase
    "indian_augment": 6,
    "indian_share": 0.35,  # of each batch's positives
    "fleurs_indian_hours": 2.0,  # per language, the seven besides Hindi
}
if SMOKE:
    SIZES = {
        "per_positive": 6,
        "per_near": 1,
        "val_positive": 2,
        "augment": 2,
        "libri_hours": 0.0,
        "fleurs_hours": 0.0,
        "musan_hours": 0.0,
        "ami_shards": 0,
        "crowd_hours": 0.05,
        "hum_hours": 0.05,
        "steps": 60,
        "indian_positive": 2,
        "indian_val": 1,
        "indian_near": 0,
        "indian_augment": 2,
        "indian_share": 0.35,
        "fleurs_indian_hours": 0.0,
    }

GENERATOR = "https://github.com/rhasspy/piper-sample-generator/releases/download/v2.0.0/en_US-libritts_r-medium.pt"
LIBRI = "https://www.openslr.org/resources/12/{}.tar.gz"
MUSAN = "https://www.openslr.org/resources/17/musan.tar.gz"
FLEURS = "https://huggingface.co/datasets/google/fleurs/resolve/main/data/{}/audio/{}.tar.gz"
AMI = (
    "https://huggingface.co/datasets/edinburghcstr/ami/resolve/main/sdm/{}-{:05d}-of-{:05d}.parquet"
)
INDIC = Path(os.environ.get("WAKE_INDIC", ""))  # Indic Parler-TTS's files
INDIC_TREE = "https://huggingface.co/api/models/ai4bharat/indic-parler-tts/tree/main"
SVARAH = Path(os.environ.get("WAKE_SVARAH", ""))  # Svarah as one parquet file
FLEURS_INDIAN = ("pa_in", "ta_in", "bn_in", "mr_in", "te_in", "gu_in", "ml_in")
OWW_VAL = "https://huggingface.co/datasets/davidscripka/openwakeword_features/resolve/main/validation_set_features.npy"

LOG = None
T0 = time.time()


def log(event: str, **info: object) -> None:
    line = json.dumps({"t": round(time.time() - T0), "event": event, **info})
    print(line, flush=True)
    if LOG is not None:
        LOG.write(line + "\n")
        LOG.flush()


# --- audio sources ---------------------------------------------------------------------------


def _open(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "arcee-wake-training"})
    return urllib.request.urlopen(request, timeout=120)


def _decode(data: bytes) -> np.ndarray | None:
    import soundfile as sf

    try:
        audio, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
    except Exception:
        return None
    audio = audio.mean(axis=1)
    if sr != SR:
        audio = _resample(audio, sr)
    return audio


def _resample(audio: np.ndarray, sr: int) -> np.ndarray:
    from fractions import Fraction

    from scipy.signal import resample_poly

    ratio = Fraction(SR, sr).limit_denominator(1000)
    return resample_poly(audio, ratio.numerator, ratio.denominator).astype(np.float32)


# What a dropped or stalled download raises, part way through a stream.
NET_ERRORS = (OSError, EOFError, tarfile.TarError, http.client.HTTPException, zlib.error)


def _retry_wait(url: str, attempt: int, error: Exception, at: int = 0) -> None:
    if attempt >= 5:
        raise SystemExit(f"{url}: the download kept failing ({error!r})")
    log("download_retry", url=url, attempt=attempt + 1, error=repr(error)[:200], at=at)
    time.sleep(30 * (attempt + 1))


def download(url: str, path: Path) -> None:
    """A file from the web to `path` (if not there yet), whole or not at all, retried."""
    for attempt in range(6):
        if path.exists():
            return
        try:
            part = path.with_name(path.name + ".part")
            with _open(url) as r, open(part, "wb") as f:
                while chunk := r.read(1 << 22):
                    f.write(chunk)
            part.rename(path)
        except NET_ERRORS as e:
            _retry_wait(url, attempt, e)


def tar_audio(
    url: str,
    hours: float,
    wanted: tuple[str, ...] = (".flac", ".wav"),
    parts: dict[str, float] | None = None,
) -> Iterator[np.ndarray]:
    """Clips from a .tar.gz on the web, streamed (nothing kept on disk), until `hours`;
    with `parts`, only members under those folders, each up to its own hours. A
    dropped or stalled download is opened again and read on from the member it
    stopped at (a gzip stream cannot be resumed in the middle: the start is read
    again and skipped)."""
    total = 0.0
    got = dict.fromkeys(parts or {}, 0.0)
    done = 0  # members dealt with, across attempts
    for attempt in range(6):
        try:
            with _open(url) as response, tarfile.open(fileobj=response, mode="r|gz") as archive:
                for i, member in enumerate(archive):
                    if i < done:
                        continue
                    if not member.isfile() or not member.name.endswith(wanted):
                        done = i + 1
                        continue
                    part = next((p for p in got if f"/{p}/" in member.name), None) if parts else ""
                    if part is None or (parts and got[part] >= parts[part]):
                        if parts and all(got[p] >= parts[p] for p in got):
                            return
                        done = i + 1
                        continue
                    f = archive.extractfile(member)
                    audio = _decode(f.read()) if f else None
                    done = i + 1
                    if audio is None or len(audio) < SR // 2:
                        continue
                    yield audio
                    seconds = len(audio) / SR / 3600
                    total += seconds
                    if parts and part:
                        got[part] += seconds
                    if total >= hours:
                        return
            return
        except NET_ERRORS as e:
            _retry_wait(url, attempt, e, done)


def ami_audio(split: str, shards: list[int], of: int) -> Iterator[np.ndarray]:
    import pyarrow.parquet as pq

    for shard in shards:
        path = WORK / f"ami-{split}-{shard}.parquet"
        download(AMI.format(split, shard, of), path)
        table = pq.read_table(path, columns=["audio"])
        for row in table.column("audio").to_pylist():
            audio = _decode(row["bytes"]) if row and row.get("bytes") else None
            if audio is not None:
                yield audio
        path.unlink()


def hum(seconds: float, rng: np.random.Generator) -> np.ndarray:
    """Humming or la-la singing: a melody of notes on a voiced source, shaped like a
    nasal "mmm" or an open vowel. The wake word must not wake for it."""
    n = int(seconds * SR)
    t = np.arange(n) / SR
    out = np.zeros(n, np.float32)
    base = rng.uniform(85, 260)
    nasal = rng.random() < 0.6
    pos = 0
    while pos < n:
        dur = int(rng.uniform(0.15, 0.7) * SR)
        f0 = base * 2 ** (rng.integers(-5, 8) / 12)
        seg = slice(pos, min(n, pos + dur))
        tt = t[seg] - t[pos]
        vib = 1 + 0.015 * np.sin(2 * math.pi * rng.uniform(4, 6.5) * tt)
        phase = 2 * math.pi * np.cumsum(f0 * vib) / SR
        tone = np.zeros(len(tt))
        for h in range(1, int(4000 / f0)):
            f = f0 * h
            formant = (
                3 * math.exp(-(((f - 250) / 120) ** 2))
                if nasal
                else (
                    2 * math.exp(-(((f - 700) / 150) ** 2))
                    + 1.5 * math.exp(-(((f - 1200) / 200) ** 2))
                )
            )
            tone += (h**-1.3) * (1 + formant) * np.sin(h * phase)
        env = np.minimum(1, np.minimum(tt / 0.03, (tt[-1] - tt) / 0.06 + 1e-3))
        out[seg] = (tone * env).astype(np.float32)
        pos += dur + int(rng.uniform(0, 0.25) * SR)
    out += rng.standard_normal(n).astype(np.float32) * 0.003  # breath
    return out / (np.abs(out).max() + 1e-6) * rng.uniform(0.1, 0.8)


def crowd(pool: list[np.ndarray], seconds: float, rng: np.random.Generator) -> np.ndarray:
    """Several people talking at once (2-6), at different levels: a crowded room."""
    n = int(seconds * SR)
    out = np.zeros(n, np.float32)
    for _ in range(int(rng.integers(2, 7))):
        talk = np.concatenate([pool[int(i)] for i in rng.integers(0, len(pool), 8)])
        start = int(rng.integers(0, max(1, len(talk) - n)))
        part = talk[start : start + n]
        out[: len(part)] += part * rng.uniform(0.2, 1.0)
    return out / (np.abs(out).max() + 1e-6) * rng.uniform(0.2, 0.9)


# --- text to speech ------------------------------------------------------------------------


PSG = Path(os.environ.get("WAKE_PSG", WORK / "psg"))  # piper-sample-generator's repository
_VOICE: dict[str, object] = {}


def _generator() -> tuple[object, dict[str, object]]:
    """Piper's LibriTTS-R generator, loaded once (its repository on sys.path)."""
    if not _VOICE:
        if str(PSG) not in sys.path:
            sys.path.insert(0, str(PSG))
        model = WORK / "en_US-libritts_r-medium.pt"
        download(GENERATOR, model)
        net = torch.load(model, weights_only=False).eval().to(DEVICE)
        config = json.loads((PSG / "models" / "en_US-libritts_r-medium.pt.json").read_text())
        _VOICE.update(net=net, config=config)
    return _VOICE["net"], _VOICE["config"]  # type: ignore[return-value]


def tts(texts: list[str], per_text: int, folder: Path, seed: int) -> list[np.ndarray]:
    """Each text said by `per_text` voices, each a random blend of two of LibriTTS-R's
    speakers at a random speed and liveliness; at 16 kHz, silence trimmed. Kept in
    `folder` (an .npz) so a rerun does not make them again."""
    cache = folder.with_suffix(".npz")
    if cache.exists():
        with np.load(cache, allow_pickle=True) as data:
            return list(data["clips"])
    net, config = _generator()  # puts the generator's repository on sys.path first
    from piper_sample_generator.__main__ import audio_float_to_int16, generate_audio, get_phonemes

    voice, sr = config["espeak"]["voice"], int(config["audio"]["sample_rate"])  # type: ignore[index]
    speakers = min(850, int(config["num_speakers"]))  # type: ignore[arg-type]
    rng = np.random.default_rng(seed)
    order = [t for t in texts for _ in range(per_text)]
    rng.shuffle(order)
    batch = 48 if DEVICE == "cuda" else 4
    clips: list[np.ndarray] = []
    for i in range(0, len(order), batch):
        chunk = order[i : i + batch]
        ids = [get_phonemes(voice, config, t, False, False) for t in chunk]
        longest = max(len(x) for x in ids)
        ids = [x + [1] * (longest - len(x)) for x in ids]
        s1 = torch.from_numpy(rng.integers(0, speakers, len(chunk)))
        s2 = torch.from_numpy(rng.integers(0, speakers, len(chunk)))
        with torch.no_grad():
            audio, samples = generate_audio(
                net,
                s1,
                s2,
                ids,
                float(rng.choice([0.15, 0.3, 0.5, 0.7, 0.85])),
                float(rng.choice([0.55, 0.667, 0.75, 0.85])),
                float(rng.choice([0.7, 0.8, 0.9])),
                float(rng.choice([0.8, 0.9, 1.0, 1.1, 1.2, 1.35])),
                None,
            )
        for k in range(audio.shape[0]):
            last = int(samples[k].flatten().sum().item())
            wav = audio_float_to_int16(audio[k : k + 1, :, : last + 1].cpu().numpy()).flatten()
            clip = _resample(wav.astype(np.float32) / 32768, sr)
            if (trimmed := trim(clip)) is not None:
                clips.append(trimmed.astype(np.float16))
    cache.parent.mkdir(parents=True, exist_ok=True)
    np.savez(cache, clips=np.array(clips, dtype=object))
    return clips


def trim(audio: np.ndarray) -> np.ndarray | None:
    """The clip without its leading and trailing silence (10 ms frames under -40 dB)."""
    frame = 160
    n = len(audio) // frame
    if n < 5:
        return None
    rms = np.sqrt((audio[: n * frame].reshape(n, frame) ** 2).mean(axis=1) + 1e-10)
    loud = np.nonzero(rms > rms.max() * 0.01)[0]
    if not len(loud):
        return None
    return audio[loud[0] * frame : (loud[-1] + 1) * frame].astype(np.float32)


# --- Indian English voices ------------------------------------------------------------------

ENGLISH_SPEAKERS = (
    "Thoma", "Mary", "Swapna", "Dinesh", "Meera", "Jatin", "Aakash", "Sneha", "Kabir",
    "Tisha", "Chingkhei", "Thoiba", "Priya", "Ravi", "Nisha", "Kavya", "Raghav",
)  # fmt: skip
HELD_OUT_SPEAKERS = ("Tarun", "Gauri", "Riya", "Vikas")  # only in validation
# Indic Parler reads text, not phonemes: spellings it says as "aar-see".
INDIAN_HEY = ["Hey RC!", "Hey RC.", "Hey, R C.", "Hey Arsee.", "Hey Aarsee!"]
INDIAN_STOP = ["RC, stop!", "RC stop.", "Arsee, stop.", "R C, stop!"]
_NAME = r"(a{0,2}r\s?[cs]{1,2}(ee|ie|i|y|e)?|r\s?c|r\s?see?)"
SAYS_HEY = re.compile(rf"^hey\s*{_NAME}$")
SAYS_STOP = re.compile(rf"^{_NAME}\s*stop(ped)?$")


def verify_indic(folder: Path) -> None:
    """The Indic Parler-TTS files (a Kaggle copy) against AI4Bharat's on Hugging Face.

    Every file must be there at the official size and the configuration byte for byte;
    another file whose hash differs is only logged: the copy (July 2025) predates
    AI4Bharat's update of October 2026, whose older revisions are behind a login. The
    files are data (safetensors runs no code), every clip made is checked by Whisper
    before use, and the heads are measured independently."""
    with _open(INDIC_TREE) as r:
        tree = json.loads(r.read())
    differ = []
    for entry in tree:
        name = entry["path"]
        if name in (".gitattributes", "README.md"):
            continue
        local = folder / name
        if not local.is_file() or local.stat().st_size != entry["size"]:
            raise SystemExit(f"Indic Parler-TTS: {name} is missing or not AI4Bharat's size")
        if (entry.get("lfs") or {}).get("oid"):
            digest = hashlib.sha256()
            with open(local, "rb") as f:
                while chunk := f.read(1 << 24):
                    digest.update(chunk)
            ok = digest.hexdigest() == entry["lfs"]["oid"]
        else:
            data = local.read_bytes()
            ok = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == entry["oid"]
        if not ok:
            differ.append(name)
    if any(name.startswith(("config", "generation_config")) for name in differ):
        raise SystemExit(f"Indic Parler-TTS: its configuration is not AI4Bharat's: {differ}")
    log("indic_verified", files=len(tree) - 2, differ_from_current=differ)


_INDIC: dict[str, object] = {}


def _indic() -> dict[str, object]:
    if not _INDIC:
        from parler_tts import ParlerTTSForConditionalGeneration
        from transformers import AutoTokenizer, pipeline

        verify_indic(INDIC)
        model = ParlerTTSForConditionalGeneration.from_pretrained(INDIC).to(DEVICE).eval()
        _INDIC.update(
            model=model,
            prompt=AutoTokenizer.from_pretrained(INDIC),
            description=AutoTokenizer.from_pretrained(model.config.text_encoder._name_or_path),
            whisper=pipeline(
                "automatic-speech-recognition",
                "openai/whisper-small.en",
                device=0 if DEVICE == "cuda" else -1,
            ),
            sr=int(model.config.sampling_rate),
        )
    return _INDIC


def _description(rng: np.random.Generator, speakers: tuple[str, ...], anonymous: float) -> str:
    expr = rng.choice(["slightly expressive and animated", "monotone", "expressive", "calm"])
    pace = rng.choice(
        ["a moderate speed", "a slightly fast pace", "a slightly slow pace", "a fast pace"]
    )
    pitch = rng.choice(["moderate", "slightly low", "slightly high", "low", "high"])
    room = rng.choice(
        [
            "very clear and close up",
            "clear, with almost no background noise",
            "slightly noisy",
            "slightly distant-sounding",
            "of very high quality",
        ]
    )
    if rng.random() < anonymous:
        who = rng.choice(
            ["male", "female", "young male", "young female", "older male", "older female"]
        )
        return (
            f"A {who} speaker with an Indian accent speaks in a {expr} way at {pace} "
            f"with a {pitch} pitch. The recording is {room}."
        )
    name = rng.choice(speakers)
    return f"{name}'s voice is {expr}, at {pace} with a {pitch} pitch. The recording is {room}."


def _normal(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", text.lower().replace("-", " "))).strip()


def indian(
    texts: list[str],
    per_text: int,
    folder: Path,
    seed: int,
    speakers: tuple[str, ...],
    says: re.Pattern[str] | None,
    anonymous: float = 0.35,
) -> list[np.ndarray]:
    """Each text said by `per_text` Indian English voices (Indic Parler-TTS). With
    `says`, only the clips Whisper hears as the phrase are kept (Parler sometimes
    mumbles, cuts off or says another word); without, the clips Whisper hears as
    either phrase are dropped (a near miss that came out as the wake word)."""
    cache = folder.with_suffix(".npz")
    if cache.exists():
        with np.load(cache, allow_pickle=True) as data:
            return list(data["clips"])
    if per_text <= 0:
        return []
    tts = _indic()
    model, sr = tts["model"], int(tts["sr"])  # type: ignore[arg-type]
    rng = np.random.default_rng(seed)
    order = [t for t in texts for _ in range(per_text)]
    rng.shuffle(order)
    batch = 24 if DEVICE == "cuda" else 2
    clips: list[np.ndarray] = []
    heard: dict[str, int] = {}
    for i in range(0, len(order), batch):
        chunk = order[i : i + batch]
        descriptions = [_description(rng, speakers, anonymous) for _ in chunk]
        d = tts["description"](descriptions, return_tensors="pt", padding=True).to(DEVICE)  # type: ignore[operator]
        q = tts["prompt"](chunk, return_tensors="pt", padding=True).to(DEVICE)  # type: ignore[operator]
        with torch.no_grad():
            out = model.generate(  # type: ignore[attr-defined]
                input_ids=d.input_ids,
                attention_mask=d.attention_mask,
                prompt_input_ids=q.input_ids,
                prompt_attention_mask=q.attention_mask,
                do_sample=True,
                return_dict_in_generate=True,
                max_new_tokens=430,  # 5 s: a runaway generation is cut off
            )
        made = []
        for k in range(len(chunk)):
            n = int(out.audios_length[k])
            wav = out.sequences[k, :n].float().cpu().numpy()
            clip = _resample(wav, sr)
            made.append(trim(clip) if len(clip) > SR // 4 else None)
        good = [(k, c) for k, c in enumerate(made) if c is not None and len(c) < 4 * SR]
        if not good:
            continue
        texts_heard = tts["whisper"](  # type: ignore[operator]
            [{"raw": c, "sampling_rate": SR} for _, c in good], batch_size=len(good)
        )
        for (_k, clip), result in zip(good, texts_heard, strict=True):
            said = _normal(result["text"])
            positive = bool(SAYS_HEY.match(said) or SAYS_STOP.match(said))
            keep = bool(says.match(said)) if says is not None else not positive
            heard[said] = heard.get(said, 0) + 1
            if keep:
                clips.append(clip.astype(np.float16))
        if i == 0 or (i // batch) % 20 == 0:
            log("indian_progress", folder=folder.name, made=i + len(chunk), kept=len(clips))
    common = sorted(heard.items(), key=lambda kv: -kv[1])[:25]
    log("indian_voices", folder=folder.name, made=len(order), kept=len(clips), heard=common)
    cache.parent.mkdir(parents=True, exist_ok=True)
    np.savez(cache, clips=np.array(clips, dtype=object))
    return clips


def svarah_audio() -> Iterator[np.ndarray]:
    import pyarrow.parquet as pq

    parquet = pq.ParquetFile(SVARAH)
    names = parquet.schema_arrow.names
    column = next(n for n in names if n in ("audio_filepath", "audio"))
    for batch in parquet.iter_batches(batch_size=64, columns=[column]):
        for row in batch.column(0).to_pylist():
            data = row.get("bytes") if isinstance(row, dict) else row
            audio = _decode(data) if data else None
            if audio is not None:
                yield audio


# --- features -------------------------------------------------------------------------------


class Negatives:
    """Long runs of embeddings from audio that holds neither phrase, by source."""

    def __init__(self, model: WakeFeatures) -> None:
        self.model = model
        self.runs: dict[str, list[torch.Tensor]] = {}
        self.audio: dict[str, list[np.ndarray]] = {}  # a little raw audio, for backgrounds

    def add(self, source: str, clips: Iterator[np.ndarray], keep_audio: float = 0.0) -> None:
        segment: list[np.ndarray] = []
        length = 0
        kept = 0.0
        for audio in clips:
            segment.append(audio)
            length += len(audio)
            if keep_audio and kept < keep_audio:
                self.audio.setdefault(source, []).append(audio.astype(np.float32))
                kept += len(audio) / SR / 3600
            if length >= 60 * SR:
                self._embed(source, np.concatenate(segment))
                segment, length = [], 0
        if segment:
            self._embed(source, np.concatenate(segment))
        log("negatives", source=source, hours=round(self.hours(source), 2))

    def _embed(self, source: str, audio: np.ndarray) -> None:
        audio = audio / (np.abs(audio).max() + 1e-6) * random.uniform(0.05, 0.9) * 32767
        x = torch.from_numpy(audio.astype(np.float32))[None].to(DEVICE)
        e = self.model.embeddings(x)[0].half().cpu()
        if len(e) >= FEATURES:
            self.runs.setdefault(source, []).append(e)

    def hours(self, source: str | None = None) -> float:
        runs = [r for s, rs in self.runs.items() if source in (None, s) for r in rs]
        return sum(len(r) for r in runs) * 0.08 / 3600

    def flat(self, sources: list[str] | None = None) -> tuple[torch.Tensor, torch.Tensor]:
        """All runs end to end and the indices where a 16-embedding window ends."""
        runs = [r for s, rs in self.runs.items() if sources is None or s in sources for r in rs]
        seq = torch.cat(runs)
        ends, offset = [], 0
        for r in runs:
            ends.append(torch.arange(offset + FEATURES - 1, offset + len(r)))
            offset += len(r)
        return seq, torch.cat(ends)


def windows(seq: torch.Tensor, ends: torch.Tensor) -> torch.Tensor:
    idx = ends[:, None] - torch.arange(FEATURES - 1, -1, -1)[None]
    return seq[idx]


def rir(rng: np.random.Generator) -> torch.Tensor:
    rt60 = rng.uniform(0.15, 0.9)
    n = int(min(rt60, 0.6) * SR)
    t = np.arange(n) / SR
    h = rng.standard_normal(n) * np.exp(-6.9 * t / rt60)
    h[0] = rng.uniform(0.7, 4)  # the direct sound: from far across the room to close
    return torch.from_numpy((h / np.sqrt((h**2).sum())).astype(np.float32))


CANVAS = 36  # steps (2.88 s): heads for steps 24..35


def placed(
    model: WakeFeatures,
    clips: list[np.ndarray],
    backgrounds: list[np.ndarray],
    positive: bool,
    seed: int,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Each clip placed in a 2.88 s scene (a room's echo, noise, music, talk or humming
    behind it, at some level) and the windows a head reads there, with their labels: 1
    just after the phrase ends (when `positive`), 0 while only part of it has been
    said or for a near miss, and -1 (unused) in between."""
    rng = np.random.default_rng(seed)
    n = CANVAS * STEP
    feats, labels = [], []
    batch_audio, batch_meta = [], []

    def flush() -> None:
        x = torch.from_numpy(np.stack(batch_audio)).to(DEVICE)
        h = model.heads_input(x).half().cpu()  # B, 12, 16, 96
        for (start, end), f in zip(batch_meta, h, strict=True):
            lab = torch.full((f.shape[0],), -1.0)
            for k in range(f.shape[0]):
                e = (24 + k + 1) * STEP / SR
                if not positive:
                    lab[k] = 0.0
                elif 0.0 <= e - end <= 0.32:
                    lab[k] = 1.0
                elif e - end < -0.24 and e > start + 0.1:
                    lab[k] = 0.0
            feats.append(f)
            labels.append(lab)
        batch_audio.clear()
        batch_meta.clear()

    for clip in clips:
        clip = clip.astype(np.float32)
        speed = rng.choice([0.9, 0.95, 1.0, 1.0, 1.05, 1.1])
        if speed != 1.0:
            clip = _resample(clip, int(SR * speed))
        if len(clip) > n - 6 * STEP:
            continue
        if rng.random() < 0.7:  # w1 heard only 32% of "hey Arcee"s in an echoing room
            from scipy.signal import fftconvolve

            clip = fftconvolve(clip, rir(rng).numpy())[: len(clip) + SR // 4].astype(np.float32)
        clip = clip / (np.abs(clip).max() + 1e-6)
        # The phrase ends somewhere the heads of steps 26..35 can see it end.
        end_step = int(rng.integers(26, CANVAS))
        end = (end_step + 1) * STEP / SR - rng.uniform(0.0, 0.32)
        start = end - len(clip) / SR
        if start < 0.05:
            start, end = 0.05, 0.05 + len(clip) / SR
        scene = np.zeros(n, np.float32)
        a = int(start * SR)
        scene[a : a + len(clip)] = clip[: n - a]
        level = 10 ** (rng.uniform(-30, -1) / 20)
        scene *= level
        if backgrounds and rng.random() > 0.15:
            bg = backgrounds[int(rng.integers(0, len(backgrounds)))]
            if len(bg) < n:
                bg = np.tile(bg, n // len(bg) + 1)
            off = int(rng.integers(0, len(bg) - n + 1))
            bg = bg[off : off + n]
            snr = rng.uniform(-2, 25)
            sp = (scene**2).mean() + 1e-12
            bp = (bg**2).mean() + 1e-12
            scene = scene + bg * np.sqrt(sp / bp / 10 ** (snr / 10))
        scene += rng.standard_normal(n).astype(np.float32) * 10 ** (rng.uniform(-75, -45) / 20)
        batch_audio.append((np.clip(scene, -1, 1) * 32767).astype(np.float32))
        batch_meta.append((start, end))
        if len(batch_audio) == 256:
            flush()
    if batch_audio:
        flush()
    if not feats:  # every clip too long for the scene
        return torch.empty(0, FEATURES, 96), torch.empty(0)
    f = torch.cat(feats)  # n_clips * 12, 16, 96
    lab = torch.cat(labels)
    keep = lab >= 0
    return f[keep], lab[keep]


# --- the head -------------------------------------------------------------------------------


class Head(torch.nn.Module):
    """openWakeWord's DNN head: 16 x 96 -> 64 -> 64 -> 1, layer-normed."""

    def __init__(self, width: int = 64) -> None:
        super().__init__()
        self.l0 = torch.nn.Linear(FEATURES * 96, width)
        self.n0 = torch.nn.LayerNorm(width)
        self.l1 = torch.nn.Linear(width, width)
        self.n1 = torch.nn.LayerNorm(width)
        self.l2 = torch.nn.Linear(width, 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = x.flatten(1).float()
        x = F.relu(self.n0(self.l0(x)))
        x = F.relu(self.n1(self.l1(x)))
        return self.l2(x)[:, 0]

    def export(self, path: Path, meta: dict[str, object]) -> None:
        arrays = {
            "w0": self.l0.weight.T,
            "b0": self.l0.bias,
            "g0": self.n0.weight,
            "beta0": self.n0.bias,
            "w1": self.l1.weight.T,
            "b1": self.l1.bias,
            "g1": self.n1.weight,
            "beta1": self.n1.bias,
            "w2": self.l2.weight.T,
            "b2": self.l2.bias,
        }
        np.savez(
            path,
            **{k: v.detach().float().cpu().numpy() for k, v in arrays.items()},
            meta=np.array(json.dumps(meta)),
        )


@torch.no_grad()
def scores(head: Head, x: torch.Tensor, batch: int = 16384) -> torch.Tensor:
    head.eval()
    out = [torch.sigmoid(head(x[i : i + batch].to(DEVICE))).cpu() for i in range(0, len(x), batch)]
    head.train()
    return torch.cat(out) if out else torch.zeros(0)


@torch.no_grad()
def run_scores(head: Head, seq: torch.Tensor, ends: torch.Tensor, batch: int = 16384) -> np.ndarray:
    """Scores along a run of embeddings, one per step, windows made as needed."""
    head.eval()
    out = [
        torch.sigmoid(head(windows(seq, ends[i : i + batch]).to(DEVICE))).cpu()
        for i in range(0, len(ends), batch)
    ]
    head.train()
    return torch.cat(out).numpy() if out else np.zeros(0)


def activations(s: np.ndarray, threshold: float, patience: int, cooldown: int = 25) -> int:
    """How many times a detector with these settings fires on consecutive steps."""
    above = s >= threshold
    if patience > 1:
        ok = above.copy()
        for k in range(1, patience):
            ok[k:] &= above[:-k]
            ok[:k] = False
        above = ok
    fired, last = 0, -(10**9)
    for t in np.flatnonzero(above):
        if t - last > cooldown:
            fired, last = fired + 1, t
    return fired


PositiveSets = dict[str, tuple[torch.Tensor, torch.Tensor]]  # name: (windows, clip of each)


def evaluate(
    head: Head,
    val_runs: dict[str, tuple[torch.Tensor, torch.Tensor]],
    pos_sets: PositiveSets,
    patience: int,
    target_fah: float,
) -> dict[str, object]:
    """False wakes an hour on each held-out negative set, and the share of held-out
    positives heard (each set's, and their mean), at the lowest threshold whose false
    wakes stay under target."""
    run_scores = {k: run_scores_of(head, v) for k, v in val_runs.items()}
    hours = {k: len(v) * 0.08 / 3600 for k, v in run_scores.items()}
    total = sum(hours.values())
    sets = {k: (scores(head, x).numpy(), c.numpy()) for k, (x, c) in pos_sets.items()}

    def fah(threshold: float) -> tuple[float, dict[str, int]]:
        fa = {k: activations(v, threshold, patience) for k, v in run_scores.items()}
        return sum(fa.values()) / total, fa

    def recall_of(pos: np.ndarray, clips: np.ndarray, threshold: float) -> float:
        above = pos >= threshold
        if patience > 1:
            above = above[1:] & above[:-1] & (clips[1:] == clips[:-1])
            heard = np.unique(clips[1:][above])
        else:
            heard = np.unique(clips[above])
        return len(heard) / max(1, len(np.unique(clips)))

    def by_set(threshold: float) -> dict[str, float]:
        return {k: round(recall_of(p, c, threshold), 4) for k, (p, c) in sets.items()}

    def recall(threshold: float) -> float:
        return float(np.mean(list(by_set(threshold).values())))

    lo, hi = 0.05, 0.999  # false wakes fall as the threshold rises: find the lowest under target
    if fah(hi)[0] > target_fah:
        lo = hi
    else:
        for _ in range(14):
            mid = (lo + hi) / 2
            if fah(mid)[0] <= target_fah:
                hi = mid
            else:
                lo = mid
    threshold = math.ceil(hi * 1e4) / 1e4  # never below the threshold that met the target
    rate, fa = fah(threshold)
    return {
        "threshold": threshold,
        "recall": round(recall(threshold), 4),
        "recall_by_set": by_set(threshold),
        "fa_per_hour": round(rate, 3),
        "fa_per_hour_by_set": {k: round(v / hours[k], 3) for k, v in fa.items()},
        "recall_at_0.5": round(recall(0.5), 4),
        "recall_by_set_at_0.5": by_set(0.5),
        "fa_per_hour_at_0.5": round(fah(0.5)[0], 3),
        "val_hours": {k: round(v, 2) for k, v in hours.items()},
    }


def run_scores_of(head: Head, run: tuple[torch.Tensor, torch.Tensor]) -> np.ndarray:
    return run_scores(head, run[0], run[1])


def train_head(
    name: str,
    pos: torch.Tensor,
    near: torch.Tensor,
    neg_seq: torch.Tensor,
    neg_ends: torch.Tensor,
    val_runs: dict[str, tuple[torch.Tensor, torch.Tensor]],
    pos_sets: PositiveSets,
    pos_weight: torch.Tensor,
) -> tuple[Head, dict[str, object]]:
    """`pos_weight`: how often each positive window is drawn (Indian voices are fewer,
    and drawn more often)."""
    torch.manual_seed(SEED)
    head = Head().to(DEVICE)
    steps = SIZES["steps"]
    opt = torch.optim.AdamW(head.parameters(), lr=1e-3, weight_decay=1e-2)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=2e-3, total_steps=steps, pct_start=0.1)
    seq = neg_seq.to(DEVICE)
    ends = neg_ends.to(DEVICE)
    pos_d, near_d = pos.to(DEVICE), near.to(DEVICE)
    draw = pos_weight.float().to(DEVICE)
    offs = torch.arange(FEATURES - 1, -1, -1, device=DEVICE)
    best: tuple[float, dict[str, object], dict[str, torch.Tensor]] | None = None
    patience = 2
    for step in range(1, steps + 1):
        p = pos_d[torch.multinomial(draw, 512, replacement=True)]
        q = near_d[torch.randint(0, len(near_d), (512,), device=DEVICE)]
        pick = ends[torch.randint(0, len(ends), (8192,), device=DEVICE)]
        pool = seq[pick[:, None] - offs[None]]
        with torch.no_grad():  # hard negatives: the ones the head likes most
            head.eval()
            hard = head(pool).topk(1536).indices
            head.train()
        r = torch.cat([pool[hard], pool[:512]])
        x = torch.cat([p, q, r])
        y = torch.cat([torch.ones(len(p)), torch.zeros(len(q) + len(r))]).to(DEVICE)
        neg_weight = 1 + 19 * min(1.0, step / (0.6 * steps))
        w = torch.cat([torch.ones(len(p)), torch.full((len(q) + len(r),), neg_weight)]).to(DEVICE)
        loss = (
            F.binary_cross_entropy_with_logits(head(x), y, reduction="none") * w
        ).sum() / w.sum()
        opt.zero_grad()
        loss.backward()
        opt.step()
        sched.step()
        if step % max(1, steps // 14) == 0 or step == steps:
            metrics = evaluate(head, val_runs, pos_sets, patience, target_fah=0.1)
            recall = float(metrics.get("recall", 0.0))  # type: ignore[arg-type]
            log("eval", head=name, step=step, loss=round(float(loss), 4), **metrics)
            if best is None or recall >= best[0]:
                state = {k: v.detach().clone() for k, v in head.state_dict().items()}
                best = (recall, metrics, state)
    assert best is not None
    head.load_state_dict(best[2])
    return head, {**best[1], "patience": patience}


# --- the run ---------------------------------------------------------------------------------


def main() -> None:
    global LOG
    WORK.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    LOG = open(OUT / "train.log", "a")  # noqa: SIM115 (for the whole run)
    random.seed(SEED)
    np.random.seed(SEED)
    rng = np.random.default_rng(SEED)
    log("start", device=DEVICE, smoke=SMOKE, sizes=SIZES)
    model = WakeFeatures(WEIGHTS).to(DEVICE)

    # Indian English voices first: if Indic Parler-TTS fails, the run stops in minutes.
    use_indic = INDIC.name != "" and INDIC.exists()
    if not use_indic and not SMOKE:
        raise SystemExit("WAKE_INDIC: Indic Parler-TTS is needed for Indian voices")
    if use_indic:
        anyone = ENGLISH_SPEAKERS
        in_hey = indian(
            INDIAN_HEY, SIZES["indian_positive"], WORK / "tts/in_hey", SEED + 600, anyone, SAYS_HEY
        )
        in_stop = indian(
            INDIAN_STOP,
            SIZES["indian_positive"],
            WORK / "tts/in_stop",
            SEED + 700,
            anyone,
            SAYS_STOP,
        )
        held = HELD_OUT_SPEAKERS
        in_hey_val = indian(
            INDIAN_HEY,
            SIZES["indian_val"],
            WORK / "tts/in_hey_val",
            SEED + 800,
            held,
            SAYS_HEY,
            0.0,
        )
        in_stop_val = indian(
            INDIAN_STOP,
            SIZES["indian_val"],
            WORK / "tts/in_stop_val",
            SEED + 900,
            held,
            SAYS_STOP,
            0.0,
        )
        in_near_hey = indian(
            NEAR_HEY_ARCEE,
            SIZES["indian_near"],
            WORK / "tts/in_near_hey",
            SEED + 1000,
            anyone,
            None,
        )
        in_near_stop = indian(
            NEAR_ARCEE_STOP,
            2 * SIZES["indian_near"],
            WORK / "tts/in_near_stop",
            SEED + 1100,
            anyone,
            None,
        )
        _INDIC.clear()  # the GPU's memory back for the rest
        torch.cuda.empty_cache() if DEVICE == "cuda" else None
    else:
        in_hey = in_stop = in_hey_val = in_stop_val = in_near_hey = in_near_stop = []

    # Then Piper's voices: positives, held-out positives, near misses.
    hey = tts(HEY_ARCEE, SIZES["per_positive"], WORK / "tts/hey", SEED)
    stop = tts(ARCEE_STOP, SIZES["per_positive"], WORK / "tts/stop", SEED + 100)
    hey_val = tts(HEY_ARCEE[:4], SIZES["val_positive"], WORK / "tts/hey_val", SEED + 200)
    stop_val = tts(ARCEE_STOP[:4], SIZES["val_positive"], WORK / "tts/stop_val", SEED + 300)
    near_hey = tts(NEAR_HEY_ARCEE, SIZES["per_near"], WORK / "tts/near_hey", SEED + 400)
    # Twice as many for "Arcee stop": w1 fired on 14% of "artsy stop", "I see stop"...
    near_stop = tts(NEAR_ARCEE_STOP, 2 * SIZES["per_near"], WORK / "tts/near_stop", SEED + 500)
    log(
        "voices",
        hey=len(hey),
        stop=len(stop),
        hey_val=len(hey_val),
        stop_val=len(stop_val),
        near_hey=len(near_hey),
        near_stop=len(near_stop),
    )
    # The made voices (an hour and a half of GPU) go to the output at once: a run that
    # fails later can be started again from them (push.sh <run> <this kernel>).
    if not SMOKE:
        (OUT / "voices").mkdir(exist_ok=True)
        for cache in (WORK / "tts").glob("*.npz"):
            shutil.copy(cache, OUT / "voices" / cache.name)
        log("voices_saved", files=len(list((OUT / "voices").glob("*.npz"))))

    # Negatives, streamed and turned into embeddings as they come.
    neg = Negatives(model)
    talk: list[np.ndarray] = []
    if SIZES["libri_hours"]:
        neg.add(
            "librispeech",
            tar_audio(LIBRI.format("train-clean-100"), SIZES["libri_hours"]),
            keep_audio=1.5,
        )
        talk += neg.audio.get("librispeech", [])
    if SIZES["fleurs_hours"]:
        for lang in ("hi_in", "en_us"):
            neg.add(
                f"fleurs_{lang}",
                tar_audio(FLEURS.format(lang, "train"), SIZES["fleurs_hours"]),
                keep_audio=0.5,
            )
            talk += neg.audio.get(f"fleurs_{lang}", [])
    if SIZES["fleurs_indian_hours"]:
        for lang in FLEURS_INDIAN:
            neg.add(
                f"fleurs_{lang}",
                tar_audio(FLEURS.format(lang, "train"), SIZES["fleurs_indian_hours"]),
                keep_audio=0.15,
            )
            talk += neg.audio.get(f"fleurs_{lang}", [])
    if SIZES["ami_shards"]:
        neg.add("ami", ami_audio("train", list(range(SIZES["ami_shards"])), 27), keep_audio=1.0)
    if SIZES["musan_hours"]:
        neg.add(
            "musan",
            tar_audio(MUSAN, SIZES["musan_hours"], (".wav",), {"music": 30.0, "noise": 6.5}),
            keep_audio=2.0,
        )
    if not talk:  # smoke: voices stand in for people talking
        talk = near_hey + near_stop
    neg.add(
        "crowd",
        (crowd(talk, 30.0, rng) for _ in range(max(1, int(SIZES["crowd_hours"] * 120)))),
        keep_audio=0.5,
    )
    neg.add(
        "humming",
        (hum(30.0, rng) for _ in range(max(1, int(SIZES["hum_hours"] * 120)))),
        keep_audio=0.3,
    )
    backgrounds = [a for clips in neg.audio.values() for a in clips if len(a) > SR]
    log("negatives_total", hours=round(neg.hours(), 1), backgrounds=len(backgrounds))

    # Held-out negatives, only measured.
    val_runs: dict[str, tuple[torch.Tensor, torch.Tensor]] = {}
    if not SMOKE:
        oww = WORK / "validation_set_features.npy"
        download(OWW_VAL, oww)
        arr = np.load(oww, mmap_mode="r")
        log("oww_val", shape=list(arr.shape))
        seq = torch.from_numpy(np.asarray(arr[:, -1] if arr.ndim == 3 else arr, dtype=np.float16))
        val_runs["oww_val"] = (seq, torch.arange(FEATURES - 1, len(seq)))
        held = Negatives(model)
        held.add("libri_test", tar_audio(LIBRI.format("test-clean"), 2.5))
        held.add("libri_test", tar_audio(LIBRI.format("test-other"), 2.5))
        held.add("ami_val", ami_audio("validation", [0], 5))
        if SVARAH.name and SVARAH.exists():
            held.add("svarah_indian", svarah_audio())
        held.add("crowd_val", (crowd(talk, 30.0, np.random.default_rng(7)) for _ in range(120)))
        held.add("humming_val", (hum(30.0, np.random.default_rng(8)) for _ in range(120)))
        for source in held.runs:
            val_runs[source] = held.flat([source])
    else:
        val_runs["smoke"] = neg.flat(["crowd", "humming"])

    neg_seq, neg_ends = neg.flat()
    report: dict[str, object] = {"sizes": SIZES, "negative_hours": round(neg.hours(), 1)}
    for name, positives, val, nears, others, in_pos, in_val, in_near, in_other in (
        ("hey_arcee", hey, hey_val, near_hey, stop, in_hey, in_hey_val, in_near_hey, in_stop),
        ("arcee_stop", stop, stop_val, near_stop, hey, in_stop, in_stop_val, in_near_stop, in_hey),
    ):
        reps = SIZES["augment"]
        pos, plab = placed(model, positives * reps, backgrounds, True, SEED + 1)
        pos_x, part_x = pos[plab == 1], pos[plab == 0]
        near_x, _ = placed(model, nears * 2, backgrounds, False, SEED + 2)
        other_x, _ = placed(model, others[: len(others) // 2], backgrounds, False, SEED + 3)
        hard = [part_x, near_x, other_x]
        weight = torch.ones(len(pos_x))
        indian_windows = 0
        if in_pos:
            ipos, ilab = placed(
                model, in_pos * SIZES["indian_augment"], backgrounds, True, SEED + 4
            )
            ipos_x = ipos[ilab == 1]
            indian_windows = len(ipos_x)
            hard.append(ipos[ilab == 0])
            share = SIZES["indian_share"]
            weight = torch.cat(
                [
                    torch.full((len(pos_x),), (1 - share) / max(1, len(pos_x))),
                    torch.full((len(ipos_x),), share / max(1, len(ipos_x))),
                ]
            )
            pos_x = torch.cat([pos_x, ipos_x])
        if in_near:
            hard.append(placed(model, in_near * 2, backgrounds, False, SEED + 5)[0])
        if in_other:
            hard.append(
                placed(model, in_other[: len(in_other) // 2], backgrounds, False, SEED + 6)[0]
            )
        hard_neg = torch.cat(hard)

        def held_out(
            clips: list[np.ndarray], seed: int, head: str = name
        ) -> tuple[torch.Tensor, torch.Tensor]:
            """Held-out positives, each clip's windows grouped by clip. A clip too long
            for the scene gives no windows and is left out (the count is logged)."""
            vp, ids = [], []
            for k, clip in enumerate(clips):
                f, lab = placed(model, [clip], backgrounds, True, seed + k)
                f = f[lab == 1]
                if len(f):
                    ids.append(torch.full((len(f),), len(vp)))
                    vp.append(f)
            if len(vp) < len(clips):
                log("held_out_skipped", head=head, clips=len(clips) - len(vp))
            return torch.cat(vp), torch.cat(ids)

        pos_sets: PositiveSets = {"piper": held_out(val, SEED + 10_000)}
        if in_val:
            pos_sets["indian"] = held_out(in_val, SEED + 20_000)
        log(
            "head_data",
            head=name,
            positives=len(pos_x),
            indian_positives=indian_windows,
            hard_negatives=len(hard_neg),
            negative_windows=len(neg_ends),
            val_positive_clips={k: int(c.max()) + 1 for k, (_, c) in pos_sets.items()},
        )
        head, metrics = train_head(
            name, pos_x, hard_neg, neg_seq, neg_ends, val_runs, pos_sets, weight
        )
        meta = {
            "name": name,
            "threshold": metrics.get("threshold", 0.9),
            "patience": metrics["patience"],
            "trained": time.strftime("%Y-%m-%d"),
            "metrics": metrics,
        }
        head.export(OUT / f"{name}.npz", meta)
        report[name] = metrics
        log("head_done", head=name, **metrics)
    (OUT / "report.json").write_text(json.dumps(report, indent=2))
    log("done", minutes=round((time.time() - T0) / 60, 1))


if __name__ == "__main__":
    main()
