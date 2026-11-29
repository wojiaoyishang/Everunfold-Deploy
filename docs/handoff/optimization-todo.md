# 独立部署程序优化 Todo

审计基线：2026-11-29，`c14cd10`，对照后端 `83069aa`、前端 `0b9703e`。[三仓总索引](https://github.com/wojiaoyishang/Everunfold-Backend/blob/main/docs/handoff/optimization-todo.md)。本页负责统一部署程序；单端助手仍可脱离本仓独立运行。

## 先修会卡住部署的问题

- [ ] **DEP-01 · P0 · 修复全新原生实例第一次后台启动。** [start](../../deploy/operations.py#L798)在[创建用户 unit](../../deploy/operations.py#L628)之前无条件[执行 `systemctl --user stop`](../../deploy/operations.py#L698)，非零即中止。在可用的 WSL systemd 用户会话，确认测试 unit 的 `LoadState=not-found` 后，停止该不存在的 unit 实际返回 5。首次 `--native start`、`deploy`、`init-deploy` 的后台路径会在安装前中断；前台 `run` 不走这一步。
  **验收：** 在隔离 Linux 用户会话，从无 unit 完成首次后台启动，两端 ready；再次启动只替换本实例。只把已确认的 unit 不存在视为无需停服；权限、用户总线或真实停止错误仍中止，不笼统忽略退出码。
- [ ] **DEP-02 · P1 · 在同一把主配置锁内完成最终合并与写回。** [Store.save](../../deploy/storage.py#L192)持有 `config.lock`；[Store.render](../../deploy/storage.py#L210)调用它后已经释放该锁，随后取得两个运行配置的 `switch.lock`，又写一次主 YAML。若另一向导此时仅保存主配置，后一次写入可能覆盖刚保存的更改。单文件原子替换不能解决两个写入者之间的更新丢失；这是静态确认的竞争窗口，未操作真实配置复现。
  **验收：** 用两个临时 Store 和可控同步点覆盖 `save` 与 `render` 交错：不同字段均保留，同字段明确冲突或要求重试，失败不轮换密钥。固定锁顺序；覆盖前端浏览器保存、备份及运行基线的一致性，不制造嵌套自锁。
- [ ] **DEP-03 · P1 · 让向导复制出来的配对命令可直接执行。** [README](../../README.md#L99)和[导出结果弹窗](../../deploy/config_ui.py#L515)给出 `./setup.sh --connection-base64`；文件示例同样省略模式。[实际前端根入口](https://github.com/wojiaoyishang/Everunfold-Frontend/blob/0b9703e/setup.sh#L5)只接受 `--docker`、`--native` 或无参数交互。当前可用写法分别是 `./setup.sh --docker --connection-base64` 和 `./setup.sh --native --connection-base64`；文件导入同样先写模式。
  **验收：** 统一 README、TUI 显示和复制文本；Docker/原生 × Base64/文件四种示例都通过真实根脚本的参数分派测试，粘贴值不进命令历史或普通日志。在两端 README 的部署入口区分「单机前后端用统一部署」与「独立节点用单端助手」，避免对同一实例混用两个助手。
- [ ] **DEP-04 · P1 · 查看日志不占部署操作锁。** [CLI](../../deploy/main.py#L46)在 `operation.lock` 内执行 `docker logs --follow` 或 `journalctl -f`；只要窗口不关，另一个终端的 `start`、`stop` 等操作就拿不到锁。Docker 日志也直接用容器名，没有沿用已有的[实例归属检查](../../deploy/operations.py#L689)。
  **验收：** 跟随日志时另一个终端仍可正常执行部署操作；Docker 只读取已确认属于本实例的容器 ID，未启动或同名异实例给出明确信息。两个真正修改同一实例的操作仍互斥。
- [ ] **DEP-05 · P1 · 区分「正在运行的候选」和「最后一次就绪的版本」。** 后台 [start](../../deploy/operations.py#L838)先写 `active.yaml` 再等两端 ready；超时后该值保留，而[插件热更新](../../deploy/operations.py#L407)又用它选择运行版本。旧服务也在配置渲染、配对前就被停掉。现在既不能由 `active.yaml` 推断版本健康，也不能把留在磁盘的旧版本当作仍在运行。
  **验收：** 可只读检查的镜像、产物、配置冲突和依赖先于停服；必须停服的配对/迁移仍保留边界。测试「候选启动但未 ready」「超时后恢复」「手动回到兼容旧产物」三条路径；状态能分清运行、待验、上次就绪，插件操作核对实际运行宿主。已有库不自动迁移或回滚，不承诺无停机切换。

## 让安装和维护更省力

- [ ] **DEP-06 · P1 · 给首次安装一条最短路径，给自动化一个可判断的预检。** [向导](../../deploy/config_ui.py#L349)把首次安装、配对、构建、热更新、迁移等操作放在同一界面；[原生构建](../../deploy/operations.py#L316)只看 Node 主版本、只检查 npm 是否存在，没有提前核对前端 `package.json` 声明的完整范围。[check](../../deploy/main.py#L54)仅遇 `error` 退出非零，待迁移和缺源码则是[警告](../../deploy/config_probes.py#L62)。连接成功不等于已有实例可以启动。
  **验收：** 首屏先区分新站/已有站与运行方式；常规新站只确认数据库、Redis、两个公开 URL 及默认数据目录，网络、镜像、worker 和监控可展开。已有站优先导入并核对旧密钥。提供脱敏预览和可用于脚本的预检结果，区分可启动、可初始化、需显式迁移、缺依赖；有效与过低 Node/npm 版本均有测试。检查阶段若需创建 Docker 探测资源，提前告知，不把它称作零副作用。
- [ ] **DEP-07 · P1 · 修正 Docker 连接检测镜像的缓存依据。** [镜像指纹](../../deploy/operations.py#L907)包含锁文件、Dockerfile 和 `probe.py` 等，却没有覆盖[镜像实际复制](../../docker/setup.Dockerfile#L15)的 `config_probes.py`、`config_model.py`、`config_validation.py`、`storage.py`。只改数据库或 Redis 探测逻辑时，存在旧标签的机器仍可能使用旧检查。
  **验收：** 用同一份输入清单驱动探测镜像指纹与构建，或采用等效的内容寻址方案；每次修改镜像内任一探测模块都使指纹改变，不相关文档不改变指纹。在有 Docker daemon 的隔离环境验证第二次使用的是新探测器。
- [ ] **DEP-08 · P2 · 避免一次完整前端构建重复安装同一份依赖。** [compile_frontend](../../deploy/operations.py#L249)依次调用宿主和插件构建；[两条脚本路径](../../docker/frontend-build.sh#L24)都进 `prepare_source`，各执行一次 `npm ci`。已有下载缓存，不等于省掉第二次解包与安装。瓶颈尚未计时，先测再改。
  **验收：** 在同机同锁文件记录冷/暖构建的依赖安装次数、耗时和峰值磁盘占用；同一次完整构建若可安全复用依赖则只安装一次。宿主产物仍不带插件源码，单插件构建可独立运行，锁文件仍校验，失败不替换运行版。
- [ ] **DEP-09 · P2 · 只统一三套助手确实共有的行为。** 两个单端仓的 `config_actions.py`、`connection_bundle.py`、`config_probes.py` 各自对应的 Git 内容相同，统一部署的 [config_probes.py](../../deploy/config_probes.py)已有差异。[configure.py](../../deploy/configure.py#L94)集中声明字段、绑定、校验与保存；[operations.py](../../deploy/operations.py)又同时管理 Git、构建、容器及 systemd。全量复制或强行合并都会模糊配置所有权。
  **验收：** 先给配对包和连接探测建立带版本的输入/期望结果夹具，由三个入口各自验证；标明公共字段维护方与角色专属行为。再按实际修改拆字段组、构建和进程操作；不要引入第四个共享仓、运行时下载公共代码，或要求单端部署检出另外两仓。

## 本轮实测

- WSL Ubuntu、CPython 3.12.11、独立临时虚拟环境，使用本仓 `uv.lock` 运行 `uv run --locked --python 3.12 pytest -q`：73 通过、2 跳过。两项环境条件分别是真实后端 Linux 虚拟环境、隔离服务及已构建原生产物。已有命令替身测试不等于真实容器验收。
- Ruff 0.17.3 的 `ruff check deploy tests` 通过；`ruff format --check deploy tests` 报 2 个文件。跨仓检查入口由总索引 QA-01 跟踪。
- 另在用户级 systemd 核对了不存在测试 unit 的退出码，并针对真实前端根脚本核对参数分派；未安装业务 unit。当前 WSL 用户无 Docker socket 访问权限，未构建或启动容器，未连接生产 PostgreSQL/Redis。以上所有优化仍待实施。
