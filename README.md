# ShipPilot · 农特产品电商发货留证与退货风控系统

**WH1 1.2.0 是硬件接入前的隔离试运行版。** 发货端和退货端用同一个测试编号演练包裹交接，主管可以查到两笔独立回执，再从中央台账下载原件。当前只使用模拟设备、隔离订单和本机联网演练。未接通正式电商交易、库存或退款，未通过真实仓库验收。

## 从哪里开始

| 目标 | 入口 |
| --- | --- |
| 体验产品 | 使用已交付的 Windows x64 安装包，按[岗位操作手册](docs/全链路试运行与交接.md)完成单机演练。安装器单独交付，未存入 Git |
| 接手开发 | 先看[接口、数据库和恢复说明](docs/全链路开发与复验.md)，再按下方步骤配置环境 |
| 核对历史 | [1.2.0 交付源码](https://github.com/aiden-web3qa/ShipPilot/tree/v1.2.0)保留 3,760 个原始文件。[历次开发说明](HISTORY.md)按版本介绍早期功能 |
| 查验结果 | [第一阶段验收记录](docs/验收归档/第一阶段/README.md)和[逐项结果表](docs/验收归档/第一阶段/checks.csv)列出本机测试、首次失败及复测范围 |
| 复现问题 | [运行回归](docs/开发与回归.md)或在私有 Issues 中填写缺陷模板。只附可复现的合成样本 |

## 在 Windows 开发机运行

使用较短的本地目录，准备 64 位 Windows、Python 3.12、Node.js 24 和 Chrome。先安装 Git 并登录有读取权限的 GitHub 账号。在 PowerShell 中执行以下命令。首次安装依赖需要联网。

~~~powershell
git clone https://github.com/aiden-web3qa/ShipPilot.git
Set-Location ShipPilot
git switch develop
.\prepare.cmd
npm.cmd install --prefix .local --ignore-scripts --no-audit --no-fund --no-save playwright@1.62.1
.\verify-baseline.cmd --mode fast
~~~

每一步成功后再继续。若系统找不到 Python 3.12，可将环境变量 `P1_PYTHON` 指向对应的 python.exe 后重新运行 prepare.cmd。若开发机已设置 P1_PG_BIN，prepare.cmd 可能跳过 Node 依赖安装。这种情况下还需运行 `npm.cmd ci --ignore-scripts --no-audit --no-fund`。

快速验证会重建界面，执行验收工具自测，随后核对 271 项自动化和两组原片界面检查。终端打印每组结果，明细保存在本地 artifacts 下。运行全部用例请用 `.\verify-baseline.cmd --mode full`。

需要打开产品时运行 `.\start.cmd`，在启动窗口所示的本地地址初始化管理员和岗位账号。首次练习使用未占用的测试编号，依次完成模拟发货、收件、拆包、分项称重和主管复核。请勿使用真实个人信息。

## 协作约定

main 保留通过核验的改动，develop 用于日常集成。v1.2.0 固定在最初交付的提交，后续修复另行提交。开发依赖、现场配置、账号凭据和工作台数据留在受控环境中。仓库里的演练图片、录像和日志用于复现历史测试。
