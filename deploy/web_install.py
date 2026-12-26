"""Offline, single-use installer. No arbitrary command, path or config editing API."""

import hmac
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from config_validation import public_url
from install_plan import Issue

ASSETS = Path(__file__).with_name("installer")
MAX_BODY = 120_000


def invitation(plan, action, values):
    if plan.kind != "join" or plan.existing:
        raise Issue("此节点不允许重新配对。")
    from node_invitation import poll_invitation, submit_invitation

    if action == "invite":
        if plan.pending:
            raise Issue("已经获取配对信息，请继续完成安装。")
        plan.ticket = submit_invitation(
            values["api"], values["code"], values["site"], values["receiver"]
        )
        plan.target = values["site"].rstrip("/")
        return {"fingerprint": plan.ticket.fingerprint, "node": plan.ticket.node_id}
    if action == "poll":
        if plan.pending:
            return plan.pending
        if not getattr(plan, "ticket", None):
            raise Issue("请重新提交邀请。")
        encoded = poll_invitation(plan.ticket)
        if not encoded:
            return {"waiting": True}
    else:
        if not public_url(values["site"]):
            raise Issue("请填写合法的前端发布地址。")
        plan.target = values["site"].rstrip("/")
        encoded = values["bundle"]
    from install_plan import edit

    edit(plan.form, {"connection_base64": encoded})
    plan.pending = {"site": plan.target, "node": plan.form.get("node")}
    return plan.pending


class Session:
    def __init__(self, plan, origin):
        self.plan = plan
        self.origin = origin
        self.code = secrets.token_urlsafe(18)
        self.token = ""
        self.expires = time.monotonic() + 600
        self.remaining = 8
        self.lock = threading.Lock()
        self.committed = threading.Event()
        self.state = "waiting"
        self.detail = ""
        self.stage = 0
        self.review = None
        self.code_file = None
        self.server = None
        self.launch = False

    def announce(self, path):
        if path is None:
            print(
                f"打开 {self.origin}/setup\n一次性安装码（10 分钟内有效）：{self.code}", flush=True
            )
            return
        path = Path(path)
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
            tmp.write(self.code + "\n")
        os.replace(tmp.name, path)
        self.code_file = path
        print(
            f"打开 {self.origin}/setup，从 {path} 读取一次性安装码（10 分钟内有效）。", flush=True
        )

    def clear_code(self):
        if self.code_file:
            self.code_file.unlink(missing_ok=True)
        self.code = ""

    def watch(self, ready):
        """Foreground service startup does not return until the operator stops it."""
        self.stage = 3
        self.detail = "已完成配对，正在等待前后端就绪。"

        def monitor():
            deadline = time.monotonic() + 120
            try:
                while self.state == "running" and time.monotonic() < deadline:
                    if ready():
                        self.detail = "前后端已就绪。请保留前台运行终端。"
                        self.state = "done"
                        return
                    time.sleep(1)
            finally:
                if self.state == "running":
                    self.state = "failed"
                    self.detail = "未能确认前后端就绪，请检查运行终端的日志。"
                time.sleep(4)
                self.server.shutdown()

        threading.Thread(target=monitor, daemon=True).start()

    def info(self):
        ticket = getattr(self.plan, "ticket", None)
        return {
            "role": self.plan.role,
            "kind": self.plan.kind,
            "hints": self.plan.hints,
            "mode": self.plan.mode,
            "ticket": {"node": ticket.node_id, "fingerprint": ticket.fingerprint}
            if ticket
            else None,
            "state": self.state,
            "pending": self.plan.pending,
        }

    def links(self):
        if not self.committed.is_set():
            return {}
        target = {"target": self.plan.destination()}
        if self.plan.role == "combined":
            target["console"] = self.plan.form.get("api") + "/_nodes"
        return target

    def handle(self, action, token, values):
        with self.lock:
            if self.state == "waiting" and time.monotonic() >= self.expires:
                raise Issue("安装授权已过期，请在服务器重新启动安装。")
            if action == "unlock" and self.code:
                if not self.remaining:
                    raise Issue("尝试次数过多，请重新启动安装。")
                self.remaining -= 1
                if not hmac.compare_digest(
                    values.get("code", "").strip().encode(), self.code.encode()
                ):
                    raise Issue("安装码无效，请使用当前终端显示的安装码。")
                self.clear_code()
                self.token = secrets.token_urlsafe(32)
                self.expires = time.monotonic() + 1800
                return {**self.info(), "token": self.token}
            if not self.token or not hmac.compare_digest(self.token.encode(), token.encode()):
                raise Issue("请先使用终端安装码验证身份。")
            if action == "status":
                return {
                    **self.info(),
                    "detail": self.detail,
                    "stage": self.stage,
                    **self.links(),
                }
            if self.committed.is_set():
                raise Issue("配置已保存，请查看启动进度。")
            if action in ("invite", "poll", "bundle"):
                self.review = None
                return invitation(self.plan, action, values)
            if action == "check":
                self.review = None
                result = self.plan.check(values)
                self.review = dict(values)
                self.review_id = secrets.token_urlsafe(16)
                return {"checks": result, "review": self.review_id}
            if action == "commit":
                if self.review is None or values.get("review") != self.review_id:
                    raise Issue("表单已变化，请重新检查。")
                # Only accept the reviewed inputs and recheck the live target.
                self.plan.check(self.review)
                self.plan.save()
                self.review = None
                self.state = "saved" if self.launch else "handoff"
                self.detail = (
                    "配置已保存，正在准备服务。"
                    if self.launch
                    else "请在服务器终端确认启动结果，服务就绪后打开下方入口。"
                )
                self.stage = 1
                self.committed.set()
                return {
                    "state": self.state,
                    **self.links(),
                    "detail": self.detail,
                }
            raise Issue("操作不受支持。")


class Handler(BaseHTTPRequestHandler):
    server_version = "Everunfold"
    sys_version = ""

    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def send(self, status, body, kind="application/json"):
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def allowed_host(self):
        return self.headers.get_all("Host") == [urlsplit(self.server.session.origin).netloc]

    def do_GET(self):
        if not self.allowed_host():
            return self.send(403, {})
        if self.path in ("/", "/setup", "/admin", "/admin/", "/setup/"):
            return self.send(200, (ASSETS / "index.html").read_bytes(), "text/html")
        if self.path in ("/setup/app.js", "/setup/style.css"):
            file = ASSETS / self.path.split("/")[-1]
            return self.send(
                200, file.read_bytes(), "text/css" if file.suffix == ".css" else "text/javascript"
            )
        self.send(404, {})

    def do_POST(self):
        session = self.server.session
        if (
            not self.allowed_host()
            or self.headers.get_all("Origin") != [session.origin]
            or not self.path.startswith("/setup/")
            or self.headers.get_content_type() != "application/json"
            or self.headers.get("Transfer-Encoding")
            or len(self.headers.get_all("Content-Length", [])) != 1
        ):
            return self.send(403, {})
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= MAX_BODY:
                return self.send(413, {})
            values = json.loads(self.rfile.read(length))
            if (
                not isinstance(values, dict)
                or len(values) > 32
                or any(
                    not isinstance(v, str) or any(ord(c) < 32 or ord(c) == 127 for c in v)
                    for v in values.values()
                )
            ):
                return self.send(400, {"error": "请检查输入内容。"})
            reply = session.handle(self.path[7:], self.headers.get("X-Install-Session", ""), values)
        except Issue as error:
            return self.send(400, {"error": str(error)})
        except (KeyError, ValueError, TypeError, RecursionError):
            return self.send(400, {"error": "无法验证输入或配对信息，请检查地址、凭据和有效期。"})
        except Exception as error:
            print("安装检查失败", type(error).__name__, file=sys.stderr)
            return self.send(500, {"error": "检查失败，请核对服务连接和配置目录权限。"})
        self.send(200, reply)


def serve(plan, host="127.0.0.1", port=3080, origin=None, launch=None, *, code_file=None):
    """The trusted caller determines the operation and deployment environment."""
    origin = (origin or f"http://127.0.0.1:{port}").rstrip("/")
    if not public_url(origin):
        raise Issue("安装访问地址仅支持 HTTPS 或本机回环地址。")
    session = Session(plan, origin)
    with ThreadingHTTPServer((host, port), Handler) as server:
        server.session = session
        session.launch = bool(launch)
        session.server = server
        session.announce(code_file)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            while not session.committed.wait(0.5):
                expired = time.monotonic() >= session.expires
                locked_out = not session.remaining and session.code
                if (expired or locked_out) and not session.lock.locked():
                    raise Issue("安装授权已失效，请重新启动安装。")
            if launch:
                session.state = "running"
                try:
                    launch(session)
                    session.state = "done"
                except Exception:
                    session.state = "failed"
                    session.detail = (
                        "配置已保存，启动未完成。请查看本机终端，修正问题后继续，勿重复建站。"
                    )
                    raise
                finally:
                    time.sleep(4)
            return plan.kind
        finally:
            session.clear_code()
            if session.committed.is_set() and not launch:
                time.sleep(0.5)
            server.shutdown()
            thread.join()


def standalone(role, native):
    from config_context import Context
    from configure import DOCKER, configure
    from install_plan import Plan

    ctx = Context(DOCKER, role, native)
    existing = bool(ctx.document or ctx.env or ctx.config)
    if existing and role == "frontend":
        raise Issue("此实例已有前端配置。请用原配置启动，调整连接请用节点控制台。")
    if not existing:
        if ctx.root_path.exists() or any(ctx.root_path.parent.glob(ctx.root_path.name + ".bak*")):
            raise Issue("发现原配置或备份，请先检查站点资料。")
        if ctx.data.exists() and any(p.is_file() for p in ctx.data.rglob("*")):
            raise Issue("数据目录已有文件，请恢复原始配置。")
    plan = Plan(configure(native=native), role, "native" if native else "docker", existing)
    return serve(
        plan,
        os.environ.get("EVERUNFOLD_INSTALL_BIND", "127.0.0.1"),
        int(os.environ.get("EVERUNFOLD_INSTALL_PORT", "3080")),
        os.environ.get("EVERUNFOLD_INSTALL_ORIGIN"),
    )


if __name__ == "__main__":
    try:
        kind = standalone(sys.argv[1], sys.argv[2] == "native")
        sys.exit(22 if kind == "create" else 21)
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
