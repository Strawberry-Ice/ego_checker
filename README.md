# 数采分析工具

自有说明文档使用 UTF-8（无 BOM）及 LF 换行，录制原始文件保留实际编码与原始字节。

## 仓库位置与共享构建环境

`ego_checker` 是独立的数据分析工具仓库。Linux 程序为 `EGOChecker`，Windows 为 `EGOChecker.exe`，
交付目录固定为 `EGOChecker`，版本信息仍读取 `config/version.toml`。Ubuntu 上 Windows 构建默认使用经过工作区核验的
`ego_sdk/windows_env` 实体。
工作区内源码位于 `toolbox_test/ego_checker`，共享环境定位会逐级核验祖先工作区，
从其他当前目录调用入口也使用同一环境。
独立检出请设置非空绝对路径 `WINDOWS_BUILD_VM_DIR`；环境、凭据、磁盘和分析输出均不提交。
仅核对路径/环境可执行 `python3 tools/windows/env_paths.py --project-root . --check`，不会启动 VM。

面向相机、深度、音频、IMU和夹爪等采集数据的质量分析工具。支持检查多路同步、丢帧、
帧间隔、音频包完整性及音视频时长，仅输出**自包含 HTML 测试报告**，并提供 PySide6 图形界面。
常规分析不生成结果CSV或数据与证据文件夹；有跨段数据时边界结果合并到同一报告。

数据模型支持可变相机数和 Part 分组；同步、丢帧、帧截取及 SEI 按当前配置和输入结构执行。

V0.1.9 起 GUI 左侧新增「导出」「记录」页，并提供定时分析入口：
- **日志导出**：识别 EGOViewer 根目录，收集本机 app/SDK 日志；经 Orbbec SDK 实时拉取设备固件日志；经 adb 拉取 Android 手机日志；支持 BLE 配网、增量导出、zip 打包、缺失文件清单、分类文件计数、时间段放宽重试和完成后打开所在文件夹。原始日志只读。
- **定时分析**：每天/仅一次，多数据目录顺序执行，支持补跑、单实例锁和独立时间戳输出目录。
- **会话记录**：登记每次完成/停止分析的目录、统计、Part 明细与报告路径，支持筛选、回看、重跑、备注和删除。
- 左侧导航默认顺序为「导出 / 分析 / 结果 / 日志 / 记录」，可按住导航项拖动调整；定时分析入口位于「分析」页「分析配置」卡片底部，日志导出和会话记录页不显示。
- 运行数据写入工具目录 `data/`（源码为仓库根，冻结程序为 exe 同级）；不写入录制源目录。

交付版操作与产品兼容说明见 [使用说明.md](docs/guides/使用说明.md)。

源码包位于 `src/ego_checker`。直接运行 `python main.py --cli --help` 或 `./run.sh`；
从其他工作目录使用绝对路径调用 `main.py` 也会定位同一源码包。需要使用
`python -m ego_checker` 或 `ego-checker` 时，先按环境约束安装本仓库；Linux 可用
`.venv/bin/python -m pip install --no-deps -e .`，Windows 须先安装
`requirements/windows.txt`，再用对应解释器执行 `-m pip install --no-deps -e .`。
运行依赖见 `requirements/runtime.txt`，构建额外依赖见 `requirements/build.txt`；独立光流诊断
使用 `requirements/diagnostics.txt`，入口为 `tools/diagnostics/analyze_video_imu_sync.py`。
源码检查、安装包验证及 Linux／Windows 原生运行分别验收。

设计与问题文档见[文档总索引](docs/index.md)。当前目录整理设计见
[仓库代码与文档重构方案](docs/designs/architecture/仓库代码与文档重构方案.md)。

---

## 1. 功能与判定口径

| # | 检查项 | 判定规则 | 阈值 |
|---|--------|----------|------|
| 1 | 读取 CSV | 识别文件名含 `camera` / `imu` 的 CSV 并读取时间戳 | — |
| 2 | 相机帧数对齐 | 普通产品：全部相机帧数相等且首/尾行差值 `< 1ms`；D3B：鱼眼三目与 Depth/Depth RGB 分列、分组判定 | 鱼眼 1ms；Depth 5ms |
| 3 | interval 帧间隔 | 每帧间隔与基准 `expected=1/帧率` 的差值 `< 10ms` 判正常 | 10ms |
| 4 | 同行时间戳对齐 | 同行（同帧）相机时间戳最大差值 `< 10ms` 判正常 | 10ms |
| 5 | 相机时间戳同步 | 普通产品每目相机为基准找最近邻；D3B以depth和depth_rgb分别为基准指向其余4目，并独立检查鱼眼三目内部同步 | 深度基准比较 5ms；鱼眼 1ms |
| 6 | IMU 时间戳同步 | 每目相机为基准匹配 IMU；**按 max 峰值分档**（max < 阈值 → PASS） | 1ms |
| 7 | RGB 丢帧 | 帧间隔 `> 1.5 × 帧间隔基准` 计丢帧；**按 max 峰值分档** | 1.5×基准 |
| 8 | IMU 丢帧/倒退 | 按原始记录顺序检查：正向间隔超周期计丢帧，负间隔判时间戳倒退；异常详情显示类型 | 1.5×周期 |

**可选功能**（GUI 中勾选）：
- 不同步帧视频图片截取（默认不勾选）：用 ffmpeg 截取相机同步检查中超阈的帧图片；
  组数留空（显示 `ALL`）时截取全部，填写正整数时最多截取指定组数。
- 同步帧视频图片截取（默认不勾选）：覆盖前/中/后，截取 10 组不同帧图片。
- 截取帧 Part 数默认 `ALL`；填写整数时始终包含首尾 Part，中间名额优先随机选择
  存在不同步的 Part，再从其他 Part 随机补齐；多 Part 数据实际最少截取首尾 2 个。
- SEI 时间戳对齐：从相机视频提取 `timestamp_us=` 并保存 SEI CSV，与相机 CSV 完全匹配对齐
  （完全匹配 → PASS，错配一组 → FAIL；无 SEI 时跳过不判）。
- 用户停止运行时仍生成 HTML 部分报告；已完成 Part 保留实际结果，未完成 Part 标记为
  `ERROR`，报告顶部注明停止状态及已完成数量。

以上阈值与倍数均可在 GUI「评估参数」卡片中调整。

---

## 2. 数据格式与 Part 识别

- **输入**：一个数据路径（可含多层子文件夹）。
- **会话数据类型**：GUI选择“单设备”（默认）或“多设备”；CLI对应 `--input-mode single|multi`。
  单设备逐设备独立分析；多设备支持分层会话及同级平铺的多批录制，按录制组ID、UUID或用户目录
  边界分组。缺失分段、身份冲突明确报告，不按设备组合白名单或包名时间窗口自动配对。
- 每个 **Part（录制段）** 是一组相机 CSV（`camera_left/right/side...`）+ 可选 IMU CSV（含 `imu`）。
- 文件名含 `camera` + `left/right/side/front/back` 关键词识别角色；相机数量可变（2/3/4/更多）。
- **MCAP 支持**：目录含 `.mcap` 时自动按 MCAP 处理。普通/深度相机严格读取消息Protobuf字段1中的Google或同布局自定义Timestamp，不回退MCAP `log_time`；压缩视频字段2的`frame_id/camera_id`必须与固定topic对应。D3B RawImage独立解析字段2/3尺寸、字段5行跨度、字段6像素和字段7身份，`/camera/depth`严格对应`camera_depth`。仅H.264类型6及H.265类型39/40的SEI NAL提取`timestamp_us`并要求与字段1一致；重复或冲突SEI时间戳直接报错。JPEG/MJPEG/RawImage等格式不搜索载荷中的时间文本，使用字段1并给出“该格式无SEI”的非错误提示。RawImage原始像素暂不支持帧截图。`sensors.imu`严格读取其字段1自定义Timestamp，`foxglove.RawAudio`严格读取其字段1 Timestamp；`camera_info/imu_info`不进入采样时间轴。分析和旁路CSV逐流保存上述消息时间戳及原始顺序。JD继续使用独立自定义字段布局。
- **SEI 对齐（非 mcap）**：各项测试直接用源路径下的 CSV；SEI 对齐时，用源数据的相机 CSV 与 `sei_extracted/` 下生成的 SEI CSV 做时间戳完全匹配对比。MCAP 的逐帧字段1/SEI/差值对照写在 MCAP 所在目录的 `*_sei.csv`。
- Part 分组规则：
  - 每个含相机 CSV 的子文件夹视为一个 part；
  - 或按文件名中的 part 编号分组（`part0000_camera_left.csv`、`camera_left_part0000.csv`、`recNNN_`、`clipNNN_`、`NNNN_`）。
- CSV 时间戳列自动识别：`timestamp_us / pts_us / pts / timestamp / ts / timestamp_ms / t_us`；
  无表头匹配时取第 0 列。支持纳秒→微秒自动归一化。
- 同角色分片（`_partN`）自动合并为一路相机。

---

## 3. 使用方法

### 图形界面（推荐）
```
运行 EGOChecker.exe
```
主窗口四张卡片：
1. **① 分析条件**：数据路径 / 输出路径 / 白名单文件、可选功能勾选、评估参数、开始分析。
2. **② 分析结果**：统计摘要 + 明细表（异常行红底、白名单删除线），可打开报告 / 输出目录 / 导出 CSV。
3. **③ 运行日志**：实时日志。
4. **④ 说明**：功能与口径说明。

### 命令行
```
python main.py --cli <数据路径> [--out <输出路径>] [--wl <白名单>]
EGOChecker.exe --cli <数据路径> [--out <输出路径>]
```

### 白名单
白名单文件（每行一个 part 名，`#` 注释）中的 part 显示为删除线，不计入异常统计。

---

## 4. 输出产物

| 产物 | 内容 |
|------|------|
| `Ego同步帧测试报告.html` | 自包含单文件：评估参数、统计结果、明细表、异常详情及适用的跨段边界；已有同名文件时自动加编号 |
| `frame_dumps/…` | 帧图片截取结果（可选） |
| `sei_extracted/…` | 勾选“SEI时间戳对齐”后生成：MP4 的SEI提取结果，以及 MCAP 可用 IMU 的时间戳；MCAP 相机对照不再复制到此目录 |
| `<MCAP 原目录>/<MCAP 文件名>_<数据流>_field1.csv` | 相机与深度流分析使用的Protobuf字段1时间戳（不回退`log_time`）；行号对应同一数据流在MCAP中的消息顺序 |
| `<MCAP 原目录>/<MCAP 文件名>_<数据流>_sei.csv` | 仅相机/深度流，勾选“SEI时间戳对齐”时写出字段1/SEI/差值对照（`frame_index,timestamp_us,sei_timestamp_us,delta_us`，差值为SEI−字段1，SEI缺失行留空） |
| `<MCAP 原目录>/<MCAP 文件名>_<数据流>_<字段标识>.csv` | IMU/音频/夹爪时间戳；字段标识为实际读取来源：`field1`、`timestamp_us`（消息文本）、`log_time`（回退），多通道混用为`mixed`，已声明但无消息为`empty`；音频固定`field1` |

---

## 5. 环境与依赖

- 应用源码与包元数据保留 Python 3.8+ 声明；Ubuntu 安装与构建指南使用 Python 3.10+。本轮离线验证使用现有 Python 3.10 环境，较旧解释器未复测。
- PySide6；ffmpeg 仅帧截取 / SEI 需要，可选。
- Windows 交付包内嵌 `EgoLowBle.dll` 与 VC++ 运行库（`msvcp140.dll`、`vcruntime140.dll`、`vcruntime140_1.dll`），BLE 扫描不要求目标电脑安装 EGOViewer；`OrbbecSDK.dll` 与 `adb` 仍为外部运行依赖。
- 迁移前文档记载的历史环境为 Python 3.9.5 + PySide6 6.10.3 + ffmpeg 7.0.2，本轮未复测该组合。

```bash
pip install -r requirements/runtime.txt
# 准备构建依赖时使用 requirements/build.txt；Windows 使用 requirements/windows.txt
```

## 6. 打包

Ubuntu 统一构建入口为 `./build.sh linux`、`./build.sh windows` 或
`./build.sh all`；Windows 构建环境说明见 [Windows虚拟机构建说明.md](docs/guides/Windows虚拟机构建说明.md)。
Linux 构建生成 `install/EGOChecker/` 与 `install/EGOChecker_V<版本>_<YYYYMMDDHHmm>_<8位Git哈希>_linux_x86_64.tar.gz`；
Windows 构建生成 `install/EGOChecker/` 与 `install/EGOChecker_V<版本>_<YYYYMMDDHHmm>_<8位Git哈希>_win_x64.zip`。
交付目录只使用固定工具名，压缩包含版本、构建时间、8 位 Git 哈希及运行平台，压缩包内以 `EGOChecker/` 为唯一顶层目录。
版本统一读取 config/version.toml（当前 V0.1.9），Git 哈希来自本工具仓库，构建时间在入口冻结并传到虚拟机。Ubuntu 构建 Windows 只发布 ZIP；Ubuntu 双平台构建只展开 Linux。压缩包内为同名 EGOChecker/ 顶层目录。每次独立构建前清空本工具 build/、install/；双平台统一构建只在最外层清理一次，保留本轮两种平台产物。配置、原始数据和共享依赖位于清理范围外，清理失败停止构建；开始清理后不保证保留上次成功包。

两平台交付目录及压缩包均在程序同目录提供 `使用说明.md` 和 `功能说明.md`，
分别逐字节复制自 `docs/guides/使用说明.md`、`docs/功能说明.md`；文档缺失或复制失败则发布失败，保留上次交付。
两平台最终交付目录只保留可执行程序及上述两份用户文档。
最终交付目录及压缩包排除桌面入口、外置图标、桌面管理脚本、构建清单、计时、日志、状态和FFmpeg许可证辅助文件；
这些文件保留在内部构建或VM任务目录供校验和排错使用。
每次构建清理 `install` 下旧命名的版本目录和历史文件，保留两平台当前固定交付；
新交付通过验证后成对替换目录与压缩包，压缩失败会恢复本平台上次交付。
窗口标题、报告及清单版本读取 `config/version.toml`；缺失或非法配置仍报错。
窗口顶部在“数采分析工具”右侧显示版本及构建日期，例如`V0.1.0 20261026`，右下角状态栏只显示运行状态。
应用显示名与窗口标题共用完整标题，避免Qt/X11在末尾再次追加“— 数采分析工具”。
构建日期按北京时间在准备资源时生成，以`YYYYMMDD`写入内嵌`version.toml`的`build_date`字段，
运行时不使用当前日期替代。Linux、Windows PowerShell、独立spec和安装包共用`setup.py`的准备逻辑；
源码直接运行显示“源码运行”，不借用上次构建日期。日期缺失或非法的安装／冻结资源明确报错。

两平台的可执行文件名与应用标识统一使用 ASCII `EGOChecker`，界面显示名称仍为
“数采分析工具”，图标从程序内嵌资源读取。直接运行交付目录内的`EGOChecker`或
`EGOChecker.exe`启动GUI。源码环境的桌面入口设置见
[Ubuntu 启动说明](docs/guides/Ubuntu运行环境安装.md#4-启动及验证)。

Linux 构建流程固定以 **16 个独立进程并行执行测试模块**，模块内用例按原顺序执行，
避免共享 Qt 状态。PyInstaller 没有 `-j` 打包选项，因此不传入无效的并行参数。
Windows 保持测试模块串行执行；本机共享 VM 当前为 16 vCPU、24576 MiB（24 GiB），
不因 Linux 测试并行配置自动改变 VM 资源。

每个平台结束时输出总构建时长、测试阶段耗时和逐测试模块时长；`./build.sh all`
在两个平台结束后再次统一汇总。总时长包含准备、测试和打包，测试耗时是其中的子集，
不能重复相加；并行模块的实际墙钟耗时与各模块时长之和分别记录。
Windows 宿主总时长还包含源码传输、VM 等待和产物回收，来宾原生构建时长单独记录。
计时使用单调时钟/Stopwatch，失败也保存已执行阶段，未执行或缺失证据显示未验证，
不复用上轮数据。报告位于 `build/linux/build-timings.json`、
`build/windows/build-timings.json`；Windows 返回包也包含来宾的 `build-timings.json`。
Ubuntu 源码 GUI 经 `./run.sh` 启动后，可用终端 Ctrl+C 结束空闲窗口或分析进程；
Windows CLI 的重定向中文输出使用 UTF-8。

2026-10-14 合并保留：SEI 跨块字段只计一次，原始重复/倒退时间戳仍保留；
大量异常帧通过临时 FFmpeg 筛选文件传递，避免 Windows 命令长度限制。
相邻 IMU 参考支持 CSV 和 MCAP 连续分段，严格核对同源及时间连续性，来源写入
对应 IMU 同步单元格的“跨段样本来源”详情；不再生成独立的 IMU 跨段参考列。
缺段、身份不符和真实缺样仍按原判据报告。
输入枚举排除 `*_packets.csv` 和非相机 `*_frames.csv`，必需流损坏会报错；
新增夹爪、音频 `_pts.csv` 及深度/多目分析能力保留。

音频以 `ego_checker.app.audio` 校验实际 PCM：CSV 固定以 `timestamp_us` 为设备时间线，不回退到
`system_timestamp_us`，不排序去重；后者只用于证明时钟重锚。新包（CSV 含 `size_bytes` 或
MCAP RawAudio）允许每包大小不同。CSV 同时含 `pcm_start_sample` 时优先按采样位置严格检查
缺口/重叠，避免提交时间戳抖动误报；含 `packet_index` 时按“一包一号”契约统计缺号数；否则按实际包采样
时长与 `timestamp_us` 比较，容差取 2 个采样帧与包时长 40% 的较大值、最高 5 ms，并抑制最多
3 个相邻间隔内能够相互补偿的批量提交抖动。仅有时间戳与包大小时，持续越界保留为
`SUSPECTED`，不冒充采样位置或包序号给出的确定性丢失证据。
CSV 同时核对各包字节总量与 WAV 数据区，MCAP 按通道保留 RawAudio 文件顺序与错误。

报告包含“业务结论”；音频拆为“音频时长”“音频包完整性”“音频丢帧结果”三列，
支持多设备分别分析后合并显示。连续性异常可展开查看包序号、当前/下一包时间戳、本包采样帧数、理论下一
时间戳、偏差、缺失/重叠帧数和异常类型。旧 TF CSV 没有
`size_bytes`，仍校验 WAV 结构/格式，并按时间戳中位节拍聚簇分析：短于 `0.4×` 标称的
间隔与下一拍绑定，聚簇偏差严格超过 `2.5×基线 + 20ms` 时标记疑点。节拍分析输出
`PASS/SUSPECTED`，并统计聚簇数、短间隔抑制数、倒退、重复、疑似缺口和疑似丢包数；
因无法还原每包实际采样帧，“音频包完整性”仍为 `UNVERIFIED`。节拍 `PASS` 不证明没有上游丢弃。
旧 CSV 还会以 1 秒与时间跨度 0.1% 的较大值作 WAV/CSV 覆盖跨度诊断，超出只标
`SUSPECTED`。可选目标时长只有同时提供实测时钟漂移 ppm 才输出 PASS/FAIL；可选 SHA256
会完整读取 WAV/MCAP 和 CSV 并将指纹写入报告，默认关闭以避免拖慢批量大文件分析。
明确禁用音频显示 `N/A`；元数据明确启用但音频缺失为 `FAIL 缺失文件`；来源不明为
`UNVERIFIED`；数据损坏或新包连续性越界为 `FAIL`，执行异常为 `ERROR`。GUI、CSV、HTML
共用这些结果。音频 `SUSPECTED/UNVERIFIED` 仅作诊断，不参与业务结论及其统计。
CLI 返回码：全部必需业务检查通过为 0，数据失败为 1，存在执行异常或非音频的必需证据
未验证为 2。

IMU 邻片补充读取所需的完整边界区间，而非仅首/尾一个样本；必须满足同源连续分片、
原始时间顺序及引用区间内部无断流，样本数量仍按本片原始数据统计。引用来源、数量和
时间范围在报告中保留，剩余同步超限明细不会被引用说明覆盖。原始文件不会被修改。

以下为独立 Windows 打包入口，按受版本控制的 spec 生成单文件 exe，并把使用说明与
功能说明一并纳入同一个固定名称的交付目录与ZIP：

```bash
tools/build/build.bat
```
产物：`install/EGOChecker/EGOChecker.exe`、同目录说明及功能说明、`install/EGOChecker_V<版本>_<YYYYMMDDHHmm>_<8位Git哈希>_win_x64.zip`。完整构建发布请使用上述批处理入口。

---

## 7. 目录结构

```
数采分析工具/
├── main.py / run.sh     # 默认GUI与--cli源码入口
├── src/ego_checker/     # app/domain/data/analysis/media/reporting/ui/runtime
├── tools/               # build/windows/desktop/diagnostics
├── tests/               # unit/integration/smoke/fixtures
├── docs/                # guides/designs/troubleshootings，index.md为总索引
├── config/              # version.toml为唯一人工维护版本
├── pyproject.toml       # 包配置和安装入口
├── requirements/        # 运行、构建、Windows与诊断依赖
├── scripts/             # 环境准备脚本
├── licenses/            # 第三方许可证
├── build.sh             # 统一构建入口
└── README.md / AGENTS.md
```

`tests/unit/`和`tests/integration/`中的`test_功能.py`由测试发现入口执行；
`tests/smoke/`中的`smoke_功能.py`为独立脚本，按其平台与依赖单独运行。
测试数据生成器位于`tests/fixtures/recording_fixture.py`，由调用方提供临时目录。
