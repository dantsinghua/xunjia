# 独立升级控制与开机恢复最小设计

安琳，本设计落实 2026-11-02 整改规格；不改变签名 ZIP 三成员、三原始基线或旧页面 API。

- 固定 `prefix/control` 保存独立 Python venv、按 build 固化的控制源码和安装记录。systemd `xunjia-upgrade-control.service` 随主机启动，绑定 `127.0.0.1:18771`；不导入业务 app，不连接业务数据库。复用 `AuthService.verify_token` 和原登录 token，仅提供升级 API、健康检查和恢复静态页。
- 唯一任务真值仍为 `prefix/state/upgrade/upgrades.db`，唯一操作互斥仍为 `operation.lock`。控制服务周期扫描并恢复；先确认旧 worker 已退出，再持锁恢复，不重复领取下载。安装器停止须核对精确 unit、ExecStart 归属和 cgroup 静止；证据不足留 `unknown`。原配置指纹、current、事务归属和旧版真实健康核验继续执行。
- 首次旧 worker 的已验签胶囊 apply，在停业务、DDL 前准备固定运行时、安装并启用独立服务、验证控制 HTTP、受控迁移已有 nginx snippet。启动恢复遇旧 worker 持锁立即退出本轮；兼容 monitor 和 daemon 共享同一锁，任何一方恢复完成后另一方只读终态。
- nginx 仅新增 `/xunjia/api/system/upgrade` 精确/子路由和 `/xunjia/upgrade-recovery`，保留原 `/xunjia/` 与南银路由；原 snippet 必须等于仓库保留的旧模板或当前模板，否则停服前拒绝。变更备份、nginx 检查、reload、HTTP 核验及失败还原。
- 默认没有 schedule 时关闭，保存用户显式值，使用北京时间 00:00 和原持久当天去重。新 worker 在 download 前拒绝 pending > 1。首次旧 worker 下载新胶囊前无法被胶囊修复，首次发布必须严格单包。
- 控制服务自身损坏、业务新旧版持续无法就绪、配置并发变更、外部 DB 不可用都不宣称恢复成功；保留任务错误和日志。独立服务/主机重启、旧页面、三基线、真实 systemd/cgroup/nginx 的故障验收由独立验收角色完成，本实现不把隔离测试当现场证明。

停止条件：源码最小实现和现有定向验证完成，交接明确新增验收缺口；本批不制作/发布交付包，不变更当前主机服务。

## 本批实现和验证交接

- 控制运行时复制单独 auth/upgrade 模块、relay 和 deploy；使用固定 venv，控制代码按 build 固化。隔离子进程验证时没有 `server/app.py`，`sys.path` 不含仓库源码，worker/recovery/monitor/subprocess 导入及登录状态、恢复页、health API 均通过。依赖来自本地既有 venv 的隔离 fixture；不等于 ARM 离线 pip 安装已经验收。
- `SystemService.stop` 和 installer stop 都核对精确 unit 并要求 v1 systemd hierarchy 或 v2 cgroup 无存活任务。控制安装保存自己的 activation 记录，失败恢复原 current、installed metadata、enable 状态及原控制服务健康；中断记录在下次同一受控安装前先恢复。旧 worker 持有 operation lock 时 daemon 不接管。
- 首次旧 worker 的未知结果可通过安装前落盘的 control-recovery 标记移交；恢复接管先确认旧 worker 静止，原 `recover_job` 的配置/current/事务归属和旧健康门保持。Legacy monitor 的恢复也进入 operation lock，避免与 daemon 并行回滚。
- 构建输入清单纳入恢复 HTML 和旧 nginx 白名单片段；三原基线的旧 snippet SHA256 均为 `ae36feb08a9b68fc0872d9ffd2d5b4e15f4bffe7bcce6a5a9afc53e8bd99e405`。未生成交付包。
- 本地探针通过：缺省关闭/显式开关持久、多包未调用 download、独立 token 校验和轮换、旧 nginx 精确迁移及故障还原、控制安装失败自身回退且没有业务 stop、业务 stop 对未静止 cgroup 拒绝。`systemd-analyze verify` 对临时 unit 返回 0；13 个相关 Python 模块编译通过。
- 现有回归存在 11 项旧合同失败：旧 systemd 替身缺少 Id/ExecStart/cgroup 的 3 项，以及假设缺省自动开启的 8 项；本实现没有改测试。独立验收应补必要前置证据/显式开启，不弱化断言。
- 扩展同进程加入最小打包测试后另出现 `collector.qtrade_fix` 导入污染，最新完整日志 `/tmp/xunjia-control-final-tests.log` 为 301 passed / 12 failed / 4 errors；独立 API 复跑 `/tmp/xunjia-control-api-recheck.log` 为 88 passed，Manager 复跑 `/tmp/xunjia-control-manager-tests.log` 为 22 passed，打包输入测试 `/tmp/xunjia-control-package-input-tests.log` 为 30 passed。各次快照与集合不同，不相加。这是测试组合隔离待核对项，未通过不计绿。

待独立验收：真实 systemd v1/v2 子进程残留、控制/主机重启、控制首次安装各写入点断电、三旧基线原 worker 的首次失败回滚（旧 worker 已加载的旧 supervisor 不能被新源码追溯替换）、新旧业务持续启动失败、配置/current 并发变化、真实 nginx 和 ARM 原样包。当前只完成源码与本地验证交接，不声明交付验收通过。

## P1 独立复审后的补充

- 固定 unit 改为 `control/venv/bin/python -I -B control/bootstrap.py --prefix ...`。bootstrap 与 `bootstrap_lib/{common,mount_xunjia}.py` 在首次安装时独立固化，不随 `control/current` 切换；它在导入候选前检查 activation owner 的 PID/starttime/boot ID。原安装进程消失时先恢复所属 nginx 事务，再选回旧控制；首次无旧控制还原原路由并撤回候选。选回旧控制后保持 `RESTORED_PENDING_HEALTH`，只有真实旧控制 HTTP 身份通过才记为 `ROLLED_BACK/control_health=ready`。
- nginx 在任何配置写入前落盘完整事务：三个精确文件、before/after hash、原元数据、备份路径。activation 引用同一记录。最终 COMMITTED 写入失败也先逐字节恢复和验证原路由，再停新控制；路由无法证明恢复时保留控制并标记 `RECOVERY_REQUIRED`。bootstrap 的恢复和安装器共用独立 activation lock，业务升级仍只有原 operation lock/账本。
- 路由恢复的硬门限于精确文件归属/备份完整性、前后哈希、nginx 配置检查与 reload。南银和业务 `/xunjia/` 的 HTTP 结果记入 `nginx.http_recovery`；不可用或内容变化不阻断旧控制启动，避免重新形成业务依赖循环。独立控制 `/health` 仍是结束 `RESTORED_PENDING_HEALTH` 的必需门。
- 通道配置损坏时，已登录用户仍能读取 ledger/status/log/diagnostics，状态返回 `config_error=UPGRADE_CHANNEL_UNAVAILABLE` 且禁止启动/配置写入。鉴权继续要求受保护配置中的有效登录密钥。
- `/xunjia/` 精确 HTML 入口的 502/503/504 回退到恢复页；API/WS 子路径没有 HTML 故障替换。恢复入口仍为 `/xunjia/upgrade-recovery`，API 合同未变。
- 新增必需源码 `deploy/control_bootstrap.py`（纯标准库）；既有 `deploy/upgrade-recovery.html`、两份当前 nginx `.conf` 和 `deploy/nginx-xunjia-locations.legacy.conf` 都须纳入成品。独立 Python 依赖仍为原 requirements.lock，无新增依赖。
- 补充探针：真实独立 bootstrap 子进程在坏候选不可导入时完成旧指针/首次安装恢复，且旧控制健康未确认时不报 ready；COMMITTED 注入失败先还原 nginx 后停服务、路由恢复拒绝时保留服务，均通过。静态编译和固定 bootstrap unit 解析通过。专项日志 `/tmp/xunjia-control-p1-latest-tests.log`；更大组合 `/tmp/xunjia-control-p1-final-tests.log`。测试/质量门仍由独立验收维护。
- 最新交接快照：`test_subpath_mount.py`、`test_upgrade_control_remediation_20261102.py`、`test_upgrade_control_jobs_20261102.py`、`test_upgrade_supervisor_identity_20261102.py` 单次运行 **68 passed**，日志 `/tmp/xunjia-control-p1-handoff-tests.log`。另有真实临时文件反例确认：南银和业务 HTTP 同时不可用时，旧控制指针恢复成功，状态为 `RESTORED_PENDING_HEALTH/control_health=unverified`，没有虚报独立控制健康。编译和必需资产清单检查通过；此交接后本实现 lane 停止产品修改，等待主控冻结/独立终审。

## 业务停机且登录过期时的 SSO 闭环

- 独立 daemon 新增 `POST /api/auth/sso`，直接复用 `AuthService.verify_sso/issue_token`。成功字段和缺配置 503/坏证明 401 与业务 app 一致；继续采用原 60 秒签名窗口和 86400 秒 session，不读取业务 DB/升级 channel，不增加 dev-login 或匿名日志。
- nginx 只将精确 `/xunjia/api/auth/sso` 转到控制服务；其他 auth 路由仍由原业务处理。
- 恢复 HTML 沿用 `web/src/lib/sso.ts` 的 query/hash、旧字段优先级及 URL 参数清理。存在传入证明即先清旧 token；证明完整且服务端验证成功才保存新 token、读取任务/日志和启动轮询。坏签名、残缺证明或网络错误不回退旧身份。
- 隔离 API 探针覆盖：现代/旧字段、坏签名和超过正负 60 秒窗口拒绝、24 小时 token、通道损坏及业务不可导入时重登录后读日志、匿名日志拒绝、缺配置 503、未新增开发登录。Node VM 与现有 `consumeSsoLocation` 做参数结果/清理 URL 对照，并确认验证返回前不读任务、坏证明不回退旧 token。
- 本轮产品只增量修改 daemon、恢复 HTML 和当前 nginx snippet，无新依赖/资产名。定向回归 **158 passed**，日志 `/tmp/xunjia-control-sso-tests.log`；编译、精确路由范围和 diff 检查通过。源码需由主控重新全量验证后冻结，本 lane 再次停止产品修改。
