# 贡献指南

欢迎提 Issue 和 PR。这个项目的定位是**单人可理解的小型量化研究平台**，
所以设计上刻意避开重型依赖（不用 Celery/Redis、前端零构建链）。
提 PR 时请尽量延续这个取向。

---

## 开发环境

```bash
git clone <your-fork>
cd quantpulse
pip install -r requirements.txt

# 最省事的跑法：SQLite，无需额外配置
python run.py --db sqlite

# 想用 MySQL 的话
cp .env.example .env      # 然后填 QP_MYSQL_*
python run.py --db mysql
```

打开 http://127.0.0.1:8899 ，注册一个账号即可。**别把 `.env` 提交上来。**

---

## 提交前必跑

```bash
# 认证 + 多用户隔离（未登录拦截、跨账号越权、旧库迁移）
python scripts/check_auth_isolation.py

# 游客模式（开通 / 隔离 / 越权 / 配额 / 清理）
python -m scripts.check_guest

# DDL 一致性（代码里的 MYSQL_DDL vs scripts/mysql_init.sql）
python -m scripts.check_ddl_parity

# 端到端（导入 → 因子评估 → 回测）
python scripts/e2e_check.py
```

四个脚本都是自包含的：会自己建测试账号、跑完自己清理。**要求全绿再提 PR。**

---

## 代码约定

### 编码

- **所有文件 UTF-8**，无 BOM。
- 唯一例外：若要提交给 iQuant 平台运行的策略脚本，需 GBK。
  但本仓库是网站本身，**不包含任何平台策略脚本**，所以统一 UTF-8 即可。

### 后端（Python）

- 分层不要破：`app/core/` 里**不许出现** `HTTPException`、不许读 `request`。
  业务内核要能被 `from app.core import db` 直接调用并测试。
- 所有 SQL 走 `app/core/db.py`，用 `?` 占位符（运行时自动转 `%s`）。
  **不要**在业务层拼字符串 SQL。
- 碰用户资源的查询，**必须**带 `user_id` 条件。签名设计成漏传就查不到，
  而不是"漏传也能查到"。
- 新加配置项：在 `app/config.py` 里加字段 + 在 `validate()` 里加校验
  + 在 `.env.example` 里加注释说明。三处缺一不可。

### 前端（原生 JS）

- 零构建链，原生 ES Module。**不要引入打包器或框架。**
- DOM 用 `el()` 助手创建，别拼 HTML 字符串（防 XSS）。
- 图表用 `app/static/js/charts.js` 里的 Canvas 实现，别引第三方图表库。

### 表达式引擎

新增算子必须在 `app/core/expression.py` 的白名单里注册，并补一条测试。
**任何形式的 `eval` / `exec` / `__import__` 都会被拒绝** —— 这是安全边界，不要绕过。

---

## 关于策略与参数的 PR

**请不要提交你的实盘参数。** 包括但不限于：

- 具体的资金规模、持仓数、止损止盈比例
- 经过调优的因子权重组合
- 任何带有"这条参数能赚钱"暗示的默认值

默认参数一律保持**中性玩具档位**。你可以说明"某参数在什么区间会影响什么"，
但不要把调优结果写进默认值 —— 它对别人毫无意义，还会误导新手。

---

## 报告问题

提 Issue 时请附上：

1. `python run.py --check` 的输出（会脱敏，不含密码）
2. 复现步骤
3. 若是回测结果异常，**必须附完整参数表 + 数据区间** ——
   不给参数的"回测不对"无法排查。