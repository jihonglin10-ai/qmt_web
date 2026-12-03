<div align="center">

# QuantPulse · 量化研究终端

**把「专业但小众」的量化平台，做成浏览器里就能用的一个网站。**

本地 DAT 直读 / 免费在线源 → 因子挖掘与检验 → 成本后组合回测 → 自配 AI 写策略

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![pandas](https://img.shields.io/badge/pandas-2.x-150458?logo=pandas&logoColor=white)](https://pandas.pydata.org/)
[![MySQL](https://img.shields.io/badge/MySQL-8.0%2B%20%7C%20SQLite-4479A1?logo=mysql&logoColor=white)](#二用-mysql可选)
[![License](https://img.shields.io/badge/License-MIT-22c55e)](LICENSE)
[![零构建链](https://img.shields.io/badge/frontend-zero%20build-a855f7)](#八目录结构)
[![本地优先](https://img.shields.io/badge/data-stays%20local-06b6d4)](#五多用户隔离v11)

<sub>全部功能跑在本机 · 数据不出本地 · 游客模式免注册可用 · 前端零构建链（原生 ES Module + Canvas 自绘）</sub>

<img src="docs/screenshots/02-dashboard.png" width="880" alt="QuantPulse 总览页">

</div>

> ### ⚠️ 这是研究工具，不是投资建议
>
> 本仓库是**工具**，不含任何可盈利的交易策略。内置的因子是教科书级通用因子
> （动量、反转、波动率、流动性等），回测默认参数是**中性玩具档位**，只为让你
> 点一下就有结果，**不代表任何人的实盘参数**。
>
> 回测跑出来的数字**不是**未来的收益预期。请务必先读
> [已知限制](#十一已知限制) —— 生存者偏差、复权口径、单边撮合假设都在那里写明。
> 用真金白银之前，先小额、先纸上跑、先自己核对一遍撮合逻辑。
>
> 数据来源是公开免费接口，可能变更、限流或数据有误；**数据正确性不由本项目保证**。
> 本项目按 MIT 协议「按现状」提供，不附带任何担保。

---

## 目录

| 章节 | 你会看到 |
| :--- | :--- |
| [它是怎么跑起来的](#它是怎么跑起来的) | 一张架构图看懂数据流向 |
| [一、快速开始](#一快速开始) | 三条命令跑起来，30 秒进入终端 |
| [二、用 MySQL](#二用-mysql可选) | 建库建表、连接配置、SQLite 迁移 |
| [三、数据从哪来](#三数据从哪来) | 免费在线源、iQuant DAT 直读、CSV 上传 |
| [四、九个页面在做什么](#四九个页面在做什么) | 总览 / 数据仓库 / 数据体检 / 因子实验室 / 回测台 / 行情 / 策略 / 持仓 / AI |
| [五、多用户隔离](#五多用户隔离v11) | 每个账号的数据互不可见，怎么保证的 |
| [五之二、游客模式](#五之二游客模式v111) | 不注册也能用全部功能，数据到期自动清 |
| [六、交易链路](#六交易链路v12-新增) | **下单通道 / 策略表单 / 七道风控 / PIT / 数据体检** |
| [七、表达式语言速查](#七表达式语言速查) | 因子表达式怎么写，算子全表 |
| [八、目录结构](#八目录结构) | 每个文件负责什么 |
| [九、DAT 二进制格式](#九dat-二进制格式给要改解析器的人) | 国信本地数据文件结构 |
| [十、自检脚本](#十自检脚本) | 四个脚本，改完代码跑一遍 |
| [十一、已知限制](#十一已知限制) | **上线前必读**：偏差、口径、假设 |
| [十二、下一步](#十二下一步可以做什么) | 项目还能往哪走 |

> 后端实现细节（连接池、表达式 AST 白名单、回测四条铁律、安全矩阵）单独放在
> **[BACKEND.md](BACKEND.md)**，这里只讲「怎么用」。

---

## 它是怎么跑起来的

```mermaid
flowchart LR
    subgraph SRC["数据入口"]
        A1["国信 DAT<br/>本地二进制"]
        A2["免费在线源<br/>东财 / 搜狐"]
        A3["CSV<br/>自有数据"]
    end

    subgraph ENG["引擎层 Python"]
        B1["数据装载<br/>统一为 Panel"]
        B2["表达式引擎<br/>AST 白名单"]
        B3["因子评估<br/>Rank IC / NW-t"]
        B4["组合回测<br/>T 收盘 → T+1 开盘"]
    end

    subgraph STO["数据层"]
        C1[("MySQL / SQLite<br/>账号·数据集·因子·回测")]
        C2["storage/<br/>DAT 缓存·加密密钥"]
    end

    subgraph UI["界面 零构建链"]
        D1["原生 ES Module"]
        D2["Canvas 自绘图表"]
    end

    A1 & A2 & A3 --> B1
    B1 --> B2 --> B3 --> B4
    B1 <-.-> C2
    B2 & B3 & B4 <-.-> C1
    B3 & B4 --> D2
    C1 <-.-> D1
    D1 --> D2

    style B1 fill:#0ea5e9,color:#ffffff
    style B2 fill:#8b5cf6,color:#ffffff
    style B3 fill:#ec4899,color:#ffffff
    style B4 fill:#f59e0b,color:#ffffff
```

一句话：**数据进来先归一成一张面板，之后所有计算都在这张面板上做**。
因子表达式不会碰原始文件，回测也不会——它们只读面板，所以不同数据源的行为完全一致。

---

## 一、快速开始

```bash
# 1. 装依赖（建议 Python 3.10+）
pip install -r requirements.txt

# 2. 配置（可选，一次就好）
cp .env.example .env      # Windows: copy .env.example .env
#   想用 MySQL 就打开 .env 里的那几行；想留 SQLite 什么都不用改
#   也可以让程序帮你写：python run.py --db mysql --mysql-password 你的密码 --write-env

# 3. 启动
python run.py

# 4. 打开浏览器 → 注册账号 → 进入终端
#    http://127.0.0.1:8899
```

**先体检再启动**（连不上库时会明确告诉你卡在哪一步，不用翻日志猜）：

```bash
python run.py --check
```

**第一次打开会看到登录页**。默认开放注册，填用户名（3-32 字符）+ 密码（≥8 位，字母数字混合）
即可创建账号；密码用 PBKDF2-SHA256（26 万轮）加盐哈希存储，明文不落盘。
注册完会**自动带上 14 个内置因子**，进「因子实验室」就能直接用，不会有空荡荡的陌生感。

> 如果数据库是从 v1.0 的老库升级来的，旧数据会自动归到一个名为 `system` 的**承接账号**下
> （用户名 `system` 不可登录，仅用于保留历史归属），不会丢数据。

启动参数：

| 参数 | 说明 |
|---|---|
| `--host 0.0.0.0` | 允许局域网内其它设备访问（默认只监听 127.0.0.1） |
| `--port 9000` | 换端口（默认 8899） |
| `--db mysql\|sqlite` | 本次强制换后端，不改 `.env` |
| `--mysql-host/-port/-user/-password/-db` | 临时覆盖连接参数（不落盘） |
| `--check` | 只体检配置与数据库连通性，不启动服务 |
| `--write-env` | 把上面的数据库参数写进 `.env` 后退出 |
| `--reload` | 开发模式，改代码自动重启 |

> ⚠️ 请不要用 `--workers > 1`。任务队列是**进程内线程池**，多进程会导致
> 任务状态与面板缓存不同步。

### 配置从哪读（优先级从高到低）

1. **命令行参数** —— `python run.py --db mysql --mysql-password xxx`
2. **shell 环境变量** —— `QP_DB_BACKEND=mysql python run.py`
3. **项目根目录的 `.env`** —— 日常就靠它，写完不用每次敲
4. 代码里的默认值

`.env` 已被 `.gitignore` 排除，密码不会进版本库。改完服务要**重启**才生效。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `QP_DB_BACKEND` | `sqlite` | `sqlite` 或 `mysql`；写错值或 MySQL 缺密码会**启动即失败**，不静默降级 |
| `QP_MYSQL_HOST` | `127.0.0.1` | MySQL 主机 |
| `QP_MYSQL_PORT` | `3306` | MySQL 端口 |
| `QP_MYSQL_USER` | `root` | MySQL 用户 |
| `QP_MYSQL_PASSWORD` | *（空）* | MySQL 密码；选 mysql 后端时必须填 |
| `QP_MYSQL_DB` | `quantpulse` | 库名，不存在会自动建 |
| `QP_MYSQL_POOL` | `8` | 连接池大小（1~64） |
| `QP_IQUANT_DATADIR` | `D:/国信iQuant策略交易平台/datadir` | iQuant 本地数据目录 |
| `QP_STORAGE` | `./storage` | 数据集/因子/回测/密钥存放根目录 |
| `QP_IMPORT_MAX` | `0`（全部） | 单次导入的标的数量上限 |
| `QP_IMPORT_WORKERS` | `8` | 导入并发线程数 |
| `QP_ALLOW_REGISTER` | `true` | 设为 `false` 关闭注册（账号只能由管理员开） |
| `QP_TOKEN_TTL_HOURS` | `168` | 登录有效期（7 天） |
| `QP_SOURCE_WORKERS` | `4` | 拉在线数据源的并发数 |
| `QP_SOURCE_DELAY` | `0.12` | 每次请求之间的间隔（秒），太激进会被限流 |

---

## 二、用 MySQL（可选）

**默认用 SQLite**（零安装，一个 `.db` 文件，适合单机自用）。
要多用户、要并发、要备份迁移，就切 MySQL：

### 1. 装 MySQL

Windows 装 [MySQL Community Server](https://dev.mysql.com/downloads/mysql/) 或用 Docker：

```bash
docker run -d --name qp-mysql -p 3306:3306 \
  -e MYSQL_ROOT_PASSWORD=换成强密码 \
  -e MYSQL_DATABASE=quantpulse \
  mysql:8.0 --character-set-server=utf8mb4
```

### 2. 建库建表（二选一）

- **让程序自己建**：给应用账号 `CREATE DATABASE` 权限，启动时自动建库建表。
- **手工建**（推荐生产）：

  ```bash
  mysql -u root -p < scripts/mysql_init.sql
  ```

  `scripts/mysql_init.sql` 与 `app/core/db.py` 里的 `MYSQL_DDL` **逐字段一致**，
  有 `scripts/check_ddl_parity.py` 卡住任何漂移（见自检脚本一节）。

### 3. 配好连接并启动

**推荐**：写进 `.env`，一次配置长期有效（让程序帮你写也行）：

```bash
python run.py --db mysql --mysql-host localhost --mysql-port 3306 \
              --mysql-user root --mysql-password 你的密码 --write-env
python run.py          # 以后直接这样启动
```

或者手工编辑 `.env`：

```ini
QP_DB_BACKEND=mysql
QP_MYSQL_HOST=localhost
QP_MYSQL_PORT=3306
QP_MYSQL_USER=root
QP_MYSQL_PASSWORD=你的密码
QP_MYSQL_DB=quantpulse
```

临时试一次不想落盘，就用命令行参数或 shell 变量（优先级更高，不覆盖 `.env`）：

```bash
python run.py --db mysql --mysql-password 你的密码
# 或
QP_MYSQL_PASSWORD=你的密码 python run.py
```

启动日志会打印实际连上的后端与**配置来源**：

```
数据库    mysql://root@localhost:3306/quantpulse    (来源 .env)
```

来源只有四种：`命令行` / `环境变量` / `.env` / `默认值`。连错库时看这一行就能定位。

> **连接失败不静默降级**。如果 MySQL 连不上，进程会直接报错退出，
> 而不是偷偷退回 SQLite —— 那样你会在"以为在用 MySQL"的情况下把数据写进本地文件，
> 是最难排查的一类事故。

**本地已验证环境**（本机实测通过，可作参考基线）：

| 项 | 值 |
|---|---|
| MySQL 服务名 | `MySQL2610` |
| 版本 | 26.10.0 |
| 连接 | `root@localhost:3306`，库 `quantpulse` |
| 字符集 | `utf8mb4`（中文用户名、emoji、中文数据集名写读一致） |
| 连接池 | 8；60 请求 / 20 并发实测 0.40s 全 200，`Threads_connected=9` 无泄漏 |

### 4. SQLite → MySQL 迁移

两个后端的表结构一致，逐表搬即可：

```bash
# 1) 在 MySQL 侧建好空库（上面的 mysql_init.sql）
# 2) 从 SQLite 导出
sqlite3 storage/quantpulse.db ".mode insert" \
  "select * from users" > users.sql
# ……对 datasets / symbols / factors / backtests / ai_configs / tasks 重复
# 3) 导入 MySQL（去掉 sqlite3 特有的引号写法后）
mysql -u quantpulse -p quantpulse < users.sql
```

数据集本体（parquet 行情文件）在 `storage/datasets/` 下，**与数据库无关**，
直接整目录拷过去即可，`root` 字段记的是相对路径所以不用改。

---

## 三、数据从哪来

### 1. 免费在线数据源（无需 iQuant）

数据仓库页的「在线数据源」标签：

| 源 | 能拿到什么 | 说明 |
|---|---|---|
| **东方财富** | 日线，**可直接给前复权/后复权价** | 字段最全（含成交额、振幅、涨跌幅、换手率） |
| **搜狐** | 日线，**只有不复权价** | 东财被限流时自动切；复权由系统用东财分红事件自算 |
| **自动（auto）** | 先东财，失败切搜狐 | 默认策略，单只失败不影响整批 |

支持 `600000` / `600000.SH` / `sh600000` 三种代码写法；沪深京 A 股均可。
页面上有「试拉一只」按钮，先看几根 K 线确认代码写对了，再批量导入。

> ⚠️ **长周期回测必读**：在线源只能拉到"当前还在交易"的票，**天然存在生存者偏差**，
> 任何 5 年以上全市场回测的结论都会偏乐观。要做严谨的十年回测，
> 请用 iQuant datadir 那种含退市票的完整历史数据。
> 复权口径会如实写进数据集的 `meta.adj_note`，永远不装作已复权。

### 2. iQuant 本地 DAT

填 `datadir` 路径 → ① 预检目录 → ② 开始导入。
自动识别沪深京 A 股主体（排除指数、B 股、基金、期货），
用东财分红事件**自算前复权因子**（送转、派息都算进去）。

### 3. 上传 CSV

没有 iQuant 也能用。
长表 `date,code,open,high,low,close,volume,amount`；
宽表（首列日期，其余每列一个标的的收盘价）仅支持收益类因子。

---

## 四、九个页面在做什么

### 1. 总览 DASHBOARD
数据集状态、全市场成交额走势、数据口径说明（复权方式、区间、行数、解析失败数）、
因子库速览。**"数据口径"卡片是给自己看的护栏**：回测结论能不能信，先看这里。

<img src="docs/screenshots/02-dashboard.png" width="820" alt="总览页">

### 2. 数据仓库 DATA VAULT

三个标签页：**在线数据源 / 本地 DAT / 上传 CSV**，下方是数据集管理
（来源标签、复权口径、体积、设为当前、删除）。

### 3. 因子实验室 FACTOR LAB

<img src="docs/screenshots/03-factor-lab.png" width="820" alt="因子实验室">

- **表达式构建器**：写一行表达式（如 `-DELTA(close,20)/DELAY(close,20)`），
  校验语法、试算、存入因子库。
- **批量评估**：对多个因子一次算完 IC / IC_IR / Newey-West t / **去通胀 t** /
  分层收益 / IC 衰减，并按状态机给出 `ACTIVE / WATCH / WEAK / DECAYED` 判读。
- **因子库**：可编辑、评估、删除。每个账号有自己独立的一份因子库。

评估口径（这几点决定了结论可不可信）：

| 指标 | 口径 |
|---|---|
| Rank IC | 逐日 Spearman 相关，**先按可交易掩码过滤再排序** |
| NW-t | Newey-West 修正，滞后 2×horizon（IC 序列自相关很重，普通 t 会虚高） |
| 去通胀 t | `NW-t − E[max t \| N]`，N = 本轮试过的因子数。**这个才是过拟合护栏** |
| 可交易掩码 | 价 ≥ 1 元、20 日均额 ≥ 1000 万、K 线 ≥ 60 根（**与回测共用同一套默认档位**） |
| forward return | T 收盘信号 → T+1 开盘买入 → T+1+h 开盘卖出 |

### 4. 回测工作台 BACKTEST

<img src="docs/screenshots/04-backtest.png" width="820" alt="回测工作台">

参数面板覆盖：资金 / 持仓数 / 调仓间隔 / 持仓上限 / 权重方式（等权、按分数、逆波动）/
交易成本（佣金、印花税、滑点）/ 风控（止损、止盈、移动止盈）/ 可交易过滤 /
指数弱市降仓 / 日期区间。

结果给出 8 个 KPI + 净值曲线 + 回撤曲线 + 逐年柱图 + 月度热力图 + 交易明细，
并可让 AI 解读这份结果。

支持深链接：`#/backtest?id=bt_xxxx` 直接打开某次历史回测的结果，
便于把结论发给别人。

**成交模型（无未来函数）**：
- 信号在 **T 收盘**计算 → 订单在 **T+1 开盘**成交，绝不使用当日或未来信息。
- 停牌标的下单自动顺延到下一个可交易日。
- 调仓只做差额调整（超配减仓、不足加仓），**不会整体平掉再买**——那会凭空多付一轮成本。
- 换手率按**成交额**统计，不是按笔数估算。

### 5. AI 助手 AI COPILOT

<img src="docs/screenshots/05-ai.png" width="820" alt="AI 助手">

填入任意 OpenAI 兼容服务商的 `base_url / model / api_key`（内置 OpenAI、DeepSeek、
Moonshot、通义千问、智谱 GLM、本地 Ollama 六个预设），就能：

1. 用自然语言描述想法 → 生成若干候选因子表达式；
2. 生成的表达式**先过 AST 白名单校验 + 真实数据试算**，报错会自动让模型修一次；
3. 直接存库、评 IC、或拉去回测。

**职责边界（重要）**：AI 只负责"翻译想法成表达式"，
**所有数字（IC、收益、回撤）都由本地引擎算**，不让模型编造业绩。

API Key 用 Fernet 对称加密后存在 `storage/keys/`，不回传到任何地方。
**每个账号配自己的 key，成本各付各的，互相看不到。**

### 6. 数据体检 DATA AUDIT

导入数据后的第一站。六项检查告诉你「这份数据能不能用来回测」，
以及 PIT 财务库的同步状态。详见 [第六章](#六交易链路v12-新增)。

### 7. 行情 MARKET

市场概览（涨跌家数 / 成交额 / 近 20 日中位涨幅）、标的搜索、日 K 与成交量。
**先读本地数据集，本地没有再走在线源** —— 本地口径明确且零延迟，
在线源会标注「延迟行情」，不假装是实时。

### 8. 策略运行 STRATEGY

两张页签：**策略列表**（新建 / 编辑 / 预览 / 启用 / 立即运行 / 删除）与
**下单通道**（纸面 / QMT 桥 / HTTP，含自检与重置）。

策略用表单配置，不用写代码。「预览」会算出今天的目标持仓与委托清单并标注
风控是否放行，**不落库、不下单**；「立即运行」会要求勾选确认，
不勾选一律按空跑处理。

### 9. 持仓委托 PORTFOLIO

按通道查看：可用资金 / 总权益 / 持仓市值 / 仓位占比，持仓明细（成本含费用、
浮盈亏），委托记录（状态与回报），运行流水（只增不改，含风控拦截原因）。

---

## 五、多用户隔离（v1.1）

一套实例可以给多人用，账号之间**互不可见**：

| 资源 | 隔离方式 |
|---|---|
| 数据集 | 列表按 `user_id` 过滤；拿别人的 `ds_id` 直接查 → 404 |
| 因子库 | 每个账号独立一份，内置因子也要各自「载入」 |
| 回测记录 | 同上，`GET /backtests/{id}` 会校验归属 |
| AI 配置 | 各自加密存储，列表接口不回传明文 key |
| 异步任务 | 任务表带 `user_id`，轮询别人的 task_id → 404 |

实现要点：**归属校验放在 SQL 的 `WHERE user_id=?` 里**，不依赖调用方记得判断。
`db.get_dataset(ds_id, user_id)` 这类函数签名强制带用户，漏传就会查不到数据，
而不是"能查到"——错的方向是安全的那一边。

认证：JWT（HS256，手写实现），**先验签再解 JSON**，`hmac.compare_digest` 防时序侧信道。
密钥首次启动自动生成到 `storage/keys/jwt.key`（权限 600）。
登录失败时无论"用户不存在"还是"密码错误"都返回同样的 401，避免账号枚举。

**关掉注册**（部署给固定几个人用时）：

```bash
export QP_ALLOW_REGISTER=false
```

之后账号只能管理员在 `POST /api/admin/users` 相关接口开，或直接往 `users` 表插
（密码哈希用 `app.core.auth.hash_password` 生成）。

> 安全边界要说清楚：这是**单机自用**的隔离，防的是"同机多用户互相看不到"，
> 不是公网多租户。暴露到公网前请至少：① 关注册；② 前面挂 HTTPS 反代；
> ③ 限制 IP；④ 定期备份 `storage/`。

---

## 五之二、游客模式（v1.1.1）

登录页多了一个「⚡ 游客体验 · 无需注册」按钮。点下去**直接进主界面，
功能与注册用户完全一致**——建数据集、挖因子、跑回测、配 AI，一个都不少。

<img src="docs/screenshots/01-login.png" width="820" alt="登录页：游客体验入口">

### 做法：一次性临时账号，不是共用 demo 号

有两条路可选，这里走的是 A 而没走 B：

| 方案 | 隔离 | 代价 |
|---|---|---|
| **A. 每个游客开一个一次性账号**（已采用） | 天然隔离，43 处 `user_id` 过滤逻辑一行都不用改 | 每人一份数据副本，要配并发上限 + TTL |
| B. 所有人共用一个 demo 账号 | 零成本 | 互看互删，谁都能把别人正在跑的数据删掉 |

A 方案的关键约束是**游客永不设密码**：创建时用 `secrets.token_urlsafe(32)`
生成随机原文算一次 PBKDF2，然后把原文当场丢弃。这个账号因此**永远无法通过
登录接口进入**，只能凭当场签发的那枚 token 使用——密码学意义上等于单向门。

### 三个阀门

游客放开的是功能，收紧的是资源。默认值都在 `app/config.py`：

| 变量 | 默认 | 作用 |
|---|---|---|
| `QP_ALLOW_GUEST` | `1` | 总开关。关掉后登录页不再显示游客入口 |
| `QP_GUEST_TTL_HOURS` | `12` | 账号存活时长。到期后后台线程（60s 一轮）删号并清数据目录 |
| `QP_GUEST_MAX` | `20` | 同时在线的游客数上限。满了返回 **429** |
| `QP_GUEST_MAX_DATASETS` | `3` | 单人最多保留几个数据集 |
| `QP_GUEST_MAX_SYMBOLS` | `120` | 单次在线拉取的标的数上限（正式账号 3000） |

数据集配额算的是「**已入库数 + 在途导入任务数**」。导入是异步的，提交那一刻
`datasets` 表还没有新行；若只数已入库数量，连点几次「导入」就能同时挂起多个
任务、跑完必然越限（典型 TOCTOU）。所以在提交阶段就把 `queued/running` 的
导入任务计入——这一点由 `scripts/check_guest.py` 的「连续提交导入」用例守住。

名额满了不必干等：`create_guest()` 会先跑一次 `sweep_once()` 回收过期账号，
有一个到期就能立刻腾出位置。

### 开场送一份演示数据

游客面对空白工作台不会用，但让他等 40 秒拉数据又太慢。解法是把一份现成数据集
**复制**给他（`shutil.copytree`，不是硬链接——删游客时 `rmtree` 会连带废掉源文件）。
设置方法：

```bash
# 1) 把某个用户的数据集转到 system 名下，当作模板（并写进 .env）
python -m scripts.make_guest_seed --from-user <用户名> --ds ds_xxxxxxxxxxxx

# 2) 看看现在配的是哪个、有多少游客
python -m scripts.make_guest_seed --show

# 3) 不想要模板了
python -m scripts.make_guest_seed --clear
```

`system` 是个**占位账号**，同样用单向密码锁死、不可登录，专门用来持有模板数据。
模板 id 落到 `.env` 的 `QP_GUEST_SEED_DATASET`；留空则游客从空白开始。

### 游客不能做什么

- 改密码 → 403（没有密码可改）
- 注册 `guest` 开头的用户名 → 400（前缀系统保留）
- 超出配额建数据集 / 拉标的 → 403，并提示注册后解除

### 回归

游客相关改动跑这一条，别靠手点：

```bash
python -m scripts.check_guest
```

覆盖开通、A/B 隔离、越权（读/删/回测 404）、功能完整性（真跑因子评估与回测）、
三项配额、路径穿越限定、`purge` 不留孤儿目录，共 30+ 条断言。

---

## 六、交易链路（v1.2 新增）

研究做完，下一步是「让它每天自己跑」。这一章讲清楚跑起来之后会发生什么。

### 1. 三种下单通道，可插拔

策略层只认一个抽象接口，换券商是加一个文件，不改策略代码。

| 通道 | 干什么 | 会碰真钱吗 |
|---|---|---|
| **纸面账户** `paper` | 本地记账、按滑点撮合 | **不会**，永远模拟 |
| **QMT 本地桥** `qmt_bridge` | 写 `signals.json`，由本机 iQuant 执行器下单 | 会（需平台跑「模型交易 + 实盘」） |
| **通用 HTTP** `http` | POST 到你自己的下单服务，报文映射可配 | 会（需对方实现） |

**所有通道默认「空跑」**。真下单要同时满足两件事：通道配置里关掉空跑
**并且** 运行策略时勾选确认框。少一个都只算不下单 —— 这是刻意的，
因为「误点一下就把钱打出去」是不可接受的失败模式。

QMT 桥用的是 `iq-agent-bridge/1.0` 协议，三个坑已经踩平并写进代码：
`seq` 必须与平台 `executor_state.json` 的 `last_seq` 取大值 +1（只读
`signals.json` 会导致**永远被判 seq 未递增而静默拒单**）、`expires_at` 必填
（防平台重启后执行昨天的信号）、`HALT` 文件存在时绝不写信号。

### 2. 策略就是一张表单

不用写代码。配置项：

```
标的范围   板块（主板/创业板/科创板/北交所）· 价格下限 · 成交额下限 · 上市天数
因子       一行一个表达式 + 权重 + 方向（越大越好 / 越小越好）
组合       持仓数 · 权重方式（等权 / 按分数 / 逆波动）
调仓       每 N 个交易日
风控       单票上限 · 现金缓冲 · 回撤熔断线
```

信号口径与回测**共用同一处实现**（`evaluate.tradable_mask` + `expression.evaluate`），
不是各写一套 —— 否则回测和实盘的结论会悄悄对不上，而且永远不会报错。

### 3. 七道风控闸门

| # | 闸门 | 触发后果 |
|---|---|---|
| 1 | 急停（HALT 文件 / 熔断冷却） | 全部拒单 |
| 2 | 交易时段（09:30-11:30 / 13:00-15:00） | 全部拒单 |
| 3 | 回撤熔断（净值相对峰值） | 停止买入 + 冷却 30 分钟 |
| 4 | 板块权限 | 该笔拒单 |
| 5 | 单票权重上限 | 该笔拒单 |
| 6 | 单笔金额上限（防手滑） | 该笔拒单 |
| 7 | 现金校验（含缓冲） | 该笔拒单 |

**闸门只拦买入**。卖出永远放行 —— 卖不出去比卖便宜更危险，尤其是止损的时候。

### 4. 三个不显眼但很要命的实现细节

**① 先落状态，再下单。**
调仓是逐票长过程，进程随时可能被打断。等全部下完才记「今天跑过了」，
重启后会以为什么都没做而**再下一整轮**。先写状态：最坏是「后半程没买完」，
下一轮差额对账会补上，绝不会多买一轮。

**② 目标持仓只定稿一次，买卖共用。**
曾经把「剔除买不起一手的标的」只放在买入段，结果卖出按 25% 的原始权重减仓、
买入按 33% 的归一权重加仓 —— 同一轮里先卖后买，凭空多付一轮成本。
现在先算 `final`，再同时驱动卖出和买入。

**③ 小资金必须剔除「买不起一手」的标的并重新分配权重。**
4 只各 25%，其中茅台一手 15 万买不起 —— 钱会闲置在现金里，
你以为满仓，实际只有 68%。现在会把它的权重按比例分给可买标的，
并在预览里明确告诉你剔除了谁、为什么。

实测：连续两轮 `force` 重跑，第二轮 **0 委托** —— 这是「不churn」的直接证据。

### 5. PIT 财务数据（防未来函数）

财报有**报告期**和**公告日**两个时间，差近四个月。用报告期当「可用日」，
等于在 1 月就知道了 4 月才公布的净利润 —— 回测曲线会非常漂亮，实盘一分钱赚不到。

`app/core/pit.py` 只用 `avail_date <= T` 的记录，取其中报告期最新的一条；
公告日缺失时退回**法定披露截止日 +1 天**（年报/Q1 → 5/1，H1 → 9/1，Q3 → 11/1），
方向永远是「晚知道」，不会「早知道」。

已知限制也写在文件头：公告日只反映首次披露，更正/追溯调整无法还原；
退市股不在当期列表里，历史横截面仍有轻微生存者偏差。

### 6. 数据体检：先证明数据可信，再谈回测

六项检查，每项都给「命中多少处 / 严重程度 / 能不能继续用」：

1. **OHLC 自洽**：high ≥ low、close ∈ [low, high]
2. **VWAP 落区间**：`amount/(volume×100)` 应落在当日 [low, high] 内
3. **价格跳变**：单日 |涨跌| > 21%（A 股有涨跌停，超过基本是未复权或脏数据）
4. **停牌识别**：零成交占比
5. **覆盖度**：每只票有效天数 / 全区间天数
6. **日期连续性**：重复日期、超过 15 天的缺口（长假约 9-11 天，已在阈值内）

> **VWAP 检查有一个必须注意的口径**：`amount`/`volume` 是**不复权**的，
> 而价格可能是前复权。两者不在同一坐标系，直接比会 100% 误报。
> 代码里用 `F = raw_close/close` 把 high/low 还原到不复权口径再比。
> 实测某数据集直接比会报 78% 越界，还原后 **0 命中** —— 数据其实完全正常。

检验本身是可证伪的：注入「成交额×100」→ 判 bad；注入「high<low」→ 判 bad；
注入「3 倍跳变」→ 判 warn 并精确指出日期与标的。

---

## 七、表达式语言速查

完整文档在网站的「表达式手册」页，也可 `GET /api/reference` 取。

**字段**：`open high low close volume amount raw_close vwap returns logret turnover`

**时序算子**（只往回看，不可能有未来函数）：
`TS_MEAN/TS_SUM/TS_STD/TS_MAX/TS_MIN/TS_MEDIAN/TS_RANK/TS_SKEW/TS_KURT/TS_PRODUCT`
`DELTA/DELAY/REF/SLOPE/CORR/COV/EMA/SMA/MACD_DIF/MACD_DEA/RSI/KDJ_K/ATR/AMPLITUDE/BETA`

**横截面算子**（同一天内比较）：
`RANK/ZSCORE/CS_MAX/CS_MIN/SCALE/WINSOR/GROUP_MEAN/DEMEAN_BY`

**数学**：`ABS LOG EXP SQRT SIGN POW MAX MIN WHERE IF FILLNA CLIP COALESCE RATIO DIV`

**安全**：表达式走 AST 白名单遍历，**禁止**属性访问、下标、lambda、import、赋值。
所以 `close.__class__`、`__import__("os")` 这类写法会被直接拒绝。

示例：

```
-DELTA(close, 20) / DELAY(close, 20)      # 20 日反转
-TS_STD(returns, 60)                       # 60 日低波动
-CORR(RANK(volume), RANK(returns), 20)     # 量价背离
RANK(ZSCORE(TS_MEAN(amount, 20)))          # 成交额放大
-TS_MAX(high, 60) / close                  # 距 60 日高点
```

---

## 八、目录结构

> 想深入了解后端实现（启动时序、连接池、撮合铁律、安全边界），
> 见 **[BACKEND.md](BACKEND.md)** —— 每条结论都附实测命令。

```
quantpulse/
├─ run.py                    启动入口（--check / --write-env / --db）
├─ .env                      本地配置（★ 含密码，已被 .gitignore 排除）
├─ .env.example              配置模板
├─ .gitignore
├─ requirements.txt
├─ app/
│  ├─ main.py                FastAPI 应用 + 生命周期（含 DB 健康检查）
│  ├─ config.py              全局配置（命令行 > 环境变量 > .env > 默认值）
│  ├─ tasks.py               线程池任务队列（3 worker，按 user 隔离）
│  ├─ api/routes.py          全部 REST 接口（业务路由均挂 AUTH 依赖）
│  ├─ core/
│  │  ├─ dat_reader.py       iQuant/QMT .DAT 二进制解析（自包含）
│  │  ├─ dataset.py          导入 / 前复权 / 面板加载 / LRU 缓存
│  │  ├─ datasource.py       免费在线数据源适配（东财 / 搜狐 / 新浪 / 腾讯）
│  │  ├─ db.py               双后端元数据层（SQLite / MySQL）
│  │  ├─ auth.py             PBKDF2 哈希 + 手写 JWT + FastAPI 依赖
│  │  ├─ expression.py       表达式语言（AST 白名单）
│  │  ├─ evaluate.py         IC / 分层 / NW-t / 去通胀 t
│  │  ├─ backtest.py         成本后组合回测引擎
│  │  ├─ ai.py               OpenAI 兼容客户端 + 提示词
│  │  └─ crypto.py           API Key 加密
│  └─ static/                前端（HTML/CSS/ES Module，无构建）
│     ├─ index.html
│     ├─ css/main.css
│     └─ js/{core,charts,app}.js + js/views/*.js
├─ scripts/
│  ├─ mysql_init.sql          MySQL 建库建表（与代码 DDL 严格一致）
│  ├─ check_ddl_parity.py     校验两处 DDL 不漂移
│  ├─ check_auth_isolation.py 认证与多用户隔离回归
│  ├─ e2e_check.py            端到端联调（API 层回归）
│  ├─ bt_sensitivity.py       回测参数敏感度对比
│  └─ diag_bt_exec.py         执行层与纸面组合对照诊断
└─ storage/                   运行时数据（数据集、数据库、密钥）
```

---

## 九、DAT 二进制格式（给要改解析器的人）

iQuant/QMT 日线 `.DAT` = **72 字节文件头** + N×**64 字节**记录：

**行情段** `<8i>`：`[ts(int32, 北京零点)] [O] [H] [L] [C] [0] [vol(手)] [-1]`

**附加段** `<8i>`：`[amt_lo] [amt_hi] [oi] [1.0f] [1.0f] [0] [0] [tag]`

三个坑：

1. **价格要 ÷1000**（ETF 期权 ÷10000）。
2. **成交额是 int64 且低 32 位在前**：`amt = (hi 当作无符号 << 32) | (lo 当作无符号)`。
   按两个 int32 直接相加会得到垃圾数。
3. **DAT 存的是不复权价**。前复权因子要自己算：
   `f_e = (前收 − 每股现金) / (1 + 每股送转) / 前收`，再 `F(t) = ∏_{e>t} f_e`。
   事件源用东财 `RPT_SHAREBONUS_DET`（`ASSIGN_PROGRESS='实施分配'`），
   本地缓存 14 天，全市场一次拉完。

**东财 K 线字段顺序（极易读错，务必对着原始 JSON 核对）**：
`f51 日期, f52 开, f53 收, f54 高, f55 低, f56 量(手), f57 额(元), f58 振幅%, f59 涨跌幅%, f60 涨跌额, f61 换手率%`
—— **开在前，收紧跟其后，高在收之后**。按 OHLC 直觉读会把整行字段错位。

---

## 十、自检脚本

```bash
# 认证 + 多用户隔离回归（未登录拦截、跨账号越权、旧库迁移）
python -m scripts.check_auth_isolation

# 游客模式回归（开通 / 隔离 / 越权 / 功能完整 / 三项配额 / 目录限定 / 清理）
python -m scripts.check_guest

# DDL 一致性（代码 MYSQL_DDL vs scripts/mysql_init.sql）
python -m scripts.check_ddl_parity

# API 层端到端回归（导入→因子评估→回测）
python scripts/e2e_check.py

# 回测参数敏感度（全样本 / 近10年 / 近5年 三组对照）
python scripts/bt_sensitivity.py

# 执行层诊断：把「纸面组合」与「真实回测」逐期对照，用于定位引擎 bug
python scripts/diag_bt_exec.py
```

`diag_bt_exec.py` 的用法值得单独说：它用**完全相同**的打分逻辑做一个纯纸面组合
（选 top10 → 持有 N 日），再和真实回测的净值逐期比对。
两者差异突然变大，就说明执行层（下单、资金、记账）出了问题。
这套对照曾定位到一个真实 bug：买入时把「股」和「手」混用，
导致每次只买到目标的 1/100，回测年化被系统性压低近 10 个百分点。

---

## 十一、已知限制

- **生存者偏差**：在线数据源只能拉到当前仍在交易的票；本地 DAT 保留历史上存续过的标的，
  但**没有做 ST / 停牌状态的点对点标注**，退市前的状态无法完全还原。
  所以长周期回测结果偏乐观，别当实盘预期。
- **早期标的池小**：如果只导入了部分标的（比如 80 只），1998 年可能只有 20 只可选，
  此时 `top_n=10` 几乎等于买下整个可选池，回测结论没有参考价值。
  **要得到可信结论，先把全市场约 5600 只导进来。**
- **小池子的因子检验要打折看**：因子评估的「单日最少标的数」是按池子大小自适应的
  （`resolve_min_names`：`max(5, min(30, 池子×0.6))`，且不少于分层数×2）。
  十几只票也能跑出 IC，但横截面太窄时统计功效很弱，
  同样的 IC 在 500 只票的池子里可能并不显著。评估结果里的 `min_names`
  会如实告诉你这次用了多少票做截面。
- **免费源不稳定**：东财 `push2his` 会对高频访问的 IP 限流（实测出现过持续
  `RemoteDisconnected`），已内置持久连接复用 + 指数退避 + 搜狐兜底，
  但仍不保证随时可用。生产用途请自建落库。
- **多进程不安全**：任务队列在进程内，`--workers` 必须为 1。
- **隔离范围**：账号隔离是"单机多用户互不可见"，不是公网多租户级别的安全边界。

### 本轮修掉的四个真实 bug（记在这里，避免以后改回去）

1. **表达式不支持「面板 ÷ 常数」**。`amount / 1e8`、`close * 0.5` 这类最基础的写法
   原本会抛「需要面板数据，得到 float」，导致内置因子 **Amihud 非流动性永远 ERROR**。
   现在二元运算走 `_binop()`，支持面板⊕标量广播，除零仍转 NaN 不产生 inf。
2. **因子评估门槛写死 30 只**，十几只票的小池子全部 `INSUFFICIENT`，
   而"自己攒十几只票"正是个人用户的主场景。改为按池子自适应，并在结果里回传实际门槛。
3. **总览页指标重复计数**。「标的覆盖」用 `sum(n_codes)` 把同一只票在多个数据集里
   各数一次（实测 18 只显示成 26 只）；行数 `sum(n_rows)` 更是把重叠交易日反复累加。
   现在标的数用 `COUNT(DISTINCT code)` 跨集去重，行数只报当前选中数据集的真实值。
4. **因子评估与回测的股票池不是同一个**。评估侧默认「20 日均额 ≥ 2000 万、K 线 ≥ 240 根」，
   回测侧默认「≥ 1000 万、≥ 60 根」—— 于是会出现「IC 在 A 池算出显著，回测在 B 池里跑」，
   两个环节的结论根本不可比。现在两侧共用 `evaluate.DEFAULT_MIN_*` 一处常量，
   改一个数就同时生效，不会再漂移。

---

## 十二、下一步可以做什么

- 全市场数据导入（约 5600 只 A 股，16 核机器约 15-20 分钟）
- 在线源数据本地落库 + 增量更新（彻底摆脱限流问题）
- 因子正交化 / 行业中性化（需要行业分类数据）
- 组合层风险模型（协方差估计 + 风险预算）
- 参数寻优（网格 / 贝叶斯），但要**先解决多重检验问题**，否则只是批量过拟合

---

<div align="center">

### 为什么要做这个

国信 iQuant、迅投 QMT 这类平台能力很强，但**必须装在 Windows 上、绑定券商、写 Python 脚本**，
中间隔着一整套专业门槛。而大部分人的真实需求其实只有三步：
**拿自己的数据 → 试一个想法 → 看看扣完成本还剩多少**。

QuantPulse 就是把这三步搬到浏览器里。不联券商、不下单、不碰你的钱，
只做研究。数据留在你自己的机器上。

</div>

| 这件事 | 谁来做 |
| :--- | :--- |
| 数据解析、缓存、口径统一 | 本地引擎 |
| 因子计算、IC 检验、过拟合惩罚 | 本地引擎（**AI 不参与计算**） |
| 组合回测、成本建模、成交撮合 | 本地引擎（T+1 开盘，无未来函数） |
| 「把想法翻译成表达式」 | 你配的 AI（可选，也可自己手写） |
| 判断结论能不能用 | **你自己** |

---

<div align="center">

**[⬆ 回到顶部](#quantpulse--量化研究终端)** ·
[MIT License](LICENSE) ·
[后端细节](BACKEND.md) ·
[参与贡献](CONTRIBUTING.md)

<sub>本项目仅供研究与学习使用，不构成投资建议。</sub>

</div>