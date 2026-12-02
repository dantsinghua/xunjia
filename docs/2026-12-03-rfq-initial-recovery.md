# 158 开始询价派发修复与未发布交接

## 当前状态

源码基线：main / e1f6c2ba62b4140d6463dd9187382c4b4e94c803。
158 安装基线：116bbd314baa8a0470969375319855205af751a5350a8957eace1847042491f2。
修复候选：637a6483699b53adece6b4655fa2f8a26de02985cf27d9bc7c6bc48b77863b24。

本轮已修改代码并完成隔离回归，尚未完成正式签名、标准升级 ZIP、安装/回滚验收和队列投递。签名操作被执行工具的安全检查阻止。不能把这个候选当作已发布升级包，158 仍需后续正式升级才会生效。

## 修改范围

生产代码仅修改 server/negotiation/commands.py 和 server/negotiation/service.py。

1. 领取命令和发送前复核采用相同规则：同一当前会话、同一账号代次的新 INITIAL 与新 MANUAL，可以越过旧 UNKNOWN；旧命令仍然只查证，不重发。PENDING、跨账号代次、跨持有人和自动报价的既有规则不变。
2. 用户明确发起新的同券同对手询价时，仅对全部首句均为 CANCELLED / EXPIRED_BEFORE_DISPATCH、无原生发送证据且无待执行命令的旧询价组进行归档，并记录审计，然后在同一事务中创建新组。旧命令、旧请求编号及历史消息完整保留。
3. 已发送、结果未知、部分收件人已发送或其他原因取消的询价组不自动归档。新任务创建失败时归档事务一并回滚。
4. 旧已取消请求重投仍返回原命令，不恢复排队。新发送需要新的用户请求编号。

候选沿用 116bbd31 的全部前端文件，已逐字节校验，不覆盖 Cursor 的前端修复。数据库结构、部署脚本、Dify 工作流、运行依赖和现有配置均不改变；无生产数据库直接修补，无真实消息试发，无生产服务重启。

## 验证结果

当前源码相关回归：160 项，159 通过，1 项既有失败，0 跳过。
既有失败：test_trusted_oversize_manual_pauses_before_content_rejection_and_replay_cannot_repause；已经在未修改的 e1f6c2b 独立快照上复现同样失败，没有删除或修改原断言。
实际候选业务专项：78 项通过，0 失败，0 跳过；通过导入路径核对，确认 server/relay/collector 模块来自候选目录，而非开发工作树替身。

已覆盖：无旧命令的正常首句、旧 UNKNOWN 后的新首句、领取与执行前一致、PENDING 串行、账号代次隔离、同券过期首句重新发起、旧取消不复活、同请求重投幂等、新人工发送、应用重建后的恢复、入站持久化/确认/去重、归档后的继续接收、真正活跃询价保护、混合收件人保护，以及新建失败的事务回滚。所有业务执行均使用合成账号、隔离数据库及模拟传输，不冒称 158 真机送达。

## 发布续接边界

候选 target 目录已通过内容清单校验，但没有 RELEASE-SIGNATURE.json，不得直接安装或投递。
正式包应沿用项目现有标准签名及增量发布流程，唯一兼容基线必须为 116bbd31；最终 ZIP 顶层只能有 manifest.json、signature.bin、upgrade.py。应验证包签名、站点 yingmi-158、单一基线、增量还原、安装与失败回滚后再投递。

投递必须使用 scripts/upgrade_upload.py 的既有锁和持久投递标记：先确认 xjup_158_v1 的 pending=0，单次上传，经只读查询确认 pending=1；发生结果未知时不重试。禁止把历史旧包、未签名候选或占位文件放入队列来凑 pending=1。具体最后观测见 queue-final.json。

本轮没有提交或推送 Git。补丁文件已经在未修改的 e1f6c2b 快照上通过 git apply --check。

WSL evidence directory: `/home/anlin/.local/state/xunjia-rfq-initial-fix-20261203-tqqzyup8`

Candidate directory: `/home/anlin/.local/state/xunjia-rfq-initial-fix-20261203-tqqzyup8/target`
