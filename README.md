# MCX-CLI

`mcx-cli` 是一个跨平台（**Linux / WSL2 & Windows**）的 NXP MCUXpresso SDK 命令行交互式工程检索、导出与构建辅助工具。它通过终端 TUI 快速完成 SDK 扫描、Board/Example 检索与工程导出，摆脱大型 IDE 启动与索引卡顿，并自动生成对应平台的编译脚本、烧录辅助脚本、VS Code 兼容配置与干净的 Git 基线。

> **底层环境部署**：Linux / WSL2 可直接运行 `mcx-cli setup-env --dry-run` 预览或一键部署编译工具链，手动配置与架构说明见 [ENV_SETUP.md](https://gitlab.com/solonobita/mcx-cli/-/blob/main/ENV_SETUP.md)；Windows 使用 MCUXpresso Installer 安装工具链后按提示配置 `ARMGCC_DIR` 与 `PATH` 即可。

---

## 核心特性

- **双平台原生支持（Windows + Linux/WSL2）**：
  - 安装 `mcx-cli` wheel 后在 Linux 与 Windows 均可直接运行。
  - **跨平台双套脚本同时导出**：无论在 Linux/WSL2 还是 Windows 导出，均同时生成/增强 `build_debug.sh` / `build_debug.bat`、`build_release.sh` / `build_release.bat`、`clean.sh` / `clean.bat`、`.mcx-project.json` 与 `help.md`，同一工程在 Windows 与 WSL2 间切换或跨机共享可直接编译。
  - **原生 WSL2 跨系统烧录**：通过 `mcx-cli` 统一提供工程子命令，支持 Linux `JLinkExe` 和 WSL2 直接调用 Windows `JLink.exe`。
- **毫秒级例程检索**：首次扫描 SDK 时并行解析 `example.yml` 并生成 SQLite 缓存（`<sdk_root>/.mcx_cli_index.db`，只读目录回退至 `~/.cache/mcx-cli/`），后续打开即秒级加载。
- **6 步无闪烁 TUI 向导 & 主题定制**：支持板卡/例程不区分大小写模糊过滤、动态调整并行编译线程 `-j`（1~64）与构建配置 `--config`，内置 `dark`（高对比度白字蓝底）、`auto`、`light`、`classic` 四套配色主题，支持在 `mcx-cli init` 中实时变色预览或在 `config.json` 中自定义颜色。
- **内置 Vim 风格 TUI 编辑器**：提供 `mcx-cli config` 编辑全局配置 `~/.mcx-cli/config.json`，以及 `mcx-cli mem` 查看并安全修改工程 `.ld` 链接脚本的 Flash/RAM 分区布局（含芯片硬件边界校验、双向反推计算与撤销/重做）。
- **三种导出模式 & 清晰目录命名**：自动按 `<board>_<example>_<type>` 命名默认输出目录：
  - `repo` (`_rp`)：零拷贝直接引用原 SDK；
  - `freestanding` (`_fs`)：调用 `west export_app` 拷贝应用源码并引用 SDK 驱动/库；
  - `standalone` (`_sta`)：调用 `west build -t standalone_project` 原地生成完全脱离 SDK 的独立工程。
- **开箱即用 Git 基线**：导出完成后自动生成仅针对编译产物与中间文件的 `.gitignore`，并在全新目录中执行 `git init` -> `git add -A` -> `git commit`（默认分支 `main`）建立干净基线，方便后续通过 `git diff` 追踪修改；若复用既有非空目录（`--force`），则仅写入 `.gitignore` 而跳过自动 `git init` / `git commit`，避免误提交无关文件。
- **IDE 兼容**：自动生成 `.vscode/`（`mcuxpresso-tools.json`、`settings.json`、`c_cpp_properties.json`、`tasks.json`、`launch.json`）、`CMakePresets.json` 与 `mcux_include.json`。

---

## 安装与打包

确保当前 Python 版本 `>= 3.10`（Windows 下会自动安装 `windows-curses`）：

```bash
# 方式 1：从 PyPI 直接安装 / 升级（内置 Linux/WSL2 部署脚本）
python -m pip install -U mcx-cli

# 方式 2：从源码目录安装
python -m pip install .

# 方式 3：开发模式安装（修改源码即时生效）
python -m pip install -e .

# 方式 4：构建纯 Python 通用 wheel（产出 dist/mcx_cli-*.whl，含 scripts/setup_env.sh）
python -m pip install --upgrade build
python -m build --wheel
python -m pip install dist/mcx_cli-*.whl
```

> **提示**：如未提前安装 SDK Python 依赖，建议按所用 SDK 补装：
> `python -m pip install -r <SDK_PATH>/mcuxsdk/scripts/requirements.txt`

---

## 快速上手

### 0. Linux / WSL2 一键环境部署（可选，`mcx-cli setup-env`）

`scripts/setup_env.sh` 已随 `.whl` 一起打包，安装 `mcx-cli` 后无需单独克隆源码即可直接调用：

```bash
mcx-cli setup-env --dry-run                                                            # 预览安装步骤
mcx-cli setup-env                                                                      # 一键部署核心编译工具链
mcx-cli setup-env --install-sdk-reqs --sdk-dir /mnt/d/NXP/SDK/SDK_26_03_00_KW47-LOC    # 可选：额外安装 SDK requirements.txt
mcx-cli setup-env --print-path                                                         # 查看内置脚本路径
```

### 1. 初始化 SDK 搜索路径（`mcx-cli init`）

配置会持久化保存在 `~/.mcx-cli/config.json`（Windows 下为 `%USERPROFILE%\.mcx-cli\config.json`）：

```bash
# 交互式初始化（支持 Linux /mnt/... 或 Windows D:\... 路径）
mcx-cli init

# 非交互式一键配置（自动扫描深度 <= 2 的 SDK 目录）
mcx-cli init /mnt/d/NXP/SDK --default-sdk /mnt/d/NXP/SDK/SDK_26_03_00_KW47-LOC -j 24

# 单项非交互修改已有配置（保留原 SDK 路径）
mcx-cli init --theme auto -j 24

# 查看当前配置与识别到的 SDK 列表
mcx-cli init --show
```

### 2. 可视化配置管理（`mcx-cli config`）

在终端中以内置 Vim 风格 TUI 查看并修改 `~/.mcx-cli/config.json`（无需依赖本机 `vim`，支持 `j/k/↑/↓` 移动、`i/Enter` 编辑、`theme`/`colors.*` 实时变色预览、`a` 新增 SDK 搜索路径、`d` 删除/清除、`u/Ctrl+R` 撤销/重做、`U` 一键还原、`?` 查看校验详情、`:w/:wq/:x/:q/:q!/:e!` 命令操作；编辑阶段修改暂存内存，执行 `:w` / `:wq` / `:x` 时再统一校验合法性并原子写盘）：

```bash
mcx-cli config          # 打开 Vim 风格交互配置编辑器
mcx-cli config --show   # 非交互查看当前配置与扫描到的 SDK
mcx-cli config --path   # 查看配置文件路径
```

### 3. 环境自检（`mcx-cli --check`）

```bash
mcx-cli --check
```

检查 `ARMGCC_DIR`、`cmake`、`ninja`、`ruby`（可选）、`jlink`（可选）、`west`、已发现 SDK 列表及默认 SDK 的 SQLite 缓存耗时；若核心编译依赖缺失则返回非 `0` 退出码。

### 4. 启动导出向导与非交互导出（`mcx-cli` / `mcx-cli export`）

```bash
mcx-cli                # 启动 6 步交互式导出向导
mcx-cli -j 24          # 本次覆盖默认编译/导出并行度为 -j24
mcx-cli --theme auto   # 本次临时切换 TUI 主题（dark / auto / light / classic）
mcx-cli --refresh      # 强制重建当前选中 SDK 的 SQLite 例程索引缓存

# 非交互一键导出（支持 --config 指定配置、--force 复用既有非空目录）
mcx-cli export -b kw47loc -e hello_world -t standalone --config debug -j 24
```

### 5. TUI 配色主题与自定义颜色

除在 `mcx-cli config`（推荐，实时变色预览）或 `mcx-cli init` 中配置外，也可通过命令行或直接编辑 `~/.mcx-cli/config.json`（Windows 为 `%USERPROFILE%\.mcx-cli\config.json`）定制：

```bash
# 持久化切换默认主题
mcx-cli init --theme auto
```

```json
{
  "theme": "dark",
  "example_detail_lines": 3,
  "jlink_path": "/mnt/c/Program Files/SEGGER/JLink/JLink.exe",
  "colors": {
    "selected_fg": "white",
    "selected_bg": "blue",
    "selected_bold": "true",
    "selected_reverse": "false",
    "title": "cyan",
    "accent": "green",
    "hint": "yellow",
    "error": "red"
  }
}
```

向导流程：
1. **选择 SDK**：自动识别并标注默认 SDK；
2. **选择 Board**：不区分大小写模糊过滤（单板 SDK 自动跳过）；
3. **选择 Example**：关键字即时过滤（`Ctrl+R` 可强制重建索引，`ESC` 回退）；
4. **选择导出类型**：`repo` / `freestanding` / `standalone`；
5. **设置导出目录**：默认 `<当前目录>/<board>_<example>_<rp|fs|sta>`；
6. **汇总确认**：按 `j` 调整线程数，按 `c` 切换构建配置（`--config`），按 `Enter` / `y` 完成导出。

---

## 导出工程后的日常使用

导出时，`mcx-cli` 根据 SDK 的 Board 和 Core 推导 J-Link Device。找不到可执行的 J-Link Commander 时，直接使用 SDK 设备名，跳过列表查询。找到 Commander 后，通过 `ExpDevList` 离线核对，优先使用精确匹配的名称，其次按核心、封装或开发板文档中的完整 PartNumber 匹配唯一候选。列表读取失败或没有可靠候选时，保留 SDK 设备名并提示核对。

Linux / WSL2 依次检查 `JLINK_EXE`、`PATH` 中的 Commander、`jlink_path` 和 `~/.bashrc` 中的 `alias jlink`。仅解析直接指向 `JLink.exe` 或 `JLinkExe` 的绝对路径，不执行 Shell 配置。WSL2 还会查找 Windows 的 SEGGER 安装目录。不会将 OpenJDK 的 `/usr/bin/jlink` 当作 Commander。

如果 SDK 也未提供设备名，`mcx-cli jlink` 和 `mcx-cli flash` 会停止并显示 [NXP 开发板文档](https://mcuxpresso.nxp.com/mcuxsdk/latest/boards/index.html)。更换 J-Link 版本后，重新导出工程可按新版本的设备列表重新匹配。

`mcx-cli flash` 使用 `loadfile` 加载当前 ELF，不执行整片擦除。BLE / Wi-Fi 例程所需的无线固件请按帮助中列出的 SDK 文档单独确认和烧录。

进入导出目录（或其任意子目录，以 `<board>_<example>_sta` 为例）：

### 通用 `mcx-cli` 工程子命令（Windows / Linux / WSL2）

```bash
mcx-cli info                   # 查看工程信息、编译方法、J-Link 烧录命令与开发板文档
mcx-cli build [-r]             # 智能编译（已有 build.ninja 直接调 ninja；改 .ld 后加 -r/--reconfigure 生效，支持 -j N）
mcx-cli clean                  # 清理构建产物（通配清理所有 build / build_* 构建目录）
mcx-cli size [-c <CFG>]        # 查看 Flash / RAM 占用汇总及各段大小（多构建配置自动选最新，或用 -c 指定）
mcx-cli bin [-c <CFG>]         # 将当前 ELF 转换为 BIN 文件
mcx-cli jlink [-c <CFG>]       # 一键生成 flash.jlink 烧录脚本并提示调用指令（支持 --sn / --reset-sn）
mcx-cli flash [-c <CFG>]       # 生成 flash.jlink 并直接调用 J-Link 烧录（WSL2 自动调用 Windows JLink.exe）
mcx-cli set-sdk <PATH>         # 更新 repo / freestanding 工程绑定的 SDK 路径并同步构建脚本与 VS Code/CMakePresets
mcx-cli mem [--check]          # 在当前终端交互编辑 .ld（hjkl/方向键, i+ESC, u撤销/U一键还原, :w/:wq/:x/:q/:q!）
mcx-cli migrate [--sdk <PATH>] # 将旧版工程迁移至 .mcx-project.json（传 --sdk 时同步更新脚本与 IDE 预设）
```

> 以上子命令通过向上查找 `.mcx-project.json` 定位当前工程，**仅在导出工程目录内可用**；未安装 `mcx-cli` 的机器仍可直接运行 `build_debug.sh` / `build_debug.bat`、`build_release` 与 `clean` 脚本独立编译。

### 独立构建脚本（不依赖 `mcx-cli`）

- **Linux / WSL2**：`./build_debug.sh` / `./build_release.sh` / `./clean.sh`
- **Windows**：`build_debug.bat` / `build_release.bat` / `clean.bat`

> **Windows 环境变量提示**：直接运行 `mcx-cli size` / `mcx-cli bin` 时，若工具链命令不在当前 `PATH` 中，命令会自动探测并临时注入 `%ARMGCC_DIR%\bin`；若需在终端直接手动调用 `arm-none-eabi-objcopy` / `arm-none-eabi-size`，请将 `%ARMGCC_DIR%\bin` 加入 Windows `PATH`（或按导出结束提示配置 `ARMGCC_DIR` 与临时 `PATH`）。

> **增量编译小技巧**：SDK 原生的 `standalone` 构建脚本每次运行都会清空 `CMakeFiles` 并重新运行 `cmake`。首次运行完 `build_debug.sh` / `build_debug.bat` 后，日常修改代码只需直接执行 `ninja -j24` 即可快速增量编译。

---

## 仓库结构

```text
mcx-cli/
├── mcx_cli/
│   ├── __init__.py          # 包版本信息
│   ├── __main__.py          # python -m mcx_cli 入口
│   ├── models.py            # 全局常量、主题预设与核心数据模型 (SdkInfo/ExampleInfo/AppConfig/ExportPlan)
│   ├── utils.py             # 跨平台原子文件写入与 WSL2/Windows 路径转换辅助函数
│   ├── toolchain.py         # ArmGCC/Ruby/CMake/Ninja 环境组装与 J-Link 统一探测
│   ├── config.py            # 用户全局配置 (~/.mcx-cli/config.json) 容错读取与原子持久化
│   ├── config_tui.py        # ~/.mcx-cli/config.json Vim 风格终端配置编辑器 (mcx-cli config)
│   ├── sdk_index.py         # SDK 扫描、example.yml 解析、SQLite 缓存指纹与模糊匹配
│   ├── tui_base.py          # Curses CJK 宽字符排版、自动换行与 Windows PDCurses 渲染补偿
│   ├── wizard_tui.py        # 6 步交互式工程导出向导与实时配色预览 TUI
│   ├── exporter.py          # WestApp 导出执行、双端 (.sh/.bat) 构建脚本、VS Code 预设与 Git 基线生成
│   ├── project.py           # 导出工程元数据 (.mcx-project.json)、旧工程迁移与 SDK/IDE 路径同步
│   ├── ops.py               # 工程级跨平台命令实现 (info/size/bin/jlink/flash/set-sdk/build/clean)
│   ├── linker.py            # 链接脚本 (.ld) 解析、SDK 硬件边界校验与安全写回引擎
│   ├── mem_tui.py           # Flash/RAM 内存布局检查与 Vim 风格终端表格编辑器
│   └── cli.py               # CLI 参数解析与顶层命令路由
├── tests/                   # 标准库 unittest 自动化回归测试集
├── scripts/
│   └── setup_env.sh         # Linux / WSL2 一键工具链部署脚本（随 .whl 打包，可通过 mcx-cli setup-env 调用）
├── pyproject.toml           # PEP 621 / Hatchling 打包配置（支持跨平台 .whl）
├── LICENSE                  # MIT 开源许可证
├── CHANGELOG.md             # 版本变更日志
├── ENV_SETUP.md             # Linux/WSL2 详细环境部署与 Windows 极简配置说明
└── README.md                # 本使用说明
```

---

## License

本项目采用 [MIT License](https://gitlab.com/solonobita/mcx-cli/-/blob/main/LICENSE) 开源；执行 `.ld` 链接脚本修改与 J-Link 烧录操作前，请结合目标 MCU 硬件手册自行核对存储器边界与固件配置。
