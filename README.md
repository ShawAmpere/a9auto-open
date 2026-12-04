# a9auto-open

纯 Windows PC 端开源、透明、可扩展的 Asphalt 9 / Asphalt Legends Unite 自动化引擎。  
An open-source, transparent, extensible Windows PC automation engine for Asphalt 9 / Asphalt Legends Unite.

---

## 核心特性 / Key Features

- **100% 开源与纯本地运行 / 100% Open Source & Local-Only**
  - 零授权校验、零 DRM、零闭源二进制模块、零云端上报。
  - 纯本地 JSONL 统计日志（`logs/stats.jsonl`）与异常现场快照（`logs/incidents/`，自动轮转保留最近 20 份）。
- **纯 Windows PC 架构 / Pure Windows PC Architecture**
  - 屏幕采集基于 Windows Graphics Capture (`windows-capture`)，支持 Per-Monitor V2 DPI 感知与客户区 1920×1080 归一化缩放。
  - 文本识别统一采用纯 `rapidocr-onnxruntime`（无需安装 Tesseract），支持外置 `models/` 目录。
  - 虚拟手柄输入基于 ViGEmBus (`vgamepad` Xbox 360 虚拟手柄)，彻底移除 Switch 串口等无关代码。
  - 窗口尺寸锁定默认关闭（`lock_resize: false`），按需提供 `1280x720` / `1600x900` / `1920x1080` 三档 16:9 预设，不强制锁死全屏且绝不通过 `WM_ACTIVATE` 后台抢占焦点。
- **内置多层安全防护 / Built-in Safety Guards**
  - **ForegroundWindowGuard（前台焦点守卫）**：在每次输入前后及后台监控线程实时校验游戏窗口是否处于前台；一旦失去焦点，立即拦截所有输入并执行 `release_all()`，防止卡键或向浏览器/桌面误发 XInput。
  - **SpendGuard（消费熔断）**：默认开启（`spend_guard_enabled: true`, `allow_premium_spend: false`），硬拦截一切蓝币买票与付费确认操作；即便显式开启也受单次会话上限保护。
  - **KillSwitch（全局急停）**：支持全局紧急热键（默认 `F12`）与进程 `atexit`/信号钩子，触发瞬间强制 `release_all()` 并停机。
  - **Dry-Run 模式**：只采集、识别、调度并输出日志，绝不向驱动发送真实硬件按键，便于新赛道与 OCR 规则调试。
- **全链路 Windows PC 1-to-1 自动化闭环 / Full 1-to-1 Windows PC Automation Parity**
  - **71 页全覆盖状态机与分发路由**：完整覆盖主页导航、多人一/二/三、生涯（1/2/4/6 章）、寻车、传奇寻车、特殊寻车、SHOWROOM、聚光灯、赏金竞速、自定义活动、擂台、各类免费卡包/每日领取、加载预识别赛道、赛中驾驶与全部结算/异常恢复页面。
  - **智能选车与补油/补票策略**：支持多行多列车库坐标遍历（MP3 / SHOWROOM / 聚光灯，严格限定 MP3 `[1,3]` / `[2,3]` 补油槽及无油回退备选模式）与车辆特征/段位扫描（MP1 / MP2 / 寻车 / 生涯 / 自定义），并在补票与消费弹窗环节全程强制受 SpendGuard 约束。
  - **自动恢复与纯 PC 重启**：支持断线重连、顶号定时暂停、黑屏超时自动重启（支持自定义启动路径 / Steam / Epic / Xbox AUMID，空跑模式下严格不执行进程操作）。
- **完全外置的数据与规则 / Externalized Data & Rules**
  - `data/tracks/routes.json`：423 条清洗校验后的标准赛道动作路由（零非法 Token）。
  - `data/tracks/metadata.json`：260 条赛道元数据与中英文别名映射。
  - `data/tracks/custom/`：用户自定义赛道覆盖目录，支持热加载（详见 [docs/CONTRIBUTING_TRACKS.md](docs/CONTRIBUTING_TRACKS.md)）。
  - `data/rules/pages.yaml`（71 页 + 7 未注册页）与 `data/rules/ocr.yaml`（38 条谓词规则 + 裁剪坐标）。
  - `data/templates/`：7 张模板匹配参考图。
- **现代 CLI 与本地 Web 控制台 / Modern CLI & Local Web UI**
  - 子命令覆盖 `doctor`、`validate-tracks`、`dry-run`、`run`、`serve`、`migrate-config`。
  - 零构建依赖的原生 HTML/CSS/JS + FastAPI/WebSocket 本地控制台，集成控制面板、423 条赛道可视化时间轴编辑、OCR ROI 可视化调试器、运行统计与异常快照查看以及配置编辑器。

---

## 环境准备 / Prerequisites

1. **操作系统 / OS**：Windows 10 (1903+) 或 Windows 11 (x64)
2. **Python**：Python 3.11 或更高版本
3. **ViGEmBus 驱动（实机控制必需 / Required for live virtual gamepad input）**：
   - 下载并安装 [ViGEmBus](https://github.com/nefarius/ViGEmBus/releases)（`ViGEmBus_1.22.0_x64_x86_arm64.exe` 或兼容版本）。
   - 若仅运行 `doctor`、`validate-tracks`、单元测试、`dry-run` 演练或离线 Web UI 调试，无需安装 ViGEmBus。

---

## 快速开始 / Quick Start

### 1. 安装依赖 / Install Dependencies

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
```

### 2. 环境自检与数据校验 / Diagnostics & Validation

```powershell
# 检查 Windows DPI、ViGEmBus 驱动状态、RapidOCR 模型与赛道数据完整性
a9auto doctor

# 单独校验 423 条赛道路由、规则 YAML 与模板图
a9auto validate-tracks
```

### 3. 配置文件 / Configuration

复制默认配置为项目根目录的 `config.yaml`：

```powershell
copy data\config.default.yaml config.yaml
```

如需迁移旧版 `config.toml`（自动兼容未加引号的中文键名，且保持 SpendGuard 默认开启）：

```powershell
a9auto migrate-config --input config.toml --output config.yaml
```

### 4. 空跑演练 / Dry-Run

```powershell
# 离线展开并预览单条赛道的动作序列
a9auto dry-run --track "GRAVEL GROOVES"

# 以安全空跑模式启动完整运行时（不触发任何硬件按键）
a9auto dry-run --config config.yaml
```

### 5. 启动自动化 / Run Live Automation

```powershell
a9auto run --config config.yaml
```

### 6. 启动本地 Web 控制台 / Launch Web UI

```powershell
# 直接运行（或双击打包后的 dist\a9auto\a9auto.exe）即默认启动 Web UI 并自动打开浏览器
a9auto

# 或显式指定主机、端口与其他参数
a9auto serve --host 127.0.0.1 --port 8765
```

随后在浏览器访问 `http://127.0.0.1:8765`（终端窗口保持打开以查看运行日志，按 `Ctrl+C` 即可优雅退出；可使用 `--no-browser` 或环境变量 `A9AUTO_NO_BROWSER=1` 禁止自动打开浏览器，`A9AUTO_PORT=<port>` 覆盖默认端口，或添加 `--dry-run` 默认开启安全空跑）。

---

## 项目目录结构 / Repository Layout

```text
a9auto-open/
├── build/
│   ├── pyinstaller.spec      # PyInstaller --onedir 打包配置
│   └── build_exe.ps1         # 一键打包 + 外置 data/models 复制 + 冒烟测试脚本
├── data/
│   ├── config.default.yaml   # 默认 YAML 配置模板
│   ├── rules/
│   │   ├── pages.yaml        # 页面状态机特征与动作规则
│   │   └── ocr.yaml          # OCR 裁剪框与谓词规则
│   ├── templates/            # 模板匹配图片 (7 张)
│   └── tracks/
│       ├── metadata.json     # 赛道中英文元数据 (260 条)
│       ├── routes.json       # 标准赛道动作路由库 (423 条)
│       └── custom/           # 用户自定义覆盖赛道（热加载）
├── docs/
│   ├── CONTRIBUTING_TRACKS.md # 外置赛道与规则编辑指南
│   └── TRACK_CONFLICTS.md     # Python/Rust 赛道冲突审计报告
├── scripts/
│   └── migrate_assets.py     # 可复现赛道与规则迁移脚本
├── src/a9auto/
│   ├── config.py             # 类型化配置与旧版 TOML 迁移
│   ├── __main__.py           # CLI 入口 (doctor/validate-tracks/dry-run/run/serve/migrate-config)
│   ├── domain/               # 领域模型、规则引擎、赛道仓库
│   ├── engine/               # 异步调度器、比赛执行器、状态机、任务、统计、运行时与 PC 流程 (flows/)
│   ├── capture/              # DPI 感知、窗口管理、WGC 截屏
│   ├── vision/               # RapidOCR 引擎、模板匹配、ROI 可视化调试
│   ├── input/                # ViGEmBus 虚拟手柄、前台守卫、消费熔断、急停热键
│   └── web/                  # FastAPI + WebSocket 本地控制台与零构建静态资源
└── tests/                    # 离线自动化测试套件
```

---

## 打包发布 (`--onedir`) / Building Standalone Package

本项目采用 PyInstaller `--onedir` 模式打包，并将 `data/` 与 `models/` 保持为 `dist/a9auto/` 下的外置目录，确保用户可随时直接编辑赛道与规则而无需重新编译：

```powershell
powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Clean
```

构建完成后，产物位于 `dist\a9auto\`：
- `dist\a9auto\a9auto.exe`（**直接双击即可启动本地 Web 控制台并自动打开浏览器**，控制台窗口保留用于实时日志与 `Ctrl+C` 退出；也支持命令行传递 `doctor` / `validate-tracks` / `dry-run` / `run` / `serve` / `migrate-config` 子命令）
- `dist\a9auto\data\`（外置赛道、规则、模板与默认配置）
- `dist\a9auto\models\`（外置 RapidOCR ONNX 模型目录）

打包脚本会自动执行 `dist\a9auto\a9auto.exe validate-tracks` 与 `dry-run` 冒烟校验。

---

## 免责声明与许可证 / Disclaimer & License

- 本项目仅供个人学习、自动化测试与技术研究使用，请遵守相关游戏服务条款，使用本工具产生的一切风险由使用者自行承担。
- 本项目采用 [MIT License](LICENSE) 开源发布。
