"""翻译阅读页的只读身份索引；在快照加载时构建一次，不修改 Core 项目数据。"""
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TextPair:
    """双栏阅读的一条显示行；保留真实 Task 与折叠姓名身份。"""

    task_id: str
    source: str
    translation: str
    speaker: str = ""
    translation_speaker: str = ""
    speaker_task_id: str | None = None
    scene_id: str = ""
    row_index: int = 0


@dataclass(frozen=True)
class TaskLocation:
    """将任意核心 Task（含被折叠的姓名任务）映射到所属项目、场景与显示行。"""

    project_id: str
    scene_id: str
    task_id: str
    row_key: str
    row_index: int
    speaker_task_id: str | None = None
    folded_into: str | None = None


class ReadingIndex:
    """按 ID 索引场景、任务和折叠后的阅读行，避免切场景时重复遍历全项目。"""

    def __init__(
        self,
        project_id: str,
        work_dir: str,
        scenes_by_id: dict[str, dict[str, Any]],
        tasks_by_id: dict[str, dict[str, Any]],
        scene_rows: dict[str, tuple[TextPair, ...]],
        task_locations: dict[str, TaskLocation],
    ) -> None:
        self.project_id = project_id
        self.work_dir = work_dir
        self.scenes_by_id = scenes_by_id
        self.tasks_by_id = tasks_by_id
        self.scene_rows = scene_rows
        self.task_locations = task_locations

    @classmethod
    def build(cls, snapshot) -> "ReadingIndex":
        """沿 Core 的场景与任务顺序建立阅读映射；只归并匹配后续对白的姓名任务。"""
        manifest = snapshot.manifest
        project_id = str(manifest.get("project_id") or "")
        work_dir = str(snapshot.work_dir)
        tasks_by_id = {item["id"]: item for item in snapshot.tasks}
        scenes = manifest.get("scenes", ())
        scenes_by_id = {scene["id"]: scene for scene in scenes}
        scene_rows: dict[str, tuple[TextPair, ...]] = {}
        task_locations: dict[str, TaskLocation] = {}

        for scene in scenes:
            scene_id = scene["id"]
            staged: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
            used_speakers: set[str] = set()
            current_speaker: dict[str, Any] | None = None
            for identifier in scene.get("task_ids", ()):
                task = tasks_by_id.get(identifier)
                if task is None:
                    continue
                if task.get("type") == "speaker":
                    current_speaker = task
                    staged.append((task, None))
                    continue
                task_speaker = task.get("speaker") or ""
                # 只折叠紧邻在前、同场景且姓名原文与对白说话人一致的 speaker 任务。
                linked = (
                    current_speaker
                    if current_speaker is not None and task_speaker and current_speaker.get("text") == task_speaker
                    else None
                )
                if linked is not None:
                    used_speakers.add(linked["id"])
                else:
                    current_speaker = None
                staged.append((task, linked))

            rows: list[TextPair] = []
            for task, linked in staged:
                task_id = task["id"]
                if task.get("type") == "speaker" and task_id in used_speakers:
                    continue
                row_index = len(rows)
                standalone_speaker = task.get("type") == "speaker"
                source_speaker = "" if standalone_speaker else (
                    (linked.get("text") if linked is not None else task.get("speaker")) or ""
                )
                raw_speaker_translation = (linked.get("translation") or "") if linked is not None else ""
                translation_speaker = (
                    raw_speaker_translation if raw_speaker_translation.strip() else source_speaker
                )
                raw_source = task.get("text") or ""
                raw_translation = task.get("translation") or ""
                if source_speaker:
                    source = f"{source_speaker}  [{raw_source}]" if raw_source else ""
                    translation = f"{translation_speaker}  [{raw_translation}]" if raw_translation else ""
                else:
                    source = raw_source
                    translation = raw_translation
                speaker_task_id = linked["id"] if linked is not None else None
                rows.append(TextPair(
                    task_id=task_id,
                    source=source,
                    translation=translation,
                    speaker=source_speaker,
                    translation_speaker=translation_speaker,
                    speaker_task_id=speaker_task_id,
                    scene_id=scene_id,
                    row_index=row_index,
                ))
                task_locations[task_id] = TaskLocation(
                    project_id=project_id,
                    scene_id=scene_id,
                    task_id=task_id,
                    row_key=task_id,
                    row_index=row_index,
                    speaker_task_id=speaker_task_id,
                    folded_into=None,
                )
                if linked is not None and linked["id"] not in task_locations:
                    # 折叠后的姓名任务保留真实 ID，定位时映射到其首次并入的对白行。
                    task_locations[linked["id"]] = TaskLocation(
                        project_id=project_id,
                        scene_id=scene_id,
                        task_id=linked["id"],
                        row_key=task_id,
                        row_index=row_index,
                        speaker_task_id=linked["id"],
                        folded_into=task_id,
                    )
            scene_rows[scene_id] = tuple(rows)

        return cls(project_id, work_dir, scenes_by_id, tasks_by_id, scene_rows, task_locations)

    def scene_pairs(self, scene_id: str | None) -> tuple[TextPair, ...]:
        if scene_id is None:
            return ()
        return self.scene_rows.get(scene_id, ())

    def get_scene(self, scene_id: str) -> dict[str, Any] | None:
        return self.scenes_by_id.get(scene_id)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self.tasks_by_id.get(task_id)

    def locate_task(self, task_id: str) -> TaskLocation | None:
        return self.task_locations.get(task_id)

    def row_for_task(self, task_id: str) -> TextPair | None:
        location = self.task_locations.get(task_id)
        if location is None:
            return None
        rows = self.scene_rows.get(location.scene_id, ())
        if 0 <= location.row_index < len(rows) and rows[location.row_index].task_id == location.row_key:
            return rows[location.row_index]
        return None
