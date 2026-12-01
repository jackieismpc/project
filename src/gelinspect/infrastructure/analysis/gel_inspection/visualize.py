"""逐实例判定可视化，按 x 坐标排序编号"""

from pathlib import Path
import csv

import cv2
import numpy as np

from .image_utils import read_image, resolve_frame_path, write_image

_COLOR = {"positive": (0, 200, 0), "negative": (0, 0, 220), "REVIEW": (0, 200, 255)}
_MASK_COLOR = (255, 0, 0)
_ALPHA = 0.35


def _load_mask(path):
    if not path.exists():
        return None
    img = read_image(path, cv2.IMREAD_GRAYSCALE)
    return None if img is None else img > 127


def _x_center(mask):
    ys, xs = np.where(mask)
    return float(xs.mean()) if len(xs) else float("inf")


def _draw(img, mask, color, label):
    overlay = img.copy()
    overlay[mask > 0] = color
    img = cv2.addWeighted(overlay, _ALPHA, img, 1 - _ALPHA, 0)
    contours, _ = cv2.findContours(
        (mask * 255).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
    )
    cv2.drawContours(img, contours, -1, color, 2)
    if contours:
        x, y, w, h = cv2.boundingRect(max(contours, key=cv2.contourArea))
        tx, ty = max(x + w // 2 - 40, 2), max(y - 6, 14)
        # cv2.putText(img, label, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3) # 黑色描边
        cv2.putText(img, label, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 3)
    return img


def _crop_tube(image, mask):
    if mask.shape != image.shape[:2]:
        mask = cv2.resize(
            mask.astype(np.uint8),
            (image.shape[1], image.shape[0]),
            interpolation=cv2.INTER_NEAREST,
        ).astype(bool)
    xs = np.where(mask)[1]
    if not len(xs):
        raise ValueError("试管掩码为空，无法裁剪试管图像")

    x1, x2 = int(xs.min()), int(xs.max()) + 1
    pad_x = max(2, round((x2 - x1) * 0.05))
    x1, x2 = max(0, x1 - pad_x), min(image.shape[1], x2 + pad_x)
    return image[:, x1:x2]


def _save_tube_crops(source_dir, tube_crops_dir, tube_correspondence):
    crop_paths = {}
    for sample in tube_correspondence:
        stem = sample["stem"]
        sample_dir = source_dir / stem
        sample_crops_dir = tube_crops_dir / stem
        t_pre_path = Path(sample["t_pre_image_path"]) if sample["t_pre_image_path"] else None
        t0_path = resolve_frame_path(sample_dir, "t0")

        images = {
            "t_pre": read_image(t_pre_path) if t_pre_path else None,
            "t0": read_image(t0_path),
        }
        for frame, image in images.items():
            if image is None:
                frame_path = t_pre_path if frame == "t_pre" else t0_path
                if frame_path is not None:
                    raise ValueError(f"无法读取试管裁剪原图：{frame_path}")

        for tube in sample["tubes"]:
            pre_tube, t0_tube = tube["t_pre"], tube["t0"]
            if pre_tube is None or t0_tube is None:
                continue

            tube_dir = sample_crops_dir / f"tube_{tube['position']:02d}"
            tube_dir.mkdir(parents=True, exist_ok=True)
            tube_paths = {}
            for frame, tube_frame in (("t_pre", pre_tube), ("t0", t0_tube)):
                mask = _load_mask(Path(tube_frame["mask_path"]))
                if mask is None:
                    raise FileNotFoundError(f"缺少 {frame} 试管掩码：{tube_frame['mask_path']}")
                crop_path = tube_dir / f"{frame}.jpg"
                if not write_image(crop_path, _crop_tube(images[frame], mask)):
                    raise OSError(f"无法保存试管裁剪图：{crop_path}")
                tube_paths[frame] = str(crop_path)
            crop_paths[(stem, tube["position"])] = tube_paths

    return crop_paths


def run_visualize(mask_dir, result_csv, source_dir, vis_dir, sorted_csv, tube_correspondence):
    """引用输入原图、保存逐管裁剪图，并生成 t0/t2 判定可视化及排序 CSV。"""
    mask_dir = Path(mask_dir)
    source_dir = Path(source_dir)
    vis_dir = Path(vis_dir)
    sorted_csv = Path(sorted_csv)
    vis_dir.mkdir(parents=True, exist_ok=True)
    tube_crops_dir = vis_dir / "tubes"

    grouped = {}
    with open(result_csv, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            grouped.setdefault(row["stem"], []).append(row)

    sorted_rows = []
    image_map, vis_map = {}, {}

    for stem, rows in sorted(grouped.items()):
        sample_dir = source_dir / stem
        t0_path = resolve_frame_path(sample_dir, "t0")
        t2_path = resolve_frame_path(sample_dir, "t2")
        img_t0, img_t2 = read_image(t0_path), read_image(t2_path)
        if img_t0 is None or img_t2 is None:
            raise ValueError(f"无法读取样本图像：{t0_path} 或 {t2_path}")

        for row in rows:
            position = int(row["position"])
            t0_instance = row["t0_instance"]
            color = _COLOR.get(row["prediction"], (200, 200, 200))
            if t0_instance != "":
                mask_t0 = _load_mask(mask_dir / f"{stem}_t0_gel_inst{t0_instance}.png")
                if mask_t0 is None:
                    raise ValueError(f"缺少 t0 凝胶掩码：{stem} 实例 {t0_instance}")
                if mask_t0.shape != img_t0.shape[:2]:
                    mask_t0 = cv2.resize(
                        mask_t0.astype(np.uint8), (img_t0.shape[1], img_t0.shape[0]),
                        interpolation=cv2.INTER_NEAREST,
                    ).astype(bool)
                x_center = _x_center(mask_t0)
                img_t0 = _draw(img_t0, mask_t0, _MASK_COLOR, f"#{position} mask")
            else:
                tube_instance = row["tube_instance"]
                tube_mask = _load_mask(mask_dir / f"{stem}_t0_tube_inst{tube_instance}.png")
                if tube_mask is None:
                    raise ValueError(f"缺少 t0 试管掩码：{stem} 实例 {tube_instance}")
                x_center = _x_center(tube_mask)
                label_x = max(min(int(x_center) - 48, img_t0.shape[1] - 100), 2)
                cv2.putText(
                    img_t0, f"#{position} negative", (label_x, 28),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, _COLOR["negative"], 2,
                )
                cv2.putText(
                    img_t2,
                    f"#{position} negative: no gel",
                    (max(min(int(x_center) - 48, img_t2.shape[1] - 100), 2), 28),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, _COLOR["negative"], 2,
                )

            t2_instance = row["t2_instance"]
            if t2_instance != "":
                mask_t2 = _load_mask(mask_dir / f"{stem}_t2_gel_inst{t2_instance}.png")
                if mask_t2 is None:
                    raise ValueError(f"缺少 t2 凝胶掩码：{stem} 实例 {t2_instance}")
                if mask_t2.shape != img_t2.shape[:2]:
                    mask_t2 = cv2.resize(
                        mask_t2.astype(np.uint8), (img_t2.shape[1], img_t2.shape[0]),
                        interpolation=cv2.INTER_NEAREST,
                    ).astype(bool)
                label = row["prediction"]
                img_t2 = _draw(img_t2, mask_t2, color, label)

            sorted_rows.append({
                **row,
                "x_center": round(x_center, 1),
            })

        height = max(img_t0.shape[0], img_t2.shape[0])
        panels = []
        for img in (img_t0, img_t2):
            panel = np.full((height, img.shape[1], 3), 255, dtype=np.uint8)
            panel[:img.shape[0]] = img
            panels.append(panel)
        combined = np.hstack((panels[0], np.full((height, 5, 3), 255, dtype=np.uint8), panels[1]))
        out = vis_dir / f"{stem}_judge.jpg"
        if not write_image(out, combined):
            raise OSError(f"无法保存可视化图像：{out}")
        image_map[stem] = t2_path
        vis_map[stem] = out

    sorted_csv.parent.mkdir(parents=True, exist_ok=True)
    with open(sorted_csv, "w", newline="", encoding="utf-8-sig") as f:
        fieldnames = [
            "stem", "position", "tube_instance", "t0_instance", "t2_instance",
            "x_center", "gel_area_t0", "fill_ratio_t0", "height_norm_t2",
            "curvature_t2", "fill_score", "height_score", "flatness_score",
            "score", "prediction", "reason",
        ]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(sorted_rows)

    tube_crop_paths = _save_tube_crops(source_dir, tube_crops_dir, tube_correspondence)
    return {
        "sorted_rows": sorted_rows,
        "image_map": image_map,
        "vis_map": vis_map,
        "tube_crop_paths": tube_crop_paths,
    }
