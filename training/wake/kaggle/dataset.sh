#!/usr/bin/env bash
# Create or update the PRIVATE Kaggle dataset <user>/arcee-wake-bundle the training
# kernel reads: training/wake's code and arcee/data/wake/features.npz. Nothing else.
#
#   training/wake/kaggle/dataset.sh
#
# Needs the Kaggle CLI logged in (~/.kaggle/access_token or kaggle.json).
set -euo pipefail
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
USER_NAME="${KAGGLE_USERNAME:-$(kaggle config view 2>/dev/null | sed -n 's/^- username: //p')}"
[[ -n "$USER_NAME" && "$USER_NAME" != None ]] || { echo "set KAGGLE_USERNAME" >&2; exit 1; }
SLUG=arcee-wake-bundle
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cp "$ROOT"/training/wake/{train.py,features_torch.py,phrases.py} "$WORK/"
cp "$ROOT/arcee/data/wake/features.npz" "$WORK/"
cat > "$WORK/dataset-metadata.json" <<JSON
{"title": "arcee-wake-bundle", "id": "$USER_NAME/$SLUG", "licenses": [{"name": "Apache 2.0"}]}
JSON
if kaggle datasets status "$USER_NAME/$SLUG" >/dev/null 2>&1; then
  kaggle datasets version -p "$WORK" -m "update $(git -C "$ROOT" rev-parse --short HEAD)"
else
  kaggle datasets create -p "$WORK"   # private unless --public is passed
fi
echo "dataset $USER_NAME/$SLUG uploaded; wait for 'ready': kaggle datasets status $USER_NAME/$SLUG"
