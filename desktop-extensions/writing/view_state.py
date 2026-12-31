"""按会话与书籍身份保存写作页阅读位置；损坏文件不覆盖，写盘走原子替换。"""
from dataclasses import asdict, dataclass
import json
from pathlib import Path

from desktop.storage.atomic import write_text_atomic


@dataclass(frozen=True)
class WritingViewState:
    """单个会话在指定书籍中的上次阅读状态。"""

    book_id: str
    book_root: str
    rel_path: str | None = None
    scroll_value: int = 0


class WritingViewStore:
    """按 (conversation_id, book_id) 隔离保存阅读位置，避免同名章节跨书或跨会话混淆。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.error: str | None = None
        self._loaded = False
        self._sessions: dict[str, dict[str, WritingViewState]] = {}

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            self.error = f"写作阅读记录无法读取，原文件保留：{exc}"
            return
        try:
            data = json.loads(raw)
            if (
                not isinstance(data, dict)
                or type(data.get("version")) is not int
                or data["version"] != 1
                or not isinstance(data.get("sessions"), dict)
            ):
                raise ValueError("需要版本 1 和 sessions 目录。")
            sessions: dict[str, dict[str, WritingViewState]] = {}
            for conv_id, books in data["sessions"].items():
                if not isinstance(conv_id, str) or not conv_id or not isinstance(books, dict):
                    raise ValueError("会话条目格式不正确。")
                parsed_books: dict[str, WritingViewState] = {}
                for book_id, item in books.items():
                    if not isinstance(book_id, str) or not book_id or not isinstance(item, dict):
                        raise ValueError("书籍记录格式不正确。")
                    book_root = item.get("book_root")
                    rel_path = item.get("rel_path")
                    scroll_value = item.get("scroll_value", 0)
                    if (
                        not isinstance(book_root, str)
                        or not Path(book_root).is_absolute()
                        or (rel_path is not None and (not isinstance(rel_path, str) or not rel_path))
                        or type(scroll_value) is not int
                        or scroll_value < 0
                    ):
                        raise ValueError("书根路径、文档路径或滚动位置格式不正确。")
                    parsed_books[book_id] = WritingViewState(
                        book_id=book_id,
                        book_root=book_root,
                        rel_path=rel_path,
                        scroll_value=scroll_value,
                    )
                sessions[conv_id] = parsed_books
            self._sessions = sessions
        except (ValueError, RecursionError) as exc:
            self.error = f"写作阅读记录格式损坏，原文件保留：{exc}"

    def get(self, conversation_id: str | None, book_id: str | None) -> WritingViewState | None:
        if not conversation_id or not book_id:
            return None
        self._load()
        return self._sessions.get(conversation_id, {}).get(book_id)

    def save(self, conversation_id: str | None, state: WritingViewState) -> None:
        if not conversation_id:
            return
        self._load()
        if self.error is not None:
            raise ValueError(self.error)
        existing_books = self._sessions.get(conversation_id, {})
        if existing_books.get(state.book_id) == state:
            return
        next_books = {**existing_books, state.book_id: state}
        next_sessions = {**self._sessions, conversation_id: next_books}
        payload = {
            "version": 1,
            "sessions": {
                conv: {bid: asdict(val) for bid, val in books.items()}
                for conv, books in next_sessions.items()
            },
        }
        write_text_atomic(self.path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        self._sessions = next_sessions
