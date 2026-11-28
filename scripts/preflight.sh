#!/usr/bin/env bash
# 飞书 → Obsidian 同步技能的前置检查
# 检查 Python、依赖包，以及 config.yaml 是否已配置真实的 app_id / app_secret
set -u

SKILL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ok=1

echo "▶ 检查 feishu-to-obsidian 前置依赖…"
echo

# Python ≥ 3.8
if command -v python >/dev/null 2>&1; then
  echo "  ✓ Python $(python --version 2>&1)"
else
  echo "  ✗ 未找到 Python，请安装 Python 3.8+（https://www.python.org/downloads/）"
  ok=0
fi

# pip 依赖
for mod in yaml requests; do
  if python -c "import $mod" >/dev/null 2>&1; then
    echo "  ✓ Python 包 $mod 已安装"
  else
    echo "  ✗ 缺少 Python 包 $mod —— 运行: pip install $mod"
    ok=0
  fi
done

# feishu-docx（高质量导出引擎）
if python -c "import feishu_docx" >/dev/null 2>&1; then
  echo "  ✓ feishu-docx 已安装（高质量 Markdown 导出）"
else
  echo "  ! 未安装 feishu-docx —— 运行: pip install feishu-docx"
  echo "    （缺失时脚本会回退到基础导出，表格/格式可能丢失）"
fi

echo

# config.yaml 是否存在
CONFIG="$SKILL_DIR/config.yaml"
if [ ! -f "$CONFIG" ]; then
  echo "  ! 尚未创建 config.yaml —— 请复制 config.example.yaml 为 config.yaml"
  echo "    并填入你自己的 app_id / app_secret"
  ok=0
else
  echo "  ✓ 已存在 config.yaml"
  # 检查是否仍是占位符
  if grep -q "REPLACE_ME" "$CONFIG" 2>/dev/null; then
    echo "  ⚠️  config.yaml 中 app_id / app_secret 仍是占位符（REPLACE_ME）！"
    echo "     请到飞书开放平台（https://open.feishu.cn/app）创建自建应用，"
    echo "     并把「凭证与基础信息」里的 App ID / App Secret 填入 config.yaml。"
    ok=0
  else
    echo "  ✓ app_id / app_secret 已配置"
  fi
fi

echo
if [ "$ok" = 1 ]; then
  echo "✅ 准备就绪。运行：python scripts/feishu_sync.py"
else
  echo "❌ 存在上述问题，请先处理后重试。"
  exit 1
fi
