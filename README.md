# dux-kidult226-pacman

KIDult226 Dux 通用 Arch Linux 软件包源，同时承载 **aarch64（arm64）** 与 **x86_64** 两个架构。

> **正式软件源已启动 / Official repository is live:** 首个正式快照 [`dux-snapshot-2027.01.02`](https://github.com/KIDult2226/dux-kidult226-pacman/releases/tag/dux-snapshot-2027.01.02) 已发布为 `latest`，包含 aarch64 + x86_64 各 8 个桌面包（7 个 desktop-env-forks 桌面栈包 + Dux Gallery 0.1.3），分别使用 `dux-aarch64.db` 与 `dux-x86_64.db`；全部包、索引、`SHA256SUMS` 与 `snapshot-manifest.json` 均由仓库现有签名子密钥签名。最新快照（`dux-snapshot-2027.01.07` 起）随附已签名的 `dux-repo-migrate.py`、更新后的双语指南 `MIGRATION.md`（含新安装 rootfs 与旧系统迁移两条路径）、`dux-kidult226-pacman.asc` 与 `y900-pacman.asc`。旧的 `candidate-2027.01.01.4` 仅为历史验证，不进入 `latest`。
>
> **从已安装系统迁移 / Migrating an installed system:** 阅读 [中英双语迁移指南 MIGRATION.md](MIGRATION.md)（includes complete English section）。先核对下方公钥指纹并用 `pacman-key --lsign-key` 建立信任，再运行 `python3 dux-repo-migrate.py plan`；不要关闭签名校验或加入 `TrustAll`。
>
> 后续快照由 `.github/workflows/publish-snapshot.yml` 依据固定 `snapshot-sources.json` 和 `release-extras/` 构建并签名：`gh workflow run publish-snapshot.yml -R KIDult2226/dux-kidult226-pacman -f release_tag=<tag>`。

## 范围

- 通用桌面：niri、Dux Shell、Dux Files、虚拟键盘、Zones、Quickshell、Dux Qt Runtime。
- 通用应用与插件：Dux Gallery、Mark Shot、PiliPlus、Kitty、GNOME Clocks、传输架、手写输入等。
- 不包含 Y900 专用驱动、固件、电源/相机策略及当前带板级补丁的 DroidLoom；这些由 [`KIDult2226/y900-pacman`](https://github.com/KIDult2226/y900-pacman) 分发。
- 官方 Arch Linux / ALARM 源继续承担系统基础包；本仓库只补充 Dux 通用包。

## 包清单

见 [`catalog/packages.tsv`](catalog/packages.tsv)（当前含 28 个基线候选）。`x86_64 处理` 列标明每个候选是共享原生 `any` 包、需原生 x86_64 构建，或仅 Y900 使用的设备包（设备包不进入本仓库）。候选数量包含待审核/待构建项，不等于已发布。

基线冻结详情与整体双仓库设计见 [Y900 移植主仓库](https://github.com/KIDult2226/Y900-13-TB522FU-Linux-Mainline)。

## 目标 pacman 配置（尚未启用）

同一个 GitHub Release 分别发布 `dux-aarch64.db` 与 `dux-x86_64.db`，两个数据库独立签名；客户端只启用与自身架构对应的源节。不要同时启用两个架构源节，也不要把 arm64 包加入 x86_64 数据库。

```ini
# aarch64 设备
[dux-aarch64]
SigLevel = PackageRequired DatabaseRequired TrustedOnly
Include = /etc/pacman.d/dux-aarch64.mirrors
```

```ini
# x86_64 设备
[dux-x86_64]
SigLevel = PackageRequired DatabaseRequired TrustedOnly
Include = /etc/pacman.d/dux-x86_64.mirrors
```

镜像列表文件的目标内容（占位，待迁移包发布后启用）：

```ini
# /etc/pacman.d/dux-aarch64.mirrors 或 /etc/pacman.d/dux-x86_64.mirrors
Server = https://github.com/KIDult2226/dux-kidult226-pacman/releases/latest/download
```

未来境内镜像只替换/补充对应 architectures 的镜像列表，不改变源节名，也不需要用户第二次改 `pacman.conf`。镜像必须原样复制签名、索引和包文件，禁止在镜像侧重跑 `repo-add`。

## 签名公钥

- 主密钥指纹：`9EF89E1A74CF61579F5C2D1A8A1D43BE97D62A27`
- UID：`KIDult226 <kidult226@gmail.com>`（Ed25519，至 2036-12-29 UTC）
- 公钥文件：[`keys/dux-kidult226-pacman.asc`](keys/dux-kidult226-pacman.asc)
- 独立核对说明：[主仓库签名方案](https://github.com/KIDult2226/Y900-13-TB522FU-Linux-Mainline/blob/main/docs/pacman/SIGNING.md)

GitHub Actions 仅配置签名子密钥（Secret `DUX_PACMAN_SIGNING_KEY` / `DUX_PACMAN_SIGNING_PASSPHRASE`）；主私钥、恢复备份、撤销证书和口令保存在维护者 NAS 离线目录。`.github/workflows/sign-release.yml` 可对已有候选 Release 资产签名并上传 `.sig` 与 `signature-manifest.json`。

## 构建与发布约束

- 编译只在 GitHub-hosted 原生 runner 上进行，由各上游源码仓库维护配方与构建；Y900 平板永不编译。
- 每个包只允许一个生产者；跨架构原生 `any` 包只构建一次并在两库间共享同一文件名与摘要。
- 发布前必须校验包元数据、架构、SHA-256、数据库签名、逐架构依赖闭包和匿名下载；任何架构未就绪时保留其上一份可用索引，不发空库。
- 许可证、隐私和再分发审核通过前，不把第三方/私有软件包加入公开索引或镜像。
