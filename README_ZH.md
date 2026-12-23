# agy-usage

[English](README.md) | [简体中文](README_ZH.md)

零依赖（仅 Python 3.9+ 标准库）的 **Google Antigravity** 本地 Token 与周额度周期统计工具，同时支持 `agy` CLI（含 `agy remote-control`）和 Antigravity 桌面 App / IDE。

适合需要在无 `/context`、`/usage` 交互命令的 `remote-control` 环境下查看明细的个人用户，也适合 **Google One 家庭共享套餐**成员各自在本地统计用量、脱敏对账。

## 功能

- **自动对齐周额度周期**：调用 `agy usage --json` 读取 `gemini-weekly.reset_time`，按每一步的 `created_at` 精确切分本周期（`reset_time - 7 天` 至今），跨周长会话不会被误算。
- **区分模型与长上下文**：按模型拆分 **新增输入 (`New In`) / 缓存命中 (`Cache Read`) / 输出含思考 (`Out+Think`)** 与 `>200K` 占比，并折算估算的周额度占比（`Est.Wk%`）。
- **会话排行与子 Agent 归并**：以严格只读模式读取 `conversation_summaries.db`，自动将原生子 agent 归并到对应父会话。
- **历史周期记录**：每次运行自动将发现的 `(cycle_start, reset_time)` 记录到 `~/.gemini/agy-usage-state.json`，支持 `--cycles` / `--cycle <N>` 回查历次周周期。
- **家庭脱敏汇总 (`--share`)**：仅输出周期、共享池剩余额度、各模型 Token 与估算 `%`，**不包含任何会话 ID、标题或内容**，可直接发群对账。
- **本地校准 (`--calibrate`)**：对照前后两次 `agy usage` 快照与期间本机加权 Token，按你的实际套餐标定 `Est.Wk%` 系数。
- **双端与跨平台**：自动同时扫描 `~/.gemini/antigravity-cli/brain`（CLI / `remote-control`）和 `~/.gemini/antigravity/brain`（桌面 App / IDE），支持 Linux / macOS / Windows。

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

## 常用命令

```bash
# 查看当前周额度周期（默认）
agy-usage

# 生成家庭脱敏汇总（无会话标题/ID，方便直接贴到群里）
agy-usage --share

# 查看最近 N 天 / 指定周期起点或自定义日期范围
agy-usage --days 7
agy-usage --since "2026-12-13 11:10"
agy-usage --since 2026-12-10 --until 2026-12-17

# 查看已记录的历史周周期 / 回查上一周期
agy-usage --cycles
agy-usage --cycle 1

# 显示更多或全部会话 / 输出 JSON
agy-usage --top 30
agy-usage --top 0
agy-usage --share --json

# 离线模式 / 手动指定 agy 路径
agy-usage --no-quota --days 7
agy-usage --agy-bin /opt/homebrew/bin/agy

# 实测校准当前套餐的 Est.Wk% 系数
agy-usage --calibrate          # 预演或记录基线快照
agy-usage --calibrate --apply  # 将实测系数保存到本地

# 同套餐家庭成员间导出 / 导入校准系数（不覆盖对方历史周期）
agy-usage --export-calibration
agy-usage --import-calibration /path/to/weights.json

# 完整正交实测标定（同时测 cache / output / >200K / Carbon / Helium 相对倍率，总消耗约 0.1%~0.2%）
python3 calibrate_bench.py --preflight
python3 calibrate_bench.py --start-at 03:30   # 立即预检登录与模型，然后等到 03:30 自动开跑（避开整点）
```

## 重要说明：不同套餐与 `Est.Wk%` 校准

内置默认的 `Est.Wk%` 折算系数（`1.25e-9` 周额度占比 / 加权 Neon 输入等效 Token，即 100% 周额度 = `800M` Neon 新增输入）与各维度倍率（新增输入 `1x`、缓存命中 `0.05x`、输出 `5x`、`>200K` 长上下文 `1x`；模型倍率 `Carbon=4x`、`Neon=1x` 且与 effort 无关、`Helium=0.5x`）是在 **高配 Google AI Ultra** 套餐上实测标定得到的。

- **如果你使用的是 Google AI Pro 或其他额度档位的套餐**：未校准前，默认系数的 `Est.Wk%` 会明显偏低（不过 `New In / Cache Read / Out+Think / Total / >200K` 这些原始 Token 列始终准确）。
- **1 分钟完成本套餐校准**：
  1. 挑一段其他家庭成员空闲的时间，先运行一次 `agy-usage`（常规运行也会自动留存轻量快照）或 `agy-usage --calibrate`；
  2. 正常用几轮模型；
  3. 运行 `agy-usage --calibrate --apply`——如果输出的 `ratio Δ5h/Δwk` 接近 `4.00x`（说明期间基本无他人并发干扰），保存后的系数就会精准贴合你当前的套餐。
- **家庭共享池对账技巧**：哪怕官方后续调整总额度，只要全员在同一个共享池里，把每个人的 `Est.Wk%`（或加权 Token）按比例归一化分摊到共享池总 `used %` 上，相对占比依然准确。

## 其他说明与限制

- **仅统计本机日志**：若同一人使用多台电脑，需在各台机器分别运行后汇总；纯云端 Hosted Remote Agents 的消费不会写入本地 `brain/` 目录。
- **只装了桌面 App 未装 `agy` CLI**：自动对齐周周期依赖 `agy usage --json`。如果某台电脑没装 `agy` CLI，可以补装一下（和桌面 App 共用本地登录态），或者直接传 `--since "YYYY-MM-DD HH:MM"` 手动指定本周期起点。
- **历史周期留存**：每次新周周期开始后至少运行一次 `agy-usage`（或配个每天一次的定时任务），即可把历次周周期边界完整记录下来，方便日后按 `--cycle` 回溯。
