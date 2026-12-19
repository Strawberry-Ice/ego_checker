# EgoChecker 文档索引

## 使用与功能说明

- [数采分析工具 功能说明](<功能说明.md>)
- [数采分析工具 使用说明](<guides/使用说明.md>)
- [版本变更记录（交付变更说明）](<变更记录.md>)
- [Ubuntu 运行环境安装](<guides/Ubuntu运行环境安装.md>)
- [Ubuntu 上安装 Windows 10 构建虚拟机并生成 EXE](<guides/Windows虚拟机构建说明.md>)

## 分类导航

- [设计文档](#designs)
- [问题与解决方案](#troubleshootings)

<a id="designs"></a>

## 设计文档

<a id="designs-architecture"></a>

### 架构（architecture）

- [TN2611腕部双目设备测试支持修改方案](<designs/architecture/TN2611腕部双目设备测试支持修改方案.md>)

- [EgoChecker 仓库代码与文档重构方案](<designs/architecture/仓库代码与文档重构方案.md>)
- [数采分析工具 — 核心功能技术逻辑（核对稿）](<designs/architecture/核心功能技术逻辑.md>)
- [数采分析工具技术文档](<designs/architecture/技术文档.md>)
- [各产品型号测试点分析逻辑](<designs/architecture/各产品型号测试点分析逻辑.md>)
- [各产品型号测试卡控标准](<designs/architecture/各产品型号测试卡控标准.md>)
- [日志导出、定时分析与会话记录方案](<designs/architecture/日志导出与定时分析会话记录方案.md>)

<a id="designs-audio"></a>

### 音频（audio）

- [完整音频测试方案](<designs/audio/完整音频测试方案.md>)
- [音频丢包、丢帧与时长测试方案](<designs/audio/音频丢包丢帧及时长测试方案.md>)

<a id="designs-data"></a>

### 数据（data）

- [TN2611腕部双目设备录制信息与测试覆盖契约](<designs/data/TN2611腕部双目设备录制信息与测试覆盖契约.md>)

- [新增设备测试接入录制信息采集规范](<designs/data/新增设备测试接入录制信息采集规范.md>)
- [错误分层与损坏校验处理设计](<designs/data/错误分层与损坏校验处理设计.md>)
- [落盘完整性测试方案](<designs/data/落盘完整性测试方案.md>)
- [落盘结构测试设计方案](<designs/data/落盘结构测试设计方案.md>)
- [元数据完整性测试方案](<designs/data/元数据完整性测试方案.md>)
- [元数据完整性检测设计方案](<designs/data/元数据完整性检测设计方案.md>)

<a id="designs-media"></a>

### 媒体（media）

暂无正文。

<a id="designs-synchronization"></a>

### 同步（synchronization）

- [视频光流与 IMU 相机同步分析技术方案](<designs/synchronization/视频光流与IMU相机同步分析技术方案.md>)
- [现有时间戳方案与视频光流-IMU方案对比](<designs/synchronization/现有时间戳方案与视频光流IMU方案对比.md>)

<a id="troubleshootings"></a>

## 问题与解决方案

<a id="troubleshootings-architecture"></a>

### 架构（architecture）

- [Windows Qt 退出时 python.exe 原生异常弹窗](<troubleshootings/architecture/20261104_Windows_Qt退出原生异常弹窗.md>)

<a id="troubleshootings-audio"></a>

### 音频（audio）

暂无正文。

<a id="troubleshootings-data"></a>

### 数据（data）

- [IMU 读取失败重试与不完整数据隔离](<troubleshootings/data/20261028_IMU读取失败重试与不完整数据隔离.md>)
- [未完整复制 MCAP 读取导致丢帧误报](<troubleshootings/data/20261113_未完整复制MCAP读取导致丢帧误报.md>)

<a id="troubleshootings-media"></a>

### 媒体（media）

- [多设备帧同步测试工具问题解决方案及风险](<troubleshootings/media/20261017_多设备截帧与音频判定问题.md>)
- [Ego-D3B 深度帧显示为 0](<troubleshootings/media/20261026_172410_Ego-D3B深度帧显示为0.md>)
- [SD 卡多设备会话未识别、分段错位与末段不完整](<troubleshootings/media/20261029_SD卡多设备会话未识别与分段错位及末段不完整.md>)
- [大数据量分析内存占用过高导致分析中断](<troubleshootings/media/20261111_大数据量分析内存占用过高.md>)
- [帧截图开启后分析结果全量驻留导致内存不足](<troubleshootings/media/20261120_帧截图开启后内存占用过高.md>)
- [帧截图流式释放大数据量实测资源分析](<troubleshootings/media/20261120_帧截图流式释放实测资源分析.md>)
- [不同步帧截取同一时刻重复生成多组图片](<troubleshootings/media/20261124_不同步帧截取同一时刻多组图片.md>)
- [30 帧切换 60 帧后 EGO SD 录制启动失败与异常终止](<troubleshootings/media/20261204_30帧切换60帧SD录制启动失败.md>)

<a id="troubleshootings-synchronization"></a>

### 同步（synchronization）

- [多设备 IMU 丢帧阈值显示为 0.75 ms](<troubleshootings/synchronization/20261027_154333_多设备IMU丢帧阈值显示为0.75ms.md>)
- [IMU 与相机同步详情行号错配：问题及解决方案](<troubleshootings/synchronization/20261028_IMU与相机同步详情行号错配.md>)
