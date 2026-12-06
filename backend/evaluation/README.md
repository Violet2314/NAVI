# NAVI benchmark

每条 case 固定输入、环境快照 SHA-256 和预先写好的通过条件。运行器验证快照后复制到临时目录；适配器只修改副本。规则优先，开放文本可显式指定 LLM judge；规则不通过时跳过 judge。

```powershell
cd backend
uv run python -m evaluation.runner evaluation/cases/components.jsonl --output evaluation/results/current.json
uv run python -m evaluation.runner evaluation/cases/components.jsonl --baseline evaluation/results/current.json
```

`cases/components.jsonl` 是合成的离线组件样例，覆盖同槽替换、中文 BM25、L0 清理、L2 按需加载、目录越界、跨午夜静默与冷却、阈值持久化、去重、语音交接参数和轨迹。它们不表示真实场景 benchmark 已建成，也不衡量模型效果。

## 从真实运行抽 case

1. 选择本地 `data/traces/<run_id>.jsonl` 的 `agent` 轨迹。
2. 准备运行前的环境快照。`environment.json` 至少固定 `model`；可以放 `atoms`、`max_iterations` 和 `templates/`。快照只包含该用例需要的数据。
3. 在 `criteria.json` 写通过条件，不能拿这次模型回复直接当答案。例如：

```json
[
  {"kind":"tool_called","value":"memory"},
  {"kind":"contains","path":"output","value":"无糖茶"},
  {"kind":"not_contains","path":"output","value":"咖啡"}
]
```

```powershell
uv run python -m evaluation.capture --trace <trace.jsonl> --snapshot <snapshot-dir> --criteria <criteria.json> --output evaluation/cases/personal.jsonl
uv run python -m evaluation.runner evaluation/cases/personal.jsonl --output evaluation/results/personal.json
```

`agent_adapter` 调真实文本模型，会使用现有 LLM 配置；只暴露 memory 工具，数据目录在临时副本，不启动采集器。更复杂的场景用 `--adapter module:function`，参数为 `(case, environment_path)`，返回观测字典；自行提供冻结的工具与外部服务响应。

## 规则与 LLM judge

规则支持 `equals`、`contains`、`not_contains`、`matches`、`tool_called` 和 `tool_not_called`，`path` 用点号访问观测字段及列表下标。输出包含每条规则的实际值、期望值与结果，失败退出码为 1。

开放文本增加 `{"kind":"llm_judge","rubric":"..."}`，再传 `--judge module:function`。judge 接收 `(rubric, fixed_input, observation)`，返回 `{"passed":true,"reason":"..."}`；没有显式 judge 时该项判失败。judge 的模型、提示词、版本与温度应由提供它的适配器固定。仓库不内置一个默认宽松评分模型。

## 主动反馈的机制回归

在已安装后端依赖的 Python 环境中执行：

```powershell
python -m unittest tests.test_proactive_feedback tests.test_proactive_api tests.test_feedback_report -q
python -m evaluation.runner evaluation/cases/feedback.jsonl --output evaluation/results/feedback.json
python -m evaluation.runner evaluation/cases/components.jsonl --output evaluation/results/current.json
```

`feedback.jsonl` 的 8 条合成时间线固定时间与事件序列，覆盖未看到中性过期、离开期间不累计注意、可见未回应只影响节奏、无关回复、接受后留空间、重启恢复、重复结算和临时偏移随时间恢复。它们不调用真实模型，不代表实际用户偏好，也不能验证 30 分钟冷却或 7 天恢复是合适的。

单元测试另外检查事务回滚、多写入者幂等、渠道／收件人隔离、明确安静、生成中断、模型故障不投递、参数验证、部分配置保存、旧状态迁移和只读报告计数。前端原生桌面、微信、麦克风以及 Tencent 服务需要单独联调。

读取已有使用数据的反馈证据：

```powershell
python -m evaluation.feedback_report <app.db的实际路径>
```

报告以只读方式打开数据库，分别统计创建事件、可见性确认、明确反馈、短语匹配、可见未响应、中性过期与取消。新版数据库还包含候选与原因计数，旧数据库相应部分为空。可见不等于已读，未响应不等于拒绝；没有用户独立标注的潜在漏报，不能从这些计数推导完整误报率、漏报率或策略的因果收益。

成熟系统、前沿论文、下一阶段情景和真实使用评估方案见 [主动对话设计](../proactive/DESIGN.md)。

## 候选与可撤回跟进

```powershell
python -m unittest tests.test_proactive_feedback tests.test_proactive_api tests.test_feedback_report tests.test_proactive_opportunities tests.test_proactive_decisions -q
python -m evaluation.runner evaluation/cases/opportunities.jsonl --output evaluation/results/opportunities.json
```

新增 10 条时间线运行实际主动引擎与 SQLite，固定活动、时间和模型选择：同一工作 episode 只发一次、输入时等待后继续、休息／离开应用撤回、静默撤回、持久关闭与恢复、只存储不打断、取消跟进不重生、等待后重新判断，以及可用时有帮助的跟进确实发出。最后一种正例用于避免把完全不发误当作好策略。

单元测试还检查租约竞争与旧 worker、已注册事件崩溃恢复、低价值／错误模型协议、当前未结束工作段、观测缺口、连续输入弱代理、效果更正只影响原事件、事务回滚和工具会话隔离。假模型和固定通过条件只检验机制约定。

2026-12-07 验证记录：上述五个 unittest 模块共 98 项通过；三份 JSONL 分别为 12／8／10 条通过。真实 React 与隔离 FastAPI／SQLite 的浏览器流程覆盖持久偏好、创建／取消跟进、迟到反馈更正与旧 revision 防护；三种宽度的生产预览检查无失败。输入和模型仍为合成替身，未覆盖原生 Tauri 与外部服务。

反馈报告现在额外提供候选状态、各阶段原因计数和明确更正次数；保留缺少反馈的事件。它仍不拥有独立的人类漏报标注，不代表因果效果或模型评分已校准。
