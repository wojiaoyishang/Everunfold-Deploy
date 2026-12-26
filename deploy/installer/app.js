(() => {
  "use strict";
  const el = (id) => document.getElementById(id);
  const form = document.querySelector("form");
  const field = (name) => form.elements.namedItem(name);
  const alert = document.querySelector("[role=alert]");
  const sessionKey = "everunfold:install";
  let token = sessionStorage.getItem(sessionKey) || "";
  let current,
    state,
    review,
    busy = false;
  const labels = {
    login: ["验证安装身份", "继续"],
    db: ["连接数据服务", "下一步"],
    site: ["设置你的博客", "检查配置"],
    restore: ["接管已有站点", "检查原站配置"],
    join: ["加入已有站点", "验证配对"],
    confirm: ["等待主站确认", "再次查询"],
    link: ["核对节点连接", "检查连接"],
    review: ["确认安装", "创建站点"],
    progress: ["正在准备服务", ""],
  };

  function show(id) {
    current = id;
    alert.hidden = true;
    for (const section of document.querySelectorAll("section"))
      section.hidden = section.id !== id;
    for (const input of form.querySelectorAll("input,select"))
      input.disabled = !!input.closest("[hidden]");
    const steps =
      state?.kind === "create"
        ? ["db", "site", "review"]
        : state?.kind === "restore"
          ? ["restore", "review"]
          : ["join", "link", "review"];
    el("count").textContent = steps.includes(id)
      ? "第 " + (steps.indexOf(id) + 1) + " 步，共 " + steps.length + " 步"
      : "Everunfold";
    el("title").textContent = labels[id][0];
    el("next").textContent = labels[id][1];
    el("back").hidden = !["site", "review"].includes(id);
    el("next").hidden = id === "progress";
    el("title").focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }

  function list(id, entries) {
    el(id).replaceChildren();
    for (const [key, value] of entries) {
      const dt = document.createElement("dt"),
        dd = document.createElement("dd");
      dt.textContent = key;
      dd.textContent = value;
      el(id).append(dt, dd);
    }
  }

  async function post(action, values = {}) {
    const response = await fetch("/setup/" + action, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Install-Session": token,
      },
      body: JSON.stringify(values),
      cache: "no-store",
      redirect: "error",
    });
    const result = await response.json();
    if (!response.ok) throw Error(result.error || "请检查安装地址和会话。");
    return result;
  }

  function error(e) {
    alert.textContent =
      e instanceof TypeError ? "无法连接安装服务，请查看终端。" : e.message;
    alert.hidden = false;
    alert.scrollIntoView({ block: "nearest" });
  }

  function linked(data) {
    field("joinSite").value = data.site;
    el("node").textContent = "已验证节点 " + data.node + " · " + data.site;
    show("link");
  }

  function updateNodes() {
    const rows = [...el("planned").children];
    el("plannedHelp").hidden = !rows.length;
    el("addNode").disabled = rows.length >= 64;
    field("consolePassword").required = rows.length > 0;
    rows.forEach((row, i) => {
      row.querySelector("span").textContent =
        "待邀请前端 " + (i + 1) + " 的 ID";
      row
        .querySelector("button")
        .setAttribute("aria-label", "移除待邀请前端 " + (i + 1));
    });
  }
  el("addNode").onclick = () => {
    const row = document.createElement("div");
    row.className = "planned-node";
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.required = true;
    input.maxLength = 64;
    input.pattern = field("localNode").pattern;
    input.placeholder = "例如 web-remote";
    input.autocapitalize = "none";
    input.spellcheck = false;
    label.append(document.createElement("span"), input);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "移除";
    remove.onclick = () => {
      row.remove();
      updateNodes();
      el("addNode").focus();
    };
    row.append(label, remove);
    el("planned").append(row);
    el("console").open = true;
    updateNodes();
    input.focus();
  };

  function begin(info) {
    state = info;
    const { role, kind, hints } = info;
    el("role").textContent = {
      combined: "安装整站",
      frontend: "独立前端",
      backend: "独立后端",
    }[role];
    if (info.state !== "waiting") return progress(info);
    el("web").hidden = role === "backend";
    el("local").hidden = role === "backend";
    el("nodeHelp").textContent =
      role === "combined"
        ? "本机前端将自动配对。其他前端可共用此后端，每台使用不同的节点 ID。"
        : "一个后端可连接多台前端。可以先填写待邀请节点，也可以安装后再添加。";
    field("localNode").value = hints.node || "web-main";
    el("frontConsole").hidden = role === "backend";
    el("peers").hidden = role !== "backend";
    field("api").value = hints.api || "";
    field("site").value = field("joinSite").value = hints.site || "";
    field("peers").value = field("sources").value = hints.peers || "";
    field("pgHost").value = info.mode === "docker" ? "postgresql" : "127.0.0.1";
    field("redisHost").value = info.mode === "docker" ? "redis" : "127.0.0.1";
    labels.review[1] = {
      create: "创建站点",
      join: "启用前端",
      restore: "接管站点",
    }[kind];
    if (kind === "restore")
      list("current", [
        ["后端地址", hints.api],
        ...(hints.site ? [["网站地址", hints.site]] : []),
      ]);
    if (info.pending) return linked(info.pending);
    if (info.ticket) return waiting(info.ticket);
    show(kind === "create" ? "db" : kind);
  }

  function waiting(data) {
    list("fingerprint", [
      ["节点", data.node],
      ["确认指纹", data.fingerprint],
    ]);
    show("confirm");
    setTimeout(poll, 3000);
  }
  async function poll() {
    if (current !== "confirm" || busy) return;
    form.requestSubmit();
  }
  function progress(data) {
    if (current !== "progress") show("progress");
    if (data.target) {
      el("target").href = data.target;
      el("target").textContent =
        state.role === "backend" ? "打开节点控制台" : "打开后台";
    }
    const done = data.state === "done",
      failed = data.state === "failed";
    const saved = data.state === "handoff";
    document.querySelector("progress").value = done ? 4 : data.stage || 1;
    el("title").textContent = done
      ? "站点已就绪"
      : failed
        ? "服务尚未就绪"
        : saved
          ? "配置已保存"
          : "正在准备服务";
    el("status").textContent = data.detail || "配置已保存，正在启动服务。";
    el("target").hidden = !(done || saved) || !data.target;
    if (state.role === "combined" && data.console) {
      el("manage").href = data.console;
      el("manage").hidden = !(done || saved);
    }
    if (!done && !failed && !saved)
      setTimeout(async () => {
        try {
          progress(await post("status"));
        } catch {
          el("title").textContent = "配置已保存";
          el("status").textContent =
            "安装服务已断开。请在服务器终端确认启动结果，服务就绪后打开下方入口。";
          el("target").hidden = !el("target").hasAttribute("href");
        }
      }, 1200);
  }

  el("back").onclick = () =>
    show(
      current === "site"
        ? "db"
        : state.kind === "create"
          ? "site"
          : state.kind === "join"
            ? "link"
            : "restore",
    );
  field("method").onchange = () => {
    el("bundle").hidden = field("method").value !== "bundle";
    el("invite").hidden = !el("bundle").hidden;
    show("join");
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (busy) return;
    busy = el("back").disabled = el("next").disabled = true;
    alert.hidden = true;
    const values = Object.fromEntries(new FormData(form));
    try {
      if (current === "login") {
        const data = await post("unlock", { code: values.unlock });
        token = data.token;
        sessionStorage.setItem(sessionKey, token);
        field("unlock").value = "";
        begin(data);
      } else if (current === "db") {
        show("site");
      } else if (current === "join") {
        if (values.method === "bundle")
          linked(
            await post("bundle", {
              site: values.joinSite,
              bundle: values.bundle.trim(),
            }),
          );
        else
          waiting(
            await post("invite", {
              api: values.joinApi,
              site: values.joinSite,
              receiver: values.receiver,
              code: values.code,
            }),
          );
      } else if (current === "confirm") {
        const result = await post("poll");
        if (result.waiting) setTimeout(poll, 3000);
        else linked(result);
      } else if (current === "review") {
        progress(await post("commit", { review }));
        form.reset();
      } else {
        const data =
          state.kind === "create"
            ? Object.fromEntries(
                [...form.querySelectorAll("#site input,#site select,#db input")]
                  .filter(
                    (i) =>
                      !i.closest("label[hidden]") &&
                      (i.type !== "checkbox" || i.checked),
                  )
                  .filter((i) => i.name)
                  .map((i) => [i.name, i.value]),
              )
            : state.kind === "join"
              ? {
                  site: field("joinSite").value,
                  peers: values.sources,
                  internal: values.internal,
                  proxies: values.nodeProxies,
                  consolePassword: values.nodePassword,
                }
              : {};
        if (state.kind === "create") {
          data.planned = [...el("planned").querySelectorAll("input")]
            .map((i) => i.value.trim())
            .join(",");
        }
        const result = await post("check", data);
        review = result.review;
        const summary = data.title
          ? [
              ["站点名称", data.title],
              ["管理员", data.username],
              ["API 地址", data.api],
              ["数据库", data.pgHost + " / " + data.pgName],
            ]
          : [];
        if (data.site) summary.push(["网站地址", data.site]);
        if (data.localNode) summary.push(["本机前端", data.localNode]);
        if (data.planned)
          summary.push(["待邀请前端", data.planned.split(",").join("、")]);
        list("results", [
          ...summary,
          ...result.checks.map((c) => [c.name, c.detail]),
        ]);
        el("note").textContent = {
          create: "确认后在空库中创建站点及管理员。",
          restore: "继续使用原数据库和密钥，保留现有文章和账号。",
          join: "启动前端后，请在主站检查首次同步结果。",
        }[state.kind];
        if (data.planned)
          el("note").textContent += " 其他前端需在后端控制台逐台邀请并确认。";
        show("review");
      }
    } catch (e) {
      error(e);
    } finally {
      busy = el("back").disabled = el("next").disabled = false;
    }
  };
  show("login");
  if (token)
    post("status")
      .then(begin)
      .catch(() => sessionStorage.removeItem(sessionKey));
})();
