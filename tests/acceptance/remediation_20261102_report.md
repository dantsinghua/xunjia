# 安琳：2026-11-02 首批独立整改验收

结果：首批定向测试通过；全量源代码冻结、升级控制故障矩阵及真实交付包尚未验收，不能据此放行发布。测试基点 HEAD 5920041c068523fcbc932525aa73cd43195feae6，工作区产品修改由其他实现通道负责，本通道只写 tests/。未生成真实交付包、提交推送、连接真实 IM 或客户数据库。

## 新鲜证据

证据目录：`/home/anlin/.local/state/xunjia-remediation-verify-20261102`。

- `batch1.log`：261 passed，2 条现有 Starlette 弃用警告，31.61 秒。命令：
  `.venv/bin/python -m pytest -q tests/acceptance/test_remediation_backend_20261102.py tests/acceptance/test_remediation_recovery_20261102.py tests/acceptance/test_remediation_frontend_20261102.py tests/acceptance/test_spec_qidian_reply_context_20261028.py tests/cutover/test_fresh_workspace.py tests/developer/test_database_upgrade_impl.py`
- `mysql.log`：2 passed，24.28 秒。命令：
  `.venv/bin/python -m pytest -q -s tests/acceptance/remediation_mysql_20261102.py`
- `existing-paging.log`：5 passed，5.71 秒。命令：
  `.venv/bin/python -m pytest -q web/tests/acceptance/test_quote_paging_20261030.py`
- `git diff --check` 通过；按本次专有 label 查询 Docker 容器为空。MySQL 使用本任务创建的临时 MySQL8，真实执行正式新装规划、健康检查和 create_app；非现场 OceanBase。
- `source-after-batch1.json` 为结束时源文件哈希，仅说明时点状态；其他产品通道仍在工作，不是冻结证明。

## 覆盖映射

| 问题 | 本批行为门 |
|---|---|
| XCR01 | 原生报价发生在确认问题之前、缺失、未来或之后；显式/自动确认；问题本身缺真实 sent_at 不解锁，合计16个组合 |
| XCR02 | FAILED→SENT冲突人工裁决、保留原冲突、旧回执重放不翻案（含65条后压出窗口）、新冲突重开、证据/owner/context/fence过期拒绝、保持人工暂停 |
| XCR03 | 人工事件后显式恢复再重投不撤销授权；同ID不同内容拒绝且控制版本/消息不变 |
| XCR04 | 20/21/50未决命令有界核对，持久UNKNOWN不盲重发 |
| XCR05 | 10 RETRY 或10 RUNNING不饿死第11线程 |
| XCR06 | 退休记录原身份可见、冻结wire可读、禁止重发；新context ACK时旧native callback仍在运行，业务继续阻挡，晚到终态不自动恢复 |
| XCR07 | 文件替换/DB提交后真实子进程os._exit(73)；恢复幂等；损坏/冲突阻断；commit前失败/commit后响应丢失/DB不可读；并发同revision只成功一个 |
| XCR08 | 正式新装规划20表/24含行情表；真实MySQL启动和QA持久化/隔离；缺表且无DDL权限明确拒绝，不回退SQLite |
| XCR09 | 实际Vue：新WS公共价格保留且REST私有投影前进；迟到REST空结果不删新WS更新；真实浏览器WS30/REST20交错 |
| XCR10 | 空页新成员可发现；新身份显示刷新提示且历史页不变；既有5项固定游标/高频WS/慢REST分页门通过 |
| XCR11 | 绑定切换清底价/状态/详情；旧账号在途REST被fence；实际浏览器详情关闭且旧投影不残留 |
| XCR12 | 四位估值、缺失、零估值下±2BP符号和精度 |
| XCR13 | 对手查询失败作为显式错误，不伪装成功空列表；重试恢复 |
| XCR14 | 503保留旧价格但显示过期，恢复清错 |
| XCR15 | 跨owner触发清理不删旧来源；55条跨批恢复、重启幂等、导入失败保留、过期capability拒绝 |
| XCR16 | 固定ff3d14e3dfdf13c83439707fb2e17218c63a8aad，保留原4条语义门；整个159条规格文件通过 |
| XCR17 | rowStore已删除且生产源码无引用；真实Quote链测试仍执行 |

前端 wrapper 内实际执行11个SFC/真实API测试和3个浏览器测试；261是pytest外层计数，不把嵌套测试重复相加。

## 既有测试调整依据

- `test_spec_qidian_reply_context_20261028.py`：只固定原 pre-batch 源，四个失败断言未删除。
- `test_fresh_workspace.py`：新规格要求退休 PENDING/UNKNOWN 可见，原“列表为空”改为严格核对唯一原ID、退休标记、原account/workbench和原状态；其他终态仍必须为空。
- `test_database_upgrade_impl.py`：新装新增QA四表和一个受限meta seed，严格计数及对象集合更新；MetadataConnection补QA元信息和只读校验协议，未禁用健康检查。

原反例证据来自 `/home/anlin/.local/state/xunjia-code-review-20261102` 的 backend/reproduce.py、architecture/reproduce_configuration_crash.py 和前端实际组件/浏览器反例；这些旧红证据保持未改。

一次将两个不同session级Playwright fixture放入同一pytest进程导致5个fixture错误；已定位为测试会话事件循环冲突。新增浏览器门改由独立子进程执行，既有分页门单独运行，两者均通过；未增加盲重试或降低断言。

## 下一批与仍未证明的边界

- 本批没有跑全源码统一runner、完整前端构建、全部浏览器；应由root在实现收束后跑 `tests/run_verification.py` 并检查source drift。
- 独立升级控制面的持久恢复/旧worker/进程仍活/新旧启动都失败/备份损坏/DDL部分执行/控制重启/nginx路由保护/多pending消费前拒绝矩阵尚未由本通道补齐。
- 调度跨owner和跨进程重启的扩展公平性、Inbox真实传输ACK中断组合仍需补证；本批对账为隔离Transport，分析为合成模型。
- 无真实采集端、真实外发、现场OceanBase或生产systemd/nginx验收。首批停止条件是上述定向门已绿并交接；不代表全部整改/升级交付完成。
