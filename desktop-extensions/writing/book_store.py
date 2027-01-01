"""写作扩展的纯 Python 书目扫描与只读文稿读取；不依赖 Qt，也不修改书目录文件。"""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat

from desktop.plugin_api.core import ToolError, resolve_workspace_path


MAX_SCAN_ENTRIES = 2000
MAX_DOC_BYTES = 8 * 1024 * 1024
READABLE_SUFFIXES = frozenset({".md", ".markdown", ".txt"})
IGNORED_DIR_NAMES = frozenset({".git", ".hg", ".svn", ".venv", "__pycache__", "node_modules", ".writing"})

CATEGORY_ORDER = ("大纲", "细纲", "正文", "文风", "参考", "设定", "审阅", "台账", "其他")
_TOP_DIR_CATEGORIES = {
    "大纲": "大纲",
    "路线": "大纲",
    "outline": "大纲",
    "outlines": "大纲",
    "routes": "大纲",
    "细纲": "细纲",
    "chapter-outlines": "细纲",
    "正文": "正文",
    "chapters": "正文",
    "drafts": "正文",
    "文风档案": "文风",
    "style": "文风",
    "styles": "文风",
    "拆解记录": "参考",
    "语料": "参考",
    "参考": "参考",
    "references": "参考",
    "corpus": "参考",
    "setting": "设定",
    "settings": "设定",
    "character": "设定",
    "characters": "设定",
    "人物路径": "设定",
    "设定": "设定",
    "角色": "设定",
    "审阅": "审阅",
    "reviews": "审阅",
}


@dataclass(frozen=True)
class BookIdentity:
    """以规范化书根区分不同书籍，同名章节不会跨书混淆。"""

    book_id: str
    root: str
    title: str


@dataclass(frozen=True)
class DocumentItem:
    """书目中的单篇可读文稿；始终使用相对书根的 POSIX 路径。"""

    rel_path: str
    category: str
    title: str
    size_bytes: int


@dataclass(frozen=True)
class BookCatalog:
    """一次书目扫描结果。"""

    identity: BookIdentity
    documents: tuple[DocumentItem, ...]
    truncated: bool = False


@dataclass(frozen=True)
class DocumentSnapshot:
    """单篇文稿的只读快照；保留原始字节摘要、编码与换行，供后续编辑冲突检查复用。"""

    book_id: str
    rel_path: str
    text: str
    digest: str
    encoding: str
    newline: str
    size_bytes: int


def resolve_book_identity(book_root: str | Path) -> BookIdentity:
    """规范化并校验书目录，返回稳定的书籍身份。"""
    try:
        resolved = Path(book_root).expanduser().resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"书目录不可访问：{exc}") from exc
    if not resolved.is_dir():
        raise ValueError("绑定的路径不是有效目录。")
    normalized = os.path.normcase(str(resolved))
    book_id = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    title = resolved.name or str(resolved)
    return BookIdentity(book_id=book_id, root=str(resolved), title=title)


def _is_link_or_junction(path: Path) -> bool:
    """兼容 Python 3.11 检查符号链接与 Windows 目录联接，不跟随越界目标。"""
    try:
        metadata = path.lstat()
    except OSError:
        return True
    if stat.S_ISLNK(metadata.st_mode):
        return True
    mount_point = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0)
    return bool(mount_point and getattr(metadata, "st_reparse_tag", 0) == mount_point)


def _classify_path(relative: Path) -> str:
    parts = relative.parts
    if len(parts) == 1:
        name = parts[0].casefold()
        if "台账" in parts[0] or "ledger" in name:
            return "台账"
        if "大纲" in parts[0] or "outline" in name:
            return "大纲"
        return "其他"
    top = parts[0]
    mapped = _TOP_DIR_CATEGORIES.get(top) or _TOP_DIR_CATEGORIES.get(top.casefold())
    return mapped or "其他"


def scan_book(book_root: str | Path) -> BookCatalog:
    """只读扫描书根目录下的文稿，不要求迁移或重命名已有文件。"""
    identity = resolve_book_identity(book_root)
    root = Path(identity.root)
    items: list[DocumentItem] = []
    visited = 0
    truncated = False
    stack = [root]

    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda item: item.name.casefold())
        except OSError:
            continue
        subdirs: list[Path] = []
        for entry in entries:
            visited += 1
            if visited > MAX_SCAN_ENTRIES:
                truncated = True
                break
            if _is_link_or_junction(entry):
                continue
            if entry.is_dir():
                if entry.name in IGNORED_DIR_NAMES or entry.name.startswith("."):
                    continue
                subdirs.append(entry)
                continue
            if not entry.is_file() or entry.suffix.casefold() not in READABLE_SUFFIXES:
                continue
            try:
                size = entry.stat().st_size
            except OSError:
                continue
            relative = entry.relative_to(root)
            rel_posix = relative.as_posix()
            items.append(DocumentItem(
                rel_path=rel_posix,
                category=_classify_path(relative),
                title=entry.stem if entry.suffix.casefold() in READABLE_SUFFIXES else entry.name,
                size_bytes=size,
            ))
        if truncated:
            break
        # 逆序入栈保持按目录名正序遍历。
        for subdir in reversed(subdirs):
            stack.append(subdir)

    order_map = {name: idx for idx, name in enumerate(CATEGORY_ORDER)}
    items.sort(key=lambda item: (order_map.get(item.category, len(CATEGORY_ORDER)), item.rel_path.casefold()))
    return BookCatalog(identity=identity, documents=tuple(items), truncated=truncated)


def _decode_bytes(raw: bytes) -> tuple[str, str]:
    """按常见文本编码无损解码，返回 (文本, 编码名称)。"""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gb18030"), "gb18030"
    except UnicodeDecodeError as exc:
        raise ValueError("文稿不是受支持的 UTF-8 或 GB18030 文本编码。") from exc


def _detect_newline(text: str) -> str:
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    if crlf > 0 and crlf >= lf:
        return "\r\n"
    return "\n"


def read_document(book_root: str | Path, rel_path: str) -> DocumentSnapshot:
    """严格校验路径归属当前书根后只读加载文稿，返回正文与字节基线元数据。"""
    identity = resolve_book_identity(book_root)
    root = Path(identity.root)
    try:
        target = resolve_workspace_path(rel_path, root, kind="file")
    except ToolError as exc:
        raise ValueError(str(exc)) from exc
    size = target.stat().st_size
    if size > MAX_DOC_BYTES:
        raise ValueError("文稿超过 8 MiB，只读阅读页暂不直接加载超大文件。")
    raw = target.read_bytes()
    text, encoding = _decode_bytes(raw)
    newline = _detect_newline(text)
    normalized_rel = target.relative_to(root).as_posix()
    digest = hashlib.sha256(raw).hexdigest()
    return DocumentSnapshot(
        book_id=identity.book_id,
        rel_path=normalized_rel,
        text=text.replace("\r\n", "\n"),
        digest=digest,
        encoding=encoding,
        newline=newline,
        size_bytes=len(raw),
    )
