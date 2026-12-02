# 请采集端维护方拆分的五个 Python 文件

> 这是 2026-11-27 的历史任务单。当前 Windows 端已完成拆分。交接请使用 `deploy/collector-qtrade-v22/collector-current.patch` 和同目录 README 中的基线与验收步骤。

请在完整的 QTrade 采集端仓库内完成以下五项结构调整，并回传可复验的提交。下游现持有的参考源码以采集端提交 `ae19b9d6d7df20c4c1bea44dba1a6ecf52a68750` 为基线，清单标记为 `frozen_worktree`，冻结输入摘要为 `8e62d4915adc701ef0960d2921cb8c88125407dc2070a232eba8d12db6e76937`。五份文件的 SHA-256 见文末，可直接核对。若上游已经演进，请注明实际起始提交和五份文件的差异，保留后续业务变更。

手写模块以 **约 150 有效行** 为目标。为保留一段完整的事务、状态机或资源生命周期，可以保留 **200–300 有效行**，请注明原因。下表按含 Python 语法记号的物理行计数，扣除空行、纯注释和文档字符串，行内含注释的代码行计一次。请在关键位置补全说明行为原因的注释，尤其是身份复核、持久化时机及失败恢复。生成物不受行数限制。请保留原导入路径、公开类和方法签名，以及既有 SQLite 状态、配置格式和错误码。

## 建议处理顺序

| 顺序 | 上游文件 | 有效行 | 建议的拆分边界 |
|---|---|---:|---|
| 1 | `src/qtrade_agent/adapters/qidian/org.py` | 310 | 保留 `read_account_org` 对外入口。把 `build_org` 的部门、成员映射与只读数据源加载分开。账号核验、读取前后的一致性检查和缓存命中规则留在同一条读取流程。 |
| 2 | `src/qtrade_agent/ossbox/collector_settings.py` | 209 | 保留 `CollectorReportingSettings`。将 `public_values` 与配置字段校验集中起来，把 `catalog` 的目录投影独立出去。`_prepare`、`save` 的凭据写入和失败清理保持连贯。保留 `test` 作为独立的连通性检查。 |
| 3 | `src/qtrade_agent/ossbox/xunjia_v22.py` | 339 | 保留 `XunjiaV22Host` 的授权、`start`、`run_once`、`stop`。将 `observe`、`_replay`、`_flush_native` 的事件与游标处理同媒体准备、分块、重试分开。新模块继续使用既有状态库。 |
| 4 | `src/qtrade_agent/ossbox/institution.py` | 376 | 先提取 `SnapshotPublisher` 的签名快照与同步请求记录，再梳理 `InstitutionCollectorHost` 的账号协调、在线探测和历史轮询。`metadata_once` 保留好友、组织与请求确认的先后关系，`start/stop` 继续管理任务与独占租约。 |
| 5 | `src/qtrade_agent/app.py` | 903 | 最后调整总装配。`AgentApp.open/start/stop` 保留为稳定入口。按现有边界分开依赖装配、后台任务与探测、机构通道的通讯录／在线／历史／媒体适配。保留 `_configure_xunjia_v22` 到 `InstitutionCollectorHost.from_settings` 的唯一装配路径。 |

## 五项行为验收

1. **企点组织读取。** 使用隔离账号源验证 `ready/empty/unreported/error` 四种结果。只有成功读取且部门和成员都为空时才返回 `empty`。同一源未变时沿用原 `org_updated_at`。账号不匹配或读取过程中源文件变化时给出相应错误。请记录源文件读取前后哈希和缓存命中后的时间对照。
2. **上报设置。** 旧记录缺少新 TLS 字段时，可显式提供完整凭据和证书路径进行替换，工作台 `workbench_id` 保持稳定。正式文件通道继续使用 HTTPS、mTLS 和 `accesstoken`，校验服务端证书链与主机名。请分别验证旧配置升级、相同配置重复保存、凭据写入后设置保存失败时的清理。回传状态、修订号变化及错误码即可。
3. **原生消息授权与恢复。** 用隔离端口记录调用。原生执行时重新核验授权。待发布事件与当前账号、通道或登录代次不匹配时保留记录并阻止自动发送。请验证同一身份重启后可继续处理待办、媒体分块能按内容哈希／路由／位置续传，以及停机时等待在途原生操作结束。回传待办、游标、分块和端口调用的前后摘要。
4. **机构目录发布。** 验证 `InstitutionCollectorHost.metadata_once → SnapshotPublisher.organization`。组织源异常或载荷过大时保留上一份成功组织、原发布时间及待同步请求，已成功发布的好友快照仍可使用。重叠同步请求按 `generation` 与请求时间匹配，旧任务完成不能清除新请求。请给出每条路径的发布状态和待办代次对照。
5. **应用装配与微信目录。** 从完整应用入口启动和关闭，确认只有一个机构上报 host，旧开关不能拉起第二套。读取微信会话前后都要确认真实登录身份。读取上限为 5,000 条，达到上限返回 `WECHAT_DIRECTORY_TRUNCATED`，保留上次成功目录，不补造专用会话。请给出正常读取、读取中切换账号、达到上限三种结果，以及关闭后工作任务退出的证据。

同清单第六份生产源码 `src/qtrade_agent/bus/native_guard.py` 为 22 有效行，本次无需拆分。请在端到端接线中继续验证其执行时授权守卫。上述案例使用隔离环境及合成输入即可，真实工作账号、客户数据、密钥、证书私钥均不需随交付提供。

## 请回传的交付物

- **提交与文件清单。** 请提供托管方仓库可定位的新 commit（完整 SHA）、实际起始 commit、匹配的共享 runtime 版本或制品摘要。按上游相对路径列出五个入口文件、所有新增依赖模块、移动或删除的旧路径。对本次交付的每个现存文件列出字节数及 SHA-256。若有保留原导入路径的兼容入口，请明确指向。
- **回归结果。** 提供同一 commit 在完整采集端环境下的版本信息、执行命令、退出码、通过／失败／跳过数及五项行为验收摘要。请分别列出开发回归、完整应用真实入口的隔离启动与停止、仍未执行的现场项目。失败、跳过和未验证项保留原状态。
- **下游同步材料。** 提供可获取的新源码版本及更新后的引用清单，覆盖五个入口和拆出模块的完整导入依赖。下游据此核对哈希并更新参考目录。实际安装沿用上游完整采集应用及其匹配 runtime。

## 下游现持有的五份文件 SHA-256

以下路径相对于 `src/qtrade_agent/`。

| 文件 | SHA-256 |
|---|---|
| `adapters/qidian/org.py` | `363be71e4dda590c2dffad84c690eed212f47dc83a51fe3f9b8cb69120dd2197` |
| `ossbox/collector_settings.py` | `f52f175d3e889df0af6c78c93c7253a2861e59f2becb1441bf3ea283a908827e` |
| `ossbox/xunjia_v22.py` | `1cc152df5373da657793953d4ef64b8657d7fd0223c26391919c7beb4072f502` |
| `ossbox/institution.py` | `53e1f42c848e0c50177005f8d12dd156be4d993ec487bff36d22b1276fca0a47` |
| `app.py` | `652c2e1180b462059e1449eacbd78116c3c18b579e688358d2f8c4a29d330b36` |
