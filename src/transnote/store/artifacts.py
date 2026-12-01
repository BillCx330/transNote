"""产物存储：路径约定 + 原子写 + 幂等键。

核心思想：**产物就是断点**。
- 每个阶段把结果写成一个文件，写成功 ≈ 阶段完成。
- 写入先落 `.tmp` 再 `os.replace`，保证"文件存在"就等于"内容完整"。
- 幂等键由 (bvid, cid, stage, 配置指纹) 决定，重跑时先看键在不在。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..domain.models import Segment


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def artifact_key(bvid: str, cid: int, stage: str, config_fp: str) -> str:
    return sha256_text(f"{bvid}:{cid}:{stage}:{config_fp}")[:32]


class ArtifactStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    # ---------- 路径 ----------

    def course_dir(self, course_id: str) -> Path:
        return self.root / "courses" / course_id

    def episode_dir(self, course_id: str, idx: int, *, create: bool = False) -> Path:
        d = self.course_dir(course_id) / "episodes" / f"p{idx:03d}"
        if create:
            d.mkdir(parents=True, exist_ok=True)
        return d

    def path(self, course_id: str, idx: int, name: str) -> Path:
        return self.episode_dir(course_id, idx) / name

    def rel(self, p: Path) -> str:
        return str(p.relative_to(self.root)).replace("\\", "/")

    # ---------- 写 ----------

    def _atomic_write(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)

    def write_json(self, course_id: str, idx: int, name: str, obj: Any) -> Path:
        p = self.path(course_id, idx, name)
        self._atomic_write(p, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))
        return p

    def write_text(self, course_id: str, idx: int, name: str, text: str) -> Path:
        p = self.path(course_id, idx, name)
        self._atomic_write(p, text.encode("utf-8"))
        return p

    def write_segments(
        self, course_id: str, idx: int, segments: Iterable[Segment], name: str = "segments.jsonl"
    ) -> Path:
        p = self.path(course_id, idx, name)
        lines = "".join(json.dumps(s.to_dict(), ensure_ascii=False) + "\n" for s in segments)
        self._atomic_write(p, lines.encode("utf-8"))
        return p

    # ---------- 读 ----------

    def read_json(self, course_id: str, idx: int, name: str) -> Any | None:
        p = self.path(course_id, idx, name)
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def read_segments(self, course_id: str, idx: int, name: str = "segments.jsonl") -> list[Segment]:
        p = self.path(course_id, idx, name)
        if not p.is_file():
            return []
        out: list[Segment] = []
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(Segment.from_dict(json.loads(line)))
        return out

    def exists(self, course_id: str, idx: int, name: str) -> bool:
        return self.path(course_id, idx, name).is_file()

    # ---------- 带登记 ----------

    def record(self, db, key: str, ep_id: str, stage: str, path: Path, config_fp: str) -> None:
        db.put_artifact(
            key=key,
            ep_id=ep_id,
            stage=stage,
            path=self.rel(path),
            size=path.stat().st_size,
            sha=sha256_file(path),
            fp=config_fp,
        )

    def is_fresh(self, db, key: str, path: Path) -> bool:
        """键在库里、文件在盘上、大小对得上 → 视为已完成。"""
        row = db.get_artifact(key)
        if row is None or not path.is_file():
            return False
        return path.stat().st_size == row["bytes"]
