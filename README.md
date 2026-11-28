# feishu-to-obsidian

把飞书云文档（docx / sheet / bitable / slides / wiki）和群聊里出现的文档，同步成本地 Obsidian 知识库里的 Markdown。

面向「飞书里写、Obsidian 里沉淀」的工作流：保留原始排版、按主题自动分二级目录、导出前先给你一张清单核对，之后只指定本地目录就能增量更新。

## 特性

- **先清单后导出**：`plan` 产出《文档归纳总清单.md》，确认/修改二级目录后再 `apply`，不会一上来就往库里灌文件。
- **自动二级目录**：按云盘映射 → 云盘子目录 → 标题主题 → 关键词规则 → 已有目录命中 → 日期前缀逐级判定，拿不准的标「待确认」交给人工或 AI。
- **链接关系存在 MOC 里**：云盘文件夹 / 群聊 ↔ 本地目录的对应关系写进目录索引（MOC）的 frontmatter，不散落在配置里；之后只 `--output <本地目录>` 即可。
- **保留排版**：优先用 [`feishu-docx`](https://pypi.org/project/feishu-docx/) 导出，标题、加粗、列表、表格、图片都在；失败回退飞书原生 API。
- **@提及还原**：飞书里的「@某人」导出后本是 `@ou_7bccd58e...`（open_id），这里会自动换成纯文本 `@张新锐`，姓名取自群成员名单，不需要通讯录权限。
- **按更新时间覆盖**：只有云端 `modified_time` 晚于本地才覆盖同名文件，`--force` 可强制。
- **临时文件隔离**：state、日志、token 缓存、图片资源统一放技能专属 `tmp/`，不在知识库里生成一堆随机文件夹。

## 目录结构

```
feishu-to-obsidian/
├── SKILL.md               # 技能说明（WorkBuddy / Claude Skill 格式）
├── config.example.yaml    # 配置模板，复制为 config.yaml 使用
├── requirements.txt
├── scripts/
│   ├── feishu_sync.py     # 主程序
│   └── preflight.sh       # 安装前自检
└── tmp/                   # 运行期临时文件（不入库）
```

## 安装

```bash
git clone https://github.com/qiange666/-feishu-to-obsidian.git
cd -- -feishu-to-obsidian
pip install -r requirements.txt
cp config.example.yaml config.yaml
```

作为 WorkBuddy 技能使用：把整个目录放到 `~/.workbuddy/skills/feishu-to-obsidian/`。

## 配置

1. 到 <https://open.feishu.cn/app> 创建「企业自建应用」，拿 **App ID / App Secret** 填进 `config.yaml` 的 `feishu_docx`。
2. 申请只读权限：

   | 权限 | 用途 |
   |------|------|
   | `docx:document:readonly` | 读文档 |
   | `sheets:spreadsheet:readonly` | 读表格 |
   | `bitable:app:readonly` | 读多维表格 |
   | `wiki:wiki:readonly` | 读知识库节点 |
   | `drive:drive:readonly` | 列云盘目录、取文档元信息 |
   | `im:chat:readonly` | 扫群聊、取群成员名单（@提及还原靠它） |
   | `contact:contact.base:readonly` | 可选，解析不在群里的 @ 人 |

3. 发布应用。`auth_mode: user` 用 OAuth 用户身份，无需把机器人加进群；`tenant` 则需加群。

> `config.yaml` 已在 `.gitignore` 中，不要提交（含 App Secret）。

## 使用

```bash
# ① 生成归纳清单，先核对二级目录
python scripts/feishu_sync.py plan --output <本地目录> [--folder <云盘URL>] [--chat <群名>] [--days 90]

# ② 按清单导出
python scripts/feishu_sync.py apply --output <本地目录> [--force] [--dry-run]

# ③ 直接同步，不等确认
python scripts/feishu_sync.py sync --output <本地目录> [--auto]

# ④ 修复历史导出文件里的 @ou_xxx（不重新导出文档）
python scripts/feishu_sync.py fix-mentions --output <本地目录> [--chat <群名>] [--dry-run]

# 配置向导
python scripts/feishu_sync.py init
```

常用参数：`--output` 本地一级目录、`--folder` 云盘文件夹、`--chat` 群名（可多次）、`--days` 群聊回溯天数、`--max-messages` 每群消息上限、`--timeout` 单篇导出超时秒数、`--dry-run`、`--force`、`--auto`。

## 关键配置项

| 键 | 说明 |
|----|------|
| `feishu.auth_mode` | `user`（OAuth，推荐）/ `tenant`（应用身份，需加群） |
| `feishu.resolve_mentions` | 是否把 `@ou_xxx` 还原成 `@人名`，默认 `true` |
| `feishu.mention_trailing_space` | `@人名` 后紧跟中文时补空格，默认 `true` |
| `feishu.mention_names` | `open_id → 姓名` 手工映射，用于识别不到的人或改别名 |
| `obsidian.output_dir` | 本地一级目录 |
| `obsidian.category.rules` | 关键词分类规则（category 名即二级目录名） |
| `feishu_docx.timeout` | 单篇导出超时，大文档建议 600s |
| `sync.mode` | `incremental`（默认）/ `full` |

## 说明

- `user_access_token` 2 小时过期、`refresh_token` 约 30 天，过期会走一次浏览器 OAuth（本地回调端口 8765）。
- @提及的姓名优先取群成员名单（`im/v1/chats/{id}/members`），拿不到再试通讯录；都没有则保留原 `@ou_xxx` 并在日志提示。
- 更多机制细节见 [SKILL.md](SKILL.md)。

## License

MIT
