"""ONNX Runtime 逐实例掩码生成。"""

from __future__ import annotations

import ast
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import threading

import cv2
import numpy as np
import onnxruntime as ort

from .image_utils import read_image, write_image


def _mask_iou(m1, m2):
    inter = np.logical_and(m1, m2).sum()
    union = np.logical_or(m1, m2).sum()
    return inter / union if union > 0 else 0.0


def _merge_tube_fragments(tubes):
    """Merge horizontally adjacent mask fragments belonging to the same tube."""
    if len(tubes) < 2:
        return tubes

    candidates, widths = [], []
    for item in tubes:
        ys, xs = np.nonzero(item["mask"])
        if len(xs):
            candidates.append((float(xs.mean()), item))
            widths.append(int(xs.max() - xs.min() + 1))
    if len(candidates) < 2:
        return tubes

    max_center_distance = float(np.median(widths)) * 0.5
    candidates.sort(key=lambda candidate: candidate[0])

    groups = []
    for center_x, item in candidates:
        if not groups or center_x - groups[-1][0][0] > max_center_distance:
            groups.append([])
        groups[-1].append((center_x, item))

    merged = []
    for group in groups:
        items = [item for _, item in group]
        if len(items) == 1:
            merged.append(items[0])
            continue
        merged.append(
            {
                "mask": np.logical_or.reduce([item["mask"] for item in items]),
                "conf": max(item["conf"] for item in items),
                "index": items[0]["index"],
            }
        )
    return merged


def _filter_duplicate_gels_by_tube(gels, tubes):
    """Keep only the highest-confidence gel candidate at each tube's horizontal position."""
    if len(gels) < 2:
        return gels

    reference_masks = tubes or gels
    widths = []
    for item in reference_masks:
        xs = np.flatnonzero(item["mask"].any(axis=0))
        if len(xs):
            widths.append(xs[-1] - xs[0] + 1)
    if not widths:
        return gels

    max_center_distance = float(np.median(widths)) * 0.5
    candidates = []
    for item in gels:
        candidates.append((float(np.nonzero(item["mask"])[1].mean()), item))
    candidates.sort(key=lambda candidate: candidate[0])

    groups = []
    for center_x, item in candidates:
        if not groups or center_x - groups[-1][0][0] > max_center_distance:
            groups.append([])
        groups[-1].append((center_x, item))

    return [max(group, key=lambda candidate: candidate[1]["conf"])[1] for group in groups]


def _inference_providers(device):
    if str(device).lower() in {"cpu", "-1"}:
        return ["CPUExecutionProvider"]
    if "CUDAExecutionProvider" not in ort.get_available_providers():
        return ["CPUExecutionProvider"]
    if sys.platform == "linux":
        for library in ("libcudnn.so.9", "libcudart.so.12", "libcublas.so.12"):
            try:
                ctypes.CDLL(library)
            except OSError:
                print(f"{library} unavailable; using CPUExecutionProvider", flush=True)
                return ["CPUExecutionProvider"]

    device_str = str(device).strip()
    if device_str.lower() == "auto":
        device_id = 0
    else:
        if device_str.lower().startswith("cuda:"):
            device_str = device_str.partition(":")[2]
        device_id = int(device_str.split(",")[0])
    return [("CUDAExecutionProvider", {"device_id": device_id}), "CPUExecutionProvider"]


def _image_paths(source):
    if isinstance(source, (str, Path)):
        source = Path(source)
        if source.is_dir():
            paths = sorted(
                path
                for path in source.iterdir()
                if path.suffix.lower()
                in {".bmp", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
            )
        elif source.is_file():
            paths = [source]
        else:
            raise FileNotFoundError(f"预测图像不存在：{source}")
    else:
        paths = [Path(path) for path in source]

    if not paths:
        raise ValueError(f"没有可预测的图像：{source}")
    return paths


def _letterbox(image, shape):
    height, width = image.shape[:2]
    target_height, target_width = shape
    ratio = min(target_height / height, target_width / width)
    resized_width, resized_height = round(width * ratio), round(height * ratio)
    resized = cv2.resize(image, (resized_width, resized_height), interpolation=cv2.INTER_LINEAR)
    pad_width, pad_height = (target_width - resized_width) / 2, (target_height - resized_height) / 2
    left, right = round(pad_width - 0.1), round(pad_width + 0.1)
    top, bottom = round(pad_height - 0.1), round(pad_height + 0.1)
    padded = cv2.copyMakeBorder(
        resized,
        top,
        bottom,
        left,
        right,
        cv2.BORDER_CONSTANT,
        value=(114, 114, 114),
    )
    return padded, ratio, left, top


def _decode_detections(prediction, proto, names, conf, iou):
    mask_dim = proto.shape[0]
    class_count = len(names)
    feature_count = 4 + class_count + mask_dim
    prediction = np.squeeze(prediction, axis=0)
    if prediction.shape[0] == feature_count:
        prediction = prediction.T
    elif prediction.shape[1] != feature_count:
        raise ValueError(
            f"ONNX 分割输出形状无效：{prediction.shape}，"
            f"模型元数据声明 {class_count} 个类别和 {mask_dim} 个掩码系数"
        )

    class_scores = prediction[:, 4 : 4 + class_count]
    class_ids = class_scores.argmax(axis=1)
    scores = class_scores[np.arange(len(class_scores)), class_ids]
    keep = scores > conf
    if not np.any(keep):
        return np.empty((0, 6 + mask_dim), dtype=np.float32)

    prediction = prediction[keep]
    scores = scores[keep]
    class_ids = class_ids[keep]
    center_x, center_y, box_width, box_height = prediction[:, :4].T
    boxes = np.column_stack(
        (
            center_x - box_width / 2,
            center_y - box_height / 2,
            center_x + box_width / 2,
            center_y + box_height / 2,
        )
    )

    detections = []
    for class_id in np.unique(class_ids):
        class_indices = np.flatnonzero(class_ids == class_id)
        class_boxes = boxes[class_indices]
        cv_boxes = [
            [float(x1), float(y1), float(x2 - x1), float(y2 - y1)] for x1, y1, x2, y2 in class_boxes
        ]
        kept = cv2.dnn.NMSBoxes(
            cv_boxes,
            scores[class_indices].astype(float).tolist(),
            conf,
            iou,
        )
        if len(kept):
            detections.extend(class_indices[np.asarray(kept).reshape(-1)].tolist())

    if not detections:
        return np.empty((0, 6 + mask_dim), dtype=np.float32)

    detections = np.asarray(detections)
    order = np.argsort(scores[detections])[::-1][:300]
    detections = detections[order]
    return np.column_stack(
        (
            boxes[detections],
            scores[detections],
            class_ids[detections],
            prediction[detections, 4 + class_count :],
        )
    ).astype(np.float32)


def _restore_masks(proto, coefficients, boxes, original_shape):
    height, width = original_shape
    channels, mask_height, mask_width = proto.shape
    logits = coefficients @ proto.reshape(channels, -1)
    logits = logits.reshape(-1, mask_height, mask_width)

    gain = min(mask_height / height, mask_width / width)
    pad_width = (mask_width - round(width * gain)) / 2
    pad_height = (mask_height - round(height * gain)) / 2
    left, top = round(pad_width - 0.1), round(pad_height - 0.1)
    right, bottom = left + round(width * gain), top + round(height * gain)
    crop_w = max(1, right - left)
    crop_h = max(1, bottom - top)
    scale_x = crop_w / max(1, width)
    scale_y = crop_h / max(1, height)

    masks = []
    for mask_logits, (x1, y1, x2, y2) in zip(logits, boxes):
        mask = np.zeros((height, width), dtype=np.uint8)
        ix1 = max(0, min(width, int(np.ceil(x1))))
        iy1 = max(0, min(height, int(np.ceil(y1))))
        ix2 = max(0, min(width, int(np.ceil(x2))))
        iy2 = max(0, min(height, int(np.ceil(y2))))
        if ix2 <= ix1 or iy2 <= iy1:
            masks.append(mask)
            continue

        px1 = max(left, min(right - 1, int(np.floor(left + ix1 * scale_x))))
        py1 = max(top, min(bottom - 1, int(np.floor(top + iy1 * scale_y))))
        px2 = max(px1 + 1, min(right, int(np.ceil(left + ix2 * scale_x))))
        py2 = max(py1 + 1, min(bottom, int(np.ceil(top + iy2 * scale_y))))
        scaled = cv2.resize(
            mask_logits[py1:py2, px1:px2],
            (ix2 - ix1, iy2 - iy1),
            interpolation=cv2.INTER_LINEAR,
        )
        mask[iy1:iy2, ix1:ix2] = (scaled > 0).astype(np.uint8)
        masks.append(mask)

    return np.stack(masks)


@dataclass(frozen=True, slots=True)
class OnnxSessionBundle:
    """可复用的 ONNX Runtime 推理会话及其模型元数据。"""

    session: ort.InferenceSession
    input_name: str
    input_height: int
    input_width: int
    output_names: list[str]
    names: dict[int, str]
    provider: str
    lock: threading.Lock | None = None


def load_onnx_session(
    model_path: str | Path,
    device: int | str = 0,
    intra_op_num_threads: int | None = None,
) -> OnnxSessionBundle:
    """加载 ONNX 模型并返回可跨批次复用的会话束。"""
    model_path = Path(model_path)
    if model_path.suffix.lower() != ".onnx":
        raise ValueError(f"gel_inspection 只支持 ONNX 模型：{model_path}")

    providers = _inference_providers(device)
    sess_options = ort.SessionOptions()
    sess_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    if intra_op_num_threads is not None:
        sess_options.intra_op_num_threads = int(intra_op_num_threads)
    elif providers == ["CPUExecutionProvider"]:
        sess_options.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 4) // 2))
    session = ort.InferenceSession(str(model_path), sess_options=sess_options, providers=providers)
    provider = session.get_providers()[0]
    print(f"ONNX Runtime inference provider: {provider}", flush=True)
    input_meta = session.get_inputs()[0]
    input_shape = input_meta.shape
    if len(input_shape) != 4 or input_shape[1] != 3:
        raise ValueError(f"ONNX 模型输入形状不受支持：{input_shape}")
    input_height = input_shape[2] if isinstance(input_shape[2], int) else 640
    input_width = input_shape[3] if isinstance(input_shape[3], int) else 640
    metadata = session.get_modelmeta().custom_metadata_map
    try:
        names = ast.literal_eval(metadata["names"])
    except (KeyError, SyntaxError, ValueError) as error:
        raise ValueError("ONNX 模型缺少有效的类别名称元数据（names）") from error
    if not isinstance(names, dict) or not names:
        raise ValueError("ONNX 模型类别名称元数据（names）必须是非空字典")
    names = {int(class_id): str(name) for class_id, name in names.items()}
    output_names = [output.name for output in session.get_outputs()]
    if len(output_names) < 2:
        raise ValueError(f"ONNX 分割模型必须至少有两个输出，当前为 {output_names}")

    return OnnxSessionBundle(
        session=session,
        input_name=input_meta.name,
        input_height=input_height,
        input_width=input_width,
        output_names=output_names,
        names=names,
        provider=provider,
        lock=threading.Lock() if provider == "CUDAExecutionProvider" else None,
    )


def run_predict(
    model_path,
    source,
    mask_dir,
    conf=0.3,
    nms_iou=0.7,
    iou_dup_thres=0.7,
    min_area_ratio=0.001,
    device=0,
    session_bundle: OnnxSessionBundle | None = None,
):
    """使用 ONNX Runtime 执行实例分割并保存掩码。"""
    bundle = (
        session_bundle
        if session_bundle is not None
        else load_onnx_session(model_path, device=device)
    )
    session = bundle.session
    input_name = bundle.input_name
    input_height = bundle.input_height
    input_width = bundle.input_width
    output_names = bundle.output_names
    names = bundle.names

    mask_dir = Path(mask_dir)
    mask_dir.mkdir(parents=True, exist_ok=True)
    image_paths = _image_paths(source)

    saved = 0
    for image_path in image_paths:
        image = read_image(image_path)
        if image is None:
            raise OSError(f"无法读取预测图像：{image_path}")
        original_height, original_width = image.shape[:2]
        padded, ratio, pad_left, pad_top = _letterbox(image, (input_height, input_width))
        tensor = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB).transpose(2, 0, 1)
        tensor = np.ascontiguousarray(tensor[None], dtype=np.float32) / 255.0

        if bundle.lock is not None:
            with bundle.lock:
                outputs = session.run(output_names[:2], {input_name: tensor})
        else:
            outputs = session.run(output_names[:2], {input_name: tensor})
        proto = outputs[1][0]
        detections = _decode_detections(outputs[0], proto, names, conf, nms_iou)
        if not len(detections):
            continue

        boxes = detections[:, :4].copy()
        boxes[:, [0, 2]] = (boxes[:, [0, 2]] - pad_left) / ratio
        boxes[:, [1, 3]] = (boxes[:, [1, 3]] - pad_top) / ratio
        boxes[:, [0, 2]] = boxes[:, [0, 2]].clip(0, original_width)
        boxes[:, [1, 3]] = boxes[:, [1, 3]].clip(0, original_height)
        masks = _restore_masks(proto, detections[:, 6:], boxes, (original_height, original_width))
        min_area = int(original_height * original_width * min_area_ratio)

        by_class = {}
        for index, mask in enumerate(masks):
            if int(mask.sum()) < min_area:
                continue
            class_id = int(detections[index, 5])
            by_class.setdefault(class_id, []).append(
                {"mask": mask, "conf": float(detections[index, 4]), "index": index}
            )

        gel_class_id = next((class_id for class_id, name in names.items() if name == "gel"), None)
        tube_class_id = next((class_id for class_id, name in names.items() if name == "tube"), None)
        if tube_class_id in by_class:
            by_class[tube_class_id] = _merge_tube_fragments(by_class[tube_class_id])
        if gel_class_id in by_class and tube_class_id is not None:
            by_class[gel_class_id] = _filter_duplicate_gels_by_tube(
                by_class[gel_class_id], by_class.get(tube_class_id, [])
            )

        stem = f"{image_path.parent.name}_{image_path.stem}"
        for class_id, items in by_class.items():
            class_name = names[class_id]
            items.sort(key=lambda item: item["conf"], reverse=True)
            kept = []
            for item in items:
                if any(
                    _mask_iou(item["mask"], existing["mask"]) > iou_dup_thres for existing in kept
                ):
                    continue
                kept.append(item)

            for index, item in enumerate(kept):
                mask_path = mask_dir / f"{stem}_{class_name}_inst{index}.png"
                if not write_image(mask_path, item["mask"] * 255):
                    raise OSError(f"保存掩膜失败：{mask_path}")
                saved += 1

    return {"saved_masks": saved, "mask_dir": str(mask_dir)}
