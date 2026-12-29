"""场景全文双栏对照；页面只读取Core，不提供译文编辑或模型发送入口。"""
from pathlib import Path
from dataclasses import replace

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QSizePolicy, QVBoxLayout,
)

from .. import _load_snapshot
from ..reading_search import SEARCH_PAGE_SIZE, SearchHit, SearchPage, SearchQuery, search_reading_index
from .parallel_text import ParallelTextView, scene_pairs
from ....ui.common.background_read import BackgroundRead
from ....ui.common.buttons import MotionButton
from ....ui.common.popup import CardPopup
from ....ui.common.surfaces import WhiteSurface
from ....ui.common.widgets import ClickComboBox, IconButton
from ....ui.shell import theme


class TranslationContentPage(WhiteSurface):
    def __init__(self, context, remember):
        super().__init__()
        self.setProperty("minimalPageHeader", True)
        self._context = context
        self._remember = remember
        self._root = None
        self._pending_root = self._workspace_project(context.workspace)
        self._snapshot = None
        self._dirty = True
        self._generation = 0
        self._snapshot_version = 0
        self._query_version = 0
        self._reading = None
        self._scene_id = None
        self._pending_scene = None
        self._search_running = None
        self._pending_search = None
        self._search_page: SearchPage | None = None
        self._search_offset = 0
        self._job = BackgroundRead(self)
        self._job.completed.connect(self._received)
        self._job.failed.connect(self._failed)
        self._job.settled.connect(self._settled)
        self._search_job = BackgroundRead(self)
        self._search_job.completed.connect(self._search_received)
        self._search_job.failed.connect(self._search_failed)
        self._search_job.settled.connect(self._search_settled)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        row = QHBoxLayout()
        row.setContentsMargins(16, 10, 12, 8)
        row.setSpacing(6)
        self.scene = ClickComboBox(compact=True)
        self.scene.setObjectName("translationScene")
        self.scene.setAccessibleName("切换翻译场景")
        self.scene.setMaximumWidth(360)
        self.scene.setStyleSheet(theme.choice_stylesheet(compact=True) + f"""
            QComboBox#translationScene {{ background: transparent; border: none;
                padding: 4px 28px 4px 10px; min-height: 18px; }}
            QComboBox#translationScene:hover, QComboBox#translationScene:focus,
            QComboBox#translationScene[expanded="true"] {{ background: {theme.CONTROL}; }}
        """)
        self.scene.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.scene.setSizeAdjustPolicy(ClickComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.scene.setMinimumContentsLength(4)
        self.scene.hide()
        self.scene.currentIndexChanged.connect(self._show_scene)
        self._search_button = IconButton("search", "搜索译文 (Ctrl+F)", self)
        self._search_button.clicked.connect(self._toggle_search)
        self._more = IconButton("more", "翻译项目操作", self)
        self._more.clicked.connect(self._toggle_menu)
        self._expand = IconButton("expand", "展开或还原窗口", self)
        self._expand.clicked.connect(self._toggle_expanded)
        row.addWidget(self.scene, 1)
        row.addStretch(1)
        row.addWidget(self._search_button)
        row.addWidget(self._more)
        row.addWidget(self._expand)
        layout.addLayout(row)
        self._notice = QLabel()
        self._notice.setWordWrap(True)
        self._notice.setTextFormat(Qt.TextFormat.PlainText)
        self._notice.setStyleSheet(f"color: {theme.ERROR}; padding: 4px 18px 8px;")
        self._notice.hide()
        layout.addWidget(self._notice)
        self._search_panel = self._build_search_panel()
        self._search_panel.hide()
        layout.addWidget(self._search_panel)
        self.reader = ParallelTextView(self)
        self.reader.setAccessibleName("左侧原文，右侧译文")
        layout.addWidget(self.reader, 1)
        open_shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        open_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        open_shortcut.activated.connect(self.open_search)
        close_shortcut = QShortcut(QKeySequence("Esc"), self._search_panel)
        close_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        close_shortcut.activated.connect(self.close_search)
        self._menu = CardPopup(self._more, "translationMenu")
        self._menu.bind_toggle(self._toggle_menu)
        menu = QVBoxLayout(self._menu)
        menu.setContentsMargins(12, 12, 12, 12)
        menu.setSpacing(2)
        self._project_label = QLabel()
        self._project_label.setTextFormat(Qt.TextFormat.PlainText)
        self._project_label.setWordWrap(True)
        self._project_label.setMaximumWidth(300)
        self._project_label.setStyleSheet(f"color: {theme.MUTED}; padding: 6px 10px;")
        menu.addWidget(self._project_label)
        choose = MotionButton("选择翻译项目…", variant="ghost", size="medium")
        choose.setStyleSheet("text-align: left; padding: 6px 10px;")
        choose.clicked.connect(self._choose)
        menu.addWidget(choose)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(160)
        self._timer.timeout.connect(self.refresh)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._run_search)
        self._set_empty()

    def _build_search_panel(self) -> QFrame:
        panel = QFrame(self)
        panel.setObjectName("translationSearchPanel")
        panel.setStyleSheet(f"""
            QFrame#translationSearchPanel {{
                background: {theme.SIDEBAR};
                border-top: 1px solid {theme.BORDER};
                border-bottom: 1px solid {theme.BORDER};
            }}
            QFrame#translationSearchPanel QLineEdit {{
                background: {theme.BACKGROUND};
                color: {theme.TEXT};
                border: 1px solid {theme.CONTROL_BORDER};
                border-radius: 7px;
                padding: 5px 8px;
                selection-background-color: {theme.TEXT_SELECTION};
                selection-color: {theme.TEXT};
            }}
            QFrame#translationSearchPanel QListWidget {{
                background: {theme.BACKGROUND};
                color: {theme.TEXT};
                border: 1px solid {theme.BORDER};
                border-radius: 8px;
                outline: none;
            }}
            QFrame#translationSearchPanel QListWidget::item {{
                padding: 6px 10px;
                border-bottom: 1px solid {theme.BORDER};
            }}
            QFrame#translationSearchPanel QListWidget::item:hover {{
                background: {theme.HOVER};
            }}
            QFrame#translationSearchPanel QListWidget::item:selected {{
                background: {theme.USER_MESSAGE};
                color: {theme.TEXT};
            }}
        """)
        box = QVBoxLayout(panel)
        box.setContentsMargins(16, 10, 12, 10)
        box.setSpacing(8)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)
        self.search_input = QLineEdit(panel)
        self.search_input.setPlaceholderText("搜索原文、译文或人名…")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.returnPressed.connect(self._on_search_filter_changed)
        self.search_scope = ClickComboBox(panel, compact=True)
        self.search_scope.setAccessibleName("搜索范围")
        self.search_scope.addItem("原文和译文", "all")
        self.search_scope.addItem("仅原文", "source")
        self.search_scope.addItem("仅译文", "translation")
        self.search_scope.currentIndexChanged.connect(self._on_search_filter_changed)
        self.needs_human = QCheckBox("待复核", panel)
        self.needs_human.toggled.connect(self._on_search_filter_changed)
        close_button = IconButton("close", "关闭搜索", panel)
        close_button.clicked.connect(self.close_search)
        controls.addWidget(self.search_input, 1)
        controls.addWidget(self.search_scope)
        controls.addWidget(self.needs_human)
        controls.addWidget(close_button)
        box.addLayout(controls)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(6)
        self.search_status = QLabel("输入关键词或勾选待复核开始检索", panel)
        self.search_status.setTextFormat(Qt.TextFormat.PlainText)
        self.search_status.setStyleSheet(f"color: {theme.MUTED}; font-size: 12px;")
        self.search_prev = MotionButton("上一页", variant="ghost", size="small")
        self.search_prev.setEnabled(False)
        self.search_prev.clicked.connect(self._previous_search_page)
        self.search_next = MotionButton("下一页", variant="ghost", size="small")
        self.search_next.setEnabled(False)
        self.search_next.clicked.connect(self._next_search_page)
        footer.addWidget(self.search_status, 1)
        footer.addWidget(self.search_prev)
        footer.addWidget(self.search_next)
        box.addLayout(footer)

        self.search_results = QListWidget(panel)
        self.search_results.setAccessibleName("搜索命中结果")
        self.search_results.setMaximumHeight(220)
        self.search_results.itemClicked.connect(self._on_hit_item_activated)
        self.search_results.itemActivated.connect(self._on_hit_item_activated)
        self.search_results.hide()
        box.addWidget(self.search_results)
        return panel

    def _toggle_search(self) -> None:
        if self._search_panel.isVisible():
            self.close_search()
        else:
            self.open_search()

    def open_search(self) -> None:
        self._search_panel.show()
        self.search_input.setFocus()
        self.search_input.selectAll()
        if self._snapshot is not None and self._current_query().active:
            if (
                self._search_page is None
                or self._search_page.work_dir != str(self._snapshot.work_dir)
                or self._search_page.snapshot_version != self._snapshot_version
            ):
                self._search_offset = 0
                self._query_version += 1
                self._run_search()

    def close_search(self) -> None:
        self._search_timer.stop()
        self._pending_search = None
        self._query_version += 1
        self._search_panel.hide()
        self.reader.clear_located()

    def _current_query(self) -> SearchQuery:
        scope = self.search_scope.currentData() or "all"
        return SearchQuery(
            text=self.search_input.text(),
            scope=scope,
            needs_human_only=self.needs_human.isChecked(),
            page_size=SEARCH_PAGE_SIZE,
        )

    def _invalidate_search(self) -> None:
        """项目切换或快照刷新后作废旧游标与旧命中，不把旧页码沿用到新快照。"""
        self._search_timer.stop()
        self._pending_search = None
        self._search_page = None
        self._search_offset = 0
        self._query_version += 1
        self.search_results.clear()
        self.search_results.hide()
        self.search_prev.setEnabled(False)
        self.search_next.setEnabled(False)
        if self._snapshot is None:
            self.search_status.setText("请先打开翻译项目")
        elif self._current_query().active:
            self.search_status.setText("检索中…")
        else:
            self.search_status.setText("输入关键词或勾选待复核开始检索")

    def _on_search_text_changed(self, _text: str) -> None:
        self._search_offset = 0
        self._query_version += 1
        self._pending_search = None
        self.search_prev.setEnabled(False)
        self.search_next.setEnabled(False)
        if not self._current_query().active:
            self._search_timer.stop()
            self._search_page = None
            self.search_results.clear()
            self.search_results.hide()
            self.search_status.setText("输入关键词或勾选待复核开始检索")
            return
        if self._snapshot is None:
            self.search_status.setText("请先打开翻译项目")
            return
        self.search_status.setText("查找中…")
        self._search_timer.start()

    def _on_search_filter_changed(self, *_args) -> None:
        self._search_timer.stop()
        self._search_offset = 0
        self._query_version += 1
        self._pending_search = None
        self.search_prev.setEnabled(False)
        self.search_next.setEnabled(False)
        self._run_search()

    def _previous_search_page(self) -> None:
        page = self._search_page
        if (
            page is None
            or self._snapshot is None
            or not page.has_previous
            or page.previous_offset is None
            or page.work_dir != str(self._snapshot.work_dir)
            or page.snapshot_version != self._snapshot_version
        ):
            return
        self._search_offset = page.previous_offset
        self._query_version += 1
        self._run_search()

    def _next_search_page(self) -> None:
        page = self._search_page
        if (
            page is None
            or self._snapshot is None
            or not page.has_next
            or page.next_offset is None
            or page.work_dir != str(self._snapshot.work_dir)
            or page.snapshot_version != self._snapshot_version
        ):
            return
        self._search_offset = page.next_offset
        self._query_version += 1
        self._run_search()

    def _run_search(self) -> None:
        self._search_timer.stop()
        query = self._current_query()
        if not query.active:
            self._pending_search = None
            self._search_page = None
            self.search_results.clear()
            self.search_results.hide()
            self.search_prev.setEnabled(False)
            self.search_next.setEnabled(False)
            self.search_status.setText("输入关键词或勾选待复核开始检索")
            return
        if self._snapshot is None or self._pending_root not in {None, self._root}:
            self._pending_search = None
            self.search_status.setText("正在等待项目加载…")
            return
        request = (self._root, self._snapshot_version, self._query_version, self._snapshot, query, self._search_offset)
        if self._search_job.worker is not None:
            # 后台正在执行较早查询时只保留最新条件，等前一次退出后再合并执行。
            self._pending_search = request
            self.search_status.setText("查找中…")
            return
        self._start_search(request)

    def _start_search(self, request) -> None:
        root, snapshot_version, query_version, snapshot, query, offset = request
        self._pending_search = None
        self._search_running = (root, snapshot_version, query_version)
        self.search_status.setText("查找中…")
        self.search_prev.setEnabled(False)
        self.search_next.setEnabled(False)

        def run():
            reading = snapshot.ensure_reading_index()
            return search_reading_index(
                reading,
                query,
                offset=offset,
                snapshot_version=snapshot_version,
                query_version=query_version,
            )

        self._search_job.start(run)

    def _search_received(self, page: SearchPage) -> None:
        if (
            self._snapshot is None
            or self._pending_root not in {None, self._root}
            or page.work_dir != str(self._snapshot.work_dir)
            or page.snapshot_version != self._snapshot_version
            or page.query_version != self._query_version
        ):
            return
        self._search_page = page
        self.search_results.clear()
        if not page.hits:
            self.search_results.hide()
            self.search_prev.setEnabled(page.has_previous)
            self.search_next.setEnabled(False)
            self.search_status.setText("没有找到匹配内容")
            return
        for hit in page.hits:
            item = QListWidgetItem(self._format_hit_label(hit))
            item.setData(Qt.ItemDataRole.UserRole, hit)
            self.search_results.addItem(item)
        self.search_results.show()
        self.search_results.scrollToTop()
        start = page.offset + 1
        end = page.offset + len(page.hits)
        total_pages = max(1, (page.total + page.page_size - 1) // page.page_size)
        current_page = (page.offset // page.page_size) + 1
        self.search_status.setText(f"共 {page.total} 处 · 第 {current_page} / {total_pages} 页（{start}–{end}）")
        self.search_prev.setEnabled(page.has_previous)
        self.search_next.setEnabled(page.has_next)

    def _search_failed(self, message: str) -> None:
        if (
            self._pending_root not in {None, self._root}
            or self._search_running != (self._root, self._snapshot_version, self._query_version)
        ):
            return
        self.search_status.setText(f"检索失败：{message}")
        self.search_prev.setEnabled(False)
        self.search_next.setEnabled(False)

    def _search_settled(self) -> None:
        self._search_running = None
        pending = self._pending_search
        self._pending_search = None
        if pending is None:
            return
        root, snapshot_version, query_version, *_ = pending
        if (
            self._snapshot is not None
            and self._pending_root in {None, self._root}
            and (root, snapshot_version, query_version) == (self._root, self._snapshot_version, self._query_version)
        ):
            self._start_search(pending)

    @staticmethod
    def _format_hit_label(hit: SearchHit) -> str:
        tags = [hit.scene_title]
        if hit.folded_speaker:
            tags.append("人名")
        if hit.status == "NEEDS_HUMAN":
            tags.append("待复核")
        source = " ".join(hit.source.splitlines()).strip()
        translation = " ".join(hit.translation.splitlines()).strip() or "（未译）"
        if len(source) > 72:
            source = source[:72] + "…"
        if len(translation) > 72:
            translation = translation[:72] + "…"
        return f"[{' · '.join(tags)}]\n{source}\n{translation}"

    def _on_hit_item_activated(self, item: QListWidgetItem) -> None:
        hit = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(hit, SearchHit):
            self.locate_hit(hit)

    def locate_hit(self, hit: SearchHit) -> bool:
        """按命中携带的项目、快照版本、Scene 与显示行身份跳转，不凭文本猜测。"""
        if (
            self._snapshot is None
            or self._pending_root not in {None, self._root}
            or hit.work_dir != str(self._snapshot.work_dir)
            or hit.snapshot_version != self._snapshot_version
        ):
            self.search_status.setText("项目内容已变化，请按最新结果定位")
            if self._snapshot is not None and self._current_query().active:
                self._search_offset = 0
                self._query_version += 1
                self._run_search()
            return False
        reading = self._snapshot.ensure_reading_index()
        location = reading.locate_task(hit.task_id)
        target_scene = location.scene_id if location is not None else hit.scene_id
        target_row_key = location.row_key if location is not None else hit.row_key
        index = self.scene.findData(target_scene)
        if index < 0:
            self.search_status.setText("目标场景已不在当前项目中")
            return False
        if self.scene.currentIndex() != index:
            self.scene.setCurrentIndex(index)
        located = self.reader.locate_row(target_row_key)
        if not located:
            self.search_status.setText("目标段落在当前场景中未找到")
        return located

    @staticmethod
    def _workspace_project(workspace):
        if not workspace:
            return None
        path = Path(workspace).expanduser().resolve()
        return str(path) if (path / "project.json").is_file() else None

    def bind_context(self, context):
        changed = context.conversation_id != self._context.conversation_id
        if context.conversation_id is None and self._context.conversation_id is None:
            changed = (context.project_id, context.workspace) != (self._context.project_id, self._context.workspace)
        if changed:
            # 显式在另一对话打开页面才切换；独立窗口不跟随普通聊天导航。
            self._generation += 1
            self._snapshot_version += 1
            self._root = self._pending_root = None
            self._snapshot = None
            self._scene_id = self._pending_scene = None
            self.scene.clear()
            self.reader.clear_located()
            self.reader.set_pairs(())
            self._notice.hide()
            self._invalidate_search()
        self._context = context
        if context.resource_id is not None:
            if not context.workspace:
                raise ValueError("查看翻译引用需要原工作区。")
            self.bind_selection(context.conversation_id, context.workspace, context.resource_id)
            return
        if self._root is None and self._pending_root is None:
            self._pending_root = self._workspace_project(context.workspace)
            self._dirty = True
        self._set_empty()

    @property
    def conversation_id(self):
        return self._context.conversation_id

    def show_notice(self, text):
        self._notice.setText(text)
        self._notice.show()

    def restore_selection(self, root, scene_id):
        """恢复经过校验后保存的用户选择；目录失效也保留原路径供重新选择。"""
        self._request_project(root, scene_id)

    def bind_selection(self, conversation_id, workspace, work_dir):
        """工具引用不是权限；链接失效或越界时保留原内容并显示原因。"""
        try:
            allowed = Path(workspace).resolve(strict=True)
            root = (allowed / work_dir).resolve(strict=True)
            if not root.is_relative_to(allowed) or not root.is_dir():
                raise ValueError("翻译项目不在当前工作区内，或目录无效。")
        except (OSError, ValueError, RuntimeError) as exc:
            self.show_notice(f"无法选择翻译项目：{exc}")
            return
        self.bind_context(replace(self._context, conversation_id=conversation_id,
                                  workspace=str(allowed), resource_id=None))
        self._request_project(str(root))

    def _request_project(self, root, scene_id=None):
        self._generation += 1
        if root != self._root:
            self._snapshot_version += 1
            self._invalidate_search()
        self._pending_root = root
        self._pending_scene = scene_id
        self._notice.hide()
        self._dirty = True
        self._set_empty()
        if self.isVisible():
            self.refresh()

    def close_block(self):
        return self._job.close_block() or self._search_job.close_block()

    def invalidate(self, root):
        # 主运行的工作区可包含翻译项目；审核后成功提交沿原exclusive通知刷新。
        selected = self._pending_root or self._root
        if selected and Path(selected).resolve().is_relative_to(Path(root).resolve()):
            self._dirty = True
            if self.isVisible():
                self._timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        # 再次打开时重读已保存内容；没有后台轮询，也不增加模型请求。
        self._dirty = True
        if self._dirty:
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        self._search_timer.stop()
        self._menu.hide()
        super().hideEvent(event)

    def _toggle_menu(self):
        if self._menu.is_open:
            self._menu.dismiss(restore_focus=True)
            return
        self._project_label.setText(self._pending_root or self._root or "尚未选择翻译项目")
        self._menu.adjustSize()
        self._menu.resize(max(230, self._menu.width()), self._menu.height())
        anchor = self._more.mapToGlobal(QPoint(self._more.width(), self._more.height() + 2))
        area = self.screen().availableGeometry()
        self._menu.move(max(area.left() + 4, anchor.x() - self._menu.width()),
                        min(anchor.y(), area.bottom() - self._menu.height() - 4))
        self._menu.present()

    def _toggle_expanded(self):
        window = self.window()
        if window.isMaximized():
            window.showNormal()
        else:
            window.showMaximized()

    def _choose(self):
        self._menu.dismiss()
        root = QFileDialog.getExistingDirectory(self, "选择已有翻译项目", self._pending_root or self._root or "")
        if root:
            # 选错目录不丢失原快照，等新目录通过Core校验后再提交显示。
            self._request_project(str(Path(root).resolve()))

    def refresh(self):
        if self._job.worker is not None:
            self._dirty = True
            return
        root = self._pending_root or self._root
        if not root:
            return
        generation = self._generation
        self._dirty = False
        self._reading = generation, root
        workspace = self._context.workspace if self._pending_root or self._root else None
        def read():
            # Agent选择必须检查固定项目文件的真实路径；手动目录仍允许用户显式选取外部项目。
            if workspace and Path(root).is_relative_to(Path(workspace)):
                from ..project_access import load_workspace_project
                snapshot = load_workspace_project(Path(root).relative_to(Path(workspace)).as_posix(), Path(workspace))
            else:
                snapshot = _load_snapshot(Path(root))
            # 在后台线程构建只读阅读索引，避免界面切换场景时重复遍历全项目。
            snapshot.ensure_reading_index()
            return generation, root, snapshot
        self._job.start(read)

    def _received(self, result):
        generation, root, snapshot = result
        if (generation, root) != (self._generation, self._pending_root or self._root):
            return
        changed = root != self._root
        selected = self._pending_scene
        if selected is None and not changed:
            selected = self.scene.currentData()
        self._root = root
        self._pending_root = None
        self._pending_scene = None
        self._snapshot_version += 1
        if changed:
            self._scene_id = None
            self.reader.clear_located()
        self._snapshot = snapshot
        self._notice.hide()
        self.scene.blockSignals(True)
        self.scene.clear()
        for scene in snapshot.manifest["scenes"]:
            self.scene.addItem(scene["title"], scene["id"])
        self.scene.setCurrentIndex(max(0, self.scene.findData(selected)))
        self.scene.blockSignals(False)
        self.scene.setToolTip(root)
        self.scene.setEnabled(bool(self.scene.count()))
        self.scene.setVisible(bool(self.scene.count()))
        self._show_scene()
        self._invalidate_search()
        if self._search_panel.isVisible() and self._current_query().active:
            self._run_search()

    def _failed(self, message):
        if self._reading != (self._generation, self._pending_root or self._root):
            return
        root = self._pending_root or self._root
        self.show_notice(f"读取失败：{root}\n{message}" + ("；当前内容保留。" if self._snapshot else ""))
        if self._snapshot is None:
            self.reader.set_empty_text("请从右上角菜单重新选择翻译项目。")

    def _settled(self):
        self._reading = None
        if self._dirty and self.isVisible():
            self._timer.start()

    def _set_empty(self):
        if self._snapshot is None:
            self.scene.setEnabled(False)
            self.scene.hide()
            self.reader.set_empty_text("正在读取…" if self._pending_root or self._root else "请让 Agent 选择翻译项目，或从右上角 ⋯ 手动选择")

    def _show_scene(self, *_):
        if self._snapshot is None:
            return
        scene_id = self.scene.currentData()
        pairs = scene_pairs(self._snapshot, scene_id)
        self.reader.set_empty_text("这个场景没有文本。")
        self.reader.set_pairs(pairs, preserve=scene_id == self._scene_id)
        self._scene_id = scene_id
        if self._pending_root == self._root:
            # 同项目重读期间的手动切换优先于打开页面时的旧Scene。
            self._pending_scene = scene_id
        if self._pending_root is None:
            self._remember(self.conversation_id, self._root, self._context.workspace, scene_id)
