"""The wake word's features in PyTorch, for training on a GPU (decision 0021).

The same numbers as arcee/wake_model.py computes while listening, from the same
weights (arcee/data/wake/features.npz), for whole clips at once:

- The listener computes a spectrogram per 80 ms step from that step and the 480
  samples before it: frames 8s-3 .. 8s+4 of a stream framed every 160 samples from its
  start (frames 0..4 for the first step), each step's frames clipped 80 dB under its
  own loudest. Here all frames are computed together, then clipped step by step.
- After step s an embedding reads the last 76 frames: [8s-71, 8s+5).
- A head reads the last 16 embeddings: a clip of S steps gives heads for steps
  24 .. S-1 (the first needs 2 s of audio).
"""

import json
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

STEP = 1280
WINDOW = 76
FEATURES = 16


class WakeFeatures(torch.nn.Module):
    def __init__(self, weights: Path) -> None:
        super().__init__()
        with np.load(weights) as data:
            w = {k: data[k] for k in data.files}
        self.register_buffer(
            "stft", torch.from_numpy(np.concatenate([w["stft_real"], w["stft_imag"]], axis=1))
        )
        self.register_buffer("mel", torch.from_numpy(w["mel"]))
        self.floor = float(w["power_floor"])
        self.stages = json.loads(str(w["stages"]))
        for spec in self.stages:
            for key in ("w", "b", "k", "s"):
                name = spec.get(key)
                if name:
                    self.register_buffer(name, torch.from_numpy(w[name]))

    def spectrogram(self, audio: torch.Tensor) -> torch.Tensor:
        """(B, N) samples at 16-bit scale -> (B, frames, 32), clipped per step."""
        n_frames = (audio.shape[1] - 512) // 160 + 1
        frames = audio.unfold(1, 512, 160)[:, :n_frames]  # B, J, 512
        spec = frames @ self.stft
        real, imag = spec[..., :257], spec[..., 257:]
        db = 10 * torch.log10(torch.clamp((real**2 + imag**2) @ self.mel, min=self.floor))
        # Steps: frames 0..4, then 8 a step (8s-3 .. 8s+4).
        out = db.clone()
        first = db[:, :5]
        out[:, :5] = torch.maximum(first, first.amax(dim=(1, 2), keepdim=True) - 80)
        steps = (n_frames - 5) // 8
        if steps > 0:
            body = db[:, 5 : 5 + 8 * steps].reshape(db.shape[0], steps, 8, 32)
            body = torch.maximum(body, body.amax(dim=(2, 3), keepdim=True) - 80)
            out[:, 5 : 5 + 8 * steps] = body.reshape(db.shape[0], 8 * steps, 32)
            out = out[:, : 5 + 8 * steps]
        else:
            out = out[:, :5]
        return out / 10 + 2

    def embed(self, windows: torch.Tensor) -> torch.Tensor:
        """(W, 76, 32) frames -> (W, 96)."""
        x = windows[:, None]  # W, C=1, T, F
        for spec in self.stages:
            kind = spec["kind"]
            if kind == "conv":
                pf = spec["pf"]
                if pf:
                    x = F.pad(x, (pf, pf, 0, 0))
                bias = getattr(self, spec["b"]) if spec["b"] else None
                x = F.conv2d(x, getattr(self, spec["w"]), bias)
            elif kind == "relu":
                x = F.relu(x)
            elif kind == "affine":
                x = (
                    x * getattr(self, spec["k"])[None, :, None, None]
                    + getattr(self, spec["s"])[None, :, None, None]
                )
            elif kind == "leaky":
                x = F.leaky_relu(x, spec["alpha"])
            elif kind == "max":
                x = torch.clamp(x, min=spec["c"])
            else:
                x = F.max_pool2d(x, (spec["st"], spec["sf"]))
        return x[:, :, 0, 0]

    @torch.no_grad()
    def embeddings(self, audio: torch.Tensor, batch: int = 4096) -> torch.Tensor:
        """(B, N) audio -> (B, steps, 96): the embedding after each step from step 9
        (the first with 76 frames behind it); step k of the result is step 9 + k."""
        spec = self.spectrogram(audio)
        b, j, _ = spec.shape
        # After step s the window is frames [8s-71, 8s+5): from frame 1, every 8.
        if j - 1 < WINDOW:
            return torch.zeros(b, 0, 96, device=audio.device)
        win = spec[:, 1:].unfold(1, WINDOW, 8)  # B, n, 32, 76
        n = win.shape[1]
        win = win.permute(0, 1, 3, 2).reshape(-1, WINDOW, 32)
        out = torch.cat([self.embed(win[i : i + batch]) for i in range(0, len(win), batch)])
        return out.reshape(b, n, 96)

    @torch.no_grad()
    def heads_input(self, audio: torch.Tensor) -> torch.Tensor:
        """(B, N) -> (B, n, 16, 96): what a head reads after each step from step 24."""
        e = self.embeddings(audio)
        if e.shape[1] < FEATURES:
            return torch.zeros(e.shape[0], 0, FEATURES, 96, device=audio.device)
        return e.unfold(1, FEATURES, 1).permute(0, 1, 3, 2)
