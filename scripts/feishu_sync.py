#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞书云文档 → Obsidian 知识库同步工具
功能：从飞书云空间文件夹递归拉取文档，按主题分类输出为 Markdown，支持增量同步。
依赖：lark-cli（飞书官方命令行工具）、PyYAML
"""

import json
import os
import re
import shutil
import subprocess
import sys
import hashlib
import logging
from pathlib import Path
from datetime import datetime
from typing import Optional

try:
    import yaml
except ImportError:
    print("缺少 PyYAML 依赖，请先运行: pip install pyyaml")
    sys.exit(1)

# 技能根目录（scripts/ 的上一级）：技能自包含，配置/临时文件都在这里，与运行目录无关
SKILL_ROOT = Path(__file__).resolve().parent.parent


# ============================================================
# 通用工具函数：时间戳转换、同名冲突判断
# ============================================================
def ms_to_date_compact(ms) -> str:
    """时间戳（秒/毫秒均可）→ YYYYMMDD 纯数字日期（如 20261116）"""
    try:
        if ms is None or ms == "":
            return ""
        n = parse_epoch_ms(ms)
        if not n:
            return ""
        dt = datetime.fromtimestamp(n / 1000.0)
        return dt.strftime("%Y%m%d")
    except (ValueError, OSError, OverflowError):
        return ""


def ms_to_readable(ms) -> str:
    """时间戳（秒/毫秒均可）→ YYYY-MM-DD HH:MM 可读格式"""
    try:
        if ms is None or ms == "":
            return ""
        n = parse_epoch_ms(ms)
        if not n:
            return ""
        dt = datetime.fromtimestamp(n / 1000.0)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return ""


def parse_epoch_ms(value) -> int:
    """把秒级/毫秒级时间戳统一成毫秒"""
    try:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return 0
        n = int(value)
        if n < 10_000_000_000:  # 秒级时间戳，换算成毫秒
            n = n * 1000
        return n
    except (ValueError, TypeError):
        return 0


def read_frontmatter_modified_ms(filepath: Path) -> int:
    """从本地文件 frontmatter 的 feishu_modified 字段读取云端更新时间（毫秒）"""
    try:
        text = filepath.read_text(encoding="utf-8")
    except Exception:
        return 0
    if not text.startswith("---"):
        return 0
    end = text.find("\n---", 3)
    if end == -1:
        return 0
    fm = text[3:end]
    for line in fm.splitlines():
        if line.startswith("feishu_modified"):
            val = line.split(":", 1)[1].strip().strip('"').strip("'")
            return parse_epoch_ms(val)
    return 0


def local_file_modified_ms(filepath: Path) -> int:
    """本地文件「更新时间」：优先 frontmatter 的 feishu_modified，否则文件 mtime"""
    fm = read_frontmatter_modified_ms(filepath)
    if fm:
        return fm
    try:
        return int(filepath.stat().st_mtime * 1000)
    except Exception:
        return 0


def cloud_is_newer(cloud_modified_ms, local_file: Path) -> bool:
    """云端更新时间是否晚于本地文件（用于判断是否覆盖；反向更新复用同一逻辑）"""
    cloud = parse_epoch_ms(cloud_modified_ms)
    local = local_file_modified_ms(local_file)
    return cloud > local


# ============================================================
# 配置加载
# ============================================================
class Config:
    def __init__(self, config_path: str = "config.yaml"):
        self.path = Path(config_path)
        if not self.path.exists():
            raise FileNotFoundError(f"配置文件不存在: {config_path}")
        with open(self.path, "r", encoding="utf-8") as f:
            self.data = yaml.safe_load(f)

    @property
    def skill_root(self) -> Path:
        """技能根目录（scripts/ 的上一级），用于隔离技能相关文件"""
        return Path(__file__).resolve().parent.parent

    @property
    def runtime_dir(self) -> Path:
        """技能专属运行时/临时目录（state、日志、缓存、图片资源、token 等）
        默认 `<技能根>/tmp`，可用 config.yaml 中 runtime.tmp_dir 覆盖。"""
        configured = self.data.get("runtime", {}).get("tmp_dir", "")
        if configured:
            p = Path(str(configured))
            if not p.is_absolute():
                p = self.path.parent / p
            return p.resolve()
        return (self.skill_root / "tmp").resolve()

    def _resolve_runtime(self, value, default_name: str) -> Path:
        """把运行时文件路径解析到技能专属 tmp 目录下（避免污染运行目录）"""
        if value:
            p = Path(str(value))
            if p.is_absolute():
                return p.resolve()
            return (self.runtime_dir / p).resolve()
        return (self.runtime_dir / default_name).resolve()

    @property
    def source_folder(self) -> str:
        return self.data["feishu"]["source_folder"]

    @property
    def recursive(self) -> bool:
        return self.data["feishu"].get("recursive", True)

    @property
    def doc_types(self) -> list:
        return self.data["feishu"].get("doc_types", ["docx"])

    @property
    def skip_keywords(self) -> list:
        return self.data["feishu"].get("skip_keywords", [])

    @property
    def group_chats_enabled(self) -> bool:
        return self.data["feishu"].get("group_chats", {}).get("enabled", False)

    @property
    def group_chats(self) -> list:
        return self.data["feishu"].get("group_chats", {}).get("chats", [])

    @property
    def group_chat_scan_days(self) -> int:
        return self.data["feishu"].get("group_chats", {}).get("scan_days", 30)

    @property
    def group_chat_max_messages(self) -> int:
        return self.data["feishu"].get("group_chats", {}).get("max_messages", 500)

    @property
    def lark_cli_path(self) -> Optional[str]:
        """lark-cli 可执行文件路径（可选，不填则自动探测）"""
        return self.data.get("lark_cli_path") or self.data["feishu"].get("lark_cli_path")

    @property
    def feishu_docx_enabled(self) -> bool:
        """是否启用 feishu-docx 作为导出引擎（推荐）"""
        return self.data.get("feishu_docx", {}).get("enabled", True)

    @property
    def feishu_docx_app_id(self) -> Optional[str]:
        return self.data.get("feishu_docx", {}).get("app_id")

    @property
    def feishu_docx_app_secret(self) -> Optional[str]:
        return self.data.get("feishu_docx", {}).get("app_secret")

    @property
    def feishu_docx_cli_path(self) -> Optional[str]:
        return self.data.get("feishu_docx", {}).get("cli_path")

    @property
    def feishu_docx_timeout(self) -> int:
        """feishu-docx 单篇导出超时（秒）。大文档（几百 blocks）默认 180 秒会超时，
        这里放宽到 600 秒，可在 config feishu_docx.timeout 覆盖、或 --timeout 覆盖。"""
        return int(self.data.get("feishu_docx", {}).get("timeout", 600))

    @property
    def ai_config(self) -> dict:
        """可选的 AI 兜底归类配置（用于二级目录语义分组）：
        ai.endpoint / ai.api_key / ai.model（OpenAI 兼容接口）。
        未配置时，规则归类不确定的文档会标记为「待确认」，由用户/助手人工确定。"""
        return self.data.get("ai", {}) or {}

    @property
    def auth_mode(self) -> str:
        """认证模式：tenant=应用身份（需机器人加群），user=用户身份（OAuth授权，无需加群）"""
        return self.data.get("feishu", {}).get("auth_mode", "tenant")

    @property
    def output_dir(self) -> Path:
        p = Path(self.data["obsidian"]["output_dir"])
        if not p.is_absolute():
            p = self.path.parent / p
        return p.resolve()

    @property
    def vault_name(self) -> str:
        return self.data["obsidian"].get("vault_name", "飞书知识库")

    @property
    def write_mode(self) -> str:
        """写入模式：

        category（默认）= 输出目录/分类/文档.md
        flat          = 输出目录/文档.md（全部直接落在指定文件夹，适合把某个云盘文件夹
                        整体导出到一个已有的本地文件夹，不再多套一层同名分类目录）
        """
        mode = str(self.data["obsidian"].get("write_mode", "category")).strip().lower()
        return mode if mode in ("category", "flat") else "category"

    @property
    def tenant_host(self) -> str:
        """飞书租户域名（用于拼绝对文档 URL，feishu-docx 只认绝对地址）

        优先取 source_folder 里的域名；没有则用 config 的 feishu.domain / 默认 my.feishu.cn
        """
        src = str(self.data.get("feishu", {}).get("source_folder", "") or "")
        m = re.search(r"https?://([^/]+)", src)
        if m:
            return m.group(1)
        domain = str(self.data.get("feishu", {}).get("domain", "") or "").strip()
        if domain:
            return domain.replace("https://", "").replace("http://", "").strip("/")
        return "my.feishu.cn"

    @property
    def category_mode(self) -> str:
        return self.data["obsidian"]["category"].get("mode", "hybrid")

    @property
    def category_rules(self) -> dict:
        return self.data["obsidian"]["category"].get("rules", {})

    @property
    def default_category(self) -> str:
        # 默认分类改为「会议纪要」，不再使用「未分类」
        return self.data["obsidian"]["category"].get("default_category", "会议纪要")

    @property
    def confirm_other_categories(self) -> bool:
        """非默认分类的文档是否需要逐一交互确认"""
        return self.data["obsidian"]["category"].get("confirm_other_categories", True)

    @property
    def folder_mappings(self) -> list:
        """云盘文件夹 ↔ 本地文件夹的直接对应关系列表"""
        return self.data.get("folder_mappings", []) or []

    @property
    def resolve_mentions(self) -> bool:
        """是否把文档里的 @ou_xxxx（用户 open_id）还原成 @人名

        飞书文档导出 Markdown 时，正文里的 @某人 会变成 `@ou_7bccd58e...` 这种
        open_id，读起来是乱码。开启后会用「群成员名单 + 通讯录（若已授权）」
        把 open_id 换成真实姓名，输出纯文本 `@张三`。默认开启。
        """
        return bool(self.data.get("feishu", {}).get("resolve_mentions", True))

    @property
    def mention_name_overrides(self) -> dict:
        """open_id → 姓名 的手工映射（优先级最高，用于改名/识别不到的人）

        在 config.yaml 的 feishu.mention_names 下配置，例如：
            mention_names:
              ou_7bccd58eb7696eff9313187c0c5213fd: 张新锐
        """
        return self.data.get("feishu", {}).get("mention_names", {}) or {}

    @property
    def mention_trailing_space(self) -> bool:
        """@人名 后紧跟中文时自动补一个空格（默认开），避免「@张新锐找黄部」粘连"""
        return bool(self.data.get("feishu", {}).get("mention_trailing_space", True))

    @property
    def state_file(self) -> Path:
        return self._resolve_runtime(self.data["sync"].get("state_file", ""), "state.json")

    @property
    def sync_mode(self) -> str:
        return self.data["sync"].get("mode", "incremental")

    @property
    def cache_dir(self) -> Path:
        return self._resolve_runtime(self.data["sync"].get("cache_dir", ""), "cache")

    @property
    def index_enabled(self) -> bool:
        return self.data["index"].get("enabled", True)

    @property
    def index_filename(self) -> str:
        """索引文件名：优先使用配置，否则与本地输出文件夹同名（不用 MOC）"""
        configured = self.data.get("index", {}).get("filename", "")
        if configured:
            return configured if configured.endswith(".md") else configured + ".md"
        return self.output_dir.name + ".md"

    @property
    def index_title(self) -> str:
        return self.data["index"].get("title", "飞书知识库总索引")

    @property
    def log_level(self) -> str:
        return self.data["logging"].get("level", "INFO")

    @property
    def log_file(self) -> Path:
        return self._resolve_runtime(self.data["logging"].get("log_file", ""), "sync.log")


# ============================================================
# 日志初始化
# ============================================================
def setup_logging(cfg: Config):
    level = getattr(logging, cfg.log_level.upper(), logging.INFO)
    log_fmt = "%(asctime)s [%(levelname)s] %(message)s"
    # 确保日志目录（技能 tmp 目录）存在
    cfg.log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=level,
        format=log_fmt,
        handlers=[
            logging.FileHandler(cfg.log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


# ============================================================
# lark-cli 封装
# ============================================================
class LarkClient:
    """封装 lark-cli 命令调用，支持自动探测 lark-cli 路径"""

    # lark-cli 可能的安装路径（按优先级排序）
    CANDIDATE_PATTERNS = [
        # Doubao Work 沙箱环境
        r"%LOCALAPPDATA%\DoubaoWork\User Data\Default\sandbox_envs_dir\envs\*\override_dlcs\lark-cli.EXE",
        r"%LOCALAPPDATA%\DoubaoWork\User Data\*\sandbox_envs_dir\envs\*\override_dlcs\lark-cli.EXE",
        # 常见安装位置
        r"C:\Program Files\lark-cli\lark-cli.exe",
        r"C:\Program Files (x86)\lark-cli\lark-cli.exe",
        r"%USERPROFILE%\AppData\Local\Programs\lark-cli\lark-cli.exe",
        r"%USERPROFILE%\scoop\shims\lark-cli.exe",
    ]

    def __init__(self, cli_path: str = None):
        self.logger = logging.getLogger("lark")
        self.cli_path = cli_path or self._detect_cli_path()
        if not self.cli_path:
            self.logger.warning("未找到 lark-cli，将尝试使用 PATH 中的 lark-cli")
            self.cli_path = "lark-cli"

    def _detect_cli_path(self) -> Optional[str]:
        """自动探测 lark-cli 可执行文件路径"""
        import glob
        import shutil

        # 1. 先检查 PATH
        path = shutil.which("lark-cli") or shutil.which("lark-cli.exe")
        if path:
            self.logger.info(f"在 PATH 中找到 lark-cli: {path}")
            return path

        # 2. 检查候选路径模式
        for pattern in self.CANDIDATE_PATTERNS:
            expanded = os.path.expandvars(pattern)
            matches = glob.glob(expanded)
            if matches:
                self.logger.info(f"在候选路径中找到 lark-cli: {matches[0]}")
                return matches[0]

        # 3. 在 Doubao Work 目录下有限深度搜索
        doubao_base = os.path.expandvars(r"%LOCALAPPDATA%\DoubaoWork")
        if os.path.exists(doubao_base):
            for root, dirs, files in os.walk(doubao_base):
                # 限制搜索深度，避免太慢
                depth = root.replace(doubao_base, "").count(os.sep)
                if depth > 5:
                    dirs.clear()
                    continue
                for f in files:
                    if f.lower() in ("lark-cli.exe", "lark-cli"):
                        found = os.path.join(root, f)
                        self.logger.info(f"搜索到 lark-cli: {found}")
                        return found

        return None

    def _run(self, args: list, timeout: int = 60) -> tuple:
        """执行 lark-cli 命令，返回 (success, stdout, stderr)"""
        cmd = [self.cli_path] + args
        self.logger.debug(f"执行: {' '.join(cmd)}")
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
            )
            if result.returncode != 0:
                self.logger.warning(f"命令返回码 {result.returncode}: {result.stderr[:200]}")
            return result.returncode == 0, result.stdout, result.stderr
        except subprocess.TimeoutExpired:
            self.logger.error(f"命令超时: {' '.join(cmd)}")
            return False, "", "timeout"
        except FileNotFoundError:
            self.logger.error("未找到 lark-cli，请确认已安装并在 PATH 中")
            return False, "", "lark-cli not found"

    def list_folder_files(self, folder_token: str, page_size: int = 50) -> list:
        """列出文件夹下的文件，返回文件列表"""
        success, stdout, stderr = self._run(
            [
                "drive", "files", "list",
                "--folder-token", folder_token,
                "--page-size", str(page_size),
                "--as", "user",
                "--format", "json",
            ],
            timeout=30,
        )
        if not success:
            self.logger.error(f"列出文件夹失败 [{folder_token}]: {stderr}")
            return []

        try:
            data = json.loads(stdout)
            files = data.get("data", {}).get("files", [])
            self.logger.info(f"文件夹 {folder_token[:20]}... 下有 {len(files)} 个项目")
            return files
        except json.JSONDecodeError:
            self.logger.error(f"JSON 解析失败: {stdout[:200]}")
            return []

    def fetch_doc_markdown(self, url_or_token: str) -> Optional[str]:
        """读取文档内容为 Markdown"""
        success, stdout, stderr = self._run(
            ["drive", "+fetch", "--url", url_or_token, "--as", "user"],
            timeout=60,
        )
        if not success:
            self.logger.warning(f"读取文档失败 [{url_or_token[:30]}]: {stderr[:200]}")
            return None
        return stdout

    def inspect_url(self, url: str) -> Optional[dict]:
        """检视 URL，获取文档类型、token、标题等元信息"""
        success, stdout, stderr = self._run(
            ["drive", "+inspect", "--url", url, "--as", "user", "--format", "json"],
            timeout=30,
        )
        if not success:
            self.logger.warning(f"检视 URL 失败 [{url[:50]}]: {stderr[:200]}")
            return None
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return None

    def list_wiki_nodes(self, space_id: str, parent_node_token: str = None) -> list:
        """列出知识库节点"""
        args = ["wiki", "+node-list", "--space-id", space_id, "--as", "user", "--format", "json"]
        if parent_node_token:
            args += ["--parent-node-token", parent_node_token]
        success, stdout, stderr = self._run(args, timeout=30)
        if not success:
            self.logger.error(f"列出 wiki 节点失败: {stderr}")
            return []
        try:
            data = json.loads(stdout)
            return data.get("data", {}).get("items", [])
        except json.JSONDecodeError:
            return []

    def search_chat(self, query: str) -> Optional[dict]:
        """按群名关键词搜索群聊，返回第一个匹配的群信息"""
        success, stdout, stderr = self._run(
            ["im", "+chat-search", "--query", query, "--as", "user", "--format", "json"],
            timeout=30,
        )
        if not success:
            self.logger.warning(f"搜索群聊失败 [{query}]: {stderr[:200]}")
            return None
        try:
            data = json.loads(stdout)
            items = data.get("data", {}).get("items", [])
            if items:
                return items[0]
            return None
        except json.JSONDecodeError:
            return None

    def list_chat_messages(self, chat_id: str, start_time: str = None,
                           end_time: str = None, page_size: int = 50) -> list:
        """
        列出群聊消息
        :param chat_id: 群聊 ID (oc_xxx)
        :param start_time: 起始时间 (ISO 格式或时间戳)
        :param end_time: 结束时间
        :param page_size: 每页条数
        :return: 消息列表
        """
        args = [
            "im", "+chat-messages-list",
            "--chat-id", chat_id,
            "--page-size", str(page_size),
            "--as", "user",
            "--format", "json",
        ]
        if start_time:
            args += ["--start-time", start_time]
        if end_time:
            args += ["--end-time", end_time]

        success, stdout, stderr = self._run(args, timeout=60)
        if not success:
            self.logger.warning(f"列出群消息失败 [{chat_id}]: {stderr[:200]}")
            return []
        try:
            data = json.loads(stdout)
            return data.get("data", {}).get("items", [])
        except json.JSONDecodeError:
            self.logger.error(f"群消息 JSON 解析失败: {stdout[:200]}")
            return []

    def list_root_folders(self) -> list:
        """列出用户云空间根目录下的文件夹"""
        success, stdout, stderr = self._run(
            ["drive", "files", "list", "--as", "user", "--format", "json"],
            timeout=30,
        )
        if not success:
            self.logger.error(f"列出根目录失败: {stderr}")
            return []
        try:
            data = json.loads(stdout)
            files = data.get("data", {}).get("files", [])
            # 只返回文件夹
            return [f for f in files if f.get("type") == "folder"]
        except json.JSONDecodeError:
            return []

    def list_my_chats(self) -> list:
        """列出当前用户加入的群聊"""
        success, stdout, stderr = self._run(
            ["im", "+chat-list", "--as", "user", "--format", "json"],
            timeout=30,
        )
        if not success:
            self.logger.warning(f"列出群聊失败: {stderr[:200]}")
            return []
        try:
            data = json.loads(stdout)
            return data.get("data", {}).get("items", [])
        except json.JSONDecodeError:
            return []


# ============================================================
# 飞书开放平台 API 客户端（不依赖 lark-cli，直接 HTTP 调用）
# ============================================================
class FeishuAPIClient:
    """
    直接调用飞书开放平台 API，用 tenant_access_token 认证
    替代 lark-cli，避免登录态问题
    """

    BASE_URL = "https://open.feishu.cn/open-apis"
    OAUTH_REDIRECT_PORT = 8765
    TOKEN_CACHE_FILE = ".user_token.json"

    def __init__(self, app_id: str, app_secret: str, logger=None,
                 auth_mode: str = "tenant", token_cache_dir: str = "."):
        self.app_id = app_id
        self.app_secret = app_secret
        self.logger = logger or logging.getLogger("feishu-api")
        self.auth_mode = auth_mode  # "tenant" 或 "user"
        self._token = None  # tenant_access_token
        self._token_expire_at = 0
        # user_access_token 相关
        self._user_token = None
        self._user_token_expire_at = 0
        self._refresh_token = None
        self._refresh_token_expire_at = 0
        self._token_cache_path = Path(token_cache_dir) / self.TOKEN_CACHE_FILE
        # 如果是用户模式，尝试从缓存加载 token
        if self.auth_mode == "user":
            self._load_user_token_cache()

    def _get_token(self) -> Optional[str]:
        """获取 tenant_access_token，自动缓存和刷新"""
        import time
        now = time.time()
        if self._token and now < self._token_expire_at - 60:  # 提前60秒刷新
            return self._token

        try:
            import requests
            resp = requests.post(
                f"{self.BASE_URL}/auth/v3/tenant_access_token/internal",
                json={"app_id": self.app_id, "app_secret": self.app_secret},
                timeout=10,
            )
            data = resp.json()
            if data.get("code") == 0:
                self._token = data["tenant_access_token"]
                self._token_expire_at = now + data.get("expire", 7200)
                self.logger.debug("获取 tenant_access_token 成功")
                return self._token
            else:
                self.logger.error(f"获取 token 失败: {data.get('msg')}")
                return None
        except Exception as e:
            self.logger.error(f"获取 token 异常: {e}")
            return None

    # ============================================================
    # 用户身份 OAuth 授权相关
    # ============================================================
    def _load_user_token_cache(self):
        """从缓存文件加载用户 token"""
        try:
            if self._token_cache_path.exists():
                with open(self._token_cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self._user_token = data.get("access_token")
                self._user_token_expire_at = data.get("access_token_expire_at", 0)
                self._refresh_token = data.get("refresh_token")
                self._refresh_token_expire_at = data.get("refresh_token_expire_at", 0)
                if self._user_token:
                    self.logger.debug("从缓存加载 user_access_token 成功")
        except Exception as e:
            self.logger.warning(f"加载用户 token 缓存失败: {e}")

    def _save_user_token_cache(self):
        """保存用户 token 到缓存文件"""
        try:
            data = {
                "access_token": self._user_token,
                "access_token_expire_at": self._user_token_expire_at,
                "refresh_token": self._refresh_token,
                "refresh_token_expire_at": self._refresh_token_expire_at,
            }
            self._token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._token_cache_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.logger.warning(f"保存用户 token 缓存失败: {e}")

    def _get_user_token(self) -> Optional[str]:
        """获取 user_access_token，自动缓存和刷新"""
        import time
        now = time.time()
        # 如果 access_token 还有效，直接返回
        if self._user_token and now < self._user_token_expire_at - 60:
            return self._user_token
        # 否则尝试用 refresh_token 刷新
        if self._refresh_token and now < self._refresh_token_expire_at - 60:
            self.logger.info("user_access_token 已过期，正在刷新...")
            if self._refresh_user_token():
                return self._user_token
        # refresh_token 也过期了，需要重新授权
        self.logger.warning("用户 token 已过期，请重新运行 OAuth 授权")
        return None

    def _exchange_code_for_token(self, code: str) -> bool:
        """用授权码换取 user_access_token"""
        import time
        # 注意：换取用户 token 时必须用 tenant_access_token 认证
        result = self._request(
            "POST",
            "/authen/v1/oidc/access_token",
            data={
                "grant_type": "authorization_code",
                "code": code,
            },
            force_tenant_token=True,
        )
        if not result or result.get("code") != 0:
            self.logger.error(f"换取用户 token 失败: {result}")
            return False

        data = result.get("data", {})
        now = time.time()
        self._user_token = data.get("access_token")
        self._user_token_expire_at = now + data.get("expires_in", 7200)
        self._refresh_token = data.get("refresh_token")
        self._refresh_token_expire_at = now + data.get("refresh_expires_in", 2592000)
        self._save_user_token_cache()
        self.logger.info("获取 user_access_token 成功")
        return True

    def _refresh_user_token(self) -> bool:
        """用 refresh_token 刷新 user_access_token"""
        import time
        result = self._request(
            "POST",
            "/authen/v1/oidc/refresh_access_token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
            },
            force_tenant_token=True,
        )
        if not result or result.get("code") != 0:
            self.logger.error(f"刷新用户 token 失败: {result}")
            return False

        data = result.get("data", {})
        now = time.time()
        self._user_token = data.get("access_token")
        self._user_token_expire_at = now + data.get("expires_in", 7200)
        self._refresh_token = data.get("refresh_token")
        self._refresh_token_expire_at = now + data.get("refresh_expires_in", 2592000)
        self._save_user_token_cache()
        self.logger.info("刷新 user_access_token 成功")
        return True

    def start_oauth_flow(self) -> bool:
        """启动 OAuth 授权流程，打开浏览器让用户授权"""
        import webbrowser
        import urllib.parse
        import threading
        import http.server
        import socketserver

        redirect_uri = f"http://localhost:{self.OAUTH_REDIRECT_PORT}/callback"
        auth_url = (
            f"https://open.feishu.cn/open-apis/authen/v1/authorize"
            f"?app_id={urllib.parse.quote(self.app_id)}"
            f"&redirect_uri={urllib.parse.quote(redirect_uri)}"
            f"&state=feishu_sync"
        )

        # 用于在线程间传递授权码
        auth_result = {"code": None, "error": None}

        class OAuthHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                from urllib.parse import urlparse, parse_qs
                parsed = urlparse(self.path)
                if parsed.path == "/callback":
                    params = parse_qs(parsed.query)
                    code = params.get("code", [None])[0]
                    state = params.get("state", [None])[0]
                    if code:
                        auth_result["code"] = code
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.end_headers()
                        self.wfile.write("<h1>授权成功！</h1><p>可以关闭此页面，回到命令行窗口查看同步进度。</p>".encode("utf-8"))
                    else:
                        auth_result["error"] = params.get("error", ["unknown"])[0]
                        self.send_response(400)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.end_headers()
                        self.wfile.write("<h1>授权失败</h1>".encode("utf-8"))
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                pass  # 静默日志

        # 启动本地 HTTP 服务器
        server = None
        try:
            server = socketserver.TCPServer(("localhost", self.OAUTH_REDIRECT_PORT), OAuthHandler)
            server.timeout = 120  # 2分钟超时
            print()
            print("=" * 60)
            print("  飞书 OAuth 授权")
            print("=" * 60)
            print()
            print("正在打开浏览器进行授权...")
            print("如果浏览器没有自动打开，请手动复制以下链接到浏览器：")
            print()
            print(auth_url)
            print()
            print("授权成功后此窗口会自动继续...")
            print()

            # 打开浏览器
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass

            # 等待回调（最多2分钟）
            server.handle_request()

            if auth_result["code"]:
                print("授权成功，正在获取用户 token...")
                return self._exchange_code_for_token(auth_result["code"])
            else:
                print(f"授权失败: {auth_result['error']}")
                return False

        except OSError as e:
            if "Address already in use" in str(e):
                self.logger.error(f"端口 {self.OAUTH_REDIRECT_PORT} 被占用，请关闭占用该端口的程序后重试")
            else:
                self.logger.error(f"启动本地回调服务器失败: {e}")
            return False
        finally:
            if server:
                server.server_close()

    def _request(self, method: str, path: str, params: dict = None,
                 data: dict = None, timeout: int = 30,
                 force_tenant_token: bool = False) -> Optional[dict]:
        """发送飞书 API 请求，force_tenant_token=True 时强制用应用身份（如换取用户token时）"""
        import requests
        if self.auth_mode == "user" and not force_tenant_token:
            token = self._get_user_token()
        else:
            token = self._get_token()
        if not token:
            return None

        url = f"{self.BASE_URL}{path}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }

        try:
            if method.upper() == "GET":
                resp = requests.get(url, headers=headers, params=params, timeout=timeout)
            else:
                resp = requests.post(url, headers=headers, json=data, timeout=timeout)

            result = resp.json()
            if result.get("code") != 0:
                self.logger.warning(f"API 错误 [{path}]: code={result.get('code')}, msg={result.get('msg')}")
            return result
        except Exception as e:
            self.logger.error(f"API 请求异常 [{path}]: {e}")
            return None

    def list_folder_files(self, folder_token: str = "", page_size: int = 50) -> list:
        """列出文件夹下的文件，folder_token 为空则列根目录"""
        params = {"page_size": page_size}
        if folder_token:
            params["folder_token"] = folder_token

        result = self._request("GET", "/drive/v1/files", params=params)
        if not result or result.get("code") != 0:
            return []

        files = result.get("data", {}).get("files", [])
        # 统一字段名，和 lark-cli 输出保持一致
        normalized = []
        for f in files:
            normalized.append({
                "token": f.get("file_token", f.get("token", "")),
                "name": f.get("name", ""),
                "type": f.get("type", ""),
                "modified_time": f.get("modified_time", ""),
                "created_time": f.get("created_time", ""),
                "url": f.get("url", ""),
            })
        return normalized

    def get_folder_meta(self, folder_token: str) -> Optional[dict]:
        """获取云盘文件夹元信息（名称/链接/修改时间），用于在索引里记录云盘↔本地映射"""
        if not folder_token:
            return None
        result = self._request(
            "POST", "/drive/v1/metas/batch_query",
            data={
                "request_docs": [{"doc_token": folder_token, "doc_type": "folder"}],
                "with_url": True,
            },
        )
        if not result or result.get("code") != 0:
            return None
        metas = result.get("data", {}).get("metas") or []
        return metas[0] if metas else None

    def get_docs_meta(self, docs: list) -> dict:
        """
        批量获取文档元信息（标题/类型/链接）
        :param docs: [{"doc_token":..., "doc_type":...}]，doc_type 支持 docx/sheet/bitable/slides/wiki 等
        :return: {token: {title, doc_type, url, ...}}，wiki 节点额外含 obj_token
        """
        out = {}
        if not docs:
            return out
        # wiki 节点走 wiki API（batch_query 对 wiki 只返回底层 obj 文档）
        plain = []
        for d in docs:
            tok = (d.get("doc_token") or "").strip()
            ty = (d.get("doc_type") or "").strip()
            if not tok:
                continue
            if ty == "wiki":
                r = self._request("GET", "/wiki/v2/spaces/get_node", params={"token": tok})
                node = (r or {}).get("data", {}).get("node") or {}
                if node:
                    out[tok] = {
                        "title": node.get("title", ""),
                        "doc_type": node.get("obj_type") or "docx",
                        "url": node.get("url", ""),
                        "obj_token": node.get("obj_token", ""),
                    }
                    continue
            plain.append({"doc_token": tok, "doc_type": ty or "docx"})

        # 分批（每批 20 个）
        for i in range(0, len(plain), 20):
            batch = plain[i:i + 20]
            r = self._request("POST", "/drive/v1/metas/batch_query",
                              data={"request_docs": batch, "with_url": True})
            for m in ((r or {}).get("data") or {}).get("metas") or []:
                tok = m.get("doc_token", "")
                req = m.get("request_doc_info") or {}
                key = req.get("doc_token") or tok
                out[key] = {
                    "title": m.get("title", ""),
                    "doc_type": m.get("doc_type", ""),
                    "url": m.get("url", ""),
                }
        return out

    def get_chat_members_map(self, chat_id: str, page_size: int = 100) -> dict:
        """拉取群成员 open_id → 姓名 映射（用于把 @ou_xxx 还原成 @人名）

        群成员接口只需要 IM 读权限，比通讯录接口（contact:contact.base:readonly）
        更容易开通，因此作为姓名的主要来源。
        """
        out = {}
        if not chat_id:
            return out
        page_token = ""
        while True:
            params = {"member_id_type": "open_id", "page_size": page_size}
            if page_token:
                params["page_token"] = page_token
            result = self._request("GET", f"/im/v1/chats/{chat_id}/members", params=params)
            if not result or result.get("code") != 0:
                break
            data = result.get("data", {}) or {}
            for m in data.get("items", []) or []:
                mid = m.get("member_id", "")
                name = m.get("name") or m.get("member_name") or ""
                if mid and name:
                    out[mid] = name
            if not data.get("has_more"):
                break
            page_token = data.get("page_token", "")
            if not page_token:
                break
        return out

    def get_user_names(self, open_ids: list) -> dict:
        """用通讯录批量接口把 open_id 换成姓名

        需要应用具备通讯录权限（contact:contact.base:readonly）且用户在该应用的
        通讯录可见范围内；没有权限时返回 {}，调用方自动回退到群成员名单。
        """
        out = {}
        ids = [i for i in dict.fromkeys(open_ids) if i]
        if not ids:
            return out
        for i in range(0, len(ids), 50):
            batch = ids[i:i + 50]
            result = self._request(
                "GET", "/contact/v3/users/batch",
                params={"user_ids": batch, "user_id_type": "open_id"},
                force_tenant_token=True,
            )
            if not result or result.get("code") != 0:
                continue
            for u in ((result.get("data") or {}).get("items") or []):
                oid = u.get("open_id") or u.get("user_id") or ""
                nm = u.get("name") or ""
                if oid and nm:
                    out[oid] = nm
        return out

    def list_root_folders(self) -> list:
        """列出根目录下的文件夹"""
        files = self.list_folder_files("")
        return [f for f in files if f.get("type") == "folder"]

    def list_my_chats(self) -> list:
        """列出当前用户可见的群聊（自动分页获取全部）"""
        all_chats = []
        page_token = ""
        page_size = 100

        while True:
            params = {"page_size": page_size}
            if page_token:
                params["page_token"] = page_token

            result = self._request("GET", "/im/v1/chats", params=params)
            if not result or result.get("code") != 0:
                break

            items = result.get("data", {}).get("items", [])
            for chat in items:
                all_chats.append({
                    "chat_id": chat.get("chat_id", ""),
                    "name": chat.get("name", ""),
                    "description": chat.get("description", ""),
                })

            has_more = result.get("data", {}).get("has_more", False)
            page_token = result.get("data", {}).get("page_token", "")
            if not has_more or not page_token:
                break

        return all_chats

    def list_chat_messages(self, chat_id: str, start_time: str = None,
                           end_time: str = None, page_size: int = 50,
                           max_messages: int = 0) -> list:
        """列出群聊消息（自动分页拉全，max_messages>0 时限制总条数）"""
        normalized = []
        page_token = ""
        base_params = {
            "container_id_type": "chat",
            "container_id": chat_id,
            "page_size": page_size,
            "sort_type": "ByCreateTimeDesc",
        }
        if start_time:
            base_params["start_time"] = self._to_timestamp(start_time)
        if end_time:
            base_params["end_time"] = self._to_timestamp(end_time)

        while True:
            params = dict(base_params)
            if page_token:
                params["page_token"] = page_token

            result = self._request("GET", "/im/v1/messages", params=params)
            if not result or result.get("code") != 0:
                break

            data = result.get("data", {})
            items = data.get("items", [])
            for msg in items:
                normalized.append({
                    "message_id": msg.get("message_id", ""),
                    "msg_type": msg.get("msg_type", ""),
                    "create_time": msg.get("create_time", ""),
                    "body": {"content": msg.get("body", {}).get("content", "")},
                    "sender": msg.get("sender", {}),
                })

            has_more = data.get("has_more", False)
            page_token = data.get("page_token", "")
            if not has_more or not page_token:
                break
            if max_messages and len(normalized) >= max_messages:
                break

        if max_messages and len(normalized) > max_messages:
            normalized = normalized[:max_messages]
        return normalized

    def _to_timestamp(self, time_str: str) -> str:
        """将日期时间字符串转为秒级时间戳"""
        try:
            from datetime import datetime
            if isinstance(time_str, (int, float)):
                return str(int(time_str))
            dt = datetime.strptime(time_str, "%Y-%m-%d %H:%M:%S")
            return str(int(dt.timestamp()))
        except Exception:
            return ""

    def inspect_url(self, url: str) -> Optional[dict]:
        """
        检视 URL，获取文档类型、token、标题
        这里用简单的 URL 解析，不调用额外 API
        """
        import re
        info = {"data": {}}

        # 从 URL 中提取类型和 token
        patterns = [
            (r"/docx/([a-zA-Z0-9]+)", "docx"),
            (r"/doc/([a-zA-Z0-9]+)", "docx"),
            (r"/sheets/([a-zA-Z0-9]+)", "sheet"),
            (r"/wiki/([a-zA-Z0-9]+)", "wiki"),
            (r"/base/([a-zA-Z0-9]+)", "bitable"),
            (r"/slides/([a-zA-Z0-9]+)", "slides"),
        ]
        for pattern, doc_type in patterns:
            match = re.search(pattern, url)
            if match:
                info["data"]["token"] = match.group(1)
                info["data"]["type"] = doc_type
                info["data"]["title"] = ""  # 标题需要额外获取
                break

        return info if info["data"] else None

    def fetch_doc_content(self, url: str, doc_type: str = None) -> Optional[str]:
        """
        用飞书原生 API 获取文档内容（基础导出，不依赖 feishu-docx）
        支持 docx 文档的纯文本读取，其他类型返回提示
        """
        import re
        # 从 URL 提取 token 和类型
        token = ""
        if not doc_type:
            info = self.inspect_url(url)
            if info and info.get("data"):
                token = info["data"].get("token", "")
                doc_type = info["data"].get("type", "")
        else:
            # 从 URL 提取 token
            patterns = [
                (r"/docx/([a-zA-Z0-9]+)", "docx"),
                (r"/doc/([a-zA-Z0-9]+)", "docx"),
                (r"/sheets/([a-zA-Z0-9]+)", "sheet"),
                (r"/wiki/([a-zA-Z0-9]+)", "wiki"),
                (r"/base/([a-zA-Z0-9]+)", "bitable"),
                (r"/slides/([a-zA-Z0-9]+)", "slides"),
            ]
            for pattern, _ in patterns:
                match = re.search(pattern, url)
                if match:
                    token = match.group(1)
                    break

        if not token or not doc_type:
            self.logger.warning(f"无法解析文档 URL: {url[:50]}")
            return None

        # 根据文档类型调用不同 API
        if doc_type in ("docx", "doc"):
            return self._fetch_docx_content(token)
        elif doc_type == "sheet":
            return self._fetch_sheet_content(token)
        elif doc_type == "bitable":
            return f"# 多维表格\n\n> 多维表格内容暂不支持基础导出，请安装 feishu-docx 获取完整内容\n\n文档链接: {url}"
        elif doc_type == "slides":
            return f"# 幻灯片\n\n> 幻灯片内容暂不支持基础导出，请安装 feishu-docx 获取完整内容\n\n文档链接: {url}"
        elif doc_type == "wiki":
            # wiki 需要先解析为底层文档，这里简单返回提示
            return f"# 知识库节点\n\n> 知识库节点内容暂不支持基础导出，请安装 feishu-docx 获取完整内容\n\n文档链接: {url}"
        else:
            self.logger.warning(f"不支持的文档类型: {doc_type}")
            return None

    def _fetch_docx_content(self, document_id: str) -> Optional[str]:
        """获取 docx 文档的纯文本内容"""
        result = self._request(
            "GET",
            f"/docx/v1/documents/{document_id}/raw_content",
        )
        if not result or result.get("code") != 0:
            self.logger.warning(f"获取文档内容失败: {result.get('msg') if result else 'unknown'}")
            return None

        content = result.get("data", {}).get("content", "")
        if not content:
            return None

        # 简单包装成 Markdown（纯文本，保留换行）
        # 尝试获取文档标题
        title_result = self._request("GET", f"/docx/v1/documents/{document_id}")
        title = ""
        if title_result and title_result.get("code") == 0:
            title = title_result.get("data", {}).get("document", {}).get("title", "")

        markdown = ""
        if title:
            markdown += f"# {title}\n\n"
        markdown += content
        return markdown

    def _fetch_sheet_content(self, spreadsheet_token: str) -> Optional[str]:
        """获取电子表格的基本信息和第一个工作表内容"""
        # 获取工作表列表
        result = self._request(
            "GET",
            f"/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query",
        )
        if not result or result.get("code") != 0:
            self.logger.warning(f"获取工作表列表失败: {result.get('msg') if result else 'unknown'}")
            return None

        sheets = result.get("data", {}).get("sheets", [])
        if not sheets:
            return None

        markdown = f"# 电子表格\n\n"
        markdown += f"共 {len(sheets)} 个工作表\n\n"

        # 只获取第一个工作表的前 100 行
        first_sheet = sheets[0]
        sheet_id = first_sheet.get("sheet_id", "")
        sheet_title = first_sheet.get("title", "Sheet1")
        markdown += f"## {sheet_title}\n\n"

        # 获取单元格数据
        range_str = f"{sheet_id}!A1:Z100"
        data_result = self._request(
            "GET",
            f"/sheets/v2/spreadsheets/{spreadsheet_token}/values/{range_str}",
        )
        if data_result and data_result.get("code") == 0:
            values = data_result.get("data", {}).get("valueRange", {}).get("values", [])
            if values:
                # 转换为 Markdown 表格
                for i, row in enumerate(values):
                    if i == 0:
                        markdown += "| " + " | ".join(str(c) if c else "" for c in row) + " |\n"
                        markdown += "| " + " | ".join(["---"] * len(row)) + " |\n"
                    else:
                        markdown += "| " + " | ".join(str(c) if c else "" for c in row) + " |\n"
                markdown += "\n"

        if len(sheets) > 1:
            markdown += f"> 仅显示第一个工作表，共 {len(sheets)} 个工作表\n"

        return markdown


# ============================================================
# feishu-docx 导出引擎（高质量文档转 Markdown）
# ============================================================
class FeishuDocxExporter:
    """
    封装 feishu-docx CLI，作为高质量文档导出引擎
    项目地址：https://github.com/leemysw/feishu-docx
    """

    def __init__(self, cli_path: str = None, app_id: str = None,
                 app_secret: str = None, logger=None, user_token: str = None,
                 tmp_dir: str = None, timeout: int = 600):
        self.logger = logger or logging.getLogger("feishu-docx")
        self.cli_path = cli_path or self._detect_cli_path()
        self.app_id = app_id
        self.app_secret = app_secret
        self.user_token = user_token  # 用户身份 token（用于访问群聊等私有文档）
        self._configured = False
        self.export_timeout = int(timeout) if timeout else 600
        self.last_resource_dir = None  # 最近一次导出的资源目录（图片/附件）
        # 技能专属临时目录：feishu-docx 会在此目录下生成 doc-fetch-resources 等资源
        self.tmp_dir = Path(tmp_dir) if tmp_dir else Path(os.environ.get("TEMP", "/tmp")) / "feishu_sync_tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

        if self.cli_path:
            self._ensure_config()

    def _detect_cli_path(self) -> Optional[str]:
        """自动探测 feishu-docx 可执行文件路径"""
        import shutil
        path = shutil.which("feishu-docx")
        if path:
            self.logger.info(f"找到 feishu-docx: {path}")
            return path
        return None

    def is_available(self) -> bool:
        """检查 feishu-docx 是否可用"""
        return self.cli_path is not None and self._configured

    def _ensure_config(self):
        """确保 feishu-docx 已配置凭证（已配置过就直接复用，避免交互式命令卡住）"""
        # 先看 CLII 已有配置：~/.feishu-docx 里通常已存好，能复用就不必再 set
        ok, out, _ = self._run(["config", "show"], timeout=20)
        if ok and "app id" in (out or "").lower() and "已设置" in out:
            self._configured = True
            self.logger.info("feishu-docx 已配置凭证（复用现有配置）")
            return

        if not self.app_id or not self.app_secret:
            self.logger.warning("feishu-docx 未配置 app_id/app_secret，将回退到基础导出")
            return

        success, stdout, stderr = self._run([
            "config", "set",
            "--app-id", self.app_id,
            "--app-secret", self.app_secret,
        ], timeout=20)
        if success:
            self._configured = True
            self.logger.info("feishu-docx 凭证配置成功")
        else:
            self.logger.warning(f"feishu-docx 配置失败: {stderr[:200]}")

    def _run(self, args: list, timeout: int = 120) -> tuple:
        """执行 feishu-docx 命令，自动处理编码（Windows 上可能是 GBK）"""
        cmd = [self.cli_path] + args
        self.logger.debug(f"执行: {' '.join(cmd)}")
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout,
                # 关键：让 feishu-docx 在技能 tmp 目录下工作，
                # 避免在运行目录生成 doc-fetch-resources 等随机文件夹
                cwd=str(self.tmp_dir),
                # 关键：关闭 stdin，避免任何交互式提示把进程挂住
                stdin=subprocess.DEVNULL,
            )
            # 手动解码：先尝试 UTF-8，失败则用 GBK，再失败用 latin-1
            stdout = self._decode_bytes(result.stdout)
            stderr = self._decode_bytes(result.stderr)
            return result.returncode == 0, stdout, stderr
        except subprocess.TimeoutExpired:
            self.logger.error(f"feishu-docx 命令超时（{timeout}秒）")
            return False, "", "timeout"
        except FileNotFoundError:
            self.logger.error(f"feishu-docx 可执行文件未找到: {self.cli_path}")
            return False, "", "not found"
        except Exception as e:
            self.logger.error(f"feishu-docx 命令异常: {type(e).__name__}: {e}")
            return False, "", f"exception: {e}"

    @staticmethod
    def _decode_bytes(data: bytes) -> str:
        """自动检测并解码字节，支持 UTF-8/GBK/latin-1"""
        if not data:
            return ""
        # 先尝试 UTF-8
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            pass
        # 再尝试 GBK（Windows 中文环境）
        try:
            return data.decode("gbk")
        except UnicodeDecodeError:
            pass
        # 最后用 latin-1（不会报错）
        return data.decode("latin-1", errors="replace")

    def export_doc(self, doc_url: str, output_dir: Path) -> Optional[str]:
        """
        导出单篇飞书文档为 Markdown
        :param doc_url: 文档 URL 或 token
        :param output_dir: 输出目录
        :return: 生成的 Markdown 文件路径，失败返回 None
        """
        if not self.is_available():
            self.logger.warning(f"feishu-docx 不可用: cli_path={'有' if self.cli_path else '无'}, "
                            f"configured={'是' if self._configured else '否'}，将跳过")
            return None

        output_dir.mkdir(parents=True, exist_ok=True)

        cmd = ["export", doc_url, "-o", str(output_dir)]
        # 如果有用户 token，用用户身份导出（可访问群聊等私有文档）
        if self.user_token:
            cmd.extend(["-t", self.user_token])

        # 最多重试 2 次（应对偶发的网络/编码问题）
        for attempt in range(2):
            success, stdout, stderr = self._run(cmd, timeout=self.export_timeout)

            if success:
                # 查找生成的 markdown 文件
                md_files = list(output_dir.glob("*.md"))
                if md_files:
                    md_files.sort(key=lambda x: x.stat().st_mtime, reverse=True)
                    self.logger.info(f"feishu-docx 导出成功: {md_files[0].name}")
                    return str(md_files[0])
                else:
                    self.logger.warning(f"feishu-docx 命令成功但未找到 md 文件，stdout: {stdout[:300]}")
            else:
                self.logger.warning(f"feishu-docx 导出失败（第{attempt+1}次）[{doc_url[:50]}]")
                self.logger.warning(f"  stderr: {stderr[:300]}")
                self.logger.warning(f"  stdout: {stdout[:300]}")
                if attempt == 0:
                    self.logger.info("  正在重试...")
                    import time
                    time.sleep(2)

        return None

    def export_doc_to_string(self, doc_url: str) -> Optional[str]:
        """
        导出文档并返回 Markdown 字符串内容
        同时把图片/附件资源目录记录到 self.last_resource_dir，供写入时一并拷贝
        :param doc_url: 文档 URL
        :return: Markdown 内容字符串
        """
        # 使用技能专属临时目录，避免 tempfile 随机目录的编码/权限问题
        tmpdir = self.tmp_dir / "feishu_sync_tmp"
        tmpdir.mkdir(parents=True, exist_ok=True)
        self.last_resource_dir = None
        # 清理目录里的旧文件（含上次导出的资源目录）
        for f in tmpdir.iterdir():
            try:
                if f.is_dir():
                    shutil.rmtree(f, ignore_errors=True)
                else:
                    f.unlink()
            except Exception:
                pass

        md_path = self.export_doc(doc_url, tmpdir)
        if md_path and os.path.exists(md_path):
            # feishu-docx 会把图片放到与 md 同名的目录里，如「标题/xxx.png」
            res_dir = Path(md_path).with_suffix("")
            if res_dir.is_dir():
                self.last_resource_dir = res_dir
            try:
                with open(md_path, "r", encoding="utf-8") as f:
                    return f.read()
            except UnicodeDecodeError:
                # 如果 UTF-8 失败，尝试 GBK
                try:
                    with open(md_path, "r", encoding="gbk") as f:
                        return f.read()
                except Exception:
                    pass
        return None


# ============================================================
# 增量状态管理
# ============================================================
class StateManager:
    """管理增量同步状态"""

    def __init__(self, state_path: Path):
        self.state_path = state_path
        self.state = self._load()

    def _load(self) -> dict:
        if self.state_path.exists():
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, IOError):
                return {"docs": {}}
        return {"docs": {}}

    def save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)

    def get_doc(self, doc_token: str) -> Optional[dict]:
        return self.state.get("docs", {}).get(doc_token)

    def update_doc(self, doc_token: str, info: dict):
        if "docs" not in self.state:
            self.state["docs"] = {}
        self.state["docs"][doc_token] = info

    def needs_sync(self, doc_token: str, modified_time: str, doc_type: str) -> bool:
        """判断文档是否需要同步（增量模式下）"""
        existing = self.get_doc(doc_token)
        if not existing:
            return True
        if existing.get("modified_time") != modified_time:
            return True
        if existing.get("type") != doc_type:
            return True
        return False


# ============================================================
# 主题分类器
# ============================================================
class CategoryClassifier:
    """按规则对文档进行主题分类（默认归入会议纪要，不产生「未分类」）"""

    # 需要从路径/分类中剥离的中间目录名（避免在本地生成「飞书同步」父文件夹）
    STRIP_SEGMENTS = {"飞书同步", "未分类", "feishu-sync"}

    def __init__(self, rules: dict, mode: str, default: str, mappings: list = None):
        self.rules = rules or {}
        self.mode = mode
        # 兜底：绝不使用「未分类」，旧配置若写了未分类也归一为「会议纪要」
        self.default = default if default and default != "未分类" else "会议纪要"
        # 云盘文件夹 ↔ 本地文件夹映射：[{cloud_folder, cloud_url, local_folder}]
        self.mappings = mappings or []

    def classify(self, title: str, folder_path: str = "") -> str:
        """
        对文档进行分类
        优先级：云盘映射 > 关键词 > 文件夹路径 > 默认（会议纪要）
        """
        # 1. 云盘文件夹 ↔ 本地文件夹 直接映射（最高优先级）
        mapped = self._apply_mapping(folder_path)
        if mapped:
            return mapped

        # 2. 关键词匹配
        if self.mode in ("keyword", "hybrid"):
            result = self._match_keywords(title)
            if result:
                return self._normalize(result)

        # 3. 文件夹路径（取最后一级，剥离「飞书同步」等中间目录）
        if self.mode in ("folder", "hybrid"):
            result = self._from_folder_path(folder_path)
            if result:
                return self._normalize(result)

        return self.default

    def _normalize(self, category: str) -> str:
        """归一化分类名，杜绝「未分类」出现"""
        c = (category or "").strip()
        if not c or c == "未分类":
            return self.default
        return c

    def _match_keywords(self, title: str) -> Optional[str]:
        """按关键词匹配主题"""
        for category, rule in self.rules.items():
            keywords = rule.get("keywords", [])
            for kw in keywords:
                if kw.lower() in title.lower():
                    return category
        return None

    def _from_folder_path(self, folder_path: str) -> Optional[str]:
        """从文件夹路径提取分类（剥离「飞书同步」等中间目录，取最后一级）"""
        if not folder_path or folder_path == "/":
            return None
        parts = [p for p in folder_path.strip("/").split("/") if p]
        # 去掉中间的「飞书同步」「未分类」等目录段
        parts = [p for p in parts if p not in self.STRIP_SEGMENTS]
        if parts:
            return parts[-1]
        return None

    def _apply_mapping(self, folder_path: str) -> Optional[str]:
        """若文档所在的云盘文件夹命中映射，返回对应本地文件夹名"""
        if not self.mappings or not folder_path:
            return None
        parts = [p for p in folder_path.strip("/").split("/") if p]
        for m in self.mappings:
            cloud = (m.get("cloud_folder") or "").strip()
            local = (m.get("local_folder") or "").strip()
            if not cloud or not local:
                continue
            # 路径的任意一段或整条路径匹配云盘文件夹名即命中
            if cloud in parts or cloud == folder_path.strip("/"):
                return local
        return None

    def find_mapping(self, cloud_folder: str) -> Optional[dict]:
        """按云盘文件夹名查找映射（用于在索引中记录名称与链接）"""
        cloud = (cloud_folder or "").strip()
        for m in self.mappings:
            if (m.get("cloud_folder") or "").strip() == cloud:
                return m
        return None

    def find_mapping_by_path(self, folder_path: str) -> Optional[dict]:
        """按文档所在云盘文件夹路径查找映射（用于取本地文件夹绝对路径等覆盖值）"""
        if not self.mappings or not folder_path:
            return None
        parts = [p for p in folder_path.strip("/").split("/") if p]
        for m in self.mappings:
            cloud = (m.get("cloud_folder") or "").strip()
            if not cloud:
                continue
            if cloud in parts or cloud == folder_path.strip("/"):
                return m
        return None

    # ------------------------------------------------------------------
    # 二级目录归类（需求 1）：规则优先，置信度分高/中/低
    # 返回 (二级目录名, 置信度, 归类理由)
    # 置信度 low = 待确认，交给 AI 兜底或人工确认
    # ------------------------------------------------------------------
    @staticmethod
    def extract_title_topic(title: str) -> Optional[str]:
        """从标题中提取主题词（仅针对「日期前缀 + 主题」这类命名）。

        识别：
          - 「20261116-W15工业伺服产品定义」→ 去掉日期/编号前缀后取「工业伺服产品定义」
          - 「20261110-华科大唐国元老师水下电机」→ 「华科大唐国元老师水下电机」
        没有日期前缀的标题（如「武汉国创中心调研总结」）返回 None，交给 AI/人工确认。
        """
        t = (title or "").strip()
        if not t:
            return None
        # 去掉日期前缀（20261112 或 2026-11-12 或 20261112-）
        t2 = re.sub(r"^\d{4}[-./]?\d{2}[-./]?\d{2}[-_ ]*", "", t).strip()
        if t2 == t:
            # 没有日期前缀，无法可靠提取，返回 None
            return None
        if t2:
            # 再去掉编号前缀（如 W15、01.）
            t2 = re.sub(r"^[Ww]\s*\d{1,3}[-_.\s]*", "", t2).strip()
            if t2:
                return t2
        return None

    @staticmethod
    def _clip_topic(topic: str, limit: int = 24) -> str:
        """限制二级目录名长度，避免标题整段变成文件夹名"""
        t = (topic or "").strip()
        return t[:limit] if len(t) > limit else t

    def classify_subdir(self, title: str, folder_path: str = "",
                        source: str = "", existing_subdirs: list = None):
        """
        计算文档应落入的二级目录。

        优先级（高→低）：
          1. 云盘文件夹映射（folder_mappings）
          2. 云盘子文件夹路径最后一级（云盘来源）
          3. 标题里显式的【】/[] 主题
          4. 关键词规则（category.rules）
          5. 已存在的本地二级目录名命中标题
          6. 标题日期前缀主题
          7. 兜底「其他」（置信度 low，待 AI/人工确认）

        :return: (二级目录, 置信度 high/medium/low, 理由)
        """
        t = (title or "").strip()
        fp = (folder_path or "").strip()
        existing = [e for e in (existing_subdirs or []) if e]

        # 1. 云盘映射
        mapped = self._apply_mapping(fp)
        if mapped:
            return self._normalize(mapped), "high", "云盘映射"

        # 2. 云盘子文件夹路径（非「群聊」虚拟路径）
        if fp and not fp.startswith("群聊"):
            seg = self._from_folder_path(fp)
            if seg:
                return self._normalize(seg), "high", "云盘目录"

        # 3. 标题显式【】/[] 主题
        m = re.search(r"【(.+?)】", t) or re.search(r"\[(.+?)\]", t)
        if m:
            topic = m.group(1).strip()
            if topic:
                return self._clip_topic(topic), "high", "标题主题"

        # 4. 关键词规则
        kw = self._match_keywords(t)
        if kw:
            return self._normalize(kw), "high", "关键词"

        # 5. 已有本地二级目录名命中标题
        for sub in existing:
            if sub and sub.lower() in t.lower():
                return sub, "high", "已有目录"

        # 6. 标题日期前缀主题
        topic = self.extract_title_topic(t)
        if topic:
            return self._clip_topic(self._normalize(topic)), "medium", "标题模式"

        # 7. 兜底
        return "其他", "low", "待确认"



# ============================================================
# 群聊文档扫描器
# ============================================================
class ChatDocScanner:
    """从飞书群聊消息中提取云文档链接"""

    # 飞书文档 URL 正则匹配模式
    DOC_URL_PATTERNS = [
        (r"/docx/([a-zA-Z0-9]{10,})", "docx"),
        (r"/doc/([a-zA-Z0-9]{10,})", "docx"),
        (r"/sheets/([a-zA-Z0-9]{10,})", "sheet"),
        (r"/wiki/([a-zA-Z0-9]{10,})", "wiki"),
        (r"/base/([a-zA-Z0-9]{10,})", "bitable"),
        (r"/slides/([a-zA-Z0-9]{10,})", "slides"),
        (r"/drive/folder/([a-zA-Z0-9]{10,})", "folder"),
    ]

    # 无效 token 黑名单（URL 路径段，不是真正的文档 token）
    INVALID_TOKENS = {"view", "table", "app", "form", "dashboard", "page"}

    def __init__(self, lark_client: LarkClient, logger=None, tenant_host: str = ""):
        self.lark = lark_client
        self.logger = logger or logging.getLogger("chat_scanner")
        # 租户域名：从 source_folder 或 feishu.domain 推断，默认 my.feishu.cn
        self.tenant_host = (tenant_host or "").strip() or "my.feishu.cn"

    def extract_docs_from_message(self, message: dict, chat_name: str = "") -> list:
        """
        从单条消息中提取所有云文档链接
        :param message: 消息 dict
        :param chat_name: 群名（用于 folder_path 标记）
        :return: 文档列表 [{token, type, url, name, modified_time, folder_path}]
        """
        docs = []
        msg_type = message.get("msg_type", "")
        body = message.get("body", {})
        content_str = body.get("content", "")

        # 尝试解析消息内容 JSON
        content_data = None
        if content_str:
            try:
                content_data = json.loads(content_str)
            except json.JSONDecodeError:
                content_data = None

        # 从不同消息类型中提取文本
        text_parts = []
        if msg_type == "text" and content_data:
            text_parts.append(content_data.get("text", ""))
        elif msg_type == "post" and content_data:
            # 富文本消息，遍历所有段落
            for lang_content in content_data.values():
                if isinstance(lang_content, dict):
                    for para in lang_content.get("content", []):
                        for elem in para:
                            if elem.get("tag") == "text":
                                text_parts.append(elem.get("text", ""))
                            elif elem.get("tag") == "a":
                                text_parts.append(elem.get("href", ""))
                                text_parts.append(elem.get("text", ""))
        elif msg_type == "interactive" and content_data:
            # 卡片消息，递归提取文本和链接
            self._extract_from_card(content_data, text_parts)

        # 合并所有文本，搜索文档链接
        full_text = " ".join(text_parts)
        for pattern, doc_type in self.DOC_URL_PATTERNS:
            matches = re.findall(pattern, full_text)
            for token in matches:
                if doc_type == "folder":
                    continue  # 跳过文件夹链接
                # 过滤无效 token（URL 路径段，不是真正的文档 token）
                if token.lower() in self.INVALID_TOKENS:
                    continue
                url = self._build_url(doc_type, token)
                docs.append({
                    "token": token,
                    "type": doc_type,
                    "url": url,
                    "name": "",  # 群消息里的文档标题需要后续 inspect 获取
                    "modified_time": message.get("create_time", ""),
                    "folder_path": f"群聊/{chat_name}" if chat_name else "群聊",
                    "source": "chat",
                    "chat_name": chat_name,
                    "message_id": message.get("message_id", ""),
                })

        return docs

    def _extract_from_card(self, card: dict, text_parts: list):
        """递归从交互卡片中提取文本和链接"""
        if isinstance(card, dict):
            for key, value in card.items():
                if key in ("text", "content", "title") and isinstance(value, str):
                    text_parts.append(value)
                elif key == "url" and isinstance(value, str):
                    text_parts.append(value)
                elif key == "href" and isinstance(value, str):
                    text_parts.append(value)
                else:
                    self._extract_from_card(value, text_parts)
        elif isinstance(card, list):
            for item in card:
                self._extract_from_card(item, text_parts)

    def _build_url(self, doc_type: str, token: str) -> str:
        """构建完整的文档 URL（feishu-docx 需要完整 URL）"""
        type_map = {
            "docx": "docx",
            "sheet": "sheets",
            "bitable": "base",
            "slides": "slides",
            "wiki": "wiki",
        }
        path = type_map.get(doc_type, "docx")
        # 用租户域名拼绝对 URL（可用环境变量 FEISHU_DOMAIN 覆盖，feishu-docx 只认绝对地址）
        host = os.environ.get("FEISHU_DOMAIN", "").strip() or self.tenant_host
        host = host.replace("https://", "").replace("http://", "").strip("/")
        return f"https://{host}/{path}/{token}"

    def scan_chat(self, chat_id: str, chat_name: str,
                  start_time: str = None, max_messages: int = 500) -> list:
        """
        扫描单个群聊，提取所有云文档
        :param chat_id: 群聊 ID
        :param chat_name: 群名
        :param start_time: 起始时间
        :param max_messages: 最大扫描消息数
        :return: 去重后的文档列表
        """
        self.logger.info(f"扫描群聊: {chat_name} ({chat_id})")
        all_docs = []
        seen_tokens = set()

        messages = self.lark.list_chat_messages(
            chat_id, start_time=start_time, page_size=50,
            max_messages=max_messages,
        )
        self.logger.info(f"  获取到 {len(messages)} 条消息")

        for msg in messages[:max_messages]:
            docs = self.extract_docs_from_message(msg, chat_name)
            for doc in docs:
                if doc["token"] not in seen_tokens:
                    seen_tokens.add(doc["token"])
                    all_docs.append(doc)

        self.logger.info(f"  从群聊中提取到 {len(all_docs)} 篇不重复文档")
        return all_docs

    def resolve_doc_titles(self, docs: list) -> list:
        """
        对群聊中提取的文档解析真实标题。
        群消息里往往只有 token（name 被填成 token），此时同样需要解析。
        优先用批量元信息接口，失败回退 inspect_url。
        """
        need = [d for d in docs
                if not d.get("name") or d.get("name") == d.get("token")]
        if not need:
            return docs

        # 1. 批量元信息（含 wiki 节点）
        try:
            metas = self.lark.get_docs_meta(
                [{"doc_token": d["token"], "doc_type": d.get("type", "docx")} for d in need]
            )
        except Exception as e:
            self.logger.warning(f"批量获取文档元信息失败: {e}")
            metas = {}

        for doc in need:
            meta = metas.get(doc["token"])
            if meta and meta.get("title"):
                doc["name"] = meta["title"]
                if meta.get("doc_type"):
                    doc["type"] = meta["doc_type"]
                continue
            # 2. 回退 inspect_url
            try:
                info = self.lark.inspect_url(doc["url"])
            except Exception:
                info = None
            if info:
                doc["name"] = info.get("data", {}).get("title", "") or doc["token"]
                obj_type = info.get("data", {}).get("type", "")
                if obj_type:
                    doc["type"] = obj_type
            else:
                doc["name"] = f"未命名文档_{doc['token'][:8]}"
        return docs


# ============================================================
# Obsidian 写入器
# ============================================================
class ObsidianWriter:
    """将 Markdown 内容写入 Obsidian 库结构"""

    # 非法文件名字符替换表
    ILLEGAL_CHARS = r'[\\/:*?"<>|]'

    # 目录索引中受管区域的标记（用于增量更新，保留标记外的人工内容）
    INDEX_MARK_START = "<!-- FEISHU-SYNC-INDEX:BEGIN -->"
    INDEX_MARK_END = "<!-- FEISHU-SYNC-INDEX:END -->"

    def __init__(self, output_dir: Path, vault_name: str, index_filename: str = "",
                 write_mode: str = "category"):
        self.output_dir = output_dir
        self.vault_name = vault_name
        # 索引文件名：与本地输出文件夹同名（例如「飞书知识库.md」）
        self.index_filename = index_filename or (output_dir.name + ".md")
        self.write_mode = write_mode if write_mode in ("category", "flat") else "category"
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def _sanitize_filename(self, name: str) -> str:
        """清理文件名中的非法字符"""
        cleaned = re.sub(self.ILLEGAL_CHARS, "_", name)
        cleaned = cleaned.strip().rstrip(".")
        # 限制长度
        if len(cleaned) > 100:
            cleaned = cleaned[:100]
        return cleaned or "未命名"

    def resolve_dir(self, category: str, folder_override: str = "") -> Path:
        """计算文档应落到的本地文件夹

        :param folder_override: 云盘映射指定的本地文件夹（可为绝对路径）
        :param category: 二级目录名；为空时直接落在 output_dir（一级目录，不建子目录）
        """
        if folder_override:
            p = Path(folder_override)
            return p if p.is_absolute() else (self.output_dir / self._sanitize_filename(str(p)))
        cat = (category or "").strip()
        if not cat:
            return self.output_dir
        return self.output_dir / self._sanitize_filename(cat)

    def target_path(self, title: str, category: str, folder_override: str = "") -> Path:
        """计算文档应写入的本地路径（用于写入前做同名冲突判断）"""
        category_dir = self.resolve_dir(category, folder_override)
        filename = self._sanitize_filename(title) + ".md"
        return category_dir / filename

    def write_doc(self, title: str, category: str, content: str, source_url: str,
                  doc_type: str, modified_time: str, folder_override: str = "") -> Path:
        """
        写入一篇文档到 Obsidian
        :return: 写入的文件路径
        """
        filepath = self.target_path(title, category, folder_override)
        category_dir = filepath.parent
        category_dir.mkdir(parents=True, exist_ok=True)

        # 构建带 frontmatter 的 Markdown（保留原内容排版，不做纯文本降级）
        frontmatter = self._build_frontmatter(title, category, source_url, doc_type, modified_time)
        full_content = f"{frontmatter}\n\n{content}"

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(full_content)

        return filepath

    def _build_frontmatter(self, title: str, category: str, source_url: str,
                           doc_type: str, modified_time: str) -> str:
        """生成 Obsidian YAML frontmatter（含云端毫秒时间戳，供覆盖判断）"""
        tags = [category, "飞书同步", doc_type]
        tags_str = "\n".join([f"  - {t}" for t in tags])
        readable = ms_to_readable(modified_time)
        # 统一存成毫秒，保证覆盖判断（cloud_is_newer）比较的是同一单位
        modified_ms = parse_epoch_ms(modified_time)
        return f"""---
title: "{title}"
category: "{category}"
source: "{source_url}"
source_type: "{doc_type}"
updated: "{readable}"
feishu_modified: {modified_ms}
synced: "{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
tags:
{tags_str}
---"""

    # ------------------------------------------------------------
    # 目录索引
    # ------------------------------------------------------------
    def update_index(self, index_title: str, docs_index: list,
                     folder_mappings: list = None) -> Path:
        """
        生成/增量更新目录索引（文件名与本地文件夹同名，不再叫 MOC）
        :param docs_index: [{title, category, filename, source_url, modified_time}]
        :param folder_mappings: 云盘文件夹 ↔ 本地文件夹映射列表
        """
        idx_path = self.output_dir / self.index_filename
        managed = self._build_index_section(index_title, docs_index, folder_mappings)

        if idx_path.exists():
            existing = idx_path.read_text(encoding="utf-8")
            if self.INDEX_MARK_START in existing and self.INDEX_MARK_END in existing:
                before = existing.split(self.INDEX_MARK_START, 1)[0]
                after = existing.split(self.INDEX_MARK_END, 1)[1]
                new = before + self.INDEX_MARK_START + "\n" + managed + "\n" + self.INDEX_MARK_END + after
            else:
                # 旧版无标记：保留原内容，在末尾追加受管区块
                new = existing.rstrip() + "\n\n" + self.INDEX_MARK_START + "\n" + managed + "\n" + self.INDEX_MARK_END + "\n"
        else:
            new = self.INDEX_MARK_START + "\n" + managed + "\n" + self.INDEX_MARK_END + "\n"

        idx_path.write_text(new, encoding="utf-8")
        return idx_path

    def _build_index_section(self, index_title: str, docs_index: list,
                             folder_mappings: list = None) -> str:
        """构建目录索引正文（时间戳为 YYYYMMDD 纯数字，记录云盘映射）"""
        title = index_title or self.output_dir.name
        lines = [
            f"# {title}",
            "",
            f"> 本索引由飞书同步工具自动生成，最后更新：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
            f"> 共 {len(docs_index)} 篇文档",
            "",
        ]

        # 云盘文件夹 ↔ 本地文件夹 映射（第 8 条需求）
        if folder_mappings:
            lines.append("## 云盘文件夹 ↔ 本地文件夹")
            lines.append("")
            for m in folder_mappings:
                cloud = (m.get("cloud_folder") or "").strip()
                url = (m.get("cloud_url") or "").strip()
                local = (m.get("local_folder") or "").strip()
                if not cloud and not local:
                    continue
                suffix = f" — [链接]({url})" if url else ""
                lines.append(f"- 云盘「{cloud}」 ⇄ 本地「{local}」{suffix}")
            lines.append("")

        # 按分类分组
        categories = {}
        for doc in docs_index:
            cat = doc.get("category") or self.output_dir.name
            categories.setdefault(cat, []).append(doc)

        lines.append("## 分类导航")
        lines.append("")
        for cat in sorted(categories.keys()):
            lines.append(f"- {cat}（{len(categories[cat])} 篇）")
        lines.append("")
        lines.append("---")
        lines.append("")

        for cat in sorted(categories.keys()):
            lines.append(f"## {cat}")
            lines.append("")
            for doc in sorted(categories[cat], key=lambda x: x.get("modified_time", ""), reverse=True):
                # flat 模式下文档直接位于索引所在文件夹，链接不带分类前缀
                rel_path = doc.get("rel_path") or f"{cat}/{doc['filename']}"
                link_target = rel_path[:-3] if rel_path.endswith(".md") else rel_path
                date_compact = ms_to_date_compact(doc.get("modified_time", ""))
                lines.append(f"- [[{link_target}|{doc['title']}]]  ")
                lines.append(f"  <small>{date_compact}</small>")
            lines.append("")

        return "\n".join(lines)


# ============================================================
# 主同步流程
# ============================================================
class FeishuSync:
    def __init__(self, config_path: str = "config.yaml"):
        self.cfg = Config(config_path)
        setup_logging(self.cfg)
        self.logger = logging.getLogger("sync")

        # 技能专属临时目录：state/日志/缓存/图片资源/token 都放这里，不污染运行目录
        self.cfg.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.logger.info(f"运行时临时目录: {self.cfg.runtime_dir}")

        # 初始化 API 客户端（优先用飞书原生 API，fallback 到 lark-cli）
        self.api = None
        self.lark = None
        app_id = self.cfg.feishu_docx_app_id
        app_secret = self.cfg.feishu_docx_app_secret
        auth_mode = self.cfg.auth_mode

        # 首次安装提醒：app_id / app_secret 仍是占位符时明确提示并退出
        if self._is_placeholder(app_id) or self._is_placeholder(app_secret):
            print()
            print("=" * 60)
            print("  ⚠️  检测到 app_id / app_secret 仍是占位符，尚未配置！")
            print("  请打开 config.yaml，把 feishu_docx 下的 app_id / app_secret")
            print("  换成你自己的飞书开放平台自建应用凭证：")
            print("    https://open.feishu.cn/app  →  凭证与基础信息")
            print("  （获取 App ID / App Secret 后粘贴进来，再重新运行）")
            print("=" * 60)
            print()
            sys.exit(1)

        if app_id and app_secret:
            self.api = FeishuAPIClient(
                app_id, app_secret, self.logger,
                auth_mode=auth_mode,
                token_cache_dir=str(self.cfg.runtime_dir / "token"),
            )
            if auth_mode == "user":
                self.logger.info("API 客户端: 飞书原生 API（user_access_token 用户身份）")
                # 如果没有有效的用户 token，自动启动 OAuth 授权
                if not self.api._get_user_token():
                    self.logger.info("未找到有效的用户 token，启动 OAuth 授权...")
                    if not self.api.start_oauth_flow():
                        self.logger.error("OAuth 授权失败，将回退到应用身份（可能无法读取群消息）")
                        self.api.auth_mode = "tenant"
            else:
                self.logger.info("API 客户端: 飞书原生 API（tenant_access_token 应用身份）")
        else:
            self.lark = LarkClient(cli_path=self.cfg.lark_cli_path)
            self.logger.info("API 客户端: lark-cli（未配置 app_id/app_secret）")

        # 统一用 self.api 作为主客户端，如果是 lark-cli 则赋值给 self.api
        if self.api is None and self.lark is not None:
            self.api = self.lark

        self.state = StateManager(self.cfg.state_file)
        self.classifier = CategoryClassifier(
            rules=self.cfg.category_rules,
            mode=self.cfg.category_mode,
            default=self.cfg.default_category,
            mappings=self.cfg.folder_mappings,
        )
        self.writer = ObsidianWriter(
            output_dir=self.cfg.output_dir,
            vault_name=self.cfg.vault_name,
            index_filename=self.cfg.index_filename,
            write_mode=self.cfg.write_mode,
        )
        self.chat_scanner = ChatDocScanner(self.api, self.logger, tenant_host=self.cfg.tenant_host)

        # @提及还原：open_id → 姓名 缓存（跨次运行累积，存 tmp/mention_names.json）
        self._mention_cache = self._load_mention_cache()
        self._mention_chats_done = set()
        self._mention_moc_primed = False
        self._my_chats_cache = None

        # 初始化 feishu-docx 导出引擎（优先使用，失败则回退）
        self.docx_exporter = None
        if self.cfg.feishu_docx_enabled:
            try:
                # 获取用户 token（用于 feishu-docx 访问群聊等私有文档）
                user_token = None
                if hasattr(self.api, '_user_token') and self.api._user_token:
                    user_token = self.api._user_token
                elif hasattr(self.api, '_get_user_token'):
                    user_token = self.api._get_user_token()

                self.docx_exporter = FeishuDocxExporter(
                    cli_path=self.cfg.feishu_docx_cli_path,
                    app_id=self.cfg.feishu_docx_app_id,
                    app_secret=self.cfg.feishu_docx_app_secret,
                    logger=self.logger,
                    user_token=user_token,
                    tmp_dir=str(self.cfg.runtime_dir / "feishu-docx"),
                    timeout=self.cfg.feishu_docx_timeout,
                )
                if self.docx_exporter.is_available():
                    mode = "用户身份" if user_token else "应用身份"
                    self.logger.info(f"导出引擎: feishu-docx（高质量导出，{mode}）")
                else:
                    self.logger.info("导出引擎: 基础导出（feishu-docx 不可用，已回退）")
                    self.docx_exporter = None
            except Exception as e:
                self.logger.warning(f"feishu-docx 初始化失败: {e}，将使用基础导出")
                self.docx_exporter = None
        else:
            self.logger.info("导出引擎: 基础导出（已禁用 feishu-docx）")

    def _fetch_doc_content(self, doc_url: str, doc_type: str) -> Optional[str]:
        """
        获取文档 Markdown 内容，优先使用 feishu-docx，回退到飞书原生 API
        """
        # 优先使用 feishu-docx
        if self.docx_exporter:
            # 每次导出前获取最新的有效 user_token（自动刷新过期的 token）
            if hasattr(self.api, '_get_user_token'):
                fresh_token = self.api._get_user_token()
                if fresh_token:
                    self.docx_exporter.user_token = fresh_token
                    self.logger.info(f"feishu-docx 使用用户 token: {fresh_token[:10]}...")
                else:
                    self.logger.warning("无法获取有效的用户 token，feishu-docx 将使用应用身份（可能失败）")

            # 调试：打印 feishu-docx 状态
            self.logger.info(f"feishu-docx 状态: cli_path={'有' if self.docx_exporter.cli_path else '无'}, "
                            f"configured={'是' if self.docx_exporter._configured else '否'}, "
                            f"has_token={bool(self.docx_exporter.user_token)}")

            content = self.docx_exporter.export_doc_to_string(doc_url)
            if content:
                return content
            self.logger.info(f"feishu-docx 导出失败，回退到飞书原生 API: {doc_url[:30]}")

        # 回退到飞书原生 API（FeishuAPIClient 有 fetch_doc_content 方法）
        if hasattr(self.api, 'fetch_doc_content'):
            return self.api.fetch_doc_content(doc_url, doc_type)

        # 最后回退到 lark-cli（仅当客户端是 LarkClient 时可用）
        if hasattr(self.api, 'fetch_doc_markdown'):
            return self.api.fetch_doc_markdown(doc_url)

        return None

    # ============================================================
    # @提及还原：文档里的 @ou_xxx → @人名（纯文本）
    # ============================================================
    MENTION_ID_RE = re.compile(r"@(ou_[0-9a-zA-Z]{16,})")

    def _mention_cache_path(self) -> Path:
        return self.cfg.runtime_dir / "mention_names.json"

    def _load_mention_cache(self) -> dict:
        """加载 open_id → 姓名 缓存（跨次运行累积，减少重复请求）"""
        p = self._mention_cache_path()
        try:
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items() if v}
        except Exception as e:
            self.logger.warning(f"加载 @提及姓名缓存失败: {e}")
        return {}

    def _save_mention_cache(self):
        try:
            p = self._mention_cache_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(self._mention_cache, ensure_ascii=False, indent=2),
                         encoding="utf-8")
        except Exception as e:
            self.logger.warning(f"保存 @提及姓名缓存失败: {e}")

    @staticmethod
    def _normalize_chats(chats: list) -> list:
        """把 ['群名', {chat_id, name}] 统一成 [{chat_id, name}]"""
        out = []
        for c in chats or []:
            if isinstance(c, str):
                out.append({"chat_id": "", "name": c})
            elif isinstance(c, dict):
                out.append({"chat_id": c.get("chat_id", ""), "name": c.get("name", "")})
        return out

    def _prime_mention_names(self, chats: list) -> None:
        """同步前把本次涉及的群成员名单灌进 open_id → 姓名 缓存

        群成员接口（im/v1/chats/{chat_id}/members）返回的 member_id 就是 open_id，
        正好和文档里 @提及 的 open_id 对得上，且不需要通讯录权限。
        """
        if not self.cfg.resolve_mentions or not hasattr(self.api, "get_chat_members_map"):
            return
        added = 0
        for c in self._normalize_chats(chats):
            chat_id = c.get("chat_id", "")
            chat_name = c.get("name", "")
            if not chat_id and chat_name:
                info = self._search_chat_by_name(chat_name)
                chat_id = (info or {}).get("chat_id", "")
            if not chat_id or chat_id in self._mention_chats_done:
                continue
            self._mention_chats_done.add(chat_id)
            members = self.api.get_chat_members_map(chat_id)
            if not members:
                self.logger.info(f"  @提及：未取到群「{chat_name or chat_id}」成员名单，跳过")
                continue
            for oid, name in members.items():
                if self._mention_cache.get(oid) != name:
                    self._mention_cache[oid] = name
                    added += 1
            self.logger.info(f"  @提及：群「{chat_name or chat_id}」{len(members)} 位成员可还原姓名")
        if added:
            self._save_mention_cache()
            self.logger.info(f"@提及姓名缓存已更新 {added} 条（累计 {len(self._mention_cache)} 人）")

    def _prime_mentions_from_moc(self) -> None:
        """apply / fix 等不经过 _gather_docs 的流程：用本地 MOC 里记录的群名补一次姓名

        幂等，只在每次运行第一次还原 @提及 时执行。
        """
        if self._mention_moc_primed:
            return
        self._mention_moc_primed = True
        if not self.cfg.resolve_mentions:
            return
        try:
            src = self.read_moc_source() or {}
        except Exception:
            return
        names = [n for n in (src.get("source_chats") or []) if n]
        if names:
            self._prime_mention_names([{"name": n} for n in names])

    def resolve_mentions(self, content: str) -> str:
        """把 Markdown 里的 @ou_xxxx 换成 @人名（纯文本）

        姓名来源优先级：config 手工映射 → 本地缓存（群成员名单）→ 通讯录接口。
        都查不到时保留原 open_id，不破坏正文，并在日志里提示。
        """
        if not content or not self.cfg.resolve_mentions:
            return content
        ids = list(dict.fromkeys(self.MENTION_ID_RE.findall(content)))
        if not ids:
            return content

        self._prime_mentions_from_moc()

        overrides = {str(k): str(v) for k, v in (self.cfg.mention_name_overrides or {}).items()}
        names, missing = {}, []
        for oid in ids:
            if overrides.get(oid):
                names[oid] = overrides[oid]
            elif self._mention_cache.get(oid):
                names[oid] = self._mention_cache[oid]
            else:
                missing.append(oid)

        # 缓存里没有的，尝试通讯录批量接口（需要通讯录权限，失败则忽略）
        if missing and hasattr(self.api, "get_user_names"):
            got = self.api.get_user_names(missing) or {}
            if got:
                names.update(got)
                self._mention_cache.update(got)
                self._save_mention_cache()
                missing = [m for m in missing if not names.get(m)]

        if missing:
            preview = "、".join(m[:14] + "…" for m in missing[:3])
            self.logger.info(f"  @提及：{len(missing)} 人查不到姓名，保留原 open_id（{preview}）")

        def _sub(m):
            oid = m.group(1)
            nm = names.get(oid)
            return f"@{nm}" if nm else m.group(0)

        return self._space_out_mentions(self.MENTION_ID_RE.sub(_sub, content))

    def _space_out_mentions(self, text: str) -> str:
        """把「@姓名」紧跟中文的情况补一个空格，纯文本更易读

        例：`@张新锐找黄部汇报` → `@张新锐 找黄部汇报`
        """
        if not text or not self.cfg.mention_trailing_space:
            return text
        names = list(self._mention_cache.values()) + \
            list((self.cfg.mention_name_overrides or {}).values())
        # 长名字优先，避免「张三」把「张三丰」拆开
        uniq = sorted({str(n) for n in names if n}, key=len, reverse=True)
        for nm in uniq:
            text = re.sub(r"@(" + re.escape(nm) + r")(?=[\u3400-\u9fff])", r"@\1 ", text)
        return text

    def fix_mentions(self, output_dir: str = "", chat_args: list = None,
                     dry_run: bool = False) -> dict:
        """后处理已导出的 Markdown：把里面的 @ou_xxx 就地换成 @人名（不重新导出文档）

        用于修复历史导出文件，或在补充了群成员/通讯录权限后批量纠正。
        """
        if output_dir:
            self.set_output_dir(output_dir)
        chats = chat_args if chat_args else self.cfg.group_chats
        self.logger.info("=" * 60)
        self.logger.info(f"@提及还原：扫描 {self.cfg.output_dir}")
        self.logger.info("=" * 60)
        self._prime_mention_names(chats)

        files, touched, replaced = 0, 0, 0
        for md in sorted(self.cfg.output_dir.rglob("*.md")):
            if md.name.startswith("."):
                continue
            files += 1
            try:
                text = md.read_text(encoding="utf-8")
            except Exception as e:
                self.logger.warning(f"  读取失败 {md.name}: {e}")
                continue
            before = len(self.MENTION_ID_RE.findall(text))
            new_text = self._space_out_mentions(self.resolve_mentions(text))
            after = len(self.MENTION_ID_RE.findall(new_text))
            if new_text != text:
                touched += 1
                replaced += before - after
                if not dry_run:
                    try:
                        md.write_text(new_text, encoding="utf-8")
                    except Exception as e:
                        self.logger.warning(f"  写入失败 {md.name}: {e}")
                        continue
                self.logger.info(f"  ✔ {md.relative_to(self.cfg.output_dir)}：{before - after} 处已还原")

        still = 0
        if not dry_run:
            for m in self.cfg.output_dir.rglob("*.md"):
                if m.is_file():
                    still += len(self.MENTION_ID_RE.findall(
                        m.read_text(encoding="utf-8", errors="ignore")))
        self.logger.info(
            f"@提及还原完成：扫描 {files} 个文件，修改 {touched} 个，替换 {replaced} 处"
            + (f"，剩余 {still} 处未识别" if still else "")
            + ("（dry-run 未落盘）" if dry_run else "")
        )
        return {"files": files, "changed": touched, "replaced": replaced, "remaining": still}

    def _index_folder_mappings(self, root_meta: dict = None) -> list:
        """索引里要记录的「云盘文件夹 ⇄ 本地文件夹」映射

        优先用配置里的 folder_mappings；若用户没配，则用本次同步的源文件夹
        （名称+链接来自飞书 API，本地文件夹取输出目录）自动记一条，
        这样下次从云端更新到本地或反向更新时都能对上。
        """
        mappings = [
            m for m in (self.cfg.folder_mappings or [])
            if (m.get("cloud_folder") or "").strip() or (m.get("local_folder") or "").strip()
        ]
        if mappings:
            return mappings
        if root_meta:
            return [{
                "cloud_folder": root_meta.get("title", ""),
                "cloud_url": root_meta.get("url", ""),
                "local_folder": str(self.cfg.output_dir),
            }]
        return []

    def _extract_title_from_content(self, content: str) -> Optional[str]:
        """从 Markdown 内容中提取第一个标题（# 开头的行）"""
        if not content:
            return None
        for line in content.split("\n"):
            line = line.strip()
            # 匹配 # 开头的标题（支持 #、##、### 等）
            match = re.match(r"^#{1,6}\s+(.+)$", line)
            if match:
                title = match.group(1).strip()
                # 清理标题中的 Markdown 格式符号
                title = re.sub(r"\*\*(.+?)\*\*", r"\1", title)
                title = re.sub(r"\*(.+?)\*", r"\1", title)
                title = re.sub(r"`(.+?)`", r"\1", title)
                if title and len(title) > 1:
                    return title
        return None

    def _extract_folder_token(self, source: str) -> str:
        """从 URL 或 token 中提取 folder_token，空值或占位符返回空字符串"""
        if not source or not source.strip():
            return ""
        if "REPLACE" in source or "your-tenant" in source:
            return ""
        if "/drive/folder/" in source:
            # https://xxx.feishu.cn/drive/folder/fldcnXXXX
            match = re.search(r"/drive/folder/([a-zA-Z0-9]+)", source)
            if match:
                return match.group(1)
        # 否则直接当作 token
        return source.strip()

    def _should_skip(self, title: str) -> bool:
        """判断是否应该跳过该文档"""
        for kw in self.cfg.skip_keywords:
            if kw in title:
                self.logger.info(f"跳过（命中关键词「{kw}」）: {title}")
                return True
        return False

    def _collect_all_docs(self, folder_token: str, folder_path: str = "") -> list:
        """递归收集文件夹下所有文档"""
        all_docs = []
        files = self.api.list_folder_files(folder_token)

        for f in files:
            f_type = f.get("type", "")
            f_name = f.get("name", "")
            f_token = f.get("token", "")
            f_modified = f.get("modified_time", "")

            # 跳过命中关键词的
            if self._should_skip(f_name):
                continue

            if f_type == "folder":
                # 递归子文件夹
                if self.cfg.recursive:
                    sub_path = f"{folder_path}/{f_name}" if folder_path else f_name
                    self.logger.info(f"进入子文件夹: {sub_path}")
                    sub_docs = self._collect_all_docs(f_token, sub_path)
                    all_docs.extend(sub_docs)
            elif f_type == "shortcut":
                # 云文档快捷方式：按其 url 指向的真实文档处理
                real_type, real_token = self._resolve_shortcut(f)
                if real_type and real_token and real_type in self.cfg.doc_types:
                    all_docs.append({
                        "token": real_token,
                        "name": f_name,
                        "type": real_type,
                        "modified_time": f_modified,
                        "url": f.get("url") or self._build_doc_url(real_type, real_token),
                        "folder_path": folder_path,
                    })
                    self.logger.info(f"快捷方式 → 解析为 {real_type}: {f_name}")
                else:
                    self.logger.warning(f"跳过无法解析的快捷方式: {f_name}")
            elif f_type in self.cfg.doc_types:
                # 文档类型，加入列表
                doc_url = self._build_doc_url(f_type, f_token)
                all_docs.append({
                    "token": f_token,
                    "name": f_name,
                    "type": f_type,
                    "modified_time": f_modified,
                    "url": doc_url,
                    "folder_path": folder_path,
                })

        return all_docs

    def _resolve_shortcut(self, file_item: dict) -> tuple:
        """解析快捷方式指向的真实文档：返回 (doc_type, doc_token)

        飞书 /drive/v1/files 返回的快捷方式条目里 url 已经指向真实文档，
        例如 https://xxx.feishu.cn/docx/AbCdEf...，直接解析即可。
        """
        url = str(file_item.get("url", "") or "")
        m = re.search(r"/(docx|docs|sheets|base|slides|wiki)/([A-Za-z0-9]+)", url)
        if not m:
            return None, None
        type_map = {"docx": "docx", "docs": "docx", "sheets": "sheet",
                    "base": "bitable", "slides": "slides", "wiki": "wiki"}
        return type_map.get(m.group(1), "docx"), m.group(2)

    def _build_doc_url(self, doc_type: str, doc_token: str) -> str:
        """根据文档类型和 token 构建飞书 URL（必须是绝对 URL，feishu-docx 只认绝对地址）"""
        type_map = {
            "docx": "docx",
            "doc": "docs",
            "sheet": "sheets",
            "bitable": "base",
            "slides": "slides",
            "wiki": "wiki",
        }
        path = type_map.get(doc_type, "docx")
        return f"https://{self.cfg.tenant_host}/{path}/{doc_token}"

    def _my_chats(self) -> list:
        """当前身份可见的群聊列表（单次运行内缓存，避免重复调 API）"""
        if self._my_chats_cache is None:
            self._my_chats_cache = self.api.list_my_chats()
            self.logger.info(f"当前应用可见的群聊共 {len(self._my_chats_cache)} 个")
        return self._my_chats_cache

    def _search_chat_by_name(self, name: str) -> Optional[dict]:
        """按群名搜索群聊（兼容 lark-cli 和飞书 API）"""
        # 如果客户端有 search_chat 方法（lark-cli），直接用
        if hasattr(self.api, 'search_chat'):
            return self.api.search_chat(name)
        # 否则用 list_my_chats 遍历匹配（结果在单次运行内缓存，避免重复请求）
        chats = self._my_chats()
        # 先精确匹配
        for chat in chats:
            if name == chat.get("name", ""):
                return chat
        # 再模糊匹配
        for chat in chats:
            if name.lower() in chat.get("name", "").lower():
                return chat
        # 都没找到，列出前20个群聊名供排查
        if chats:
            self.logger.info("可见群聊列表（前20个）:")
            for i, chat in enumerate(chats[:20], 1):
                self.logger.info(f"  {i}. {chat.get('name', '(无名群)')}")
            if len(chats) > 20:
                self.logger.info(f"  ... 还有 {len(chats)-20} 个群")
        else:
            self.logger.warning("应用没有可见的任何群聊！请检查：1. 应用是否已发布/启用 2. 应用是否已被加入群聊 3. im:chat:readonly 权限是否已开通")
        return None

    def _collect_chat_docs(self, scan_days: int = None, max_messages: int = None,
                           chats: list = None) -> list:
        """从群聊中收集所有云文档

        :param scan_days: 覆盖配置的扫描天数
        :param max_messages: 覆盖配置的最大消息数
        :param chats: 覆盖配置的群聊列表（[{name}/{chat_id}]）
        """
        chat_cfgs = chats if chats is not None else self.cfg.group_chats
        if chats is None and not self.cfg.group_chats_enabled:
            return []

        days = scan_days if scan_days is not None else self.cfg.group_chat_scan_days
        max_msg = max_messages if max_messages is not None else self.cfg.group_chat_max_messages

        all_chat_docs = []
        seen_tokens = set()

        # 计算扫描起始时间
        from datetime import timedelta
        start_dt = datetime.now() - timedelta(days=days)
        start_time = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        self.logger.info(f"群聊扫描时间范围: 最近 {days} 天（自 {start_time}），每群最多 {max_msg} 条消息")

        for chat_cfg in chat_cfgs:
            if isinstance(chat_cfg, str):
                chat_cfg = {"name": chat_cfg}
            chat_id = chat_cfg.get("chat_id", "")
            chat_name = chat_cfg.get("name", "")

            # 如果只给了群名，先搜索获取 chat_id
            if not chat_id and chat_name:
                self.logger.info(f"搜索群聊: {chat_name}")
                chat_info = self._search_chat_by_name(chat_name)
                if chat_info:
                    chat_id = chat_info.get("chat_id", "")
                    chat_name = chat_info.get("name", chat_name)
                    self.logger.info(f"  找到群聊: {chat_name} ({chat_id})")
                else:
                    self.logger.warning(f"  未找到群聊: {chat_name}，跳过")
                    continue

            if not chat_id:
                self.logger.warning(f"群聊配置无效（缺少 chat_id 和 name）: {chat_cfg}")
                continue

            # 扫描该群聊
            docs = self.chat_scanner.scan_chat(
                chat_id=chat_id,
                chat_name=chat_name,
                start_time=start_time,
                max_messages=max_msg,
            )

            # 解析文档标题
            docs = self.chat_scanner.resolve_doc_titles(docs)

            # 过滤跳过关键词和文档类型
            for doc in docs:
                if doc["token"] in seen_tokens:
                    continue
                if self._should_skip(doc["name"]):
                    continue
                if doc["type"] not in self.cfg.doc_types:
                    continue
                seen_tokens.add(doc["token"])
                all_chat_docs.append(doc)

        self.logger.info(f"群聊来源共收集 {len(all_chat_docs)} 篇不重复文档")
        return all_chat_docs

    def _merge_docs(self, folder_docs: list, chat_docs: list) -> list:
        """合并云空间和群聊两个来源的文档，按 token 去重（云空间优先）"""
        merged = {}
        for doc in folder_docs:
            doc["source"] = doc.get("source", "folder")
            merged[doc["token"]] = doc
        for doc in chat_docs:
            if doc["token"] not in merged:
                merged[doc["token"]] = doc
            else:
                # 已存在，标记来源为 both
                merged[doc["token"]]["source"] = "both"
        return list(merged.values())

    @staticmethod
    def _is_placeholder(value: str) -> bool:
        """判断 app_id/app_secret 是否仍为占位符（REPLACE/YOUR_/CHANGE_ME 等）
        注意：空字符串表示「未配置、走 lark-cli」，不算占位符。"""
        if value is None:
            return False
        v = value.strip()
        upper = v.upper()
        return ("REPLACE" in upper or "YOUR_" in upper
                or "CHANGE_ME" in upper or "CHANGE-ME" in upper
                or v.lower() in ("xxx", "xxxx", "xxxxx"))

    def _confirm_category(self, doc_name: str, suggested: str) -> Optional[str]:
        """交互式确认非默认分类文档的归属；返回 None 表示跳过"""
        print()
        print("-" * 60)
        print(f"文档：{doc_name}")
        print(f"建议分类：{suggested}")
        while True:
            ans = input(
                f"  是否导出到「{suggested}」？"
                f"[回车=确认 / n=改放到默认「{self.cfg.default_category}」/ "
                f"输入其它文件夹名 / s=跳过]: "
            ).strip()
            if ans == "":
                return suggested
            if ans.lower() in ("s", "skip"):
                return None
            if ans.lower() in ("n", "no"):
                return self.cfg.default_category
            return ans

    def set_output_dir(self, output_dir: str):
        """运行时切换输出目录（--output 覆盖），并重建 writer/MOC 文件名"""
        self.cfg.data["obsidian"]["output_dir"] = output_dir
        self.cfg.data["obsidian"]["vault_name"] = Path(output_dir).name
        self.writer = ObsidianWriter(
            output_dir=self.cfg.output_dir,
            vault_name=self.cfg.vault_name,
            index_filename=self.cfg.index_filename,
            write_mode=self.cfg.write_mode,
        )

    # ==================================================================
    # 来源解析：云盘/群聊 ↔ 本地目录 的链接关系存到本地 MOC（需求 2）
    # ==================================================================
    def _moc_path(self) -> Path:
        """目录索引（MOC）文件路径：与本地输出文件夹同名"""
        return self.cfg.output_dir / self.writer.index_filename

    def read_moc_source(self) -> dict:
        """从本地 MOC 的 frontmatter 读取云盘/群聊来源链接"""
        p = self._moc_path()
        if not p.exists():
            return {"source_folder": "", "source_chats": []}
        text = p.read_text(encoding="utf-8")
        if not text.startswith("---"):
            return {"source_folder": "", "source_chats": []}
        idx = text.find("\n---", 3)
        if idx == -1:
            return {"source_folder": "", "source_chats": []}
        try:
            fm = yaml.safe_load(text[3:idx]) or {}
        except Exception:
            fm = {}
        chats = fm.get("source_chats") or []
        return {
            "source_folder": fm.get("source_folder", "") or "",
            "source_chats": [str(c) for c in chats if c],
        }

    def write_moc_source(self, source: dict):
        """把云盘/群聊来源链接写入本地 MOC frontmatter（保留正文/人工内容）"""
        p = self._moc_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        fm_data = {
            "feishu_sync": True,
            "source_folder": source.get("source_folder", "") or "",
            "source_chats": source.get("source_chats") or [],
        }
        fm_yaml = yaml.safe_dump(fm_data, allow_unicode=True, sort_keys=False).rstrip("\n")
        body = ""
        if p.exists():
            text = p.read_text(encoding="utf-8")
            if text.startswith("---"):
                idx = text.find("\n---", 3)
                if idx != -1:
                    body = text[idx + 4:].lstrip("\n")
                else:
                    body = text
            else:
                body = text
        new = f"---\n{fm_yaml}\n---\n"
        if body:
            new += "\n" + body
        p.write_text(new, encoding="utf-8")

    def _resolve_source(self, folder_arg: str = "", chat_args: list = None):
        """确定本次同步的云盘/群聊来源。

        优先级：显式参数 > 本地 MOC frontmatter > config。
        :return: (folder_url, chats 列表, 是否需要回写 MOC)
        """
        moc = self.read_moc_source()
        chats = []
        folder = ""
        explicit = False

        if chat_args:
            chats = [{"name": c} for c in chat_args]
            explicit = True
        elif moc.get("source_chats"):
            chats = [{"name": c} for c in moc["source_chats"]]
        elif self.cfg.group_chats_enabled:
            chats = list(self.cfg.group_chats)

        if folder_arg:
            folder = folder_arg
            explicit = True
        elif moc.get("source_folder"):
            folder = moc["source_folder"]
        elif self.cfg.source_folder:
            folder = self.cfg.source_folder

        # MOC 里没有任何来源信息时（首次），把解析出的来源回写进去
        moc_empty = (not moc["source_folder"]) and (not moc["source_chats"])
        need_write = explicit or moc_empty
        return folder, chats, need_write

    @staticmethod
    def _chat_names(chats: list) -> list:
        """群聊配置列表 → 群名列表（用于写入 MOC）"""
        out = []
        for c in chats or []:
            if isinstance(c, str):
                out.append(c)
            elif isinstance(c, dict):
                out.append(c.get("name") or c.get("chat_id") or "")
        return [x for x in out if x]

    def _existing_subdirs(self) -> list:
        """输出目录下已存在的二级目录名（用于把文档归到已有目录）"""
        if not self.cfg.output_dir.exists():
            return []
        return sorted([d.name for d in self.cfg.output_dir.iterdir() if d.is_dir()])

    def _ai_classify_subdir(self, title: str) -> Optional[str]:
        """AI 兜底：调用配置的 OpenAI 兼容接口，按标题给出二级目录名"""
        cfg = self.cfg.ai_config
        endpoint = (cfg.get("endpoint") or cfg.get("base_url") or "").strip()
        key = (cfg.get("api_key") or "").strip()
        if not endpoint or not key:
            return None
        model = cfg.get("model", "gpt-4o-mini")
        try:
            import requests
            prompt = ("请为下面这篇飞书文档，从标题判断一个简短的中文二级目录名（2~8 个汉字，"
                      "只返回目录名本身，不要引号/标点/解释）：\n标题：{title}\n")
            resp = requests.post(
                endpoint.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": model, "temperature": 0,
                      "messages": [{"role": "user", "content": prompt.format(title=title)}]},
                timeout=30,
            )
            data = resp.json()
            name = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
            name = re.sub(r'[\s"\'。，、：:；;`「」【】]', "", name)
            return name or None
        except Exception as e:
            self.logger.warning(f"AI 归类失败: {e}")
            return None

    def _classify_doc_subdir(self, doc: dict, existing_subdirs: list = None):
        """对单篇文档计算二级目录（规则优先，AI 兜底）→ (subdir, 置信度, 理由)"""
        subdir, conf, reason = self.classifier.classify_subdir(
            doc.get("name", ""), doc.get("folder_path", ""),
            doc.get("source", ""), existing_subdirs,
        )
        if conf == "low" and self.cfg.ai_config:
            ai = self._ai_classify_subdir(doc.get("name", ""))
            if ai:
                return ai, "medium", "AI 归类"
        return subdir, conf, reason

    # ==================================================================
    # 收集 + 归类
    # ==================================================================
    def _gather_docs(self, folder_arg: str = "", chat_args: list = None,
                     days: int = None, max_messages: int = None):
        """收集云盘 + 群聊文档并合并去重。

        :return: (all_docs, root_meta, folder_url, chats)
        """
        folder_url, chats, need_write = self._resolve_source(folder_arg, chat_args)
        folder_token = self._extract_folder_token(folder_url)

        folder_docs = []
        root_meta = None
        if folder_token:
            if hasattr(self.api, "get_folder_meta"):
                root_meta = self.api.get_folder_meta(folder_token)
                if root_meta:
                    self.logger.info(f"云盘文件夹: 「{root_meta.get('title', '')}」 {root_meta.get('url', '')}")
            self.logger.info("正在扫描云空间文件夹结构...")
            folder_docs = self._collect_all_docs(folder_token)
            self.logger.info(f"云空间来源: {len(folder_docs)} 篇文档")
        else:
            self.logger.info("云空间来源: 已跳过（未配置文件夹/无 MOC 链接）")

        chat_docs = self._collect_chat_docs(scan_days=days, max_messages=max_messages, chats=chats)

        all_docs = self._merge_docs(folder_docs, chat_docs)
        self.logger.info(
            f"合并后共 {len(all_docs)} 篇待检查文档（云空间 {len(folder_docs)} + 群聊 {len(chat_docs)}，"
            f"去重 {len(folder_docs) + len(chat_docs) - len(all_docs)}）"
        )

        # 预热 @提及姓名表：用群成员名单把 open_id 换成真实姓名
        if self.cfg.resolve_mentions and all_docs:
            self._mention_moc_primed = True  # 本次已有群名单，无需再读 MOC
            self._prime_mention_names(chats)

        return all_docs, root_meta, folder_url, chats

    def _build_plan_items(self, all_docs: list) -> list:
        """对文档批量计算二级目录，返回 items（含 subdir/confidence/reason/status）"""
        existing = self._existing_subdirs()
        items = []
        for doc in all_docs:
            subdir, conf, reason = self._classify_doc_subdir(doc, existing)
            # 归类后更新 existing，让后续文档能命中刚建的二级目录
            if subdir and subdir not in existing:
                existing.append(subdir)
            items.append({
                "token": doc.get("token", ""),
                "title": doc.get("name", ""),
                "type": doc.get("type", ""),
                "url": doc.get("url", ""),
                "modified_time": doc.get("modified_time", ""),
                "folder_path": doc.get("folder_path", ""),
                "source": doc.get("source", ""),
                "subdir": subdir,
                "confidence": conf,
                "reason": reason,
                "status": "confirmed" if conf != "low" else "pending",
            })
        return items

    def _plan_file_path(self) -> Path:
        return self.cfg.output_dir / ".feishu-plan.json"

    def _checklist_file_path(self) -> Path:
        return self.cfg.output_dir / "文档归纳总清单.md"

    def _write_plan(self, items: list, source: dict, root_meta: dict = None):
        """写 .feishu-plan.json（机器可读，导出依据）和 文档归纳总清单.md（人工核对）"""
        self.cfg.output_dir.mkdir(parents=True, exist_ok=True)
        plan = {
            "version": 2,
            "generated_at": datetime.now().isoformat(),
            "output_dir": str(self.cfg.output_dir),
            "source": source,
            "root_meta": root_meta or {},
            "items": items,
        }
        self._plan_file_path().write_text(
            json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        pending = sum(1 for it in items if it["status"] == "pending")
        lines = [
            "# 文档归纳总清单",
            "",
            f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
            f"> 一级目录：{self.cfg.output_dir}",
        ]
        folder = source.get("source_folder", "")
        chats = source.get("source_chats", [])
        src_desc = []
        if folder:
            src_desc.append(f"云盘「{folder}」")
        if chats:
            src_desc.append("群聊「" + "、".join(chats) + "」")
        lines.append(f"> 来源：{' + '.join(src_desc) or '（无）'}")
        lines.append(f"> 共 {len(items)} 篇：已确定 {len(items) - pending} 篇，待确认 {pending} 篇")
        lines.append("")
        lines.append("| # | 文档 | 建议二级目录 | 置信度 | 来源 | 状态 |")
        lines.append("|---|------|-------------|--------|------|------|")
        for i, it in enumerate(items, 1):
            stat = "✅ 已确定" if it["status"] == "confirmed" else "⚠️ 待确认"
            conf = {"high": "高", "medium": "中", "low": "低"}.get(it["confidence"], "低")
            lines.append(
                f"| {i} | {it['title']} | {it['subdir']} | {conf} | {it.get('source', '')} | {stat} |"
            )
        lines.append("")
        lines.append("> 修改「建议二级目录」列后保存，再运行 `apply` 按此清单导出。")
        self._checklist_file_path().write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _read_plan(self) -> list:
        """读取 .feishu-plan.json 的 items；不存在则尝试解析清单 markdown 表格"""
        p = self._plan_file_path()
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                return data.get("items", [])
            except Exception as e:
                self.logger.warning(f"解析 {p.name} 失败: {e}")
        ck = self._checklist_file_path()
        if ck.exists():
            return self._parse_checklist_md(ck)
        return []

    def _parse_checklist_md(self, path: Path) -> list:
        """从清单 markdown 表格解析 items（标题 + 建议二级目录）"""
        items = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line.startswith("|"):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) < 3:
                continue
            # 跳过表头与分隔行（分隔行单元格全是横线）
            if cells[0] in ("#", "-", "") or cells[1] == "文档":
                continue
            if cells[1] and set(cells[1]) <= {"-", ":"}:
                continue
            items.append({
                "title": cells[1],
                "subdir": cells[2],
                "status": "confirmed",
                "confidence": "high",
                "reason": "清单",
            })
        return items

    # ==================================================================
    # 导出单篇（run / apply 共用）
    # ==================================================================
    def _export_one(self, doc: dict, category: str, force: bool = False,
                    dry_run: bool = False):
        """把单篇文档导出到 output_dir/<category>/（category 为空则放一级目录）。

        :return: dict(status=skipped|dry_run|synced|failed, ...)
        """
        folder_override = ""
        m = self.classifier.find_mapping_by_path(doc.get("folder_path", ""))
        if m:
            local = (m.get("local_folder") or "").strip()
            if local and (Path(local).is_absolute() or re.match(r"^[A-Za-z]:[\\/]", local)):
                folder_override = local

        target_path = self.writer.target_path(doc.get("name", ""), category, folder_override)
        if (not force) and target_path.exists() and not cloud_is_newer(doc.get("modified_time", ""), target_path):
            self.logger.info(f"  本地已是最新（或更新），跳过覆盖: {target_path.name}")
            return {"status": "skipped"}

        if dry_run:
            self.logger.info(
                f"  [预览] 将同步到: [{category or '(一级目录)'}] {doc.get('name', '')} "
                f"({doc.get('type', '')}) → {target_path.parent}"
            )
            return {"status": "dry_run"}

        content = self._fetch_doc_content(doc.get("url", ""), doc.get("type", ""))
        if content is None:
            self.logger.warning(f"  读取失败，跳过: {doc.get('name', '')}")
            return {"status": "failed"}

        # @提及还原：@ou_xxxx（open_id）→ @人名，输出纯文本
        content = self.resolve_mentions(content)

        real_title = self._extract_title_from_content(content)
        name = doc.get("name", "")
        if real_title and real_title != name:
            self.logger.debug(f"  从内容提取标题: {real_title}")
            name = real_title
            target_path = self.writer.target_path(name, category, folder_override)

        filepath = self.writer.write_doc(
            title=name, category=category, content=content,
            source_url=doc.get("url", ""), doc_type=doc.get("type", ""),
            modified_time=doc.get("modified_time", ""), folder_override=folder_override,
        )
        try:
            shown = filepath.relative_to(self.cfg.output_dir)
        except ValueError:
            shown = filepath
        self.logger.info(f"  已写入: {shown}")

        # 同步图片/附件资源目录
        res_src = getattr(self.docx_exporter, "last_resource_dir", None) if self.docx_exporter else None
        if res_src and Path(res_src).is_dir():
            res_dst = filepath.parent / Path(res_src).name
            try:
                if res_dst.exists():
                    shutil.rmtree(res_dst, ignore_errors=True)
                shutil.copytree(res_src, res_dst)
                self.logger.info(f"  已同步资源: {res_dst.name}/（{len(list(res_dst.iterdir()))} 个文件）")
            except Exception as e:
                self.logger.warning(f"  资源目录拷贝失败: {e}")

        try:
            rel_path = filepath.relative_to(self.cfg.output_dir).as_posix()
        except ValueError:
            rel_path = filepath.name

        self.state.update_doc(doc.get("token", ""), {
            "name": name,
            "type": doc.get("type", ""),
            "modified_time": doc.get("modified_time", ""),
            "category": category,
            "synced_at": datetime.now().isoformat(),
            "file_path": str(filepath),
            "rel_path": rel_path,
            "source_url": doc.get("url", ""),
        })

        return {
            "status": "synced",
            "entry": {
                "title": name, "category": category, "filename": filepath.name,
                "rel_path": rel_path, "source_url": doc.get("url", ""),
                "modified_time": doc.get("modified_time", ""),
            },
        }

    # ==================================================================
    # 主流程：sync / plan / apply
    # ==================================================================
    def run(self, dry_run: bool = False, auto_confirm: bool = False, force: bool = False,
            folder_arg: str = "", chat_args: list = None, days: int = None,
            max_messages: int = None):
        """执行同步主流程（收集 → 归类 → 直接导出，不等人工确认）"""
        self.logger.info("=" * 60)
        self.logger.info("飞书 → Obsidian 同步开始")
        self.logger.info("=" * 60)

        all_docs, root_meta, folder_url, chats = self._gather_docs(
            folder_arg, chat_args, days, max_messages
        )

        # 把来源链接写入本地 MOC（需求 2）；dry-run 不落盘
        if not dry_run:
            self.write_moc_source({
                "source_folder": folder_url,
                "source_chats": self._chat_names(chats),
            })

        # 过滤需要同步的文档（增量模式按 state 判断）
        existing = self._existing_subdirs()
        to_sync = []
        for doc in all_docs:
            if self.cfg.sync_mode == "incremental":
                if self.state.needs_sync(doc["token"], doc["modified_time"], doc["type"]):
                    to_sync.append(doc)
            else:
                to_sync.append(doc)
        self.logger.info(f"需要检查 {len(to_sync)} 篇文档（增量模式：{self.cfg.sync_mode == 'incremental'}）")

        synced_docs = []
        skipped_count = 0
        for i, doc in enumerate(to_sync, 1):
            self.logger.info(f"[{i}/{len(to_sync)}] {doc['name']}")
            subdir, conf, reason = self._classify_doc_subdir(doc, existing)
            if subdir and subdir not in existing:
                existing.append(subdir)

            # 低置信度且开启交互确认时，询问用户
            if (conf == "low" and self.cfg.confirm_other_categories
                    and not auto_confirm and not dry_run):
                decided = self._confirm_category(doc["name"], subdir)
                if decided is None:
                    skipped_count += 1
                    continue
                subdir = decided

            r = self._export_one(doc, subdir, force=force, dry_run=dry_run)
            if r is None:
                skipped_count += 1
                continue
            if r["status"] == "synced":
                synced_docs.append(r["entry"])
            elif r["status"] in ("skipped", "failed"):
                skipped_count += 1

        # 生成/增量更新目录索引（MOC）
        if self.cfg.index_enabled:
            all_index = []
            for token, info in self.state.state.get("docs", {}).items():
                all_index.append({
                    "title": info.get("name", "未命名"),
                    "category": info.get("category", ""),
                    "filename": Path(info.get("file_path", "")).name,
                    "rel_path": info.get("rel_path", ""),
                    "source_url": info.get("source_url", "") or info.get("url", ""),
                    "modified_time": info.get("modified_time", ""),
                })
            idx_path = self.writer.update_index(
                self.cfg.index_title, all_index,
                folder_mappings=self._index_folder_mappings(root_meta),
            )
            self.logger.info(f"目录索引已更新: {idx_path}")

        self.state.save()
        self.logger.info(f"状态已保存: {self.cfg.state_file}")
        self.logger.info("=" * 60)
        self.logger.info(f"同步完成！共处理 {len(to_sync)} 篇文档（写入 {len(synced_docs)}，跳过 {skipped_count}）")
        self.logger.info(f"Obsidian 库路径: {self.cfg.output_dir}")
        self.logger.info("=" * 60)

    def plan(self, folder_arg: str = "", chat_args: list = None,
             days: int = None, max_messages: int = None):
        """生成《文档归纳总清单》+ .feishu-plan.json，不导出，等待用户确认"""
        self.logger.info("=" * 60)
        self.logger.info("生成文档归纳总清单（plan 模式，不导出）")
        self.logger.info("=" * 60)

        all_docs, root_meta, folder_url, chats = self._gather_docs(
            folder_arg, chat_args, days, max_messages
        )

        self.write_moc_source({
            "source_folder": folder_url,
            "source_chats": self._chat_names(chats),
        })

        items = self._build_plan_items(all_docs)
        source = {"source_folder": folder_url, "source_chats": self._chat_names(chats)}
        self._write_plan(items, source, root_meta)

        pending = sum(1 for it in items if it["status"] == "pending")
        self.logger.info("=" * 60)
        self.logger.info(f"归纳清单已生成：{self._checklist_file_path()}")
        self.logger.info(f"共 {len(items)} 篇：已确定 {len(items) - pending} 篇，待确认 {pending} 篇")
        self.logger.info("核对「建议二级目录」后，运行 apply 按清单导出")
        self.logger.info("=" * 60)
        return items

    def apply(self, force: bool = False, dry_run: bool = False):
        """读取归纳清单（.feishu-plan.json / 清单 md）按二级目录导出"""
        items = self._read_plan()
        if not items:
            self.logger.error("未找到归纳清单，请先运行 plan 生成")
            return 0, 0, 0

        self.logger.info("=" * 60)
        self.logger.info(f"按归纳清单导出（共 {len(items)} 篇）")
        self.logger.info("=" * 60)

        synced, skipped = 0, 0
        synced_docs = []
        for i, it in enumerate(items, 1):
            title = it.get("title", "")
            subdir = it.get("subdir", "") or ""
            self.logger.info(f"[{i}/{len(items)}] {title}")
            doc = {
                "name": title,
                "url": it.get("url", ""),
                "type": it.get("type", ""),
                "modified_time": it.get("modified_time", ""),
                "folder_path": it.get("folder_path", ""),
                "token": it.get("token", ""),
                "source": it.get("source", ""),
            }
            r = self._export_one(doc, subdir, force=force, dry_run=dry_run)
            if r and r["status"] == "synced":
                synced += 1
                synced_docs.append(r["entry"])
            elif r and r["status"] in ("skipped", "failed"):
                skipped += 1

        # 更新目录索引（MOC）
        if self.cfg.index_enabled:
            all_index = []
            for token, info in self.state.state.get("docs", {}).items():
                all_index.append({
                    "title": info.get("name", "未命名"),
                    "category": info.get("category", ""),
                    "filename": Path(info.get("file_path", "")).name,
                    "rel_path": info.get("rel_path", ""),
                    "source_url": info.get("source_url", "") or info.get("url", ""),
                    "modified_time": info.get("modified_time", ""),
                })
            idx_path = self.writer.update_index(self.cfg.index_title, all_index)
            self.logger.info(f"目录索引已更新: {idx_path}")

        self.state.save()
        self.logger.info("=" * 60)
        self.logger.info(f"导出完成：写入 {synced} 篇，跳过 {skipped} 篇")
        self.logger.info("=" * 60)
        return synced, skipped, len(items)


# ============================================================
# 交互式配置向导
# ============================================================
class ConfigWizard:
    """交互式引导用户生成 config.yaml"""

    def __init__(self, config_path: str = "config.yaml"):
        self.config_path = Path(config_path)
        self.api = None  # 延迟初始化，等用户输入 app_id/app_secret 后再创建

    def _ask(self, prompt: str, default: str = "") -> str:
        """简单的输入提示"""
        if default:
            val = input(f"{prompt} [{default}]: ").strip()
            return val if val else default
        return input(f"{prompt}: ").strip()

    def _ask_yes_no(self, prompt: str, default: bool = True) -> bool:
        """是/否提问"""
        suffix = "Y/n" if default else "y/N"
        val = input(f"{prompt} ({suffix}): ").strip().lower()
        if not val:
            return default
        return val in ("y", "yes", "是")

    def _select_from_list(self, items: list, display_key: str,
                          prompt: str = "请选择") -> Optional[dict]:
        """从列表中选择一项，输入0或直接回车表示跳过"""
        if not items:
            print("  （无可用选项）")
            return None
        for i, item in enumerate(items, 1):
            name = item.get(display_key, str(item))
            print(f"  {i}. {name}")
        while True:
            try:
                idx = input(f"{prompt}（输入序号，0或回车跳过）: ").strip()
                if not idx or idx == "0":
                    return None
                idx = int(idx)
                if 1 <= idx <= len(items):
                    return items[idx - 1]
                print("  序号超出范围，请重试")
            except ValueError:
                print("  请输入数字")

    def _multi_select_from_list(self, items: list, display_key: str,
                                prompt: str = "请选择") -> list:
        """从列表中多选（逗号分隔序号）"""
        if not items:
            print("  （无可用选项）")
            return []
        for i, item in enumerate(items, 1):
            name = item.get(display_key, str(item))
            print(f"  {i}. {name}")
        val = input(f"{prompt}（输入序号，多个用逗号分隔，直接回车跳过）: ").strip()
        if not val:
            return []
        selected = []
        for part in val.split(","):
            try:
                idx = int(part.strip())
                if 1 <= idx <= len(items):
                    selected.append(items[idx - 1])
            except ValueError:
                pass
        return selected

    def run(self):
        """运行配置向导"""
        print("=" * 60)
        print("  飞书 → Obsidian 同步配置向导")
        print("=" * 60)
        print()

        # ---- 0. 配置飞书应用凭证（必须，用于 API 调用和文档导出）----
        print("【第1步】配置飞书开放平台应用（必须）")
        print("  需要先去 https://open.feishu.cn/app 创建企业自建应用")
        print("  然后在「凭证与基础信息」获取 App ID 和 App Secret")
        print()
        app_id = self._ask("请输入飞书应用 App ID（cli_ 开头）").strip()
        app_secret = self._ask("请输入飞书应用 App Secret").strip()

        feishu_docx_config = {"enabled": False, "app_id": "", "app_secret": ""}
        auth_mode = "tenant"
        if app_id and app_secret:
            feishu_docx_config = {
                "enabled": True,
                "app_id": app_id,
                "app_secret": app_secret,
                "cli_path": "",
            }
            print()
            print("【第1.5步】选择认证模式")
            print("  应用身份(tenant)：需要把机器人加进群才能读群消息")
            print("  用户身份(user)：用你自己的飞书账号读群消息，不需要加机器人（推荐）")
            use_user_mode = self._ask_yes_no("是否使用用户身份（推荐，不需要把机器人加进群）？", default=True)
            auth_mode = "user" if use_user_mode else "tenant"
            # 初始化 API 客户端
            self.api = FeishuAPIClient(app_id, app_secret, auth_mode=auth_mode)
            if auth_mode == "user":
                print("  已选择用户身份模式，首次同步时会打开浏览器进行 OAuth 授权")
            else:
                print("  已选择应用身份模式，请注意：机器人必须被加入目标群聊")
            print("  飞书应用配置成功！")
        else:
            print("  警告：未配置 App ID/Secret，将使用 lark-cli（可能需要登录）")
            self.api = LarkClient()
        print()

        # ---- 1. 选择云空间文件夹（可选）----
        print("【第2步】选择要同步的飞书云空间文件夹（可选）")
        source_folder = ""
        enable_folder = self._ask_yes_no("是否同步云空间文件夹里的文档？", default=True)
        if enable_folder:
            print("正在获取你的云空间根目录文件夹...")
            folders = self.api.list_root_folders()
            if folders:
                print("  0. 跳过（不同步云空间文件夹）")
                selected = self._select_from_list(folders, "name", "选择要同步的文件夹（输入0跳过）")
                if selected:
                    source_folder = selected.get("token", "")
                    print(f"  已选择: {selected.get('name')}")
                else:
                    print("  已跳过云空间文件夹同步")
            else:
                source_folder = self._ask("请输入飞书云空间文件夹 URL 或 token（留空跳过）")
        else:
            print("  已跳过云空间文件夹同步")
        print()

        # ---- 2. 选择群聊 ----
        print("【第3步】选择要同步的飞书群聊（可选）")
        enable_chat = self._ask_yes_no("是否同时同步群聊里分享的云文档？", default=True)
        chats_config = []
        if enable_chat:
            print("正在获取你加入的群聊列表...")
            chats = self.api.list_my_chats()
            if chats:
                selected_chats = self._multi_select_from_list(chats, "name", "选择要同步的群聊")
                for chat in selected_chats:
                    chats_config.append({
                        "name": chat.get("name", ""),
                        "chat_id": chat.get("chat_id", ""),
                    })
                print(f"  已选择 {len(chats_config)} 个群聊")
            else:
                chat_name = self._ask("请输入要同步的群名关键词")
                if chat_name:
                    chats_config.append({"name": chat_name})
        print()

        # ---- 3. 输出路径 ----
        print("【第4步】设置 Obsidian 输出路径")
        default_output = "./output"
        output_dir = self._ask("Obsidian 知识库输出路径", default_output)
        print()

        # ---- 4. 分类规则 ----
        print("【第5步】主题分类规则")
        use_default_rules = self._ask_yes_no("使用预置的分类规则（伺服驱动/硬件/软件/项目管理等）？", default=True)
        if use_default_rules:
            category_rules = self._default_rules()
        else:
            category_rules = {}
            print("  你可以稍后在 config.yaml 中手动添加分类规则")
        print()

        # ---- 6. 确认并生成 ----
        print("【确认】配置信息如下：")
        print(f"  云空间文件夹: {source_folder}")
        print(f"  群聊同步: {'启用' if enable_chat else '禁用'} ({len(chats_config)} 个群)")
        print(f"  输出路径: {output_dir}")
        print(f"  feishu-docx: {'启用' if feishu_docx_config['enabled'] else '禁用'}")
        print(f"  分类规则: {'预置规则' if use_default_rules else '空（手动配置）'}")
        print()

        if not self._ask_yes_no("确认生成 config.yaml？", default=True):
            print("已取消")
            return

        # 生成配置
        config = self._build_config(
            source_folder=source_folder,
            enable_chat=enable_chat,
            chats=chats_config,
            output_dir=output_dir,
            category_rules=category_rules,
            feishu_docx_config=feishu_docx_config,
            auth_mode=auth_mode,
        )

        with open(self.config_path, "w", encoding="utf-8") as f:
            yaml.dump(config, f, allow_unicode=True, default_flow_style=False, sort_keys=False)

        print()
        print(f"配置已生成: {self.config_path.resolve()}")
        print()
        print("下一步：")
        print("  python feishu_sync.py --dry-run   # 预览")
        print("  python feishu_sync.py             # 正式同步")

    def _default_rules(self) -> dict:
        """预置分类规则"""
        return {
            "伺服驱动": {"keywords": ["伺服", "驱动", "电机", "EtherCAT", "运动控制", "PID", "编码器"]},
            "项目管理": {"keywords": ["项目", "计划", "周报", "里程碑", "需求", "评审"]},
            "硬件设计": {"keywords": ["硬件", "电路", "PCB", "原理图", "器件", "选型", "电源"]},
            "软件算法": {"keywords": ["算法", "软件", "代码", "MATLAB", "Simulink", "DSP", "FPGA"]},
            "会议纪要": {"keywords": ["会议", "纪要", "周会", "月会"]},
            "制度规范": {"keywords": ["制度", "规范", "流程", "标准", "SOP"]},
        }

    def _build_config(self, source_folder: str, enable_chat: bool,
                      chats: list, output_dir: str, category_rules: dict,
                      feishu_docx_config: dict = None, auth_mode: str = "tenant") -> dict:
        """构建完整配置 dict"""
        if feishu_docx_config is None:
            feishu_docx_config = {"enabled": False, "app_id": "", "app_secret": ""}
        return {
            "feishu": {
                "source_folder": source_folder,
                "auth_mode": auth_mode,
                "recursive": True,
                "doc_types": ["docx", "sheet", "bitable", "slides", "wiki"],
                "skip_keywords": ["草稿", "临时", "未完成"],
                "group_chats": {
                    "enabled": enable_chat,
                    "chats": chats,
                    "scan_days": 30,
                    "max_messages": 500,
                },
                # @提及还原：文档里的 @ou_xxx（open_id）→ 纯文本 @人名
                "resolve_mentions": True,
                "mention_trailing_space": True,
                "mention_names": {},
            },
            "feishu_docx": feishu_docx_config,
            "obsidian": {
                "output_dir": output_dir,
                "vault_name": "飞书知识库",
                "category": {
                    "mode": "hybrid",
                    "rules": category_rules,
                    "default_category": "会议纪要",
                    "confirm_other_categories": True,
                },
            },
            "sync": {
                "state_file": "",      # 留空 = tmp/state.json
                "mode": "incremental",
                "cache_dir": "",       # 留空 = tmp/cache
            },
            "index": {
                "enabled": True,
                "filename": "",       # 留空 = 与本地输出文件夹同名
                "title": "",
            },
            "folder_mappings": [],
            "runtime": {
                "tmp_dir": "",        # 留空 = 技能目录下的 tmp/
            },
            "logging": {
                "level": "INFO",
                "log_file": "",       # 留空 = tmp/sync.log
            },
        }


# ============================================================
# 入口
# ============================================================
def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="飞书云文档 → Obsidian 知识库同步工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用示例:
  python feishu_sync.py init                    # 交互式配置向导（推荐首次使用）
  python feishu_sync.py sync --output <本地目录> # 指定本地目录同步（自动读该目录 MOC 里的云盘/群聊链接）
  python feishu_sync.py plan --output <目录> --chat "群名" --days 90  # 生成归纳清单，待确认
  python feishu_sync.py apply --output <目录>   # 按归纳清单导出
  python feishu_sync.py fix-mentions --output <目录> --chat "群名"    # 把已导出文件里的 @ou_xxx 换成 @人名
  python feishu_sync.py --dry-run               # 预览不同步
        """,
    )
    parser.add_argument("command", nargs="?", default="sync",
                        choices=["sync", "plan", "apply", "init", "fix-mentions"],
                        help="命令：sync=直接同步（默认），plan=生成归纳清单待确认，"
                             "apply=按清单导出，fix-mentions=修复已导出文件里的 @ou_xxx，init=配置向导")
    parser.add_argument("-c", "--config", default=str(SKILL_ROOT / "config.yaml"),
                        help="配置文件路径（默认技能根目录下的 config.yaml，与运行目录无关）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览不同步，不实际写入文件")
    parser.add_argument("--auto", action="store_true", help="自动确认所有分类，不逐个询问（适合定时/无人值守）")
    parser.add_argument("--force", action="store_true", help="忽略更新时间比较，强制重新覆盖本地同名文件")
    # 快捷参数
    parser.add_argument("--folder", help="快捷指定飞书云空间文件夹 URL 或 token（覆盖 MOC/配置）")
    parser.add_argument("--chat", action="append", help="快捷指定群名关键词（可多次使用，覆盖 MOC/配置）")
    parser.add_argument("--output", help="快捷指定本地输出目录（一级目录，覆盖配置）")
    parser.add_argument("--days", type=int, default=None, help="群聊扫描最近 N 天（覆盖配置 scan_days）")
    parser.add_argument("--max-messages", type=int, default=None, help="每群最多扫描消息数（覆盖配置 max_messages）")
    parser.add_argument("--timeout", type=int, default=None, help="feishu-docx 单篇导出超时秒数（默认 600）")
    args = parser.parse_args()

    # init 命令：运行配置向导
    if args.command == "init":
        wizard = ConfigWizard(args.config)
        wizard.run()
        return

    # sync / plan / apply 命令
    try:
        # 如果配置文件不存在，自动引导到 init
        if not Path(args.config).exists():
            print(f"配置文件 {args.config} 不存在，正在启动配置向导...")
            wizard = ConfigWizard(args.config)
            wizard.run()
            if not Path(args.config).exists():
                print("配置未生成，退出")
                return

        syncer = FeishuSync(args.config)

        # 应用快捷参数覆盖
        if args.output:
            syncer.set_output_dir(args.output)
            print(f"[快捷参数] 输出路径: {args.output}")
        if args.timeout:
            syncer.cfg.data["feishu_docx"]["timeout"] = args.timeout

        if args.command == "plan":
            syncer.plan(folder_arg=args.folder, chat_args=args.chat,
                        days=args.days, max_messages=args.max_messages)
        elif args.command == "apply":
            syncer.apply(force=args.force, dry_run=args.dry_run)
        elif args.command == "fix-mentions":
            syncer.fix_mentions(output_dir=args.output, chat_args=args.chat,
                                dry_run=args.dry_run)
        else:  # sync
            syncer.run(dry_run=args.dry_run, auto_confirm=args.auto, force=args.force,
                       folder_arg=args.folder, chat_args=args.chat,
                       days=args.days, max_messages=args.max_messages)
    except Exception as e:
        logging.error(f"同步失败: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
