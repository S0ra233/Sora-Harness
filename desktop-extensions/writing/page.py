"""写作工作台只读页面（首版 D18）；按会话与书根隔离目录、章节和滚动位置，不发起模型请求。"""
import logging
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPlainTextEdit, QSplitter, QVBoxLayout, QWidget,
)

from desktop.plugin_api.ui import ClickComboBox, CloseBlock, ElidedLabel, MotionButton, WhiteSurface, theme
from .book_config import BOOK_CONFIG_REL, BookConfig, load_book_config, save_selected_style
from .book_store import BookCatalog, BookIdentity, DocumentSnapshot, read_document, resolve_book_identity, scan_book
from .outline_trace import (
    OutlineTrace, build_outline_prompt, format_trace_summary, inspect_outline_trace, is_outline_candidate_path,
)
from .view_state import WritingViewState, WritingViewStore


class _ReadWorker(QThread):
    """独立只读后台线程；避免目录扫描或读盘阻塞界面，并在退出后才解除关闭保护。"""

    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, parent=None) -> None:
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            result = self._fn()
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)
        else:
            self.completed.emit(result)


class WritingWorkspacePage(WhiteSurface):
    """单书目录与正文只读页；为 D21–D22 的本地编辑与脏草稿保护预留清晰切换守卫。"""

    def __init__(self, context, store: WritingViewStore, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("minimalPageHeader", True)
        self.setObjectName("writingWorkspacePage")
        self._store = store
        self._context = context
        self._generation = 0
        self._book: BookIdentity | None = None
        self._catalog: BookCatalog | None = None
        self._book_config: BookConfig | None = None
        self._current_rel_path: str | None = None
        self._current_doc: DocumentSnapshot | None = None
        self._current_trace: OutlineTrace | None = None
        self._pending_restore_rel: str | None = None
        self._pending_restore_scroll: int = 0

        self._scan_worker: _ReadWorker | None = None
        self._scan_running: tuple[int, str] | None = None
        self._pending_scan: tuple[int, str] | None = None

        self._doc_worker: _ReadWorker | None = None
        self._doc_running: tuple[int, str, str] | None = None
        self._pending_doc: tuple[int, str, str] | None = None

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(160)
        self._refresh_timer.timeout.connect(self.refresh)

        self._scroll_save_timer = QTimer(self)
        self._scroll_save_timer.setSingleShot(True)
        self._scroll_save_timer.setInterval(180)
        self._scroll_save_timer.timeout.connect(self._persist_view_state)

        self._build_ui()
        self.bind_context(context)

    def _build_ui(self) -> None:
        self.setStyleSheet(f"""
            QWidget#writingWorkspacePage QListWidget {{
                background: {theme.SIDEBAR};
                color: {theme.TEXT};
                border: none;
                border-right: 1px solid {theme.BORDER};
                outline: none;
                padding: 8px 6px;
            }}
            QWidget#writingWorkspacePage QListWidget::item {{
                padding: 7px 10px;
                margin: 1px 2px;
                border-radius: 7px;
            }}
            QWidget#writingWorkspacePage QListWidget::item:hover {{
                background: {theme.HOVER};
            }}
            QWidget#writingWorkspacePage QListWidget::item:selected {{
                background: {theme.SELECTED};
                color: {theme.TEXT};
            }}
            QWidget#writingWorkspacePage QPlainTextEdit {{
                background: {theme.BACKGROUND};
                color: {theme.TEXT};
                border: none;
                padding: 18px 24px;
                font-size: 15px;
                selection-background-color: {theme.TEXT_SELECTION};
                selection-color: {theme.TEXT};
            }}
        """)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        header = QFrame(self)
        header.setStyleSheet(f"border-bottom: 1px solid {theme.BORDER}; background: {theme.BACKGROUND};")
        header_row = QHBoxLayout(header)
        header_row.setContentsMargins(16, 10, 14, 10)
        header_row.setSpacing(10)

        title_box = QVBoxLayout()
        title_box.setContentsMargins(0, 0, 0, 0)
        title_box.setSpacing(2)
        self.book_title = ElidedLabel("写作工作台")
        self.book_title.setStyleSheet(f"font-size: 15px; font-weight: 600; color: {theme.TEXT};")
        self.book_subtitle = ElidedLabel("尚未绑定书籍工作区")
        self.book_subtitle.setStyleSheet(f"font-size: 12px; color: {theme.MUTED};")
        title_box.addWidget(self.book_title)
        title_box.addWidget(self.book_subtitle)

        self.refresh_button = MotionButton("刷新目录", variant="ghost", size="small")
        self.refresh_button.clicked.connect(self.refresh)
        header_row.addLayout(title_box, 1)
        header_row.addWidget(self.refresh_button)
        outer.addWidget(header)

        style_bar = QFrame(self)
        style_bar.setStyleSheet(f"border-bottom: 1px solid {theme.BORDER}; background: {theme.SIDEBAR};")
        style_row = QHBoxLayout(style_bar)
        style_row.setContentsMargins(16, 7, 14, 7)
        style_row.setSpacing(8)
        style_label = QLabel("本书文风", style_bar)
        style_label.setTextFormat(Qt.TextFormat.PlainText)
        style_label.setStyleSheet(f"color: {theme.MUTED}; font-size: 12px;")
        self.style_combo = ClickComboBox(style_bar, compact=True)
        self.style_combo.setAccessibleName("选择本书文风档案")
        self.style_combo.setMinimumWidth(200)
        self.style_combo.setMaximumWidth(360)
        self.style_combo.currentIndexChanged.connect(self._on_style_selected)
        self.style_hint = ElidedLabel("未绑定书籍")
        self.style_hint.setStyleSheet(f"color: {theme.MUTED}; font-size: 12px;")
        self.copy_prompt_button = MotionButton("复制提示给主聊天", variant="ghost", size="small")
        self.copy_prompt_button.clicked.connect(self._copy_chat_prompt)
        style_row.addWidget(style_label)
        style_row.addWidget(self.style_combo)
        style_row.addWidget(self.style_hint, 1)
        style_row.addWidget(self.copy_prompt_button)
        outer.addWidget(style_bar)

        self.notice = QLabel(self)
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setStyleSheet(f"color: {theme.ERROR}; padding: 6px 16px; background: {theme.SIDEBAR};")
        self.notice.hide()
        outer.addWidget(self.notice)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)

        self.doc_list = QListWidget(splitter)
        self.doc_list.setAccessibleName("本书文稿目录")
        self.doc_list.setMinimumWidth(210)
        self.doc_list.setMaximumWidth(360)
        self.doc_list.currentItemChanged.connect(self._on_doc_selected)

        right = QWidget(splitter)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        self.doc_header = ElidedLabel("未打开文稿")
        self.doc_header.setStyleSheet(
            f"color: {theme.MUTED}; font-size: 12px; padding: 8px 24px; "
            f"border-bottom: 1px solid {theme.BORDER}; background: {theme.BACKGROUND};"
        )
        right_layout.addWidget(self.doc_header)

        self.trace_bar = QLabel(right)
        self.trace_bar.setWordWrap(True)
        self.trace_bar.setTextFormat(Qt.TextFormat.PlainText)
        self.trace_bar.setAccessibleName("细纲来源与审阅状态")
        self.trace_bar.setStyleSheet(
            f"color: {theme.MUTED}; font-size: 12px; padding: 7px 24px; "
            f"border-bottom: 1px solid {theme.BORDER}; background: {theme.SIDEBAR};"
        )
        self.trace_bar.hide()
        right_layout.addWidget(self.trace_bar)

        self.reader = QPlainTextEdit(right)
        self.reader.setReadOnly(True)
        self.reader.setAccessibleName("书稿只读正文")
        self.reader.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.reader.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)
        right_layout.addWidget(self.reader, 1)

        splitter.addWidget(self.doc_list)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([250, 720])
        outer.addWidget(splitter, 1)

    @property
    def conversation_id(self) -> str | None:
        return self._context.conversation_id

    @property
    def current_book(self) -> BookIdentity | None:
        return self._book

    @property
    def current_rel_path(self) -> str | None:
        return self._current_rel_path

    @property
    def selected_style_path(self) -> str | None:
        return self._book_config.selected_style if self._book_config is not None else None

    @property
    def current_trace(self) -> OutlineTrace | None:
        return self._current_trace

    def has_unsaved_draft(self) -> bool:
        """为 D21–D22 编辑态预留的未保存草稿查询钩子；只读阶段恒为 False。"""
        return False

    def _can_leave_document(self, _reason: str) -> bool:
        """切书、切章或外部覆盖前的统一守卫；D22 将在此接入草稿保存与冲突确认。"""
        return not self.has_unsaved_draft()

    def show_notice(self, text: str) -> None:
        self.notice.setText(text)
        self.notice.show()

    def clear_notice(self) -> None:
        self.notice.clear()
        self.notice.hide()

    def close_block(self) -> CloseBlock | None:
        if self._scan_worker is not None or self._doc_worker is not None:
            return CloseBlock("写作页正在读取文件", "请等待当前书目或文稿读取结束后再关闭。")
        return None

    def bind_context(self, context) -> None:
        """按 (conversation_id, workspace) 绑定书根，区分普通聊天与工作会话。"""
        same_conv = context.conversation_id == self._context.conversation_id
        same_workspace = context.workspace == self._context.workspace
        if same_conv and same_workspace and self._book is not None:
            self._context = context
            return
        if not self._can_leave_document("switch_context"):
            return

        self._persist_view_state()
        self._context = context
        self._generation += 1
        self._pending_scan = None
        self._pending_doc = None
        self._catalog = None
        self._book_config = None
        self._current_rel_path = None
        self._current_doc = None
        self._current_trace = None
        self._pending_restore_rel = None
        self._pending_restore_scroll = 0
        self.clear_notice()
        self.trace_bar.clear()
        self.trace_bar.hide()
        self._reset_style_bar(enabled=False, hint="未绑定书籍")

        if not context.workspace:
            self._book = None
            self.book_title.setText("写作工作台")
            self.book_subtitle.setText("普通聊天未绑定书籍工作区")
            self.doc_list.blockSignals(True)
            self.doc_list.clear()
            self.doc_list.blockSignals(False)
            self.doc_header.setText("请选择工作项目")
            self.reader.setPlainText(
                "当前是普通聊天，尚未绑定书籍目录。\n\n"
                "请先打开或新建一个工作项目会话（一个工作区对应一本书），再发送 /写作 或 /writing 打开本书目录。"
            )
            self.refresh_button.setEnabled(False)
            self._reset_style_bar(enabled=False, hint="普通聊天未绑定书籍")
            return

        try:
            book = resolve_book_identity(context.workspace)
        except ValueError as exc:
            self._book = None
            self.book_title.setText("写作工作台")
            self.book_subtitle.setText("工作区目录不可用")
            self.doc_list.blockSignals(True)
            self.doc_list.clear()
            self.doc_list.blockSignals(False)
            self.doc_header.setText("无法读取书籍目录")
            self.reader.setPlainText("")
            self.refresh_button.setEnabled(False)
            self._reset_style_bar(enabled=False, hint="书籍目录不可用")
            self.show_notice(str(exc))
            return

        self._book = book
        self.refresh_button.setEnabled(True)
        self.book_title.setText(book.title)
        self.book_subtitle.setText(f"书根：{book.root}")
        self.doc_header.setText("正在扫描本书目录…")
        self.reader.setPlainText("")

        saved = self._store.get(context.conversation_id, book.book_id)
        if self._store.error:
            self.show_notice(self._store.error)
        if saved is not None:
            self._pending_restore_rel = saved.rel_path
            self._pending_restore_scroll = saved.scroll_value

        self._request_scan(self._generation, book.root)

    def refresh(self) -> None:
        """显式或受外部文件变更通知后重读当前书目与当前文稿。"""
        if self._book is None:
            return
        if self._current_rel_path is not None:
            self._pending_restore_rel = self._current_rel_path
            self._pending_restore_scroll = self.reader.verticalScrollBar().value()
        self._request_scan(self._generation, self._book.root)

    def invalidate(self, root: str) -> None:
        """主聊天工具修改该书目录内文件后，防抖刷新当前书目。"""
        if self._book is None:
            return
        try:
            book_path = Path(self._book.root).resolve()
            changed_path = Path(root).resolve()
        except OSError:
            return
        if book_path.is_relative_to(changed_path) or changed_path.is_relative_to(book_path):
            if self.isVisible():
                self._refresh_timer.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._book is not None and self._catalog is None and self._scan_worker is None:
            self._request_scan(self._generation, self._book.root)

    def hideEvent(self, event) -> None:
        self._refresh_timer.stop()
        self._scroll_save_timer.stop()
        self._persist_view_state()
        super().hideEvent(event)

    def _request_scan(self, generation: int, book_root: str) -> None:
        request = (generation, book_root)
        if self._scan_worker is not None:
            self._pending_scan = request
            return
        self._start_scan(request)

    def _start_scan(self, request: tuple[int, str]) -> None:
        generation, book_root = request
        self._pending_scan = None
        self._scan_running = request
        worker = _ReadWorker(lambda: (scan_book(book_root), load_book_config(book_root)), self)
        self._scan_worker = worker
        worker.completed.connect(lambda payload, req=request: self._on_scan_completed(req, payload))
        worker.failed.connect(lambda msg, req=request: self._on_scan_failed(req, msg))
        worker.finished.connect(lambda w=worker: self._on_scan_finished(w))
        worker.start()

    def _on_scan_completed(self, request: tuple[int, str], payload: tuple[BookCatalog, BookConfig]) -> None:
        generation, book_root = request
        if self._book is None or generation != self._generation or book_root != self._book.root:
            return
        catalog, book_config = payload
        self._catalog = catalog
        self._book_config = book_config
        notices = []
        if self._store.error:
            notices.append(self._store.error)
        if book_config.error:
            notices.append(book_config.error)
        if catalog.truncated:
            notices.append("书目录条目较多，列表仅展示前 2000 项扫描结果。")
        if notices:
            self.show_notice("\n".join(notices))
        else:
            self.clear_notice()

        self._populate_style_bar(catalog, book_config)

        self.doc_list.blockSignals(True)
        self.doc_list.clear()
        target_row = -1
        wanted = self._pending_restore_rel or self._current_rel_path
        for doc in catalog.documents:
            item = QListWidgetItem(f"[{doc.category}] {doc.title}\n{doc.rel_path}")
            item.setData(Qt.ItemDataRole.UserRole, doc.rel_path)
            self.doc_list.addItem(item)
            if wanted is not None and doc.rel_path == wanted:
                target_row = self.doc_list.count() - 1
        self.doc_list.blockSignals(False)

        if not catalog.documents:
            self._current_rel_path = None
            self._current_doc = None
            self._current_trace = None
            self.trace_bar.clear()
            self.trace_bar.hide()
            self.doc_header.setText("本书目录暂无可浏览文稿")
            self.reader.setPlainText(
                "当前书根下未找到 .md 或 .txt 文稿。\n\n"
                "可以先在主聊天或本地创建 大纲/、细纲/、正文/ 等文稿后点击“刷新目录”。"
            )
            return

        if target_row < 0:
            target_row = 0
            self._pending_restore_scroll = 0
        self.doc_list.setCurrentRow(target_row)

    def _on_scan_failed(self, request: tuple[int, str], message: str) -> None:
        generation, book_root = request
        if self._book is None or generation != self._generation or book_root != self._book.root:
            return
        self.show_notice(f"书目扫描失败：{message}")

    def _on_scan_finished(self, worker: _ReadWorker) -> None:
        if self._scan_worker is worker:
            self._scan_worker = None
            self._scan_running = None
        worker.deleteLater()
        pending = self._pending_scan
        self._pending_scan = None
        if pending is not None and self._book is not None:
            generation, book_root = pending
            if generation == self._generation and book_root == self._book.root:
                self._start_scan(pending)

    def _on_doc_selected(self, current: QListWidgetItem | None, previous: QListWidgetItem | None) -> None:
        if current is None or self._book is None:
            return
        rel_path = current.data(Qt.ItemDataRole.UserRole)
        if not isinstance(rel_path, str):
            return
        if rel_path != self._current_rel_path and not self._can_leave_document("switch_document"):
            self.doc_list.blockSignals(True)
            self.doc_list.setCurrentItem(previous)
            self.doc_list.blockSignals(False)
            return
        if rel_path != self._pending_restore_rel:
            self._pending_restore_scroll = 0
        self._current_rel_path = rel_path
        self.doc_header.setText(f"{self._book.title} · {rel_path}（正在读取…）")
        self._request_doc(self._generation, self._book.root, rel_path)

    def select_document(self, rel_path: str) -> bool:
        """按相对路径切换当前选中文档，供调用方和测试复用。"""
        for index in range(self.doc_list.count()):
            item = self.doc_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == rel_path:
                self.doc_list.setCurrentRow(index)
                return True
        return False

    def _request_doc(self, generation: int, book_root: str, rel_path: str) -> None:
        request = (generation, book_root, rel_path)
        if self._doc_worker is not None:
            self._pending_doc = request
            return
        self._start_doc(request)

    def _start_doc(self, request: tuple[int, str, str]) -> None:
        generation, book_root, rel_path = request
        self._pending_doc = None
        self._doc_running = request

        def _load():
            snapshot = read_document(book_root, rel_path)
            trace = inspect_outline_trace(book_root, snapshot) if is_outline_candidate_path(snapshot.rel_path) else None
            return snapshot, trace

        worker = _ReadWorker(_load, self)
        self._doc_worker = worker
        worker.completed.connect(lambda payload, req=request: self._on_doc_completed(req, payload))
        worker.failed.connect(lambda msg, req=request: self._on_doc_failed(req, msg))
        worker.finished.connect(lambda w=worker: self._on_doc_finished(w))
        worker.start()

    def _on_doc_completed(
        self,
        request: tuple[int, str, str],
        payload: tuple[DocumentSnapshot, OutlineTrace | None],
    ) -> None:
        generation, book_root, rel_path = request
        if (
            self._book is None
            or generation != self._generation
            or book_root != self._book.root
            or rel_path != self._current_rel_path
        ):
            return
        snapshot, trace = payload
        self._current_doc = snapshot
        self._current_trace = trace
        if trace is not None:
            self.doc_header.setText(f"{self._book.title} · {snapshot.rel_path} · {trace.status_label} · 只读")
            self.trace_bar.setText(format_trace_summary(trace))
            if trace.source_state in ("changed", "missing", "invalid") or trace.parse_error is not None:
                self.trace_bar.setStyleSheet(
                    f"color: {theme.ERROR}; font-size: 12px; padding: 7px 24px; "
                    f"border-bottom: 1px solid {theme.BORDER}; background: {theme.SIDEBAR};"
                )
            else:
                self.trace_bar.setStyleSheet(
                    f"color: {theme.MUTED}; font-size: 12px; padding: 7px 24px; "
                    f"border-bottom: 1px solid {theme.BORDER}; background: {theme.SIDEBAR};"
                )
            self.trace_bar.show()
        else:
            self.doc_header.setText(f"{self._book.title} · {snapshot.rel_path} · 只读")
            self.trace_bar.clear()
            self.trace_bar.hide()
        self.reader.verticalScrollBar().blockSignals(True)
        self.reader.setPlainText(snapshot.text)
        scroll_target = self._pending_restore_scroll if self._pending_restore_rel == snapshot.rel_path else 0
        bar = self.reader.verticalScrollBar()
        bar.setValue(max(0, min(bar.maximum(), scroll_target)))
        self.reader.verticalScrollBar().blockSignals(False)
        self._pending_restore_rel = None
        self._pending_restore_scroll = 0
        self._persist_view_state()

    def _on_doc_failed(self, request: tuple[int, str, str], message: str) -> None:
        generation, book_root, rel_path = request
        if (
            self._book is None
            or generation != self._generation
            or book_root != self._book.root
            or rel_path != self._current_rel_path
        ):
            return
        self.show_notice(f"文稿读取失败（{rel_path}）：{message}")

    def _on_doc_finished(self, worker: _ReadWorker) -> None:
        if self._doc_worker is worker:
            self._doc_worker = None
            self._doc_running = None
        worker.deleteLater()
        pending = self._pending_doc
        self._pending_doc = None
        if pending is not None and self._book is not None:
            generation, book_root, rel_path = pending
            if generation == self._generation and book_root == self._book.root and rel_path == self._current_rel_path:
                self._start_doc(pending)

    def _on_scroll_changed(self, _value: int) -> None:
        if self._book is not None and self._current_doc is not None and self._context.conversation_id:
            self._scroll_save_timer.start()

    def _reset_style_bar(self, *, enabled: bool, hint: str) -> None:
        self.style_combo.blockSignals(True)
        self.style_combo.clear()
        self.style_combo.addItem("（未选定文风）", None)
        self.style_combo.setEnabled(enabled)
        self.style_combo.blockSignals(False)
        self.style_hint.setText(hint)
        self.copy_prompt_button.setEnabled(enabled)

    def _populate_style_bar(self, catalog: BookCatalog, config: BookConfig) -> None:
        style_docs = [doc for doc in catalog.documents if doc.category == "文风"]
        self.style_combo.blockSignals(True)
        self.style_combo.clear()
        self.style_combo.addItem("（未选定文风）", None)
        for doc in style_docs:
            self.style_combo.addItem(f"{doc.title}（{doc.rel_path}）", doc.rel_path)

        selected = config.selected_style
        selected_index = 0
        if selected is not None:
            existing_index = self.style_combo.findData(selected)
            if existing_index >= 0:
                selected_index = existing_index
            else:
                self.style_combo.addItem(f"{selected}（文件缺失）", selected)
                selected_index = self.style_combo.count() - 1
        self.style_combo.setCurrentIndex(selected_index)
        self.style_combo.setEnabled(True)
        self.style_combo.blockSignals(False)
        self.copy_prompt_button.setEnabled(True)

        if selected is not None and config.error is None:
            self.style_hint.setText(f"已选定：{selected}（记录于 {BOOK_CONFIG_REL}）")
        elif selected is not None and config.error is not None:
            self.style_hint.setText("已选文风缺失，请重新选择")
        elif style_docs:
            self.style_hint.setText(f"有 {len(style_docs)} 份文风候选，尚未选定")
        else:
            self.style_hint.setText("暂无文风档案，可在主聊天拆解参考或自行填写")

    def select_style(self, rel_path: str | None) -> bool:
        """按相对路径切换本书文风选择，供界面或测试调用。"""
        index = self.style_combo.findData(rel_path)
        if index < 0:
            return False
        self.style_combo.setCurrentIndex(index)
        return True

    def _on_style_selected(self, index: int) -> None:
        if self._book is None or index < 0:
            return
        rel_path = self.style_combo.itemData(index)
        if self._book_config is not None and rel_path == self._book_config.selected_style and self._book_config.error is None:
            return
        try:
            updated = save_selected_style(self._book.root, rel_path)
        except (OSError, ValueError) as exc:
            self.show_notice(f"本书文风保存失败：{exc}")
            if self._catalog is not None and self._book_config is not None:
                self._populate_style_bar(self._catalog, self._book_config)
            return
        self._book_config = updated
        if self._store.error is None:
            self.clear_notice()
        if self._catalog is not None:
            self._populate_style_bar(self._catalog, updated)

    def build_chat_prompt(self) -> str:
        """按当前书与选中文档生成给主聊天的本地协作提示，绝不直接调用模型。"""
        if self._book is None:
            return ""
        selected_style = self.selected_style_path
        current_item = None
        if self._catalog is not None and self._current_rel_path is not None:
            current_item = next((doc for doc in self._catalog.documents if doc.rel_path == self._current_rel_path), None)
        has_refs = self._catalog is not None and any(doc.category == "参考" for doc in self._catalog.documents)
        has_styles = self._catalog is not None and any(doc.category == "文风" for doc in self._catalog.documents)

        if current_item is not None and current_item.category == "参考":
            return (
                f"请加载 novel-writing 技能，读取参考材料 `{current_item.rel_path}`，"
                "按 01_style_extraction.md 提取叙述视角、句式节奏、对话与感官特征，"
                "分别输出到 `拆解记录/` 和 `文风档案/` 下的新候选文件。"
                "本次仅做参考拆解与文风候选提炼，不要生成小说正文，也不要修改大纲。"
            )
        if not selected_style and not has_refs and not has_styles:
            return (
                "请加载 novel-writing 技能。本书目录目前还没有参考材料和文风档案，"
                "请先提出 3 到 5 个简短问题了解我对叙述视角、节奏、对话与禁忌的偏好，"
                "帮我起草一份可编辑的文风候选保存到 `文风档案/`。本次只拟定文风，不生成正文。"
            )
        if current_item is not None and current_item.category in ("大纲", "细纲") and self._catalog is not None:
            return build_outline_prompt(
                book_title=self._book.title,
                catalog=self._catalog,
                selected_style=selected_style,
                current_rel_path=current_item.rel_path,
                current_category=current_item.category,
                current_snapshot=self._current_doc,
                current_trace=self._current_trace if current_item.category == "细纲" else None,
            )
        style_line = (
            f"本书已选定文风：`{selected_style}`（见 `{BOOK_CONFIG_REL}`）。"
            if selected_style
            else f"本书尚未选定文风（`{BOOK_CONFIG_REL}` 未设置），请先提醒我确认采用的文风档案。"
        )
        doc_line = f"当前查看文档：`{self._current_rel_path}`。" if self._current_rel_path else ""
        return (
            f"请加载 novel-writing 技能继续本书《{self._book.title}》的创作协作。"
            f"{style_line}{doc_line}请先说明本次实际读取了哪些本地相对路径资料，再执行下一步。"
        )

    def _copy_chat_prompt(self) -> None:
        prompt = self.build_chat_prompt()
        if not prompt:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(prompt)
        self.style_hint.setText("已复制协作提示到剪贴板，可粘贴到主聊天发送")

    def _persist_view_state(self) -> None:
        if self._book is None or not self._context.conversation_id or self._current_doc is None:
            return
        state = WritingViewState(
            book_id=self._book.book_id,
            book_root=self._book.root,
            rel_path=self._current_doc.rel_path,
            scroll_value=max(0, int(self.reader.verticalScrollBar().value())),
        )
        try:
            self._store.save(self._context.conversation_id, state)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("写作阅读位置保存失败：对话=%s 原因=%s", self._context.conversation_id, exc)
            self.show_notice(f"阅读位置未保存，当前文稿仍可浏览：{exc}")
