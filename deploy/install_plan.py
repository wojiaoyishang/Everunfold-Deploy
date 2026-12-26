"""Installation input shared by the terminal configuration models and the offline wizard."""

import asyncio
import ipaddress
import re
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from argon2 import PasswordHasher
from config_validation import identifier, public_url, valid_port


class Issue(ValueError):
    """Only controlled operator messages may reach the browser."""


def address(host, port):
    if not valid_port(port):
        raise Issue("端口必须在 1 到 65535 之间。")
    if ":" in host:
        try:
            host = "[" + str(ipaddress.IPv6Address(host.strip("[]"))) + "]"
        except ValueError:
            raise Issue("IPv6 地址格式有误。") from None
    elif not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,252}", host):
        raise Issue("主机名只填 IP 或主机名，无需填写协议或端口。")
    return f"{host}:{port}"


def databases(values):
    pg = address(values["pgHost"], values["pgPort"])
    redis = address(values["redisHost"], values["redisPort"])
    user = quote(values["pgUser"], safe="")
    db = quote(values["pgName"], safe="")
    if not user or not db or db in {".", ".."}:
        raise Issue("请填写 PostgreSQL 用户名和数据库名。")
    pg_password = quote(values.get("pgPassword", ""), safe="")
    login = user + (":" + pg_password if pg_password else "")
    redis_user = quote(values.get("redisUser", ""), safe="")
    password = quote(values.get("redisPassword", ""), safe="")
    auth = f"{redis_user}:{password}@" if redis_user or password else ""
    scheme = "rediss" if values.get("redisTLS") == "1" else "redis"
    return {
        "database": f"postgresql+asyncpg://{login}@{pg}/{db}",
        "redis": f"{scheme}://{auth}{redis}/0",
    }


def profile(values):
    password = values.get("password", "")
    username = values.get("username", "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", username):
        raise Issue("账号应为 1 至 64 位字母、数字、点、下划线或短横线，以字母或数字开头。")
    if not 12 <= len(password) <= 1024 or not password.strip():
        raise Issue("管理员密码请使用 12 至 1024 个字符。")
    if password != values.get("repeat"):
        raise Issue("两次输入的管理员密码不同。")
    title = values["title"].strip()
    if not 1 <= len(title) <= 120 or values["language"] not in {"zh-CN", "en"}:
        raise Issue("请核对站点名称和默认语言。")
    try:
        ZoneInfo(values["zone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise Issue("请输入有效时区，例如 Asia/Shanghai 或 UTC。") from None
    return {
        "EVERUNFOLD_ADMIN_USERNAME": username,
        "EVERUNFOLD_INSTALL_TITLE": title,
        "EVERUNFOLD_INSTALL_LANGUAGE": values["language"],
        "EVERUNFOLD_INSTALL_ZONE": values["zone"],
        "EVERUNFOLD_INSTALL_ADMIN_HASH": PasswordHasher(
            time_cost=3, memory_cost=65536, parallelism=4
        ).hash(password),
        "EVERUNFOLD_AUTO_INIT_EMPTY_DB": "0",
    }


def edit(form, values):
    fields = {item.key: item for item in form.fields}
    for key, value in values.items():
        item = fields[key]
        try:
            form.edit(item, value)
        except ValueError:
            raise Issue(f"请检查「{item.label}」的格式。") from None


def probe(form, kind):
    checks = asyncio.run(form.probe())
    report = []
    for check in checks:
        if check.name == "Docker 检测":
            raise Issue("无法从应用网络检测，请在终端检查 Docker 和网络设置。")
        if check.state == "error" or check.code in {"migration", "unmanaged"}:
            raise Issue(f"{check.name}：{check.detail}")
        report.append({"name": check.name, "detail": check.detail})
    if kind != "join":
        required = "empty" if kind == "create" else "current"
        if not any(item.code == required for item in checks):
            if kind == "create":
                raise Issue("新站只接受专用空库。已有博客请使用原配置接管，保留原密钥。")
            raise Issue("原库为空或无法确认迁移版本，请恢复原库并检查后端源码或发行版本。")
    if not report or any(item.state != "ok" and item.code != "empty" for item in checks):
        raise Issue("连接检查尚未通过，请核对网络设置。")
    return report


def populated(path):
    path = Path(path)
    return path.exists() and (not path.is_dir() or any(path.iterdir()))


class Plan:
    def __init__(self, form, role, mode, existing):
        self.form = form
        self.role = role
        self.mode = mode
        self.existing = existing
        self.path = Path(form.location)
        self.fingerprint = self.path.stat() if self.path.exists() else None
        self.kind = "join" if role == "frontend" else "restore" if existing else "create"
        self.hints = {
            f.key: f.value
            for f in form.fields
            if f.key in ("api", "site", "peers", "node") and not f.secret
        }
        self.pending = None
        self.ready = None
        self.console_defaults = {
            f.key: f.value
            for f in form.fields
            if f.key in ("monitor_password", "backend_password", "frontend_password")
        }

    def unchanged(self):
        now = self.path.stat() if self.path.exists() else None
        if now != self.fingerprint or (now and now.st_mtime_ns != self.fingerprint.st_mtime_ns):
            raise Issue("配置文件已变化，请退出本次安装并重新打开。")

    def check(self, values):
        self.unchanged()
        self.ready = None
        if self.kind == "join":
            self.join(values)
        elif self.kind == "restore":
            edit(self.form, {"auto_init_empty_db": "0"})
        else:
            data = databases(values)
            data["api"] = values["api"]
            if self.role == "combined":
                data.update(site=values["site"], broker="", result="")
                data["node"] = values.get("localNode", self.hints["node"])
            else:
                data["peers"] = values["peers"]
            requested = values.get("planned", "")
            nodes = [node.strip() for node in requested.split(",")] if requested else []
            if len(nodes) > 64 or not all(identifier(node) for node in nodes):
                raise Issue("请检查前端 ID。每个 ID 最长 64 位，每次安装最多预填 64 个。")
            seen = {data["node"].strip().casefold()} if self.role == "combined" else set()
            for node in nodes:
                if node.casefold() in seen:
                    raise Issue(f"前端 ID {node} 重复，请为每台前端使用独立 ID。")
                seen.add(node.casefold())
            if nodes and not values.get("consolePassword"):
                raise Issue("请设置后端控制台密码，以便安装后逐台邀请前端。")
            self.form.planned_frontends = nodes
            edit(self.form, data)
        if not self.existing:
            passwords = {}
            for name, default in self.console_defaults.items():
                key = "frontPassword" if name == "frontend_password" else "consolePassword"
                password = values.get(key, "")
                if password and (not password.strip() or password == values.get("password")):
                    raise Issue("节点控制台请使用独立密码，或留空自动生成。")
                passwords[name] = password or default
            proxies = values.get("proxies", "")
            if self.role == "combined":
                passwords.update(backend_proxies=proxies, frontend_proxies=proxies)
            else:
                passwords.update(tls_peers=proxies)
            edit(self.form, passwords)
        errors = self.form.errors()
        if errors:
            raise Issue(errors[0])
        report = probe(self.form, self.kind)
        self.ready = profile(values) if self.kind == "create" else {}
        return report

    def join(self, values):
        if self.role != "frontend":
            raise Issue("当前实例不接受配对请求。")
        if not public_url(values["site"]):
            raise Issue("请使用 HTTPS 站点根地址，本机可用 HTTP。")
        if not self.pending:
            raise Issue("请先验证主站邀请或导入配对。")
        if values["site"].rstrip("/") != self.pending["site"]:
            raise Issue("申请后站点地址已改变，请重新申请配对。")
        edit(
            self.form,
            {
                "site": values["site"],
                "peers": values["peers"],
                "internal": values.get("internal", ""),
            },
        )

    def destination(self):
        if self.role == "backend":
            return self.form.get("api") + "/_nodes"
        return self.form.get("site") + "/admin"

    def save(self):
        self.unchanged()
        if self.ready is None:
            raise Issue("请先完成连接检查。")
        self.form.install_environment = self.ready
        self.form.save()
        self.ready = None


class CombinedPlan(Plan):
    def __init__(self, store, mode, *, packaged=False):
        from configure import configure, defaults

        d = store.doc["deployment"]
        if store.original and mode and d.get("mode") != mode:
            raise Issue("运行方式与已有配置不一致，请使用原运行方式。")
        imported = defaults(store, mode)
        existing = bool(store.original or imported)
        if imported and "backend" not in imported:
            raise Issue("只找到前端配置。请一并提供原后端配置，避免重新生成密钥。")
        if not existing:
            for path in [
                store.backup_path,
                store.runtime,
                store.var / "active.yaml",
                store.var / "ready.yaml",
                store.var / "rollback.yaml",
                d["backend_data"],
                d["frontend_data"],
            ]:
                if populated(path):
                    raise Issue("检测到原实例文件，请先恢复配置和主密钥。")
        if existing and not store.doc["backend"]["application"]:
            raise Issue("原站后端配置不完整，无法接管。")
        self.store = store
        super().__init__(configure(store, mode), "combined", d["mode"], existing)
        if packaged:
            from config_probes import backend_checks, redis_check

            async def packaged_probe():
                f = self.form.get

                def redis(index):
                    return urlsplit(f("redis"))._replace(path=f"/{index}").geturl()

                results = await backend_checks(
                    f("database"), f("redis"), f("broker") or redis(1), Path(d["backend_source"])
                )
                results.append(await redis_check("结果 Redis", f("result") or redis(2)))
                return results

            self.form.probe = packaged_probe
