# 安琳：第二批独立验收交接

结论：本通道新增定向门无剩余真实失败；测试代码写入已结束，可以由主控冻结并启动最终统一验收。以下结果不是新交付包验收。`--load` 的旧入口文件当前缺失，不能声称该门通过；成品输入仍须换成新成品后单独验收。

证据根：`/home/anlin/.local/state/xunjia-remediation-verify-20261102`。本通道未修改产品、commit/push或制作真实交付包；只写 tests/ 与明确授权的 web/tests/。临时 MySQL/nginx 容器及专属 systemd unit 均已清理。

## 最终定向结果

| 范围 | 新鲜结果 | 日志 |
|---|---:|---|
| 第二批控制、配置恢复、精确unit/cgroup、冻结入口门 | 69 passed | batch2-final.log |
| 升级相关既有测试＋第二批门，使用旧 candidate4 作为 legacy 兼容 fixture | 277 passed，0 skipped | upgrade-regression-with-legacy-fixture.log |
| negotiation/cutover 全目录 | 2518 passed | negotiation-cutover.log |
| 29项旧失败涉及的合同/夹具文件定向回归 | 187 passed | updated-contracts.log |
| 原3项浏览器失败所在的完整2文件 | 9 passed | browser-contracts-final.log |
| 真实隔离 MySQL8：新装、缺表拒绝、COMMIT/ROLLBACK 行锁等待 | 4 passed | mysql-v2.log |
| 真实 nginx 隔离容器：502/503 × 成功/回滚 | 4 passed | nginx-real-final.log |
| 真实专属 systemd unit 与子进程 cgroup 停止 | passed，cleanup verified | systemd-real-final.log |

不同命令有重叠测试，不合并总数。仅有现存 Starlette 两条弃用警告。`git diff --check` 通过。

命令：

```text
.venv/bin/python -m pytest -q tests/acceptance/test_upgrade_supervisor_identity_20261102.py tests/acceptance/test_upgrade_control_jobs_20261102.py tests/acceptance/test_upgrade_control_remediation_20261102.py tests/acceptance/test_remediation_recovery_20261102.py tests/execution/test_verification_entry.py
QA_FINAL_UPGRADE_INPUTS=/home/anlin/.local/state/xunjia-settings-20261031/final-inputs-v4.json .venv/bin/python -m pytest -q tests/acceptance/test_*upgrade*.py tests/developer/test_upgrade*.py tests/release/test_incremental_capsule.py tests/execution/test_verification_entry.py
.venv/bin/python -m pytest -q tests/negotiation tests/cutover
.venv/bin/python -m pytest -q tests/acceptance/test_settings_automation_history_20261031.py tests/cutover/test_bilateral_day_confirmation.py tests/cutover/test_slot_confirmation_race.py tests/cutover/test_im_catalog_selection.py tests/cutover/test_session_reset_service.py tests/cutover/test_workspace_retention_20261023.py tests/negotiation/test_commands.py tests/negotiation/test_slot_confirmation.py tests/release/test_fresh_offline_contract.py tests/developer/test_institution_applied_revision_20261023.py
.venv/bin/python -m pytest -q web/tests/acceptance/test_fresh_account_reset.py web/tests/acceptance/test_rfq_multibond_regression.py
.venv/bin/python -m pytest -q -s tests/acceptance/remediation_mysql_20261102.py
.venv/bin/python -m pytest -q -s tests/acceptance/remediation_nginx_20261102.py
sudo -n .venv/bin/python tests/acceptance/remediation_systemd_20261102.py /home/anlin/.local/state/xunjia-remediation-verify-20261102/systemd-real-final
```

## 新专用门及边界

- `test_upgrade_control_jobs_20261102.py`：三原始 build ID 的合成内容，实际胶囊生成/Ed25519验签/物化；缺固定 bootstrap 直接拒绝；pending 2/3/50 消费前拒绝；显式 schedule 值与缺省关闭；午夜持久去重；重启恢复与活 worker/锁互斥。
- `test_upgrade_control_remediation_20261102.py`：实际复制控制代码、独立 Python 子进程，不允许导入业务 app/DB；旧 Bearer/X-Auth-Token API；安装各阶段失败恢复旧控制；损坏通道仍能读取既有 unknown 状态/诊断/日志；COMMITTED 最终写失败先恢复 nginx 再停控制；业务与南银 HTTP 不可用时文件归属、nginx test/reload 仍建立路由恢复，并记录 unavailable，旧控制健康独立核验。
- 同文件实际 os._exit(73)：下载已领取后重启不再消费；坏候选切换后安装进程退出，固定 bootstrap 不导入坏候选，恢复旧指针并启动旧控制。旧控制使用真实独立 HTTP 服务器：先返回503，保持 RESTORED_PENDING_HEALTH/unverified；再真实返回匹配旧身份的健康响应，才进入 ROLLED_BACK/ready。额外模拟前一 boot ID；没有重启宿主。
- 同文件真实清理本任务已消费的合成源 bundle，复制出的控制 runtime 仍可独立导入和服务。测试 venv 使用本机已安装测试依赖，不冒充生产 wheel 安装或 ARM 验证。清理发现的外部固定目录映射到本任务空目录，未读取/删除现有安装数据。
- `test_upgrade_supervisor_identity_20261102.py`：错误unit/alias/cgroup/prefix禁止stop；v1子tasks/v2populated以及主PID为0仍有子进程均有门；缺events不能确认静止。
- `remediation_systemd_20261102.py`：新建 `xunjia-upgrade-apply-c98a3ebe104648638dc5b173992535a1.service`，真实子进程存在时不静止，精确stop后主/子进程清除；最终 LoadState=not-found、MainPID=0。未操作现有控制或业务unit。
- `remediation_nginx_20261102.py`：新建 network=none 的nginx容器，无宿主端口映射；实际加载原snippets与新版snippets，真实nginx -t/reload、HTTP路径和失败恢复。业务无监听产生真实502，另覆盖明确503；`/xunjia/`返回恢复页，而业务API保持502/503。HTTP上游为合成服务，不是现场部署。
- XCR07追加：启动无journal时load仍持真实文件锁；stale实例阻止旧通道并在空密钥保存前重载当前凭据；真实MySQL `performance_schema.data_lock_waits` 观察恢复请求阻塞在审计fence行，原事务commit/rollback之前不能回滚文件。

## 旧合同与夹具维护依据

1. 默认自动升级不再隐式开启：午夜窗口/并发去重测试先通过正式 save_schedule 显式启用，时段、互斥、当天去重断言原样保留；独立新门验证未配置默认关闭。
2. supervisor系统调用fixture补真实 Id/Names/ControlGroup/ExecStart，并使用正式 upgrade_subprocess.py 路径；未去掉精确身份校验。
3. 跨日正向消息/回执fixture补真实 occurred_at；缺失/未来/前于确认问题的拒绝仍由新增16组合门保护。
4. 退休PENDING/UNKNOWN列表原“为空”改为核对唯一原ID、原account/workbench、原状态和retired=true；原始消息/命令不可改变与禁止重发断言保留。
5. 新epoch ACK不再自动解除旧UNKNOWN屏障；历史未决仍按原ID只读reconcile，禁止send。新保守协议有独立native callback竞态门。
6. 新装20表/含行情24表及受限meta seed；两套SQL协议fixture补QA元信息与SELECT DATABASE，未绕过QA健康校验。
7. 已应用revision夹具明确停止旧ThreadState后创建新的ThreadState，不能以旧活线程冒充新revision。
8. 浏览器迟到预览：新scope会关闭旧授权窗，因此测试在真实轮询换绑定后重开新窗，再释放旧响应；仍要求无预览、确认不可用、零确认/发送。等待行情新scope两行就绪后选择，修复了测试自身空选择竞态，没有盲重试。

## 红绿证据与冻结入口

- `control-p1-red.log` 原样保留4个真实失败：坏channel丢失状态/诊断/日志3条，最终commit标记失败不回退nginx1条。对应断言修复后保持，通过本轮最终门。
- bootstrap旧fixture只sleep不能证明健康；已升级为真实旧HTTP健康503→200，不降低 RESTORED_PENDING_HEALTH 门。
- `tests/run_verification.py` manifest新增 `.html/.conf/.example/.service/.timer/.socket/.css`，7个临时git仓库案例验证新文件、内容变化与删除均可被捕获。
- `--mysql` 原入口 `tests/acceptance/mysql_contract.py` 已不存在，现接本次真实MySQL四项门。
- `--load` 指向的 `tests/acceptance/load_contract.py` 也不存在；本轮未发明替代R32性能结论。显式请求缺失门会在启动任何测试前报错，不能静默省略或跑完后才失败。主控需补回正确门，或明确将该缺口留在验收范围说明中，不应直接带此flag启动最终runner。
- `upgrade-regression.log` 的2 skipped是未给最终签名输入导致；已用root指定旧candidate4输入补跑到277 passed/0 skipped，仅为legacy兼容fixture。新成品生成后必须替换QA_FINAL_UPGRADE_INPUTS重新运行真实成品门。

## 停止条件

本通道测试写入停止，定向门无剩余真实失败。由root负责最终源码冻结、统一runner零失败及source_drift=[]、新成品/三真实基线/ARM/原样页面验收。当前没有真实新交付包、现场OceanBase、宿主重启或实际客户业务验收结论。
