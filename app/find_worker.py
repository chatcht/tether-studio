"""SigLIP2 similarity and InsightFace identities for the Find page.

Run with the project virtualenv, not the web process. One JSON object per
line on stdin, one JSON object per line on stdout.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("OMP_NUM_THREADS", "4")

import numpy as np
import onnxruntime as ort
import torch
from PIL import Image
from transformers import AutoModel, AutoProcessor

SIGLIP = "google/siglip2-base-patch16-224"
DET_SIZE = 640
TEMPLATE = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float32,
)


def _reply(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def _pool(out) -> list[float]:
    tensor = getattr(out, "pooler_output", None)
    if tensor is None and isinstance(out, tuple):
        tensor = out[0]
    if tensor is None:
        tensor = out
    vector = tensor.detach().float().cpu().numpy().reshape(-1)
    norm = float(np.linalg.norm(vector))
    if norm > 0:
        vector = vector / norm
    return [round(float(value), 5) for value in vector]


def _anchors(stride: int) -> np.ndarray:
    cells = DET_SIZE // stride
    ys, xs = np.mgrid[:cells, :cells]
    centers = np.stack([xs, ys], axis=-1).reshape(-1, 2).astype(np.float32) * stride
    return np.repeat(centers, 2, axis=0)


def _distance_box(points: np.ndarray, distance: np.ndarray) -> np.ndarray:
    return np.stack(
        [
            points[:, 0] - distance[:, 0],
            points[:, 1] - distance[:, 1],
            points[:, 0] + distance[:, 2],
            points[:, 1] + distance[:, 3],
        ],
        axis=-1,
    )


def _distance_points(points: np.ndarray, distance: np.ndarray) -> np.ndarray:
    coords = []
    for index in range(0, distance.shape[1], 2):
        coords.append(points[:, 0] + distance[:, index])
        coords.append(points[:, 1] + distance[:, index + 1])
    return np.stack(coords, axis=-1)


def _nms(boxes: np.ndarray, scores: np.ndarray, limit: float = 0.4) -> list[int]:
    if len(boxes) == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0, x2 - x1) * np.maximum(0, y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size:
        current = int(order[0])
        keep.append(current)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[current], x1[rest])
        yy1 = np.maximum(y1[current], y1[rest])
        xx2 = np.minimum(x2[current], x2[rest])
        yy2 = np.minimum(y2[current], y2[rest])
        inter = np.maximum(0, xx2 - xx1) * np.maximum(0, yy2 - yy1)
        union = areas[current] + areas[rest] - inter
        order = rest[inter / np.maximum(union, 1e-6) <= limit]
    return keep


def _umeyama(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
    count = src.shape[0]
    mu_src = src.mean(axis=0)
    mu_dst = dst.mean(axis=0)
    src_c = src - mu_src
    dst_c = dst - mu_dst
    var_src = float((src_c ** 2).sum() / count)
    cov = (dst_c.T @ src_c) / count
    u, s, vt = np.linalg.svd(cov)
    rotation = u @ vt
    if np.linalg.det(rotation) < 0:
        vt[-1, :] *= -1
        s = s.copy()
        s[-1] *= -1
        rotation = u @ vt
    scale = float(np.sum(s) / var_src) if var_src > 0 else 1.0
    shift = mu_dst - scale * (rotation @ mu_src)
    matrix = np.zeros((2, 3), dtype=np.float64)
    matrix[:, :2] = scale * rotation
    matrix[:, 2] = shift
    return matrix


class Models:
    def __init__(self) -> None:
        torch.set_num_threads(4)
        model_dir = Path(os.environ["FIND_MODEL_DIR"])
        self.processor = AutoProcessor.from_pretrained(SIGLIP)
        self.siglip = AutoModel.from_pretrained(SIGLIP)
        self.siglip.eval()
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self.detect = ort.InferenceSession(str(model_dir / "det_500m.onnx"), options, providers=["CPUExecutionProvider"])
        self.recognize = ort.InferenceSession(str(model_dir / "w600k_mbf.onnx"), options, providers=["CPUExecutionProvider"])
        self.det_input = self.detect.get_inputs()[0].name
        self.rec_input = self.recognize.get_inputs()[0].name

    def text(self, text: str) -> list[float]:
        inputs = self.processor(text=[text], return_tensors="pt", padding="max_length", truncation=True, max_length=64)
        with torch.inference_mode():
            out = self.siglip.get_text_features(
                input_ids=inputs["input_ids"],
                attention_mask=inputs.get("attention_mask"),
            )
        return _pool(out)

    def image(self, path: str) -> list[float]:
        image = Image.open(path).convert("RGB")
        inputs = self.processor(images=image, return_tensors="pt")
        tensors = {key: value for key, value in inputs.items() if torch.is_tensor(value)}
        with torch.inference_mode():
            out = self.siglip.get_image_features(**tensors)
        return _pool(out)

    def faces(self, path: str) -> list[dict]:
        image = Image.open(path).convert("RGB")
        width, height = image.size
        scale = min(DET_SIZE / width, DET_SIZE / height)
        resized = image.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.BILINEAR)
        canvas = Image.new("RGB", (DET_SIZE, DET_SIZE), (0, 0, 0))
        pad_x = (DET_SIZE - resized.width) // 2
        pad_y = (DET_SIZE - resized.height) // 2
        canvas.paste(resized, (pad_x, pad_y))
        array = np.asarray(canvas).astype(np.float32)
        blob = np.transpose((array - 127.5) / 128.0, (2, 0, 1))[None, ...]
        outputs = self.detect.run(None, {self.det_input: blob})
        found_boxes = []
        found_scores = []
        found_points = []
        strides = (8, 16, 32)
        for index, stride in enumerate(strides):
            score = outputs[index].reshape(-1)
            distance = outputs[index + 3] * stride
            landmarks = outputs[index + 6] * stride
            centers = _anchors(stride)
            keep = np.where(score >= 0.5)[0]
            if keep.size == 0:
                continue
            decoded = _distance_box(centers, distance)[keep]
            decoded_points = _distance_points(centers, landmarks)[keep]
            found_boxes.append(decoded)
            found_scores.append(score[keep])
            found_points.append(decoded_points)
        if not found_boxes:
            return []
        all_boxes = np.concatenate(found_boxes, axis=0)
        all_scores = np.concatenate(found_scores, axis=0)
        all_points = np.concatenate(found_points, axis=0)
        chosen = _nms(all_boxes, all_scores)[:4]
        faces = []
        for index in chosen:
            landmarks = all_points[index].reshape(5, 2).astype(np.float32)
            matrix = _umeyama(TEMPLATE, landmarks)
            aligned = canvas.transform(
                (112, 112),
                Image.AFFINE,
                (matrix[0, 0], matrix[0, 1], matrix[0, 2], matrix[1, 0], matrix[1, 1], matrix[1, 2]),
                resample=Image.BILINEAR,
            )
            face = np.asarray(aligned).astype(np.float32)
            face_blob = np.transpose((face - 127.5) / 128.0, (2, 0, 1))[None, ...]
            embedding = self.recognize.run(None, {self.rec_input: face_blob})[0].reshape(-1)
            norm = float(np.linalg.norm(embedding))
            if norm > 0:
                embedding = embedding / norm
            box = all_boxes[index]
            area = max(0.0, float(box[2] - box[0])) * max(0.0, float(box[3] - box[1]))
            faces.append({"embedding": [round(float(value), 5) for value in embedding], "area": area})
        faces.sort(key=lambda face: face["area"], reverse=True)
        return [{"embedding": face["embedding"]} for face in faces]


def main() -> None:
    try:
        models = Models()
    except Exception as err:
        _reply({"ready": False, "error": str(err)})
        return
    _reply({"ready": True})
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            request = json.loads(text)
            op = request.get("op")
            if op == "text":
                _reply({"id": request.get("id"), "vector": models.text(str(request.get("text") or ""))})
            elif op == "photo":
                path = str(request.get("path") or "")
                _reply({"id": request.get("id"), "vector": models.image(path), "faces": models.faces(path)})
            else:
                _reply({"id": request.get("id"), "error": "Unknown request."})
        except Exception as err:
            _reply({"id": request.get("id") if "request" in locals() else None, "error": str(err)})


if __name__ == "__main__":
    main()
