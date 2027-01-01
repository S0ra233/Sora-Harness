"""每本书独立的配置存取（<book_root>/.writing/book.json）；按书隔离选定文风，不改书稿正文。"""
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from desktop.plugin_api.core import ToolError, resolve_workspace_path
from desktop.storage.atomic import write_text_atomic
from .book_store import resolve_book_identity


BOOK_CONFIG_REL = ".writing/book.json"


@dataclass(frozen=True)
class BookConfig:
    """单本书的轻量工作流配置快照。"""

    book_id: str
    selected_style: str | None = None
    error: str | None = None


def _config_path(book_root: Path) -> Path:
    return book_root / ".writing" / "book.json"


def _read_raw_config(path: Path) -> tuple[dict[str, Any], str | None]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return {}, f"本书配置无法读取，原文件保留：{exc}"
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("需要版本 1 的 JSON 对象。")
    except (ValueError, RecursionError) as exc:
        return {}, f"本书配置格式损坏，原文件保留：{exc}"
    return data, None


def load_book_config(book_root: str | Path) -> BookConfig:
    """读取本书配置；缺失时返回空配置，损坏或路径越界时保留原文件并返回原因。"""
    identity = resolve_book_identity(book_root)
    root = Path(identity.root)
    data, error = _read_raw_config(_config_path(root))
    if error is not None:
        return BookConfig(book_id=identity.book_id, selected_style=None, error=error)
    selected = data.get("selected_style")
    if selected is None:
        return BookConfig(book_id=identity.book_id, selected_style=None, error=None)
    if not isinstance(selected, str) or not selected.strip():
        return BookConfig(book_id=identity.book_id, selected_style=None, error="本书配置中的文风路径格式不正确，原文件保留。")
    normalized = selected.replace("\\", "/")
    try:
        resolve_workspace_path(normalized, root, kind="file")
    except ToolError as exc:
        if exc.code == "not_found":
            # 文件被移动或删除时仍保留相对路径供界面提示“已选文风缺失”，由作者重选。
            return BookConfig(
                book_id=identity.book_id,
                selected_style=normalized,
                error=f"已选定的文风文件不存在（{normalized}），请重新选择本书文风。",
            )
        return BookConfig(book_id=identity.book_id, selected_style=None, error=f"本书配置中的文风路径无效：{exc}")
    return BookConfig(book_id=identity.book_id, selected_style=normalized, error=None)


def save_selected_style(book_root: str | Path, rel_path: str | None) -> BookConfig:
    """原子更新本书选定的文风相对路径；原配置损坏时拒绝覆盖，路径必须归属本书。"""
    identity = resolve_book_identity(book_root)
    root = Path(identity.root)
    path = _config_path(root)
    existing, error = _read_raw_config(path)
    if error is not None:
        raise ValueError(error)

    normalized: str | None = None
    if rel_path is not None and rel_path.strip():
        try:
            target = resolve_workspace_path(rel_path, root, kind="file")
        except ToolError as exc:
            raise ValueError(str(exc)) from exc
        normalized = target.relative_to(root).as_posix()

    payload = {**existing, "version": 1, "selected_style": normalized}
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return BookConfig(book_id=identity.book_id, selected_style=normalized, error=None)
