"""Kaggle script kernel: trains Arcee's wake word heads on a free T4 (decision 0021).

push.sh pushes this file; the private dataset made by dataset.sh holds the training
code (training/wake) and the feature weights (arcee/data/wake/features.npz). Attached
too: Indic Parler-TTS (a Kaggle copy, checked against AI4Bharat's hashes by train.py)
and Svarah (Indian-accented English, only measured on). The work
happens in /tmp; /kaggle/working (the kernel's output) gets the two heads, report.json
and the logs.
"""

import glob
import os
import shutil
import subprocess
import sys

WORK, OUT = "/tmp/wake", "/kaggle/working"
os.makedirs(WORK, exist_ok=True)
LOG = open(f"{OUT}/kernel.log", "a", buffering=1)  # noqa: SIM115 (for the whole run)


def sh(cmd: list[str], env: dict[str, str] | None = None) -> None:
    LOG.write(f"$ {' '.join(cmd)}\n")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, **(env or {})},
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        LOG.write(line)
        if line.startswith("{") or "Error" in line or "Traceback" in line:
            print(line, end="", flush=True)
    if proc.wait():
        raise SystemExit(f"failed: {' '.join(cmd)}")


found = glob.glob("/kaggle/input/**/train.py", recursive=True)
if not found:
    subprocess.run("find /kaggle/input -maxdepth 4", shell=True)
    sys.exit("the arcee-wake-bundle dataset is not attached")
bundle = os.path.dirname(found[0])
code = f"{WORK}/code"
shutil.copytree(bundle, code, dirs_exist_ok=True)
features = glob.glob("/kaggle/input/**/features.npz", recursive=True)[0]
indic = os.path.dirname(glob.glob("/kaggle/input/**/model.safetensors", recursive=True)[0])
svarah = (glob.glob("/kaggle/input/**/combined.parquet", recursive=True) or [""])[0]
print("bundle", bundle, "features", features, "indic", indic, "svarah", svarah, flush=True)

sh(
    [
        sys.executable,
        "-m",
        "pip",
        "install",
        "-q",
        "piper-tts==1.3.0",
        "webrtcvad",
        "soundfile",
        "pyarrow",
        "sentencepiece",
        "git+https://github.com/huggingface/parler-tts.git",
    ]
)
if not os.path.isdir(f"{WORK}/psg"):
    sh(
        [
            "git",
            "clone",
            "-q",
            "--depth",
            "1",
            "https://github.com/rhasspy/piper-sample-generator.git",
            f"{WORK}/psg",
        ]
    )
sh(["nvidia-smi"])
sh(
    [sys.executable, f"{code}/train.py"],
    env={
        "WAKE_WORK": WORK,
        "WAKE_OUT": OUT,
        "WAKE_PSG": f"{WORK}/psg",
        "WAKE_FEATURES": features,
        "WAKE_INDIC": indic,
        "WAKE_SVARAH": svarah,
    },
)
print("done", flush=True)
