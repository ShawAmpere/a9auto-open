# a9auto-open

纯 Windows PC 端开源、透明、可扩展的 Asphalt 9 / Asphalt Legends Unite 自动化引擎。  
An open-source, transparent, extensible Windows PC automation engine for Asphalt 9 / Asphalt Legends Unite.

---

## 核心特性 / Key Features

- **100% 开源与纯本地运行 / 100% Open Source & Local-Only**
  - 零授权校验、零 DRM、零闭源二进制模块、零云端上报。
  - 纯本地 JSONL 统计日志（`logs/stats.jsonl`）与异常现场快照（`logs/incidents/`，自动轮转保留最近 20 份）。
- **纯 Windows PC 架构 / Pure Windows PC Architecture**
  - 屏幕采集基于 Windows Graphics Capture (`windows-capture`)，支持 Per-Monitor V2 DPI 感知与窗口客户区缩放。
  - 文本识别统一采用纯 `rapidocr-onnxruntime`（无需安装 Tesseract）。
  - 虚拟手柄输入基于 ViGEmBus (`vgamepad` Xbox 360 虚拟手柄)，彻底移除 Switch 串口等无关路径。
  - 窗口尺寸锁定默认关闭（`lock_resize: false`），按需提供 `1280x720` / `1600x900` / `1920x1080` 三档 16:9 预设，不强制锁死全屏且绝不后台抢占焦点。
- **内置多层安全防护 / Built-in Safety Guards**
  - **ForegroundWindowGuard**：实时监控前台窗口；一旦游戏失去焦点，立即拦截所有输入并执行 `release_all()`，防止卡键或向浏览器/桌面误发手柄输入。
  - **SpendGuard**：默认开启消费熔断，拦截一切蓝币买票/付费确认动作，除非用户在配置中显式开启 `safety.allow_premium_spend: true`。
  - **KillSwitch**：支持全局紧急热键（默认 `F12`）与进程退出钩子，随时一键释放所有按键并停机。
  - **Dry-Run 模式**：只采集、识别与调度并输出日志，绝不向驱动发送真实按键，便于调试新赛道与 OCR 规则。
- **完全外置的数据与规则 / Externalized Data & Rules**
  - `data/tracks/routes.json`：完整赛道动作路由数据（含冲突审计与清洗）。
  - `data/tracks/metadata.json`：赛道元数据与中英文别名映射。
  - `data/tracks/custom/`：用户自定义赛道覆盖目录，支持热加载，版本升级不覆盖用户微调。
  - `data/rules/pages.yaml` & `data/rules/ocr.yaml`：页面状态机特征与 OCR 裁剪区域/谓词全部外置为 YAML。
  - `data/templates/`：模板匹配参考图。
- **现代 CLI 与本地 Web 控制台 / Modern CLI & Local Web UI**
  - 提供 `a9auto validate-tracks`、`a9auto dry-run`、`a9auto run`、`a9auto serve` 子命令。
  - 内置 FastAPI + WebSocket 本地 Web UI，支持实时状态监控、Dry-Run 切换、可视化 ROI 调试器、赛道可视化编辑与本地统计报表。

---

## 环境准备 / Prerequisites

1. **操作系统 / OS**：Windows 10 (1903+) 或 Windows 11 (x64)
2. **Python**：Python 3.11 或更高版本
3. **ViGEmBus 驱动（实机控制必需 / Required for live virtual gamepad input）**：
   - 下载并安装 [ViGEmBus](https://github.com/nefarius/ViGEmBus/releases)（`ViGEmBus_1.22.0_x64_x86_arm64.exe` 或兼容版本）。
   - 若仅运行 `validate-tracks`、单元测试或 `dry-run` 模拟，则无需安装 ViGEmBus。

---

## 快速开始 / Quick Start

### 1. 安装依赖 / Install Dependencies

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
```

### 2. 校验赛道与规则数据 / Validate Tracks & Rules

```powershell
a9auto validate-tracks
```

### 3. 配置文件 / Configuration

复制默认配置为项目根目录的 `config.yaml`：

```powershell
copy data\config.default.yaml config.yaml
```

如需迁移旧版 `config.toml`，可直接运行：

```powershell
a9auto migrate-config --input config.toml --output config.yaml
```

或在启动时通过 `--config config.toml` 自动兼容加载（注意：为保证安全，自动迁移不会默认开启蓝币消费授权）。

### 4. 空跑演练 / Dry-Run

```powershell
# 离线回放某条赛道的展开动作序列
a9auto dry-run --track "THE CARIBBEAN"

# 使用实时画面采集与识别，但完全屏蔽硬件按键输出
a9auto dry-run --config config.yaml
```

### 5. 启动自动化 / Run Automation

```powershell
a9auto run --config config.yaml
```

### 6. 启动本地 Web 控制台 / Launch Web UI

```powershell
a9auto serve --host 127.0.0.1 --port 8765
```

随后在浏览器打开 `http://127.0.0.1:8765`。

---

## 项目目录结构 / Repository Layout

```text
a9auto-open/
├── data/
│   ├── config.default.yaml   # 默认 YAML 配置模板
│   ├── rules/
│   │   ├── pages.yaml        # 页面状态机特征与动作规则
│   │   └── ocr.yaml          # OCR 裁剪框与谓词规则
│   ├── templates/            # 模板匹配图片 (7 张)
│   └── tracks/
│       ├── metadata.json     # 赛道中英文元数据
│       ├── routes.json       # 标准赛道动作路由库
│       └── custom/           # 用户自定义覆盖赛道（热加载）
├── docs/                     # 赛道审计与冲突报告
├── scripts/                  # 数据迁移与辅助工具脚本
├── src/a9auto/
│   ├── config.py             # 类型化配置与旧版 TOML 迁移
│   ├── __main__.py           # CLI 入口
│   ├── domain/               # 领域模型、规则引擎、赛道仓库
│   ├── engine/               # 异步调度器、比赛执行器、状态机、任务与本地统计
│   ├── capture/              # DPI 感知、窗口管理、WGC 截屏
│   ├── vision/               # RapidOCR 引擎、模板匹配、ROI 可视化调试
│   ├── input/                # ViGEmBus 虚拟手柄、前台守卫、消费熔断、急停热键
│   └── web/                  # FastAPI + WebSocket 本地控制台
└── tests/                    # 离线自动化测试套件
```

---

## 打包发布 (`--onedir`) / Building Standalone Package

本项目采用 PyInstaller `--onedir` 模式打包，并将 `data/` 保持为外部可读目录，确保用户可随时直接编辑赛道与规则而无需重新编译：

```powershell
pyinstaller build/a9auto.spec --distpath dist --workpath build/pyinstaller_work
```

---

## 免责声明与许可证 / Disclaimer & License

- 本项目仅供个人学习、自动化测试与技术研究使用，请遵守相关游戏服务条款，使用本工具产生的一切风险由使用者自行承担。
- 本项目采用 [MIT License](LICENSE) 开源发布。
