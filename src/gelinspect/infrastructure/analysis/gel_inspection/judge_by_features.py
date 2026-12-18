"""基于加权特征得分逐实例判定"""

from pathlib import Path
import csv

import cv2
import numpy as np

from .image_utils import read_image

FILL_WEIGHT = 0.2
HEIGHT_WEIGHT = 0.4
FLATNESS_WEIGHT = 0.4
SCORE_THRESHOLD = 0.6
SCORE_REVIEW_BUFFER = 0.005
FILL_FULL_SCORE_AT = 0.1
HEIGHT_FULL_SCORE_RANGE = (0.45, 0.55)
HEIGHT_ZERO_SCORE_AT = (0.25, 0.75)
CURVATURE_ZERO_SCORE_AT = 0.15
MAX_X_DIST = 120


def _load_instances(mask_dir, stem, frame, cls):
    instances = []
    pattern = f"{stem}_t{frame}_{cls}_inst*.png"
    for path in sorted(Path(mask_dir).glob(pattern)):
        mask_img = read_image(path, cv2.IMREAD_GRAYSCALE)
        if mask_img is None:
            raise ValueError(f"无法读取掩码文件：{path}")

        mask = mask_img > 127
        ys, xs = np.where(mask)
        if not len(xs):
            continue
        instances.append(
            {
                "mask": mask,
                "x": float(xs.mean()),
                "instance": int(path.stem.rsplit("inst", 1)[1]),
            }
        )

    return sorted(instances, key=lambda item: item["x"])


def _get_y_bounds(mask):
    ys = np.where(mask)[0]
    if not len(ys):
        return 0, 0, 0
    y_min, y_max = int(ys.min()), int(ys.max())
    return y_min, y_max, y_max - y_min


def _get_bottom_curvature(mask, tube_w):
    ys, xs = np.where(mask)
    if not len(xs):
        return 0.0

    x_min, x_max = xs.min(), xs.max()
    x_start = int(x_min + (x_max - x_min) * 0.05)
    x_end = int(x_min + (x_max - x_min) * 0.95)
    bottom_by_x = np.full(x_max - x_min + 1, -1, dtype=int)
    np.maximum.at(bottom_by_x, xs - x_min, ys)
    bottom_ys = bottom_by_x[x_start - x_min : x_end - x_min + 1]
    bottom_ys = bottom_ys[bottom_ys >= 0]
    curvature_px = int(bottom_ys.max() - bottom_ys.min()) if len(bottom_ys) else 0
    return float(curvature_px / tube_w) if tube_w > 0 else 0.0


def _tube_width(mask):
    xs = np.where(mask)[1]
    return int(xs.max() - xs.min()) if len(xs) else 0


def _clip_score(value):
    return float(np.clip(value, 0.0, 1.0))


def score_features(fill_ratio, height_norm, curvature):
    """将三个特征归一化到 [0, 1] 并计算加权总分。"""
    fill_score = _clip_score(fill_ratio / FILL_FULL_SCORE_AT)

    height_distance = max(
        HEIGHT_FULL_SCORE_RANGE[0] - height_norm,
        height_norm - HEIGHT_FULL_SCORE_RANGE[1],
        0.0,
    )
    if height_norm < HEIGHT_FULL_SCORE_RANGE[0]:
        height_score = 1.0 - height_distance / (
            HEIGHT_FULL_SCORE_RANGE[0] - HEIGHT_ZERO_SCORE_AT[0]
        )
    elif height_norm > HEIGHT_FULL_SCORE_RANGE[1]:
        height_score = 1.0 - height_distance / (
            HEIGHT_ZERO_SCORE_AT[1] - HEIGHT_FULL_SCORE_RANGE[1]
        )
    else:
        height_score = 1.0
    height_score = _clip_score(height_score)
    flatness_score = _clip_score(1.0 - curvature / CURVATURE_ZERO_SCORE_AT)
    total_score = (
        FILL_WEIGHT * fill_score + HEIGHT_WEIGHT * height_score + FLATNESS_WEIGHT * flatness_score
    )
    return fill_score, height_score, flatness_score, total_score


def classify_score(score):
    """根据判定阈值返回阳性或阴性。"""
    return "positive" if score > SCORE_THRESHOLD else "negative"


def _masks_overlap(gel_mask, tube_mask) -> bool:
    return bool(
        gel_mask.shape == tube_mask.shape and np.any(np.logical_and(gel_mask, tube_mask))
    )


def run_judge(mask_dir, output_csv, sample_stems):
    """根据同一样本的 t0/t2 掩码判定，写入 CSV 并返回行列表"""
    mask_dir = Path(mask_dir)
    output_csv = Path(output_csv)
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    rows = []

    for stem in sorted(sample_stems):
        gels_t0 = _load_instances(mask_dir, stem, 0, "gel")
        gels_t2 = _load_instances(mask_dir, stem, 2, "gel")
        tubes_t0 = _load_instances(mask_dir, stem, 0, "tube")
        tubes_t2 = _load_instances(mask_dir, stem, 2, "tube")
        used_t2 = set()
        tubes_with_gel = set()
        gel_tube_matches = {}
        tube_gel_candidates = sorted(
            (
                (
                    0 if _masks_overlap(gel["mask"], tube["mask"]) else 1,
                    abs(tube["x"] - gel["x"]),
                    gel_index,
                    tube_index,
                )
                for gel_index, gel in enumerate(gels_t0)
                for tube_index, tube in enumerate(tubes_t0)
                if abs(tube["x"] - gel["x"]) < MAX_X_DIST
            ),
        )
        matched_gels, matched_tubes = set(), set()
        for _, _, gel_index, tube_index in tube_gel_candidates:
            if gel_index not in matched_gels and tube_index not in matched_tubes:
                gel_tube_matches[gel_index] = tube_index
                matched_gels.add(gel_index)
                matched_tubes.add(tube_index)

        for gel_position, gel_t0 in enumerate(gels_t0, start=1):
            tube_index = gel_tube_matches.get(gel_position - 1)
            if tube_index is not None:
                tube_t0 = tubes_t0[tube_index]
                position = tube_index + 1
                tubes_with_gel.add(tube_index)
            else:
                tube_t0 = None
                position = len(tubes_t0) + gel_position

            best_j, best_dist = -1, float("inf")
            for j, gel_t2 in enumerate(gels_t2):
                if j in used_t2:
                    continue
                dist = abs(gel_t0["x"] - gel_t2["x"])
                if dist < best_dist:
                    best_j, best_dist = j, dist

            gel_t2 = gels_t2[best_j] if best_j >= 0 and best_dist < MAX_X_DIST else None
            if gel_t2 is not None:
                used_t2.add(best_j)

            if gel_t2 is not None and tubes_t2:
                gel_t2_mask = gel_t2["mask"]
                gel_t2_x = gel_t2["x"]
                tube_t2_candidates = [
                    tube for tube in tubes_t2 if abs(tube["x"] - gel_t2_x) < MAX_X_DIST
                ]
                tube_t2 = (
                    min(
                        tube_t2_candidates,
                        key=lambda tube: (
                            0 if _masks_overlap(gel_t2_mask, tube["mask"]) else 1,
                            abs(tube["x"] - gel_t2_x),
                        ),
                    )
                    if tube_t2_candidates
                    else None
                )
            else:
                tube_t2 = None

            fill_t0 = height_norm = curvature = None
            fill_score = height_score = flatness_score = total_score = None
            prediction, reason = "negative", ""
            review_required = False
            if gel_t2 is None:
                reason = "t2帧未检测到匹配凝胶，判为阴性"
            elif tube_t0 is None and tube_t2 is None:
                review_required = True
                reason = "试管掩码缺失，无法计算判读得分，暂判阴性，需人工复核"
            elif tube_t0 is None or tube_t2 is None:
                review_required = True
                reason = "单帧试管掩码缺失，无法计算判读得分，暂判阴性，需人工复核"
            else:
                gel_area = int(gel_t0["mask"].sum())
                tube_area = int(tube_t0["mask"].sum())
                tube_w = _tube_width(tube_t2["mask"])
                if tube_area <= 0 or tube_w <= 0:
                    review_required = True
                    reason = "试管掩码几何基准无效，无法计算判读得分，暂判阴性，需人工复核"
                else:
                    fill_t0 = gel_area / tube_area
                    _, _, height = _get_y_bounds(gel_t2["mask"])
                    height_norm = height / tube_w
                    curvature = _get_bottom_curvature(gel_t2["mask"], tube_w)
                    fill_score, height_score, flatness_score, raw_score = score_features(
                        fill_t0, height_norm, curvature
                    )
                    total_score = round(raw_score, 4)
                    prediction = classify_score(raw_score)
                    lower_bound = SCORE_THRESHOLD - SCORE_REVIEW_BUFFER
                    upper_bound = SCORE_THRESHOLD + SCORE_REVIEW_BUFFER
                    review_required = lower_bound <= raw_score <= upper_bound
                    if review_required:
                        reason = (
                            f"综合得分 {total_score:.2f} 落在复核区间 "
                            f"[{SCORE_THRESHOLD - SCORE_REVIEW_BUFFER:.2f}, "
                            f"{SCORE_THRESHOLD + SCORE_REVIEW_BUFFER:.2f}]，"
                            f"判为{'阳性' if prediction == 'positive' else '阴性'}，需人工复核"
                        )
                    else:
                        reason = (
                            f"综合得分 {total_score:.2f} "
                            f"{'大于' if prediction == 'positive' else '不大于'}判定阈值 "
                            f"{SCORE_THRESHOLD:.2f}，"
                            f"判为{'阳性' if prediction == 'positive' else '阴性'}"
                        )

            rows.append(
                {
                    "stem": stem,
                    "position": position,
                    "tube_instance": tube_t0["instance"] if tube_t0 is not None else "",
                    "t0_instance": gel_t0["instance"],
                    "t2_instance": gel_t2["instance"] if gel_t2 is not None else "",
                    "gel_area_t0": int(gel_t0["mask"].sum()),
                    "fill_ratio_t0": round(fill_t0, 4) if fill_t0 is not None else "",
                    "height_norm_t2": round(height_norm, 4) if height_norm is not None else "",
                    "curvature_t2": round(curvature, 4) if curvature is not None else "",
                    "fill_score": round(fill_score, 4) if fill_score is not None else "",
                    "height_score": round(height_score, 4) if height_score is not None else "",
                    "flatness_score": round(flatness_score, 4)
                    if flatness_score is not None
                    else "",
                    "score": round(total_score, 4) if total_score is not None else "",
                    "prediction": prediction,
                    "review_required": review_required,
                    "reason": reason,
                }
            )

        for tube_index, tube_t0 in enumerate(tubes_t0):
            if tube_index in tubes_with_gel:
                continue
            rows.append(
                {
                    "stem": stem,
                    "position": tube_index + 1,
                    "tube_instance": tube_t0["instance"],
                    "t0_instance": "",
                    "t2_instance": "",
                    "gel_area_t0": 0,
                    "fill_ratio_t0": "",
                    "height_norm_t2": "",
                    "curvature_t2": "",
                    "fill_score": "",
                    "height_score": "",
                    "flatness_score": "",
                    "score": "",
                    "prediction": "negative",
                    "review_required": False,
                    "reason": "未检测到凝胶，判为阴性",
                }
            )

    rows.sort(key=lambda row: (row["stem"], row["position"]))

    fieldnames = [
        "stem",
        "position",
        "tube_instance",
        "t0_instance",
        "t2_instance",
        "gel_area_t0",
        "fill_ratio_t0",
        "height_norm_t2",
        "curvature_t2",
        "fill_score",
        "height_score",
        "flatness_score",
        "score",
        "prediction",
        "review_required",
        "reason",
    ]
    with open(output_csv, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    return rows
