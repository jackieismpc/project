"""命令行调试入口"""

import argparse
import json

from .inspector import GelInspector


def main():
    parser = argparse.ArgumentParser(description="凝胶检测完整流程")
    parser.add_argument(
        "--model",
        default=None,
        help="YOLOv8 seg 模型路径，默认使用 config.yaml 或环境变量指定的模型",
    )
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--source",
        default=None,
        help="样本根目录，每个子目录包含 t0 和 t2 图像（支持 jpg/jpeg/png）",
    )
    source_group.add_argument("--video", help="单个视频文件路径，切帧后自动执行检定")
    parser.add_argument(
        "--input-dir", default="input", help="每个子目录包含一个实验视频（默认：input）"
    )
    parser.add_argument("--output", default="inspection")
    parser.add_argument("--conf", type=float, default=0.65)
    parser.add_argument("--nms-iou", type=float, default=0.7)
    parser.add_argument("--device", default="0")
    args = parser.parse_args()

    device = "cpu" if args.device == "-1" else args.device
    print("正在初始化凝胶检测流程...", flush=True)
    inspector = GelInspector(
        model_path=args.model,
        output_dir=args.output,
        conf=args.conf,
        nms_iou=args.nms_iou,
        device=device,
    )
    if args.source:
        print(f"处理样本目录：{args.source}", flush=True)
        result = inspector.run(args.source)
    elif args.video:
        print(f"处理视频文件：{args.video}", flush=True)
        result = inspector.run_video(args.video)
    else:
        print(f"处理输入目录：{args.input_dir}", flush=True)
        result = inspector.run_video_dir(args.input_dir)
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"结果 JSON：{result['result_json_path']}")


if __name__ == "__main__":
    main()
