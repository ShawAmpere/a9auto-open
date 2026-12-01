# 赛道跑法与规则外置编辑指南 (无需重新打包 EXE)

`a9auto-open` 将全部赛道跑法、页面状态机特征与 OCR 裁剪规则完全外置在 `data/` 目录中。无论是源码运行还是 `--onedir` 打包后的 `dist/a9auto/a9auto.exe`，修改后均无需重新编译。

---

## 1. 自定义或微调赛道跑法 (`data/tracks/custom/`)

不要直接修改标准库 `data/tracks/routes.json`（以便后续升级无冲突），而是将覆盖文件放入 `data/tracks/custom/` 目录：

- **推荐方式（Web 控制台）**：
  1. 运行 `a9auto serve` 并打开 `http://127.0.0.1:8765`。
  2. 切换到 **「赛道跑法时间轴」** 面板，搜索目标赛道。
  3. 调整对应进度点的动作后点击保存，系统会自动校验并写入 `data/tracks/custom/<safe_name>.json`。
- **手动 JSON 覆盖格式**：
  在 `data/tracks/custom/` 下新建 `<赛道安全名>.json`，例如 `data/tracks/custom/THE_CARIBBEAN.json`：

```json
{
  "track_name": "THE CARIBBEAN",
  "progress_unit": "percent",
  "need_improve": false,
  "L": [12, 48],
  "R": [25, 73],
  "B": ["30-0.600"],
  "BB": [55],
  "Y": [8],
  "YY-1": [40],
  "YY-2": [62],
  "YY-3": [88]
}
```

### 合法动作 Token 说明

| Token | PC 虚拟手柄映射 | 默认按住 / 间隔 | 语法示例 |
| :--- | :--- | :--- | :--- |
| `L` / `LL` | `DPAD_LEFT` (单按 / 双按) | `0.13s` / `0.10s` | `12` 或 `"12:0.5"` (延迟 0.5s) |
| `R` / `RR` | `DPAD_RIGHT` (单按 / 双按) | `0.13s` / `0.10s` | `25` |
| `X` / `Y` | `A` (单按) | `0.13s` | `8` |
| `YY-1` | `A` 双按（长间隔） | 间隔 `0.70s` | `40` |
| `YY-2` / `YY-3` | `A` 双按（标准间隔） | 间隔 `0.10s` | `62` |
| `B` | `X` 长按漂移 | `duration` 秒 | `"30-0.600"` 或 `"30-0.600:0.4"` |
| `BB` | `X` 轻点双按（360°） | `0.08s` | `55` |

- `progress` 必须为合法非负整数（百分比赛道为 `0..100`）；禁止负数或非法格式（例如历史残留的 `"-1-0.109"` 会被校验器拒绝）。
- 同样兼容将旧版 `.ini` 赛道段放入 `data/tracks/custom/*.ini` 进行热加载覆盖。

### 校验与离线演练

保存后运行以下命令校验全部 423+ 条赛道与自定义覆盖，并离线打印展开动作：

```powershell
a9auto validate-tracks
a9auto dry-run --track "THE CARIBBEAN"
```

---

## 2. 编辑外置 YAML 规则 (`data/rules/`)

游戏大版本更新导致 UI 按钮微调或新增活动弹窗时，只需编辑以下两个 YAML 文件：

- **`data/rules/pages.yaml`**：
  - 定义所有页面的 `feature` / `feature_zh`、部分匹配（`part_match`）、热点二次校验（`hot_page`）以及对应动作。
  - 若需要适配新弹窗或调整页面识别特征，直接修改对应条目的关键词或新增页面条目即可。
- **`data/rules/ocr.yaml`**：
  - 定义 38+ 条 OCR 判定谓词、裁剪区域（基于 `1920x1080` 参考坐标系，运行时自动按客户区比例缩放）、以及白色文字提取阈值（`white_threshold: 210`）。
  - 可在 Web 控制台的 **「OCR 调试器」** 面板实时叠加查看各个 ROI 裁剪框与识别结果，微调坐标后重新加载生效。

---

## 3. 提交赛道改进建议

如果你修正了某条跑法或解决了 `docs/TRACK_CONFLICTS.md` 中的 Python/Rust 差异赛道：

1. 运行 `a9auto validate-tracks` 确认 `0 errors`。
2. 在提交 PR 时附上赛道名称、游戏模式（MP1/MP2/寻车/Showroom/生涯）、以及测试用的车辆信息即可。
