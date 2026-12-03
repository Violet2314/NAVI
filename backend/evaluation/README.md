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
