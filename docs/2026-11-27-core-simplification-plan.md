# 现券询价工作台核心代码精简审批稿

2026-11-27 评审基线。安琳已批准批次 0、1，其余批次为待评审建议。

**批准的行数口径。** 手写源码以约 150 有效行为整理参考。复杂核心逻辑可保留 200–300 有效行，应补充说明事务、取消、状态转换或恢复顺序的关键注释；计数扣除注释及空行。生成物不受行数约束。现有控制器冻结文件允许超限。采集端的五份源码交上游重构，由安琳转交[修改清单](2026-11-27-collector-upstream-refactor.md)。

**建议先批准第一批有直接证据的去重，把行情时序、询价写入和升级兼容分别验收。** 本次量化的 237 个文件中，143 个已在 150 有效行以内，94 个超限。94 个中有 5 个来自固定版本的外部采集端，2 个受现有控制器的逐字节兼容检查约束。剩余 **87 个**可以按本稿的职责边界按复杂度逐批整理。另有 7 份供 Dify 直接导入的生成 YAML 均超过 150 个物理行，见下方的交付格式决策。

## 当前工作树和评审范围

基线为 `main@9cdfa8624cd081b343992b6111e68fdccb453430` 的**实际工作树**，分支领先远端跟踪引用 5 个提交。开始时 Git 显示 35 个已修改跟踪文件及 10 个未跟踪条目。三路 code-simplifier 分别负责后端、前端、部署与脚本，主审负责采集端、relay、Dify、SQL、跨目录依赖与统一计数。清单按当前字节计算，包含已有修改。

| 范围 | 源码及可执行定义文件 | 有效行 | 超过 150 行 | 最大文件（有效行） |
|---|---:|---:|---:|---|
| server | 68 | 16,908 | 39 | negotiation/store.py（1,063） |
| web | 52 | 9,395 | 16 | Quote.vue（1,389） |
| deploy（含外部参考源码） | 60 | 9,379 | 20 | 外部 app.py（903），自有 manager.py（640） |
| relay | 14 | 2,390 | 9 | protocol.py（301） |
| scripts | 14 | 1,946 | 5 | process_runner.py（408） |
| dify | 9 | 1,881 | 3 | node_code.py（851） |
| collector | 15 | 1,534 | 2 | bond_dictionary.py（347） |
| sql | 5 | 53 | 0 | 005_qa_history.sql（30） |
| **合计** | **237** | **43,486** | **94** | **48 个超过 300 行，19 个超过 500 行，2 个超过 1,000 行** |

- 237 个文件合计 48,869 个物理行，包括 212 个自有应用、运行或部署文件，19 个构建、测量、验收辅助文件，6 个外部参考实现。另登记 8 个生成物、12 个配置或清单、3 个提示词参考文本，总计 260 项。配置样例只绑定文件身份。测试目录和独立案例文件、依赖、构建缓存、运行数据、邮件、日志和本机凭据均在源码清单之外。测试目录仍是实施期验收输入。
- 源文件全量遍历覆盖 Python 语法树、定义、调用和重复语句，前端脚本、Vue 模板和样式，交付脚本、SQL 及 DSL。还核对了源目录中未被 Git 清单收录的同类代码，排除测试、产物和缓存后额外发现 0 个。159 个 Python 源文件和七份生成 DSL 内的 14 个代码节点均通过静态编译。前端 26 个 SFC 的模板和样式均可解析，130 条相对导入均可定位到文件。人工逐段核读集中在下列业务链、疑似重复和拆分边界；小组件、样式和部分辅助文件覆盖到结构及用途，未逐行人工复核全部源码。
- 本稿计数按含代码的非空物理行。Python 通过语法记号排除纯注释和独立文档字符串，行内有代码仍计一行，业务字符串和提示词计入。前端脚本和 CSS 按解析器剔除注释，Vue 模板剔除 HTML 注释，块标签计入。Shell 和声明式文件按其注释语法计算非空内容。文档字符串和注释均须保留；换行、BOM、提示词空白和字符串字面值属于相应兼容契约时保留。附录给出每个文件的分类、行数和指纹。
- 260 项的 SHA-256 为 `98d56f991d25b4a5f1d548815d62f34978b5c00739f03683ddc5da91dba140a0`。算法为按相对路径排序，将每项的 UTF-8 路径、NUL、原始字节 SHA-256 小写十六进制和换行拼接再求 SHA-256。前端现有构建规则得到的源码哈希为 `3ee93aa004689249fac134a996901d821bed22a17d9eb4f749d983ba469cdebb`，两者覆盖范围不同。

## 核心逻辑从输入到输出

| 业务路径 | 输入 | 处理和不可拆开的操作 | 输出 |
|---|---|---|---|
| 行情与债券资料 | QB 快照及推送、QT FIX、券字典、筛选条件和当前账号 | 解码、按来源去重、管理序列间隙、保存行情；按券与清算方式比较报价，再叠加账号有权查看的内容 | 分页、总数、增量、详情、选券和导出 |
| 询价与谈价 | 券、方向、数量、策略、交易员选择的对手，及当前消息、引用与估值 | 核对账号上下文；直接提交或预览后确认；A 解析事实，服务端校验归属和价格，B 生成对外回复；按状态推进或转人工 | 可追溯的命令、消息、报价、人工接管状态及业务视图 |
| 机构目录、发送与回执 | 已绑定账号、通讯录快照、下行命令、原生事件、回执及附件 | 核对授权与版本；接收账本记录原生操作；重复和超时按原命令查询；事件和回执各自持久化、发布、确认 | 有序通讯录、绑定方可见历史、附件，以及带原生证据的交付状态 |
| 问答与工作台 | 登录身份、提问、已有会话及市场查询 | 按 owner 读取历史，调用工作流、工具并持久化轮次与回执 | 问答历史、当前答复与可继续的状态 |
| 新装、增量与恢复 | 旧基线、目标源码、清单、已安装控制器状态 | 核对来源、组装依赖、选择迁移、记录事务、停服及切换；异常时依任务记录恢复 | 可验证的目标版本、安装或恢复结果；数据库状态单独记录 |

## 可落到代码的发现

| 优先 | 实证 | 建议与等价条件 |
|---|---|---|
| 1 | `server/receiver_ledger.py:570` 的 `ReceiverLedger._db` 和 `server/transports.py:225` 的 `_Store.db`，完整函数体 AST 相同，各 12 有效行。 | 在两端均随 wheel 安装的模块内共用事务实现，保留原方法和装饰器语义。核对 30 秒 timeout、Row、FULL、成功提交、BaseException 回滚和最终关闭。relay 下目录与归档的超时分别为 15 和 20 秒，不一并改写。 |
| 2 | `collector/managed_session.py:10` 和 `server/quote_control.py:144` 的后台 I/O 等待体相同，各 10 有效行。`collector/bond_dictionary.py:272` 对再次取消的处理不同。 | 共用前两处的等待实现，保留原调用入口。用阻塞写入、连续取消两次、晚到异常和连接关闭顺序验证。第三处保留原行为。 |
| 3 | `collector/qb_apollo.py:77,130` 两个 `if True` 包住直接返回的字段映射。`collector/qb_ws.py:16` 的 `struct` 在本模块没有使用。一次自有主代码顶层导入扫描给出 26 个静态候选，其中 `server/schema.py:2` 的两个名字确实供外部使用。 | 首批可去两层恒真缩进并原位保留每条字段注释。删除 import / 变量前核对导出、字符串引用、构建时拼接、调用方及导入副作用。只清能证明无影响的调试输出和空行；超时、审计、运行进度等有消费者的输出继续保留。 |
| 4 | `BondModal.vue:86` 与 `Quote.vue:813` 的标签配色相同。`Quote.vue:863,890` 重复计算选中数。`Quote.vue:985,986` 两个刷新回调相同。Quote、Chat 和 BondModal 还各自保存同一组 5 个可重新询价状态。 | 共用颜色、选中数及允许状态集合，复用相同刷新函数。保留各入口额外条件和独立事件，成功时关闭弹窗的时序仍由成功处理器负责。 |
| 5 | `server/qt_quotes.py:160,165` 两次从规范化 FIX 字段算稳定事件号。`server/upgrade_control.py:412,602` 两次构造相同的升级工作进程命令。 | 各提取一个纯函数。FIX 入账与随后查看当前值维持两次观察。首次启动失败可记 unknown，恢复未启动记 pending，两种错误处理保持原样。 |
| 6 | `deploy/build_incremental.py:170,178,188` 三处重建同一组已安装文件哈希映射，多个迁移标志可以同时成立。 | 先按原顺序验证每类迁移，再在需要时生成一次映射。逐一核对各单标志、组合、缺失 helper、错误码和序列化后的 capsule；保留键顺序有意义的输出。 |
| 7 | `dify/negotiation_v22/public-tools.openapi.yml` 的 4 个操作有不同请求，4 份响应定义结构完全相同，每份占 33 行，重复的三份合计 99 行。 | 优先共用响应定义或在源端定义一次并展开为发布物。若采用 OpenAPI 的内部引用，须确认目标导入器支持，展开比较全部 4 个操作、字段、枚举和说明。静态量能确认有 99 行重复内容，净节省要扣除引用或生成逻辑。 |
| 8 | `web/src/pages/Quote.vue` 有 1,389 有效行，同一页面拥有历史翻页、增量、权限切换、选券及导出。`RfqAssignModal.vue` 有 745 行，直接发送校验 command_id / peer_id，预览确认校验 batch_id，两路对 expired 和混合回执的原有分类有差别。 | 先移纯游标、行身份与表格显示，然后拆持有订阅或请求的代码。每个异步任务保留原取消及过期响应检查。询价抽出草稿、选人和回执显示，保留两个提交协议。 |
| 9 | `server/negotiation/http.py:20` 一个 router 工厂内注册 58 个 HTTP 路由；`store.py:420,944` 与 `engine.py:828` 分别承载收件、分析提交和决策。`store.py:556` 可先持久化手工暂停，再拒绝正文。 | 路由按读接口、发送、行情和导出拆。存储按读取投影、消息摄取、分析租约、提交分组；同一次事务通过传入现有 tx 维持，原本分开的事务继续分开。账号锁排序、锁后核对、未知回执和人工接管优先写入差分基线。 |
| 10 | `relay/collector_bridge.py:100` 按 reset、cancel、query、command 排序，并在副作用前重复检查可用性。`relay/institution_directory.py:92` 区分机构级快照与账号快照的版本推进。`server/receiver_ledger.py:1068` 在锁前、锁后查看回执。 | 按命令种类和数据职责抽处理函数，保留排序、授权复核、先落账再确认、回执证据及重试资格。旧账号的迟到响应、重复收件、断连后的未知结果和切号期间撤权要单独测。 |
| 11 | `dify/negotiation_v22/node_code.py` 有 851 有效行；`prompts.py:98` 的选择函数本身有 268 有效行。`build.py:15` 起读取特定文件、按原文删除 import 并拼接代码，随后以 `inspect.getsource` 单独抽取函数。 | 源端按上下文投影、引用、A/B 校验、有限修复拆分；建立明确的节点源码及依赖清单，同时覆盖仓库与离线 app 布局。逐场景比对选择出的提示词字节、上下文 JSON、错误路径及公共数字槽位。 |
| 12 | `deploy/control_contract.py:6` 的三个自举文件逐字节比较，两个超过行限。`scripts/build_collector_runtime.py:19,48` 显式枚举 wheel 文件和 Python 包。`scripts/build_verified_update.py:91` 从参考包复制再覆盖；重命名后旧模块可能仍留在目标包。 | 分别核对新目录、wheel 已安装导入、离线目录和增量包目标成员。旧文件去留写进预期清单。若支持基线需要同时补物理索引，build_incremental.py:45 会比较 schema 生成器的 AST，重排代码也可能阻断旧基线；应逐基线验证。现有控制器字节契约及外部 SHA 需要单独裁决。 |

## 目录与公共代码如何调整

保留现有业务入口，内部以使用者和副作用归属划分。前端保留页面路由与 `api.ts` 的原导出，行情的游标、视口和传输按职责置于行情目录，询价的草稿、选人和回执归询价目录。后端保留 `server.app:create_app`、现有 schema 出口和关键类的公开方法，纯计算移至对应领域，写操作由原事务所有者编排。采集端 wheel 两侧共用的基础实现放在它实际包含的包内。Dify 的公共 Python 放在节点生成器能够收集到的位置。部署文件先保留旧入口与装载方式，再决定内部拆分目录。

当出现两个真实调用者、输入输出相同、错误和副作用相同，才提取公共方法。优先使用已有领域函数和标准库。无副作用的过滤、映射可换成推导式，简单二选一可用条件表达式。循环中有写库、确认、解锁、重试或来源选择时，保留显式顺序。全项目不设兜底的 utils.py。

## 实施批次与验收

| 批次 | 获批后实施内容 | 通过条件 |
|---|---|---|
| 0，基线 | 将**当前工作树含未提交文件**复制到独立工作位置，绑定源码及测试清单。先运行现有基线，由独立验收方补齐本次改动可能漏检的反例。 | 保存原始失败和未验证项；旧、新实现使用同一输入、时钟、账号上下文、旧数据和接口替身。验收清单同时覆盖已跟踪与新增模块，单用 HEAD 或 tracked-only 哈希不足。 |
| 1，可证明的重复 | 事务管理、行情 I/O 等待、恒真包裹、前端配色与选中数、确认同语义的导入；去重 FIX 事件号和升级命令构造。按共同调用者逐项落地。 | 输出、异常、回调次数和顺序逐项一致，过期、取消及回滚用独立反例验证。报告每一组的净行数。 |
| 2，读取与显示 | 拆纯行情计算和筛选、债券工具、前端 API 转换、视图和设置面板。把 SQL 与内存筛选共享的标签和区间集中定义；保留数据库执行筛选及计数位置。 | 逐字段对比响应、空值、Decimal 精度、警告顺序、两种旧新响应、游标边界、清算差异、权限隔离。验证桌面和窄屏、弹窗焦点与滚动。 |
| 3，行情和通讯录 | 行情 Worker、分页补头、视口；FIX 帧与会话、字典后台任务、机构目录和附件。核对原订阅生命周期、并发及磁盘写入。 | 同一输入比较状态序列；覆盖序列缺口、重连、陈旧作用域、同排序值跨页、多账户私有价、空目录和乱序发布、切号／重复取消。 |
| 4，询价、传输和 Dify | 先迁只读投影和协议解析，再拆直接发送、预览确认、账本与协商引擎；同步更新 wheel 与节点源码的收集方式。 | 对同一命令、数据库前后状态、原生调用次数及顺序做差分。覆盖重复提交、UNKNOWN、迟到回执、重启、暂停、交人工和权限变化。Dify 比对节点、提示词及模型输出校验，用隔离固定返回证明代码行为；真实模型的结果单独记录。 |
| 5，部署与交付 | 拆管理器、构建选择、升级控制、迁移与恢复。按批准的行数口径复核 87 个整理候选，核对支持的独立入口和后述例外。 | 全量与最小发行清单、独立 wheel 导入、旧版本升级/回滚、单文件 capsule、控制 venv 与 ARM 自举分别验收。故障注入覆盖 DDL 结果未知、停服、切换和恢复；仅在隔离环境执行。 |

每一批都要复验改动的正常入口。受影响的后端和前端全量分别纳入仓库既有 Python 回归、web 的 `npm test` 及 `npm run build`（含 vue-tsc），再执行隔离浏览器验收。量化同时给出**净减少行数、超限文件数、新增模块数**，把纯搬移与真正删除的重复分开。注释清点与迁移对应，保留已有难例，不用删除断言换取通过。源码、可执行包、现场实际业务三种证据分别记录。执行真实账号外发、现场升级或发布仍须对应授权。

## 行数及交付格式的裁决

1. 自有手写源码以约 150 有效行为参考，复杂核心可保留 200–300 有效行。将清单内 87 个常规超限文件用作评审候选；按真实重复、风险和可读性决定修改顺序。各批报告净行数，以及注释解释了哪些约束。
2. 保留现有控制器的字节兼容，允许 `deploy/common.py`（基线 216 行）和 `deploy/mount_xunjia.py`（210 行）超限。
3. 外部采集端的 5 个文件交上游处理。当前固定提交为 `ae19b9d6d7df20c4c1bea44dba1a6ecf52a68750`，下游凭新提交、依赖清单及回归证据同步。
4. 生成的 Dify YAML、单文件升级引导等交付物不计入文件行数目标。仍检查单文件可运行性及基线兼容。

下方为实施前的评审清单，哈希和行数均属于该基线。

## 逐文件清单

下面 260 项与上方清单指纹对应。超限项写明建议先切开的职责，后续再用行数与行为门检查。表中 SHA 仅展示前 12 位。生成物和辅助配置另列物理行，便于和需维护的代码量区分。

<details><summary>server（68 项）</summary>

| 文件 | 类别 | 有效行 | 物理行 | SHA-256 前缀 | 处理建议 |
|---|---|---:|---:|---|---|
| [server/__init__.py](../server/__init__.py) | 自有源码／定义 | 0 | 1 | `511397f2dd42` | 已在行限内，按调用关系共同验证。 |
| [server/app.py](../server/app.py) | 自有源码／定义 | 293 | 301 | `3938b5c0e825` | 先移出只读路由注册，再梳理生命周期与后台调度，保留工厂及初始化顺序。 |
| [server/auth.py](../server/auth.py) | 自有源码／定义 | 99 | 117 | `409cdc9a101d` | 已在行限内，按调用关系共同验证。 |
| [server/bond_tools.py](../server/bond_tools.py) | 自有源码／定义 | 683 | 728 | `3e1ed61e38d6` | 分公开查券、发行人、相似券与计算；先移收益率价差，随后移出求根和条款转换。 |
| [server/channel_readiness.py](../server/channel_readiness.py) | 自有源码／定义 | 41 | 44 | `daced14758b4` | 已在行限内，按调用关系共同验证。 |
| [server/db.py](../server/db.py) | 自有源码／定义 | 93 | 110 | `c4b7faf4f5a5` | 已在行限内，按调用关系共同验证。 |
| [server/diagnostics.py](../server/diagnostics.py) | 自有源码／定义 | 29 | 34 | `0a3e61c5c9ee` | 已在行限内，按调用关系共同验证。 |
| [server/dify_settings.py](../server/dify_settings.py) | 自有源码／定义 | 98 | 108 | `afcf984c989f` | 已在行限内，按调用关系共同验证。 |
| [server/domain.py](../server/domain.py) | 自有源码／定义 | 24 | 29 | `525e8c536e3f` | 已在行限内，按调用关系共同验证。 |
| [server/download_retention.py](../server/download_retention.py) | 自有源码／定义 | 168 | 196 | `24f90248723a` | 拆候选发现、归属检查和有界清理；保护日志与当前引用。 |
| [server/file_gateway_transport.py](../server/file_gateway_transport.py) | 自有源码／定义 | 226 | 265 | `93cfeab2c0d2` | 拆输入暂存／收取、发布及结果分类，继续区分明确拒绝和不确定提交。 |
| [server/fresh_state.py](../server/fresh_state.py) | 自有源码／定义 | 44 | 57 | `8348f113a73c` | 已在行限内，按调用关系共同验证。 |
| [server/health.py](../server/health.py) | 自有源码／定义 | 117 | 120 | `84a80159ed35` | 已在行限内，按调用关系共同验证。 |
| [server/institution_http.py](../server/institution_http.py) | 自有源码／定义 | 47 | 49 | `3255085128ef` | 已在行限内，按调用关系共同验证。 |
| [server/institution_runtime.py](../server/institution_runtime.py) | 自有源码／定义 | 379 | 426 | `237f0a3d6b00` | 拆账号适配器生命周期、目录刷新和机构配置保存，核对换号及配置复用。 |
| [server/institution_selection.py](../server/institution_selection.py) | 自有源码／定义 | 191 | 209 | `b5e9009398bf` | 拆目录投影、选中账号与在线检查、附件读取，保持账号维度。 |
| [server/institution_settings.py](../server/institution_settings.py) | 自有源码／定义 | 28 | 34 | `72606c983d03` | 已在行限内，按调用关系共同验证。 |
| [server/institution_transition.py](../server/institution_transition.py) | 自有源码／定义 | 104 | 122 | `7292c7dfe47f` | 已在行限内，按调用关系共同验证。 |
| [server/institution_transport.py](../server/institution_transport.py) | 自有源码／定义 | 279 | 318 | `28872c7270c5` | 拆机构配置与适配器创建、回执和重试，保留凭据、最后尝试时间和重试资格。 |
| [server/manage.py](../server/manage.py) | 自有源码／定义 | 23 | 28 | `cb1f56381db9` | 已在行限内，按调用关系共同验证。 |
| [server/market.py](../server/market.py) | 自有源码／定义 | 281 | 322 | `c3a6785c762c` | 拆筛选规范、本人意向投影和行情查询编排，保留原公共接口。 |
| [server/market_cache.py](../server/market_cache.py) | 自有源码／定义 | 499 | 654 | `39d16e7872d6` | 拆缓存建库、SQL 条件、分页计数、按清算投影；同一快照内取页和总数。 |
| [server/negotiation/__init__.py](../server/negotiation/__init__.py) | 自有源码／定义 | 0 | 1 | `18ba92a364cf` | 已在行限内，按调用关系共同验证。 |
| [server/negotiation/application_store.py](../server/negotiation/application_store.py) | 自有源码／定义 | 187 | 196 | `9fc384d02811` | 拆分组和成员读取投影、原文分页及账号绑定写入。 |
| [server/negotiation/chatflow.py](../server/negotiation/chatflow.py) | 自有源码／定义 | 259 | 276 | `7f1411bd0c3b` | 拆模型 HTTP 调用、受限响应解码和重试分类，保留错误来源和时间预算。 |
| [server/negotiation/commands.py](../server/negotiation/commands.py) | 自有源码／定义 | 658 | 711 | `d469f9819036` | 分开提议、领取、原生回执、人工裁决；先移纯条件和证据投影，再动写事务。 |
| [server/negotiation/engine.py](../server/negotiation/engine.py) | 自有源码／定义 | 928 | 1009 | `43ec14d91839` | 分分析上下文、A 输出规范化、B 回复校验及成员决策；两类修复入口独立。 |
| [server/negotiation/facts.py](../server/negotiation/facts.py) | 自有源码／定义 | 126 | 150 | `f998fd0f3e80` | 已在行限内，按调用关系共同验证。 |
| [server/negotiation/http.py](../server/negotiation/http.py) | 自有源码／定义 | 491 | 501 | `931617f6f482` | 按行情与工具、表格导出、发送和 SSE 提取路由组，保持注册和认证顺序。 |
| [server/negotiation/prices.py](../server/negotiation/prices.py) | 自有源码／定义 | 159 | 206 | `a74d74c6815c` | 分收益率及净价类型、比较和单位换算，保持 Decimal 精度和旧输入。 |
| [server/negotiation/reference.py](../server/negotiation/reference.py) | 自有源码／定义 | 86 | 90 | `be88abfea38d` | 已在行限内，按调用关系共同验证。 |
| [server/negotiation/reply_render.py](../server/negotiation/reply_render.py) | 自有源码／定义 | 518 | 566 | `c0051c5c5cc5` | 拆公开事实、数量来源、转人工和回复渲染；共同验证嵌入 Dify 的源码。 |
| [server/negotiation/runtime.py](../server/negotiation/runtime.py) | 自有源码／定义 | 267 | 280 | `1ea3346807f5` | 按 Inbox 收件和 Dispatcher 下行拆开；记录接收及重试时点。 |
| [server/negotiation/schema.py](../server/negotiation/schema.py) | 自有源码／定义 | 166 | 181 | `494455479d84` | 分按领域维护的建表定义、索引迁移；保持 statements 的顺序并校验 SQL 导出和升级基线。 |
| [server/negotiation/service.py](../server/negotiation/service.py) | 自有源码／定义 | 414 | 448 | `58cde5566010` | 分预览、确认、直接发送及估值输入；保留请求身份、写入时点与原错误。 |
| [server/negotiation/settings.py](../server/negotiation/settings.py) | 自有源码／定义 | 37 | 47 | `fe7689b2fbbb` | 已在行限内，按调用关系共同验证。 |
| [server/negotiation/slots.py](../server/negotiation/slots.py) | 自有源码／定义 | 204 | 250 | `9ea42848e9cf` | 分文字区间提取和槽位候选归属；与 Dify 源码装配同步验证。 |
| [server/negotiation/store.py](../server/negotiation/store.py) | 自有源码／定义 | 1063 | 1154 | `ef0a47872795` | 分读模型、消息摄取、分析领取与提交；外层保留所有者锁和事务控制。 |
| [server/negotiation/text_roles.py](../server/negotiation/text_roles.py) | 自有源码／定义 | 82 | 114 | `431e382a2918` | 已在行限内，按调用关系共同验证。 |
| [server/negotiation/trace.py](../server/negotiation/trace.py) | 自有源码／定义 | 130 | 143 | `83d8abf8c132` | 已在行限内，按调用关系共同验证。 |
| [server/negotiation/validation.py](../server/negotiation/validation.py) | 自有源码／定义 | 367 | 440 | `ad1ee21f9770` | 分观察归属、证据和经济量校验与公开文本；逐字段比对拒绝原因。 |
| [server/qa_history.py](../server/qa_history.py) | 自有源码／定义 | 179 | 205 | `d1e1bf913d1a` | 分历史仓储和答复回执领取／恢复，保留历史读取与重复提交行为。 |
| [server/qa_routes.py](../server/qa_routes.py) | 自有源码／定义 | 172 | 196 | `5e03f68b2c74` | 分会话路由、工作流查询和答复；保留兼容答复路径与权限。 |
| [server/qa_workflow.py](../server/qa_workflow.py) | 自有源码／定义 | 354 | 399 | `7426ab771862` | 拆工作流配置、市场读取、答复渲染与存取，保留空结果和错误显示。 |
| [server/qb_source.py](../server/qb_source.py) | 自有源码／定义 | 534 | 633 | `f6f7bb95b42c` | 分读取行情、分页及补放、单券详情与来源合并；核对时间窗和旧字段。 |
| [server/qt_control.py](../server/qt_control.py) | 自有源码／定义 | 244 | 269 | `968f2ae3ca49` | 分配置管理、FIX 会话监督与只读路由，保留启动、停止和超时状态。 |
| [server/qt_credentials.py](../server/qt_credentials.py) | 自有源码／定义 | 141 | 165 | `68dd61b96e92` | 已在行限内，按调用关系共同验证。 |
| [server/qt_market.py](../server/qt_market.py) | 自有源码／定义 | 106 | 131 | `5754af97c37e` | 已在行限内，按调用关系共同验证。 |
| [server/qt_quotes.py](../server/qt_quotes.py) | 自有源码／定义 | 307 | 345 | `fdedb4889de3` | 先共用 FIX 事件号；再分字段规范、入账与账号投影，保留幂等和读写时点。 |
| [server/quote_channel.py](../server/quote_channel.py) | 自有源码／定义 | 25 | 38 | `34e706c5cb10` | 已在行限内，按调用关系共同验证。 |
| [server/quote_control.py](../server/quote_control.py) | 自有源码／定义 | 522 | 536 | `5cd4dbeabf8c` | 分行情配置、I/O 生命周期、采集监督、数据库检查及路由，核对连续取消。 |
| [server/quote_credentials.py](../server/quote_credentials.py) | 自有源码／定义 | 318 | 364 | `d2fa416727fc` | 分凭据合并、配置锁与事务日志恢复、停止意图；绑定文件权限和旧配置。 |
| [server/quote_deployment.py](../server/quote_deployment.py) | 自有源码／定义 | 48 | 59 | `6867028487e4` | 已在行限内，按调用关系共同验证。 |
| [server/quote_probe.py](../server/quote_probe.py) | 自有源码／定义 | 154 | 183 | `8ac3748506bb` | 从探测编排移出纯包解码／订阅构造，保留超时和认证判定。 |
| [server/quote_runtime.py](../server/quote_runtime.py) | 自有源码／定义 | 205 | 245 | `2bcd02556098` | 拆行情查询、估值投影与 WS 发布，核对 broker 筛选和增量到达顺序。 |
| [server/receiver_ledger.py](../server/receiver_ledger.py) | 自有源码／定义 | 994 | 1137 | `4512641e9c02` | 先去重连接管理，分副本与媒体留存、原生执行、重置与对账；不移动锁内外观察。 |
| [server/reference_data.py](../server/reference_data.py) | 自有源码／定义 | 30 | 50 | `efe14b803982` | 已在行限内，按调用关系共同验证。 |
| [server/retained_archive.py](../server/retained_archive.py) | 自有源码／定义 | 144 | 165 | `fa34599e7b98` | 已在行限内，按调用关系共同验证。 |
| [server/retained_directory.py](../server/retained_directory.py) | 自有源码／定义 | 163 | 181 | `6d15bdfad95d` | 拆旧目录排序恢复、推进判定、存档与错误保存；保留当前未提交修改。 |
| [server/schema.py](../server/schema.py) | 自有源码／定义 | 1 | 2 | `2952590de5fd` | 保留 TABLES 和 statements 的导出；部署和 SQL 导出均通过此处导入。 |
| [server/session_reset.py](../server/session_reset.py) | 自有源码／定义 | 214 | 234 | `dc91f49c84ef` | 分请求创建、收取确认与待处理重试，保留重置确认和未知状态的所有权。 |
| [server/transports.py](../server/transports.py) | 自有源码／定义 | 724 | 813 | `ce5dc6eeb3f8` | 分副本存储、媒体还原、发布和确认，保留既有导入及采集端 wheel 成员。 |
| [server/upgrade_automation.py](../server/upgrade_automation.py) | 自有源码／定义 | 100 | 115 | `b3db3cb509f5` | 已在行限内，按调用关系共同验证。 |
| [server/upgrade_barrier.py](../server/upgrade_barrier.py) | 自有源码／定义 | 41 | 47 | `d370a467e10a` | 已在行限内，按调用关系共同验证。 |
| [server/upgrade_control.py](../server/upgrade_control.py) | 自有源码／定义 | 669 | 735 | `957afd07f7bf` | 先合并启动参数，然后分提交、状态、恢复与 HTTP 注册；保留两处不同失败语义。 |
| [server/upgrade_diagnostics.py](../server/upgrade_diagnostics.py) | 自有源码／定义 | 341 | 385 | `aa717000dd38` | 拆日志读取、脱敏、元数据提取与诊断展示，原样比对脱敏输出。 |
| [server/upgrade_retention.py](../server/upgrade_retention.py) | 自有源码／定义 | 244 | 272 | `8ed87c326276` | 拆引用发现、归属识别、清理计划与执行，验证当前和恢复中版本都受保护。 |
| [server/wechat_capture_transport.py](../server/wechat_capture_transport.py) | 自有源码／定义 | 46 | 58 | `fed2608c1ac3` | 已在行限内，按调用关系共同验证。 |

</details>

<details><summary>web（54 项）</summary>

| 文件 | 类别 | 有效行 | 物理行 | SHA-256 前缀 | 处理建议 |
|---|---|---:|---:|---|---|
| [web/build-source.mjs](../web/build-source.mjs) | 自有源码／定义 | 39 | 41 | `06f70f33cf33` | 与 Python 侧保持同一源码路径、排序和摘要规则。 |
| [web/index.html](../web/index.html) | 自有源码／定义 | 13 | 14 | `9639fdb77cf0` | 已在行限内，按调用关系共同验证。 |
| [web/package.json](../web/package.json) | 配置／清单 | — | 28 | `f23b3955cbe1` | 保持格式与引用契约。 |
| [web/src/App.vue](../web/src/App.vue) | 自有源码／定义 | 162 | 185 | `b827389dc6ec` | 拆门户登录和布局外壳，保留凭据消费时机、根路径及子路径。 |
| [web/src/api.ts](../web/src/api.ts) | 自有源码／定义 | 766 | 826 | `f26949e347f7` | 保留 api 及原类型导出；分行情、询价、监控、设置、问答和数据转换。 |
| [web/src/components/BondModal.vue](../web/src/components/BondModal.vue) | 自有源码／定义 | 371 | 402 | `de0d1ab8d746` | 先共享配色，再按行情详情、业务状态与历史图拆显示区。 |
| [web/src/components/Chart.vue](../web/src/components/Chart.vue) | 自有源码／定义 | 151 | 172 | `b370cd573df7` | 先去重坐标或显示转换，仍超限时移出纯计算，核对单点和空序列。 |
| [web/src/components/CollectorAccountSettings.vue](../web/src/components/CollectorAccountSettings.vue) | 自有源码／定义 | 218 | 221 | `666348e71b39` | 拆账号目录显示与选择／绑定提交，保留绑定前后的上下文核对。 |
| [web/src/components/CollectorHistory.vue](../web/src/components/CollectorHistory.vue) | 自有源码／定义 | 86 | 86 | `10f748c7178a` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/DifyFlowSettings.vue](../web/src/components/DifyFlowSettings.vue) | 自有源码／定义 | 49 | 49 | `e68722035887` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/FileTransferFiles.vue](../web/src/components/FileTransferFiles.vue) | 自有源码／定义 | 69 | 72 | `8c3e667c0320` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/ImLinkBar.vue](../web/src/components/ImLinkBar.vue) | 自有源码／定义 | 137 | 146 | `6884cc070671` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/InnodealingSettings.vue](../web/src/components/InnodealingSettings.vue) | 自有源码／定义 | 139 | 139 | `67a33f48c2e2` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/LoginGate.vue](../web/src/components/LoginGate.vue) | 自有源码／定义 | 74 | 77 | `9cd3f2354b78` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/MqSettings.vue](../web/src/components/MqSettings.vue) | 自有源码／定义 | 116 | 120 | `769d7ac8a5cd` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/OrgTree.vue](../web/src/components/OrgTree.vue) | 自有源码／定义 | 72 | 78 | `1b0dd3a1e533` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/PipelineStats.vue](../web/src/components/PipelineStats.vue) | 自有源码／定义 | 85 | 102 | `56ff9b5712d2` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/QTradeSettings.vue](../web/src/components/QTradeSettings.vue) | 自有源码／定义 | 132 | 132 | `c291b71df0f0` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/QaWorkflowSettings.vue](../web/src/components/QaWorkflowSettings.vue) | 自有源码／定义 | 63 | 66 | `bb09edec8aff` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/QtQuoteTable.vue](../web/src/components/QtQuoteTable.vue) | 自有源码／定义 | 54 | 56 | `7c71a07b71bd` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/ReconcileModal.vue](../web/src/components/ReconcileModal.vue) | 自有源码／定义 | 107 | 107 | `e2f6d74c4b1e` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/RfqAssignModal.vue](../web/src/components/RfqAssignModal.vue) | 自有源码／定义 | 745 | 779 | `3ef955e117e6` | 拆草稿、通讯录选人、预览、直接提交、确认、回执展示；分开校验及重试编号。 |
| [web/src/components/SessionResetSettings.vue](../web/src/components/SessionResetSettings.vue) | 自有源码／定义 | 179 | 182 | `f30c3e908ba1` | 拆重置请求、进度展示与轮询生命周期，保留切号后丢弃旧响应。 |
| [web/src/components/StrategyModal.vue](../web/src/components/StrategyModal.vue) | 自有源码／定义 | 119 | 135 | `fcdcd2ac918c` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/TraceModal.vue](../web/src/components/TraceModal.vue) | 自有源码／定义 | 121 | 130 | `83fa186ab880` | 已在行限内，按调用关系共同验证。 |
| [web/src/components/UpgradeSyncSettings.vue](../web/src/components/UpgradeSyncSettings.vue) | 自有源码／定义 | 321 | 326 | `28fa84a8c0f6` | 拆升级状态、提交／恢复、同步与轮询；先查已有任务再决定是否可重试。 |
| [web/src/lib/appBase.ts](../web/src/lib/appBase.ts) | 自有源码／定义 | 9 | 12 | `8171a412ed7f` | 拆页面后检查根路径和 /xunjia/ 的 HTTP、WS 和静态资源地址。 |
| [web/src/lib/buildVersion.ts](../web/src/lib/buildVersion.ts) | 自有源码／定义 | 77 | 82 | `cd35e8020153` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/channelContext.ts](../web/src/lib/channelContext.ts) | 自有源码／定义 | 3 | 4 | `f4f8dd973511` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/http.ts](../web/src/lib/http.ts) | 自有源码／定义 | 52 | 53 | `8447ae0e02b8` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/imLink.ts](../web/src/lib/imLink.ts) | 自有源码／定义 | 297 | 324 | `30973083ad46` | 拆通讯录排序投影、当期绑定和异步加载／重试；保持跨部门成员及窗口世代。 |
| [web/src/lib/md5.ts](../web/src/lib/md5.ts) | 自有源码／定义 | 134 | 150 | `cc58e60cf7be` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/monitorBonds.ts](../web/src/lib/monitorBonds.ts) | 自有源码／定义 | 19 | 25 | `8add02072ac1` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/negotiation.ts](../web/src/lib/negotiation.ts) | 自有源码／定义 | 8 | 8 | `7b13d5b3bebd` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/quoteClient.ts](../web/src/lib/quoteClient.ts) | 自有源码／定义 | 388 | 537 | `53e0bbc4d8c0` | 分端口适配、握手、降级和调度；Worker、SharedWorker 与主线程三条路径同测。 |
| [web/src/lib/quoteCore.ts](../web/src/lib/quoteCore.ts) | 自有源码／定义 | 393 | 525 | `35d7b1de071b` | 分静态缓存、端口订阅计数、WS 接收与增量分派，保留微任务交付顺序。 |
| [web/src/lib/quoteFilter.ts](../web/src/lib/quoteFilter.ts) | 自有源码／定义 | 218 | 257 | `98fbec963031` | 分筛选状态、协议投影和本地行筛选，与服务端比对相同选择范围。 |
| [web/src/lib/quoteTypes.ts](../web/src/lib/quoteTypes.ts) | 自有源码／定义 | 107 | 163 | `9e4aef7ec304` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/quoteWorker.ts](../web/src/lib/quoteWorker.ts) | 自有源码／定义 | 25 | 48 | `465c89fa05a9` | 覆盖 SharedWorker、Worker 和主线程回退，以及静态打包入口。 |
| [web/src/lib/requestId.ts](../web/src/lib/requestId.ts) | 自有源码／定义 | 12 | 13 | `07847b43b708` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/rfqAssign.ts](../web/src/lib/rfqAssign.ts) | 自有源码／定义 | 121 | 134 | `54457f29b226` | 可承接前端共享的询价规则，保留各提交入口额外条件。 |
| [web/src/lib/sso.ts](../web/src/lib/sso.ts) | 自有源码／定义 | 30 | 34 | `6541cac1aa3b` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/types.ts](../web/src/lib/types.ts) | 自有源码／定义 | 136 | 144 | `1b9c2b236d8e` | 已在行限内，按调用关系共同验证。 |
| [web/src/lib/useModal.ts](../web/src/lib/useModal.ts) | 自有源码／定义 | 21 | 28 | `276e5d06a294` | 已在行限内，按调用关系共同验证。 |
| [web/src/main.ts](../web/src/main.ts) | 自有源码／定义 | 9 | 11 | `f7ba42dc440f` | 已在行限内，按调用关系共同验证。 |
| [web/src/pages/Chat.vue](../web/src/pages/Chat.vue) | 自有源码／定义 | 336 | 355 | `c39169f2243d` | 拆问答历史、消息显示和请求恢复，保持不同会话和未决请求隔离。 |
| [web/src/pages/Link.vue](../web/src/pages/Link.vue) | 自有源码／定义 | 180 | 185 | `e19d089d26ca` | 拆连接配置显示与保存／测试交互，核对各设置子面板及原路径。 |
| [web/src/pages/Monitor.vue](../web/src/pages/Monitor.vue) | 自有源码／定义 | 835 | 907 | `df9a58595a39` | 拆询价列表、消息区、人工操作和刷新；保留原文与分析到达顺序及未决发送保护。 |
| [web/src/pages/Quote.vue](../web/src/pages/Quote.vue) | 自有源码／定义 | 1389 | 1564 | `f24e07e67ff7` | 先分游标、选中和身份计算，再拆表格、视口、增量协调和询价入口。 |
| [web/src/router.ts](../web/src/router.ts) | 自有源码／定义 | 15 | 16 | `25effd8a2534` | 已在行限内，按调用关系共同验证。 |
| [web/src/styles.css](../web/src/styles.css) | 自有源码／定义 | 105 | 135 | `468e17fe0faa` | 已在行限内，按调用关系共同验证。 |
| [web/src/theme.ts](../web/src/theme.ts) | 自有源码／定义 | 51 | 58 | `b1efe15b46f4` | 已在行限内，按调用关系共同验证。 |
| [web/tsconfig.json](../web/tsconfig.json) | 配置／清单 | — | 18 | `749455ae77a1` | 保持格式与引用契约。 |
| [web/vite.config.ts](../web/vite.config.ts) | 自有源码／定义 | 37 | 43 | `327b285855aa` | 已在行限内，按调用关系共同验证。 |

</details>

<details><summary>collector（15 项）</summary>

| 文件 | 类别 | 有效行 | 物理行 | SHA-256 前缀 | 处理建议 |
|---|---|---:|---:|---|---|
| [collector/__init__.py](../collector/__init__.py) | 自有源码／定义 | 0 | 0 | `e3b0c44298fc` | 已在行限内，按调用关系共同验证。 |
| [collector/bond_dictionary.py](../collector/bond_dictionary.py) | 自有源码／定义 | 347 | 392 | `3905090fe2db` | 拆行情源与本地字典适配、规范化、后台队列和补录，保留 worker 的关闭顺序。 |
| [collector/managed_session.py](../collector/managed_session.py) | 自有源码／定义 | 105 | 107 | `1ca32671d64f` | 与 QuoteControl 共用可承受连续取消的等待逻辑，核对写库与关闭顺序。 |
| [collector/market_snapshot.py](../collector/market_snapshot.py) | 自有源码／定义 | 34 | 38 | `b3a5bc0b5e75` | 已在行限内，按调用关系共同验证。 |
| [collector/migrate_quote_truth.sql](../collector/migrate_quote_truth.sql) | 自有源码／定义 | 3 | 8 | `e76cc4770cc2` | 已在行限内，按调用关系共同验证。 |
| [collector/pb_raw.py](../collector/pb_raw.py) | 自有源码／定义 | 80 | 109 | `11f533dd1ed1` | 已在行限内，按调用关系共同验证。 |
| [collector/qb_apollo.py](../collector/qb_apollo.py) | 自有源码／定义 | 114 | 154 | `fafd8094c9ba` | 去掉两处恒真嵌套，保留字段解释注释和既有映射。 |
| [collector/qb_gateway.py](../collector/qb_gateway.py) | 自有源码／定义 | 59 | 88 | `421d74ea56bf` | 已在行限内，按调用关系共同验证。 |
| [collector/qb_login.py](../collector/qb_login.py) | 自有源码／定义 | 75 | 97 | `88692e8826ea` | 已在行限内，按调用关系共同验证。 |
| ~~collector/qb_run.py~~ | 已删除 | — | — | — | 2026-11-30 删除：托管采集会话 `collector/managed_session.py` 取代独立入口，不再随包分发。 |
| [collector/qb_sign.py](../collector/qb_sign.py) | 自有源码／定义 | 16 | 30 | `7787544eb5a5` | 已在行限内，按调用关系共同验证。 |
| [collector/qb_ws.py](../collector/qb_ws.py) | 自有源码／定义 | 92 | 130 | `535104e1b6d6` | 核查未用导入 struct；保留两类帧的不同解码行为。 |
| [collector/qtrade_fix.py](../collector/qtrade_fix.py) | 自有源码／定义 | 332 | 371 | `32e46d22b52e` | 拆帧编解码、序列缺口处理和会话循环，核对重发、GapFill 及只读会话限制。 |
| [collector/schema_qb_live.sql](../collector/schema_qb_live.sql) | 自有源码／定义 | 86 | 95 | `e11297c43cf7` | 已在行限内，按调用关系共同验证。 |
| [collector/store.py](../collector/store.py) | 自有源码／定义 | 72 | 82 | `61af26752468` | 已在行限内，按调用关系共同验证。 |

</details>

<details><summary>relay（14 项）</summary>

| 文件 | 类别 | 有效行 | 物理行 | SHA-256 前缀 | 处理建议 |
|---|---|---:|---:|---|---|
| [relay/__init__.py](../relay/__init__.py) | 自有源码／定义 | 0 | 0 | `e3b0c44298fc` | 已在行限内，按调用关系共同验证。 |
| [relay/collector_bridge.py](../relay/collector_bridge.py) | 自有源码／定义 | 263 | 305 | `ff7ecc54802b` | 拆命令分派、回执发布和事件发布，保留每次就绪复检和落账顺序。 |
| [relay/dify_stage_bridge.py](../relay/dify_stage_bridge.py) | 自有源码／定义 | 211 | 247 | `fb43b435e7a2` | 分开模型选择、工作流入参与有截止时间的上游调用。 |
| [relay/file_gateway.py](../relay/file_gateway.py) | 自有源码／定义 | 253 | 271 | `132caed9b531` | 分开凭据解析、请求与响应分类、文件上传下载，保留网络结果不确定性。 |
| [relay/file_gateway_connection.py](../relay/file_gateway_connection.py) | 自有源码／定义 | 103 | 131 | `29933a07e005` | 已在行限内，按调用关系共同验证。 |
| [relay/gateway_paths.py](../relay/gateway_paths.py) | 自有源码／定义 | 42 | 50 | `51c3cec786f9` | 已在行限内，按调用关系共同验证。 |
| [relay/institution_archive.py](../relay/institution_archive.py) | 自有源码／定义 | 195 | 211 | `2436489949cb` | 拆历史页及原生媒体引用、分块组装和留存清理，保留校验和与原子替换。 |
| [relay/institution_codec.py](../relay/institution_codec.py) | 自有源码／定义 | 37 | 50 | `7aae147ca304` | 已在行限内，按调用关系共同验证。 |
| [relay/institution_directory.py](../relay/institution_directory.py) | 自有源码／定义 | 163 | 174 | `c5642ba9b243` | 拆三类快照输入校验及读取投影，保留每类 revision / stamp 的优先级。 |
| [relay/protocol.py](../relay/protocol.py) | 自有源码／定义 | 301 | 360 | `0c99ce63bbb3` | 分开信封数据结构、重置和命令校验、序列化认证，保留原有公共名。 |
| [relay/qtrade_native_port.py](../relay/qtrade_native_port.py) | 自有源码／定义 | 286 | 340 | `176ccb894ba7` | 拆原生消息规范化和结果映射，发送与原命令对账各有入口。 |
| [relay/site_egress.py](../relay/site_egress.py) | 自有源码／定义 | 89 | 118 | `5f8234f9e0f9` | 已在行限内，按调用关系共同验证。 |
| [relay/upgrade_package.py](../relay/upgrade_package.py) | 自有源码／定义 | 159 | 186 | `550c063dd44e` | 分开元数据与归档读取、构建及签名校验，维持校验顺序和错误码。 |
| [relay/wechat_capture.py](../relay/wechat_capture.py) | 自有源码／定义 | 288 | 329 | `4e21e3525f25` | 分开授权文件、附件和原生事件、载荷校验；逐包核验授权。 |

</details>

<details><summary>dify（19 项）</summary>

| 文件 | 类别 | 有效行 | 物理行 | SHA-256 前缀 | 处理建议 |
|---|---|---:|---:|---|---|
| [dify/chatflow_0153/v22-analysis.yml](../dify/chatflow_0153/v22-analysis.yml) | 生成物 | — | 3015 | `2c7ab5546ca7` | 验证生成源、导入或 SQL 导出一致性。 |
| [dify/chatflow_0153/v22-reply.yml](../dify/chatflow_0153/v22-reply.yml) | 生成物 | — | 3070 | `2b2d47f294d8` | 验证生成源、导入或 SQL 导出一致性。 |
| [dify/chatflow_1171/prompts/private-agent.md](../dify/chatflow_1171/prompts/private-agent.md) | 提示词参考 | — | 11 | `f08bd66e5f95` | 核对引用和提示词原文。 |
| [dify/chatflow_1171/prompts/public-reply.md](../dify/chatflow_1171/prompts/public-reply.md) | 提示词参考 | — | 1 | `9ad3dfbbe240` | 核对引用和提示词原文。 |
| [dify/chatflow_1171/prompts/repair.md](../dify/chatflow_1171/prompts/repair.md) | 提示词参考 | — | 1 | `70e4209869a4` | 核对引用和提示词原文。 |
| [dify/chatflow_1171/v22-analysis.yml](../dify/chatflow_1171/v22-analysis.yml) | 生成物 | — | 3016 | `d2c75af6cd09` | 验证生成源、导入或 SQL 导出一致性。 |
| [dify/chatflow_1171/v22-reply.yml](../dify/chatflow_1171/v22-reply.yml) | 生成物 | — | 3071 | `0c78d7f68dca` | 验证生成源、导入或 SQL 导出一致性。 |
| [dify/negotiation_v22/build.py](../dify/negotiation_v22/build.py) | 自有源码／定义 | 73 | 76 | `da92c27e9e2b` | 更新源文件与节点内函数依赖清单，分别生成两个版本的 A/B 流程。 |
| [dify/negotiation_v22/freeze.py](../dify/negotiation_v22/freeze.py) | 工具 | 32 | 39 | `0e75d2ffea05` | 已在行限内，按调用关系共同验证。 |
| [dify/negotiation_v22/measurement.py](../dify/negotiation_v22/measurement.py) | 工具 | 104 | 124 | `3aa6d5ad2925` | 已在行限内，按调用关系共同验证。 |
| [dify/negotiation_v22/node_code.py](../dify/negotiation_v22/node_code.py) | 自有源码／定义 | 851 | 927 | `bdce73f4937a` | 分引用映射、上下文投影、A/B 输出、有限修复与错误分类；同时改节点装配清单。 |
| [dify/negotiation_v22/prompts.py](../dify/negotiation_v22/prompts.py) | 自有源码／定义 | 351 | 366 | `030f4b1cca0c` | 分正常 A/B 与各反馈模式的提示词选择，逐字比较最终模型输入。 |
| [dify/negotiation_v22/public-tools.openapi.yml](../dify/negotiation_v22/public-tools.openapi.yml) | 自有源码／定义 | 223 | 223 | `951dead350c9` | 共用四个相同响应，逐个验证请求差异和目标导入器对引用的支持。 |
| [dify/negotiation_v22/slot_wire.py](../dify/negotiation_v22/slot_wire.py) | 自有源码／定义 | 142 | 147 | `21aba9cb1fdf` | 保持原观察槽解码的字段路径与拒绝原因；与节点内嵌版本同验。 |
| [dify/qa_workflow/build.py](../dify/qa_workflow/build.py) | 自有源码／定义 | 93 | 107 | `3e397e00765f` | 保留问答 DSL 版本及两个代码节点的独立执行环境。 |
| [dify/qa_workflow/workflow.yml](../dify/qa_workflow/workflow.yml) | 生成物 | — | 278 | `4848ef3ffa7f` | 验证生成源、导入或 SQL 导出一致性。 |
| [dify/site_workflows/analysis.yml](../dify/site_workflows/analysis.yml) | 生成物 | — | 3016 | `9213bd278d40` | 验证生成源、导入或 SQL 导出一致性。 |
| [dify/site_workflows/build.py](../dify/site_workflows/build.py) | 自有源码／定义 | 12 | 17 | `ab2817c94ae5` | 以主构建合同为源核对现场 DSL 版本、模型和节点。 |
| [dify/site_workflows/reply.yml](../dify/site_workflows/reply.yml) | 生成物 | — | 3071 | `add1b93dbf2c` | 验证生成源、导入或 SQL 导出一致性。 |

</details>

<details><summary>deploy（61 项）</summary>

| 文件 | 类别 | 有效行 | 物理行 | SHA-256 前缀 | 处理建议 |
|---|---|---:|---:|---|---|
| [deploy/00-preflight.sh](../deploy/00-preflight.sh) | 自有源码／定义 | 3 | 4 | `edac8951014b` | 已在行限内，按调用关系共同验证。 |
| [deploy/01-install.sh](../deploy/01-install.sh) | 自有源码／定义 | 3 | 4 | `b527a1178200` | 已在行限内，按调用关系共同验证。 |
| [deploy/02-rollback.sh](../deploy/02-rollback.sh) | 自有源码／定义 | 3 | 4 | `d902c5326cd9` | 已在行限内，按调用关系共同验证。 |
| [deploy/03-recover.sh](../deploy/03-recover.sh) | 自有源码／定义 | 3 | 4 | `32e1a5f5b147` | 已在行限内，按调用关系共同验证。 |
| [deploy/04-verify.sh](../deploy/04-verify.sh) | 自有源码／定义 | 3 | 4 | `e63b8d2c5670` | 已在行限内，按调用关系共同验证。 |
| [deploy/05-test-package.sh](../deploy/05-test-package.sh) | 工具 | 26 | 27 | `d88d95de84df` | 已在行限内，按调用关系共同验证。 |
| [deploy/06-check-runtime.sh](../deploy/06-check-runtime.sh) | 自有源码／定义 | 10 | 11 | `99debbd35da6` | 已在行限内，按调用关系共同验证。 |
| [deploy/07-fresh-install.sh](../deploy/07-fresh-install.sh) | 自有源码／定义 | 3 | 4 | `2ad279975e53` | 已在行限内，按调用关系共同验证。 |
| [deploy/bootstrap_no_python.sh](../deploy/bootstrap_no_python.sh) | 自有源码／定义 | 77 | 88 | `d84158e99699` | 已在行限内，按调用关系共同验证。 |
| [deploy/bootstrap_runtime.py](../deploy/bootstrap_runtime.py) | 自有源码／定义 | 139 | 164 | `fcd4750bce41` | 已在行限内，按调用关系共同验证。 |
| [deploy/build_incremental.py](../deploy/build_incremental.py) | 自有源码／定义 | 199 | 218 | `ea77040b7754` | 去重已安装文件映射；分基线兼容判断、迁移元数据与单文件生成。 |
| [deploy/build_offline.py](../deploy/build_offline.py) | 自有源码／定义 | 315 | 329 | `473a4bdac17a` | 分成员选择、依赖校验、前端来源核验和归档，保留完整／最小两种包规则。 |
| [deploy/build_self_extract.py](../deploy/build_self_extract.py) | 自有源码／定义 | 211 | 233 | `a3770fcf329c` | 分归档验证、头部生成与输出封装，核对偏移及无 Python 自举入口。 |
| [deploy/collector-qtrade-v22/manifest.json](../deploy/collector-qtrade-v22/manifest.json) | 配置／清单 | — | 93 | `d896cf2dd6cc` | 保持格式与引用契约。 |
| [deploy/collector-qtrade-v22/source/src/qtrade_agent/adapters/qidian/org.py](../deploy/collector-qtrade-v22/source/src/qtrade_agent/adapters/qidian/org.py) | 外部参考 | 310 | 382 | `363be71e4dda` | 外部采集端固定版本来源。由上游修改后重新验收、核对引用 SHA 并同步。 |
| [deploy/collector-qtrade-v22/source/src/qtrade_agent/app.py](../deploy/collector-qtrade-v22/source/src/qtrade_agent/app.py) | 外部参考 | 903 | 1102 | `652c2e1180b4` | 外部采集端固定版本来源。由上游修改后重新验收、核对引用 SHA 并同步。 |
| [deploy/collector-qtrade-v22/source/src/qtrade_agent/bus/native_guard.py](../deploy/collector-qtrade-v22/source/src/qtrade_agent/bus/native_guard.py) | 外部参考 | 22 | 31 | `ee9e8983dbc2` | 已在行限内，核对参考清单。 |
| [deploy/collector-qtrade-v22/source/src/qtrade_agent/ossbox/collector_settings.py](../deploy/collector-qtrade-v22/source/src/qtrade_agent/ossbox/collector_settings.py) | 外部参考 | 209 | 232 | `f52f175d3e88` | 外部采集端固定版本来源。由上游修改后重新验收、核对引用 SHA 并同步。 |
| [deploy/collector-qtrade-v22/source/src/qtrade_agent/ossbox/institution.py](../deploy/collector-qtrade-v22/source/src/qtrade_agent/ossbox/institution.py) | 外部参考 | 376 | 391 | `53e1f42c848e` | 外部采集端固定版本来源。由上游修改后重新验收、核对引用 SHA 并同步。 |
| [deploy/collector-qtrade-v22/source/src/qtrade_agent/ossbox/xunjia_v22.py](../deploy/collector-qtrade-v22/source/src/qtrade_agent/ossbox/xunjia_v22.py) | 外部参考 | 339 | 368 | `1cc152df5373` | 外部采集端固定版本来源。由上游修改后重新验收、核对引用 SHA 并同步。 |
| [deploy/common.py](../deploy/common.py) | 自有源码／定义 | 216 | 223 | `48a7602a7322` | 字节冻结。建议现有基线豁免，强制拆分须另审控制器迁移。 |
| [deploy/control_bootstrap.py](../deploy/control_bootstrap.py) | 自有源码／定义 | 150 | 175 | `e565755f04ae` | 冻结文件，保持字节、解释器及 helper 装载契约。 |
| [deploy/control_contract.py](../deploy/control_contract.py) | 自有源码／定义 | 39 | 49 | `41a80af84c52` | 保留既有控制器字节比对和 requirements.lock 检查。 |
| [deploy/database_upgrade.py](../deploy/database_upgrade.py) | 自有源码／定义 | 415 | 470 | `101d7ac1bc6d` | 分模式检查、计划、DDL 执行与结果核对；断连后保留 UNKNOWN 证据。 |
| [deploy/enable_remote_upgrade.py](../deploy/enable_remote_upgrade.py) | 自有源码／定义 | 101 | 111 | `afe1cda76797` | 已在行限内，按调用关系共同验证。 |
| [deploy/entry.sh](../deploy/entry.sh) | 自有源码／定义 | 20 | 21 | `6c0529c40327` | 已在行限内，按调用关系共同验证。 |
| [deploy/fresh_install.py](../deploy/fresh_install.py) | 自有源码／定义 | 397 | 449 | `9d061d6a0cef` | 分前置校验、停止服务、安装与恢复编排，保留停服时点和故障现场。 |
| [deploy/frontend_build.py](../deploy/frontend_build.py) | 自有源码／定义 | 44 | 50 | `4b9f1c649802` | 与 web/build-source.mjs 对比源码指纹以及目标资产全名单。 |
| [deploy/full_install.py](../deploy/full_install.py) | 自有源码／定义 | 12 | 21 | `533bdcc97599` | 已在行限内，按调用关系共同验证。 |
| [deploy/incremental.py](../deploy/incremental.py) | 自有源码／定义 | 543 | 599 | `e2808da761da` | 独立 capsule。保留物化前自举路径，拆可导入后的编排或从分件生成独立脚本。 |
| [deploy/incremental_database.py](../deploy/incremental_database.py) | 自有源码／定义 | 110 | 128 | `38e63f844563` | 已在行限内，按调用关系共同验证。 |
| [deploy/install_jump_maintenance.py](../deploy/install_jump_maintenance.py) | 自有源码／定义 | 222 | 255 | `4b8fb025269f` | 拆检查和 unit 构造、安装变更与所有权／回退；核对已安装旧版本。 |
| [deploy/install_upgrade_control.py](../deploy/install_upgrade_control.py) | 自有源码／定义 | 533 | 572 | `e64b957963be` | 拆运行目录准备、安装、激活、回滚；保留顶层及白名单复制规则、冻结文件。 |
| [deploy/jump_maintenance.py](../deploy/jump_maintenance.py) | 自有源码／定义 | 497 | 543 | `8b21129a726b` | 独立守护入口。按配置读取、系统探测、周期控制拆维护源码，同批解决独立安装清单。 |
| [deploy/jump_probe.sh](../deploy/jump_probe.sh) | 自有源码／定义 | 25 | 29 | `b55063a8d0ba` | 已在行限内，按调用关系共同验证。 |
| [deploy/manager.py](../deploy/manager.py) | 自有源码／定义 | 640 | 668 | `add7fb71c11d` | 拆运行环境、版本准备、服务与健康检查、事务恢复；保留原 Manager 和 CLI。 |
| [deploy/mount_xunjia.py](../deploy/mount_xunjia.py) | 自有源码／定义 | 210 | 226 | `e4a33ec8c97c` | 字节冻结。建议现有基线豁免，连同控制面切换和回滚另审。 |
| [deploy/nginx-stream-egress.conf.example](../deploy/nginx-stream-egress.conf.example) | 自有源码／定义 | 26 | 28 | `ae4c27a8488c` | 已在行限内，按调用关系共同验证。 |
| [deploy/nginx-xunjia-locations.conf](../deploy/nginx-xunjia-locations.conf) | 自有源码／定义 | 50 | 59 | `9147008fdf72` | 已在行限内，按调用关系共同验证。 |
| [deploy/nginx-xunjia-locations.legacy.conf](../deploy/nginx-xunjia-locations.legacy.conf) | 自有源码／定义 | 20 | 23 | `ae36feb08a9b` | 已在行限内，按调用关系共同验证。 |
| [deploy/nginx-xunjia-map.conf](../deploy/nginx-xunjia-map.conf) | 自有源码／定义 | 4 | 5 | `090ff351f886` | 已在行限内，按调用关系共同验证。 |
| [deploy/oceanbase.py](../deploy/oceanbase.py) | 自有源码／定义 | 40 | 44 | `0d17975c355d` | 已在行限内，按调用关系共同验证。 |
| [deploy/package_tests.py](../deploy/package_tests.py) | 工具 | 102 | 114 | `a6d9106dbdec` | 已在行限内，按调用关系共同验证。 |
| [deploy/physical_thread_migration.py](../deploy/physical_thread_migration.py) | 自有源码／定义 | 82 | 93 | `4ccc48d098ba` | 已在行限内，按调用关系共同验证。 |
| [deploy/process_identity.py](../deploy/process_identity.py) | 自有源码／定义 | 15 | 21 | `85750d72f58a` | 已在行限内，按调用关系共同验证。 |
| [deploy/qa_history_migration.py](../deploy/qa_history_migration.py) | 自有源码／定义 | 438 | 498 | `9a05e9c69848` | 拆旧库只读快照、备份发布、迁移与校验；覆盖重入及半程失败。 |
| [deploy/remote_upgrade.py](../deploy/remote_upgrade.py) | 自有源码／定义 | 329 | 357 | `7ff43db99443` | 拆任务领取、capsule 应用、进度归档与中断恢复，核对重复启动和原任务号。 |
| [deploy/render_service.py](../deploy/render_service.py) | 自有源码／定义 | 25 | 26 | `7b5cb842d27b` | 已在行限内，按调用关系共同验证。 |
| [deploy/runtime.py](../deploy/runtime.py) | 自有源码／定义 | 38 | 39 | `8c264bd1a58a` | 已在行限内，按调用关系共同验证。 |
| [deploy/runtime_check.py](../deploy/runtime_check.py) | 自有源码／定义 | 101 | 112 | `05c5d1d3ec5a` | 已在行限内，按调用关系共同验证。 |
| [deploy/site_acceptance.py](../deploy/site_acceptance.py) | 工具 | 75 | 79 | `84f8a5c67d40` | 已在行限内，按调用关系共同验证。 |
| [deploy/start.sh](../deploy/start.sh) | 自有源码／定义 | 10 | 11 | `713c064fb703` | 已在行限内，按调用关系共同验证。 |
| [deploy/upgrade-recovery.html](../deploy/upgrade-recovery.html) | 自有源码／定义 | 159 | 160 | `5c71ad4e708a` | 按状态读取和恢复操作拆维护单元，保持恢复页可在主前端不可用时独立加载。 |
| [deploy/upgrade_bootstrap.py](../deploy/upgrade_bootstrap.py) | 自有源码／定义 | 40 | 47 | `8578b11eb939` | 已在行限内，按调用关系共同验证。 |
| [deploy/upgrade_daemon.py](../deploy/upgrade_daemon.py) | 自有源码／定义 | 126 | 147 | `32b880fbf9d4` | 已在行限内，按调用关系共同验证。 |
| [deploy/upgrade_log_return.py](../deploy/upgrade_log_return.py) | 自有源码／定义 | 32 | 39 | `6984bf722522` | 已在行限内，按调用关系共同验证。 |
| [deploy/upgrade_monitor.py](../deploy/upgrade_monitor.py) | 自有源码／定义 | 78 | 86 | `94eccb026d6c` | 已在行限内，按调用关系共同验证。 |
| [deploy/upgrade_recovery.py](../deploy/upgrade_recovery.py) | 自有源码／定义 | 97 | 112 | `23dd79f6537e` | 已在行限内，按调用关系共同验证。 |
| [deploy/upgrade_subprocess.py](../deploy/upgrade_subprocess.py) | 自有源码／定义 | 26 | 31 | `dc0eb5cf0a2f` | 已在行限内，按调用关系共同验证。 |
| [deploy/upgrade_supervisor.py](../deploy/upgrade_supervisor.py) | 自有源码／定义 | 121 | 136 | `bbf7fc9692f3` | 已在行限内，按调用关系共同验证。 |
| [deploy/xunjia-agent.service.example](../deploy/xunjia-agent.service.example) | 自有源码／定义 | 17 | 19 | `72f6f8a89772` | 已在行限内，按调用关系共同验证。 |

</details>

<details><summary>scripts（14 项）</summary>

| 文件 | 类别 | 有效行 | 物理行 | SHA-256 前缀 | 处理建议 |
|---|---|---:|---:|---|---|
| [scripts/build_collector_runtime.py](../scripts/build_collector_runtime.py) | 工具 | 52 | 63 | `0a73127fec3b` | 拆 server 或 relay 时核对 FILES 与 wheel 包声明，并在干净解释器导入。 |
| [scripts/build_verified_update.py](../scripts/build_verified_update.py) | 工具 | 122 | 137 | `6a1437991c9f` | 新旧源码结构变动时逐项比对目标成员及已改名旧模块。 |
| [scripts/check_negotiation.py](../scripts/check_negotiation.py) | 工具 | 37 | 44 | `99b0ec0f2574` | 已在行限内，按调用关系共同验证。 |
| [scripts/check_v22_release.py](../scripts/check_v22_release.py) | 工具 | 99 | 108 | `6d0202f62038` | 当前 manifest 取 tracked 文件；配合包含新增模块的快照复核。 |
| [scripts/execution/xunjia_pytest_evidence.py](../scripts/execution/xunjia_pytest_evidence.py) | 工具 | 48 | 63 | `9740f7008b6f` | 已在行限内，按调用关系共同验证。 |
| [scripts/export_oceanbase_schema.py](../scripts/export_oceanbase_schema.py) | 工具 | 61 | 77 | `8395d39cb5f1` | 使用既有 --check 对照权威生成源，保留 SQL 与包装层入口。 |
| [scripts/file_gateway_probe.py](../scripts/file_gateway_probe.py) | 工具 | 66 | 74 | `0f353ce4c076` | 已在行限内，按调用关系共同验证。 |
| [scripts/install_signed_upgrade.py](../scripts/install_signed_upgrade.py) | 工具 | 25 | 38 | `76895cafebc6` | 已在行限内，按调用关系共同验证。 |
| [scripts/measure_dify_recovery.py](../scripts/measure_dify_recovery.py) | 工具 | 237 | 279 | `9808d39531b1` | 分请求测量、恢复模式判定与结果汇总；只用盲测摘要比较。 |
| [scripts/measure_dify_settlement.py](../scripts/measure_dify_settlement.py) | 工具 | 199 | 216 | `02f4dcae2a9b` | 分单次测量、冻结源启动和汇总；保留结算判定及原始失败。 |
| [scripts/measure_dify_v22.py](../scripts/measure_dify_v22.py) | 工具 | 306 | 327 | `e92049edc880` | 分单例驱动、测量与证据；保留 site_acceptance 导入与独立冻结副本入口。 |
| [scripts/process_runner.py](../scripts/process_runner.py) | 工具 | 408 | 450 | `5dda0e42fc41` | 分子进程所有权及清理、执行、证据验证；保留超时及清理失败的返回语义。 |
| [scripts/upgrade_upload.py](../scripts/upgrade_upload.py) | 工具 | 202 | 238 | `a0094a02a7c9` | 拆本地文件检查、上传请求、状态核对；连接中断后的结果可能未知。 |
| [scripts/verify_release_split.py](../scripts/verify_release_split.py) | 工具 | 84 | 88 | `3ebc948434f3` | 当前 manifest 同时纳入 tracked 和未跟踪非忽略文件；核对实际收集与执行数量。 |

</details>

<details><summary>sql（6 项）</summary>

| 文件 | 类别 | 有效行 | 物理行 | SHA-256 前缀 | 处理建议 |
|---|---|---:|---:|---|---|
| [sql/oceanbase/001_xunjia_schema_mysql.sql](../sql/oceanbase/001_xunjia_schema_mysql.sql) | 生成物 | — | 137 | `86898e719942` | 验证生成源、导入或 SQL 导出一致性。 |
| [sql/oceanbase/002_session_reset.sql](../sql/oceanbase/002_session_reset.sql) | 自有源码／定义 | 11 | 17 | `64af0313089b` | 已在行限内，按调用关系共同验证。 |
| [sql/oceanbase/003_thread_workbench.sql](../sql/oceanbase/003_thread_workbench.sql) | 自有源码／定义 | 6 | 21 | `c63f5a5be83e` | 已在行限内，按调用关系共同验证。 |
| [sql/oceanbase/004_message_reply.sql](../sql/oceanbase/004_message_reply.sql) | 自有源码／定义 | 1 | 7 | `1cc989828f27` | 已在行限内，按调用关系共同验证。 |
| [sql/oceanbase/005_qa_history.sql](../sql/oceanbase/005_qa_history.sql) | 自有源码／定义 | 30 | 32 | `b53c86f53452` | 已在行限内，按调用关系共同验证。 |
| [sql/oceanbase/006_thread_physical_index.sql](../sql/oceanbase/006_thread_physical_index.sql) | 自有源码／定义 | 5 | 16 | `fe38894a5ae3` | 已在行限内，按调用关系共同验证。 |

</details>

<details><summary>config（9 项）</summary>

| 文件 | 类别 | 有效行 | 物理行 | SHA-256 前缀 | 处理建议 |
|---|---|---:|---:|---|---|
| [config/aggregation-measurement.json](../config/aggregation-measurement.json) | 配置／清单 | — | 65 | `b7c39b8a9b95` | 保持格式与引用契约。 |
| [config/aggregation-profile.measured.json](../config/aggregation-profile.measured.json) | 配置／清单 | — | 6 | `2135405ad796` | 保持格式与引用契约。 |
| [config/bond-dictionary.file.example.json](../config/bond-dictionary.file.example.json) | 配置／清单 | — | 4 | `2f39f9476285` | 保持格式与引用契约。 |
| [config/bond-dictionary.mysql.example.json](../config/bond-dictionary.mysql.example.json) | 配置／清单 | — | 17 | `04e12bb56dce` | 保持格式与引用契约。 |
| [config/institution-auth.example.yaml](../config/institution-auth.example.yaml) | 配置／清单 | — | 4 | `c9d752b64a24` | 保持格式与引用契约。 |
| [config/institution-connection.example.json](../config/institution-connection.example.json) | 配置／清单 | — | 7 | `242de7e1668f` | 保持格式与引用契约。 |
| [config/qt-connection.example.json](../config/qt-connection.example.json) | 配置／清单 | — | 23 | `45df5558d219` | 保持格式与引用契约。 |
| [config/qt-journal.example.json](../config/qt-journal.example.json) | 配置／清单 | — | 9 | `9804936b4562` | 保持格式与引用契约。 |
| [config/xunjia.env.example](../config/xunjia.env.example) | 配置／清单 | — | 90 | `747e497cf528` | 保持格式与引用契约。 |

</details>
