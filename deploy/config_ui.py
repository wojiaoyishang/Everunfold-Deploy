"""Color terminal UI. Terminal drawing and restoration belong to Textual."""

import asyncio
import contextlib
import io
import os
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from config_copy import CopyText, ResultsLog, frontend_base64_import_command
from config_model import Check, Configuration, Field
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    OptionList,
    RichLog,
    Static,
)

ACTIONS = {
    "save": 0,
    "build": 20,
    "deploy": 21,
    "init-deploy": 22,
    "rebuild-frontend": 23,
    "restart": 24,
    "start": 25,
    "build-plugins": 26,
    "hot-update-frontend": 27,
    "update-backend": 28,
    "init-db": 30,
    "migrate": 31,
    "sync": 32,
    "pull": 40,
}


class HistoryInput(Input):
    BINDINGS = [
        Binding("up", "previous", show=False),
        Binding("down", "following", show=False),
        Binding("ctrl+u", "clear", show=False),
    ]

    def __init__(self, value: str, history: list[str], **kwargs) -> None:
        super().__init__(value=value, **kwargs)
        self.entries = list(history)
        self.position = len(self.entries)
        self.pending = value

    def action_previous(self) -> None:
        if self.position == len(self.entries):
            self.pending = self.value
        if self.position:
            self.position -= 1
            self.value = self.entries[self.position]
            self.cursor_position = len(self.value)

    def action_following(self) -> None:
        if self.position < len(self.entries):
            self.position += 1
            self.value = (
                self.entries[self.position] if self.position < len(self.entries) else self.pending
            )
            self.cursor_position = len(self.value)

    def action_clear(self) -> None:
        self.value = ""


class Confirm(ModalScreen[bool]):
    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(self.message, markup=False)
            with Horizontal(classes="buttons"):
                yield Button("继续", variant="primary", id="yes")
                yield Button("返回", id="no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "yes")

    def key_escape(self) -> None:
        self.dismiss(False)


class DatabaseForm(ModalScreen[str | None]):
    def __init__(self, value: str, native: bool = False) -> None:
        super().__init__()
        host = "localhost" if native else "postgresql"
        self.original = urlsplit(value or f"postgresql+asyncpg://everunfold@{host}:5432/everunfold")
        _ = self.original.port  # Validate an unfinished port before opening the modal.

    def compose(self) -> ComposeResult:
        url = self.original
        with VerticalScroll(id="dialog"):
            yield Label("PostgreSQL · 分项填写", classes="dialog-title")
            for key, title, value in (
                ("dbhost", "主机", url.hostname or "localhost"),
                ("dbport", "端口", str(url.port or 5432)),
                ("dbname", "数据库", unquote(url.path.lstrip("/")) or "everunfold"),
                ("dbuser", "用户名", unquote(url.username or "")),
                ("dbpass", "密码（回显）", unquote(url.password or "")),
            ):
                yield Label(title)
                yield Input(value=value, id=key)
            yield Static("", id="error", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("应用", id="apply", variant="primary")
                yield Button("返回", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        values = {
            key: self.query_one("#" + key, Input).value
            for key in ("dbhost", "dbport", "dbname", "dbuser", "dbpass")
        }
        try:
            port = int(values["dbport"])
            if not 1 <= port <= 65535 or not all(
                values[key].strip() for key in ("dbhost", "dbname", "dbuser")
            ):
                raise ValueError
            host = values["dbhost"].strip().strip("[]")
            if any(char in host for char in "/?#@") or any(char.isspace() for char in host):
                raise ValueError
            if ":" in host:
                host = "[" + host + "]"
            user = quote(values["dbuser"], safe="")
            password = quote(values["dbpass"], safe="")
            authority = f"{user}:{password}@{host}:{port}"
            self.dismiss(
                urlunsplit(
                    (
                        "postgresql+asyncpg",
                        authority,
                        "/" + quote(values["dbname"], safe=""),
                        self.original.query,
                        "",
                    )
                )
            )
        except ValueError:
            self.query_one("#error", Static).update("请检查主机、端口、数据库和用户名。")


class Editor(ModalScreen[bool]):
    def __init__(self, config: Configuration, item: Field) -> None:
        super().__init__()
        self.config, self.item = config, item

    def compose(self) -> ComposeResult:
        item = self.item
        with Vertical(id="dialog"):
            yield Label(item.label, classes="dialog-title")
            if item.choices:
                if item.hint:
                    yield Static(item.hint, markup=False)
                yield OptionList(*(label for _, label in item.choices), id="choices")
                yield Static("↑ ↓ 选择 · Enter 应用 · Esc 返回", classes="muted")
            else:
                yield Static(item.hint or "直接编辑当前值，回车应用。", markup=False)
                yield HistoryInput(item.value, item.history, id="value")
                yield Static("← → 移动 · ↑ ↓ 历史 · Shift+←/→ 选择 · Ctrl+C 复制", classes="muted")
            yield Static("", id="error", markup=False)
            with Horizontal(classes="buttons"):
                if not item.choices:
                    yield Button("应用", id="apply", variant="primary")
                    yield Button("查看 / 复制", id="copy-value")
                    if item.generate:
                        yield Button("重新生成", id="generate", variant="warning")
                    if item.key == "database":
                        yield Button("分项填写", id="parts")
                yield Button("返回", id="cancel")

    def on_mount(self) -> None:
        if self.item.choices:
            choices = self.query_one(OptionList)
            choices.highlighted = next(
                (i for i, (key, _) in enumerate(self.item.choices) if key == self.item.value), 0
            )
            choices.focus()
            return
        entry = self.query_one("#value", Input)
        entry.focus()
        entry.cursor_position = len(entry.value)

    def apply_value(self, value: str) -> None:
        try:
            self.config.edit(self.item, value)
        except ValueError as error:
            self.query_one("#error", Static).update(str(error))
        else:
            self.dismiss(True)

    def apply(self) -> None:
        self.apply_value(self.query_one("#value", Input).value)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.apply_value(self.item.choices[event.option_index][0])

    def on_input_submitted(self) -> None:
        self.apply()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "apply":
            self.apply()
        elif event.button.id == "cancel":
            self.dismiss(False)
        elif event.button.id == "generate" and self.item.generate:
            self.query_one("#value", Input).value = self.item.generate()
        elif event.button.id == "copy-value":
            self.app.push_screen(CopyText(self.item.label, self.query_one("#value", Input).value))
        elif event.button.id == "parts":
            try:
                form = DatabaseForm(self.query_one("#value", Input).value, self.config.native)
            except ValueError:
                self.query_one("#error", Static).update("URL 格式无效，请修正或清空后分项填写。")
            else:
                self.app.push_screen(form, self.parts)

    def parts(self, result: str | None) -> None:
        if result is not None:
            self.query_one("#value", Input).value = result

    def key_escape(self) -> None:
        self.dismiss(False)


class PairingForm(ModalScreen[tuple[str, str, bool] | None]):
    def compose(self) -> ComposeResult:
        with VerticalScroll(id="dialog"):
            yield Label("导出外部前端配对", classes="dialog-title")
            yield Label("独立前端节点 ID")
            yield Input(placeholder="web-remote", id="pairing-node")
            yield Label("前端内部接收器根地址（重新导出时可留空）")
            yield Input(placeholder="https://receiver.example.com", id="pairing-receiver")
            yield Checkbox("允许通过可信私网使用 HTTP", id="pairing-private-http")
            yield Static(
                "首次导出后，请启动已构建版本，再在后端 /_nodes 登记并启用节点。",
                classes="muted",
                markup=False,
            )
            with Horizontal(classes="buttons"):
                yield Button("导出 Base64", variant="primary", id="export")
                yield Button("返回", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        self.dismiss(
            (
                self.query_one("#pairing-node", Input).value,
                self.query_one("#pairing-receiver", Input).value,
                self.query_one("#pairing-private-http", Checkbox).value,
            )
        )

    def key_escape(self) -> None:
        self.dismiss(None)


class SetupApp(App[int]):
    TITLE = "Everunfold · 部署助手"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Screen { background: $background; }
    #intro { height: auto; padding: 1 2; color: $text; }
    #configuration { height: 1fr; min-height: 8; margin: 0 2; border: round $primary; }
    #checks { height: 7; margin: 0 2; border: round $secondary; }
    .buttons { height: auto; min-height: 3; align: center middle; }
    .buttons Button { min-width: 10; margin: 0 1; }
    #actions { height: auto; }
    #dialog { width: 86%; max-width: 100; height: auto; max-height: 95%;
              padding: 1 2; border: thick $primary; background: $surface; }
    ModalScreen { align: center middle; background: $background 65%; }
    .dialog-title { text-style: bold; color: $accent; margin-bottom: 1; }
    #error { color: $error; height: auto; min-height: 1; }
    #copy-text { height: 10; min-height: 4; }
    .muted { color: $text-muted; height: auto; }
    Screen.compact #intro { padding: 0 1; height: 2; }
    Screen.compact #configuration { min-height: 4; margin: 0 1; }
    Screen.compact #checks { height: 4; margin: 0 1; }
    Screen.compact .buttons { height: 1; min-height: 1; }
    Screen.compact .buttons Button { height: 1; min-height: 1; border: none; padding: 0 1; }
    """
    BINDINGS = [
        Binding("1", "sequential", "顺序配置"),
        Binding("2", "edit", "修改选中项"),
        Binding("3", "leave", "退出"),
        Binding("ctrl+t", "test", "检测连接"),
        Binding("ctrl+s", "save", "保存"),
        Binding("ctrl+q", "leave", "退出"),
        Binding("ctrl+c", "copy_value", "复制选中项", show=False),
        Binding("f4", "copy_results", "查看 / 复制结果"),
    ]

    def __init__(self, config: Configuration) -> None:
        # The interactive assistant explicitly provides color, including SSH shells
        # that inherited NO_COLOR from non-interactive tooling.
        no_color = os.environ.pop("NO_COLOR", None)
        try:
            super().__init__()
        finally:
            if no_color is not None:
                os.environ["NO_COLOR"] = no_color
        self.config = config
        self.sequence: list[Field] = []
        self.results: list[Check] = []
        self.testing = False
        self.saved = False
        self.exporting = False
        self.import_command = ""
        self.connection_base64 = ""
        self.theme = "textual-dark"

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(
            f"{self.config.title}  ·  {'不使用 Docker' if self.config.native else 'Docker'}\n"
            f"配置文件：{self.config.location}",
            id="intro",
            markup=False,
        )
        yield DataTable(id="configuration", cursor_type="row", zebra_stripes=True)
        yield ResultsLog(id="checks", wrap=True, markup=False)
        with Vertical(id="actions"):
            with Horizontal(classes="buttons"):
                yield Button("1 顺序配置", id="sequential")
                yield Button("2 修改选中项", id="edit")
                yield Button("检测连接", id="test", variant="primary")
                yield Button("3 退出", id="leave")
            with Horizontal(classes="buttons"):
                yield Button("仅保存", id="save")
                yield Button("保存并构建", id="build", variant="success")
                yield Button("构建并启动", id="deploy", variant="success")
            with Horizontal(classes="buttons"):
                if not self.config.native:
                    yield Button("重新编译前端", id="rebuild-frontend")
                yield Button("启动已构建版本", id="start", variant="success")
                if not self.config.native:
                    yield Button("仅更新后端", id="update-backend")
                    yield Button("重启容器", id="restart")
            if self.config.export_node:
                with Horizontal(classes="buttons"):
                    yield Button("查看双向密钥", id="pairing_keys")
                    yield Button("导出外部前端配对", id="export_pairing")
            with Horizontal(classes="buttons"):
                yield Button("编译前端插件", id="build-plugins")
                yield Button("热更新前端", id="hot-update-frontend", variant="success")
            with Horizontal(classes="buttons"):
                yield Button("查看 / 复制选中项", id="copy_value")
                yield Button("查看 / 复制结果", id="copy_results")
                yield Button("触发同步", id="sync")
            if self.config.backend:
                with Horizontal(classes="buttons"):
                    yield Button("初始化数据库并构建启动", id="init-deploy", variant="success")
                    yield Button("初始化新库", id="init-db")
                with Horizontal(classes="buttons"):
                    yield Button("升级迁移", id="migrate")
                    yield Button("更新源码", id="pull")
                    if self.config.import_existing:
                        yield Button("导入原配置", id="import-existing")
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = self.config.title
        table = self.query_one(DataTable)
        self.refresh_fields()
        if self.config.backend:
            message = (
                "启动时会自动初始化空库；检测连接不会修改数据库。"
                if self.config.get("auto_init_empty_db") == "1"
                else "空库自动初始化已关闭；可点“初始化新库”单独执行。"
            )
        else:
            message = "同一部署自动配对两端的内部连接。"
        self.query_one("#checks", RichLog).write("尚未检测。" + message)
        if self.config.notice:
            self.query_one("#checks", RichLog).write(self.config.notice)
        table.focus()

    def on_resize(self, event) -> None:
        self.screen.set_class(event.size.height < 34, "compact")
        if self.is_mounted:
            self.refresh_fields(event.size.width)
            if self.saved:
                self.call_after_refresh(
                    self.query_one("#checks", RichLog).scroll_end, animate=False
                )

    def refresh_fields(self, width: int | None = None) -> None:
        table = self.query_one(DataTable)
        row = table.cursor_row
        table.clear(columns=True)
        available = max(48, (width or self.size.width) - 12)
        label_width = min(42, max(23, int(available * 0.45)))
        table.add_column("分组 / 配置项", width=label_width)
        table.add_column("当前值", width=max(15, available - label_width - 12))
        table.add_column("状态", width=6)
        for item in self.config.fields:
            active = item.active()
            ok = not active or item.accepts(item.value)
            text = dict(item.choices).get(item.value, item.value) or f"（{item.empty}）"
            if item.secret and item.value:
                text = "••••••••  编辑可查看"
            if not active:
                text = "当前模式不使用"
            table.add_row(
                f"{item.group} / {item.label}",
                Text(text),
                Text(
                    "已填写" if ok and active else "不使用" if not active else "待填写",
                    style="green" if ok and active else "dim" if not active else "yellow",
                ),
                key=item.key,
            )
        table.move_cursor(row=min(row, len(self.config.fields) - 1))

    def on_data_table_row_selected(self) -> None:
        self.action_edit()

    def action_edit(self) -> None:
        if self.exporting:
            return
        item = self.config.fields[self.query_one(DataTable).cursor_row]
        if item.active():
            self.push_screen(Editor(self.config, item), self.edited)

    def action_sequential(self) -> None:
        if self.exporting:
            return
        self.sequence = list(self.config.fields)
        self.next_item()

    def next_item(self) -> None:
        while self.sequence:
            item = self.sequence.pop(0)
            if item.active():
                self.push_screen(Editor(self.config, item), self.edited)
                return

    def edited(self, applied: bool) -> None:
        self.refresh_fields()
        if applied:
            self.results = []
            self.query_one("#checks", RichLog).clear()
            self.query_one("#checks", RichLog).write("配置已修改，检测结果已失效。")
            self.next_item()
        else:
            self.sequence = []

    def action_leave(self) -> None:
        if self.exporting:
            self.notify("正在导出，请等待执行结果。")
            return
        result = 0 if self.saved else 10
        if self.config.snapshot() == self.config.initial:
            self.exit(result)
        else:
            self.push_screen(
                Confirm("放弃本次尚未保存的修改并退出？"),
                lambda yes: self.exit(result) if yes else None,
            )

    def action_copy_value(self) -> None:
        item = self.config.fields[self.query_one(DataTable).cursor_row]
        if item.active():
            self.push_screen(CopyText(item.label, item.value))

    def action_pairing_keys(self) -> None:
        if self.exporting:
            return
        node, inbound, outbound = (self.config.get(key) for key in ("node", "inbound", "outbound"))
        text = f"本机前端节点  {node}\n前端 → 后端  {inbound}\n后端 → 前端  {outbound}"
        self.push_screen(CopyText("本机双向通讯密钥 · 部署配置值", text))

    def action_export_pairing(self) -> None:
        if not self.exporting and not self.testing:
            self.export_pairing()

    @work(group="pairing")
    async def export_pairing(self) -> None:
        export = self.config.export_node
        if not export or self.exporting or len(self.screen_stack) > 1:
            return
        self.exporting = True
        try:
            values = await self.push_screen_wait(PairingForm())
            if values is None:
                return
            self.notify("正在从后端导出配对。")
            encoded = await export(*values)
            docker = frontend_base64_import_command(False)
            native = frontend_base64_import_command(True)
            self.push_screen(
                CopyText(
                    "外部前端配对 · 按目标前端的部署方式运行，再粘贴 Base64",
                    f"Docker：{docker}\n原生：{native}\n\n{encoded}",
                    docker,
                    encoded,
                    native_command=native,
                )
            )
        except ValueError as error:
            self.notify(str(error), title="导出未完成", severity="error")
        except OSError:
            self.notify("无法读取部署配置或执行后端导出。", title="导出未完成", severity="error")
        finally:
            self.exporting = False

    def action_copy_results(self) -> None:
        log = self.query_one(ResultsLog)
        text = "\n".join(log.transcript)
        command = self.import_command if self.import_command in text else ""
        encoded = self.connection_base64 if self.connection_base64 in text else ""
        self.push_screen(CopyText("执行结果", text, command, encoded))

    def action_test(self) -> None:
        if not self.exporting:
            self.test_connections()

    @work(exclusive=True, group="connections")
    async def test_connections(self) -> None:
        self.testing = True
        self.import_command = ""
        self.connection_base64 = ""
        log = self.query_one("#checks", RichLog)
        log.clear()
        log.write("正在从当前运行环境检测连接…")
        snapshot = self.config.snapshot()
        try:
            self.results = await self.config.probe() if self.config.probe else []
            if snapshot != self.config.snapshot():
                self.results = []
                log.write("检测期间配置已变化，请重新检测。")
                return
            for result in self.results:
                style = {"ok": "green", "warning": "yellow", "error": "red"}[result.state]
                log.write(Text(f"{result.name} · {result.detail}", style=style))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.write(Text("检测未完成，请检查配置后重试。", style="red"))
        finally:
            self.testing = False

    def action_save(self) -> None:
        self.finish("save")

    @work(group="finish")
    async def finish(self, action: str) -> None:
        if self.exporting or len(self.screen_stack) > 1:
            return
        if action == "update-backend":
            if not await self.push_screen_wait(
                Confirm(
                    "使用已保存的配置更新后端，复用前端产物。切换时容器短暂重启；"
                    "首次切换成功后移除未被引用的旧后端副本。继续？"
                )
            ):
                return
            self.exit(ACTIONS[action])
            return
        if action in {"sync", "restart", "build-plugins", "hot-update-frontend"}:
            self.exit(ACTIONS[action])
            return
        if action == "import-existing":
            if not await self.push_screen_wait(
                Confirm(
                    "从所填源码目录读取原 config.yaml，替换统一配置中对应端的设置与密钥？不会修改原文件；完成后重新显示总览供核对。"
                )
            ):
                return
            try:
                self.config.import_existing()
            except (OSError, ValueError) as error:
                self.query_one("#checks", RichLog).write(Text(str(error), style="red"))
                return
            self.exit(33)
            return
        errors = self.config.errors()
        if errors:
            log = self.query_one("#checks", RichLog)
            log.clear()
            for error in errors:
                log.write(Text(error, style="red"))
            return
        if action in ("init-db", "init-deploy", "migrate"):
            description = {
                "init-db": (
                    "保存配置并检查数据库；仅空库会初始化和创建管理员，已初始化则跳过。继续？"
                ),
                "init-deploy": (
                    "保存配置并构建，初始化空库后启动服务。此操作不受自动初始化开关限制；"
                    "已有库不重置，旧版本仍需升级迁移。继续？"
                ),
                "migrate": (
                    "保存配置并执行数据库迁移？迁移不备份部署配置，成功后删除旧的配置备份。"
                    "请先自行备份数据库。"
                ),
            }[action]
            if not await self.push_screen_wait(Confirm(description)):
                return
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.config.save(backup=action != "migrate")
        except (OSError, ValueError) as error:
            message = error.strerror if isinstance(error, OSError) else str(error)
            self.query_one("#checks", RichLog).write(Text(f"未保存：{message}", style="red"))
            return
        self.saved = True
        self.config.initial = self.config.snapshot()
        if action == "save":
            self.query_one("#checks", RichLog).clear()
            self.query_one("#checks", RichLog).write(
                Text(f"保存成功：{self.config.location}", style="green")
            )
            self.notify("配置保存成功，可继续修改。", title="已保存")
            return
        self.exit(ACTIONS[action])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action in ACTIONS or action == "import-existing":
            self.finish(action)
        elif action:
            getattr(self, "action_" + action)()


def run(config: Configuration) -> int:
    return SetupApp(config).run() or 0
