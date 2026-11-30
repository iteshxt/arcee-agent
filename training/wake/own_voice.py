"""Recordings of your own voice, to measure the wake word on (and later to tune it with).

    uv run python training/wake/own_voice.py record desk    # read the lines shown
    uv run python training/wake/own_voice.py split desk     # cut the take into clips
    uv run python training/wake/own_voice.py eval [HEADS_DIR]
    (heads from tune.py are measured on the clips tune.py held out, nothing else)

A session is one continuous recording in one place (say desk, room, noisy): the lines
are shown one at a time; say each, then press Enter for the next ("r" + Enter: that one
went wrong, say it again; "q" + Enter: stop, keeping what is done). The Enter presses
mark where each line is, so the split needs no transcription: silero VAD only trims
each stretch to the speech in it.
Lines say how: [soft], [fast], with a request after... At the end, a few minutes of
ordinary talk, the way you speak every day (it is what the model must never wake on).

Everything stays on this machine (~/.cache/arcee-wake/own/<session>); nothing is
uploaded. While recording, arceed is asked to hold the wake word (as enrolment does).
`split <session> --file take.wav` splits a recording made elsewhere instead: pauses of at least
1.5 s between lines, then matched to the session's lines in order.
"""

import argparse
import asyncio
import json
import random
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from arcee import wake_model
from arcee.voice import RATE, RECORD_COMMAND
from arcee.voice_local import hold_wake, make_vad

ROOT = Path.home() / ".cache/arcee-wake/own"
TALK_MINUTES = 3

HOW = ["", "", "[soft] ", "[loud] ", "[fast] ", "[slow] ", "[tired, mumbled] ", "[a bit far off] "]
HEY = ["Hey Arcee", "Hey Arcee", "Hey Arcee", "Hey, Arcee", "Hey RC"]
STOP = ["Arcee stop", "Arcee, stop", "Arcee stop", "RC stop"]
REQUESTS = [
    "open Chrome",
    "what's the time",
    "play some music",
    "turn the volume down",
    "WhatsApp mein dekho kya aaya",
    "kal ka weather batao",
    "set a timer for ten minutes",
    "close this window",
]
# Things you might really say that sound close; mixed Hindi and English.
NEAR = [
    "Hey Aarti",
    "Hey Archana, sun",
    "Hey Aarush",
    "Arre yaar",
    "Acha, I see",
    "I see, okay",
    "Hey Siri",
    "Hey, are you sure?",
    "The RC car is broken",
    "Hey sir ji",
    "Hey bhai, kya scene hai",
    "Arey, band karo yaar",
    "Archie, stop it",
    "Hearsay, stop",
    "I see the stop sign",
    "Darcy stopped",
    "Arey, see this",
    "Hey, I see you",
    "Artsy stuff",
    "Hey Alexa",
    "Okay Google",
    "Hey, haan bolo",
    "RC stomp",
    "Bus stop pe ruko",
]


def lines(session: str) -> list[dict[str, str]]:
    """The session's lines, in a fixed order (the same session name, the same lines)."""
    rng = random.Random(session)
    out = [{"kind": "hey", "text": rng.choice(HOW) + rng.choice(HEY)} for _ in range(16)]
    out += [{"kind": "hey", "text": f"{rng.choice(HEY)}, {r}"} for r in rng.sample(REQUESTS, 6)]
    out.append({"kind": "hey", "text": "[with a little pause] Hey... Arcee"})
    out += [{"kind": "stop", "text": rng.choice(HOW) + rng.choice(STOP)} for _ in range(14)]
    out += [{"kind": "near", "text": text} for text in rng.sample(NEAR, 14)]
    rng.shuffle(out)
    out.append(
        {
            "kind": "talk",
            "text": f"[about {TALK_MINUTES} minutes] Just talk: about your day, read something "
            "aloud, a phone call, hum a song. Hindi, English, mixed, as you normally do. "
            "Do not say the wake word. Press Enter when done.",
        }
    )
    return out


def folder(session: str) -> Path:
    if not session.replace("-", "").replace("_", "").isalnum():
        raise SystemExit("session: letters, digits, - and _ only")
    return ROOT / session


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        if w.getframerate() != RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise SystemExit(f"{path}: needs 16 kHz mono 16-bit WAV (ffmpeg -ar 16000 -ac 1)")
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32)


def write_wav(path: Path, audio: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(np.clip(audio, -32768, 32767).astype(np.int16).tobytes())


# --- record ---------------------------------------------------------------------------


def record(session: str) -> None:
    out = folder(session)
    out.mkdir(parents=True, exist_ok=True)
    take = out / "take.raw"
    if take.exists():
        raise SystemExit(f"{out} has a take already: use another session name, or delete it")
    todo = lines(session)
    print(
        f"{len(todo)} lines. Say each, then press Enter for the next "
        "(r + Enter: that one went wrong, say it again; q + Enter: stop).\n"
        "Leave a moment of quiet before pressing Enter. Starting in 2 s...\n"
    )
    asyncio.run(hold_wake(True))
    proc = subprocess.Popen(RECORD_COMMAND, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert proc.stdout is not None
    written = 0
    lock = threading.Lock()

    def pump() -> None:
        nonlocal written
        with open(take, "wb") as f:
            while chunk := proc.stdout.read(3200):  # type: ignore[union-attr]
                f.write(chunk)
                with lock:
                    written += len(chunk) // 2

    def now() -> int:
        with lock:
            return written

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    marks: list[dict[str, object]] = []
    try:
        time.sleep(2)
        i = 0
        start = now()
        while i < len(todo):
            line = todo[i]
            answer = input(f"  {i + 1:2}/{len(todo)}  {line['text']}  ").strip().lower()
            end = now()
            if answer == "q":
                break
            if answer == "r":  # what was just said is dropped; the same line again
                start = end
                continue
            marks.append({**line, "start": start, "end": end})
            start = end
            i += 1
    finally:
        proc.terminate()
        proc.wait()
        reader.join(timeout=2)
        asyncio.run(hold_wake(False))
        (out / "marks.json").write_text(json.dumps(marks, indent=1))
    print(f"\n{len(marks)} lines recorded ({now() / RATE / 60:.1f} min). Next: split {session}")


# --- split ----------------------------------------------------------------------------


def speech(audio: np.ndarray) -> list[tuple[int, int]]:
    """Where silero VAD hears speech in `audio`: (start, end) samples."""
    vad = make_vad()
    step = 512
    found = []

    def drain() -> None:
        while not vad.empty():
            found.append((vad.front.start, vad.front.start + len(vad.front.samples)))
            vad.pop()

    for s in range(0, len(audio), step):
        vad.accept_waveform((audio[s : s + step] / 32768).tolist())
        drain()  # its buffer holds 30 s: emptied as it goes
    vad.flush()
    drain()
    return found


def split(session: str, file: Path | None) -> None:
    out = folder(session)
    clips = out / "clips"
    clips.mkdir(parents=True, exist_ok=True)
    if file is None:
        raw = out / "take.raw"
        audio = np.frombuffer(raw.read_bytes(), np.int16).astype(np.float32)
        marks = json.loads((out / "marks.json").read_text())
    else:
        audio = read_wav(file)
        marks = by_pauses(audio, lines(session))
    pad = int(0.3 * RATE)
    labels = []
    for n, mark in enumerate(marks):
        window = audio[mark["start"] : mark["end"]]
        found = speech(window) if mark["kind"] != "talk" else []
        note = ""
        if mark["kind"] == "talk":
            clip = window
        elif not found:
            note = "no speech heard"
            clip = window
        else:
            a, b = max(0, found[0][0] - pad), min(len(window), found[-1][1] + pad)
            clip = window[a:b]
            if len(found) > 1 and (found[-1][0] - found[0][1]) > 1.5 * RATE:
                note = "two stretches of sound: check it"
        name = f"{n:03}_{mark['kind']}.wav"
        write_wav(clips / name, clip)
        labels.append(
            {
                "file": name,
                "kind": mark["kind"],
                "text": mark["text"],
                "seconds": round(len(clip) / RATE, 2),
                **({"note": note} if note else {}),
            }
        )
    (out / "labels.jsonl").write_text("".join(json.dumps(x) + "\n" for x in labels))
    flagged = [x for x in labels if "note" in x]
    print(f"{len(labels)} clips in {clips}")
    for x in flagged:
        print(f"  listen to {x['file']} ({x['text']}): {x['note']}")


def by_pauses(audio: np.ndarray, todo: list[dict[str, str]]) -> list[dict[str, object]]:
    """A recording made elsewhere: lines are the stretches between pauses of 1.5 s or
    more, taken in the session's order; the talk is whatever follows the last line."""
    found = speech(audio)
    groups: list[list[int]] = []
    for a, b in found:
        if groups and a - groups[-1][1] < 1.5 * RATE:
            groups[-1][1] = b
        else:
            groups.append([a, b])
    short = [line for line in todo if line["kind"] != "talk"]
    if len(groups) < len(short):
        raise SystemExit(
            f"heard {len(groups)} separate stretches, the session has {len(short)} lines: "
            "leave longer pauses, or record with `record`"
        )
    marks = [
        {**line, "start": max(0, g[0] - RATE // 2), "end": g[1] + RATE // 2}
        for line, g in zip(short, groups, strict=False)
    ]
    rest = groups[len(short) :]
    if rest:
        marks.append({**todo[-1], "start": rest[0][0], "end": rest[-1][1]})
    return marks


# --- eval -----------------------------------------------------------------------------


def evaluate(heads: Path | None) -> None:
    data = wake_model.DATA
    if heads is not None:
        data = heads / "_model"
        data.mkdir(exist_ok=True)
        for name in ("features", *wake_model.PHRASES):
            link = data / f"{name}.npz"
            link.unlink(missing_ok=True)
            source = heads / f"{name}.npz"
            if name == "features":
                source = wake_model.DATA / "features.npz"
            link.symlink_to(source.resolve())
    model = wake_model.WakeModel(data)
    # Heads tuned on your voice (tune.py) are measured only on what they never heard.
    only: set[str] | None = None
    talk_from = 0.0
    if heads is not None and (heads / "heldout.json").exists():
        held = json.loads((heads / "heldout.json").read_text())
        only, talk_from = set(held["clips"]), float(held["talk_from"])
    want = {"hey": "hey_arcee", "stop": "arcee_stop"}
    talk_seconds, talk_fired = 0.0, []
    missed, fired = [], []
    counts = {k: [0, 0] for k in ("hey", "stop", "near")}
    for labels in sorted(ROOT.glob("*/labels.jsonl")):
        session = labels.parent
        for line in labels.read_text().splitlines():
            x = json.loads(line)
            if (
                only is not None
                and x["kind"] != "talk"
                and f"{session.name}/{x['file']}" not in only
            ):
                continue
            audio = read_wav(session / "clips" / x["file"])
            if x["kind"] == "talk":
                audio = audio[int(len(audio) * talk_from) :]
            heard, top = wake_model.scan(np.concatenate([audio, np.zeros(RATE, np.float32)]), model)
            phrases = {h.phrase for h in heard}
            where = f"{session.name}/{x['file']} {x['text']!r}"
            if x["kind"] == "talk":
                talk_seconds += len(audio) / RATE
                talk_fired += [f"{where} at {h.seconds:.1f}s {h.phrase}" for h in heard]
                continue
            counts[x["kind"]][1] += 1
            if x["kind"] in want:
                ok = want[x["kind"]] in phrases
                counts[x["kind"]][0] += ok
                if not ok:
                    missed.append(f"{where} best {top[want[x['kind']]]:.2f}")
            else:
                counts["near"][0] += bool(phrases)
                if phrases:
                    fired.append(f"{where} -> {sorted(phrases)}")
    if not counts["hey"][1]:
        raise SystemExit(f"no clips yet in {ROOT}: record and split a session first")
    report = {
        "measured_on": "held-out clips only" if only is not None else "every clip",
        "thresholds": {n: h.threshold for n, h in model.heads.items()},
        "hey_arcee_heard": f"{counts['hey'][0]}/{counts['hey'][1]}",
        "arcee_stop_heard": f"{counts['stop'][0]}/{counts['stop'][1]}",
        "near_misses_that_woke": f"{counts['near'][0]}/{counts['near'][1]}",
        "talk_minutes": round(talk_seconds / 60, 1),
        "wakes_in_talk": len(talk_fired),
        "missed": missed,
        "woke_on_near_miss": fired,
        "woke_in_talk": talk_fired,
    }
    print(json.dumps(report, indent=1))


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("lines", help="print a session's lines").add_argument("session")
    rec = sub.add_parser("record", help="record a session, line by line")
    rec.add_argument("session")
    cut = sub.add_parser("split", help="cut a session's take into clips")
    cut.add_argument("session")
    cut.add_argument("--file", type=Path, help="a 16 kHz mono WAV recorded elsewhere")
    ev = sub.add_parser("eval", help="how the wake word does on every session's clips")
    ev.add_argument("heads", type=Path, nargs="?", help="a folder of heads (default: installed)")
    args = parser.parse_args()
    if args.command == "lines":
        for n, line in enumerate(lines(args.session), 1):
            print(f"{n:2}. [{line['kind']}] {line['text']}")
    elif args.command == "record":
        record(args.session)
    elif args.command == "split":
        split(args.session, args.file)
    else:
        evaluate(args.heads)


if __name__ == "__main__":
    main()
