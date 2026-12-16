# 算法与输出规格

## 处理流程

提供四种内置 SDR 风格与可选 RTX 外置引擎。着色可由 Vulkan / libplacebo 或 CPU 的 zscale 与 LUT 管线完成。

- **影院均衡高光（`balanced`，1000 nit，默认）**：解析输入颜色信息 → `Gamma 2.2`（可微调 `2.00–2.50`）线性解码 → `BT.709→BT.2020` 线性色域变换 → 零凹陷通透暗部与 1000 nit（可微调 `400–1500 nit`）高光余量曲线 → PQ / BT.2020 → 10-bit YUV 4:2:0 → HEVC / MP4·MKV（默认 `MaxCLL = 1000 / MaxFALL = 0`，微调后自动联动更新）。
- **柔和暗室保护（`natural`，450 nit）**：解析输入颜色信息 → `BT.1886`（可微调 `2.00–2.50`）线性解码 → `BT.709→BT.2020` 线性色域变换 → 保守等色度高光保护曲线（默认峰值 `450 nits`，可微调）→ PQ / BT.2020 → 10-bit YUV 4:2:0 → HEVC / MP4·MKV（默认 `MaxCLL = 450 / MaxFALL = 0`）。
- **高对比风格（`vivid`，原版）**：解析输入颜色信息 → 浮点非线性 RGB → 色差增益（`U/V × 0.56`）→ 65,536 点一维对数曲线 / 等价着色器 → PQ / BT.2020 → 10-bit YUV 4:2:0 → HEVC / MP4·MKV（`MaxCLL = 1000 / MaxFALL = 0`）。
- **NVIDIA RTX AI HDR（`rtx_hdr`，可选外置引擎）**：通过外部 `RTXVideoProcessor.exe` + NVIDIA 官方 `nvngx_truehdr.dll` 在 RTX Tensor Core 上执行神经反色调映射，输出 10-bit HEVC 后由 FFmpeg 流复制封包多音轨、字幕与标准 HDR10 VUI / `Mastering display` / `MaxCLL` 元数据。

### 自适应高光（adaptive）

每帧先用面积平均缩小到 64×36，计算全画面平均亮度和高斯模糊后的局部亮度。对局部亮区扩展边界并平滑，可减少深色背景上大块白色边缘的亮圈。局部亮度和全帧均值分别占 70% 和 30%。在 8 位亮度 45 到 215 之间使用平滑权重过渡，场景切换时独立处理新帧。

自适应曲线在线性亮度 Y 上增加 `0.12 × 基准亮度 × Y × (1−Y) × (Y−0.22)` 的调整，在 0、0.22 和 1 处调整量为零。默认拐点为 0.58，拐点以上的归一化亮度 t 使用 t³(4−3t) 平滑过渡。暖色权重由连续的 RGB 通道差估计，也可能影响肤色以外的暖色物体。

通过自检后，一个 libplacebo 滤镜在 GPU 上先按区域采样到 320×180，再生成 64×36 亮度引导图。着色器共用线性化、色域转换与肤色权重，分别对两条曲线限峰和 PQ 编码，然后按引导图混合。GPU 计算避免了两幅全分辨率 HDR 画面回读。CPU 和无损模式保留两张 49³ LUT，兼容模式使用两路着色器和 CPU 混合。采样、滤波与量化顺序不同会造成小幅像素差异。

可选 hqdn3d 和 deband 在 SDR 映射前执行。左右对比从处理前的原片分支，以 Gamma 2.2 和 240 nit 白位转换为 PQ，再与右侧结果同步拼接。内置 SDR 风格使用目标峰值作为 MaxCLL，未测量的 MaxFALL 填 0。外置 RTX 的 MKV 合并在缺少引擎 SEI 时使用峰值作为保守上限，具体值见报告。

## 颜色与亮度

### 输入解析

读取输入视频的颜色矩阵、传递函数、原色和量化范围，按输入信息显式完成 YUV / RGB 转换。当前接受逐行扫描 BT.709 / BT.601 SDR；缺失颜色标记时会使用推定值并记录在 `.hdr.json` 转换计划中。

### 风格一：影院均衡高光（`balanced`，默认，推荐电影·1000 nit）

兼顾纯黑不泛灰、通透暗部细节、自然中间调亮度、清晰云层／雪地亮部层次、肤色不发白过曝与 1000 nits 极亮高光冲击力：

1. **线性解码与色域矩阵**：按 **Gamma 2.2**（贴合 PC 与客厅 SDR 观感，避免全屏 HDR 分区控光压黑暗部细节）解码至相对线性光并使用对应原色矩阵变换到线性 BT.2020 `(R_2020, G_2020, B_2020)`，保持零色度偏移。
2. **零凹陷单调 1000 nit 高光曲线**：按 BT.2020 相对亮度 `Y = 0.2627·R_2020 + 0.6780·G_2020 + 0.0593·B_2020` 计算目标尼特亮度（漫反射基准 `235 nits`、拐点 `Y_k = 0.58`、指数 `2.5`、峰值 `1000 nits`，一阶导数全程连续且无高亮对比度凹陷）：
   ```text
   L(Y) = 235 · Y                                       ,  0 ≤ Y ≤ 0.58
   L(Y) = 235 · Y + 765 · ((Y - 0.58) / 0.42)^2.5       ,  0.58 < Y ≤ 1.0
   ```
   对三通道施加同一亮度增益，当最高通道超过峰值时按比例限幅。高光段也可能放大原片中的压缩纹理。
3. **执行路径与元数据**：GPU 路径由 `//!HOOK MAIN` GLSL 着色器直接解析计算；CPU / 无损路径烘焙为缓存的 `49³` `.cube` 3D LUT 并经 `lut3d=interp=tetrahedral` 与 `spline36 + error_diffusion` 输出有限范围 `yuv420p10le`，写入 **`MaxCLL = 1000 / MaxFALL = 0`**。

### 风格二：柔和暗室保护（`natural`，450 nit）

为全黑暗室观影提供更保守的高光保护，漫反射基准 `190 nits`，拐点 `Y_k = 0.62`：

1. **输入标准化与线性解码**：按 **BT.1886（Gamma 2.4）** 解码至线性光并映射至 BT.2020 `(R_2020, G_2020, B_2020)`：
   ```text
   R_lin, G_lin, B_lin = clamp(R, 0, 1)^2.4, clamp(G, 0, 1)^2.4, clamp(B, 0, 1)^2.4
   ```
2. **等色度亮度高光保护曲线**：按 BT.2020 相对亮度 `Y` 计算目标尼特亮度（峰值上限 `450 nits`）：
   ```text
   L(Y) = 190 · Y                                       ,  0 ≤ Y ≤ 0.62
   L(Y) = 190 · Y + 260 · ((Y - 0.62) / 0.38)^2         ,  0.62 < Y ≤ 1.0
   ```
3. **执行路径与元数据**：CPU / 无损路径采用 `49³` 四面体 `lut3d` 与 `spline36 + error_diffusion`；GPU 路径由 `//!HOOK MAIN` 着色器直接计算。写入 **`MaxCLL = 450 / MaxFALL = 0`**。

### 风格三：高对比风格（`vivid`，原版，适合动漫与暗景）

保留 v1.4 及以前版本的非线性风格化管线：

- **色差增益**：在非线性浮点 RGB 中对居中 U/V 色差应用增益 `0.56`（合并为 3×3 `colorchannelmixer` 浮点矩阵）。
- **固定对数曲线**：每个通道使用 65,536 点一维曲线线性插值：
  ```text
  q(x) = 0.65 × ln(1 + 5 × max(x, 0)) / ln(6)
  ```
  上限截断在 1000 尼特对应 PQ 码值；中性白 `x = 1` 得到 `q = 0.65`（约 390.5 尼特）。
- **输出与元数据** 使用 BT.2020 / PQ 及有限范围 yuv420p10le，MaxCLL 为 1000，MaxFALL 为 0。

## 杜比视界（DV）转 HDR10

工具自动识别杜比视界 Profile，并区分两种处理路径：

### 1. 无损直剥（Profile 8.1 / Profile 7）

- 当底层轨道为 HEVC 10-bit `yuv420p10le`、PQ（`smpte2084`）、BT.2020 原色（`bt2020nc` 或部分蓝光 Remux 缺失的未标注矩阵）且保持原尺寸时启用。
- Profile 8.1 采用 `-c:v copy -bsf:v dovi_rpu=strip=1 -tag:v hvc1`；Profile 7（含单轨 EL NAL 63 与双轨蓝光 Remux）采用 `-c:v copy -bsf:v dovi_split=mode=bl,dovi_rpu=strip=1 -tag:v hvc1`（旧版 FFmpeg 回退 `filter_units=remove_types=63,dovi_rpu=strip=1`）。
- 导出校验强制确认输出容器与首帧均无任何残留的 `DOVI` / `Dolby Vision` 元数据或 `dvhe` / `dvh1` 标签；对于原片基础层未携带 `MaxCLL/MaxFALL` 或矩阵标记的蓝光片源不作误报拦截。

### 2. 色彩还原重编码（Profile 5 / Profile 8.4 及其他无 HDR10 兼容层 DV）

- 通过 `libplacebo` 执行杜比视界 RPU 重塑与色彩空间映射（有损模式支持 Vulkan 硬解 `-hwaccel vulkan -hwaccel_output_format vulkan` 零拷贝直入 `libplacebo`，实测与 CPU 软解逐像素一致）：
  `libplacebo=w=<W>:h=<H>:format=<pix_fmt>:colorspace=bt2020nc:color_primaries=bt2020:color_trc=smpte2084:range=tv:apply_dolbyvision=true:peak_detect=false:tonemapping=clip:gamut_mode=clip:dithering=ordered_fixed,setsar=1`
- 禁用动态峰值检测（`peak_detect=false`）并采用 `tonemapping=clip:gamut_mode=clip`，在保持原始 HDR 动态范围的同时避免逐帧亮度呼吸效应。
- 显卡有损编码直接让 `libplacebo` 输出 `p010le` 以减少 CPU 格式转换瓶颈；CPU 编码与无损档使用确定性的 `yuv420p10le` 输出并通过逐帧 SHA-256 校验。
- 静态 HDR10 元数据优先参考首帧 RPU 的 `source_max_pq`（映射到 1000～4000 尼特），并在编码输出端附加 `-bsf:v dovi_rpu=strip=1` 避免残留杜比视界头信息。

## 编码策略

支持 libx265、NVIDIA NVENC、Intel QSV、AMD AMF 和实验性 Vulkan 编码。自动选择顺序为 nvenc > qsv > amf > cpu。

### CPU 软件编码（`libx265`）

- 极速轻量：`ultrafast`，CRF 24。
- 标准：`fast`，CRF 21。
- 精细：`medium`，CRF 18。
- 可选覆盖：`--cq`（14–34）覆盖 CRF；`--bitrate`（Mbps）覆盖为 ABR 目标码率（保留当前档位预设）。
- 接近原片大小（有损）：`medium`，ABR 目标码率（`-b:v / -maxrate:v / -bufsize:v`），按原文件大小、所选轨道体积估算与 1% 封装余量动态计算。
- 画面无损：`lossless=1`（`fast` 预设），不传 CRF 参数。
- 关键帧间隔统一为 `4 秒`（`-g round(fps * 4)`），HDR10 颜色标记与静态元数据通过 `-x265-params` 写入码流。

### 显卡硬件编码（10-bit Main 10 / `p010le` / Vulkan `p010`）

- **NVIDIA NVENC（`hevc_nvenc`）**：极速轻量 `p2 / VBR CQ 28`；标准 `p4 / VBR CQ 25`；精细默认单遍 `p6 / VBR CQ 22 / spatial-aq`（启用 `--multipass` 时切换 `p7 / multipass qres`）；接近原片大小 `p6 / VBR 目标码率`；画面无损 `-preset p4 -tune lossless`（若本地显卡自检通过）。
- **Intel QSV（`hevc_qsv`）**：极速轻量 `veryfast / ICQ 26`（不启用 `ExtBRC/MBBRC`，最大化 4K 编码吞吐）；标准 `faster / ICQ 23`、精细 `slow / ICQ 20`、接近原片大小 `slow / VBR 目标码率` 在运行时自检通过时自动启用 `-extbrc 1`（标准/精细同时开启 `-mbbrc 1 -adaptive_i 1 -adaptive_b 1`；不支持无损档，旧驱动自动回退纯 ICQ）。
- **AMD AMF（`hevc_amf`）**：启用 `-bitdepth 10`，极速轻量 `speed / CQP 28`；标准 `balanced / CQP 25`；精细 `quality / CQP 22`；接近原片大小 `quality / vbr_peak`（不支持无损档）。
- **Vulkan 编码** 在支持的片源上可走显存直连。报告中 `plan.adaptive_gpu` 记录自适应亮度分析与混合是否在 GPU 完成，`plan.vulkan_zero_copy` 记录是否启用了从硬解到 Vulkan 编码的显存直连。
- 上述硬件编码器在有损三档均支持通过 `--cq`（14–34）覆盖 CQ/ICQ/CQP/QP 或通过 `--bitrate`（Mbps）覆盖为目标 VBR 码率（保留当前档位的速度预设）。

### 滤镜衔接、GPU 色彩加速与元数据传播

- **自动路径**（`--gpu-filter auto`）优先使用通过自检的 Vulkan / libplacebo 滤镜，输入或设备不支持时回退到 CPU 滤镜。自适应 GPU 自检会比较暗背景小白点和全白画面中心的 PQ 码值。勾选「后台低占用模式」（`--background`）可限制 CPU 解码与滤镜线程数。
- `--gpu-filter simd` 启用多线程 zscale、LUT、ordered 抖动和 p010le 输出，交由显卡编码。非 Vulkan 编码器在符合条件的 HEVC / AV1 上可使用 Vulkan 硬解，H.264 使用 CPU 解码。选择 Vulkan 编码时，符合条件的 H.264 / HEVC / AV1 可以全程驻留显存。左右对比、降噪、去色带、画面旋转或需要 CPU 混合时会改用软件解码。
- **精确参考浮点路径（CPU 编码 / 画面无损 / `--gpu-filter off`）**：使用 `zscale`（`spline36 + error_diffusion`）+ LUT 输出确定性 `yuv420p10le`（硬件无损档追加 `,format=p010le`），保证逐帧 SHA-256 校验 100% 确定一致。
- 硬件编码通过输入流选项 `-mastering_display:<stream>` 与 `-content_light:<stream>` 传入 HDR10 静态元数据（放在 `-i` 之前），并配合输出 VUI 标记（`bt2020` / `smpte2084` / `bt2020nc` / `tv`）和 `hvc1` 标签（MKV 省略 `hvc1`）。
- 硬件编码限用于 `160×128` 至 `8192×8192` 的输出分辨率；超出范围或显卡不支持无损时，“自动”模式会回退到 `libx265`。

前三档根据画质目标分配码率，输出大小取决于内容复杂度。无损档保留进入编码器的 10-bit 4:2:0 像素，可能产生很大的码率。

无损校验重新计算滤镜输出，再解码生成文件，对全片逐帧比较字节数和 SHA-256 摘要。它只验证编码阶段，不声称颜色映射、重采样和量化过程可逆。

## 双声道空间效果

空间效果组合使用：

- 声道差分增强，系数 `1.35`。
- `12 ms` 交叉延迟，配合较小的反馈与交叉混合。
- 增益调整与峰值限幅，避免处理产生的过载。
- 输出 48 kHz 双声道 AAC。

这是双声道声场处理，不包含 HRTF 个性化建模、离散多声道编码或物体音频元数据。

## 边界

原片已经剪裁或压缩丢失的内容不会被恢复。增加输出位深不等于增加原始拍摄信息。显示端与平台后续处理也不属于本工具的像素校验范围。

参考：[ITU-R BT.2100](https://www.itu.int/rec/R-REC-BT.2100)、[FFmpeg 滤镜文档](https://ffmpeg.org/ffmpeg-filters.html)、[x265 编码说明](https://x265.readthedocs.io/en/stable/cli.html)。
