# image-processor

本地离线图片处理 Skill（兼容 Antigravity / Codex / Claude Code），支持 **TinyPNG 级有损极致压缩**、**视觉 100% 无损哈希混淆** 与 **PNG / JPG / WebP 互转**，默认原地覆盖并自动备份原图，支持一键回滚。

## 核心能力

- **TinyPNG 级有损极致压缩（`compress`）**
  - **PNG**：`pngquant`（感知 256 色量化 + 误差扩散抖动 + 保留 Alpha 半透明）+ `oxipng`（多行滤波极致无损压包），典型压缩率 50%～80%。
  - **JPG**：`MozJPEG cjpeg`（Trellis 网格量化 + 感知量化表 + 渐进式扫描）。
  - **WebP**：`cwebp`（`-m 6 -af -pass 10 -sharp_yuv` 多遍熵优化）。
  - 内置 4 套预设档位：`tiny`（默认）/ `extreme` / `balanced` / `lossless`，原生引擎缺失时自动回退到 Python Pillow。
- **视觉 100% 无损哈希混淆（`obfuscate`）**
  - 单独执行时不进行二次有损重编码，严格按各格式容器规范剥离 EXIF/注释元数据并注入合规随机块（PNG `tEXt`、JPEG `COM`、WebP `VP8X+XMP`），确保每次运行的 MD5 / SHA256 全新唯一且解码像素零误差（支持 `--verify-pixels` 强校验）。
- **PNG / JPG / WebP 互转与组合流水线（`convert` / `process`）**
  - 支持一条命令完成转格式 + 极限压缩 + 哈希混淆；透明图转 JPG 自动按 `--bg-color`（默认 `#FFFFFF`）合成底色。
- **工程安全护栏与一键回滚（`restore`）**
  - 默认原地覆盖并在目标**同级目录**创建 `.image_backup_<name>_<timestamp>/`（含原图与 `manifest.json`，不污染 `res/` 等资源目录），随时可一键字节级还原。
  - 默认跳过 Android `.9.png`（显式 `--include-ninepatch` 处理时自动保留 `npTc`/`npOl`/`npLb` 块）与多帧动图；默认保留 ICC 色彩配置与自动校正 EXIF 方向；原子写入防止半写损坏。

## 安装方式

### 1. 安装 Skill

直接克隆到全局 `~/.agents/skills/` 目录：

```bash
git clone https://github.com/leechli/image-processor-skills.git ~/.agents/skills/image-processor
```

### 2. 安装依赖

**必需依赖**：Python 3 + Pillow（若未安装，脚本也可在存在 `uv` 时自动以 `uv run --with pillow` 运行）：

```bash
pip3 install pillow
```

**推荐依赖（macOS Homebrew，开启 TinyPNG 级原生极限压缩引擎）**：

```bash
brew install pngquant oxipng mozjpeg webp
```

检查本机引擎就绪状态：

```bash
~/.agents/skills/image-processor/scripts/run.sh engines
```

## 快速上手

```bash
RUN="$HOME/.agents/skills/image-processor/scripts/run.sh"

# 查看图片信息（格式、分辨率、EXIF、透明、.9.png、MD5）
"$RUN" inspect ./images

# 先演练预览，不修改文件
"$RUN" compress ./images --dry-run

# 默认 TinyPNG 级有损极致压缩（自动原地备份原图）
"$RUN" compress ./images

# 更激进极限体积 / 高画质均衡 / 纯无损
"$RUN" compress ./images --preset extreme
"$RUN" compress ./images --preset balanced
"$RUN" compress ./images --preset lossless

# 仅改文件哈希（去元数据 + 合规随机块，视觉 100% 逐像素不变）
"$RUN" obfuscate ./images --verify-pixels

# 极限有损压缩 + 同步改 MD5/SHA256 哈希
"$RUN" compress ./images --obfuscate

# PNG/JPG 批量转 WebP + 极限压缩 + 哈希混淆
"$RUN" process ./images --to webp --compress --obfuscate

# 输出到独立目录（不改动原图）
"$RUN" compress ./images --out-dir ./images_compressed

# 一键回滚到处理前状态
"$RUN" restore ./.image_backup_images_20261207_120000
```

更多参数细节见 [references/cli-reference.md](./references/cli-reference.md) 与 [SKILL.md](./SKILL.md)。
