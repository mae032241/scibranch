# 安装 SciBranch

简体中文 | [English](INSTALL.md)

Linux 是基准宿主。本版源码也支持在 Apple Silicon macOS 上离线安装 thin 版本。原生 Windows 不支持，WSL2 未验证。

### 科研会话存储

标准 Codex 科研账号需要单独登录一次。请在运行科研任务的用户下执行，按浏览器提示登录 ChatGPT，再检查状态。源码环境可将下列 `scid-research` 替换为 `.venv/bin/scid-research`。

```sh
scid-research codex-login
scid-research codex-login --status
```

macOS 和 Linux 均默认使用独立凭据文件（`file`）。请像保护密码一样保护科研目录内的 `auth.json`。如需使用系统钥匙串，执行 `scid-research codex-login --store keyring`。请确认任务运行账号能访问已解锁的凭据服务，尤其是在 SSH 或后台服务环境中。可用 `scid-research codex-login --store file` 切回文件模式。

两种方式共用同一个科研目录、会话历史和 SQLite 索引。显式登录成功后记住选择，新实例使用新选择。`--status` 只检查登录。已准备的实例保留原认证方式。请在任务结束后切换。写入钥匙串时 Codex 可能清除文件凭据，若原实例需要文件登录，请使用 `--store file` 重新登录。

无浏览器时可使用 `scid-research codex-login --device-auth`。科研端不读取、复制或链接日常登录凭据。请保持 `XDG_STATE_HOME` 一致。原 Codex 目录仅提供托管策略。若显式设置了 `policies.resume.native_home`，两个命令均加 `--native-home <同一绝对路径>`。旧的共享登录实例需重新准备。Pi 沿用自己的认证目录。

新实例使用 `$XDG_STATE_HOME/scidiscovery/sessions/`，默认位于 `~/.local/state/scidiscovery/sessions/`。如需更改，请在登录前设置绝对路径，并与实例、公开输入、项目和任务可写目录分开。标准 Codex 在 `codex/` 下保存科研线程与 SQLite 索引，Pi 按实例在 `pi/` 下保存会话。两者的私有目录权限均为 `0700`。升级和删除实例均保留这些记录。已有历史不会自动迁移。

### macOS 运行条件

macOS 必须安装 `psutil>=6,<8`。建议使用 Python 3.12 和 APFS 等本地文件系统。
持久化写入依赖 `F_FULLFSYNC`。Python 缺少 `F_OFD_GETLK` 时，无法被动观测锁。
请在能读取系统启动 UUID 的终端中运行。

- 项目快照和代码版本依次在 `/opt/homebrew/opt/git/bin`、`/usr/local/opt/git/bin` 和系统默认搜索路径查找 Git，不读取当前终端的 `PATH`。请确保 Homebrew Git 或系统 Git 可用。由注册模块负责 Linux 只读挂载的启动器需要 Linux 宿主。
- Codex 需要兼容的原生沙箱，并核对实际启用的技能清单。本地 Python 实验支持 uv 管理的 CPython 3.12 及其符号链接虚拟环境，需要解释器绝对路径和 `/usr/bin/sandbox-exec`。仅当角色冻结的权限同时指定 `workspace-write` 和 `network = true` 时，才允许实验联网。
- 标准 Codex 各角色共用宿主基础工具。绑定 `exp` 时任务命令目录排在最前，随后是框架虚拟环境的 `bin`（如有）、基础 Python 的 `bin`、`/opt/homebrew/bin`、独立安装的 Apple Command Line Tools、`/usr/sbin`、`/sbin`、`/usr/local/bin` 和系统默认路径。任务不继承终端的完整 `PATH`。Codex 可只读访问所选 Python 环境及其基础运行时。如果虚拟环境通过 uv 管理的 `python/` 目录内的版本别名启动，Codex 还可只读访问该目录及其中的其他 Python 版本。请将凭据和私有文件放在这些目录之外。
- 沙箱只读开放系统工具及运行库、独立 Python 安装目录、`/opt/homebrew` 下的 `bin`、`opt`、`Cellar` 和 `/Library/Developer/CommandLineTools`。需要 Apple Git 和 Clang 时请安装独立命令行工具及其 SDK。框架根据安装情况设置 `DEVELOPER_DIR` 和 `SDKROOT`，角色可写 `work/` 时用它作为临时目录。PDF 工具可选装 `brew install poppler`。宿主工具不会安装进 Linux 实验容器，容器内运行的二进制文件需要面向目标平台构建。
- 新的本地 Python 调用若获准使用命名共享内存，父进程可用 `SharedMemory(name=os.environ["SCIBRANCH_SHM_NAME"], create=True, size=n)` 创建一个对象。子进程用同名打开，省略 `create=True`。各进程都要关闭句柄，父进程负责调用一次 `unlink()`。变量缺失表示本次调用没有该权限。授权不包括自动生成的名称、其他名称或命名信号量。
- Pi 仅适用于可信任务。`mac_pi_host` 使用当前用户的文件系统和网络权限，没有操作系统级隔离。只读是任务约定，两种模式均不提供完整原生作者证明。请在 Pi 自己的主目录中配置凭据，科研任务进程不继承 API 密钥环境变量。
- macOS 执行桥支持受管本地 Python、Docker 和旧版 Harbor 执行器。Docker 和 Harbor 使用 Linux 容器。Apple Silicon 仅支持原生 ARM64 镜像，不支持 amd64 转译。
- 使用独立的 Linux 虚拟机时钟时，宿主会在传输前和启动前各采样一次。第二次采样只能缩短执行时间。启动后暂停虚拟机仍可能使两端时钟偏离，仅凭回执迟到无法确定执行停止时间。探针被 SIGSYS 终止后不会降低保护重试。
- macOS 执行桥接受冻结的 TCAD 命令传输。请独立部署 Linux runner，凭据保留在操作员配置中。执行桥不提供本地求解器或 socket 守护进程。SSH 配置和旧 socket 限制见 [TCAD 插件](../plugins/tcad_artifact/README.md)。

### 准备宿主

SciBranch 安装器支持 `scid`、`scid-research` 与 `scid-experiment`，离线构建并发布应用与选定插件。
依赖须由操作员预先提供；安装不连接模型、创建科研实例或启动服务。
`SCID_DEPLOY_MODE` 仅接受 `thin`，其他值在修改文件前失败。

以当前用户安装，无需 `sudo` 或 root。推荐 Python 3.12，包支持 Python 3.10+。
预先提供带 pip 的 Python、[pyproject.toml](../pyproject.toml) 声明的运行依赖
（`cryptography>=42,<47`、`jsonschema>=4,<5`、`pydantic>=2,<3`、`packaging>=23,<27`，macOS 另需 `psutil>=6,<8`，Python 3.10 另需 `tomli>=2`），
以及安装/构建工具 `setuptools>=68` 和 `wheel`。

例如，一次性准备可复用的用户环境。此准备步骤可能下载依赖；离线环境须改用预先准备的本地包：

```sh
python3.12 -m venv "$HOME/.local/share/scidiscovery-python"
"$HOME/.local/share/scidiscovery-python/bin/python" -m pip install \
  'cryptography>=42,<47' 'jsonschema>=4,<5' 'pydantic>=2,<3' \
  'packaging>=23,<27' 'setuptools>=68' wheel "psutil>=6,<8; sys_platform == 'darwin'"
```

Linux 和 Apple Silicon macOS 使用同一套开发源码。以下命令选择 `dev`，省略分支会检出发布分支 `main`。

```sh
git clone --branch dev https://github.com/mae032241/scibranch.git
cd scibranch
```

`main` 承载现行产品，`dev` 用于继续开发，`maintenance/v0.1` 保留旧产品线。
选择历史版本前，先阅读[分支与标签规则](RELEASE.zh-CN.md#branches-and-tags)。

### 可选的科学计算依赖

在 Linux 和 macOS 上，标准宿主科研终端会优先从运行 SciBranch 的虚拟环境中查找 `python` 和 `python3`，再查找基础 Python。
可选依赖组 `science` 包含 NumPy、SciPy、Numba、pandas、SymPy、Matplotlib 和 Pillow。
请在启动任务前一次性准备好所需依赖。框架不会自动安装这些包，宿主依赖也不会改变 Docker 或 Harbor 镜像。

使用 uv 创建的 `.venv` 运行源码时，在仓库根目录执行以下命令（可能下载依赖）。

```sh
uv pip install --python .venv/bin/python -e '.[science]'
```

如果环境中已有 pip，也可以运行 `.venv/bin/python -m pip install -e '.[science]'`。

使用 thin 安装时，在上文准备的同一个 `SCID_PYTHON` 环境中单独补齐可选依赖。
将 `/path/to/wheels` 替换为本地目录，其中应包含适用于当前宿主和 Python 版本的所有依赖 wheel。

```sh
SCID_PYTHON="$HOME/.local/share/scidiscovery-python/bin/python"
"$SCID_PYTHON" - /path/to/wheels <<'PY'
import subprocess, sys
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
with open("pyproject.toml", "rb") as f:
    science = tomllib.load(f)["project"]["optional-dependencies"]["science"]
subprocess.run([sys.executable, "-m", "pip", "install", "--no-index",
                "--only-binary=:all:", "--find-links", sys.argv[1], *science], check=True)
PY
```

### 在 Linux 或 macOS 上安装核心

```sh
SCID_PYTHON="$HOME/.local/share/scidiscovery-python/bin/python" \
  bash deploy/install.sh --dry-run
SCID_PYTHON="$HOME/.local/share/scidiscovery-python/bin/python" \
  bash deploy/install.sh install
export PATH="$HOME/.local/bin:$PATH"
scid web --help
```

仅需核心时省略 `SCID_PLUGINS`；按需将 PATH export 保存到 shell 配置。
安装器使用离线 `--no-deps` 发布，本身不创建 venv。

不同科研工程复用同一套已安装框架和依赖环境；`SCID_PYTHON` 可选择已有基础 Python 或 venv，
新科学案例无需新建 venv、复制依赖或重装框架。显式选择既有 runtime，并在冻结实例使用期间保持不变；
Linux namespace launcher 只读挂载声明的 runtime 路径。新实例仍有明确根目录、准确原件和新预算，
复用环境不继承其他实例的科学状态或消费。干净包安装检查使用隔离安装验证分发内容，与科学 runtime 复用策略独立。

`SCID_PYTHON` 指定的控制 Python 与执行器 `run_argv[0]` 指定的科学 Python 可以使用不同的既有环境。
安装插件会检查插件声明的应用依赖，但不会补齐任意科研任务的数值或机器学习库。
任务所需库应通过 [`python_requirements`](RESEARCH_CONFIGURATION.md#scientific-python-dependencies--科学-python-依赖)
声明，并在准备实例前运行 `config-check`。

默认 `SCID_INSTALL_ROOT=$HOME/.local/share/scidiscovery`（包含 `site/` 和 `skills/`），
`SCID_BIN_ROOT=$HOME/.local/bin`，`SCID_BACKUP_ROOT=$HOME/.local/state/scidiscovery/install`。
安装时按需创建命令目录；`--dry-run` 只预检，不写文件。
Python 包名仍为 `scidiscovery`；包名、`scid` / `scid-*` 命令与这些安装路径不随 SciBranch 项目名称改变。
这些 `SCID_*` 路径可显式覆盖，须为规范绝对路径，并选择当前用户可写的目录。
核心提供 `local_execution:command`。
本版已移除 Cov 插件。升级时请使用未安装旧插件的干净环境，并从 `SCID_PLUGINS` 中去掉该插件。
如需核对已有调用，请保留原环境和回执。
在已有容器中运行受管实验，选择 `SCID_PLUGINS=docker_execution`。Harbor 评测宿主选择 `docker_execution,harbor_execution` 并安装对应 SDK。详见 [Docker 执行器](../plugins/docker_execution/README.md)。
`SCID_PLUGINS=tcad_artifact` 选择 TCAD，不再依赖曲线插件；不安装外部依赖。
安装器在发布前使用 `SCID_PYTHON` 核对 core 与所选插件的运行、构建依赖版本及 marker。
本次一起安装的包之间按源码版本核对，外部依赖按该解释器的已安装元数据核对；
生效的 extras 和直接 URL 依赖会明确拒绝，因为离线检查不能确认其完整依赖或来源。
发布前还实际导入 browser/UI，不下载外部依赖。仓库根目录 `skills/` 中随附的运行时 Skill
作为普通文件持久发布到 `$SCID_INSTALL_ROOT/skills`，
Skill 来源由实际 CLI 安装前缀自动定位，不支持 `[skills].root` 或 `SCID_SKILLS_ROOT` 覆盖；
pip 临时源码不是安装资源。发布 Skill 不会启用它们，须按角色或命名 Worker 显式选择集合。
图像能力按 Skill 的 `requirements.txt` 和 CLI preflight 提供 Pillow；只有 PDF 图像提取需要 Poppler pdfimages。
核心不要求图像依赖。
插件安装不证明 SSH、许可证或真实 solver 资格；远端 runner 的独立部署见[传输合同](tcad_transport_contract.md)。

安装发布 `scid`、`scid-research` 和 `scid-experiment`，不创建实例、预算、凭据、平台配置或服务。
首次 `install` 仍拒绝已有的包目录或命令。更新原安装时，先停止使用该安装的研究控制进程、
Worker 和 UI，再使用相同 Python、安装路径及明确的插件选择执行：

```sh
SCID_PYTHON="$HOME/.local/share/scidiscovery-python/bin/python" \
  bash deploy/install.sh reinstall
```

`bash deploy/reinstall.sh` 无参数默认执行同一原目录更新；显式传 `install` 仍表示首次安装。
更新先在临时目录构建并验证包和 Skill，再替换原来的 `site/`、`skills/` 及匹配本配置的命令。
发布失败恢复旧目录和命令，成功删除临时旧包；既有安装事务仅保留小型 wrapper 证据，
不要求新的永久安装目录。包目录旁的其他文件、科学 Python 环境和研究实例保持原样。
不完整安装、符号链接目标或其他配置拥有的命令会拒绝更新。
原有两个 wrapper 均匹配的薄安装可在 `scid` 路径不存在时补发新命令；
已有其他 owner 的 `scid`（含退役的旧命令）会保留并阻止发布，安装器不接管或删除它。
安装器不查找或停止运行中的写者；停止进程是操作步骤，部署锁不提供这一保证。

`bash deploy/install.sh status` 检查 wrapper 归属；`bash deploy/install.sh uninstall` 仅删除匹配当前配置的三个 wrapper，
保留包前缀和实例原件。发布失败沿既有事务回滚新 wrapper；意外出现的其他命令 owner 保留并报告。
这些命令不停止或修改用户主机上残存的旧服务，不删除数据库或历史成果。

安装后，`scid web` 在后台启动工作区管理并打印实际 URL；默认工作区在首次使用时准备。
已知工作区及各工作区显式登记的实例清单在 Web 重启后保留；
`scid web stop` 停止 Web，独立科研 runner 继续运行。
Web 生命周期、路径与端口见 [CLI 指南](ROOTLESS_CLI.zh-CN.md#web-工作区管理)，
实例、批准与恢复见同一指南的对应章节。
模型、执行环境与权限的准备见[配置参考](RESEARCH_CONFIGURATION.md)；
安装成功不证明真实模型、浏览器或求解器资格。模型/bootstrap 访问、科学执行环境须另行准备；
安装不启动研究。

科学配置、原件身份及冻结 Skill 选择与来源绑定属于实例；Skill 资产仍由安装前缀提供，
代码实现升级不承诺旧协议实例兼容。
