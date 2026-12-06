"""
Navi Proactive Dialogue Engine
主动对话系统 — 让 Navi 能自主判断时机，主动发起有意义的交互。

具体借鉴与实现边界见同目录 DESIGN.md：
- thunlp/ProactiveAgent — 接受、拒绝、忽略的交互约定。
- thoughtful-agents — 候选想法与表达决策分离的设计启发。

本项目的事件回调／定时巡检是工程分工；60 秒触发合并不是语义想法池。
ProAct 的空闲准备、PRIME 的记忆进化等仍属于后续研究方向。
"""
