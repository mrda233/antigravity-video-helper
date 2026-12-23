[简体中文](#简体中文) | [English](#english)

# 简体中文

## antigravity-video-helper（视频助手）

[![Version](https://img.shields.io/badge/Version-1.0.0-2563eb.svg)](#)
[![Python](https://img.shields.io/badge/Python-3.x-blue.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero%20(Stdlib%20Only)-brightgreen.svg)](#安装与快速开始)
[![Antigravity](https://img.shields.io/badge/Antigravity-2.0%20MCP%20App-06b6d4.svg)](#原生-mcp-app视频助手工作台)

专为 **Google Antigravity 2.0** 打造的本地双语广播剧 / 电台 / 音频节目字幕打轴与视频压制工作台（内置原生 MCP App **「视频助手」**）。主后端采用**纯 Python 3 标准库**实现（零第三方依赖），前端零外部 CDN，覆盖从**多轨素材导入 → 双语脚本解析 → 锚点/AI 词级精准打轴 → ArcTime 风格时间轴精修 → 多角色双语 ASS 导出 → 硬件加速 MP4 压制**的完整本地化流水线。

---

### 核心特性

- **PR 风格多轨管理与零拷贝素材导入**
  - 支持 Windows 原生文件/目录选择框与智能拖放；批量导入 `.wav` / `.mp3` / `.flac` / `.m4a` / `.ogg` / `.aac` 后自动按自然序生成多轨片段并探测时长，大体积无损音频仅存本地路径、零拷贝。
  - 支持向指定片段卡片精准拖放封面图（`.png` / `.jpg` / `.webp`）或脚本文件（`.md` / `.txt`），片段标题与简介支持卡片内双击即时编辑，提供一键复制音频路径气泡。
- **双格式双语脚本自动解析**
  - **格式 A（带时间戳双语 Markdown）**：自动解析 `## 环节名（mm:ss – mm:ss）` 为段标题（`heading`），解析 `- **[mm:ss] 角色名**：日文` + `中文：译文` 为双语对白（`dialogue`），保留原始锚点 `anchor_sec` 不被重复打轴覆盖。
  - **格式 B（无时间戳广播剧文本）**：自动区分对白（`dialogue`）、音效（`se`）、注释（`note`）与章节标题（`heading`）。
  - 自动汇总出场角色并分配高对比度色板（ASS 字幕不带 `角色名：` 前缀，纯靠角色配色区分）。
- **双引擎时间轴对齐（内置零依赖 + 可选本地 Qwen3 AI 对齐）**
  - **锚点插值打轴（`AnchorInterpolateAligner`）**：纯标准库开箱即用，按字数权重动态放宽长台词上限，生成严格单调、无重叠的时间轴。
  - **本地 `Qwen3-ForcedAligner-0.6B` 词级精准打轴**：通过独立子进程调用本地推理环境，用完即退释放显存；内置舞台提示清洗（不改动原字幕）；超过 270 秒的长音频自动按章节 + ~110s 分窗并采用**上下文重叠句借用与丢弃（Context Overlap & Discard）**策略抗漂移；全局 GPU 任务互斥锁 + 后台异步轮询进度条，杜绝长任务超时或显存 OOM。
- **智能双语 ASS 字幕与防重叠排版**
  - 双语模式采用单条 `Dialogue` 内 `\N` 合并（上行日文、下行中文）并启用 `WrapStyle: 1`，配合字符宽度估算与自然标点均衡断行算法，杜绝长台词折行重叠或溢出画布。
  - 可自由配置中/日文字体、字号、距底边距、左右边距、描边粗细、开头段标题停留时长与位置，并在工作台 1:1 实时预览。
- **高性能 MP4 视频压制（NVENC 硬件加速 + 多种画面填充）**
  - 自动探测并启用 NVIDIA `h264_nvenc`（`-preset p1`），失败时自动平滑回退 `libx264`；默认静态封面 15 fps（可选 10 / 15 / 30 fps）。
  - 封面图预先单帧合成目标分辨率 PNG 并通过 `format=yuv420p,loop=loop=-1:size=1:start=0` 内存循环，整期视频仅解码与缩放 1 次，大幅提升压制倍速。
  - 支持 **自动画布（按封面比例归一化 HD 偶数分辨率）/ 预设 / 自定义尺寸**，以及 **黑边完整显示（`contain`）/ 毛玻璃模糊背景（`blur`）/ 居中裁切铺满（`cover`）**；未设置封面图时自动渲染纯黑底视频。
  - 支持单轨渲染与多轨 `concat` 整期无缝合成；后台异步压制，实时显示编码器、百分比、当前倍速、已用时间与预计剩余时间（ETA）。
- **极简 MCP 接口与工程可靠性**
  - 对主对话模型严格仅暴露 **2 个公开工具**（`open_video_studio`、`video_run`），所有面板私有交互工具均声明 `_meta: {"ui": {"visibility": ["app"]}}`，入口返回体恒定 `< 1 KB`。
  - 所有持久化 JSON/状态文件均采用 `tmp + flush + fsync + os.replace` 原子写入。

---

### 原生 MCP App：视频助手工作台

支持 Antigravity 侧边栏（`aux_pane`）与全局导航视图（`global`），自动适配宿主浅色/深色主题与顶部安全区：

- **顶部状态栏**：展示项目版本号（`v1.0.0`）、`ffmpeg` 就绪状态、`Qwen3` 对齐环境轻量探测徽章（`<10ms` 纯路径检测）以及全局后台任务进度条。
- **三大工作区 Tab**：
  1. **字幕与打轴**：导入/拖放脚本、一键锚点对齐 / Qwen3 精准打轴、按角色或关键字筛选、批量编辑字幕。
  2. **样式与预览（ArcTime 风格三区工作台）**：
     - 左上 **1:1 虚拟画布实时预览**（随红线同步刷新封面、开头段标题与双语字幕）；
     - 右上 **待拍文稿队列**（支持无时间戳文稿拆分拍轴与角色识别开关）与 **样式与配色**面板；
     - 下方 **20Hz 高密度对称音频波形 + 可交互字幕时间轴**，配合低码率分块代理音频播放器（含音量控制与 Web Audio 回退）与角色快捷画笔条。
  3. **导出与合成**：一键导出 UTF-8 BOM `.ass` 字幕、Dry Run 查看完整 `ffmpeg` 命令、渲染当前段 MP4 或整期多轨合成 MP4。

#### 工作台常用快捷键（非输入焦点时生效）

| 快捷键 | 功能 |
| :--- | :--- |
| `Space` | 播放 / 暂停代理音频 |
| `V` | 切换至 **选择编辑** 模式（拖动时间块、拉动左右边缘调轴、双击块内快速编辑） |
| `B` | 切换至 **拖拽打轴** 模式（在波形上按住拖拽直接将待拍队列首条拍入时间轴） |
| `C` | 切换至 **小剪刀切片** 模式（悬停实时显示青/橙双色 `/` 切分预览，点击一刀两断） |
| `Ctrl + Z` | 统一撤销栈（支持撤销移动、调边、打轴、切片、编辑等时间轴操作） |
| `Ctrl + 滚轮` | 缩放时间轴时间密度（`15px/s` ~ `120px/s`） |

---

### 安装与快速开始

#### 1. 安装插件
将本仓库放置于 Antigravity 插件目录（例如 `~/.gemini/config/plugins/antigravity-video-helper`），在 Antigravity 插件管理中启用即可（主后端零第三方依赖，无需 `pip install`）。

#### 2. 安装 `ffmpeg` / `ffprobe`
确保系统 `PATH` 中包含 `ffmpeg` 与 `ffprobe`，或在工作台右上角点击状态徽章打开「设置」手动指定 `ffmpeg` 可执行文件路径。

#### 3. （可选）配置本地 `Qwen3-ForcedAligner-0.6B` 精准打轴
如需使用 AI 词级精准打轴，准备一个包含 `qwen_asr` 与 `torch` 的独立 Python 环境及本地 `Qwen3-ForcedAligner-0.6B` 模型目录，然后通过以下任一方式配置：
- **推荐**：在工作台「设置」弹窗中填写 **Qwen3 Python 解释器路径** 与 **本地模型目录**；
- **环境变量**：设置 `QWEN_ALIGN_PYTHON` 与 `QWEN_ALIGN_MODEL_DIR`。

配置完成后，右上角 `Qwen3` 状态徽章自动变为就绪绿点即可一键使用。

---

### MCP 公开工具速查（Server Key: `vid`）

| 工具名 | 说明 |
| :--- | :--- |
| `open_video_studio` | 打开「视频助手」MCP App 工作台面板（返回 `< 1 KB` 轻量就绪信号） |
| `video_run` | 统一流水线执行器，通过 `action` 参数调用：`check_env`、`create_project`、`add_track`、`import_script`、`align_anchors`、`align_qwen`、`export_ass`、`render_video` |

---

### 目录结构

```text
antigravity-video-helper/
├── assets/
│   └── logo.svg                 # 插件图标
├── core/
│   ├── models.py                # Project / Track / SubtitleCue / VideoConfig 模型与原子持久化
│   ├── parser.py                # 格式 A/B 双语脚本解析与角色自动配色
│   ├── adapters.py              # AnchorInterpolateAligner、QwenForcedAligner 与长音频分窗规划
│   ├── ass_builder.py           # 多角色双语 ASS 构建与智能标点断行
│   └── video_muxer.py           # ffmpeg/ffprobe/NVENC 探测、封面预处理、单轨与多轨压制
├── scripts/
│   ├── mcp_server.py            # Stdio MCP Server（2 公开工具 + 23 私有 App 工具 + 异步任务调度）
│   ├── qwen_align_worker.py     # Qwen3-ForcedAligner 独立子进程推理 Worker
│   ├── build_ui.py              # 将 ui/src/* 打包为单文件 ui/video_app.html
│   └── run_python.cmd           # Windows Python 启动封装（跳过 WindowsApps 空壳并启用 UTF-8）
├── skills/
│   └── video/SKILL.md           # Agent 技能说明
├── ui/
│   ├── src/template.html        # 工作台 HTML/CSS 源码
│   ├── src/app.js               # 工作台交互与时间轴逻辑源码
│   └── video_app.html           # 打包产物（零外部 CDN 单文件）
├── tests/
│   └── test_video_helper.py     # 单元测试套件
├── mcp_config.json              # MCP Server 注册配置
└── plugin.json                  # 插件清单与统一版本源（v1.0.0）
```

---

### 开发与测试（Windows PowerShell）

```powershell
# 修改 ui/src/template.html 或 ui/src/app.js 后重新构建单文件前端
.\scripts\run_python.cmd scripts\build_ui.py

# 校验前端 JS 语法
node --check ui\src\app.js

# 运行全量单元测试
.\scripts\run_python.cmd -m unittest discover -s tests -v
```

---
---

# English

## antigravity-video-helper (Video Studio)

[![Version](https://img.shields.io/badge/Version-1.0.0-2563eb.svg)](#)
[![Python](https://img.shields.io/badge/Python-3.x-blue.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero%20(Stdlib%20Only)-brightgreen.svg)](#installation--quick-start)
[![Antigravity](https://img.shields.io/badge/Antigravity-2.0%20MCP%20App-06b6d4.svg)](#native-mcp-app-video-studio)

A local bilingual radio/drama subtitle authoring and video muxing studio plugin for **Google Antigravity 2.0**, featuring a native MCP App workbench. Built on **pure Python 3 standard library** (zero third-party dependencies for the main server) and a zero-CDN single-file UI, it covers the full local workflow from multi-track audio import and bilingual script parsing to forced alignment, ArcTime-style timeline editing, multi-speaker ASS generation, and hardware-accelerated MP4 rendering.

---

### Key Features

- **PR-Style Multi-Track Workflow & Zero-Copy Import**
  - Native Windows file/folder pickers and drag-and-drop import for `.wav`, `.mp3`, `.flac`, `.m4a`, `.ogg`, and `.aac` files—tracks are created directly by path without copying large lossless audio files.
  - Per-card drag-and-drop binding for cover images and script files, inline double-click editing for track titles/subtitles, and one-click audio path copy.
- **Dual-Format Bilingual Script Parser**
  - Automatically detects **Format A** (timestamped bilingual Markdown with `##` section headings and `- **[mm:ss] Speaker**: JA` + `中文：ZH` lines, preserving original `anchor_sec`) and **Format B** (plain drama scripts with `dialogue`, `se`, `note`, and `heading` cues).
  - Auto-collects speakers and assigns a high-contrast color palette.
- **Dual Alignment Engines**
  - **Built-in `AnchorInterpolateAligner`**: Pure stdlib, monotonic non-overlapping alignment with character-weight duration scaling for long lines.
  - **Optional Local `Qwen3-ForcedAligner-0.6B`**: Isolated subprocess worker (frees VRAM on exit), stage-direction cleaning without mutating display text, automatic chapter + ~110s windowing with Context Overlap & Discard for long audio (>270s), and a global GPU mutex lock with background progress polling.
- **Overlap-Free Bilingual ASS & Fast MP4 Rendering**
  - Single-event bilingual `\N` stacking with `WrapStyle: 1` and punctuation-aware balanced line wrapping.
  - Auto-detects NVIDIA `h264_nvenc` (with automatic `libx264` fallback), pre-scales static covers once into a memory-looped YUV420P stream (`format=yuv420p,loop=loop=-1:size=1:start=0`), supports `contain` / `blur` / `cover` fit modes, auto/preset/custom canvas sizing, black-canvas fallback when no cover is set, single-track or multi-track `concat` export, and real-time percentage + ETA progress reporting.
- **Minimal MCP Footprint & Atomic Persistence**
  - Strictly exposes **2 public MCP tools** (`open_video_studio`, `video_run`) to the host model; all 23 internal studio RPCs use `visibility: ["app"]`.
  - All state files use atomic writes (`tmp + flush + fsync + os.replace`).

---

### Native MCP App: Video Studio

Available in both `aux_pane` and `global` surfaces with automatic light/dark host theme adaptation:

- **Header Bar**: Version badge (`v1.0.0`), `ffmpeg` readiness badge, lightweight `<10ms` `Qwen3` environment probe badge, and shared async task progress bar.
- **ArcTime-Style Timeline & Preview**:
  - 1:1 virtual canvas preview synchronized with the playhead.
  - 20Hz symmetric audio waveform + chunked low-bitrate MP3 proxy playback (with volume control and Web Audio fallback).
  - Modes & shortcuts: `Space` (Play/Pause), `V` (Select/Edit), `B` (Drag-to-Time from queue), `C` (Razor Split with dual-color `/` live preview), `Ctrl+Z` (unified undo stack), `Ctrl+Wheel` (zoom timeline).

---

### Installation & Quick Start

1. Place this repository in your Antigravity plugins directory (e.g., `~/.gemini/config/plugins/antigravity-video-helper`) and enable it in the Plugins Manager.
2. Ensure `ffmpeg` and `ffprobe` are available in `PATH` (or configure a custom `ffmpeg` path in the Studio Settings modal).
3. *(Optional)* For local `Qwen3-ForcedAligner-0.6B` alignment, configure the Python interpreter path and model directory in Studio Settings, or via environment variables `QWEN_ALIGN_PYTHON` and `QWEN_ALIGN_MODEL_DIR`.

---

### Development & Testing (Windows PowerShell)

```powershell
# Rebuild single-file UI after editing ui/src/*
.\scripts\run_python.cmd scripts\build_ui.py

# Syntax-check frontend JS
node --check ui\src\app.js

# Run unit tests
.\scripts\run_python.cmd -m unittest discover -s tests -v
```
