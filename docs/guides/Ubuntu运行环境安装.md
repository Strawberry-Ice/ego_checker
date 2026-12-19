# Ubuntu 运行环境安装

本工具需要 Python 3.10+。GUI 使用 PySide6，MCAP 读取使用 mcap、lz4、
zstandard；Python 3.10 还需要 tomli。PyInstaller 仅在 `./scripts/setup.sh --build` 或构建入口准备构建依赖时安装，用于 `build.sh` 打包。
Python 依赖由 `requirements/runtime.txt` 安装到本目录 `.venv`，无需全局 pip 安装。

## 1. 安装系统依赖

在 Ubuntu 22.04 / 24.04 的终端执行：

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip \
  libgl1 libegl1 libxkbcommon0 libxkbcommon-x11-0 \
  libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 \
  libxcb-render-util0 libxcb-xinerama0 libxcb-xkb1
sudo apt install -y ffmpeg
```

Qt 系统库用于图形界面。ffmpeg 用于视频帧图片截取；仅分析 CSV/MCAP 时间戳、
提取 SEI、生成报告时不需要 ffmpeg。需要帧截取时应安装 ffmpeg。
ffmpeg 必须是 PATH 中可执行的程序，安装同名 Python 包不能替代它。

## 2. 安装 Python 依赖

```bash
cd /path/to/ego_checker
./scripts/setup.sh
.venv/bin/python -m pip check
```

如果终端预先加载了 ROS 等环境，pip 可能检查到 PYTHONPATH 中的系统包。
可用 `env -u PYTHONPATH .venv/bin/python -m pip check` 单独检查本项目虚拟环境。

`scripts/setup.sh` 优先使用已安装的 uv，否则使用 Python venv 和 pip。
默认 PyPI 下载慢时，可临时指定镜像（不修改全局配置）：

```bash
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple ./scripts/setup.sh
```

若使用 uv，可执行：

```bash
uv pip install --python .venv/bin/python -r requirements/runtime.txt \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple
```

## 3. 已有虚拟环境缺少 pip / PySide6

`.venv/bin/python` 存在不代表依赖已装齐。`run.sh` 仅在 Python 不存在时自动
调用安装脚本；遇到 `No module named 'PySide6'`，应重新执行 `./scripts/setup.sh`。

若报 `No module named pip`，先安装上面的 `python3-venv`，然后：

```bash
.venv/bin/python -m ensurepip --upgrade
./scripts/setup.sh
```

若连 ensurepip 也缺少，且暂时无法使用 sudo，可在现有虚拟环境中引导安装 pip：

```bash
curl -fL https://bootstrap.pypa.io/get-pip.py -o /tmp/multicam-get-pip.py
.venv/bin/python /tmp/multicam-get-pip.py
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple ./scripts/setup.sh
```

若虚拟环境来自其他机器或 Python 版本已改变，保留旧环境后重建：

```bash
mv .venv ".venv.backup.$(date +%Y%m%d-%H%M%S)"
./scripts/setup.sh
```

## 4. 启动及验证

在本机 Ubuntu 桌面终端启动窗口：

```bash
./run.sh
```

源码环境已准备好后，可注册无终端的应用菜单入口：

```bash
.venv/bin/python tools/desktop/launcher.py --source --install
```

此命令仅写入当前用户的 `applications/EGOChecker.desktop`（默认在
`~/.local/share/` 下），不安装依赖、不构建、不启动程序。随后从应用菜单打开
“数采分析工具”。也可用 `--output /tmp/EGOChecker.desktop` 代替 `--install`，再执行
`gio launch /tmp/EGOChecker.desktop`，无需注册菜单。已有终端中运行 `./run.sh` 时，
该终端保留；桌面入口设为 `Terminal=false`，不新开终端。

Linux 打包程序名为 `EGOChecker`，Windows 为 `EGOChecker.exe`，两平台中文窗口标题
使用“数采分析工具”，右侧同时显示版本号和构建日期；源码运行显示“源码运行”标记。
交付目录只包含可执行程序、使用说明及功能说明，直接运行程序启动GUI，
窗口图标使用程序内嵌资源。上面的桌面入口管理命令用于源码环境。

GUI 需要有效的 DISPLAY / WAYLAND_DISPLAY 和桌面访问权限。SSH、容器或无显示器
环境优先使用 CLI；`QT_QPA_PLATFORM=offscreen` 仅适合无头验证，不显示桌面窗口。
若出现 Qt xcb 插件错误，检查第 1 步的系统库及桌面连接。

用自己的录制目录验证分析和报告生成，将下例中的路径替换为实际目录。
离线测试自行生成临时输入，不需要仓库附带数据：

```bash
./run.sh --cli /absolute/path/to/recordings --out /tmp/multicam-fsync-output
.venv/bin/python tests/smoke/smoke_gui.py
.venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v
ffmpeg -version
```

GUI 冒烟脚本会离屏构造窗口并填充结果表格。CLI 输出 `fsync_result.csv` 和
`Ego同步帧测试报告.html`；CLI 返回 0 表示业务检查通过，1 表示数据失败，2 表示执行异常
或必需证据未验证。离线测试同时覆盖正常输入与真实异常输入。

## 5. 无 sudo 时使用本地 ffmpeg

若机器已经安装 ffmpeg 的共享库，可下载当前 Ubuntu 软件源中的 deb 并提取程序，
不修改系统目录：

```bash
mkdir -p /tmp/multicam-ffmpeg
cd /tmp/multicam-ffmpeg
apt-get download ffmpeg
dpkg-deb -x ffmpeg_*.deb extracted
ldd extracted/usr/bin/ffmpeg
```

确认 `ldd` 没有 `not found` 后，将程序安装到本项目虚拟环境：

```bash
cd /path/to/ego_checker
install -m 755 /tmp/multicam-ffmpeg/extracted/usr/bin/ffmpeg .venv/bin/ffmpeg
.venv/bin/ffmpeg -version
./run.sh
```

`run.sh` 会将 `.venv/bin` 加入 PATH，供帧截取子进程使用。
如果共享库缺失，推荐使用第 1 步的 apt 安装方式。重建 `.venv` 后需重新安装本地 ffmpeg；
打包后的程序也需要 PATH 中有 ffmpeg。

Ubuntu 24.04 amd64 可使用以下安装步骤补齐共享库；其他版本按 `ldd` 输出选择匹配软件包。

```bash
cd /tmp/multicam-ffmpeg
apt-get download libavdevice60 libavfilter9 libpostproc57 \
  libjack-jackd2-0 libopenal1 libpocketsphinx3 libsphinxbase3t64 \
  libbs2b0 liblilv-0-0 librubberband2 libmysofa1 libflite1 libplacebo338 \
  libass9 libvidstab1.1 libzimg2 libserd-0-0 libsord-0-0 libsratom-0-0 \
  libzix-0-0 libfftw3-double3 libunibreak5
for p in *.deb; do dpkg-deb -x "$p" extracted; done
LD_LIBRARY_PATH="$PWD/extracted/usr/lib/x86_64-linux-gnu" \
  ldd extracted/usr/bin/ffmpeg
```

确认没有缺失库后，保存到项目内，并使用包装脚本仅为 ffmpeg 设置动态库路径：

```bash
cd /path/to/ego_checker
mkdir -p .venv/lib/ffmpeg/lib .venv/lib/ffmpeg/bin
cp -a /tmp/multicam-ffmpeg/extracted/usr/lib/x86_64-linux-gnu/. .venv/lib/ffmpeg/lib/
install -m 755 /tmp/multicam-ffmpeg/extracted/usr/bin/ffmpeg .venv/lib/ffmpeg/bin/ffmpeg
cat > .venv/bin/ffmpeg <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
runtime="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../lib/ffmpeg" && pwd)"
export LD_LIBRARY_PATH="$runtime/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
exec "$runtime/bin/ffmpeg" "$@"
EOF
chmod +x .venv/bin/ffmpeg
.venv/bin/ffmpeg -version
./run.sh
```

## 6. 安装验证

在实际运行环境检查 Python 依赖、Qt/xcb 窗口、ffmpeg 发现与所需分析入口。分别验证正常输入和不完整输入的报告；停止后不得将未完成项记通过。虚拟环境和本地 ffmpeg 属于本机安装内容，不随源码分发。
