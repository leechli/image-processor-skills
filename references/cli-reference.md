# CLI 参数与技术参考

脚本入口：`~/.agents/skills/image-processor/scripts/run.sh`（自动将 `/opt/homebrew/bin`、`mozjpeg/bin` 加入 `PATH` 并探测可用 Pillow 环境，再调用 `image_processor.py`）。

## 子命令一览

| 子命令 | 用途 | 默认 `--keep-smaller` |
| --- | --- | --- |
| `engines` | 查看本机 `pngquant` / `oxipng` / `MozJPEG` / `jpegtran` / `cwebp` 就绪状态 | — |
| `inspect <paths...>` | 只读查看格式、宽高、模式、透明/动图/`.9.png`、EXIF/ICC、体积、MD5/SHA256 | — |
| `compress <paths...>` | 有损极致压缩（默认 `--preset tiny` 对标 TinyPNG）；可加 `--obfuscate` 同步改哈希 | 开启（变大则保留原图） |
| `obfuscate <paths...>` | 去元数据 + 字节级合规哈希混淆（视觉 100% 不变）；可加 `--compress` 叠加极限压缩 | 关闭 |
| `convert <paths...> --to png\|jpg\|webp` | PNG/JPG/WebP 互转（默认 `tiny` 档位）；可加 `--obfuscate` 同步改哈希 | 关闭 |
| `process <paths...>` | 组合流水线，自由搭配 `--to`、`--compress`、`--obfuscate` | 仅在纯 `--compress` 时开启 |
| `restore <backup_dir>` | 读取备份目录下的 `manifest.json`，还原原图并清理转格式产生的新后缀文件 | — |

## 预设档位（`--preset`）

| 档位 | PNG（`pngquant` + `oxipng`） | JPG（`MozJPEG`） | WebP（`cwebp`） | 适用场景 |
| --- | --- | --- | --- | --- |
| `tiny`（默认） | `quality=65-85`, `speed=1` + `oxipng -o 4` | `q=80`, trellis + quant-table 3 | `q=78`, `-m 6 -af -pass 10 -sharp_yuv` | 对标 TinyPNG，肉眼几乎无差异，压掉 50%~80% |
| `extreme` | `quality=45-75`, `speed=1` + `oxipng -o max` | `q=72`, trellis + quant-table 3 | `q=68`, `-m 6 -af -pass 10 -sharp_yuv` | 极致控包体积（App 瘦身 / 低带宽首屏） |
| `balanced` | `quality=75-92`, `speed=1` + `oxipng -o 3` | `q=86`, trellis + quant-table 3 | `q=85`, `-m 6 -af -pass 6 -sharp_yuv` | 对渐变/细节要求更高的高画质图 |
| `lossless` | 跳过 `pngquant`，仅 `oxipng -o 4` | `jpegtran -optimize -progressive` | `-lossless -z 9 -m 6` | 像素完全无损压包 |

## 常用选项

### 引擎与压缩微调
- `--preset tiny|extreme|balanced|lossless`：选择预设档位（默认 `tiny`）。
- `--engine auto|native|pillow`：默认 `auto`（优先原生极限引擎，缺失自动回退 Pillow）；`pillow` 强制仅用 Pillow。
- `--quality <1-100>`：手动覆盖 JPG/WebP 质量，并自动将 PNG 质量区间设为 `[max(10, q-20), q]`。
- `--png-quality <MIN-MAX>`：单独指定 `pngquant` 质量区间（如 `60-80`）。
- `--png-quantize` / `--no-png-quantize`：手动开关 PNG 调色板有损量化（关闭后仅做 `oxipng` 无损压缩）。
- `--png-colors <2-256>`：PNG 调色板颜色上限（默认 `256`）。
- `--lossless`：等价于 `--preset lossless`。
- `--keep-smaller` / `--no-keep-smaller`：处理后若体积未减小时是否跳过覆盖。
- `--max-width <PX>` / `--max-height <PX>`：等比缩小上限（不放大原图）。

### 输入、输出、备份与安全
- `--out-dir <DIR>`：输出到独立目录（保留相对路径），不改动原图、不建备份。
- `--backup-dir <DIR>`：手动指定备份目录（默认在目标同级目录生成 `.image_backup_<name>_<timestamp>`）。
- `--no-backup`：原地覆盖时不创建备份。
- `--dry-run`：仅输出扫描与计划明细，不写入磁盘。
- `--recursive` / `--no-recursive`：目录扫描默认递归。
- `--ext png,jpg,webp`：按扩展名过滤输入（`jpg` 自动包含 `.jpeg`）。
- `--keep-source`：原地转格式时保留旧后缀文件（默认删除，原文件已在备份中）。
- `--keep-meta`：保留原图 EXIF/注释等元数据（默认剥离）。
- `--strip-icc`：同时剥离 ICC 色彩配置（默认保留 ICC 防止 Display P3 偏色）。
- `--bg-color <#RRGGBB>`：含透明通道的图片转 JPG 时的填充底色（默认 `#FFFFFF`）。
- `--include-ninepatch`：允许处理 `.9.png`（保留 `npTc`/`npOl`/`npLb` 块，拒绝转非 PNG 或缩放）。
- `--verify-pixels`：校验处理前后逐像素 100% 一致（不一致则拒绝写入，适用于纯 `obfuscate` 或 `lossless` 验收）。
- `--json`：输出结构化 JSON（包含 `summary` 与逐文件 `records`）。

## 视觉无损哈希混淆机制

纯 `obfuscate` 模式不做二次有损重编码，严格按各格式容器规范注入合规随机载荷：
1. **PNG**：保留关键块、透明度、ICC 与 `.9.png` 块，剥离 `tEXt`/`zTXt`/`iTXt`/`eXIf`/`tIME`，在 `IEND` 前注入合规 `tEXt` 随机块并重算 CRC32。
2. **JPEG**：若有非默认 EXIF 方向先用 `jpegtran` 无损转正，剥离旧 APP1/COM 等（保留 JFIF、ICC、Adobe APP14），在 `SOS` 前插入合规 `COM`（`0xFFFE`）段，图像码流原样保留。
3. **WebP**：保留原始 `VP8 `/`VP8L`/`ALPH`/`ICCP` 码流，清除旧 `EXIF`/`XMP `，按规范封装 `VP8X` + 极简随机 `XMP ` 块并重算 RIFF 长度与对齐。

## 依赖安装（macOS Homebrew）

```bash
brew install pngquant oxipng mozjpeg webp
```
未安装这些原生二进制时工具仍可正常运行，会自动回退到 Python Pillow。
