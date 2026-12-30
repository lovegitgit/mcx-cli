# MCX-CLI 编译环境部署指南

本文档重点说明 **Linux / WSL2 (Ubuntu)** 环境下 NXP MCUXpresso SDK 命令行编译与工程导出工具链的完整部署流程（提供一键脚本与手动编译两种方式）。Windows 环境在文末简要说明。

---

## 1. 组件与版本要求（Linux / WSL2）

| 组件 | 推荐 / 已验证版本 | 最低要求 | 用途说明 |
| :--- | :--- | :--- | :--- |
| **OS** | Ubuntu (WSL2 / 原生 Linux) | Linux x86_64 / aarch64 | 构建宿主环境 |
| **Arm GNU Toolchain** | `14.2.Rel1` (`gcc 14.2.1`) | 随 SDK 版本而定 | 交叉编译器 (`arm-none-eabi-gcc`) |
| **Python** | `3.10+` / `3.11.4` (`pyenv`) | `>= 3.10` | 运行 `mcx-cli`、`west`、Kconfig（`west` 依赖 `Path.is_relative_to`，不可用 3.8） |
| **West** | `v1.5.0` | `>= 1.2` | MCUXpresso SDK 构建与工程导出核心 |
| **CMake** | 原生 `3.30.x` / `3.31.x` | `>= 3.20` | 构建系统生成（`CMakePresets.json` v7 建议 `>= 3.27`；避开 4.x 破坏性变更） |
| **Ninja** | `1.12.1` | `>= 1.12.0` | 并行构建器（`< 1.12` 会触发 SDK 警告或异常） |
| **Ruby** | `3.2.6` + `libyaml 0.2.5` | `>= 3.1.2` | `standalone_project` 独立工程生成器必需 |
| **Ruby Gems** | `deep_merge`, `nokogiri`, `logger`, `psych` | 匹配 Ruby 3.2 | SDK `project_generator` 依赖 |

---

## 2. Linux / WSL2 自动化部署（推荐）

如你希望快速配置整套 Linux / WSL2 工具链，仓库提供了幂等部署脚本 [scripts/setup_env.sh](scripts/setup_env.sh)，默认行为：
- 若系统存在 `pyenv`，优先复用已有 `>= 3.10` 版本（或自动安装 `3.11.4`）并设为 `pyenv global`；
- 在 `/tmp` 中下载和源码编译，默认将二进制安装到 `/usr/local/bin`；
- Arm GNU Toolchain 解压至 `~/opt/`；
- 自动配置 `~/.bashrc` 环境变量，并安装当前 `mcx-cli` 包。

```bash
# 1. 预览将执行的检查与安装动作（不做任何系统修改）
./scripts/setup_env.sh --dry-run

# 2. 执行默认一键部署
./scripts/setup_env.sh

# 3. 可选参数：指定 Python 版本，或按需额外安装 SDK requirements.txt（默认不安装）
./scripts/setup_env.sh --python-version 3.11.4 --install-sdk-reqs --sdk-dir /mnt/d/NXP/SDK/SDK_26_03_00_KW47-LOC

# 4. 让新环境变量在当前终端生效
source ~/.bashrc
```

---

## 3. Linux / WSL2 手动配置与源码编译（完全可控）

如需逐项手动控制工具链版本与安装目录，可按以下 7 步完成部署：

### 3.1 系统基础依赖

```bash
sudo apt update
sudo apt install -y \
  git curl wget unzip xz-utils \
  build-essential pkg-config autoconf bison flex \
  libssl-dev zlib1g-dev libreadline-dev libffi-dev \
  libncurses5-dev libncursesw5-dev libxml2-dev libxslt1-dev
```

### 3.2 安装 Arm GNU Toolchain `14.2.Rel1`

下载官方 `arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi.tar.xz`（ARM64 / `aarch64` 主机替换为 `arm-gnu-toolchain-14.2.rel1-aarch64-arm-none-eabi.tar.xz`）并解压到 `~/opt/`：

```bash
mkdir -p ~/opt
cd ~/opt
wget https://developer.arm.com/-/media/Files/downloads/gnu/14.2.rel1/binrel/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi.tar.xz
tar -xf arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi.tar.xz
rm -f arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi.tar.xz

# 验证
~/opt/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi/bin/arm-none-eabi-gcc --version
```

### 3.3 配置 Python `>= 3.10`（建议 `pyenv`）与 `west`

```bash
# 若系统 python3 < 3.10，建议通过 pyenv 安装并设为 global：
# pyenv install 3.11.4 && pyenv global 3.11.4

python3 -m pip install --upgrade pip
python3 -m pip install west PyYAML

# 安装 SDK 声明的 Python 依赖（以实际 SDK 路径为准）
python3 -m pip install -r /mnt/d/NXP/SDK/SDK_26_03_00_KW47-LOC/mcuxsdk/scripts/requirements.txt
```

> **注意**：`mcx-cli` 内部在导出阶段通过 `WestApp` Python API 在同进程直接调用当前 Python 3.10+ 环境的 `west`，避免误调用 `~/.local/bin/west` 残留的旧版 Python 3.8 脚本。

### 3.4 安装原生 CMake（`3.30.x` / `3.31.x`）与 Ninja（`1.12.1`）

> ARM64 / `aarch64` 主机请将下方的 `cmake-3.31.12-linux-x86_64.tar.gz` 替换为 `cmake-3.31.12-linux-aarch64.tar.gz`，`ninja-linux.zip` 替换为 `ninja-linux-aarch64.zip`。

```bash
# 1. 安装原生 CMake 二进制到 /usr/local（避开 Ubuntu 20.04 旧版 3.16.3，也与 pyenv 解耦）
wget -q https://github.com/Kitware/CMake/releases/download/v3.31.12/cmake-3.31.12-linux-x86_64.tar.gz -O /tmp/cmake.tar.gz
sudo tar -xzf /tmp/cmake.tar.gz --strip-components=1 -C /usr/local
rm -f /tmp/cmake.tar.gz

# 2. 安装 Ninja 1.12.1 到 /usr/local/bin（或 ~/.local/bin）
mkdir -p /tmp/ninja_install
cd /tmp/ninja_install
wget https://github.com/ninja-build/ninja/releases/download/v1.12.1/ninja-linux.zip
unzip -o ninja-linux.zip
sudo install -m 0755 ninja /usr/local/bin/ninja
rm -rf /tmp/ninja_install
```

### 3.5 源码编译安装 `libyaml-0.2.5` + `Ruby 3.2.6`（`standalone` 模式必需）

Ubuntu 20.04/22.04 官方源自带 Ruby 低于 SDK 要求的 `3.1.2`，需在 `/tmp` 中源码编译安装：

```bash
# 1. 编译安装 libyaml 0.2.5
mkdir -p /tmp/ruby_build
cd /tmp/ruby_build
wget https://pyyaml.org/download/libyaml/yaml-0.2.5.tar.gz
tar -xf yaml-0.2.5.tar.gz
cd yaml-0.2.5
./configure --prefix=/usr/local
make -j"$(nproc)"
sudo make install

# 2. 编译安装 Ruby 3.2.6
cd /tmp/ruby_build
wget https://cache.ruby-lang.org/pub/ruby/3.2/ruby-3.2.6.tar.gz
tar -xf ruby-3.2.6.tar.gz
cd ruby-3.2.6
./configure --prefix=/usr/local --with-libyaml-dir=/usr/local --disable-install-doc
make -j"$(nproc)"
sudo make install
sudo ldconfig
cd ~ && rm -rf /tmp/ruby_build

# 3. 安装 standalone_project 依赖的 gems
sudo gem install --no-document deep_merge nokogiri logger psych
```

> 若无 `sudo` 权限，可将上述 `--prefix` 改为 `$HOME/opt/libyaml` 和 `$HOME/opt/ruby-3.2.6`（`--with-libyaml-dir="$HOME/opt/libyaml"`），并把 `$HOME/opt/ruby-3.2.6/bin` 加入 `PATH`。

### 3.6 卸载旧版本工具（可选清理）

```bash
sudo apt remove -y ninja-build ruby ruby-dev
sudo apt autoremove -y
rm -f ~/.local/bin/west
```

### 3.7 配置 `~/.bashrc` 环境变量与验证

在 `~/.bashrc` 末尾加入以下配置并执行 `source ~/.bashrc`：

```bash
# MCUXpresso Toolchain & Tools
export ARMGCC_DIR="$HOME/opt/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi"
export PATH="$HOME/.pyenv/shims:$ARMGCC_DIR/bin:$HOME/.local/bin:$PATH"
```

安装 `mcx-cli` 后运行自检确认全部工具就绪：

```bash
mcx-cli --check
```

### 3.8 WSL2 性能建议

- 尽量将导出的工程目录放在 WSL2 原生 ext4 文件系统下（例如 `~/workspace/`），避免在 `/mnt/d/...` 等 9P 跨盘目录执行大量小文件编译，编译速度通常可提升 **5~20 倍**。

---

## 4. Windows 环境部署（极简方式）

Windows 端无需手动编译工具链，直接下载并运行 NXP 官方 **MCUXpresso Installer** 安装所需工具链组件（Arm GNU Toolchain、CMake、Ninja、Ruby 等）即可。

> **Windows on ARM (WoA) 说明**：NXP 目前暂未提供原生 Windows ARM64 版 MCUXpresso Installer，在 Snapdragon 等 WoA 设备上安装程序及工具链会通过 Windows 内置 x64 转译层（Prism）运行；如追求原生编译性能，建议在该类设备的 **WSL2 (`aarch64`)** 中运行 `mcx-cli setup-env` 部署原生 ARM64 工具链。

**需要手动补配的环境变量**：MCUXpresso Installer **不会自动配置 `ARMGCC_DIR`**，也未做说明；如需在命令行编译、手动使用 `arm-none-eabi-objcopy` 转 `.bin` 或使用 `arm-none-eabi-size` 查看 Flash/RAM 占用，请配置 `ARMGCC_DIR` 并把 `%ARMGCC_DIR%\bin` 加入 `PATH`（通常位于 `%USERPROFILE%\.mcuxpressotools\arm-gnu-toolchain-*`）：

1. **永久配置（推荐）**：

```bat
setx ARMGCC_DIR "C:\Users\<用户名>\.mcuxpressotools\arm-gnu-toolchain-14.2.rel1-mingw-w64-x86_64-arm-none-eabi"
```

并在 Windows「编辑系统环境变量 -> `Path`」中新增 `%ARMGCC_DIR%\bin`（设置后重开终端生效）。

2. **当前终端临时生效（用于转 `.bin` / 查看占用等）**：

```powershell
# PowerShell
$env:ARMGCC_DIR = "C:\Users\<用户名>\.mcuxpressotools\arm-gnu-toolchain-14.2.rel1-mingw-w64-x86_64-arm-none-eabi"
$env:PATH = "$env:ARMGCC_DIR\bin;$env:PATH"
```

```bat
REM CMD
set "ARMGCC_DIR=C:\Users\<用户名>\.mcuxpressotools\arm-gnu-toolchain-14.2.rel1-mingw-w64-x86_64-arm-none-eabi"
set "PATH=%ARMGCC_DIR%\bin;%PATH%"
```

> 工程生成的 `build_debug.bat` 以及 `mcx-cli size` / `mcx-cli bin` 会在检测到工具链命令不在当前 `PATH` 时，自动尝试探测 `%USERPROFILE%\.mcuxpressotools\arm-gnu-toolchain-*` 并临时注入 `%ARMGCC_DIR%\bin`。
