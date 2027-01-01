# CarLogoVault

数据库优先的官方品牌 Logo 采集与归档工具。从车企官网与官方品牌资源页发现候选图，经合规门控与人工审核后，把多变体资产、来源追溯和版本历史沉淀到本地 SQLite 数据库。

## 设计原则

1. **数据库是主产品**：资产库、候选池、抓取批次、版本历史、合规审计全部结构化入库，提供 Web 界面与 JSON API。
2. **审核与自动入库并存**：自动抽取与变体分类只给建议；审核墙可逐张人工确认入库，检索新品牌时的高置信官方资产可自动入库并标记 `auto_approved`，支持一键撤回且全程审计留痕。
3. **合规是硬门控**：没有绕过开关。
   - 遵守 `robots.txt` 与 `Crawl-delay`（protego）；读取失败时 fail closed；404 按 RFC 9309 视为允许。
   - 单域名串行限速，取配置延迟与 robots 延迟中的较大值。
   - 严格域名白名单（精确 host 或子域），并对重定向后的目标重新校验。
   - 条件请求（ETag / If-Modified-Since）与本地缓存，减少站点负载。
   - 每次 robots 判定、放行、拦截、HTTP 响应均写入 `audit_logs`。
4. **来源可追溯**：每个资产保留发现页、官方图片直链、SHA256、抓取时间与历次版本。
5. **通用可扩展**：新增品牌只改 `config/sites/*.yaml`，不写爬虫代码。
6. **范围明确**：本项目只做**汽车品牌 Logo 库**，不接受运动、服饰、饮料、金融等非汽车品牌；同时只采集车企**品牌标识**（企业标识、字标、图形标），车型照片、车型专属徽标、子品牌标识，以及页脚公安备案/网安备案/可信认证等合规徽标（如 `wangan_logo.png`）均在 `brand_filter.py` 门控处直接拦截，不进入候选池；数据库层另有兜底校验。
7. **检索库优先**：首页按品牌英文名 A–Z 排列；输入库中不存在的品牌名，后台联网检索官网、生成 YAML 配置、合规抓取并自动入库，自动入库的资产可一键撤回。

## 商标与许可声明

本工具代码以 Apache-2.0 开源。**该许可不覆盖所采集的第三方商标与 Logo 图片**，其权利归各权利人所有。本工具仅用于官方公开品牌资产的归档与索引，不授予任何商业使用权；使用前请遵守各品牌官方品牌规范与媒体资源条款（例如 Tesla 媒体资源库明确限定媒体用途并要求署名）。导出清单会自动附带来源信息。

## 快速开始

```bash
python -m venv .venv
.venv/Scripts/pip install -e .          # Windows
# 或 source .venv/bin/activate && pip install -e .
car-logo-vault init
car-logo-vault crawl nio                    # 抓取单个站点
car-logo-vault crawl                        # 抓取全部站点
car-logo-vault serve --host 127.0.0.1 --port 8765
```

打开 `http://127.0.0.1:8765`：
- **品牌检索库（首页）**：左侧 A–Z 字母分组的品牌列表（从上往下选、字母快跳），缩略图按浏览器深浅色主题自动选用对应深/浅色变体（可手动切换主题）；右侧上方为检索区、下方展示所选品牌的全部 Logo（浅/深色双底预览、格式与变体标签、下载与撤回）；输入中文/英文品牌名或官网 URL 并选择地区（自动/中国大陆/全球/美国/欧洲/日本/韩国），后台按地区匹配本地目录 → 多途径定位官方站点（Bing / 360 / 百度 / DuckDuckGo / Wikidata，任一受限自动降级，最后尝试候选域名直探）→ 合规抓取 → 自动入库（可撤回），进度实时轮询
- **品牌详情**：某品牌全部 Logo、标签与来源，支持一键撤回自动入库资产、重新抓取
- **审核墙**：浅色/深色双底预览候选图，确认变体标签后入库
- **资产库 / 站点 / 审计**：按条件筛选资产、管理站点配置、查看每一条合规判定与请求记录
- **JSON API**：`/api/brands`、`/api/stats`、`/api/sites`、`/api/candidates`、`/api/assets`、`/api/assets/{id}`、`/api/jobs/{id}`、`/api/runs`、`/api/audit`

新品牌的官网解析结果会沉淀到 `data/brand_directory.json`，下次直接命中本地目录，不重复请求搜索引擎；解析时排除百科、聚合站、社交媒体、经销商与廉价 TLD，并要求官方域名或官方标题信号。

### 汽车品牌范围门控（`automotive_guard.py`）

非汽车品牌在三层都被拦下，任何一层失败都不会写配置、不写数据库、不污染本地目录：

1. **检索层**：`brand_resolver.py` 只匹配汽车品牌目录条目，对非汽车行业标题降权；解析出官网后结合品牌名录、官方域名与首页标题/描述/正文做行业校验（保守 fail closed），不通过直接报错，且不会缓存到 `data/brand_directory.json`。
2. **接入层**：`brand_onboard.py` 在写 YAML、建站点、抓取前再验一次，通过后把品牌写入 `automotive_brands` 注册表并留下 `industry_check` 审计记录。
3. **数据库层**：`sites.industry` 有 `CHECK (industry = 'automotive')` 约束；`upsert_site` / `create_run` / `upsert_candidate` / `approve_candidate` 均要求站点属于汽车品牌名录或 `automotive_brands` 注册表；被拒写入记入 `audit_logs`（`decision=rejected_non_automotive`）。既有数据库中的非汽车站点在 `car-logo-vault init` 迁移时会被自动禁用并留痕。

名录覆盖 70+ 常见中外车企；名录外的新车企只要官网内容有明确汽车行业特征（且无其他行业特征）仍可正常入库，并在注册表中记住核验来源。

## 站点配置

`config/sites/<slug>.yaml`：

```yaml
slug: nio
name: 蔚来
name_en: NIO
industry: automotive
homepage: https://www.nio.cn
allowed_domains: [nio.com, nio.cn, cdn-public.nio.com]
crawl_delay: 2.0
max_pages: 5
seed_urls:
  - url: https://www.nio.cn/about/2025
    kind: brand_assets
    priority: 30
brand_keywords: [nio, 蔚来]
exclude_patterns: [avatar, placeholder, es8, et7, nio-power]
```

抽取策略参考 [tight-studio/OpenBrand](https://github.com/tight-studio/OpenBrand)（MIT）并移植到 Python，扩展了 JSON-LD、CSS 背景与声明式站点提示：favicon、apple-touch-icon、header/nav 图片、内联 SVG、`manifest.json`、`og:image`、CSS `background-image`。随后由 `brand_filter.py` 执行品牌 Logo 门控，剔除车型图片、车型徽标、子品牌标识及备案/认证类合规徽标。

## 数据库模型

| 表 | 用途 |
|---|---|
| `automotive_brands` | 已核验汽车品牌注册表（名录 / 官网证据 / 数据库迁移） |
| `sites` | 站点配置镜像（YAML 同步入库，`industry` 限定 `automotive`） |
| `crawl_runs` | 抓取批次、统计、robots 判定与错误 |
| `candidates` | 候选池：来源、直链、尺寸、主色、启发式标签、审核状态 |
| `assets` | 正式资产库：变体标签、本地路径、SHA256、当前版本 |
| `asset_versions` | 同一官方直链内容变更时的历史版本 |
| `audit_logs` | 合规门控与 HTTP 请求全量留痕 |

运行时数据位于 `data/`（已 `.gitignore`）：`car_logo_vault.db` 存元数据（沿用旧名的 `logo_vault.db` 会自动兼容读取，不丢历史数据），`assets/` 存已确认图片，`candidates/` 存待审核图片，`cache/` 存 HTTP 条件请求缓存。

## 预置站点

| 站点 | 官方来源 | robots 策略 |
|---|---|---|
| 蔚来 | `nio.cn`、`cdn-public.nio.com` | 允许 |
| 特斯拉 | `tesla.cn`、`digitalassets.tesla.com` | `Crawl-delay: 10` |
| 小米汽车 | `xiaomiev.com`、`s1.xiaomiev.com` | 允许 |
| 奔驰 | `mercedes-benz.com.cn`、`mercedes-benz.com`、`mbusa.com` 等 | 允许 |
| BMW | `bmw.com.cn`、`bmwgroup.com`、`bmw.com` | 允许 |
| 问界 | `aitoauto.com`、`seres.cn` | 允许 |
| 小鹏 | `xiaopeng.com`、`xps01.xiaopeng.com` | 允许 |
| 极氪 | `zeekrlife.com` | 允许 |
| 长安汽车 | `globalchangan.com` | 允许 |
| 阿维塔 | `avatr.com` | 允许（长安汽车旗下子品牌） |

> 站点白名单务必核对实际归属：曾误将 `niodbp.com`（Nio Digital Business Platform，非蔚来）纳入试点，已移除并从库中彻底清理；`globalchangan.com` 是长安汽车全球官网，曾误标为「阿维塔」，已更正。子品牌（如阿维塔、深蓝、启源、凯程、UNI 与长安的关系，乐道、萤火虫与蔚来的关系）**作为独立品牌收录**，并在首页展示区、品牌详情页和资产详情页标注母品牌关系与跳转链接（见 `automotive_guard.py` 的 `SUBBRAND_TO_PARENT` 与 `sites.parent_slug`）；抓取母品牌官网时，子品牌 Logo 会被过滤，避免混入母品牌资产（`brand_filter.py` 的 `SUBBRAND_TOKENS_BY_PARENT`）。

### 自行部署与合规 User-Agent

默认请求头为 `CarLogoVault/0.1 (+https://github.com/SummerRainC1030/CarLogoVault; mailto:summerrainc1030@gmail.com)`，由 `default_user_agent()` 统一提供，所有站点 YAML 均可省略 `user_agent` 字段。若自行部署到别的仓库或用其他邮箱，可通过环境变量覆盖：

```bash
export CAR_LOGO_VAULT_USER_AGENT="CarLogoVault/0.1 (+https://github.com/<your-name>/CarLogoVault; mailto:you@example.com)"
```

也可以在单个 `config/sites/<slug>.yaml` 中写 `user_agent` 覆盖全局默认值。

运行时数据（数据库与图片）均不随仓库分发：首次运行执行 `car-logo-vault init`，再按需 `car-logo-vault crawl <slug>`；`data/brand_directory.json` 是随仓库提供的汽车品牌种子目录，联网解析出的新品牌会增量写入本地副本。

## 维护与更新

- **本地数据不在仓库中**：`data/` 下的数据库、已确认图片、候选与缓存全部由 `.gitignore` 排除。升级或重装前先备份 `data/`（含 `data/brand_directory.json`），SQLite 处于 WAL 模式时建议先停服务再整目录复制。
- **升级步骤**：`git pull` → `pip install -e .` → `car-logo-vault init`（自动执行 schema 迁移）→ `car-logo-vault serve`。
- **新增/调整站点**：只改 `config/sites/<slug>.yaml`，随后 `car-logo-vault crawl <slug>`；`data/brand_directory.json` 可只保留随仓库发布的种子条目，联网解析出的新品牌会自动增量写入本地副本。
- **改动后回归**：`pytest -q`；GitHub Actions 会在每次 push / PR 上以 Python 3.11、3.12 自动执行同一套测试。
- **版本**：`pyproject.toml` 的 `version` 与 git tag（如 `v0.1.0`）保持同步；发布新版本前更新版本号、打 tag 并推送。

## 路线

- **P1（当前）**：数据库、合规门控、品牌 Logo 门控、通用抽取、A–Z 检索库首页、联网官网定位与自动入库可撤回、审核墙、变更检测、试点站点
- **P2**：导出 ZIP + CSV/JSON + `SOURCES.md`、变体分类增强、批量审核；如需车型专属徽标再放开对应门控
- **P3（进行中）**：测试覆盖与 GitHub Actions CI 已就绪；待补导出、更多站点与社区文档
