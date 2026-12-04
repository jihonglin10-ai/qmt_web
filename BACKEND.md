# QuantPulse 后端说明书

> 面向要改后端或排查线上问题的人。每条结论都有对应的实测命令，不是照抄代码注释。
> 版本 v1.5.0 · 后端 12,843 行 · 75 个路径 / 84 个操作 · 14 张表

---

## 一、架构总览

```
run.py                    启动入口（解析 --db/--mysql-*，写 os.environ，再 import app）
└─ app/main.py             FastAPI 实例 + lifespan（建表/恢复任务/起游客清理线程）
   ├─ app/config.py        配置（.env → env → 命令行 三级，普通类 + validate()）
   ├─ app/api/routes.py    1058 行，全部 HTTP 端点（42 个）
   ├─ app/tasks.py         线程池任务执行器（max_workers=3）
   └─ app/core/            业务内核，无 HTTP 依赖，可单独 import 测试
      ├─ db.py       1062   连接池 + 全部 SQL（含 DDL，SQLite/MySQL 双后端）
      ├─ dataset.py   785   导入（DAT/CSV/在线）、面板读取、克隆、缓存
      ├─ expression.py 656  AST 白名单表达式引擎 + 40 个算子
      ├─ datasource.py 648  东财/搜狐/腾讯三个免费源 + 前复权自算
      ├─ backtest.py  449   撮合引擎（T 收盘信号 → T+1 开盘成交）
      ├─ evaluate.py  374   IC / 分层 / 显著性
      ├─ dat_reader.py 361  iQuant DAT 二进制解析（72B 头 + N×64B 记录）
      ├─ auth.py      267   JWT 手写实现 + PBKDF2
      ├─ ai.py        267   OpenAI 兼容协议客户端（限流/重试/JSON 修复）
      ├─ guest.py     191   游客开通/回收/清理线程
      └─ crypto.py     45   Fernet 对称加密（AI key 落库）
```

**分层原则**：`core/` 里没有任何 `HTTPException`、不读 `request`。
好处是 `scripts/check_*.py` 可以直接 `from app.core import db` 做单元级断言，
不必起服务。

---

## 二、启动链路（时序有坑，改代码必读）

`app/config.py` 里的 `Settings` 是**普通类不是 dataclass**，字段在模块导入那一瞬间就求值完毕。
所以命令行参数**必须在 `import app.config` 之前**写进 `os.environ`：

```python
# run.py 的正确顺序（反了就永远是默认值）
def apply_cli_env(args):        # 1. 先写环境变量
    os.environ["QP_DB_BACKEND"] = args.db
    ...
apply_cli_env(args)             # 2. 再 import
from app.main import app        # 3. 此时 Settings 才读到
```

配置来源分四级，`db_banner()` 会如实打印当前值来自哪一级：
**命令行 > shell 环境变量 > `.env` > 代码默认值**

`.env` 解析是极简实现（`_load_env_file()`）：
- 行内 `#` **不**当注释 —— 密码里可能就有 `#`
- 已存在的环境变量优先，`.env` 只补位不覆盖

启动横幅实测输出：

```
  数据库    mysql://root@localhost:3306/quantpulse    (来源 .env)
  游客模式  开放（20 个 · 12h）
```

lifespan 里依次做四件事：`detect_backend` → `init_schema` → `recover_stale_tasks`
→ `guest.start_sweeper()`。最后一步很关键：进程重启后，库里 `queued/running`
的任务永远没人跑，`recover_stale_tasks()` 把它们标成 failed，否则前端会一直转圈。

---

## 三、数据库层

### 双后端：SQLite / MySQL

`db.py` 里唯一的分叉点是占位符：`?` → `%s`。**做法是把 SQL 里的 `?` 逐个替换，
跳过引号内的**（`_to_mysql_placeholders()`），而不是写两套 SQL。

MySQL 26.10 有两个坑已处理：
- **`rows` 是保留字**（窗口函数 ROWS），`symbols` 表必须反引号 → `` `rows` ``
- MySQL 的 `information_schema` 查表名必须带 `table_schema`，否则跨库串味

### 连接池

`_MySQLPool` 用 `LifoQueue(maxsize=8)`。`acquire()` 的三段逻辑：
1. `get_nowait()` 有空闲直接拿
2. 没到上限就新建连接
3. **池满则 `get(timeout=30)` 阻塞等归还** —— 不报错、不抛异常

第 3 点是刻意设计：宁可排队 30 秒，也不要给用户回 500。实测 40 并发请求
（池只有 8）**全部 200，最慢 0.23s**，没有任何拒绝。

### 表结构（7 张）

| 表 | 关键字段 | 说明 |
|---|---|---|
| `users` | `id, username, pass_hash, role, created_at` | `role` = `user` / `guest`；`system` 是占位账号 |
| `datasets` | `id, user_id, root, n_codes, n_rows, meta` | `root` 是落盘目录绝对路径 |
| `symbols` | `dataset_id, code, \`rows\`, first_date` | **无 `user_id`**，归属靠 `JOIN datasets` 判定 |
| `factors` | `id, user_id, name, expression, direction` | 每人独立一份，注册时种 14 个内置 |
| `backtests` | `id, user_id, name, config, result` | `result` 是完整净值曲线 JSON |
| `ai_configs` | `id, user_id, key_cipher, is_active` | key 存 **Fernet 密文**，列表接口永不回传明文 |
| `tasks` | `id, user_id, kind, status, progress` | 异步任务，`kind` ∈ import/backtest/evaluate/ai_generate |

### 隔离是写在 SQL 里的，不是靠调用方记得判断

```python
db.get_dataset(ds_id, user_id)   # 签名强制带 user_id
# → SELECT * FROM datasets WHERE id=? AND user_id=?
```

漏传参数就查不到数据，而**不是**能查到。错的方向是安全的那一边。
研究域端点里凡是碰用户资源的，全部走这个模式。

---

## 四、数据层

### iQuant DAT 二进制

72 字节头 + N×64 字节定长记录，字段顺序：

```
偏移 0  : date(uint32)   4  : open   *1000
偏移 8  : high           12 : low    （均为 int32，价格 ×1000）
偏移 16 : close          20 : amount （int64，低 32 位在前）
偏移 24 : volume         28 : reserve
```

价格要 `/1000`。成交额 8 字节在 Windows 上必须按 `<ii`（低32在前）拼，
用 `<q` 直接读会得到天文数字。

### 三个免费源 + 前复权自算

| 源 | 能力 | 用途 |
|---|---|---|
| 东方财富 `eastmoney` | 日/周/月 K，**支持前复权/后复权** | 因子与回测的主力 |
| 搜狐 `sohu` | 只有不复权价 | 降级备用 |
| 腾讯 `tencent` | 实时快照（含 pe/pb/市值） | 报价、盘前选股 |

**东财字段顺序极易读错，务必对照原始 JSON**：
`f51 日期, f52 开, f53 收, f54 高, f55 低, f56 量, f57 额` ——
**开在前、收紧跟其后、高在收之后**。按 OHLC 直觉读会整行错位。

搜狐落到的数据用东财 `RPT_SHAREBONUS_DET` 的分红送转事件自算复权因子，
事件缓存 14 天。口径如实写进 `meta`，不假装是官方前复权。

实测（`/api/sources/preview` 600000）：11 个字段齐全，`pct_chg=-1.59` 与
`close=10.55` 自洽，未错位。

---

## 五、表达式引擎（安全边界在这一层）

用户输入的因子表达式**不 eval**，走 AST 白名单：

```
parse → 校验每个节点类型 → 白名单比对算子名 → 才求值
```

实测拦截效果：

| 输入 | 结果 |
|---|---|
| `close/DELAY(close,20)-1` | OK |
| `TS_STD(close, 20)` | OK |
| `ref(close,20)` | ERR 未知算子 ref（算子全大写） |
| `__import__("os")` | **ERR 未知算子 \_\_import\_\_** |
| `close +` | ERR 语法错误 |

40 个算子里有几个容易踩的：
- `DELAY` 才是滞后，不是 `REF`/`ref`
- `_binop()` 支持「面板 ⊕ 标量」广播，除零转 NaN 不生 inf ——
  这条是修 Amihud 因子时补的，此前 `amount / 1e8` 直接抛「需要面板数据」

---

## 六、回测引擎（四条铁律）

代码开头就写明，改之前先读：

1. **T 收盘算信号 → T+1 开盘成交**（`signal_shift=1`）。绝不允许用当日收益。
2. 撮合价 = T+1 **开盘价**；停牌（无开盘）的委托**顺延**到下一个可交易日开盘补。
3. **记账价 = 实际成交价**。用收盘价记会日频复利虚增 —— 实测虚高过 **433%**。
4. 风控（止损/止盈/到期）用 **T 日收盘价**判断，**T+1 开盘执行**。

两个接口，用途不同：

| 接口 | 行为 | 实测耗时 |
|---|---|---|
| `POST /api/backtest/quick` | **同步**返回，不落库不建任务 | **0.25s**（近 250 日） |
| `POST /api/backtest/run` | 异步任务，落 `backtests` 表 | 5 年区间约 10s |

快速回测故意不存库 —— 调参会跑几十上百次，存了只会把表撑爆。

实测说明（**为了不泄露任何有效策略，此处只给结构性观察，不给具体收益数字**）：

同一因子在不同区间上的表现可能完全相反 —— 短窗口为正、长窗口为负是常见现象。
这不是引擎 bug，而是单因子策略的属性：**换了区间结论就换**。
所以任何"这个因子行不行"的判断，都必须标注回测区间才有意义。

---

## 七、异步任务

`app/tasks.py` 只有 62 行。`ThreadPoolExecutor(max_workers=3)`。

**为什么不用 Celery/Redis**：单机部署零运维；任务全是 pandas 运算，
线程池能直接共享内存里已加载的面板缓存（约 450MB），换多进程反而要反复反序列化。

任务通过 `/api/tasks/{id}` 轮询，状态机：`queued → running → done|failed`。
失败时 `result` 里带 `traceback[-1500:]`，排查不用翻服务端日志。

实测 6 个回测并发提交 + 20 个并发读：**提交 0.09s 全 200，读全 200，
13 个任务全部 done，零 failed**。

---

## 八、安全

| 面 | 做法 |
|---|---|
| 密码 | PBKDF2-HMAC-SHA256，**260,000 轮**，每账号独立 salt |
| JWT | 手写 HS256，**先验签再解 JSON**，`hmac.compare_digest` 防时序侧信道 |
| 密钥 | 首次启动生成 `storage/keys/jwt.key`，权限 600 |
| 账号枚举 | 登录失败时「用户不存在」与「密码错误」返回**同一个 401** |
| AI key | Fernet 加密落库（实测库里是 `gAAAAA...` 100 字符密文，非明文） |
| 表达式 | AST 白名单，`__import__` 等一律拒 |
| 路径穿越 | `_ds_dir()` 校验 `^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$` + `resolve().parent == DATA_DIR` |
| 游客 | 单向密码门（随机原文算完哈希即丢弃）+ TTL + 三重配额 |

---

## 九、交易链路（v1.2）

```
app/core/broker/       下单通道（可插拔）
    base.py            BrokerAdapter 抽象 + 费用模型
    paper.py           纸面撮合（本地记账，不碰真钱）
    qmt_bridge.py      iq-agent-bridge/1.0 文件桥
    http_api.py        通用 HTTP，报文映射可配
app/core/strategy/     策略层
    engine.py          表单配置 → 目标持仓 → 差额委托
    guard.py           七道风控闸门
    runner.py          调度 + 幂等 + 先落状态再下单
app/core/pit.py        PIT 财报（按公告日对齐）
app/core/clean.py      数据体检六项
app/core/market.py     行情（本地优先，在线兜底）
app/api/routes_live.py 交易域 19 + 行情/高频 12 个端点（与 routes.py 分开，便于审计）
```

### 分层理由

**策略层不 import 具体券商实现**，只认 `BrokerAdapter` 五个方法。
换券商 = 加一个文件 + 在 `REGISTRY` 注册一行，不动策略代码。

**风控在策略层而不在下单层**：回测要复用同一套风控；下单层只该知道
"怎么把单送出去"，不该知道"这笔单合不合策略语义"。

### 三个必须保持的顺序

1. **先落状态，再下单。** 调仓是逐票长过程，进程随时被打断。
   等全部下完才记"今天跑过了"，重启后会**再下一整轮**。
2. **目标持仓只定稿一次，买卖共用。** 曾经卖出按原始权重、买入按归一权重，
   同一轮先卖后买，凭空多付一轮成本。
3. **HALT 在下单循环内复查。** 只在循环外查一次，用户中途按急停停不下来。

### 安全默认值

| 位置 | 默认 | 理由 |
|---|---|---|
| `paper.dry_run` | True | 纸面账户永远模拟 |
| `qmt_bridge.dry_run` | True | 新通道默认不碰钱 |
| `http.dry_run` | True | 空跑只回显报文，不发请求 |
| `/strategies/{id}/run` 的 `confirm` | False | 未确认强制 dry_run |
| 单笔金额上限 | 20 万 | 防手滑（1000 打成 100000） |

### 交易域实测

| 项目 | 结果 |
|---|---|
| 新增端点 | 23 个（总数 42 → 65） |
| 匿名访问交易域 | 全部 401 |
| 跨账号 run / preview | 404 |
| 通道密钥列表回传 | `******`，明文零出现 |
| 纸面撮合对账 | 买 1000@10 + 500@11 → 清仓 1500@12，净盈亏 2459.25 元（与手算一致） |
| 幂等（同日重跑） | skipped=True |
| 调仓收敛 | 连续两轮 force 重跑 → **0 委托** |
| 数据体检可证伪 | 注入成交额×100 → bad；high<low → bad；3 倍跳变 → warn 且定位到日/标的 |
| PIT 接口 | 东财业绩报表字段逐项命中（平安银行 2024 EPS 2.15 / 净利 445 亿） |

---

### 基准与归因（benchmark.py）

```
app/core/benchmark.py
    list_benchmarks()          可选基准 + 本机是否可用
    load_series(code)          本地 datadir 指数 DAT 优先 → 在线源兜底
    attribution(nav, bench)    beta / alpha / IR / TE / 捕获率 / 归一曲线
    yearly_compare / monthly_compare / daily_table   分段对照
    diagnose(metrics, attr, yearly)                  把数字翻译成结论
```

三个必须保持的口径：

1. **年化一律几何（复利）**。`attribution` 早期用 `(1+mean)^244-1` 算术口径，
   与 `_metrics` 的复利年化并排显示时会出现两个"年化"（实测 -0.08% vs +1.77%），
   用户一定对不上账。现已统一为 `prod(1+r)^(244/n)-1`。
2. **alpha 的 t 值用 Newey-West（滞后 5）**。残差自相关（停牌/涨跌停/调仓聚集）
   会让普通 OLS 标准误偏小，把噪声算成显著。
3. **首期必须计入**。`resample().last().pct_change()` 会丢第一期；
   现在在序列前补一个「区间首日净值」锚点，逐年/逐月都从第一期开始。
   该实现集中在 `_period_returns`，`backtest._yearly_table/_monthly_table` 也复用它 ——
   **避免"选了基准/没选基准"看到不同的月份数**。

归因失败不影响回测：取不到基准时 `benchmark.enabled=False` + `reason`，
`diagnosis` 仍会给出风险/频率/稳定性评价（不依赖基准）。

实测（演示集 11 只票，2020-01 ~ 2023-12，基准沪深300）：
beta=0.71、alpha 年化 +0.50%、t=0.07 → 判定「无显著 alpha」；
逐年 4 年、逐月 48 条、逐日 970 条；截止日 2023-12-31 实际落到 2023-12-29（周日顺延）。

---

### 行情桥接（quote_bridge.py）

```
app/core/quote_bridge.py
    catalog()                 分组清单 + 源列表 + 复权说明
    snapshot(preferred, ...)  多源快照（自动降级）
    kline(code, days, adjust) 日 K，支持 none/qfq/hfq
    is_index_code(code)       指数判定（只按市场前缀）
    health()                  各源最近一次调用结果
```

**为什么要多源**：同一指数不同源的代码写法完全不同（上证 = 腾讯 `sh000001` /
新浪 `s_sh000001` / 东财 `1.000001`），日经只有新浪有。绑死一家等于把可用性
押在那家接口上。所以每个指数声明多个「源→代码」候选，逐个尝试。

**降级语义**：首选源 → 备选源依次尝试；命中的条目在 `source` 里如实标注实际来源，
**不假装是首选源给的**。

**实测（本机）**：
| 源 | 结果 |
|---|---|
| 腾讯 `qt.gtimg.cn` | 14/16 可用（缺日经/富时） |
| 新浪 `hq.sinajs.cn` | 13/16 可用（补日经/富时） |
| 东财 `push2.eastmoney.com` | **0/16**，`RemoteDisconnected`（该域在本机被断连） |
| 合并后 | **16/16** |

★ 东财财务域 `datacenter-web.eastmoney.com` 正常，只有行情域 `push2*` 被断连 ——
  说明是网络对该域的限制，不是代码问题。保留在候选里，换网络可能就通。

### 复权的三条口径（踩过的坑）

1. **指数无复权**。点位是加权连续序列，没有除权除息，传 adjust 会忽略并标注。
2. **个股必须分清三种口径**。实测 600887 同日：不复权 30.180 / 后复权 2646.857，
   差 87 倍。混用会让收益率完全失真。
3. **★ 指数判定只能按市场前缀**。早先用 `^(000|399)\d{3}$` 匹配纯数字，
   把 `sz000001`（平安银行，个股）误判成指数 → 复权被强制忽略、还提示
   "指数无需复权"，用户查个股却在看不复权数据。
   A 股指数只在 `sh000xxx` / `sz399xxx` 命名空间里，深市 `000xxx` 是个股。

### SDK 数据源适配层（providers.py）

统一接口 `kline(code, start, end, adjust)` → DataFrame，6 个实现
（Wind / iFinD / Tushare / AKShare / Baostock / 聚宽）。

两个必须遵守的约定：

1. **每个适配器都实现 `available() -> (ok, reason, hint)`**。
   商业 SDK 的失败方式有五六种（没装包 / 终端没开 / 位数不对 / token 没配 /
   额度用完），只抛 `ImportError` 用户没法排查。`hint` 写"怎么修"，
   不是"哪里错了"。
2. **`volume` 必须折算成手**。Wind/Baostock/iFinD/聚宽原始单位是**股**，
   东财/Tushare/AKShare 是**手**。不归一的话换手率类因子差 100 倍，
   而且**不会报任何错** —— 这是最难发现的一类 bug。
   自洽校验：`volume × 100 × price ≈ amount`。

### Python 策略执行（pystrategy/）

三个文件的边界很清楚：

| 文件 | 跑在哪 | 职责 |
|---|---|---|
| `iquant_api.py` | 子进程 | iQuant 兼容层（ContextInfo / order_shares / passorder） |
| `worker.py` | 子进程 | 加载数据 → 逐 bar 回放 → 执行策略 → 写 result.json |
| `sandbox.py` | 主进程 | 落临时文件、起进程、超时 kill、读结果 |

**为什么必须隔进程**：用户策略是任意代码，`while True:` 会拖死整个服务，
`sys.exit()` 会让所有用户断连。隔进程后超时 `kill()` 就能兜底。

**三个容易被写错的语义**：

1. **`is_last_bar()` 在回测里恒为 True**。iQuant 的语义是"当前这根是不是
   已知的最新"，回测逐 bar 推进，每根都是。早先按 `barpos >= len-1` 实现，
   导致策略只在最后一天交易、且最后一天的单没有次日可成交 →
   **0 成交、收益恒 0**，看起来像策略失效。
2. **成交价必须用次日开盘**。当日收盘价在收盘时才确定，策略在那时下单
   不可能按它成交。用收盘价撮合会系统性高估收益。
3. **胜率要按持仓成本算实现盈亏**。早先按"同日 buy/sell 比价"配对，
   几乎永远配不上，`win_rate` 恒为 0。

**安全边界（如实写在模块文档里）**：隔离了死循环/崩溃/内存，但
**没有限制文件系统与网络访问**。本机单用户场景下真沙箱成本远大于收益，
代价是"别运行来源不明的策略代码"。

### 与 iQuant 共存的隔离层（safe_fs.py）

网站与客户端共用 `datadir`，所有读取必须经 `safe_fs.read_bytes()`，
不允许任何模块自己 `Path.read_bytes()` —— 散落的读取点会让"限速"和"关闸"失效。

三个设计点：

1. **`DatadirDisabled` 与 `OSError` 要区别对待**。
   `dat_reader.read_dat()` 把前者记成 `datadir_off:`，把后者记成 `read_fail:`；
   上层据此给出不同提示。混成一个错误码会让用户排查错方向。
2. **关闸时 `minute_meta` 必须短路**。它在读文件前先查 `safe_fs.enabled()`，
   否则会沿用"未下载数据"的文案，把用户引到 iQuant 里白补一遍数据。
   短路时显式调 `count_blocked()`，保证界面上「被拦截」不是恒 0。
3. **降级链要写清楚**。`benchmark.load_series()` 在本地指数读不到时走在线源，
   于是 `DATADIR_ACCESS=off` 下基准归因仍可用 —— 这是刻意保留的能力，
   不是漏网的直读点。

开关是**实例级全局设置**（`settings` 上的类属性），运行时 `POST /api/datadir/access`
直接改、立即生效、不用重启。因为本项目没有 admin 账号，权限用 `AUTH` + 排除游客，
而不是 `ADMIN`（挂 `ADMIN` 等于把开关锁死）。

### 高频数据层（intraday.py / minute_bt.py）

三个粒度各走各的取数路径，**不要混用解析器**：

| 粒度 | 读取方式 | 关键结构 |
|---|---|---|
| 日线 | `dat_reader.read_dat()` | 72B 头 + N×64B，ts = 当天零点 |
| 1 分钟 | `intraday._read_minute_dat()` | 同构，但 **ts 精确到分钟** |
| 分笔 | 腾讯 `appn=detail` | 文本，70 笔/页 |

**★ 不能复用日线解析器**：`read_dat()` 内部按天去重（`_bj_date()` 只取日期），
把 `60/` 目录喂进去，同一天 240 根会被反复覆盖 —— 实测 960 根只剩 4 条，
且 OHLC 全等（只剩收盘那根）。必须单独实现并 `drop_duplicates("dt")`。

**分笔取数顺序**（改这里先看这段）：

```python
# 1) 先问页数：action=count 返回每页的时间区间
#    v_detail_time_sh600519=[20261203,"09:25:00~09:33:27|09:33:30~09:37:00|..."]
#    段数 = 页数（实测当日 57 页）
# 2) 再从末页往回取，凑够 n 笔
```

**内外盘口径**：报价接口 `f[7]`=外盘、`f[8]`=内盘（累计值，单位手），
两者之和 ≈ `f[6]` 成交量。**不要用分笔的 B/S 统计全天内外盘** ——
一页只有 70 笔，算出来的是噪声。

**分钟回测的四个坑**（`minute_bt.run` 里都有注释）：

1. **`day_count % N == 1` 是错的**。N=1（每日调仓）时 `x % 1` 恒为 0，
   条件永不成立 → 一笔都不成交，回测静默变成空跑。正确：`(day_count-1) % N == 0`。
2. **风控必须逐分钟查，不能只在 `entry_time` 之后查**。否则把买入时点设成
   14:00，上午的跳空低开完全不会被止损看到，曲线凭空好看。
3. **日终净值每天都要记**，不能只在调仓日记 —— 否则 `max_drawdown` 是
   在稀疏采样上算的，`days` 也和窗口对不上。
4. **净值序列必须补「初始资金」锚点**。否则 `metrics.total_return` 从
   首次调仓日收盘起算，与 `total_return` 字段（`final_nav/capital-1`）差一段，
   同一页出现两个总收益。

另外：`annual_return` 只在样本 ≥ 60 天时给，`sharpe` 恒为 `None`。
这是刻意留白，别"修好"。

**信号新鲜度**：日线最后一根与分钟窗口首日不重叠时（本机极常见：
日线到 2024、分钟只有最近几天），每次调仓都在复用同一批旧信号。
`run()` 会算最大落后天数并写进 `notes`，实测报出 `⚠ 信号落后 702 天`。

### 前端状态持久化

数据源 / 复权 / 数据来源三个开关存在 localStorage（`qp_quote_src` /
`qp_quote_adj` / `qp_quote_origin`），自定义源配置存 `qp_quote_custom`。
**不落库**：这些是"我这台机器怎么看"的偏好，不是账号资产。

---

## 十、实测清单（可复现）

```bash
# 健康
curl -s http://127.0.0.1:8899/api/health

# 隔离回归（55 条断言，含越权 401/404）
python scripts/check_auth_isolation.py

# 游客回归（30+ 条断言）
python -m scripts.check_guest

# DDL 一致性（代码 MYSQL_DDL vs scripts/mysql_init.sql）
python -m scripts.check_ddl_parity

# 端到端（导入 → 因子评估 → 回测）
python scripts/e2e_check.py

# 分钟级回测硬校验（T+1 / 逐日净值 / 收益口径一致 / 现金不闲置 / 风控触发）
python scripts/check_minute_bt.py
```

### 本轮实测结果汇总

| 项目 | 结果 |
|---|---|
| API 端点 | 75 个路径 / 84 个操作（OpenAPI 实测；研究域 53 + 交易域 19 + 行情/高频 12） |
| 未登录访问业务接口 | 401 |
| 跨用户读 / 删 / 回测 | 全部 404 |
| 因子表达式注入 `__import__` | 拒绝 |
| 快速回测 | 0.25s |
| 完整回测（5 年） | done，1212 净值点 |
| 40 并发读（池 8） | 全 200，最慢 0.23s |
| 6 并发回测提交 | 全 200，0.09s，13 任务全 done |
| AI key 落库形态 | Fernet 密文，非明文 |
| 两套回归 | 均 exit=0 全绿，跑完无残留 |
| DDL 一致性 | 14 表（研究域 7 + 交易域 7），SQLite 与 MySQL 双套 DDL 同步 |