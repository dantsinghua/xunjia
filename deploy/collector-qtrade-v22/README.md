# 现役采集端集成参考

安琳，本目录是当前采集端源码及测试的最小参考闭包，不是第二套采集程序，也不自动覆盖安装。实现权威是采集端仓库的冻结工作树；`manifest.json` 记录基线提交、冻结输入摘要、每个交付文件的精确 SHA256 与字节数。包含的 `app.py` 仅用于说明真实接线，不能以此子集替换完整应用。

唯一现役通道由 `InstitutionCollectorHost` 从采集端自有 `CollectorReportingSettings` 装配，`XunjiaV22Host` 只负责带授权守卫的原生消息与持久状态，不选择传输版本、不承担目录或组织发布。旧环境开关不能启用第二个 factory，也不能禁用现役 host。

当前 `app.py` 参考包含微信目录显式读取最多5000条：读取前后检查真实登录身份，达到上限报告 `WECHAT_DIRECTORY_TRUNCATED` 并保留上一份成功目录，不插入专用会话。`collector_settings.py` 同步当前配置保存链路，旧保存记录缺少新 TLS 字段时可通过完整凭据与证书路径明确替换，继续保留 mTLS 校验和稳定工作台身份。

正式地址为 `https://its-relay.yingmi.cn`，文件 API 使用 `accesstoken`，配置客户端证书与私钥路径，保留服务器证书链和主机名校验。认证值、证书与现场配置均不随参考包交付。

采集端读取源（组织、好友、历史、在线探测、媒体）集中在 `ossbox/xunjia_sources.py` 的 `XunjiaCollectorSources`，`AgentApp` 继承它，行为不变。组织链路为 `adapters/qidian/org.py` → `AgentApp._xunjia_v22_contacts` → `InstitutionCollectorHost.metadata_once` → `SnapshotPublisher.organization`。`source/tests/acceptance/test_current_org_directory.py` 保留五例真实合成 SQLite 链路：正常读取且不改源、真实空组织，以及缺凭据、坏数据、provider 异常时保留之前已签名发布的组织与原时间，并保留待同步请求。详见 `ORGANIZATION-INTEGRATION.md`。

交付的 host、组织与 native guard 测试随完整采集源码及匹配的共享 runtime 执行；reference app-wiring 测试额外核对旧开关不再影响唯一 host。参考测试通过不代表真实账号、组织解密、传输或 native 回执验收完成。安装和现场切换仍须使用完整冻结应用。

2026-11-30 评审修复候选（尚未回写采集端仓库冻结工作树，`manifest.json` 中对应文件标为 `review_fix_candidate_20261130`）：单条媒体失败只把该事件媒体记为失败并继续收发；入站 I/O 故障在回放追平后自动恢复，身份不可验证仍保持关闭；最近一轮结果与错误码进入 `status()`、`channel_status.collector` 与目录心跳可选字段 `collector_status`；停机超时不再跳过宿主停止、离线目录发布，租约在旧循环真正结束后释放。全部依赖本次共享 runtime wheel 中的 `relay.gateway_paths.state_db` 与 `relay.protocol.wechat_peer`，须与匹配版本的 wheel 一起部署。`source/tests` 需完整采集端源码与其 `tests/conftest.py`、`tests/acceptance/conftest.py` 才能运行。

2026-12-01 候选使用共享运行包 2.2.31。原生事件尚未完成回放或账号身份无法证实时，桥接器仅接收，不执行待发送命令。媒体清单投递失败会保留原记录，并让后续媒体有机会补传。这些改动须由完整 Windows 采集端合并，已有上游回放、身份核验及发送互斥机制应一并保留。

2026-12-01 同机构 SM4 续期需要服务端和采集端同时支持续期确认。采集端在已认证的原上下文内回显服务端本次随机挑战。旧密钥的收发尝试在发布库中隔离并留存，原生事件序号、回执、未决执行与防重复执行账本继续沿用，请勿删除 receiver.sqlite3 或 publication.sqlite3。老采集端无法确认时，服务端保持暂停，等待相匹配的采集版本。
