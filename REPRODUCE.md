## 匹配服务模型配置

在 clinical-trajectory-matcher 的 .env 中设置 LLM_MODEL=qwen3.8-flash-next，LLM_API_BASE 用授权服务地址。密钥已存入当前仓库的 GitHub Actions Secret `LLM_API_KEY`。部署工作流需显式将 `${{ secrets.LLM_API_KEY }}` 传入同名环境变量。仓库未启用自动部署。下载 ZIP 不含密钥，手工安装需通过内部密钥渠道注入，切勿提交 .env。

现有服务器设置 RECALL_INDEX_MODEL=DeepSeek-V4-Flash，仅用于读取旧版事实与向量索引。新环境若以新模型建库，请将 RECALL_INDEX_MODEL 留空。

# 病例召回与经验辅助问答

本仓库包含匹配与经验服务最新代码、配置模板及专项测试。验证范围见 [验证摘要](服务器验证记录/验证摘要.md)。真实病例、数据库、运行留档及密钥由部署环境提供。

| 子目录 | 用途 | 默认端口 |
| --- | --- | --- |
| `clinical-trajectory-matcher/` | 病例同步、索引和召回 | 8765 |
| `case-experience-engine/` | 病例比较、经验问答和页面 | 8776 |

## 安装与启动

用 Python 3.12。在**每个服务自己的目录**中单独安装。使用可编辑安装，让匹配服务从当前项目目录加载配置，同时提供命令行入口。

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-build.lock -r requirements.lock
.venv/bin/python -m pip install --no-build-isolation --no-deps -e .
cp -n .env.example .env
```

把目标环境的配置填入各自的 `.env`。正式运行需要上游病历 MySQL、匹配服务自己的状态 MySQL、已有或拟构建的 Qdrant 索引，以及部署所用的模型接口。已有索引的路径、集合、模型和模型版本应沿用目标部署对应的配置。两服务分别启动，先匹配服务，再经验服务。

| 服务目录 | 启动命令 | 健康检查 |
| --- | --- | --- |
| `clinical-trajectory-matcher/` | `.venv/bin/clinical-matcher serve` | `http://127.0.0.1:8765/api/healthz` |
| `case-experience-engine/` | `./start.sh` | `http://127.0.0.1:8776/healthz` |

只想本地看页面时，可在经验服务目录运行 `./start.sh --demo`，由服务生成合成样例，无需连接正式依赖。

## 随服务保留的辅助入口

- 匹配服务的 `scripts/nightly_backfill.py` 与 `scripts/build_updated_patients.py` 用于已有索引的增量维护。按目标环境的现有调度方式和目录配置接入。
- 经验服务的 `server/gateway.py` 是旧式原始病历 SSH 接入用的可选网关。当前 ICU 摘要模式使用数据库配置。

凭据、数据库、索引、患者资料、运行日志、实验、交付档案和测试工程存放在运行目录之外。运行中的本地数据与留档目录由服务按配置使用。

## 交付复核

从解压后的仓库根目录执行。第一条仅校验仓库，第二条附加验证两份内部附件，参数替换为本机路径。

```sh
python3 复验脚本/核对交付.py
python3 复验脚本/核对交付.py /path/to/病历召回与案例经验包系统-交付包-20261218.zip /path/to/receipts.tgz
```

向项目交付负责人通过内部授权渠道领取 verification.json 所列的两份附件。原 ZIP 提供历史材料，receipts.tgz 提供前期专项日志。以本仓库源码为准，勿用历史 ZIP 中的源码覆盖。先验哈希，再在授权环境解压。两份附件均未上传 GitHub。

源码安装从 源码/ 下各服务目录开始。专项测试命令见服务器验证记录/验证摘要.md。复验脚本/cache.py 与 hints.py 依赖原服务器的隔离运行目录，分别用匹配和经验服务的 Python 环境执行。probe.py 会调用已配置的模型，仅适合授权服务器。三个历史辅助脚本中的内部地址已替换为回环地址，执行历史实验前按环境配置。

## 最新服务器回归范围

在各服务独立测试环境安装相应测试依赖，按服务目录分别运行。使用专用测试数据库及隔离索引。

- 经验服务运行 `PYTHONPATH=src python -m pytest -q tests`
- 匹配服务运行 `PYTHONPATH=src python -m pytest -q tests/test_experience_recall.py tests/test_broad_experience_recall.py tests/test_query_memory.py tests/test_ranking.py tests/test_retrieval_audit.py`

[查看测速条件与统计](服务器验证记录/重复召回与决策覆盖/)
