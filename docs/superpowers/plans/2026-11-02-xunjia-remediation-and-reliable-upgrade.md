# Xunjia 全面整改与可靠升级实施计划

**Goal:** 关闭17项审查发现，保留作废91962原功能，在原三基线上交付通过完整验收的一键升级包与可开启的每日升级。
**Architecture:** 业务状态/行情各收敛唯一真值，补原子性和公平调度；升级控制与恢复不依赖业务启动成功，复用同一持久job。保持签名ZIP三成员和原站点/基线合同。
**Tech Stack:** Python3.12、FastAPI/Vue、SQLite/OceanBase、现有systemd和离线ARM运行时；不新增不必要依赖。
**Spec:** docs/implementation/2026-11-02-remediation-spec.md

## 分工
- 后端实现：server/negotiation/{commands,engine,store,runtime,http}.py、必要server/fresh_state.py、执行范围小helper；XCR01-06。不能改共享collector wheel文件或测试门。
- 前端实现：Quote.vue、BondModal.vue、api.ts、rowStore清理及必要升级/核对UI；XCR09-14/17，报价数据版本与scope严格区分。不能改测试门。
- 独立升级设计：先审现有Manager/worker/monitor/恢复入口，给最小可行独立控制/持久恢复方案及具体接口、跨旧页兼容和失效模式，不实施。
- 主控：机构配置恢复XCR07、QA/新装XCR08/15、集成与部署方案落实；独立测试角色随后维护XCR16及新专用门，不由被门阻挡的实现者改门。
- 后续独立验收/终审：所有原反例改为明确正确行为断言（原审查脚本保持），原有验收不得删改求绿；映射XCR01-17和升级故障矩阵。

## 阶段
- [x] 撤包、归档、校验pending=0、冻结原包与三基线清单。
- [ ] 完成最小设计和分工；安全决策沿用规格保守默认。
- [ ] 实现业务/前端/QA/schema/配置闭环，独立反例回归。
- [ ] 实现升级恢复强化及默认可开启定时策略，受控资源故障注入。
- [ ] 原包功能清单逐项对照、全量源代码测试0fail及源冻结。尚无新交付包。
- [ ] 生成新目标/增量/签名ZIP，三原基线精确物化验证。
- [ ] 新包原样ARM/页面/模拟及真实本地专用systemd恢复测试；未测现场不冒充通过。
- [ ] 交付与操作说明、用户批准范围内的通道发布；不现场安装，不自动commit/push。
