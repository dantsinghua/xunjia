# xunjia.env 字段清单

真正需要在内网首次部署时填写：
- XUNJIA_DATABASE_URL：已预设 OceanBase 的地址、租户编码用户名和 xunjia_business 库名；仅替换 REPLACE_DATABASE_PASSWORD。URL 密码包含 @/#/% 等字符时需 percent-encode；切勿公开密码。
- XUNJIA_DIFY_ANALYSIS_APP_KEY、XUNJIA_DIFY_REPLY_APP_KEY：分别填写已发布 A 解析和 B 回复应用的普通 API Key。
- XUNJIA_SSO_SECRET、XUNJIA_AUTH_SECRET：项目自身登录（SSO 和会话签名）配置；若无门户对接，请先明确集成方案。

本次不需要：
- XUNJIA_AGENT_TOOL_TOKEN：公开市场数据 Tool 免认证。
- Dify 管理员账号、插件安装权限、创建新的模型 Provider。

可选：
- V2.2 不读取 XUNJIA_AGENT_SERVICE_TOKEN；解析/回复只使用两份普通 App Key，旧内部回调已退出。
- XUNJIA_STATE_DIR：询价服务自己的持久状态根目录。业务进程和升级控制器必须使用同一个持久绝对路径。标准安装入口会将空值派生为实际 `PREFIX/state`；直接启动应用时必须显式提供，启动时检查账本读写权限。
- XUNJIA_INSTITUTION_CONFIG：唯一现役机构连接 JSON 的路径（0600），结构见 `config/institution-connection.example.json`。现场应明确指定；`auth_file` 指向包含平铺 `key`、`sm4_key` 的私有 YAML（0600），`sm4_key` 的 UTF-8 编码必须恰为16字节。凭据文件、客户端证书及私钥由部署方提供，不随交付包分发。
- XUNJIA_QUOTE_SOURCE：可保持空，不从客户其他存款业务数据库猜行情数据源。
- XUNJIA_ALLOWED_ORIGINS：同源前端正常不需要额外指定，跨域使用时由部署者填写。

- XUNJIA_DIFY_MAINTAINERS：除工作流设置外，机构网关（`/api/im/mq-config`）、Innodealing 行情（`/api/im/quote`）与 QT（`/api/im/qt-quote`）共享连接配置的写入、启停和连接测试也只对其中的 SSO 用户开放；为空时这些页面只读。非维护者仍可只提交 `qt_account_ids` 登记本人 QT 号。
- XUNJIA_INSTITUTION_ALLOWED_HOSTS、XUNJIA_QT_ALLOWED_HOSTS：维护者填写的机构网关/QT 地址若为本机、链路本地、组播、未指定或保留地址，默认拒绝保存；确属部署网关时把主机名或 IP 以英文逗号分隔列入。当前已生效的地址保持可用。
- 登录会话有效期 24 小时，令牌带唯一 `jti`，`POST /api/auth/logout` 即吊销；门户 SSO 签名在时间窗内只能兑换一次；入站证明要求 `userName`（登录 ID）、`nickName`（展示名）、`ts`、`sign` 四个字段。吊销/兑换记录在 `XUNJIA_STATE_DIR/auth/session-ledger.json`（0600）。
- 未登录访问 `/api/health*` 只返回 service、engine、build_id、release_id、boot_id、pid、alive、ready、reasons、automation_ready、automation_state、live_chain_verified、dev_login_enabled；完整诊断需登录。
- XUNJIA_TOOL_RATE_PER_MINUTE（默认 240）、XUNJIA_TOOL_RATE_BURST（默认 60）：公开工具 `/api/tools/*`、`/api/agent/tools/*` 按来源 IP 限流，超限 429 `TOOL_RATE_LIMITED`，请求体过大 413 `TOOL_REQUEST_TOO_LARGE`。反向代理后所有调用方按代理同一 IP 计数，请按实际并发调整。
- XUNJIA_NEGOTIATION_<字段大写>：谈价引擎参数覆盖（如 `XUNJIA_NEGOTIATION_COMMAND_TTL_SECONDS` 默认 120），完整字段、默认值与范围见 `deploy/INSTALL.md`「谈价引擎与连接池配置」。
- XUNJIA_DB_POOL_SIZE（默认 16，1–128）、XUNJIA_DB_POOL_IDLE_SECONDS（默认 300 秒，1–3600）：OceanBase 连接池上限与空闲回收时间。

库名固定为 `xunjia_business`：预检对其他库名直接返回 `CONFIG_DATABASE_MUST_BE_XUNJIA_BUSINESS`。

现场可选文件（不随包分发）：
- `release-signing.pub`：与升级通道相同的 Ed25519 公钥（root 所有、不可被组/其他写）。放置后安装与增量升级只接受带有效 `config/RELEASE-SIGNATURE.json` 的包；签名私钥口令从环境变量 `XUNJIA_UPGRADE_KEY_PASSPHRASE` 读取（仅构建机）。
- 包内 `RELEASE-SIGNATURE.json` 是发布签名，首次安装会随模板一起复制到现场配置目录，可保留。

永远不要让升级包覆盖现场已经填过的 xunjia.env；安装器在检测到现场原文件时会保留。

## 唯一现役文件通道

正式 `base_url` 为 `https://its-relay.yingmi.cn`，不附加旧服务前缀；客户端内置 `/api/files/pending`、`upload`、`download`，以机构 `key` 与 `sm4_key` 动态生成 HTTP 头 `accesstoken`。必须设置 `client_cert_file`、`client_key_file`；`ca_file` 仅在需要指定 CA 时填写，服务器证书链与主机名校验始终保留。连接 JSON 中的凭据、证书路径相对该 JSON 解析。

私有 `auth_file` 使用以下平铺结构，示例占位值需全部替换：

```yaml
key: REPLACE_INSTITUTION_KEY
sm4_key: REPLACE_WITH_16B
```

签封密钥由机构凭据内部派生，目录、组织和账号队列 path 由系统内置。删除旧 `XUNJIA_TRANSPORT_CONFIG`、`XUNJIA_MQ_CONNECTION_CONFIG`（启动会拒绝非空值），以及独立 `XUNJIA_SEAL_KEY`、`XUNJIA_SIGN_KEY` 配置；不要再部署两方向 URL 档案。删除 `XUNJIA_MQ_ALLOW_HTTP`，连接 JSON 的 `allow_http` 字段会被拒绝，不能用旧开关启用明文 HTTP。

采集端由自有 `CollectorReportingSettings` 自动装配唯一 `InstitutionCollectorHost`，使用匹配的 `xunjia_collector_runtime-2.2.11-py3-none-any.whl` 和完整冻结采集应用；参考闭包见 `deploy/collector-qtrade-v22/README.md` 及 `deploy/collector-qtrade-v22/manifest.json`，不以旧启用开关另起宿主，也不将参考子集覆盖安装为完整程序。

询价工作台只选择企点账号；微信由同一采集宿主发布，交由南银消费。若询价与南银在同一主机运行，两端机构连接 JSON 的 `directory_state_dir` 必须指向同一可读写的绝对目录：共享 `<directory_state_dir>/<institution_id>/directory.db`，并通过同一 `.consume` 短锁串行取目录/组织文件，避免破坏性下载争抢。两端业务状态和账号收发账本仍使用各自独立目录。

保存配置、连接测试和目录刷新不授予外发权限；同一机构、同一网关续期证书时暂停外发，验证成功后保留原绑定、历史和待对账记录。同机构更换 SM4 时原未决命令待核对，新发送须等采集端确认新密钥。换机构、换账号或无法证明身份连续时归档旧执行工作区并重新选择，历史与回执保留，旧任务不自动重发。文件接口 accepted 或 pending 不能当成原生已发回执。

## V2.2 双阶段配置

新默认模板使用 ANALYSIS_APP_KEY / REPLY_APP_KEY 两个应用Key；测量配置与资料adapter分别由 XUNJIA_AGGREGATION_PROFILE / XUNJIA_REFERENCE_CONFIG 指定。真实配置 xunjia.env 仍为私有可变文件，升级不覆盖；缺新字段需显式补齐，旧单Key不自动变成新核心配置。后台分析可开启而外发保持关闭。

## 已测聚合配置

`aggregation-profile.measured.json` 是可由应用直接读取的四字段配置，`aggregation-measurement.json` 记录来源及原字节摘要。本轮 qwen-max 经本机 Dify shim 的完整47例全部成功，46对清洁实耗配合事前固定的合成到达线，选得静默窗口1463ms、累计聚合上限4389ms；参考完整A+B耗时11706.480ms，满足严格半窗约束。

选用时将 `XUNJIA_AGGREGATION_PROFILE` 填为四字段文件的绝对路径。首次安装会随配置目录带入这两个文件；已有站点继续保留现场配置，升级后可从解包目录另存新的测量配置并显式选择。模板后台为1；实际发送仍由工作台用户授权及暂停状态控制。

该结果对应记录中的模型、链路与固定合成时序；模型或运行环境变化后应在对应链路重新测量。累计上限约束聚合就绪条件，忙时排队另外统计。完整指标和范围见 `docs/implementation/2026-10-18-dify-acceptance.md`。

## 2026-10-19 复审修复
- 同一交易员/企点账号最多50个不同活跃对手。同一人多券只计一人；暂停只停发送，仍占分析名额；其全部OPEN券组结束交人工或归档后释放。预览和确认都核对，确认以数据库事务为准，不能用并发绕过。可查询 `/api/negotiation/capacity`。
- `XUNJIA_VALUATION_REFRESH_SECONDS` 默认2秒（允许1..30）：在一次成功读取恢复资料后立即应用内部BP估值和gap，不再只等下一日。网络调用自身的超时另外约束，2秒不是网络恢复SLA。
- 新Inno行中只采用明确 `cnbd_yield_mat/cnbd_date`，不将bid/ofr行情当作中债估值或本人对手报价。成功入站即触发同一重算；行情最优价不变的估值更新也会触发。
- 资料表通过现有可映射ReferenceProvider接入；业务库写入暂时失败则下一轮重试。仍需已配置的最新发布交易日日历，缺失不猜日期。同日两个来源不同值明确报数据冲突，不擅自指定孰真。
- 重算只改我方CHINABOND_BP边界和策略版本，不改绝对限价，不自动替对手确认当日价格，不解除暂停或人工状态。失效候选取消/待对账；重复相同估值不产生新的策略版本。
- r20实测聚合文件仍是历史证据，不能把旧47例成绩记成当前修订通过；当前DSL上线前应重新跑合成业务的实际模型验收。


## 2026-10-28 持续行情与本人QT对话报价

公共行情由服务端 QuoteControl 持有。保存凭据不启动；显式开启后持久记录 enabled，
页面关闭、退出门户、浏览器令牌失效不停止行情。服务重启恢复该已授权状态，不再要求
旧 XUNJIA_QUOTE_AUTOSTART=1；显式停止会持久禁用。认证拒绝停止并报错；网络中断退避重连。

QT使用本人对话报价（手册 QuoteType=3、MarketIndicator=4、MsgType=S），不是主行QuoteType=0。
采集通道页集中配置QT FIX账号、端点、密码、CompID、TLS及本人QT账号ID。连接和启停状态共享，业务数据仍按服务端账号归属隔离。开启后供数独立于页面，服务重启恢复开启意图。
可选XUNJIA_QT_CONFIG指定0600配置文件；未指定则使用QB_CONFIG_DIR同级qtrade/connection.json。模板为qt-connection.example.json。新FIX数据写入独立受保护SQLite，不写公共缓存或公共WebSocket。
真实供方参数必须明确填写，不猜账号/编码/时区，不通过关闭TLS校验连接。详见docs/QTRADE-FIX.md。日志文件供数已停用。若存在非 FIX 配置，维护人可在设置页凭原配置修订号保存完整 FIX 配置。

QT页每个账号/NegotiationID/Operator一行，展示49个手册业务字段、记录状态及四个前置列。
BidSize/OfferSize从元换算到万；原始*与+数量保留在原始字段，不猜数值。
bid/ofr底价来自本人已保存底价，缺失为空；不将BidPx/OfferPx当底价。
H按全量经济快照替换，不能套用IM聊天“未提量则保留”的规则。Z/S按TransTypeDtl处理，
终止对话及晚到旧报价不能复活。往日、撤回、过期和本方操作记录仍在明细中，但不参与当前对手最优价。

全部报价只映射共同六列：来源、bid量、bid收益率、ofr收益率、ofr量、来源。
收益率bid取最低、ofr取最高；同一侧价格、量、来源和明细ID绑定一条报价。
QT同价取最新一条，不叠加多个QT数量；与经纪商同价时保留经纪商来源以避免抖动。
净价、全价、行权收益率不与到期收益率混比；清算口径不同或无法与已知经纪商口径对齐时保留明细而不强行合并。
组合查询先形成最优行再筛选，公共缓存分页不全表拉取，导出与列表使用同一服务端规则。

Innodealing 连接仅通过服务端行情设置的账号和密码登录。SID、Cookie、设备标识由供应商会话返回与服务端维护，五个私有文本文件是现行事务存储。其他凭据 JSON 文件不参与运行或自动清理。
