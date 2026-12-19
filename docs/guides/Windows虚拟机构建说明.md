# Ubuntu 上安装 Windows 10 构建虚拟机并生成 EXE

本文供其他 Ubuntu 开发电脑从零部署使用，随本仓库分发，不依赖主仓库中的方案文档。
适用环境为 x86_64 Ubuntu 宿主、KVM 和 Windows x64 客体；发行版、固件路径及实际目标 Windows 分别验收。

部署完成后，在本工具目录执行：

```bash
./tools/windows/build.sh
```

脚本自动启动或复用 Windows 虚拟机，传入当前源码，在 Windows 中安装依赖、测试和打包，
最后返回验证后的 Windows 载荷，在 Ubuntu 的 `install/` 发布带构建身份的 Windows ZIP；不展开 Windows 程序、不覆盖已有 Linux 软件目录。
Windows 原生构建展开固定的 `install/EGOChecker/`；Ubuntu 通过虚拟机构建只生成 `install/EGOChecker_V<版本>_<YYYYMMDDHHmm>_<8位Git哈希>_win_x64.zip`；压缩包内以 `EGOChecker/` 为顶层目录。版本读取 `config/version.toml`。每次独立构建前清空本工具 build/、install/；双平台统一入口只清理一次，Windows 阶段保留本轮 Linux 产物，不保留此前历史包。用户数据和共享环境须放在清理范围外，清理失败停止构建。VM 内部平面传输包不作为宿主交付目录。
目标 Windows 电脑无需安装 Python 或 ffmpeg。双击 EXE 打开 GUI，启动、退出和调用
ffmpeg 均不弹出黑色终端窗口。Windows 10 已验证；Windows 11 尚需单独验收。

## 与 AutoTest、SDK 和 EgoViewer 共用环境

共享环境实际放在 `ego_sdk/windows_env`，不属于本工具仓库，不再通过工具内 `.windows-vm` 取状态。
ego_checker、AutoTest、SDK/EgoViewer 共享磁盘、QEMU、锁和任务通道，源码与产物各自独立。
标准工作区自动核验；独立检出先设置绝对路径 `WINDOWS_BUILD_VM_DIR`。旧环境副本只作离线保全，不启动。
日常仍使用 `./tools/windows/build.sh`，无需再次 setup。构建入口、依赖和输出不变。
工具解析状态目录的实际路径，共用 QMP socket 和互斥锁；不能同时执行两个项目的构建，
构建期间 `stop` 也会被锁阻止。可通过 `WINDOWS_BUILD_VM_DIR` 指定已有共用状态目录。
凭据、虚拟磁盘和状态目录不得提交。备份前通过 `python3 tools/windows/host.py stop` 正常关机，
并确认 `python3 tools/windows/host.py status` 返回 stopped。客体电源按钮已设为 Shut down，
首次 bootstrap 同样设置该策略，使锁屏时也能正常响应 QMP/ACPI 关机。

共享锁拒绝符号链接和非普通文件，不删除锁来绕过其它项目。源码传输按 Git 的受控及未忽略
未提交文件清单收集，额外排除真实 VM 状态与生成物；必需图标/脚本缺失或为链接时在下载前失败。
结果解包目录必须为空；成功回包须自带当前 EXE、清单和结果证据，不能复用旧目录的文件补齐。
重复 ZIP 路径、坏摘要和失败退出码均阻止发布，原成功产物不因校验失败而覆盖。

## 1. 主机要求

| 项目 | 要求或建议 |
|---|---|
| 宿主系统 | Ubuntu 24.04 x86_64；Ubuntu 22.04.5 x86_64 已验证现有 VM 构建；其他版本需自行验证软件包及固件路径 |
| Python | 系统 Python 3.10+，具备 venv 和 pip |
| CPU | Intel VT-x 或 AMD-V，BIOS/UEFI 中启用；虚拟机默认使用 4 个 vCPU |
| 内存 | 建议宿主至少 16 GiB；虚拟机默认占用 8192 MiB |
| 磁盘 | 建议至少 100 GiB 可用空间；虚拟硬盘上限 80 GiB，另需 ISO、依赖及构建日志空间 |
| KVM | 当前普通用户可以读写 `/dev/kvm`；容器/其他虚拟机中运行需要额外的设备或嵌套虚拟化配置 |
| 网络 | Ubuntu apt 源、微软 ISO CDN、python.org、Gyan ffmpeg 下载站、Python 包源可访问 |
| 权限 | 首次安装系统 Python、加载 KVM 或调整用户组可能需要 sudo；日常构建使用普通用户 |

本工具直接运行 QEMU/KVM，不要求安装 virt-manager、libvirt、Samba、SSH 服务或 Visual Studio。
PyInstaller 需要在目标操作系统中打包，因此由 Windows 虚拟机完成 Windows 构建。
参考：[PyInstaller 官方说明](https://pyinstaller.org/en/stable/)、
[Ubuntu QEMU/KVM 文档](https://ubuntu.com/server/docs/how-to/virtualisation/qemu/)。

## 2. 安装宿主依赖并检查 KVM

在 Ubuntu 主机终端执行：

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip curl ca-certificates psmisc
uname -m
python3 --version
lscpu | rg 'Virtualization|虚拟化|VT-x|AMD-V'
ls -l /dev/kvm
python3 -c 'import os; print("KVM readable/writable:", os.access("/dev/kvm", os.R_OK | os.W_OK))'
```

`uname -m` 应为 `x86_64`，最后一项应为 `True`。未安装 `rg` 时，可用 `lscpu` 查看完整输出，
或者执行 `sudo apt install -y ripgrep`。

若 `/dev/kvm` 不存在，先在 BIOS/UEFI 中启用虚拟化，再按 CPU 类型加载模块：

```bash
# Intel CPU
sudo modprobe kvm_intel
```

```bash
# AMD CPU；与上面的 Intel 命令二选一
sudo modprobe kvm_amd
```

若设备存在但权限不足，检查 `getent group kvm` 和 `id`。Ubuntu 一般已提供 kvm 组；
仅当该组不存在时执行 `sudo groupadd --system kvm`，然后：

```bash
sudo usermod -aG kvm "$USER"
```

退出登录并重新登录，或重新连接 SSH，再执行上面的 Python 权限检查。
设备应由 Ubuntu udev 规则分配到 kvm 组；如果刚创建了该组且设备所属组尚未更新，可重启电脑
让 udev 重新配置设备。仍不可访问时请管理员核对设备所属组、udev 规则
及设备透传；不通过 `sudo ./tools/windows/build.sh` 代替普通用户的 KVM 权限。

## 3. 获取源码并准备项目内环境

克隆独立仓库并进入仓库根目录。下面使用示例检出路径，可替换为自己的路径：

```bash
git clone gitlab@code.orbbec.com.cn:orbbec_das/egosdk/ego_checker.git
cd ego_checker
# 独立检出时指定本机准备/迁移的共享环境；按实际路径替换。
export WINDOWS_BUILD_VM_DIR=/absolute/path/to/ego_sdk/windows_env
```

本仓库可独立使用，不需要完整 SDK。
新电脑应重新创建本机环境，不复制其他电脑的 `.venv` 或私有 VM 配置。默认布局自动沿祖先识别 EgoSDK 工作区，环境位于该根目录的 `windows_env`；独立检出必须使用显式路径。后文管理示例使用上述环境变量。

先用标准库创建带 pip 的虚拟环境：

```bash
python3 -m venv .venv
.venv/bin/python -m ensurepip --upgrade
.venv/bin/python -m pip --version
```

以上步骤面向新电脑。如果已经存在有效的 `.venv`，只需检查 pip。
`tools/windows/setup.sh` 也会自动创建环境，并补齐已有 uv 环境中缺少的 pip。
仅构建 Windows 时，Ubuntu 环境只需 `requirements/vm-host.txt` 中的 pycdlib；
需要在 Ubuntu 运行本工具 GUI 时，另按 [Ubuntu 运行环境安装](Ubuntu运行环境安装.md) 执行 `./scripts/setup.sh`。

QEMU 安装脚本会从本机 apt 源下载 deb 并解包到共享环境的 `runtime/`，无需全局安装 QEMU。
脚本显式下载 `qemu-system-common`、`qemu-system-data`、`seabios` 和 `ipxe-qemu`，
即使宿主已经安装这些包，也会准备本地 QEMU 所需的固件、ROM 和数据文件，无需手动预缓存。
下载文件较多时正常等待即可。只构建 Windows 时，setup 不安装 Ubuntu GUI 的 Python 依赖。

## 4. 首次准备虚拟机

在工具目录执行：

```bash
./tools/windows/setup.sh
```

脚本会安装 pycdlib，准备本地 QEMU、OVMF UEFI 固件，下载官方 Windows ISO 和 Python
安装器，生成自动安装配置光盘，并创建空白 80 GiB 稀疏虚拟磁盘。
**此步骤只准备环境，尚未实际安装 Windows。** 成功时输出：

```text
VM prepared. Run ./tools/windows/build.sh to install Windows and build the executable.
```

默认介质为微软 Windows 10 Enterprise Evaluation 22H2 x64 英文版，ISO 约 5.2 GiB。
脚本使用微软 CDN 地址，并校验微软公布的 SHA256：

```text
19045.2006.220908-0225.22h2_release_svc_refresh_CLIENTENTERPRISEEVAL_OEMRET_x64FRE_en-us.iso
ef7312733a9f5d7d51cfa04ac497671995674ca5e1058d5164d6028f0938d668
```

校验依据：[微软 Windows 10 Enterprise 22H2 哈希文件](https://download.microsoft.com/download/c/1/1/c11d2ca5-967c-45c0-bc7d-2d9ca3f1fe07/Windows10Enterprise22H2HashValues.pdf)。
评估版期限为 90 天，长期构建应使用有授权的正式 Windows。
参考：[微软 Windows Enterprise 评估说明](https://learn.microsoft.com/en-us/windows/deployment/planning/windows-10-enterprise-faq-itpro)。

已有**相同官方 ISO**时，可以省去重新下载：

```bash
./tools/windows/setup.sh --iso /绝对路径/windows10-enterprise-eval.iso
```

首次准备时才会使用 `--iso`。其他 Windows ISO 必须同时提供可信来源的 `--sha256`；
当前无人值守配置固定英文区域及 `/IMAGE/INDEX=1`，不能保证任意零售、多版本或非英文 ISO
自动安装成功，应先核对镜像索引、语言及授权要求。现有配置存在时 setup 会保留已有虚拟机，
不会因传入新 ISO 而替换已安装系统。

## 5. 首次安装 Windows 并构建

```bash
./tools/windows/build.sh --timeout 7200
```

首次运行会下载并校验 Windows ffmpeg，启动虚拟机，执行无人值守 Windows 安装及首次配置。
脚本只连接项目新建的虚拟磁盘，不连接 Ubuntu 物理磁盘。
Windows 首次登录自动安装官方 Python 3.12.10，注册开机运行的 `FsyncBuildWorker` 计划任务。
随后 worker 下载当前源码、安装 Windows Python 依赖、运行测试、执行 PyInstaller，并回传 EXE。
以后无需手动登录 Windows 桌面。

默认等待上限为 5400 秒（90 分钟）；上面首次示例放宽到 7200 秒（2 小时）。
耗时取决于主机性能及网络，应保持终端和电脑运行，首次安装期间避免休眠或强制关机。
出现 `Waiting for Windows installation/build...` 并不表示失败，可按第 8 节查看安装进度。

成功标志为：

```text
Windows 交付压缩包已核验: .../install/EGOChecker_V<版本>_<构建时间>_<提交>_win_x64.zip
```

Ubuntu 下获得 Windows ZIP，解压后目录如下；ZIP 与既有 Linux 目录同处 install/，不自动用 Windows 内容替换 Linux 目录：

```text
EGOChecker/
├── EGOChecker.exe
├── 使用说明.md
└── 功能说明.md
```

构建清单、计时、日志、结果状态和FFmpeg许可证保留在共享环境的
`windows_env/runs/<run>/output/`等内部任务目录，供校验和排错使用；最终交付目录及ZIP不复制这些文件。

EXE 包含 Python、PySide6、MCAP 依赖、版本文件和 Windows ffmpeg。
依赖版本见 `requirements/windows.txt`；本次基线为 Python 3.12.10、PySide6 6.11.2、
PyInstaller 6.22.3、mcap 1.5.0、lz4 4.4.5、zstandard 0.25.0。
ffmpeg 8.1.2 来自 [Gyan Windows 构建站](https://www.gyan.dev/ffmpeg/builds/)，
其校验和与许可证在内部构建和回包校验链中成套处理。

宿主只在 Windows 构建成功、EXE 文件头及 SHA256 校验通过后更新固定交付目录。
失败时不会覆盖上一次成功的产物。

## 6. 日常构建与 Windows 运行

原生构建及 Ubuntu 宿主发布到 `install/<平台>/`；VM 内的 `dist/windows/` 仅为独立任务的平面回传目录，保留现有 worker 传输协议，不作为宿主交付位置。旧本机 `dist/` 不自动搬迁或删除，也不进入源码归档。

更新代码后，在工具目录只需：

```bash
./tools/windows/build.sh
```

脚本会自动启动已关闭的虚拟机，或复用正在运行的虚拟机。Windows Python 虚拟环境会复用，
源码与工作目录按每次构建隔离。请勿同时启动多个构建任务；同一目录有文件锁，
多个检出目录仍可能争用默认的构建端口和 VNC 端口。

在 Windows 10 x64 上复制并双击 EXE，使用实际数据检查分析结果、HTML 报告和视频截帧。
程序采用 `--windowed` 打包，ffmpeg 子进程使用 `CREATE_NO_WINDOW`。
`--cli` 仍会生成报告，但 EXE 不打印终端日志。PowerShell 中可这样等待批量分析完成：

```powershell
$p = Start-Process -FilePath '.\EGOChecker.exe' `
  -ArgumentList '--cli "D:\采集数据" --out "D:\分析报告"' -Wait -PassThru
$p.ExitCode
```

需要终端日志时可使用源码入口 `python main.py --cli <数据目录>`。
Ubuntu 环境使用 [Ubuntu 安装说明](Ubuntu运行环境安装.md)，Windows 源码环境使用
`requirements/windows.txt`。

## 7. 本地文件、磁盘占用与 Git

所有虚拟机状态位于 EgoSDK 根目录的真实 `windows_env/`，不在本工具源码目录：

```text
windows_env/
├── downloads/windows10-enterprise-eval.iso  # 官方安装介质
├── downloads/                             # deb、Python、ffmpeg 下载缓存
├── runtime/                               # 本地 QEMU 和依赖库
├── windows.qcow2                          # 已安装 Windows 的虚拟硬盘
├── OVMF_VARS.fd                           # UEFI 状态
├── seed.iso                               # 自动安装配置光盘
├── config.json                            # 私有密码、token、资源配置
├── qemu.log                               # 虚拟机日志
└── runs/                                  # 每次构建的源码归档、结果和日志
```

```bash
du -sh "$WINDOWS_BUILD_VM_DIR"
du -h "$WINDOWS_BUILD_VM_DIR"/downloads/*.iso "$WINDOWS_BUILD_VM_DIR"/*.qcow2
# 在 EgoSDK 根检查环境忽略规则；当前工具只检查自身产物。
git -C "${WINDOWS_BUILD_VM_DIR%/windows_env}" check-ignore -v windows_env/windows.qcow2
git check-ignore -v 'install/EGOChecker/EGOChecker.exe'
```

80 GiB 是虚拟硬盘容量上限，创建时不会立即占满；长期构建缓存还会增长。
EgoSDK 根 `.gitignore` 忽略 `/windows_env/`；本工具忽略 `.venv/`、`.venv-windows/`、`build/`、`install/` 和分析输出。
独立检出时环境应放在本工具外，不能强制加入 Git 或打入产品包。
`config.json` 和 `seed.iso` 含私有凭据，不应强制加入 Git 或发给其他开发者。

## 8. 虚拟机管理与查看进度

在 Ubuntu 主机终端执行：

```bash
python3 tools/windows/host.py status
python3 tools/windows/host.py start
python3 tools/windows/host.py screenshot /tmp/fsync-windows-console.ppm
python3 tools/windows/host.py stop
```

`start` 只启动虚拟机，不提供构建服务；构建仍使用 `./tools/windows/build.sh`。
`stop` 等待来宾空闲块回收、正常关机及宿主按需维护完成。构建结果、原始 stdout／stderr 回传并确认任务释放后自动关机；结果或释放未知时保全现场，不强制停止。成功来宾任务目录自动删除，失败任务保留。

VNC 地址为 `127.0.0.1:5909`。需要可视化检查时，可安装 Remmina 等 VNC 客户端：

```bash
sudo apt install -y remmina remmina-plugin-vnc
```

在客户端选择 VNC，连接 `127.0.0.1:5909`。截图命令生成 PPM，可用支持 PPM 的图片查看器打开。
Windows 本地账号为 `builder`，密码保存在共享环境 `config.json` 的
`admin_password` 字段，仅在确实需要手动登录时查看，避免复制到公共日志。

构建服务仅监听 Ubuntu `127.0.0.1:18765`，Windows 通过 QEMU 用户网络访问
`10.0.2.2:18765`。不需要开放局域网端口、设置网络桥接或在防火墙中开放入站服务。

## 9. 故障排查

| 现象 | 检查与处理 |
|---|---|
| `/dev/kvm is inaccessible` | 按第 2 节检查 BIOS、模块、kvm 组及重新登录；在 Ubuntu 主机终端运行 |
| `No module named pip` | 安装 python3-venv，并执行 `.venv/bin/python -m ensurepip --upgrade` |
| `No module named pycdlib` | 运行 `./tools/windows/setup.sh`；不能用系统 Python 直接代替该 setup 入口 |
| apt 下载出现 404/无法定位包 | 执行 `sudo apt update`，核对 Ubuntu 软件源及当前发行版；勿混用其他 Ubuntu 版本的 deb |
| QEMU 缺少共享库或 ROM | 检查共享环境的 `qemu.log`，见下方本地运行时检查与补齐命令 |
| ISO 或 ffmpeg 校验失败 | 核对网络、下载文件及官方校验和，不关闭哈希校验；缓存下载使用 `.partial` 后缀 |
| 长时间等待安装或 worker | 用 VNC 看 Windows 安装状态，检查 Windows 内 bootstrap/worker 日志 |
| Windows pip 无法下载 | guest 需能访问 Python 包源；其默认镜像在 `tools/build/windows.ps1` 的 `IndexUrl` 参数中，不自动继承 Ubuntu 代理 |
| `Address already in use` | 检查 `ss -ltnp` 中 18765/5909 的占用，关闭其他构建任务或同类虚拟机后重试 |
| `Another VM setup/build/start is running` | 等待当前任务完成；不要并行使用同一虚拟机 |
| 超时或 Windows 构建失败 | 先检查下述日志，再用 `./tools/windows/build.sh --timeout 7200` 重试；现有 VM 和旧成功 EXE 会保留 |

Ubuntu 日志位置：

```text
windows_env/qemu.log
windows_env/runs/<时间>/output/build.log
```

Windows 正在构建但尚未回传时，Ubuntu 可能还没有 `output/build.log`。
在虚拟机中查看：

```text
C:\FsyncBuild\bootstrap.log
C:\FsyncBuild\worker.log
C:\FsyncBuild\runs\<任务ID>\stdout.log
C:\FsyncBuild\runs\<任务ID>\stderr.log
```

可在 Windows 中以管理员身份打开 PowerShell，检查或重新启动 worker：

```powershell
Get-ScheduledTask -TaskName FsyncBuildWorker
Get-ScheduledTaskInfo -TaskName FsyncBuildWorker
# 确认当前没有正在执行的构建后，才重启任务
Stop-ScheduledTask -TaskName FsyncBuildWorker
Start-ScheduledTask -TaskName FsyncBuildWorker
```

检查本地 QEMU 及共享库：

```bash
LD_LIBRARY_PATH="$WINDOWS_BUILD_VM_DIR/runtime/usr/lib/x86_64-linux-gnu" \
  "$WINDOWS_BUILD_VM_DIR/runtime/usr/bin/qemu-system-x86_64" --version
LD_LIBRARY_PATH="$WINDOWS_BUILD_VM_DIR/runtime/usr/lib/x86_64-linux-gnu" \
  ldd "$WINDOWS_BUILD_VM_DIR/runtime/usr/bin/qemu-system-x86_64"
```

若旧版本安装脚本未缓存数据包，或安装中断造成 ROM、固件或数据包缺失，可在虚拟机停止后补齐。
以下命令面向本文 Ubuntu 24.04 基线，仅解包到本项目，不全局安装 QEMU：

```bash
(
  cd "$WINDOWS_BUILD_VM_DIR/downloads"
  apt-get download qemu-system-common qemu-system-data seabios ipxe-qemu ovmf
  for package in qemu-system-common_*.deb qemu-system-data_*.deb seabios_*.deb ipxe-qemu_*.deb ovmf_*.deb; do
    dpkg-deb -x "$package" ../runtime
  done
)
.venv/bin/python -c 'from tools.windows import host; host.configure_environment(); host.install_host_runtime()'
./tools/windows/setup.sh
```

共享库仍缺失时按 `ldd` 的 `not found` 下载当前发行版对应依赖并解包到同一个 runtime，
或请管理员安装相应共享库。其他 Ubuntu 版本还应核对 OVMF 的 `OVMF_CODE_4M.fd` 和
`OVMF_VARS_4M.fd` 路径；不要混用固件尺寸。

Ubuntu pip 下载慢时可临时设置包源：

```bash
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple ./tools/windows/setup.sh
```

Windows 包源调整需修改 `tools/build/windows.ps1` 的 `IndexUrl` 默认值或 worker 传入参数。
仅设置 Ubuntu `PIP_INDEX_URL` 不会覆盖该 Windows 参数。

## 10. 备份、迁移和重建

其他开发电脑推荐按本文重新部署，各自生成凭据、QEMU 依赖及 KVM 权限。
可复用可信来源的官方 ISO，通过第 4 节 `--iso` 指定；不要复制整份宿主 Python 环境。
`config.json` 中的 ISO 路径是绝对路径，直接迁移 VM 状态还涉及路径与宿主发行版差异。

评估期到期、更换 Windows 介质或需要重新部署时，先正常关闭虚拟机并确认磁盘无占用。
共享环境被多个项目使用，不提供直接移动/重建命令。需先停所有构建调度、盘点依赖和容量，
再经授权使用 EgoSDK `scripts/windows_env/migrate.py` 的复制/校验/发布流程；旧副本离线保全。

然后从第 3 节的数据包准备重新开始。换用正式 Windows ISO 时按第 4 节核对 SHA256、
镜像索引、语言及授权。已有配置或磁盘不应手工覆盖；脚本也会拒绝覆盖无配置的已有虚拟硬盘。
退出监视器也覆盖 Windows 菜单关机。离线维护持共享操作锁、确认磁盘无占用后删除旧快照，按收益整理 qcow2，副本通过结构和内容一致性校验后原子替换；失败保留原盘，不缩减逻辑容量。系统、工具链、依赖缓存、配置和凭据保留，宿主只清理带发布成功标记的旧任务载荷，每种产品保留最新一次成功产物、原始日志和清单；失败和未确认数据不删除。维护日志为环境目录中的 `maintenance.log`。

## 11. 新电脑验收

1. 核对任务清单中的 OS、Python、架构、GUI 子系统、实际 EXE 摘要和构建结果，不复用旧目录文件。
2. 实际 Windows 目标电脑验证分析、HTML 与截帧；启动、关闭、FFmpeg 子进程均无多余控制台。
3. 验证 VM 停止后的正常再启动、共享锁、失败回包及旧成功产物保留。
4. Ubuntu 宿主版本、Windows 版本、架构和显示环境分别验收；某组合通过不代表未列出的平台已经支持。


## 12. 相关脚本与依赖文件

| 文件 | 用途 |
|---|---|
| `tools/windows/setup.sh` | 安装 pycdlib，准备 QEMU、安装介质、虚拟磁盘和自动安装光盘 |
| `tools/windows/build.sh` | Ubuntu 日常一条命令构建入口 |
| `tools/windows/host.py` | 下载校验、VM 管理、本机构建服务、源码传输和结果校验 |
| `tools/windows/bootstrap.ps1` | Windows 首次安装 Python、配置 worker 计划任务 |
| `tools/windows/worker.ps1` | Windows 单次执行任务，回传原始结果并确认资源释放 |
| `tools/windows/maintenance.py` | 来宾回收、退出监视、宿主缓存及 qcow2 离线维护 |
| `tools/build/windows.ps1` | Windows 安装依赖、测试、无控制台 PyInstaller 打包及运行验证 |
| `requirements/vm-host.txt` | Ubuntu 制作自动安装 ISO 的 Python 依赖 |
| `requirements/windows.txt` | Windows 构建依赖固定版本，引用 requirements/build.txt，并由其引入 requirements/runtime.txt |
| `.gitignore` | 排除本地 VM、Python 环境及构建产物 |

共享 worker 使用固定的 `tools/build/windows.ps1` 入口。安装介质中的`vm_bootstrap.ps1`、`vm_worker.ps1`为自包含载荷的交接名称，正文实现分别维护在`tools/windows/bootstrap.ps1`与`tools/windows/worker.ps1`，无需在仓库根目录保存副本。
