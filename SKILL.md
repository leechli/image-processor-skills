---
name: image-processor
description: >-
  本地批量或单张图片的 TinyPNG 级有损极致压缩（pngquant+oxipng / MozJPEG / cwebp）、视觉无损哈希混淆（去元数据并修改 MD5/SHA256）与 PNG/JPG/WebP 互转，默认原地覆盖并自动备份原图。
  当用户需要极致压缩图片体积（类 TinyPNG 本地离线压缩）、批量转换 PNG/JPG/WebP 格式、修改图片 MD5/SHA256 哈希去重（如过审/防重复校验且要求视觉不变）、清除图片 EXIF/元数据，或回滚图片处理备份时触发。
---

# Image Processor（极限有损压缩 / 视觉无损哈希混淆 / 格式转换）

统一通过内置脚本 `~/.agents/skills/image-processor/scripts/run.sh` 执行 PNG、JPG/JPEG、WebP 的本地离线处理。

## 引擎与核心策略

- **本地 TinyPNG 级有损极致压缩（`compress` / `convert` 默认 `tiny` 档位）**：
  - **PNG**：`pngquant`（感知 256 色量化 + 误差扩散抖动 + 保留 Alpha 半透明）+ `oxipng`（多滤波极限无损压包），典型压缩率 50%～80%；复杂图无法满足最低质量时自动退回 `oxipng` 无损优化不产生色带。
  - **JPG**：`MozJPEG cjpeg`（Trellis 网格量化 + 感知量化表 + 渐进式扫描），同画质下比标准 JPEG 更小 10%～25%。
  - **WebP**：`cwebp`（`-m 6 -af -pass 10 -sharp_yuv` 多遍熵优化）。
  - 预设档位：`--preset tiny`（默认）/ `extreme`（极限体积）/ `balanced`（高画质均衡）/ `lossless`（纯无损）。原生引擎缺失时自动回退 Pillow。
- **纯哈希混淆保持视觉 100% 不变**：单独执行 `obfuscate` 不做二次有损重编码，而是容器级去元数据 + 注入合规随机块（PNG `tEXt`、JPEG `COM`、WebP `VP8X+XMP`），加 `--verify-pixels` 可强校验逐像素零误差；需要“极限压体积 + 改哈希”一步到位时用 `compress --obfuscate` 或 `process`。
- **安全护栏与默认备份**：默认原地覆盖并在目标**同级目录**生成 `.image_backup_<name>_<timestamp>/`（含 `manifest.json`，不污染 `res/` 等资源目录），支持 `restore` 一键还原；默认跳过 Android `.9.png`（显式 `--include-ninepatch` 时保留 `npTc` 块）与多帧动图；默认保留 ICC 防偏色、自动校正 EXIF 方向；写入前解码校验并原子替换。

## 执行步骤

1. **确认需求类型与预览范围**
   - 检查本机引擎就绪情况（首次或排查时）：`run.sh engines`
   - 只读查看图片信息：`run.sh inspect <path>`
   - 目录批量处理前，先执行 `--dry-run` 核对将处理的文件数、跳过项（如 `.9.png` / 动图）和目标后缀。

2. **执行处理命令**
   ```bash
   RUN="$HOME/.agents/skills/image-processor/scripts/run.sh"

   # 对标 TinyPNG 的默认有损极致压缩（PNG 走 pngquant+oxipng，JPG 走 MozJPEG，WebP 走 cwebp）
   "$RUN" compress <path>

   # 更激进的极限体积压缩 / 高画质均衡 / 纯无损
   "$RUN" compress <path> --preset extreme
   "$RUN" compress <path> --preset balanced
   "$RUN" compress <path> --preset lossless

   # 仅改文件哈希（视觉 100% 不变，强制校验逐像素一致）
   "$RUN" obfuscate <path> --verify-pixels

   # 极限有损压缩 + 改哈希（一步到位）
   "$RUN" compress <path> --obfuscate

   # 转格式 + 极限压缩 + 改哈希
   "$RUN" process <path> --to webp --compress --obfuscate

   # 一键回滚到处理前状态
   "$RUN" restore <backup_dir>
   ```
   完整参数（自定义 `--quality` / `--png-quality` / `--no-png-quantize` / `--out-dir` / `--bg-color` / JSON 输出等）按需查阅 [CLI 参数与技术参考](./references/cli-reference.md)。

3. **验证并汇报结果**
   - 确认命令退出码为 `0` 且无 `failed` 记录；核对实际使用的引擎（如 `pngquant+oxipng`、`mozjpeg`、`cwebp`）、体积减少比例；若启用了混淆，确认 MD5 已变更（纯 `obfuscate` 核对 `像素100%一致`）。
   - 向用户汇报：处理/跳过/失败数量、总体积前后对比与压缩率、关键跳过原因，以及**备份目录路径与一键回滚命令**。
