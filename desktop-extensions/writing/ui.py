"""写作扩展界面入口；只登记 /写作 与 /writing 窗口页面，不接触模型发送。"""
from pathlib import Path

from desktop.plugin_api.ui import UiContribution, UiPageDefinition
from .page import WritingWorkspacePage
from .view_state import WritingViewStore


def create_ui(settings_path: Path, *, services):
    host = services.plugin_host if services is not None else None
    data_dir = host.data_directory if host is not None else (settings_path.parent / "plugin-data" / "writing")
    store = WritingViewStore(data_dir / "views.json")

    def create(context):
        view = WritingWorkspacePage(context, store)
        return UiContribution(
            "writing-workspace",
            view,
            view.close_block,
            bind_context=view.bind_context,
            invalidate=view.invalidate,
        )

    return (
        UiPageDefinition(
            "writing",
            "writing",
            "写作工作台",
            ("写作", "writing"),
            create,
            presentation="window",
        ),
    )
