# 评审结果（2026-12-02）

范围：① P1 会话账本故障详情；② 采集端共享运行包 `xunjia-collector-runtime` 2.2.22 → 2.2.32 对比与上下游改造。
说明：自动升级默认开、未提交状态按业务决定不计入阻断。git 中无 2.2.22 独立提交（介于 2.2.20@4030060 与 2.2.27@225c445 之间），对比以 2.2.27 为最近已提交基线，2.2.22 已包含的更早变化不重复计入。

---

## 一、P1：`session-ledger.json` 运行时丢失 → 全站鉴权 500

### 1. 缺陷

账本文件 `$XUNJIA_STATE_DIR/auth/session-ledger.json` 保存已吊销 token 的 `jti` 与已兑换 SSO 签名，是吊销/防重放的唯一依据。

- `server/auth.py:171-183` `_refresh` 打开文件不容错，缺失即抛 `FileNotFoundError`
- `server/auth.py:220-223` `contains` 不捕获；写路径 `claim` 同样先 `_refresh`，无法自愈
- `server/app.py:189` 业务中间件调用 `verify_token` 无兜底；该异常为 `OSError`，全局 `ValueError` 处理器也接不住 → 500
- 启动时有兜底（缺失则建空账本），运行中没有；账本对象进程内只创建一次

实测（删除文件后）：

```
before delete  /api/auth/me     -> 200
after delete   /api/auth/me     -> 500 Internal Server Error
after delete   /api/auth/logout -> 500 Internal Server Error
```

### 2. 发生情景

磁盘/目录清理、备份恢复不完整、升级脚本重建 state 目录、易失介质、文件损坏/权限被改（同族变体抛 `AUTH_LEDGER_INVALID`，语义同样不是 401）。

### 3. 业务漏洞与影响

| 面 | 影响 |
|---|---|
| 可用性 | 单个小 JSON 成为全站登录单点：所有带 token 的 `/api/*` 全部 500，新登录（SSO `claim`）同样失败，且不会自愈，只能重启 |
| 前端体验 | 500 不是 401，前端不触发登录失效跳转，页面报错、轮询重试，用户卡死 |
| 安全 | 重启以空账本恢复 → 已登出 token 在剩余 TTL（最长 24h）内复活；已兑换 SSO 签名在时间窗内可重放 |
| 监控 | 不带 token 的健康探针照常正常，探针绿、用户全挂，发现滞后 |

对照：控制面 `deploy/upgrade_daemon.py:109` 对同一调用有 `except Exception → 401`，业务面纯粹漏了防御。

### 4. 修复方案

1. **读路径自愈**：`contains`/`claim` 对 `FileNotFoundError` 按空账本处理，并借写锁用 `_save(directory, {})` 重建文件；必须打告警日志使账本丢失可观测。
2. **纵深防御**：业务中间件与 `/api/health` 的 `verify_token` 调用包 `try/except`，异常降为 401，与控制面对齐，保证最坏语义是"未登录"而非 500。
3. **语义二选一并拍板**：按空账本自愈（恢复快，但已吊销记录丢失，与现重启行为一致）或失败关闭（全员 401，最稳但不重启不恢复）。建议自愈 + 告警 + 中间件兜底三件齐做。
4. **补回归测试**：运行中删除账本文件 → `/api/auth/me` 不得 500；按所选语义断言 200/401；重建后新登出仍可吊销。

---

## 二、采集端 2.2.22 → 2.2.32 变化

### 1. 包本身

- 文件清单不变（18 个文件：`relay/*` 协议/桥/网关 + `server/*` 账本/传输/微信采集），版本 `2.2.32`，`relay`+`server` 双包，依赖 `cryptography>=50.0.2`、`PyYAML>=6`。
- 近基线段（2.2.27→2.2.32）16 个文件共 +714/−455 行，属"契约收紧 + 校验前移"，不是新功能铺开。

### 2. 逐项变化（消费可见）

| 领域 | 变化 | 证据 |
|---|---|---|
| 命令校验 | `kind`/`op` 不再有默认值；`account_epoch` 由可选默认 0 改为**必填** int≥0；`business_version=='2.2'` 与 `source_watermark` 由"带了才查"改为**恒必填**，缺失即 `EnvelopeRejected` | `relay/protocol.py` `validate_command` |
| 信封校验 | 拆分为 identity/time/command/receipt/annotation 分段校验；新增信封生命周期上限 `ENVELOPE_LIFETIME_TOO_LONG`、时间超前/过期分型（`ENVELOPE_TIME_AHEAD`/`ENVELOPE_EXPIRED`）；回执不得带正文、内部身份必须一致（原有，位置调整） | `relay/protocol.py` `Codec._validate*` |
| 原生端口 | `identity_epoch` 由可选改为**必填**且校验类型；原生守卫由"特定命令才装"改为**每条命令必装**，Bus 无守卫即拒绝（`qtrade-v22-native-guard-not-installed`） | `relay/qtrade_native_port.py` |
| 采集桥 | 只允许唯一文件网关通道，直连 OSS 路径退役报错；`readiness_guard` 默认改为恒 `False`（fail-closed），必须由宿主在启动时接线到 `owns_generation`/`_publication_ready` 才放行下行 | `relay/collector_bridge.py:38`；上游 `xunjia_v22.py:73` 接线 |
| 机构传输 | 新增 wire key epoch 持久化（`ip_wire_key` 表）：密钥标签变化时归档旧 scope、保留原生序号/回执守卫、记录事件下限；防止换钥后旧包重放 | `server/institution_transport.py` `_collector_wire_epoch` |
| 目录校验 | 账号列表强校验：渠道仅 qidian/wechat、`online` 必布尔、账号不得重复、capabilities 格式、路径必须与 `account_paths` 一致；好友/群/会话载荷结构校验 | `relay/institution_directory.py` `_validate_*` |
| 文件网关 | `ENVELOPE_TIME_AHEAD` 下载行纳入重试/隔离恢复；`ack` 支持原因与外部事务；时钟超前包不再静默卡死 | `server/file_gateway_transport.py` |
| 微信采集 | 配置文件 owner-only 权限校验、schema/grants 去重与 owner 一致性前移；peer 前缀统一 `WECHAT_PEER_PREFIX`（`wxpeer-`） | `relay/wechat_capture.py`、`relay/institution_archive.py` |
| 账本/副本 | 私有符号公开化（`ReplicaIdentity`/`ledger_transaction` 等）供宿主 overlay 引用；媒体来源 provenance 强校验保留 | `server/receiver_ledger.py`、`server/transports.py` |
| 站点出口 | 新增 `client_gateway` 上下文与 TCP 重定向辅助，供文件中转出口统一走网关 | `relay/site_egress.py` |

### 3. 对上游的影响（Windows 采集端 / QTrade 原生宿主）

**会直接坏的（必须同版升级）**：

- 旧宿主若下发不带 `account_epoch`、`business_version`、`source_watermark` 的命令 → 全部 `EnvelopeRejected`，发送链路停摆。
- 原生端口实例化必须传 `identity_epoch`，且 Bus 必须实现 `supports_xunjia_v22_guard` 并逐条执行守卫，否则每条命令返回未安装守卫失败。
- 宿主必须在建桥后把 `readiness_guard` 接到本代际的就绪判断上；只换 wheel 不接线 = 永远 `CollectorNotReady`。
- 目录上报（账号/好友/群/会话）任何结构不合规会被整包拒绝，不再宽容脏数据。

**上游应改造**：

1. 桌面程序与 wheel **同版本发布**：按 `deploy/collector-qtrade-v22/README.md` 在完整 Windows 树合入 `collector-current.patch`（基线 `747d894`），与 2.2.32 wheel 一起验证。
2. 命令构造补齐三字段：`account_epoch`、`business_version='2.2'`、`source_watermark`，值取服务端当前会话 epoch/水位，不得写死 0 冒充（epoch 对不上会在服务端被判 retired）。
3. 原生层实现并开启 V2.2 守卫协议；换企点号/换登录位置时正确推进 `identity_epoch`。
4. 账号目录发布前做本地自检（渠道、online、路径、capabilities），避免整包被拒。
5. 验收用例：双向原生消息编号留痕、停止超时仍持锁、新宿主等待旧宿主排空、旧宿主过期续期回调不得确认。

### 4. 对下游的影响（询价服务端 / 文件中转 / Dify 侧）

**服务端（本仓 server/）**：

- 服务端与采集端共用同一套协议代码，**必须同版部署**：服务端按新契约下发命令（已带三字段）；若只升服务端不升采集，旧采集的回包/事件在新校验下可能被拒。
- wire key 轮换后旧 scope 归档，历史事件下限被保留——排障时按 `ip_wire_key` 的 `event_floor` 对账，不要手工清 `tx_event`。
- 目录消费方（选号 catalog、通讯录）拿到的是已强校验的数据；`occupied_by` 占用态为服务端新增返回，旧前端忽略即可，新前端已禁选占用号。

**文件中转（its-relay / 文件网关对端）**：

- 无路径/队列命名变化（`CONTRACT` 不变）；变化在包校验与时间语义：时钟偏差大的节点会收到 `ENVELOPE_TIME_AHEAD` 分型，需保证各节点时钟同步（NTP），否则包被隔离而非接收。

**Dify/业务消费方**：

- 无直接接口变化；间接影响是 epoch/watermark 语义收紧后，半升级期间的预览/发送会明确报"retired account context"类错误，需要用户重新预览，不得重试旧预览。

**下游应改造**：

1. 发布顺序：**先升服务端，再升采集端（wheel+patch 同步）**，禁止只升一端过夜；半升级窗口按失败关闭预期处理。
2. 运维核对各节点时钟同步；把 `ENVELOPE_TIME_AHEAD`、`EnvelopeRejected`、`CollectorNotReady` 纳入告警。
3. 现场留痕：桌面版本、服务端版本、wheel 版本（2.2.32）与授权测试账号双向消息编号一并记录，便于对账。

---

## 三、本地 WSL 消费方评估：`/home/anlin/work/qtrade/ibquote` 微信采集端

定位：ibquote（`njcb_deposit_agent`）是 wheel 的下游消费方，`pyproject.toml` 以 vendor 路径锁定 `xunjia-collector-runtime==2.2.12.post1`。其 `wechat_collect` 使用 `relay.wechat_capture`（grants/载荷校验）、`relay.institution_archive`、`server.institution_transport`（`role="service"`, `channel="wechat"`）、`relay.protocol.validate_command` 与文件网关客户端。

### 兼容性结论（已核验）

| 项 | 结论 |
|---|---|
| API 签名 | ibquote 用到的全部顶层符号、构造与方法签名（`InstitutionArchive.accept/media/prune/page`、`InstitutionTransport.__init__`、`CaptureTransport`、`account_lock`、`InstitutionKeys` 等）在 2.2.12.post1 与 2.2.32 间**无变化**（AST 对比） |
| 微信载荷协议 | `validate_payload`/`make_payload` 为等价重构；`SCHEMA_VERSION` 仍为 1，op 集合不变 → 旧生产方载荷在新消费方仍可校验，反之亦然 |
| 命令契约收紧 | **不冲击**：ibquote 的 `wechat_collect/command.py` 早已带 `account_epoch`、`business_version='2.2'`、`source_watermark` |
| wire key epoch | 仅 `role='collector'` 生效；ibquote 是 service 侧，`_wire_key_tag=None`，不会触发归档轮换 |
| 基线测试 | 当前锁定版本下微信相关测试 30 passed（`test_wechat_capture_consumer_20261027` + `test_wechat_collect_api`） |

### 实际影响（低到中）

1. **打包是主要工作量**：新增 2.2.32 wheel 到 `vendor/`、改 `pyproject.toml` 路径与版本、重建 `uv.lock`；`tests/test_hotfix_20261029_package.py` 硬断言 2.2.12 文件名/版本，需同步更新（该仓工作区另有一处删除 `vendor/xunjia_collector_runtime-2.2.12-py3-none-any.whl`，与本次无关，需自行确认）。
2. **行为收益有限**：2.2.32 的重头（命令必填字段、wire epoch、就绪守卫）在 collector 侧；ibquote 作为 service/消费侧主要获得目录强校验、归档媒体索引补建（`_index_existing_media`，存量 archive 首次运行会补索引，注意首次启动耗时）。
3. **存量数据**：archive 的 group peer 前缀统一到 `wechat_peer()`，编码与旧 `wxpeer-` 一致，存量键兼容。

### 应改造清单（ibquote）

1. 换 wheel：vendor 新包 + `pyproject.toml` + `uv.lock` + hotfix/release 完整性测试断言同步。
2. 换后回归：跑 `tests/test_wechat_*` 全套（capture consumer / collect API / relay / ODS / identifier contract），重点看存量 archive 打开与目录消费。
3. 与 Windows 采集端版本对齐记录：ibquote 服务端版本、对方 wheel 版本、grants 文件权限（owner-only 校验在 WSL 下按属主/0600 执行）。

---

## 四、交付门槛（本结果对应项）

- [ ] P1 修复：账本自愈 + 中间件兜底 401 + 回归测试
- [ ] 采集端：完整 Windows 树合入 patch 并与 2.2.32 wheel 联验通过
- [ ] 发布编排：服务端与采集端同版、时钟同步核对、告警接入
