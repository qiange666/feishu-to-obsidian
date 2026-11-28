---
name: feishu-to-obsidian
version: 3.1.0
description: >
  把飞书云文档（docx/sheet/bitable/slides/wiki）与群聊消息里的文档同步到本地 Obsidian 知识库。
  按文档标题/内容自动生成「二级目录」，先产出《文档归纳总清单》供确认再导出；把「云盘/群聊 ↔ 本地目录」
  的链接关系存进本地 MOC（目录索引），之后只指定本地目录即可增量更新。保留原始排版（依赖 feishu-docx
  高质量导出），文档里的「@某人」会从 @ou_xxx（open_id）还原成纯文本 @人名，按更新时间判断是否覆盖同名
  文件，时间戳为 YYYYMMDD 纯数字。运行期临时文件统一放在技能专属 tmp 目录。当用户要「同步飞书文档」
  「把飞书云文档/群聊文档导到 Obsidian」「@人名导出乱码要修」「更新本地知识库」或提到飞书知识库同步时
  使用。运行前必须先确认 config.yaml 已填入用户自己的 app_id / app_secret。
---

# 飞书 → Obsidian 知识库同步

把飞书云空间 / 群聊里的文档拉取到本地 Obsidian 库，按标题/内容自动归到「二级目录」，先确认清单再导出。

> 本技能完全自包含，与原脚本目录隔离。运行期临时文件统一写入技能专属 `tmp/`（可用 `runtime.tmp_dir`
> 覆盖），**不会在运行目录或 Obsidian 库中生成 `doc-fetch-resources` 之类的随机文件夹**。

## ⚠️ 首次安装必读（先做这一步）

1. 复制 `config.example.yaml` 为 `config.yaml`（技能根目录下）。
2. 打开 https://open.feishu.cn/app → 创建「企业自建应用」。
3. 复制 **App ID**（`cli_` 开头）和 **App Secret**，填入 `config.yaml` 的 `feishu_docx`。
4. 申请只读权限：`docx:document:readonly`、`sheets:spreadsheet:readonly`、`bitable:app:readonly`、`wiki:wiki:readonly`、`drive:drive:readonly`、`im:chat:readonly`（群聊文档需要）。
   - `@人名` 还原靠群成员名单（`im` 权限即可）。若还想解析「不在任何同步群里」的 @ 人，额外申请 `contact:contact.base:readonly` 通讯录权限；没开也不影响，查不到的人会保留原 open_id。
5. 发布应用（user 模式无需把机器人加群，tenant 模式需把机器人加入目标群）。

## 三种命令

```bash
# ① 生成归纳清单（推荐）：收集 + 自动归类，产出《文档归纳总清单.md》待确认，不导出
python scripts/feishu_sync.py plan --output <本地目录> [--folder <云盘URL>] [--chat <群名>] [--days 90]

# ② 按清单导出：读取 .feishu-plan.json（或清单 md 表格）按二级目录导出
python scripts/feishu_sync.py apply --output <本地目录> [--force] [--dry-run]

# ③ 直接同步（不等确认）：收集 → 归类 → 直接导出
python scripts/feishu_sync.py sync --output <本地目录> [--auto]

# ④ 修复已导出文件：把 @ou_xxx（open_id）就地换成 @人名，不重新导出文档
python scripts/feishu_sync.py fix-mentions --output <本地目录> [--chat <群名>] [--dry-run]
```

## 核心机制

### 1. 二级目录（需求 1）

- 一级目录 = 你指定的本地文件夹；二级目录 = 该文件夹下的子文件夹。
- 自动归类优先级：云盘映射 > 云盘子文件夹 > 标题【】/[] 主题 > 关键词规则 > 已存在目录名命中 > 日期前缀主题 > 兜底「其他」（待确认）。
- 规则没把握的文档在清单里标「⚠️ 待确认」，由助手（AI 兜底）或人工确定。
- `plan` 生成《文档归纳总清单.md》+ `.feishu-plan.json`；你改完「建议二级目录」列后 `apply` 按它导出。

### 2. 链接关系存进 MOC（需求 2）

- 云盘/群聊 ↔ 本地目录 的链接不再写进 config，而是写进本地 MOC（目录索引，与本地文件夹同名）的 frontmatter：
  ```yaml
  ---
  feishu_sync: true
  source_folder: https://my.feishu.cn/drive/folder/xxx
  source_chats:
    - 智控事业部-控制器产品定义群
  ---
  ```
- 以后只 `--output <本地目录>`，技能先读该目录 MOC 里的来源；没有就新建。
- 改链接只需改本地 MOC，不用再动 config。

### 3. 群聊时长 / 分页 / 大文档（需求 3）

- `--days N` 指定扫描最近 N 天，`--max-messages N` 限制每群消息数。
- 群消息自动分页拉全（不再只拉 1 页 50 条）。
- `feishu_docx.timeout`（默认 600 秒）或 `--timeout` 控制大文档导出超时。

### 4. @提及还原（@ou_xxx → @人名）

- 飞书文档里的「@某人」导出成 Markdown 会变成 `@ou_7bccd58e...`（open_id），读起来是乱码。
- 导出时自动替换成纯文本：`@张新锐 找黄部汇报`。姓名来源优先级：
  1. `config.feishu.mention_names` 手工映射（最优先，可用于改名/别名）；
  2. 本地缓存 `tmp/mention_names.json`（由群成员名单灌入，`im:chat` 权限即可，**不需要通讯录权限**）；
  3. 通讯录接口 `contact/v3/users/batch`（需要 `contact:contact.base:readonly`，没有就自动跳过）。
- 群成员名单在同步开始时就预热；`apply`/`fix-mentions` 会读本地 MOC 里记录的群名再补一次。
- `mention_trailing_space: true` 时，`@人名` 后紧跟中文会补一个空格，避免「@张新锐找黄部」粘连。
- 查不到姓名的人保留原 `@ou_xxx` 并在日志提示，不会破坏正文；可把该 id 填进 `mention_names` 后跑 `fix-mentions` 纠正。

## 关键行为（务必遵守）

- **临时文件入 tmp**：`state.json`、`sync.log`、`cache/`、OAuth token、`doc-fetch-resources/` 图片资源一律进 `<技能根>/tmp/`，绝不散落在运行目录。
- **二级目录总是子文件夹**：二级目录非空就建 `一级目录/二级目录/`；为空才直接放一级目录。
- **同名冲突按更新时间**：仅云端 `modified_time` 晚于本地（frontmatter `feishu_modified` 或 mtime）才覆盖；`--force` 强制覆盖。
- **目录索引（MOC）**：文件名与本地文件夹同名；已存在时增量更新（保留人工内容）；时间戳 `YYYYMMDD` 纯数字。
- **保留格式**：优先 `feishu-docx` 导出（标题/加粗/列表/表格/图片），失败回退飞书原生 API。
- **@提及转纯文本**：`@ou_xxx` → `@人名`（群成员名单优先），历史文件可用 `fix-mentions` 补救。
- **图片/附件落地**：文档同名资源目录一并拷到目标文件夹，图片不断链。
- **快捷方式**：云盘「快捷方式」按其 url 解析成真实 docx/sheet 再导出。

## 常用参数

| 参数 | 作用 |
|------|------|
| `plan / apply / sync / init / fix-mentions` | 子命令（见上） |
| `--output <dir>` | 指定本地一级目录（覆盖 config；自动读/建该目录 MOC） |
| `--folder <URL>` | 指定云盘文件夹（覆盖 MOC/config，并回写 MOC） |
| `--chat <群名>` | 指定群聊（可多次；覆盖 MOC/config，并回写 MOC） |
| `--days N` | 群聊扫描最近 N 天 |
| `--max-messages N` | 每群最多扫描消息数 |
| `--timeout N` | feishu-docx 单篇导出超时秒数 |
| `--dry-run` | 只预览不写文件 |
| `--auto` | sync 时跳过低置信度询问 |
| `--force` | 忽略更新时间比较强制覆盖 |

## 配置要点

- `feishu_docx.app_id/app_secret`：必填（应用凭证）。
- `feishu_docx.timeout`：大文档导出超时（默认 600 秒）。
- `feishu.resolve_mentions`：是否把 `@ou_xxx` 还原成 `@人名`（默认 true）。
- `feishu.mention_trailing_space`：`@人名` 后紧跟中文时补空格（默认 true）。
- `feishu.mention_names`：`open_id → 姓名` 手工映射，用于识别不到的人或改别名。
- `obsidian.output_dir`：一级目录（也可用 `--output` 覆盖）。
- `obsidian.category.rules`：关键词分类规则（category 名即二级目录名）。
- `ai.endpoint/api_key/model`：可选，AI 兜底归类；不配则待确认项由助手/人工确定。
- `runtime.tmp_dir`：技能专属临时目录；留空默认 `<技能根>/tmp/`。
- `sync.mode`：`incremental`（推荐）/ `full`。
