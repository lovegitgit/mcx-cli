# Changelog

All notable changes to `mcx-cli` are documented in this file.

## [0.2.1rc1] - 2026-12-30

### Fixed & Improved
- **多 J-Link 探针未绑定序列号烧录修复**：仅在绑定序列号（`-SelectEmuBySN` / `.jlink_sn`）时向 J-Link Commander 传递 `-NoGui 1`，避免多台探针同时连接且未绑定或清除 `.jlink_sn` 时直接失败退出（支持弹出/触发多设备选择并重新写入 `.jlink_sn`）。
- **Windows / WSL2 共享 SDK 索引缓存互通**：修复 `_sdk_cache_fingerprint` 中目录 `st_size`（NTFS `0` 与 WSL2 9P `4096` 差异）及纳秒级 `st_mtime_ns` 跨端不一致导致的 `.mcx_cli_index.db` 重复全量重建问题，改为忽略目录 `st_size` 并以整数秒计算 `mtime`。
- **文档与仓库链接修正**：将 `pyproject.toml` `[project.urls]` 切换为 GitLab（`solonobita/mcx-cli`），并在 `README.md` 恢复 `ENV_SETUP.md` 与 `LICENSE` 绝对 GitLab 链接以避免 PyPI 页面 404。

## [0.2.0] - 2026-12-30

### Added
- **工程级跨平台子命令体系**：移除旧版 `help.sh` / `help.bat` 维护成本，通过 `.mcx-project.json` 统一提供 `info`、`build`（`build.ninja` 快速增量编译 + `-r/--reconfigure` 重配）、`clean`、`size`、`bin`、`jlink`、`flash`（实时烧录进度与 `.jlink_sn` 序列号持久化）及 `set-sdk`。
- **`mcx-cli mem` Vim 风格终端内存布局编辑器**：支持解析带 C 预处理宏的 `.ld` 链接脚本，自动依据 SDK `chip.yml` / features 头文件校验 Flash/RAM 边界与扇区对齐，支持 `hjkl`/方向键、`i`/`ESC` 单元格原地编辑、Length↔End 双向反推、Attr 箭头选择、增删分区、`u`/`Ctrl+R`/`U` 撤销还原、`:w`/`:wq`/`:x`/`:q`/`:q!`/`:e!` 保格式写回，以及保存后自动清理过期 `linker.ld` 与 `.elf`。
- **`mcx-cli config` Vim 风格配置管理器**：提供交互式 TUI 编辑 `~/.mcx-cli/config.json`（含 `theme`/`colors.*` 实时配色预览、新增/移除 `sdk_search_paths`、`:w`/`:wq`/`:x` 延迟校验落盘），以及 `--show`、`--path` 非交互查询入口。
- **`mcx-cli migrate` 旧工程迁移**：自动识别旧版 `mcx-cli` 导出工程的 `help.md` / `help.sh` / `help.bat` / `build_debug.*` / `CMakeLists.txt` 并生成 `.mcx-project.json`；传入 `--sdk` 时同步更新构建脚本与 IDE 预设。
- **多构建配置 (`--config` / `-c`) 全链路支持**：导出向导 Step 6 支持按 `[c]` 选择 SDK YAML 中的构建配置（如 `release`、`flexspi_nor_debug`），`size` / `bin` / `jlink` / `flash` 新增 `-c/--config` 并在默认模式下优先选用最新编译 `.elf`。
- **Linux ARM64 (`aarch64`) 工具链部署与协议补齐**：`scripts/setup_env.sh` 与 `ENV_SETUP.md` 补充 `aarch64` 原生 CMake/Ninja/ArmGCC 适配及 Windows on ARM 说明；根目录新增标准 MIT `LICENSE` 与回归单元测试集 (`tests/`)。

### Fixed & Improved
- **双平台构建脚本同时导出**：无论在 Windows 还是 Linux/WSL2 导出，均同时生成/增强 `.sh`（LF + `arm-gnu-toolchain-*` 动态探测）与 `.bat`（CRLF）构建清理脚本；`clean` 通配清理全部 `build_*` 目录。
- **`set-sdk` 完整同步 IDE 预设**：同步更新 `CMakePresets.json`、`mcux_include.json`、`.vscode/mcuxpresso-tools.json`、`.vscode/settings.json` 及 `build_*.sh/.bat`。
- **跨平台路径与 J-Link 探测统一**：修复 `wsl_to_win_path` 软链接未解析与盘符大小写不一致问题；统一导出期与烧录期 J-Link 探测（支持 `~/.bashrc` `alias jlink` 与排除 OpenJDK `jlink`）。
- **配置容错与非空目录安全保护**：`load_config` 改为字段级容错、原子写盘，`mcx-cli init --theme/-j/...` 支持单项非交互更新；`--force` 复用既有非空目录时跳过自动 `git init` / `git commit` 防止误提交无关文件；SQLite 索引引入 `.git/HEAD` 组合指纹失效机制；`mcx-cli --check` 通用化自检并修复缺失核心依赖时的退出码。
- **模块化重构**：将原 `cli.py` 单体拆分为 `models.py`、`config.py`、`sdk_index.py`、`tui_base.py`、`wizard_tui.py`、`exporter.py`、`toolchain.py`、`config_tui.py` 等分层模块。

## [0.1.4] - 2026-12-25

### Added
- 新增 `mcx-cli export` 非交互一键导出子命令，并在导出前后打印可直接复现的命令行参数。
- 将 `scripts/setup_env.sh` 随 `.whl` 打包并新增 `mcx-cli setup-env` 入口，SDK `requirements.txt` 改为按需可选。

## [0.1.3] - 2026-12-24

### Added
- 首次烧录成功自动保存 J-Link 序列号至 `.jlink_sn`，多调试器接入时自动复用并支持回退。
- 导出后首笔基线 Git 提交信息补充 SDK 名称与版本号。

### Fixed
- 优化导出工程 `.gitignore` 模板，覆盖任意层级构建产物并统一 LF 换行。

## [0.1.2] - 2026-12-18

### Fixed
- 优化基于 SDK metadata 与 `ExpDevList` 的 J-Link Device 名称推导与匹配逻辑。

## [0.1.1] - 2026-12-17

### Added
- 通过 `WestApp` Python API 同进程调用 `west`，规范顶层依赖导入。
- 优化示例 `brief` 多行简介展示，补充 J-Link 烧录辅助说明与脚本生成。

## [0.1.0] - 2026-12-12

### Added
- 初始版本发布：支持 NXP MCUXpresso SDK 扫描、SQLite 例程缓存、6 步 Curses TUI 导出向导、`repo` / `freestanding` / `standalone` 三模式导出、主题配置与自动 Git 基线。
