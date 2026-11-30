"""Kaggle script kernel: trains Arcee's wake word heads on a free T4 (decision 0021).

push.sh pushes this file; the private dataset made by dataset.sh holds the training
code (training/wake) and the feature weights (arcee/data/wake/features.npz). Attached
too: Indic Parler-TTS (a Kaggle copy, or AI4Bharat's own files when an HF_TOKEN secret
is attached; checked against AI4Bharat's hashes by train.py)
and Svarah (Indian-accented English, only measured on). The work
happens in /tmp; /kaggle/working (the kernel's output) gets the two heads, report.json
and the logs.
"""

import glob
import os
import shutil
import subprocess
import sys
from importlib.metadata import version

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


def official_indic() -> str | None:
    """AI4Bharat's own files, when the user has attached an HF_TOKEN secret (a read token
    of an account that accepted the model's terms) to this kernel; else the Kaggle copy.
    The token is used for this download only: never logged, never passed on."""
    try:
        from huggingface_hub import snapshot_download
        from kaggle_secrets import UserSecretsClient

        token = UserSecretsClient().get_secret("HF_TOKEN")
        return snapshot_download(
            "ai4bharat/indic-parler-tts", token=token, local_dir=f"{WORK}/indic"
        )
    except Exception as e:  # no secret, no access: the Kaggle copy
        print("Indic Parler-TTS from the Kaggle copy:", type(e).__name__, str(e)[:300], flush=True)
        return None


indic = official_indic() or indic

# Voices made by an earlier run (its output attached: push.sh <run> <earlier kernel>).
made = glob.glob("/kaggle/input/**/voices/*.npz", recursive=True)
os.makedirs(f"{WORK}/tts", exist_ok=True)
for cache in made:
    shutil.copy(cache, f"{WORK}/tts/")
print("voices from an earlier run:", len(made), flush=True)
print("bundle", bundle, "features", features, "indic", indic, "svarah", svarah, flush=True)

# parler-tts pulls in descript-audiotools, which takes protobuf back to a version that
# Kaggle's newer packages (imported by transformers) cannot load: put the image's back.
protobuf = version("protobuf")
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
sh([sys.executable, "-m", "pip", "install", "-q", "--no-deps", f"protobuf=={protobuf}"])
sh(
    [
        sys.executable,
        "-c",
        "import google.protobuf, transformers, parler_tts; from transformers import pipeline;"
        " print('protobuf', google.protobuf.__version__, 'transformers', transformers.__version__)",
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
