#!/usr/bin/env bash
# Push the wake word training as a private Kaggle script kernel on a T4.
#
#   training/wake/kaggle/push.sh <run> [<user>/<earlier kernel>]   e.g. push.sh w1
#   (an earlier kernel's output voices/ is attached and its made voices reused)
#
# Then:  kaggle kernels status <user>/arcee-wake-<run>
#        kaggle kernels output <user>/arcee-wake-<run> -p <folder>
set -euo pipefail
RUN="${1:?usage: push.sh <run> [<user>/<earlier kernel>, to reuse its voices]}"
FROM="${2:-}"
SOURCES="${FROM:+\"$FROM\"}"
[[ -z "$FROM" || "$FROM" =~ ^[a-z0-9-]+/[a-z0-9-]+$ ]] || { echo "earlier kernel: <user>/<slug>" >&2; exit 1; }
[[ "$RUN" =~ ^[a-z0-9-]+$ ]] || { echo "run name: lower-case letters, digits and - only" >&2; exit 1; }
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
USER_NAME="${KAGGLE_USERNAME:-$(kaggle config view 2>/dev/null | sed -n 's/^- username: //p')}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cp "$ROOT/training/wake/kaggle/kernel.py" "$WORK/arcee-wake-$RUN.py"
cat > "$WORK/kernel-metadata.json" <<JSON
{
  "id": "$USER_NAME/arcee-wake-$RUN",
  "title": "arcee-wake-$RUN",
  "code_file": "arcee-wake-$RUN.py",
  "language": "python",
  "kernel_type": "script",
  "is_private": true,
  "enable_gpu": true,
  "enable_internet": true,
  "dataset_sources": ["$USER_NAME/arcee-wake-bundle", "shivanshpotdar/svarah-indian-english-complete-dataset"],
  "model_sources": ["amit321kumar/ai4bharatindic-parler-tts/transformers/default/1"],
  "competition_sources": [],
  "kernel_sources": [$SOURCES]
}
JSON
kaggle kernels push -p "$WORK" --accelerator NvidiaTeslaT4
echo "pushed $USER_NAME/arcee-wake-$RUN: kaggle kernels status $USER_NAME/arcee-wake-$RUN"
