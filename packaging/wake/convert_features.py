"""Builds arcee/data/wake/features.npz from openWakeWord's feature models (decision 0021).

openWakeWord's melspectrogram.onnx and embedding_model.onnx (Google's speech_embedding,
Apache 2.0) turn audio into 96-number embeddings every 80 ms. Arcee runs them with
numpy alone (arcee/wake_model.py), so this keeps only their weights, as plain arrays,
and the embedding network's layers as a short list of stages. Run once, with `onnx`
installed (not an Arcee dependency):

    python packaging/wake/convert_features.py melspectrogram.onnx embedding_model.onnx

The models are in the openwakeword package (resources/models) or its v0.5.1 release.
"""

import json
import sys
from pathlib import Path

import numpy as np
import onnx
from onnx import helper, numpy_helper

OUT = Path(__file__).resolve().parents[2] / "arcee" / "data" / "wake" / "features.npz"


def _tensors(model: onnx.ModelProto) -> dict[str, np.ndarray]:
    tensors = {t.name: numpy_helper.to_array(t) for t in model.graph.initializer}
    for node in model.graph.node:
        if node.op_type == "Constant":
            tensors[node.output[0]] = numpy_helper.to_array(
                helper.get_attribute_value(node.attribute[0])
            )
    return tensors


def _attrs(node: onnx.NodeProto) -> dict[str, object]:
    return {a.name: helper.get_attribute_value(a) for a in node.attribute}


def melspec(path: str) -> dict[str, np.ndarray]:
    model = onnx.load(path)
    t = _tensors(model)
    convs = [n for n in model.graph.node if n.op_type == "Conv"]
    matmul = next(n for n in model.graph.node if n.op_type == "MatMul")
    clip = next(n for n in model.graph.node if n.op_type == "Clip")
    return {
        "stft_real": t[convs[0].input[1]][:, 0, :].T.astype(np.float32),  # 512 x 257
        "stft_imag": t[convs[1].input[1]][:, 0, :].T.astype(np.float32),
        "mel": t[matmul.input[1]].astype(np.float32),  # 257 x 32
        "power_floor": np.float32(t[clip.input[1]]),
    }


def embedding(path: str) -> tuple[list[dict[str, object]], dict[str, np.ndarray]]:
    model = onnx.load(path)
    t = _tensors(model)
    stages: list[dict[str, object]] = []
    arrays: dict[str, np.ndarray] = {}
    freq_pad = 0
    for node in model.graph.node:
        op, a, ins = node.op_type, _attrs(node), list(node.input)
        if op == "Pad":  # (N, T, F, 1): the frequency axis, before the first conv
            pads = [int(p) for p in t[ins[1]]]
            assert pads[1] == pads[5] == 0, "time must not be padded"
            freq_pad = pads[2]
        elif op == "Conv":
            n = len(stages)
            w = t[ins[1]].astype(np.float32)
            pads = list(a.get("pads", [0, 0, 0, 0]))  # type: ignore[arg-type]
            assert pads[0] == pads[2] == 0, "time must not be padded"
            assert list(a.get("strides", [1, 1])) == [1, 1]  # type: ignore[arg-type]
            arrays[f"w{n}"] = w
            if len(ins) > 2 and ins[2]:
                arrays[f"b{n}"] = t[ins[2]].astype(np.float32)
            stages.append(
                {
                    "kind": "conv",
                    "w": f"w{n}",
                    "b": f"b{n}" if f"b{n}" in arrays else "",
                    "pf": int(pads[1]) or freq_pad,
                }
            )
            freq_pad = 0
        elif op == "Relu":
            stages.append({"kind": "relu"})
        elif op == "BatchNormalization":
            n = len(stages)
            scale, bias, mean, var = (t[i].astype(np.float64) for i in ins[1:])
            k = scale / np.sqrt(var + float(a.get("epsilon", 1e-5)))  # type: ignore[arg-type]
            arrays[f"k{n}"] = k.astype(np.float32)
            arrays[f"s{n}"] = (bias - mean * k).astype(np.float32)
            stages.append({"kind": "affine", "k": f"k{n}", "s": f"s{n}"})
        elif op == "LeakyRelu":
            stages.append({"kind": "leaky", "alpha": float(a.get("alpha", 0.01))})  # type: ignore[arg-type]
        elif op == "Max":
            stages.append({"kind": "max", "c": float(t[ins[1]].ravel()[0])})
        elif op == "MaxPool":
            st = list(a.get("strides", [1, 1]))  # type: ignore[arg-type]
            assert list(a["kernel_shape"]) == st  # type: ignore[arg-type]
            stages.append({"kind": "pool", "st": int(st[0]), "sf": int(st[1])})
        elif op != "Reshape":
            raise ValueError(f"unexpected op {op}")
    return stages, arrays


def main() -> None:
    mel_path, emb_path = sys.argv[1], sys.argv[2]
    stages, arrays = embedding(emb_path)
    out = {**melspec(mel_path), **arrays, "stages": np.array(json.dumps(stages))}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(OUT, **out)
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KB, {len(stages)} stages)")


if __name__ == "__main__":
    main()
