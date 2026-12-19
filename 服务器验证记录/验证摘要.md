# 服务器专项验证

匹配服务 32 项通过。两份冻结查询文档模拟完整抽取，三轮缓存命中数为 0、2、2，焦点选择前的 18 条事实一致。缓存限单实例 64 份，复用有效期 600 秒。

经验服务 190 项通过，治疗决策覆盖测试 test_twenty_decisions_cover_comparable_cases_without_followup 仍失败。两道回放题各提取 1 条可回连的原文提示。原文提示仍须通过回答核验。

模型调用返回 HTTP 403，尚未确认真实召回提速和终稿采用率。线上服务未切换。

各服务安装依赖及 pytest、pytest-asyncio 后，可在对应目录执行新增专项用例。

- 匹配服务执行 `PYTHONPATH=src python -m pytest -q tests/test_query_memory.py`
- 经验服务执行 `PYTHONPATH=src python -m pytest -q tests/test_state_guard.py tests/test_citation_hints.py`
