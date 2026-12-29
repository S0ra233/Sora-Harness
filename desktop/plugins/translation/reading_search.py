"""基于内存 ReadingIndex 的只读分页搜索；不修改项目文件，也不依赖界面控件。"""
from dataclasses import dataclass

from .reading_index import ReadingIndex, TextPair


SEARCH_PAGE_SIZE = 40
VALID_SCOPES = frozenset({"all", "source", "translation"})


@dataclass(frozen=True)
class SearchQuery:
    """一次译文检索条件；空文本且不筛选待复核时视为未激活。"""

    text: str = ""
    scope: str = "all"
    needs_human_only: bool = False
    page_size: int = SEARCH_PAGE_SIZE

    def __post_init__(self) -> None:
        if self.scope not in VALID_SCOPES:
            raise ValueError(f"不支持的搜索范围：{self.scope}")
        if type(self.page_size) is not int or self.page_size < 1:
            raise ValueError("分页条数须为正整数。")

    @property
    def needle(self) -> str:
        return self.text.strip().casefold()

    @property
    def active(self) -> bool:
        return bool(self.needle) or self.needs_human_only


@dataclass(frozen=True)
class SearchHit:
    """带项目、快照版本、查询版本、场景与显示行身份的一条检索命中。"""

    project_id: str
    work_dir: str
    snapshot_version: int
    query_version: int
    scene_id: str
    scene_title: str
    task_id: str
    row_key: str
    row_index: int
    speaker_task_id: str | None
    folded_speaker: bool
    source: str
    translation: str
    status: str


@dataclass(frozen=True)
class SearchPage:
    """单页命中结果及游标元数据；旧快照或旧查询版本的页码不可复用。"""

    project_id: str
    work_dir: str
    snapshot_version: int
    query_version: int
    query: SearchQuery
    offset: int
    page_size: int
    hits: tuple[SearchHit, ...]
    total: int
    has_previous: bool
    has_next: bool
    next_offset: int | None
    previous_offset: int | None


def _match_text(needle: str, *candidates: str) -> bool:
    if not needle:
        return True
    return any(needle in value.casefold() for value in candidates if value)


def _match_row(
    reading: ReadingIndex,
    row: TextPair,
    query: SearchQuery,
) -> tuple[str, bool, str] | None:
    """返回 (命中的真实 task_id, 是否仅通过折叠姓名命中, 展示状态)，不命中返回 None。"""
    task = reading.get_task(row.task_id)
    if task is None:
        return None
    speaker_task = reading.get_task(row.speaker_task_id) if row.speaker_task_id else None

    task_status = str(task.get("status") or "")
    speaker_status = str(speaker_task.get("status") or "") if speaker_task is not None else ""
    if query.needs_human_only and task_status != "NEEDS_HUMAN" and speaker_status != "NEEDS_HUMAN":
        return None

    needle = query.needle
    if not needle:
        if query.needs_human_only and task_status != "NEEDS_HUMAN" and speaker_task is not None:
            return speaker_task["id"], True, speaker_status
        return row.task_id, False, task_status

    task_source = str(task.get("text") or "")
    task_translation = str(task.get("translation") or "")
    inline_speaker = str(task.get("speaker") or "") if speaker_task is None else ""
    speaker_source = str(speaker_task.get("text") or "") if speaker_task is not None else ""
    speaker_translation = str(speaker_task.get("translation") or "") if speaker_task is not None else ""

    if query.scope == "source":
        task_matched = _match_text(needle, task_source, inline_speaker)
        speaker_matched = speaker_task is not None and _match_text(needle, speaker_source)
    elif query.scope == "translation":
        task_matched = _match_text(needle, task_translation)
        speaker_matched = speaker_task is not None and _match_text(needle, speaker_translation)
    else:
        task_matched = _match_text(needle, task_source, task_translation, inline_speaker)
        speaker_matched = speaker_task is not None and _match_text(needle, speaker_source, speaker_translation)

    if not task_matched and not speaker_matched:
        return None

    # 当筛选待复核时，确保命中的一方确实处于待复核，避免出现跨字段误归属。
    if query.needs_human_only:
        task_valid = task_matched and task_status == "NEEDS_HUMAN"
        speaker_valid = speaker_matched and speaker_status == "NEEDS_HUMAN"
        if task_valid:
            return row.task_id, False, task_status
        if speaker_valid and speaker_task is not None:
            return speaker_task["id"], True, speaker_status
        # 对白文本匹配但折叠姓名待复核（或反之）仍属于同一显示行，按真实待复核状态展示。
        effective_status = "NEEDS_HUMAN"
        if speaker_matched and not task_matched and speaker_task is not None:
            return speaker_task["id"], True, effective_status
        return row.task_id, False, effective_status

    if speaker_matched and not task_matched and speaker_task is not None:
        return speaker_task["id"], True, speaker_status or task_status
    return row.task_id, False, task_status


def search_reading_index(
    reading: ReadingIndex,
    query: SearchQuery,
    *,
    offset: int = 0,
    snapshot_version: int = 0,
    query_version: int = 0,
) -> SearchPage:
    """按场景和显示行顺序搜索当前内存快照，返回带完整身份的单页结果。"""
    if type(offset) is not int or offset < 0:
        raise ValueError("分页偏移须为非负整数。")
    if not query.active:
        return SearchPage(
            project_id=reading.project_id,
            work_dir=reading.work_dir,
            snapshot_version=snapshot_version,
            query_version=query_version,
            query=query,
            offset=0,
            page_size=query.page_size,
            hits=(),
            total=0,
            has_previous=False,
            has_next=False,
            next_offset=None,
            previous_offset=None,
        )

    page_hits: list[SearchHit] = []
    total = 0
    end = offset + query.page_size
    for scene_id, scene in reading.scenes_by_id.items():
        scene_title = str(scene.get("title") or scene_id)
        for row in reading.scene_pairs(scene_id):
            matched = _match_row(reading, row, query)
            if matched is None:
                continue
            hit_task_id, folded_speaker, status = matched
            if offset <= total < end:
                page_hits.append(SearchHit(
                    project_id=reading.project_id,
                    work_dir=reading.work_dir,
                    snapshot_version=snapshot_version,
                    query_version=query_version,
                    scene_id=scene_id,
                    scene_title=scene_title,
                    task_id=hit_task_id,
                    row_key=row.task_id,
                    row_index=row.row_index,
                    speaker_task_id=row.speaker_task_id,
                    folded_speaker=folded_speaker,
                    source=row.source,
                    translation=row.translation,
                    status=status,
                ))
            total += 1

    has_previous = offset > 0 and total > 0
    has_next = offset + len(page_hits) < total
    return SearchPage(
        project_id=reading.project_id,
        work_dir=reading.work_dir,
        snapshot_version=snapshot_version,
        query_version=query_version,
        query=query,
        offset=offset,
        page_size=query.page_size,
        hits=tuple(page_hits),
        total=total,
        has_previous=has_previous,
        has_next=has_next,
        next_offset=offset + query.page_size if has_next else None,
        previous_offset=max(0, offset - query.page_size) if has_previous else None,
    )
