# SDR2HDR Desktop

一个面向 Windows 的离线视频转换工具：支持将普通 **SDR 视频** 和 **杜比视界（Dolby Vision Profile 5 / 7 / 8.1 / 8.4）** 转换为标准 **HDR10**，支持 NVIDIA / Intel / AMD / Vulkan 全显存零拷贝显卡硬件加速与 CPU 自动回退，提供五档画面编码（含「接近原片大小」与自动逐帧校验的画面无损）、可选曲线微调滑块、外置 **NVIDIA RTX AI HDR** 插件管线与双声道虚拟环绕。

![SDR2HDR Desktop 界面](assets/app.png)

**v1.8.0** 新增「自适应高光」。在「自定义试转」勾选「左右对比」，可以在同一个 HDR10 片段里查看原片参考和转换效果。[下载 Windows 版](https://github.com/helo060228/sdr2hdr-desktop/releases/latest) · [版本说明](docs/release-notes.md)

## 功能

- **SDR 转 HDR10** 支持四种内置风格和一个可选外置引擎，输出 HEVC Main 10、PQ / BT.2020 的 MP4 或 MKV。
  - **影院均衡高光（默认）** 使用 Gamma 2.2、235 nit 漫反射基准和 1000 nit 峰值。
  - **自适应高光** 参考每帧与局部亮度，抑制暖色肤色和大面积亮色的过强反差，适合检查脸颊色块、云层和夜景灯光。
  - **柔和暗室保护（450 nit）**：沿用 `BT.1886 (Gamma 2.4)`、`190 nits` 漫反射基准与 `450 nits` 峰值（`MaxCLL/MaxFALL = 450/0`），适合全黑暗室参考观影；
  - **高对比风格（原版·动漫）**：保留 v1.4 及以前的对数高对比曲线（`UV × 0.56`，暗部更沉、亮部更艳丽）；
  - **NVIDIA RTX AI HDR（外置引擎，可选）**：自动探测本地 `bin` 目录中的 `RTXVideoProcessor.exe` 与 NVIDIA 官方 `nvngx_truehdr.dll`，支持通过 RTX Tensor Core 执行逐帧 AI 反色调映射，提供官方 4 参数滑块（峰值亮度 `400–1500 nit` / 中灰 `10–50` / 对比度 `0–200` / 饱和度 `0–200`）并自动封包所选音轨、字幕与标准 HDR10 静态元数据（受 NVIDIA SDK 许可协议限制，两个文件需由用户按内置配置指引自行放入 `bin` 目录）；
  - **曲线微调 / 高级** 可分别开启轻度降噪和去色带。影院均衡、自适应和柔和暗室支持调节 Gamma、基准亮度和峰值。
- **杜比视界（DV）转 HDR10**：自动识别 Profile 5 / 7 / 8.1 / 8.4——
  - **Profile 8.1 / Profile 7（含 HDR10 兼容层）**：秒级无损直剥（不重编码，保留原生 10-bit HDR10 基础层并剥离 RPU／增强层，零画质损失，并兼容未标注容器矩阵的蓝光 Remux）；
  - **Profile 5（IPTPQc2，普通屏幕偏绿偏紫）与 Profile 8.4（HLG 杜比视界）**：通过 **Vulkan 硬解 + `libplacebo`** 进行杜比视界色彩还原，再由显卡硬编或 CPU 导出标准 HDR10。
- **全平台满速硬件加速 + Vulkan 全显存零拷贝（实验）**：
  - 默认解除旧版 4 线程限速，全线程解码配合轻量化 `libplacebo`（无缩放时双线性采样、关闭冗余抖动）与 `NVIDIA NVENC` / `Intel QSV`（快速档免 `ExtBRC`）/ `AMD AMF` 释放显卡满速吞吐；需要边转码边玩游戏或前台办公时，可在高级面板勾选 **后台低占用模式（限 ≤4 线程）**（命令行：`--background`）。
  - 新增 **Vulkan 全显存零拷贝 (`hevc_vulkan`，实验)** 编码器选项：`Vulkan Video 硬解 → libplacebo 显存着色器 → hevc_vulkan` 全程驻留显存免 PCIe 回读，并自动经 `hevc_metadata` 写入完整 HDR10 信号标记。
- 保持原尺寸和帧率，或选择短边 1440 / 2160 的输出尺寸。
- 编码方式包括极速轻量、标准画质、精细画质、接近原片大小（有损）和画面无损。目标体积由视频时长、原文件大小及所选音轨和字幕估算。
- 无损档自动比较编码前后每一帧的像素摘要，全部一致才保存最终文件；MKV 片段试转按视频轨真实时间戳精确校验并裁剪跨边界的直拷音轨与字幕。
- **同封装默认导出（MKV→MKV / MP4→MP4）、音轨勾选与内嵌字幕保留**：导入 `.mkv` 默认导 `.mkv`、导入 `.mp4` 默认导 `.mp4`；支持像 DVDFab 一样逐条勾选保留／丢弃音轨与内嵌字幕（完整保留语言和标题标签）。选“原声（保留）”时，MKV 可无损直拷 `TrueHD / DTS-HD / EAC3 Atmos / PCM` 与 `SRT / ASS / 蓝光 PGS` 字幕，MP4 可直拷 `AAC / AC3 / EAC3 / DTS / FLAC / ALAC / Opus` 多声道并转封装文本字幕，遇到 MP4 不兼容轨道时会在转换前弹窗提醒一键改存 MKV。仍可选双声道虚拟环绕，或只给已有 HDR10 视频加音效。
- **批量任务列表（支持原生拖放多文件／文件夹）+ 暂停／继续 + 自定义试转片段 + 完成后自动关机／待机**：
  - **任务列表 & 原生拖放**：选好参数后既可直接点击 **导出完整 HDR** 立刻转换，也可直接将 **多个视频文件（如 60 集电视剧）或整个剧集文件夹** 拖进窗口，软件自动按 **集数自然排序**（`第1集, 第2集, ..., 第10集`）、过滤非视频文件并防重名加入队列（也可点击 **加入任务列表** 或 **批量添加视频…**），随后点 **开始队列** 依次顺序执行，支持上移／下移／移除／清理已完成；
  - **自定义试转** 支持从任意位置抽检。在内置 SDR 风格的有损试转中可勾选左右对比，左侧按 240 nit 白位显示原片参考，右侧显示处理结果。
  - **暂停 / 继续** 可在转码期间暂停进程并冻结用时与预计剩余时间。
  - **完成后动作**：支持勾选 **完成后自动关机** 或 **完成后进入待机（睡眠）**，全片或队列顺利完成后弹出 **60 秒安全倒计时确认框**（可随时取消），长时间挂机无需值守；
  - **无留白等比例全屏适配**：最大化或按 `F11` 全屏时，所有字体、按钮、输入框、进度条与任务列表按窗口尺寸等比例平滑放大并铺满整屏，告别四周空白与多余滚动条。
- 支持 **停止并保留已转片段**（优雅封包为可正常播放的 `*_已转片段`；在无损档 99% 逐帧校验阶段点击也可立即跳过耗时校验并保留完整无损文件）、彻底取消任务、导出检查和转换记录；实时展示进度百分比、速率倍率、已用时间与预计剩余时间（ETA）。
- 离线运行，不自动上传视频，保留原文件。

## 开始使用

1. 在仓库的 **Releases** 页面下载 Windows 压缩包，解压后运行 `SDR2HDR.exe`。
2. 准备包含 `zscale`、`libx265`、`lut1d`、`lut3d`、`dovi_rpu`、`libplacebo` 等组件的较新完整 FFmpeg（若使用显卡硬编并写入 HDR10 静态元数据，需 FFmpeg 支持 `-mastering_display` / `-content_light` 及对应 `hevc_nvenc` / `hevc_qsv` / `hevc_amf`）。将其加入 `PATH`，或把 `ffmpeg.exe`、`ffprobe.exe` 放入程序旁的 `bin` 文件夹。
3. 选择 SDR 或杜比视界视频、导出位置、HDR 风格（默认“影院均衡高光（推荐电影·1000 nit）”）、编码器（默认“自动（优先显卡加速）”）、转换方式和音效，先点击 **自定义试转…** 从正片中段抽检效果。
4. 点击 **导出完整 HDR** 立刻转换，或点击 **加入任务列表** 排队后点 **开始队列** 批量执行；长时间任务可按需设置 **完成后自动关机／待机**。

Windows 程序包已包含 Python 运行环境，无需另装 Python；FFmpeg 需要单独准备。

[完整使用指南](docs/usage.md) · [算法与输出规格](docs/algorithm.md) · [更新记录](CHANGELOG.md)

## 转换原理

内置风格共享 10-bit PQ / BT.2020 输出。MaxCLL 表示目标亮度上限，MaxFALL 在没有测量时标为 0（未知）。

1. **影院均衡高光（balanced）** 以 235 nit 为基准，在相对线性亮度超过 0.58 后逐步扩展到 1000 nit。
2. **柔和暗室保护（`natural`，450 nit）**：采用 `BT.1886 (Gamma 2.4)` 线性光 BT.709→BT.2020 等色度映射，漫反射基准 `190 nits`（拐点 `Y = 0.62` 以上平滑抬升至 `450 nits` 峰值，`MaxCLL = 450 / MaxFALL = 0`），观感更柔和，适合全黑暗室。
3. **高对比风格（`vivid`，原版）**：在非线性浮点 RGB 中施加 `U/V × 0.56` 色差增益与逐通道固定对数曲线 `q = 0.65 × ln(1 + 5 × max(x, 0)) / ln(6)`（上限 1000 尼特，中性白约 390.5 尼特），适合动漫与偏暗的高对比风格化呈现。
4. **自适应高光（adaptive）** 结合每帧的平均亮度和模糊后的局部亮度，在两条曲线间连续混合。较暗背景上的点状亮光有更大的增强幅度，暖色保护由颜色估算。该模式支持 GPU 着色器和 CPU 3D LUT，亮度分析和混合需要 CPU 参与。


无论哪种风格，都不会凭空恢复原 SDR 片源已经剪裁或丢失的高光细节。

## 五档编码与硬件加速

程序默认自动选择已通过自检的显卡硬件编码器（自动优先级：`NVIDIA NVENC` > `Intel QSV` > `AMD AMF` > `CPU x265`；也可手动切换实验性的 **Vulkan 全显存零拷贝 `hevc_vulkan`**），统一采用 4 秒关键帧间隔（`-g fps×4`）兼顾压缩率与拖动／平台兼容，各档码率已针对 10-bit HDR10 完成均衡校准：

- **极速轻量（小体积）**：CPU `x265 ultrafast / CRF 24`；NVENC `p2 / VBR CQ 28`；QSV `veryfast / ICQ 26`（不启用 `ExtBRC/MBBRC`，最大化 4K 编码吞吐）；AMF `speed / CQP 28`；Vulkan `QP 28`（4K25 常见片源码率约 `7～8 Mbps`，适合 60 集剧集批量快转）。
- **标准画质**：CPU `x265 fast / CRF 21`；NVENC `p4 / VBR CQ 25`；QSV `faster / ICQ 23`（支持时自动开启 `extbrc/mbbrc`）；AMF `balanced / CQP 25`；Vulkan `QP 25`（兼顾速度与 ~`10～11 Mbps` 扎实画质）。
- **精细画质**：CPU `x265 medium / CRF 18`；NVENC 默认高速单遍 `p6 / VBR CQ 22 / spatial-aq`（勾选“NVENC 双遍分析”或传 `--multipass` 时启用 `p7 + multipass qres`）；QSV `slow / ICQ 20`（支持时自动开启 `extbrc/mbbrc`）；AMF `quality / CQP 22`；Vulkan `QP 22`。
- **可选码控微调（展开「▸ 曲线微调 / 高级」面板）**：上述三档均支持按需切换 **自定义质量值（CQ / ICQ / CQP / CRF：`14–34`）** 或 **自定义目标码率（Mbps，内置 `6M / 7.5M / 10M / 15M` 快捷预设）**，命令行对应 `--cq` 与 `--bitrate`。
- **接近原片大小（有损）**：依据原片体积、试转时长占比与保留音轨／字幕大小自动分配视频目标码率（VBR/ABR），支持 CPU 与全部显卡硬编（含 Vulkan 与 RTX AI HDR），完成后在界面和 `.hdr.json` 中汇报目标与实际体积占比。
- **画面无损编码**：CPU 使用 `x265 lossless=1`；经自检支持的 NVIDIA NVENC 使用 `-tune lossless`；QSV、AMF 与 Vulkan 不支持 10-bit HEVC 无损，在“自动”模式下会自动切换为 CPU (`x265`)。无损档默认在导出后自动逐帧核对像素摘要（体积通常为原片 5～15 倍，校验阶段可点击“停止并保留”跳过校验并保留完整文件）。

四档采用相同的 HDR 像素处理规则。显卡硬编可显著缩短 2K / 4K 编码耗时；CPU `libx265` 在同体积下通常具有更高的压缩效率。无损档的文件可能明显大于原片，校验也需要更多时间。

**无损的范围是：HDR 处理后、进入编码器前的 10-bit YUV 4:2:0 画面，与导出视频解码后的画面逐帧一致。**它不表示 SDR 到 HDR 的全部处理可逆，也不保证音频无损。

## 播放与投稿

- 在支持 HDR 的屏幕和播放器中观看，按设备要求开启系统 HDR。
- 输出文件适合用作 HDR 视频素材；平台接收、转码和最终 HDR 档位需要实际投稿验证。
- 视频平台可能再次有损压缩，因此不能保证站内播放版本无损。
- HEVC 无损文件可能超出部分硬件解码器的支持范围，需要软件解码。
- 虚拟环绕通过声场扩展、短延迟和限幅处理双声道声音，输出仍是双声道 AAC。

## 源码运行

推荐使用 Python 3.13，最低 Python 版本为 3.10。运行时仅使用 Python 标准库；转换依赖外部 FFmpeg。

```powershell
python source/app.py
python source/hdr_core.py --list-encoders
python source/hdr_core.py --list-gpu-filter
python source/hdr_core.py --list-dv-tools
python source/hdr_core.py --list-rtx-hdr
python source/hdr_core.py "input.mp4" "compare.mp4" --style adaptive --start 5 --duration 10 --compare-preview
python source/hdr_core.py "input.mp4" "adaptive.mp4" --style adaptive --denoise --deband
python source/hdr_core.py "input.mp4" "output_HDR.mp4" --style balanced --encoder auto --quality standard
python source/hdr_core.py "input.mp4" "output_HDR_1200.mp4" --style balanced --gamma 2.15 --base-nits 250 --peak-nits 1200
python source/hdr_core.py "input.mp4" "output_HDR_sized.mkv" --quality source-size --encoder auto
python source/hdr_core.py "input.mp4" "output_HDR_7p5m.mkv" --quality fast --bitrate 7.5 --encoder auto
python source/hdr_core.py "input.mp4" "output_HDR_cq27.mp4" --quality standard --cq 27 --encoder auto
python source/hdr_core.py "input.mp4" "output_HDR_vulkan.mp4" --encoder vulkan --quality fast
python source/hdr_core.py "input.mp4" "output_HDR_rtx.mkv" --style rtx_hdr --rtx-max-luminance 1000 --quality standard
python source/hdr_core.py "input.mp4" "output_HDR_bg.mp4" --background --quality standard
python source/hdr_core.py "dolby_vision.mkv" "output_HDR10.mp4" --dv-mode auto
python source/hdr_core.py "input.mp4" "output_HDR_cpu.mp4" --encoder cpu --quality fine
python source/hdr_core.py "input.mp4" "output_lossless.mp4" --quality lossless
python source/hdr_core.py "input.mp4" "output_HDR_surround.mp4" --audio-effect surround
```

## 测试与构建

```powershell
python -m unittest discover -s source -p "test_*.py" -v
python -m pip install -r requirements-build.txt
python scripts/build_release.py
```

构建脚本会先运行集成测试，再生成 Windows 程序包及 SHA-256 校验文件。运行测试需要完整 FFmpeg；构建需要 Windows 和 PyInstaller。

## 许可证

项目代码采用 [MIT License](LICENSE)。Python、Tcl/Tk、PyInstaller 及外部音视频组件适用各自许可证，详见 [第三方说明](THIRD_PARTY_NOTICES.md)。
