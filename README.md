# agy-usage

零依赖（仅 Python 3.9+ 标准库）的 **Google Antigravity** 本地 Token 与周额度周期统计工具，同时支持 `agy` CLI（含 `remote-control`）和 Antigravity 桌面 App / IDE。

适合 Google One 家庭共享套餐成员各自安装在本地查看用量与脱敏对账。

## 功能

- **自动对齐周额度周期**：调用 `agy usage --json` 读取 `gemini-weekly.reset_time`，精确切分本周期（`reset_time - 7 天` 至今）内每一步的 `created_at`（跨周长会话不会被误算）。
- **区分模型与长上下文**：按模型拆分 **新增输入 (`New In`) / 缓存命中 (`Cache Read`) / 输出含思考 (`Out+Think`)** 与 `>200K` 占比，并折算估算的周额度占比（`Est.Wk%`）。
- **会话明细与子 Agent 归并**：自动将原生子 agent 归并到父会话，按消耗排序。
- **历史周期记录**：每次运行自动将发现的周周期记录到 `~/.gemini/agy-usage-state.json`，支持 `--cycles` / `--cycle <N>` 回查历次周周期。
- **家庭脱敏汇总 (`--share`)**：仅输出周期、共享池剩余额度、各模型 Token 与估算 `%`，**不包含任何会话 ID、标题或内容**，可直接发群对账。
- **本地校准 (`--calibrate`)**：记录前后两次 `agy usage` 快照并对照期间本机消耗，按实际套餐标定 `Est.Wk%` 系数。

## 安装（30 秒上手）

仅需本机有 Python 3.9+（无需 `pip install`）：

### macOS / Linux

```bash
git clone https://github.com/ZireaelK/agy-usage.git
cd agy-usage
chmod +x agy_usage.py

# 1. 安装终端命令（确保 ~/.local/bin 在 PATH 中）
mkdir -p ~/.local/bin
ln -sf "$(pwd)/agy_usage.py" ~/.local/bin/agy-usage

# 2. 可选：安装为 Antigravity Skill（方便在 remote-control 对话里直接发“看本周用量”）
mkdir -p ~/.gemini/config/skills
ln -sf "$(pwd)/skill" ~/.gemini/config/skills/agy-usage
```

### Windows（PowerShell）

直接克隆后运行脚本即可，无需软链：

```powershell
git clone https://github.com/ZireaelK/agy-usage.git
cd agy-usage
python .\agy_usage.py
python .\agy_usage.py --share
```

> 脚本会自动扫描 `~/.gemini/antigravity-cli/brain`（CLI / `remote-control`）和 `~/.gemini/antigravity/brain`（桌面 App / IDE）。

## 常用命令

```bash
# 查看当前周额度周期（默认）
agy-usage

# 生成家庭脱敏汇总（无会话标题/ID，方便直接贴到群里）
agy-usage --share

# 查看最近 7 天 / 自定义日期范围
agy-usage --days 7
agy-usage --since 2026-12-10 --until 2026-12-17

# 查看已记录的历史周周期 / 回查上一周期
agy-usage --cycles
agy-usage --cycle 1

# 显示更多会话（0 = 全部）或输出 JSON
agy-usage --top 30
agy-usage --share --json

# 离线模式（不调 agy usage，仅读本地日志）
agy-usage --no-quota --days 7

# 实测校准系数（先跑一次记基线，自己用几轮后再加 --apply 保存）
agy-usage --calibrate
agy-usage --calibrate --apply
```

## 说明与限制

- **仅统计本机日志**：若同一人使用多台电脑，需在各台机器分别运行后汇总；纯云端 Hosted Remote Agents 的消费不会写入本地 `brain/` 目录。
- **`Est.Wk%` 为加权估算值**：按典型 Gemini 计价权重（新增输入 `1x`、缓存命中 `0.1x`、输出 `6x`、`>200K` 长上下文 `2x`）估算；如需更贴合当前套餐，可在其他家庭成员空闲时运行两次 `--calibrate --apply` 实测标定。
- **建议定期跑一次**：每次新周周期开始后至少运行一次 `agy-usage`（或配个每天一次的定时任务），即可把历次周周期边界完整记录下来，方便日后按 `--cycle` 回溯。
