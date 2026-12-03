# Windows / Conda 本地适配

本仓库包含 1103 学习包源码，以及 Windows、Conda、Docker 和硅基流动的本地适配。原包说明见 README.md。原模型、检索与预算配置备份保存在 config/*original.yaml。

## 上传范围

- 包含应用源码、评测工具、原始评测结果、法规资料与 database/ 下的压缩快照。
- 不包含 .env、数据库密码、系统访问 Key、运行日志、本机评测记录与本机生成的向量。
- 不包含超过 GitHub 单文件限制的 data/cache/local_mirror.sqlite；默认使用 MySQL。
- MANIFEST.json 是原始交付包的清单，不是当前 Git 仓库的校验清单。

## 环境与启动

```powershell
conda create -n yingji1103 python=3.12 pip -y
conda activate yingji1103
python -m pip install -r requirements-windows.txt
python -m pip install -r evals/requirements.txt
Copy-Item .env.example .env
Copy-Item evals/.env.example evals/.env
```

填写自己的模型密钥及数据库连接信息。config/models.yaml 当前采用硅基流动 Qwen/Qwen3-30B-A3B-Instruct-2507；不能仅设置 LLM_MODEL 来覆盖所有路由。

本机 Docker MySQL 配置位于 deploy/local/compose.yaml。首次使用前创建 deploy/local/.env.local，设置 MYSQL_ROOT_PASSWORD；复制 db/bootstrap.sql 为 deploy/local/bootstrap.local.sql，替换三个占位密码。通过宿主机访问容器时，将其中账号的 @'localhost' 改为 @'%'，服务端口只绑定本机。对应密码同时填写到应用 .env。数据卷首次初始化时会自动导入业务压缩快照。

```powershell
.\start-services-windows.ps1
python scripts/init_ops_db.py
python scripts/manage_api_keys.py create --tenant learning --role developer --description learning
.\start-windows.ps1
```

start-services-windows.ps1 要求 Docker Desktop 已启动，并会启动 MySQL 与独立的 Milvus 本地容器。它不生成缺失的账号配置。

访问 http://127.0.0.1:8000，将生成的系统访问 Key（key_id:key_secret）填入页面右上角。模型平台密钥只填写在后端 .env。

## 法规索引

原始快照使用百炼 text-embedding-v3（1024 维）。如果继续使用百炼，按 README.md 恢复原始向量。

使用硅基流动时，可以先显式设置 RAG_VECTOR_ENABLED=0，使用包内 BM25。重排配置当前使用 openai 风格接口，需设置 RERANK_API_BASE=https://api.siliconflow.cn/v1、RERANK_MODEL=BAAI/bge-reranker-v2-m3；密钥默认沿用 OPENAI_API_KEY。

如果要建立硅基流动向量索引，先配置 Milvus 凭据 RAG_MILVUS_TOKEN，然后运行：

```powershell
python scripts/prepare_siliconflow_vectors.py
```

该命令通过模型 API 生成 601 条向量，会产生模型调用费用；目标集合存在时拒绝覆盖。成功后设置以下配置并重启应用：

```dotenv
EMBEDDING_MODEL=Qwen/Qwen3-Embedding-0.6B
EMBEDDING_DIMENSION=1024
RAG_COLLECTION=regulations_siliconflow_local
RAG_DATA_DIR=./data/regulations_siliconflow_local
RAG_VECTOR_ENABLED=1
```

## 验证与限制

Windows 依赖安装、10 项离线回归、MySQL 17 张表和 676,772 行、企业数量 163、法规混合召回与重排均已完成本机检查。单题调试评测不代表完整评测结果。

本地配置将 Agent 单步等待调整为 40 秒、总预算调整为 90 秒。多轮追问仍出现过模型参数不符合工具约定及超时；尚未完成稳定性修复。

评测平台可通过 .\start-windows.ps1 -Evaluation 启动，地址为 http://127.0.0.1:8100。
