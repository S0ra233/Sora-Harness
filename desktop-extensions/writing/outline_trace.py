"""细纲候选的可追溯来源解析、版本核对与大纲协作提示构造（纯 Python，不依赖 Qt）。"""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Any

from desktop.plugin_api.core import ToolError, resolve_workspace_path
from .book_config import BOOK_CONFIG_REL
from .book_store import BookCatalog, DocumentSnapshot, MAX_DOC_BYTES, resolve_book_identity


_OUTLINE_CANDIDATE_DIRS = frozenset({"细纲", "chapter-outlines"})
_ROUTE_DIRS = frozenset({"路线", "routes"})
_VERSION_SUFFIX_RE = re.compile(r"[-_]v\d+$", re.IGNORECASE)
_HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{8,64}$")


@dataclass(frozen=True)
class OutlineTrace:
    """单份细纲候选的来源追溯与核对结果。"""

    rel_path: str
    has_metadata: bool
    review_status: str
    chapter: str | None = None
    source_outline: str | None = None
    source_outline_digest: str | None = None
    source_state: str = "none"  # none | matched | changed | missing | unverified | invalid
    source_note: str = "未标注来源大纲"
    style: str | None = None
    style_note: str | None = None
    route: str | None = None
    references: tuple[str, ...] = ()
    parse_error: str | None = None

    @property
    def status_label(self) -> str:
        """D20 阶段未写入正式确认文件前，细纲候选一律处于待审阅确认状态。"""
        return "待确认"


def is_outline_candidate_path(rel_path: str) -> bool:
    """判断相对路径是否位于细纲候选目录下。"""
    parts = Path(rel_path.replace("\\", "/")).parts
    if len(parts) < 2:
        return False
    return parts[0] in _OUTLINE_CANDIDATE_DIRS or parts[0].casefold() in _OUTLINE_CANDIDATE_DIRS


def _extract_frontmatter(text: str) -> tuple[str | None, str | None]:
    """提取文首标准 `---` YAML frontmatter；无头文稿返回 (None, None)。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return "\n".join(lines[1:idx]), None
    return None, "顶部来源头缺少结束分隔线 `---`，已按普通正文显示。"


def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _clean_rel_path(value: Any) -> str | None:
    cleaned = _clean_str(value)
    if cleaned is None:
        return None
    return cleaned.replace("\\", "/")


def _clean_references(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        cleaned = _clean_rel_path(value)
        return (cleaned,) if cleaned else ()
    if isinstance(value, list):
        items: list[str] = []
        for entry in value:
            cleaned = _clean_rel_path(entry)
            if cleaned and cleaned not in items:
                items.append(cleaned)
        return tuple(items)
    return ()


def _parse_frontmatter_dict(header: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        import yaml
    except ImportError:
        return None, "缺少 PyYAML，无法解析细纲来源头，仍可正常阅读正文。"
    try:
        parsed = yaml.safe_load(header)
    except (yaml.YAMLError, RecursionError) as exc:
        return None, f"细纲来源头 YAML 格式错误，仍可正常阅读正文：{exc}"
    if parsed is None:
        return {}, None
    if not isinstance(parsed, dict):
        return None, "细纲来源头须为键值对象，仍可正常阅读正文。"
    return parsed, None


def inspect_outline_trace(book_root: str | Path, snapshot: DocumentSnapshot) -> OutlineTrace:
    """解析细纲候选的来源元数据，并严格在当前书根内核对来源大纲版本与归属。"""
    header, header_err = _extract_frontmatter(snapshot.text)
    if header_err is not None:
        return OutlineTrace(
            rel_path=snapshot.rel_path,
            has_metadata=False,
            review_status="待确认",
            parse_error=header_err,
        )
    if header is None:
        return OutlineTrace(
            rel_path=snapshot.rel_path,
            has_metadata=False,
            review_status="待确认",
        )

    data, parse_err = _parse_frontmatter_dict(header)
    if parse_err is not None or data is None:
        return OutlineTrace(
            rel_path=snapshot.rel_path,
            has_metadata=False,
            review_status="待确认",
            parse_error=parse_err,
        )

    chapter = _clean_str(data.get("chapter"))
    source_outline = _clean_rel_path(data.get("source_outline"))
    declared_digest = _clean_str(data.get("source_outline_digest"))
    if declared_digest is not None:
        declared_digest = declared_digest.lower()
    style = _clean_rel_path(data.get("style"))
    route = _clean_str(data.get("route"))
    references = _clean_references(data.get("references"))

    identity = resolve_book_identity(book_root)
    root = Path(identity.root)

    source_state = "none"
    source_note = "未标注来源大纲"
    if source_outline is not None:
        try:
            target = resolve_workspace_path(source_outline, root, kind="file")
        except ToolError as exc:
            if exc.code == "not_found":
                source_state = "missing"
                source_note = f"来源大纲不存在：{source_outline}"
            else:
                source_state = "invalid"
                source_note = f"来源路径无效（已拒绝读取书外路径）：{source_outline}"
        else:
            try:
                size = target.stat().st_size
                if size > MAX_DOC_BYTES:
                    source_state = "unverified"
                    source_note = f"来源大纲过大（超过 8 MiB），未核对摘要：{source_outline}"
                else:
                    actual_digest = hashlib.sha256(target.read_bytes()).hexdigest()
                    short_actual = actual_digest[:12]
                    if declared_digest is None:
                        source_state = "unverified"
                        source_note = f"来源存在（未记录摘要，当前 {short_actual}）"
                    elif _HEX_DIGEST_RE.fullmatch(declared_digest) and actual_digest.startswith(declared_digest):
                        source_state = "matched"
                        source_note = f"与来源大纲版本一致（{short_actual}）"
                    else:
                        source_state = "changed"
                        source_note = f"来源大纲已变更（记录 {declared_digest[:12]}，当前 {short_actual}）"
            except OSError as exc:
                source_state = "unverified"
                source_note = f"来源大纲读取失败：{exc}"

    style_note: str | None = None
    if style is not None:
        try:
            resolve_workspace_path(style, root, kind="file")
        except ToolError as exc:
            if exc.code == "not_found":
                style_note = "文风文件缺失"
            else:
                style_note = "文风路径越界"

    return OutlineTrace(
        rel_path=snapshot.rel_path,
        has_metadata=True,
        review_status="待确认",
        chapter=chapter,
        source_outline=source_outline,
        source_outline_digest=declared_digest,
        source_state=source_state,
        source_note=source_note,
        style=style,
        style_note=style_note,
        route=route,
        references=references,
        parse_error=None,
    )


def format_trace_summary(trace: OutlineTrace) -> str:
    """将细纲来源追溯结果整理为页面顶部只读状态条文案。"""
    if trace.parse_error is not None:
        return f"审阅状态：{trace.status_label} ｜ {trace.parse_error}"
    if not trace.has_metadata:
        return f"审阅状态：{trace.status_label}（尚未正式确认） ｜ 未标注来源头（建议在顶部记录来源大纲、文风与路线）"

    parts = [f"审阅状态：{trace.status_label}（未正式确认前不进入正文）"]
    if trace.chapter:
        parts.append(f"章标识：{trace.chapter}")
    if trace.source_outline:
        parts.append(f"来源大纲：{trace.source_outline}（{trace.source_note}）")
    else:
        parts.append(trace.source_note)
    if trace.style:
        style_desc = f"{trace.style}（{trace.style_note}）" if trace.style_note else trace.style
        parts.append(f"采用文风：{style_desc}")
    if trace.route:
        parts.append(f"指定路线：{trace.route}")
    if trace.references:
        shown = "、".join(trace.references[:4])
        extra = f" 等 {len(trace.references)} 份" if len(trace.references) > 4 else ""
        parts.append(f"参考资料：{shown}{extra}")
    return " ｜ ".join(parts)


def _chapter_base_name(source_rel_path: str) -> str:
    stem = Path(source_rel_path.replace("\\", "/")).stem.strip()
    base = _VERSION_SUFFIX_RE.sub("", stem).strip(" -_")
    return base or stem or "chapter"


def existing_chapter_candidates(catalog: BookCatalog, source_rel_path: str) -> tuple[str, ...]:
    """列出当前书 `细纲/` 目录下与同一章基础名对应的已有候选。"""
    base_fold = _chapter_base_name(source_rel_path).casefold()
    matched: list[str] = []
    for doc in catalog.documents:
        if doc.category != "细纲":
            continue
        if _chapter_base_name(doc.rel_path).casefold() == base_fold:
            matched.append(doc.rel_path)
    return tuple(matched)


def suggest_next_candidate_path(catalog: BookCatalog, source_rel_path: str) -> str:
    """为本章生成不覆盖既有细纲的新候选相对路径（细纲/<章名>-vN.md）。"""
    base = _chapter_base_name(source_rel_path)
    existing = {doc.rel_path.casefold() for doc in catalog.documents}
    version = 1
    while True:
        candidate = f"细纲/{base}-v{version}.md"
        if candidate.casefold() not in existing:
            return candidate
        version += 1


def _is_route_path(rel_path: str) -> bool:
    parts = Path(rel_path.replace("\\", "/")).parts
    if len(parts) < 2:
        return False
    return parts[0] in _ROUTE_DIRS or parts[0].casefold() in _ROUTE_DIRS


def _format_path_list(paths: list[str], limit: int = 8) -> str:
    shown = "、".join(f"`{p}`" for p in paths[:limit])
    if len(paths) > limit:
        return f"{shown} 等 {len(paths)} 份"
    return shown


def build_outline_prompt(
    *,
    book_title: str,
    catalog: BookCatalog,
    selected_style: str | None,
    current_rel_path: str,
    current_category: str,
    current_snapshot: DocumentSnapshot | None,
    current_trace: OutlineTrace | None = None,
) -> str:
    """按当前书真实存在的局部资料，生成大纲到细纲候选或细纲重生成的主聊天协作提示。"""
    style_line = (
        f"本书已选定文风：`{selected_style}`（见 `{BOOK_CONFIG_REL}`）。"
        if selected_style
        else f"本书尚未选定文风（`{BOOK_CONFIG_REL}` 未设置），请先提醒我确认采用的文风档案再落盘细纲。"
    )

    routes = [doc.rel_path for doc in catalog.documents if _is_route_path(doc.rel_path) and doc.rel_path != current_rel_path]
    settings = [doc.rel_path for doc in catalog.documents if doc.category == "设定"]
    ledgers = [doc.rel_path for doc in catalog.documents if doc.category == "台账"]

    context_parts: list[str] = []
    if routes:
        context_parts.append(f"路线文件：{_format_path_list(routes, limit=6)}（若存在分歧结局，仅沿用我在大纲或对话中指定的路线）")
    if settings:
        context_parts.append(f"可选角色/世界观资料：{_format_path_list(settings, limit=8)}（只按需读取本章出场角色和涉及设定，不要全量塞入）")
    else:
        context_parts.append("本书暂无角色/世界观目录，缺少可选资料时直接跳过，不要编造设定")
    if ledgers:
        context_parts.append(f"状态台账：{_format_path_list(ledgers, limit=4)}")
    else:
        context_parts.append("本书暂无状态台账，可跳过")

    if current_category == "细纲":
        source_ref = current_trace.source_outline if current_trace is not None and current_trace.source_outline else None
        base_path = source_ref or current_rel_path
        next_candidate = suggest_next_candidate_path(catalog, base_path)
        source_hint = f"其来源大纲为 `{source_ref}`。" if source_ref else "请核对其对应的作者大纲。"
        return (
            f"请加载 novel-writing 技能并按 `references/02_outline_and_draft.md` 协助审阅本书《{book_title}》的细纲候选 `{current_rel_path}`。"
            f"{source_hint}{style_line}"
            f"当前细纲处于待确认审阅状态；如果我要求修订或重新生成细纲，请将新候选保存为 `{next_candidate}`，"
            "在顶部保留标准来源 frontmatter（含 `status: 待确认`、`source_outline`、`source_outline_digest`、`style`、`route`、`references`），"
            "保留作者原大纲、本份细纲候选和已有正文；在我明确确认细纲版本前不要生成小说正文。"
        )

    existing_candidates = existing_chapter_candidates(catalog, current_rel_path)
    next_candidate = suggest_next_candidate_path(catalog, current_rel_path)
    digest_suffix = ""
    if current_snapshot is not None and current_snapshot.rel_path == current_rel_path:
        digest_suffix = f"（当前字节摘要：`{current_snapshot.digest[:12]}`）"

    existing_hint = (
        f"本章已有细纲候选：{_format_path_list(list(existing_candidates), limit=6)}，请全部保留不要覆盖。"
        if existing_candidates
        else ""
    )
    return (
        f"请加载 novel-writing 技能并按 `references/02_outline_and_draft.md` 为本书《{book_title}》起草一版可追溯的章节细纲候选。"
        f"来源大纲：`{current_rel_path}`{digest_suffix}。"
        f"{style_line}"
        f"本章可按需参考的本地资料：{'；'.join(context_parts)}。"
        "如果当前大纲缺少本章核心目标、人物动机或分歧路线未指定，请先向我提出 2 到 4 个具体可回答的问题，不要擅自替我拍板也先不要写盘。"
        f"信息足够时，请把新细纲候选保存到 `{next_candidate}`，并在文件顶部写入标准来源 frontmatter"
        "（记录 `chapter`、`status: 待确认`、`source_outline`、`source_outline_digest`、`style`、`route`、`references`）。"
        f"{existing_hint}"
        "本次仅生成细纲候选并停在审阅状态：保留作者原大纲、旧细纲候选与已有正文，不要修改大纲，也不要直接生成小说正文。"
    )
