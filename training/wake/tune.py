"""Train the wake word's two heads on this computer, from your own recordings.

    ~/.cache/arcee-wake/.venv/bin/python training/wake/tune.py OUT [--voices DIR] [--quick]

No downloads: about 15 minutes on a small NVIDIA GPU (a GTX 1650), much longer on a
CPU (--quick: under a minute, to check that everything runs). Needs torch and scipy.
Reads only what is already here:

- your sessions (own_voice.py record + split, ~/.cache/arcee-wake/own): 30% of each
  kind of clip, and the last 30% of each stretch of talk, are held out and never
  trained on (OUT/heldout.json lists them, for `own_voice.py eval OUT`);
- your background recordings (own_voice.py background): what it must not wake on, and
  the sound of your rooms behind the wake words; the last 30% of each is held out;
- LibriSpeech test-clean (~/.cache/arcee-wake/data/libri_test_clean.npz): people
  talking, what the heads must not wake on; some speakers kept back to measure;
- optionally a Kaggle run's made voices (--voices: Indian English and Piper voices,
  wake words and near misses), so the heads hear more than one person.

Lines with a request after the wake word ("Hey Arcee, open Chrome") are only measured:
their clip ends after the request, not where the wake word ends. Everything stays on
this machine.
"""

import argparse
import json
import os
import random
import re
import sys
import time
import wave
from pathlib import Path

import numpy as np
import torch

HERE = Path(__file__).resolve().parent
os.environ.setdefault("WAKE_FEATURES", str(HERE.parents[1] / "arcee/data/wake/features.npz"))
os.environ.setdefault("WAKE_OUT", "/nonexistent")  # train.py's Kaggle output: unused here
sys.path.insert(0, str(HERE))
import train as T  # noqa: E402

OWN = Path.home() / ".cache/arcee-wake/own"
LIBRI = Path.home() / ".cache/arcee-wake/data/libri_test_clean.npz"
SR = T.SR
HELD = 0.3
HEADS = {"hey_arcee": "hey", "arcee_stop": "stop"}

FULL = {
    "own_copies": 50,  # placements of each of your clips (positives, near misses)
    "voices": 1000,  # made voices per kind, when --voices is given
    "libri_train_hours": 3.0,
    "libri_val_hours": 1.0,
    "steps": 6000,
}
QUICK = {
    "own_copies": 2,
    "voices": 20,
    "libri_train_hours": 0.05,
    "libri_val_hours": 0.03,
    "steps": 60,
}


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768


def words(text: str) -> str:
    """'[soft] Hey, Arcee' -> 'hey arcee'; 'Hey... Arcee' -> 'hey arcee'."""
    text = re.sub(r"^\[[^\]]*\]\s*", "", text)
    return " ".join(re.findall(r"[a-z]+", text.lower()))


PURE = {"hey": {"hey arcee", "hey rc"}, "stop": {"arcee stop", "rc stop"}}


Clips = dict[str, list[tuple[str, np.ndarray]]]
Sound = list[np.ndarray]


def own_clips() -> tuple[Clips, list[str], Sound, Sound, Sound, Sound]:
    """Your clips by use: train_hey, train_stop, train_near and the held-out ones; the
    held-out names; talk to train on and talk held out; background likewise."""
    by_kind: dict[str, list[tuple[str, dict[str, object]]]] = {}
    talk_train, talk_val, bg_train, bg_val = [], [], [], []
    held: list[str] = []
    for labels in sorted(OWN.glob("*/labels.jsonl")):
        session = labels.parent
        rows = [json.loads(line) for line in labels.read_text().splitlines()]
        bg = sorted(x["file"] for x in rows if x["kind"] == "background")
        bg_held = set(bg[len(bg) - round(len(bg) * HELD) :]) if len(bg) > 1 else set()
        for x in rows:
            name = f"{session.name}/{x['file']}"
            if x["kind"] == "background":  # the recording's last 30%, whole clips
                audio = read_wav(session / "clips" / x["file"])
                (bg_val if x["file"] in bg_held else bg_train).append(audio)
                held += [name] if x["file"] in bg_held else []
                continue
            if x["kind"] == "talk":
                audio = read_wav(session / "clips" / x["file"])
                cut = int(len(audio) * (1 - HELD))
                talk_train.append(audio[:cut])
                talk_val.append(audio[cut:])
                continue
            if "no speech" in str(x.get("note", "")) or float(x["seconds"]) > 6:  # type: ignore[arg-type]
                continue  # nothing said, or a stretch the split could not place
            kind = str(x["kind"])
            if kind in PURE and words(str(x["text"])) not in PURE[kind]:
                kind = "request"  # measured only
            by_kind.setdefault(kind, []).append((name, x))
    if not by_kind.get("hey"):
        raise SystemExit(f"no clips in {OWN}: record and split a session first (own_voice.py)")
    clips: Clips = {}
    for kind, items in by_kind.items():
        items = sorted(items, key=lambda i: i[0])
        random.Random(kind).shuffle(items)
        n_val = len(items) if kind == "request" else round(len(items) * HELD)
        held += [name for name, _ in items[:n_val]]
        for use, part in (("val", items[:n_val]), ("train", items[n_val:])):
            clips[f"{use}_{kind}"] = [
                (name, read_wav(OWN / name.split("/")[0] / "clips" / name.split("/")[1]))
                for name, _ in part
            ]
    return clips, sorted(held), talk_train, talk_val, bg_train, bg_val


def libri(hours_train: float, hours_val: float) -> tuple[list[np.ndarray], list[np.ndarray]]:
    """LibriSpeech test-clean in 30 s pieces: most speakers to train on, the last eight
    (never trained on) to measure false wakes on."""
    with np.load(LIBRI) as data:
        speakers = sorted(data.files)
        train_s, val_s = speakers[:-8], speakers[-8:]

        def pieces(chosen: list[str], hours: float) -> list[np.ndarray]:
            out: list[np.ndarray] = []
            per = int(hours * 3600 * SR / len(chosen))
            for s in chosen:
                a = data[s][:per].astype(np.float32) / 32768
                out += [a[i : i + 30 * SR] for i in range(0, len(a) - SR, 30 * SR)]
            return out

        return pieces(train_s, hours_train), pieces(val_s, hours_val)


def made(voices: Path | None, name: str, n: int, seed: int) -> list[np.ndarray]:
    if voices is None or not (voices / f"{name}.npz").exists():
        return []
    with np.load(voices / f"{name}.npz", allow_pickle=True) as data:
        clips = list(data["clips"])
    random.Random(seed).shuffle(clips)
    return [c.astype(np.float32) for c in clips[:n]]


def held_out(
    model: T.WakeFeatures, clips: list[np.ndarray], bg: list[np.ndarray], copies: int, seed: int
) -> tuple[torch.Tensor, torch.Tensor]:
    """Each held-out clip placed `copies` times; each placement counted on its own."""
    vp, ids = [], []
    for k, clip in enumerate(clips):
        for c in range(copies):
            f, lab = T.placed(model, [clip], bg, True, seed + 100 * k + c)
            f = f[lab == 1]
            if len(f):
                ids.append(torch.full((len(f),), len(vp)))
                vp.append(f)
    if not vp:
        return torch.empty(0, T.FEATURES, 96), torch.empty(0, dtype=torch.long)
    return torch.cat(vp), torch.cat(ids)


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("out", type=Path, help="where the heads go")
    parser.add_argument("--voices", type=Path, help="a Kaggle run's voices/ folder")
    parser.add_argument("--quick", action="store_true", help="a tiny run, to check it works")
    args = parser.parse_args()
    size = QUICK if args.quick else FULL
    T.SIZES["steps"] = size["steps"]
    args.out.mkdir(parents=True, exist_ok=True)
    T.LOG = (args.out / "tune.log").open("w")
    torch.set_num_threads(max(1, (os.cpu_count() or 2) - 1))
    start = time.time()

    model = T.WakeFeatures(T.WEIGHTS).to(T.DEVICE)
    whole = model.embeddings  # in smaller pieces than on Kaggle's T4: a 4 GB GPU is enough
    model.embeddings = lambda audio, batch=512: whole(audio, batch=batch)  # type: ignore[method-assign]
    T.log("device", device=T.DEVICE)
    own, held, talk_train, talk_val, bg_train, bg_val = own_clips()
    T.log(
        "own",
        **{k: len(v) for k, v in own.items()},
        talk_minutes=round(sum(map(len, talk_train + talk_val)) / SR / 60, 1),
        background_minutes=round(sum(map(len, bg_train + bg_val)) / SR / 60, 1),
    )
    (args.out / "heldout.json").write_text(
        json.dumps({"clips": held, "talk_from": 1 - HELD}, indent=1)
    )
    lib_train, lib_val = libri(size["libri_train_hours"], size["libri_val_hours"])
    rng = np.random.default_rng(T.SEED)

    # Negatives: people talking (LibriSpeech, you), a crowd, humming.
    neg = T.Negatives(model)
    neg.add("libri", iter(lib_train), keep_audio=1.0)
    neg.add("own_talk", iter(talk_train), keep_audio=1.0)
    neg.add("own_background", iter(bg_train), keep_audio=2.0)  # also behind the wake words
    pool = lib_train + talk_train + bg_train
    neg.add("crowd", (T.crowd(pool, 30.0, rng) for _ in range(20)), keep_audio=1.0)
    neg.add("humming", (T.hum(30.0, rng) for _ in range(10)), keep_audio=1.0)
    bg = [a for clips in neg.audio.values() for a in clips if len(a) > SR]
    neg_seq, neg_ends = neg.flat()
    val = T.Negatives(model)
    val.add("libri_val", iter(lib_val))
    val.add("own_talk_val", iter(talk_val))
    val.add("own_background_val", iter(bg_val))
    val_runs = {s: val.flat([s]) for s in val.runs}
    T.log("negatives_ready", minutes=round((time.time() - start) / 60, 1))

    copies = size["own_copies"]
    report: dict[str, object] = {"sizes": size, "own": {k: len(v) for k, v in own.items()}}
    for name, kind in HEADS.items():
        other = "stop" if kind == "hey" else "hey"
        mine = [a for _, a in own.get(f"train_{kind}", [])]
        if not mine:
            raise SystemExit(f"no {kind} clips to train {name} on")
        sets = [("own", mine * copies, 0.5)]
        if args.voices:
            sets += [
                ("indian", made(args.voices, f"in_{kind}", size["voices"], 1), 0.3),
                ("piper", made(args.voices, f"{kind}_val", size["voices"], 2), 0.2),
            ]
        pos, weights, hard = [], [], []
        for k, (set_name, clips, share) in enumerate(sets):
            if not clips:
                continue
            f, lab = T.placed(model, clips, bg, True, T.SEED + 10 * k)
            p = f[lab == 1]
            pos.append(p)
            weights.append(torch.full((len(p),), share / max(1, len(p))))
            hard.append(f[lab == 0])  # the phrase not yet finished
            T.log("positives", head=name, set=set_name, clips=len(clips), windows=len(p))
        nears = [a for _, a in own.get("train_near", []) + own.get(f"train_{other}", [])]
        hard.append(T.placed(model, nears * copies, bg, False, T.SEED + 50)[0])
        if args.voices:
            extra = made(args.voices, f"in_near_{kind}", size["voices"], 3)
            extra += made(args.voices, f"near_{kind}", size["voices"], 4)
            extra += made(args.voices, f"in_{other}", size["voices"] // 2, 5)
            hard.append(T.placed(model, extra, bg, False, T.SEED + 60)[0])
        pos_x, weight, hard_x = torch.cat(pos), torch.cat(weights), torch.cat(hard)
        pos_sets: T.PositiveSets = {
            "own": held_out(model, [a for _, a in own.get(f"val_{kind}", [])], bg, 4, T.SEED + 70)
        }
        if args.voices:
            pos_sets["indian"] = held_out(
                model, made(args.voices, f"in_{kind}_val", 60, 6), bg, 1, T.SEED + 80
            )
        pos_sets = {k: v for k, v in pos_sets.items() if len(v[0])}
        T.log(
            "head_data",
            head=name,
            positives=len(pos_x),
            hard_negatives=len(hard_x),
            minutes=round((time.time() - start) / 60, 1),
        )
        head, metrics = T.train_head(
            name, pos_x, hard_x, neg_seq, neg_ends, val_runs, pos_sets, weight
        )
        meta = {
            "name": name,
            "threshold": metrics.get("threshold", 0.9),
            "patience": metrics["patience"],
            "trained": time.strftime("%Y-%m-%d"),
            "tuned_on": "own voice",
            "metrics": metrics,
        }
        head.export(args.out / f"{name}.npz", meta)
        report[name] = metrics
        T.log("head_done", head=name, **metrics)
    (args.out / "report.json").write_text(json.dumps(report, indent=2))
    T.log("done", minutes=round((time.time() - start) / 60, 1))


if __name__ == "__main__":
    main()
