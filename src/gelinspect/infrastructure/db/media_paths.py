"""数据库媒体路径：相对数据目录保存，读取时恢复为本机路径。"""

from pathlib import Path, PurePosixPath, PureWindowsPath


class MediaPaths:
    """在存储路径和运行时路径之间转换，兼容旧版录像地址。"""

    def __init__(self, root: Path | None) -> None:
        """设置数据根目录；None 保持原始路径行为。"""
        self.root = root.resolve() if root is not None else None

    def store(self, value: str) -> str:
        """仅将数据目录内的文件改为相对路径，保留外部文件地址。"""
        if self.root is None:
            return value
        path = Path(value)
        if not path.is_absolute():
            return value.replace("\\", "/")
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return value

    def load(self, value: str, experiment_id: str) -> str:
        """旧绝对路径失效时，按实验目录定位随数据一起迁移的媒体。"""
        if self.root is None:
            return value
        normalized = value.replace("\\", "/")
        path = PurePosixPath(normalized)
        absolute = path.is_absolute() or PureWindowsPath(value).is_absolute()
        if not absolute:
            candidate = (self.root / normalized).resolve()
            if not candidate.is_relative_to(self.root):
                raise ValueError("媒体相对路径超出数据目录")
            return str(candidate)
        # 不按文件名搜索，避免误关联其他实验或外部原文件。
        if not Path(value).is_file():
            parts = path.parts
            for index in range(len(parts) - 2):
                if parts[index : index + 2] == ("videos", experiment_id):
                    candidate = self.root.joinpath(*parts[index:]).resolve()
                    if candidate.is_relative_to(self.root) and candidate.is_file():
                        return str(candidate)
        return value
