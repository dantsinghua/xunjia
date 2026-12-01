> 2026-10-26 ARM64最小包入口：先阅读 `deploy/OFFLINE-QUICKSTART.md`。全新部署使用 `07-fresh-install.sh --apply --confirm-drop xunjia_business@<数据库主机> [--backup-proof <备份文件>]`；该入口会清空且重建 `xunjia_business`，旧询价安装目录整体隔离到新 `PREFIX/state/quarantine/` 保留30天（不当场删除）。旧前缀存在或库内任一表有数据时必须同时提供备份文件及可信备份作业生成的还原验证回执。下文01安装、回滚等属于原有保留数据工具，不是一键全新重置流程。最小包不附05开发测试，请用06检查安装后的运行时。

# Xunjia V2.2 独立离线应用包
## 本版边界
本包包含现役 V2.2 询价核心、API、构建后的前端、A/B Chatflow 画布、采集端协议 wheel 与宿主接线资料、离线 Python 依赖及包内验收用例。完整 ARM 交付还包含独立 CPython 3.12 运行时；目标机不需要 Node、编译器或公网下载依赖。
复用客户已有 OceanBase 和 Dify，仅需普通 App API Key，不捆绑或改造这两项服务；不创建数据库用户，不改 njcb-all 服务本身。各入口实际会改动的范围如下（自动化行为不变，此处如实列出）：

| 入口 | 数据库 | Nginx | systemd |
|---|---|---|---|
| `01-install.sh --apply`（全量保留数据） | 不执行 DDL | 不改 | 写入并启用 `/etc/systemd/system/xunjia-upgrade-control.service`（升级控制面）；业务单元不改写 |
| 增量 `upgrade.py --apply` / 页面升级 | 胶囊签名清单声明的迁移会在停服边界自动执行：`xj2_message.reply_json` 补列、问答历史 4 张表建表与 SQLite 历史导入、006 物理会话索引、007（新建 `xj2_inbound_quarantine` 表，幂等创建 `xj2_message(target_id)`、`xj2_audit(owner_id,kind,entity_id)`、`xj2_command(state,expires_at)`、`xj2_session_reset(state,created_at)` 等索引，删除冗余索引 `idx_xj2_quote_current`、`idx_xj2_reply_job`），以及已有 `qb_live_best_quote` 的两个行情索引；执行前保存 `SHOW CREATE TABLE` 证据，详见文末「增量升级的数据库迁移」 | 改写 `/etc/nginx/conf.d/njcb.conf`（只插入一行 include）、写入 `/etc/nginx/conf.d/xunjia-map.conf` 与 `/etc/nginx/xunjia-locations.conf`，`nginx -t` 后 reload；失败按备份逐字节还原 | 同上安装/重启升级控制面；启动临时单元 `xunjia-upgrade-*.service` |
| `07-fresh-install.sh --apply` | DROP 并重建 `xunjia_business` 全部对象 | 同增量 | 写入并启用 `xunjia-agent.service` 与控制面单元 |

后台生命周期按模板开启；外发仍需选定企点账号、完成通道握手并获得业务授权。
公开 Tool 继续免 Token；私有会话接口保留鉴权。部署成功不等于真实采集端、模型和对手外发链已验收。
## 目录结构
    PREFIX/                              默认 /home/xunjia
      config/                            机构连接 JSON、私有认证 YAML、证书；更新/回滚不覆盖
        xunjia.env                       600 或 400 权限
      state/                             原有业务状态；更新/回滚不清空
      current -> releases/<release-id>   单一原子切换点
      app -> current/app                 保持原现场路径可用
      venv -> current/venv
      releases/<release-id>/app/
      releases/<release-id>/venv/
      backups/<id>/                      首次迁移旧目录时的原件
      deployments/<id>.json              不含密钥的持久化操作记录
      .xunjia-deploy.lock                 安装、回滚、恢复共用进程锁
首次升级旧布局会完整合并旧 app/config/ 到 PREFIX/config/，包括引用的 JSON 和证书。
相同文件名内容或权限冲突会在停服前拒绝，不会任意选择一份覆盖。
旧路径 PREFIX/app/config 通过软链接继续可用。配置中引用配置目录外的文件保持原引用，不搬动外部文件。
新旧版本均使用同一个共享配置目录；回滚程序版本不会倒退现场配置。
## 环境与配置
实际应用运行仍要求 CPython 3.12、glibc >=2.28、x86_64 或 aarch64。
麒麟参考环境为 V10 SP3 / Halberd / aarch64 / glibc 2.28，已有现场资料中的系统 Python 为 3.7.9。系统 Python 3.7+ 可以通过 `deploy/bootstrap_runtime.py` 引导经校验的包内 ARM64 CPython 3.12；不用替换系统 Python，也不影响依赖系统 Python 的 yum/dnf。
引导先核实际架构、glibc、运行时压缩包的双清单 SHA256、安全路径/链接及 ARM ELF，再解到本次 0700 临时目录，运行固定部署管理器或包测试器，结束清理临时目录。引导不修改 PATH 或写入安装前缀；真正 `--apply` 时由部署管理器将永久运行时放到 `PREFIX/python`，venv 不依赖稍后删除的临时路径。
已存在的 CPython 3.12 优先使用；Python 3.9+ 仍可直接运行部署管理器，由其验证和安装包内运行时。ARM64 包没有实际运行时文件或其校验不通过时明确拒绝，不会联网补装。
x86_64 缺少 Python3.12 时会明确拒绝安装，不访问公网安装解释器。
包内 config/xunjia.env 是可编辑的初始化文件，不参加不可变内容校验；可以先填写真实值再运行预检。
config/xunjia.env.example、程序、依赖和建表 SQL 属于不可变内容，修改后仍会被完整性校验拒绝。
打包程序只从经过空值检查的 xunjia.env.example 生成初始化文件，完全不读取本地已填好的 xunjia.env。
字段格式为逐行 KEY='literal'，支持 UTF-8、注释和 export；不会执行 shell 命令、变量替换或命令替换。
标准安装入口将空的 XUNJIA_WEB_DIST / XUNJIA_STATE_DIR 按实际 PREFIX 派生。现场应明确记录 XUNJIA_STATE_DIR 和 XUNJIA_INSTITUTION_CONFIG；直接启动应用时必须显式提供状态目录，机构连接格式见 `config/institution-connection.example.json`。
Dify 只使用客户已有 Chatflow URL 与 App API Key；不需要管理员权限。
本版仍不支持任意 Workflow 输入输出协议，不把部署验收宣称为真实 Dify、文件通道或原生 IM 联调成功。
## 预检、安装
在解包根目录执行（默认只检查，不会更新）：
    bash deploy/00-preflight.sh
    bash deploy/01-install.sh --dry-run
    bash deploy/01-install.sh --apply
自定义前缀时：
    XUNJIA_PREFIX=/实际专用目录 bash deploy/01-install.sh --apply
真实服务名只能是 xunjia-agent.service 或 xunjia-agent-*.service。
预检只接受库名为 `xunjia_business` 的 `XUNJIA_DATABASE_URL`；其他 `xunjia_*` 库名在停服前返回 `CONFIG_DATABASE_MUST_BE_XUNJIA_BUSINESS`（迁移、全新建库与问答历史均绑定该库名）。准备新版本前按包内容与离线依赖解包大小预检磁盘，余量不足返回 `INSUFFICIENT_DISK_SPACE`。
首次安装或原服务停止时，新版保持停止，输出 installed_stopped，不冒充已经业务就绪。
已有运行服务：先验证配置和旧版本，离线准备新 venv，然后只停止专属服务，切换 current，重启并核验。
程序比较实际配置端口、build_id、release_id、boot_id 和 systemd 主进程 PID，拒绝错误端口或旧进程的 HTTP 200。
离线安装失败发生在切换前时，不影响旧服务；切换后失败会还原旧 current 并重新核验。
未完成记录会阻止下一次部署，必须先恢复。不会在中断后盲目继续切换。
部署不会改写已有的业务 systemd 单元（仅 `07-fresh-install` 写入新单元，见上表）。单元必须通过 PREFIX/app/deploy/start.sh 或已审核的稳定入口启动。
新的示例单元仅供审查，不能覆盖 njcb-all；自定义前缀用 render_service.py 生成对应示例。
## 严格验收：三种不同含义
    bash deploy/04-verify.sh --package-only   只查压缩包文件；不表示服务启动成功
    bash deploy/04-verify.sh --liveness      只查正确版本的进程是否存活
    bash deploy/04-verify.sh                 业务就绪；不通过返回非零
HTTP 接口：
- /api/health：兼容历史 200 状态，必须读取 data.ready，不能用它作为严格探活。
- /api/health/live：进程存活，不访问数据库。
- /api/health/ready：检查 V2.2 的 17 张 `xj2_*` 表全部预期字段、类型、主键/唯一约束、19 个二级索引、登录配置及发布身份；不通过返回 503。
- /api/health/automation：本轮未接入真实跨端能力验证，明确返回未验证，不把 configured 当成已验证。
数据库诊断只返回安全错误码、缺失的表/列/索引名，不输出密码或底层异常原文。
业务就绪并不证明真实 Dify、正式文件通道、企点收发通过；它们仍须按对应版本单独验收。
## 回滚、中断恢复
    bash deploy/02-rollback.sh --apply
    bash deploy/03-recover.sh --apply
回滚前检查旧代码完整性及旧 venv 可用性；缺失旧版本时在停服前拒绝。
旧版重启失败时还原回滚前版本，只有完整验证成功才记录 COMMITTED。
恢复脚本读取持久化记录，处理突然中断/被杀进程后的未完成切换；失败保持 RECOVERY_REQUIRED 并返回非零。
回滚 = 代码回滚：配置、状态目录、数据库 schema 与问答历史数据视图都不回滚，不清理客户历史数据。发布元数据 `VERSION.json` 可声明 `rollback_compatible_builds`（`build_offline.py --rollback-compatible-build <build_id>`，可重复）；声明后 `02-rollback.sh` 在停服前校验上一版本必须在列表中，否则返回 `ROLLBACK_BELOW_MINIMUM_VERSION`，避免旧代码读到已迁移的数据（例如问答历史已迁入 OceanBase 后旧版仍读 SQLite）。未声明的旧包保持原有代码回滚行为。
不要删除 .xunjia-deploy.lock 或 deployments 文件来绕过锁/恢复校验。
## 交付包专用测试
    bash deploy/05-test-package.sh
仅有系统 Python 3.7.9 的 ARM64 目标上，此入口同样自动引导经校验的包内 3.12，无需手工解压或设置 PATH；已有 `PREFIX/python`、`PREFIX/venv` 或显式 `XUNJIA_QA_PYTHON` 时先核版本再使用。
只使用包内 Python wheels、tests/release、tests/cutover、tests/negotiation、tests/benchmarks 及显式列出的协议验收用例，不需要 Node/esbuild 或 web/src。创建新临时 venv，离线安装、pip check、先收集再执行全部随包用例；失败返回非零并保留日志。旧包没有 benchmarks 目录时沿用其原有测试范围。
开发环境完整 tests/ 另行验收。包专用测试不等于整个源码开发套件，两者结果分开记录。
测试使用本轮临时目录，结束后删除，不修改现役配置/数据库/服务。

ARM 验证必须记录实际 Python 架构、glibc、依赖导入与包内测试结果。QEMU 用户态在 openEuler/glibc 2.28 环境执行只能证明该 ARM ABI 环境的兼容性，不能改称麒麟原生机器验收；真正麒麟环境和客户具体补丁版本的结果另列。

本版运行时及锁定依赖已在官方 `cr.kylinos.cn/kylin/kylin-server-platform:v10sp3` 的 ARM64 用户态中实际离线安装、pip check、导入与 SM4 运算通过，系统为 V10 SP3 / Lance / glibc 2.28 / Python 3.7.9。`.productinfo` 标识为 `aarch64-Build23.02/20230324`，镜像元数据构建时间为 `2026-10-10T17:22:56.43012458Z`（北京时间 2026-10-11）；与上文历史现场 Halberd 画像分开记录。验证镜像 ARM manifest 为 `sha256:8b0496126f596b44f92da0f117a71e1af290e62037ea577f8b0b388c54d41b30`。该验证由 QEMU 用户态在 WSL/x86_64 宿主内核上执行，不是客户物理 ARM 机器；完整最终包的实际测试结果以对应 build_id 的交付证据为准，不能借用旧包结果。
## OceanBase 建表
使用 sql/oceanbase/001_xunjia_schema_mysql.sql（V2.2 的17张 `xj2_*` 表及声明索引）。旧9表SQL仅作历史对照。
全量 `01-install` 与回滚、恢复不自动运行它；全新部署由 `07-fresh-install` 在 `xunjia_business` 内执行，增量升级只执行签名胶囊声明的附加迁移（见上表）。
CREATE TABLE IF NOT EXISTS 不是旧表迁移，数据库升级另行审查。
## V2.2 当前接口与采集端配套

- 当前生产入口固定为 `server.app:create_app`，必须用本包 `sql/oceanbase/001_xunjia_schema_mysql.sql` 的 `xj2_*` 表；旧9表SQL在archive中仅供历史对照，不是升级方案。全量安装不执行客户DDL；增量升级仅执行签名胶囊声明的附加迁移；均不覆盖现有现场配置或数据。
- 客户Dify导入 `dify/negotiation_v22/` 对应版本A/B画布，仅填 `XUNJIA_DIFY_URL`、`XUNJIA_DIFY_ANALYSIS_APP_KEY`、`XUNJIA_DIFY_REPLY_APP_KEY`。旧单APP_KEY不能作为新两阶段合同。公开Tool免Token，客户不需要提供管理权限。
- `XUNJIA_AGGREGATION_PROFILE` 指向实测报告生成的参数；未测量时不启用自动分析窗口。`XUNJIA_BOND_CONTEXT_MESSAGES` 默认20、范围10..30。`XUNJIA_REFERENCE_CONFIG` 为可选公开资料/发布日历adapter配置，缺少真实源必须显示未配置。
- `XUNJIA_DIFY_TIMEOUT_SECONDS` 为每次HTTP调用超时（模板90秒、范围1–300秒），`XUNJIA_DIFY_STAGE_BUDGET_SECONDS` 为包含工具/历史补取的阶段总预算（模板150秒、最大540秒）。实际HTTP超时还受当前剩余阶段预算限制；租约为阶段预算加30秒。部署时须显式沿用所选模型报告的HTTP/阶段预算，不能把默认值冒充已验证配置。
- `config/aggregation-profile.measured.json` 提供本轮已测 qwen-max/shim 链路的四字段聚合配置：1463ms静默窗、4389ms累计上限；溯源及字节摘要位于 `config/aggregation-measurement.json`。应用的 `XUNJIA_AGGREGATION_PROFILE` 指向前者。首次安装带入配置目录；升级保留现场文件，运维可另存新测量配置并显式选择。该配置来自46对真实清洁实耗与固定合成到达实验；其他模型/运行环境按对应链路重新测量，累计上限不包含忙时排队。后台任务使用统一生命周期配置。
- 标准部署默认 `XUNJIA_RUN_BACKGROUND=1`，启动入站、分析、派发和对账；有效授权指令通过用户暂停状态、有效期、水位和去重检查后派发，不另设真实发送开关。需要暂停时使用工作台现有暂停功能。
- 构建共享包执行 `python3 scripts/build_collector_runtime.py --output <fresh-dir> --wheelhouse <local-build-wheels>`；完整包和增量构建均可传入 `--collector-wheel <本次生成的wheel路径>`，文件名见同目录 `collector-runtime-manifest.json` 的 `wheel` 字段。增量构建省略此参数时会核对保留版本的 wheel 与当前源码是否一致。输出目录必须为本次新目录，构建依赖来自指定本地 wheelhouse；打包会核 wheel 与本版清单内的共享源码逐文件一致。
- QTrade必须部署匹配的完整冻结应用，在其**专用Python环境**离线安装发行包 `VERSION.json` 的 `collector_runtime` 字段指定的 wheel；安装前检查 `pip show xunjia-collector-runtime`，安装后检查 `pip check` 和模块路径。不能在其他服务的共用Python环境中覆盖同名 server/relay 包。该 wheel 不含Web服务、现场密钥或运行数据。
- 当前宿主由采集端自有 `CollectorReportingSettings` 自动装配唯一 `InstitutionCollectorHost`，有效授权指令经原生守卫交给绑定账号；不得以旧环境开关启用另一套 factory。参考闭包及精确文件 hash 见 `deploy/collector-qtrade-v22/README.md`、`deploy/collector-qtrade-v22/manifest.json`，其中 `deploy/collector-qtrade-v22/source/src/qtrade_agent/app.py`、`deploy/collector-qtrade-v22/source/src/qtrade_agent/ossbox/collector_settings.py`、`deploy/collector-qtrade-v22/source/src/qtrade_agent/ossbox/institution.py` 展示现役接线；该子集不能覆盖安装为完整应用。
- 机构目录/组织及按工作台、channel、UID派生的账号队列 path 均内置；采集端和询价端不填写远端文件路径或两方向 URL。询价UI只选择企点，微信目录/消息交由南银采集消费。
- wheel离线安装及合成跨仓通过不等于完整QTrade安装EXE、真实文件通道或IM已验收。上线前仍需在指定测试对手范围核真实native ACK；传输 accepted/pending 始终不算已发。

## 安装后统一现场检查
见 `deploy/SITE-ACCEPTANCE.md` 与 `deploy/site_acceptance.py`。默认仅只读检查；`--probe-dify` 明确调用普通App API测试合成报价，不发送IM。完整放行条件未满足时返回2，不以HTTP200替代同版链路验收。
## 页面配置采集端与企点号

在现场 `xunjia.env` 明确设置实际 `XUNJIA_STATE_DIR` 和 `XUNJIA_INSTITUTION_CONFIG` 路径。
按 `config/institution-connection.example.json` 创建私有连接 JSON（0600），正式地址为
`https://its-relay.yingmi.cn`，不加旧服务前缀；配置 `client_cert_file`、`client_key_file` 路径，
需要指定 CA 时再填 `ca_file`，不得关闭服务器证书链或主机名校验。
`auth_file` 引用部署方另行提供的私有 YAML（0600），平铺 `key`、`sm4_key`，后者UTF-8编码恰为16字节；
认证和证书路径相对连接 JSON 解析，凭据、证书与私钥不随离线包交付。
客户端用机构凭据动态生成 HTTP 头 `accesstoken`，并内置 `/api/files/pending`、`upload`、`download`。
签封密钥由机构凭据内部派生，不需要独立 seal/sign key。

登录“采集通道”页面，保存机构连接和认证配置，刷新目录后选择工作台及其企点号。
首次安装不预设账号或工作台；保存、pending连接测试和目录刷新均不授权外发，连接成功也不代替原生 ACK。
`applied` 只表示当前磁盘版本已由运行线程加载，不能当成真实账号业务验收。
同一机构、同一网关续期证书时暂停外发，验证成功后保留原绑定、历史和待对账记录。同机构更换 SM4 时原未决命令待核对，新发送须等采集端确认新密钥。换机构、换账号或无法证明身份连续时归档旧执行工作区并重新选择，历史与回执保留，旧任务不自动重发。

同机部署询价和南银时，两端连接 JSON 的 `directory_state_dir` 使用同一可读写绝对目录，
共享 `<directory_state_dir>/<institution_id>/directory.db` 和同一 `.consume` 短锁来取机构目录/组织队列，
避免两套私有缓存竞争破坏性下载。两端业务状态、账号执行及收发账本继续各自隔离；询价只消费企点，微信由南银消费。

删除旧 `XUNJIA_TRANSPORT_CONFIG`、`XUNJIA_MQ_CONNECTION_CONFIG`（非空值启动会拒绝）、
`XUNJIA_SEAL_KEY`、`XUNJIA_SIGN_KEY`、`XUNJIA_MQ_ALLOW_HTTP`，以及连接中的 `allow_http` 字段。
旧采集启用开关和手工文件路径均已退役，不用于启用现役宿主或明文HTTP；正式 runtime 仍只读取共享配置文件，不继承外部 shell 的临时 `XUNJIA_*` 值。



## 2026-10-29：保留数据的引用回复升级

`reply_json` 是 R6-117 新增的可空列，不改变其它表、索引和原有消息。
制作跨版本增量包时，构建器默认仍拒绝任何 schema 改动；仅在明确使用
`--allow-optional-reply-migration` 且新旧 schema/生成器差异恰好为该列、
004 仅包含规定的 ADD COLUMN 语句时允许出包。该开关不执行数据库操作。

现场增量 `upgrade.py --check` 与 `--apply` 会列出 `optional_database_migrations`。
升级脚本保留现有数据库、配置、游标及 UNKNOWN 账本；`automatic: false` 的可选迁移不自动执行，
胶囊声明 `automatic_*_migration` 的附加迁移会在停服边界自动执行（见文首表格）。
不能改用 `fresh-install --apply`，后者是有意清库的全新安装入口。

启用引用回复持久化前，由 DBA 在核实的询价业务库中先保存备份和
`SHOW CREATE TABLE xj2_message`，再查询 `INFORMATION_SCHEMA.COLUMNS`。
仅当 `reply_json` 不存在时执行 `sql/oceanbase/004_message_reply.sql`；
核对其类型为 LONGTEXT、允许 NULL。列已存在且正确时不重复执行。
旧 SQLite 测试库对应 `ALTER TABLE xj2_message ADD COLUMN reply_json TEXT;`。
补列后需重启专用询价服务，使进程刷新列存在性缓存；可将此动作安排在本次升级重启之前。
不补列时原有消息继续处理，但不保存新的引用上下文，健康接口带
`OPTIONAL_COLUMN_MISSING:xj2_message.reply_json` 警告，不能宣称该功能已经完整启用。
引用报价不是对手当轮新报价，不得将引用原文直接升级为新价格/数量授权。

## Dify 配置维护

在现场私有的 `config/xunjia.env` 中，用 `XUNJIA_DIFY_MAINTAINERS` 指定可写工作流设置的 SSO 用户 ID，多人用英文逗号分隔。空值保留业务读取并关闭页面写入。首次配置新 Dify 服务根路径和问答回调地址时，分别设置 `XUNJIA_DIFY_ALLOWED_BASES` 与 `XUNJIA_QA_ALLOWED_TOOL_BASES`。根路径包含代理或租户前缀，例如 `https://model.example/tenant/v1`。显式清单替代旧的受信目的地，变更目的地时填写与之匹配的新密钥。按服务管理流程重新加载环境配置，并以维护账号和普通账号分别验证写入权限。

A/B 两阶段分别组合文件覆盖与环境默认值。只编辑一个阶段时，另一阶段仍沿用自己的覆盖或继承环境轮换。托管启动和站点验收读取同一组有效地址及密钥。回退预检使用目标启动器的 `prepare_launch()` 接口，在停止服务前检查目标版本的配置与运行条件。增量发行只接受显式指定、通过本代控制程序校验的基线；配置模板取自当前发布源码。

## 2026-11-30：部署与无人值守升级变更

### 全新部署的破坏性护栏
- `07-fresh-install.sh --check` 输出 `confirm_drop`（需原样输入的 `xunjia_business@<数据库主机>`）与 `backup_proof_required`。
- `--apply` 必须带 `--confirm-drop xunjia_business@<主机>`；旧前缀存在时还必须带 `--backup-proof <文件>`（运维完成的库备份或导出文件，须在待隔离前缀外，与还原验证回执放在一起）。数据库子进程再次检查：库内任一基表有数据而未提供备份证明时返回 `POPULATED_TABLES_REQUIRE_BACKUP_PROOF`；证明文件 SHA-256 写入 `ddl-journal.json` 与 `consent.json`。
- 旧前缀（含 state、qa-history.db、UNKNOWN 台账、旧配置）移到新 `PREFIX/state/quarantine/fresh-<时间>-<随机>`，旁边 `.json` 记录来源与备份证明；升级控制面的文件保留策略在 30 天后清理，未启用升级通道的现场需运维到期后手工删除。

### 07 重装与备份回执

已配置签名公钥的站点先用原公钥验包，随后通过 Linux 原子目录交换将独立公钥带入新前缀。停服前发现包未签名、签名不匹配或包中另带不同的公钥将拒绝重装。首次配置的公钥来自独立管理渠道。

备份任务应当先在隔离的数据库实例或不同库名中完成实际还原及数据校验。由受信备份作业以 root 身份写入只读回执，文件名为备份文件名加 `.restore.json`，仅 root 可修改。07 与执行 DDL 的进程分别重算备份 SHA-256，核对源主机、端口、库名、完成时间及还原结果。示例中的时间为 Unix 秒，摘要与大小必须来自同一份备份。若数据库无法提供有效回执，保留原库。

```json
{"version":1,"source":{"host":"db-site","port":3306,"database":"xunjia_business"},"restored_to":{"host":"isolated-db","port":3306,"database":"restore_check"},"backup_completed_at":1790000000,"restore_verified_at":1790000100,"result":"RESTORE_VERIFIED","bytes":12345,"sha256":"<backup SHA-256>"}
```

### 业务服务账号与保留数据的在位更新

07 全新安装会预建无登录权限的专用系统账号和同名组 `xunjia`，以该 UID 的真实启动预检检查代码、运行目录和连接材料，再执行数据库变更。独立升级控制器使用 root，业务服务只在受控目录写入，无法打开特权控制目录和升级账本。行情设置经只允许业务 UID 访问的本机套接字借用已共享锁定的只读描述符，上传或改写配置期间依然与升级互斥。

从旧的 root 业务单元进行保留数据更新时，先在维护窗口运行以下命令。使用从独立可信渠道取得并核验的新版完整目标目录，`PREFIX` 是原站点目录。本步骤只把授权绑定到已安装旧版本、目标版本、专用服务和旧单元摘要，此时业务仍可运行。

```sh
sudo /usr/bin/python3 -I -B "$BUNDLE/deploy/business_access.py" "$PREFIX" --authorize-existing "$BUNDLE"
```

然后按原发布入口应用对应的已签名增量更新；旧控制引导字节变化仍需发布时明确签署旧、新摘要。安装器在业务真正停止后改写原专属单元，再迁属已核实的业务配置、默认机构连接与证书、认证账本、行情及 QA 状态和 SQLite 辅助文件。外部共享目录和凭据必须在停服前已授予该 UID 对应的访问权限，安装器不接管其所有权。授权记录失配会阻止更新。首次切换专用 UID 失败时保留 `RECOVERY_REQUIRED`，不得将旧程序重新以 root 启动。保留数据更新不执行 07 的删库操作。

增量发布器 `scripts/build_verified_update.py` 的 `--rollback-compatible-build <build-id>` 可重复指定已验证能操作迁移后数据库的旧版本，且必须属于本次已验证输入。新版本不会继承参考包的兼容名单。在数据库迁移前记下回退依据，安装失败或重启后无法证明兼容时保持停服并保留证据。

### 安装进程停止未确认的任务
`INSTALLER_STOP_NOT_CONFIRMED` 等 `INSTALLER_*` 码不再永久阻塞：控制面后台在原 worker 单元静止后先重试停止 `xunjia-upgrade-apply-<id>`，两个单元均确认静止后执行原版本恢复；页面"恢复当前任务"可用。`enable_remote_upgrade.py --resolve-job` 同时核对 `xunjia-upgrade-<id>` 与 `xunjia-upgrade-apply-<id>` 两个单元。

### 超时预算
安装单元总超时按胶囊内容估算：基础 3300 秒，含控制面再加 1900 秒，每个自动迁移再加 3900 秒。迁移连接的 DDL 读超时为 1800 秒；问答历史建表客户端超时后会用新会话读取 information_schema，确认已建成则把步骤记为 VERIFIED 并返回 `QA_HISTORY_DDL_VERIFIED_AFTER_TIMEOUT_RETRY`（可直接重试，无需 DBA 核对）。

### 签名、防降级与控制面引导变更
- 构建：`build_offline.py --signing-key <Ed25519 PEM>`、`scripts/build_verified_update.py --signing-key` 为 `SHA256SUMS.txt` 生成 `config/RELEASE-SIGNATURE.json`；增量胶囊携带目标包签名并在解包时还原。私钥可加密，口令从环境变量 `XUNJIA_UPGRADE_KEY_PASSPHRASE` 或交互输入读取；`scripts/upgrade_upload.py keygen --encrypt` 生成加密私钥。
- 现场启用：把升级通道同一公钥放到 `PREFIX/config/release-signing.pub`（root 所有、不可被组/其他写）。放置后全量安装与增量安装的预检都要求有效签名，无签名旧包返回 `BUNDLE_SIGNATURE_REQUIRED`，签名不符返回 `BUNDLE_SIGNATURE_INVALID`；未放置时记录 `signature: unanchored` 照旧安装（过渡期）。安装器自检无法防御被整体替换的包，运维可在运行新包前用已安装的旧版自检：`PREFIX/venv/bin/python PREFIX/app/deploy/release_signature.py <新包目录> --public-key PREFIX/config/release-signing.pub`。
- 防降级：`build_incremental.py --release-sequence N`（及 `build_verified_update.py --release-sequence`）把严格递增序号写入签名胶囊。控制面记住已安装的最高序号，拒绝不高于它的胶囊（`UPGRADE_DOWNGRADE_REJECTED`）。过渡规则：安装过带序号的胶囊之前，无序号旧胶囊仍可安装；之后无序号胶囊返回 `UPGRADE_SEQUENCE_REQUIRED`。
- 冻结引导：`control/bootstrap.py` 与 `control/bootstrap_lib/*` 只在签名胶囊带 `control_authorization` 且列出"现场已装摘要→新摘要"时替换（`build_incremental.py --authorize-control-bootstrap`，评审后显式使用），替换前写入激活日志并把旧字节存入 `control/bootstrap-previous/`，激活失败时逐字节还原。本版引导变更：supervisor 子进程崩溃指数退避（最长60秒）、`activation.json` 损坏时报告 `CONTROL_ACTIVATION_JOURNAL_INVALID` 而不是反复重启、路由复核使用激活时记录的门户 Host；冻结 mount 助手去掉不可达的命令行入口（含写死的 `/home/xunjia` 与 158.188.1.200）。因此本版构建给已有控制面的胶囊必须带 `--authorize-control-bootstrap`，否则构建期返回 `CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED`。控制面依赖（`requirements.lock`）变化仍会被拒绝（`CONTROL_DEPENDENCIES_CHANGED_REVIEW_REQUIRED`），需按维护窗口人工重建 `control/venv`。

### 每日自动升级默认开启
上海时间每日零点自动升级默认开启。升级时恢复此前由 v2 迁移自动写入的系统关闭值，保留操作员主动保存的关闭或开启选择。领取前仍按实际通道核对权限和时间窗口。

### 诊断权限与状态字段
`GET /api/system/upgrade/<任务>/diagnostics` 与 `/log` 只对升级操作员开放；升级通道配置不可读时仅任务提交人可读。状态接口新增布尔字段 `can_operate`；非操作员不再返回 `blockers`、带任务号的提示、恢复明细和错误码后缀。

### 文件保留范围
保留策略只清理本系统在 PREFIX 内登记的产物（`state/upgrade/jobs`、`state/upgrade/bundles`、`releases/`、`state/quarantine/`），不再扫描或删除 `/root`、`/home/Xunjia-new-*` 等运维目录里的 zip 与脚本；旧版登记过的此类记录保持不删。跳板机维护工具的网关地址可用 `XUNJIA_JUMP_HOST` 覆盖（默认 172.26.64.36）。

### 增量升级的数据库迁移（006/007、行情索引）
- 构建：已有库从上一版升级时，`build_incremental.py` 只放行经审核的 007 差异（新增 `xj2_inbound_quarantine` 表与 6 个索引 `idx_xj2_message_target`、`idx_xj2_audit_entity`、`idx_xj2_cmd_expiry`、`idx_xj2_reset_state`、`idx_xj2_quarantine_owner`、`idx_xj2_quarantine_target`，删除冗余的 `idx_xj2_quote_current`、`idx_xj2_reply_job`），胶囊声明 `automatic_review_schema_migration`；001 与基线相比还有其他改动、或 007 文件与目标 001 的隔离表定义不一致时仍返回 `SCHEMA_CHANGE_REQUIRES_EXPLICIT_MIGRATION`。基线必须已含 006 物理会话索引与 `reply_json` 列。
- 执行：与 006 相同，在 Manager 停服边界（旧服务已停、切换 current 之前）按 问答历史 → 006 → 007 → 行情索引 的顺序执行；每项先只读检查，已就绪返回 `ALREADY_APPLIED`，重复执行不再下发 DDL。日志位于 `PREFIX/deployments/review-schema-007/`、`deployments/quote-indexes/`（含 `schema-before.json`）。
- 超时核对：迁移连接 DDL 读超时 1800 秒。客户端超时/断连后用新会话读 `information_schema` 核对：对象已全部落地记 `VERIFIED`（报告 `verified_after_failure: true`），否则记 `UNKNOWN` 并返回 `PHYSICAL_INDEX_OUTCOME_UNKNOWN_RETRY_CHECK_FIRST`；`UNKNOWN` 之后对象仍缺失时拒绝重放（`..._PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION`），须 DBA 核对后处理。`reply_json` 补列同样规则。同名但列不同的索引返回 `REVIEW_INDEX_INCOMPATIBLE` / `QUOTE_INDEX_INCOMPATIBLE`，不改写。
- 行情库索引：`xunjia_business` 中已有 `qb_live_best_quote` 表时，幂等补建 `idx_bond_cnbd_time (bond_uni_code, cnbd_date, update_time)` 与 `idx_update_time (update_time)`（按 `information_schema` 精确核对列序，不执行 `collector/migrate_qb_live_indexes.sql` 内的过程式语句）；无该表返回 `NOT_APPLICABLE`。行情表放在其他库的现场，由 DBA 在该库手工执行 `collector/migrate_qb_live_indexes.sql`（幂等）。
- 全新部署 `07-fresh-install` 直接按 `server/negotiation/schema.py` 建出 17 张 `xj2_*` 表与上述新索引，不含两个已删除索引；行情表按 `collector/schema_qb_live.sql` 带新索引创建。
- `sql/oceanbase/005_qa_history.sql` 不再写死库名：升级器连接后 `select_db` 并核对 `DATABASE()` 为 `xunjia_business` 才执行，实际语句仍限定到该库，问答历史日志的 DDL 摘要不变。手工执行时先选中该库。
- 时长预算：007 按两个迁移单位计入安装单元超时，行情索引按一个单位。由旧版控制面启动的本次升级仍按旧控制面的预算计时；大表建索引耗时较长时请安排在维护窗口。

### 共享连接配置与地址检查
- 机构网关（`/api/im/mq-config`）、Innodealing 行情（`/api/im/quote`）、QT（`/api/im/qt-quote`）共享连接配置的写入、启停与连接测试仅 `XUNJIA_DIFY_MAINTAINERS` 中的维护者可用；普通账号只读，但仍可只提交 `qt_account_ids` 登记本人 QT 号。
- 维护者填写的网关/QT 地址若是本机、链路本地、组播、未指定或保留地址（如 `localhost`、`127.0.0.1`、`169.254.x.x`、`0.0.0.0`），保存时拒绝（`INSTITUTION_GATEWAY_TARGET_NOT_PERMITTED` / `QT_HOST_NOT_PERMITTED`）；确属部署网关时分别加入 `XUNJIA_INSTITUTION_ALLOWED_HOSTS`、`XUNJIA_QT_ALLOWED_HOSTS`（英文逗号分隔的主机名或 IP）。当前已生效的地址保持可用；只判断字面地址，不做 DNS 解析。

### 登录会话
- 登录令牌有效期 24 小时，每个令牌带唯一 `jti`；`POST /api/auth/logout` 吊销当前令牌（旧版无 `jti` 的令牌按签名吊销）。
- 门户 SSO 签名只在时间窗内有效，且窗口内只能兑换一次；刷新带签名的入口地址需重新从门户进入。
- 吊销与已兑换记录保存在 `XUNJIA_STATE_DIR/auth/session-ledger.json`（0600），过期条目自动清理；不要删除或改为其他用户可写。

### 健康接口与公开工具
- 未登录访问 `/api/health*` 只返回 `service`、`engine`、`build_id`、`release_id`、`boot_id`、`pid`、`alive`、`ready`、`reasons`、`automation_ready`、`automation_state`、`live_chain_verified`、`dev_login_enabled`，足以核对版本与进程身份；数据库诊断、表/索引缺口等完整信息需登录后查看。
- 公开工具 `/api/tools/*`、`/api/agent/tools/*` 按来源 IP 令牌桶限流：`XUNJIA_TOOL_RATE_PER_MINUTE`（默认 240）、`XUNJIA_TOOL_RATE_BURST`（默认 60）；超限返回 429 `TOOL_RATE_LIMITED`，请求体超限返回 413 `TOOL_REQUEST_TOO_LARGE`。经 Nginx 等反向代理访问时，所有调用方会按代理的同一 IP 计数，请按 Dify 实际并发调大这两个值。

### 谈价引擎与连接池配置
`xunjia.env` 可用 `XUNJIA_NEGOTIATION_<字段大写>` 覆盖引擎参数（十进制整数，超出范围启动拒绝），未设置用默认值：

| 变量 | 默认 | 范围 | 含义 |
|---|---|---|---|
| `XUNJIA_NEGOTIATION_COMMAND_TTL_SECONDS` | 120 | 10–3600 | 授权指令有效期（秒） |
| `XUNJIA_NEGOTIATION_RETRY_SECONDS` | 5 | 1–300 | 派发重试间隔（秒） |
| `XUNJIA_NEGOTIATION_UNRESPONSIVE_SECONDS` | 3600 | 60–86400 | 对手无响应判定（秒） |
| `XUNJIA_NEGOTIATION_PREVIEW_TTL_SECONDS` | 900 | 60–86400 | 预览有效期（秒） |
| `XUNJIA_NEGOTIATION_MAX_ACTIVE_COUNTERPARTIES` | 50 | 1–500 | 每账号活跃对手上限 |
| `XUNJIA_NEGOTIATION_PAGE_SIZE` | 100 | 10–1000 | 列表分页 |
| `XUNJIA_NEGOTIATION_RECEIPT_WINDOW` | 64 | 8–1024 | 回执查询上限 |
| `XUNJIA_NEGOTIATION_RETRY_MAX_SECONDS` | 60 | 1–3600 | 退避上限（秒） |
| `XUNJIA_NEGOTIATION_REPLY_MAX_ATTEMPTS` | 5 | 1–100 | 回复任务最大尝试 |
| `XUNJIA_NEGOTIATION_ANALYSIS_MAX_ATTEMPTS` | 5 | 1–100 | 分析最大尝试 |
| `XUNJIA_NEGOTIATION_INBOUND_RETRY_ATTEMPTS` | 5 | 1–100 | 入站处理最大尝试 |
| `XUNJIA_NEGOTIATION_PENDING_GRACE_SECONDS` | 600 | 0–86400 | PENDING 超过有效期后的宽限（秒） |
| `XUNJIA_NEGOTIATION_AUDIT_RETENTION_DAYS` | 180 | 7–3650 | 诊断审计保留（天） |
| `XUNJIA_NEGOTIATION_SNAPSHOT_RETENTION_DAYS` | 30 | 1–3650 | 分析快照保留（天） |
| `XUNJIA_NEGOTIATION_ENGINE_WORKERS` | 4 | 1–16 | 引擎并发 |

数据库连接池：`XUNJIA_DB_POOL_SIZE`（默认 16，1–128）、`XUNJIA_DB_POOL_IDLE_SECONDS`（默认 300，1–3600 秒）。

### 谈价接口、状态与价格规则
- 新接口：`POST /api/negotiation/threads/{thread_id}/analysis/skip`（跳过已 `FAILED_REVIEW` 的分析）、`GET /api/negotiation/quarantine`（入站隔离列表，可按 `QUARANTINED`/`WAITING_TARGET`/`REPLAYED`/`DISCARDED` 过滤）、`POST /api/negotiation/quarantine/{id}/replay` 与 `/discard`。
- 新状态：分析达到最大尝试次数为 `FAILED_REVIEW`（解析失败待人工），人工跳过为 `SKIPPED`；PENDING 超过有效期加宽限后以证据 `PENDING_TIMEOUT` 转 `UNKNOWN` 待人工核对；会话重置被后续绑定/工作区变化作废时进入终态 `superseded`。
- 初始收益率必须为 0.01 精度，否则拒绝提交（`OPENING_YIELD_TICK`）；BP 推导的边界按我方方向取整到 0.01（BUY 向上、SELL 向下）；对手收益率最多保留 4 位小数，更多位数不视为报价。
