# ShipPilot · 农特产品电商发货留证与退货风控系统

**当前源码为 WH1 1.4.0，已交付的 Windows 安装包仍为 1.2.0。** 五个岗位可在同一张订单内交接发货与退货原片，核对分项重量，补交售后材料，复核差异并经审批下载内部申诉包。原工位的业务记录保留原判定。

**真实硬件尚未接入，真实仓库尚未验收。** 本版使用模拟设备和隔离订单，未接通正式电商交易、库存、退款或云端识别。测试数据不含真实买家信息。

## 从哪里开始

| 目标 | 入口 |
| --- | --- |
| 走完 1.4.0 证据交接 | 按[从订单查原片，按售后单核对证据](docs/订单原片与售后证据.md)完成一张新单，核对下载及撤回结果 |
| 熟悉订单中心 | 按下方步骤准备源码环境，使用单独的 Windows 测试用户登录，参照[订单中心与模拟经营](docs/订单中心与模拟经营.md)复现五个岗位交接和八种售后场景 |
| 体验 1.2.0 原片查验 | 使用已交付的 Windows x64 安装包，按[岗位操作手册](docs/全链路试运行与交接.md)完成单机演练。安装器单独交付，未存入 Git |
| 接手开发 | 先看[接口、数据库和恢复说明](docs/全链路开发与复验.md)，再按下方步骤配置环境 |
| 核对历史 | [1.2.0 交付源码](https://github.com/aiden-web3qa/ShipPilot/tree/v1.2.0)保留 3,760 个原始文件。[历次开发说明](HISTORY.md)按版本介绍早期功能 |
| 查验本轮结果 | [第三阶段验收记录](docs/验收归档/第三阶段/README.md)和[逐项结果表](docs/验收归档/第三阶段/checks.csv)分别列出历史回归和本轮新增验收 |
| 查验订单基准 | [第二阶段验收记录](docs/验收归档/第二阶段/README.md)和[逐项结果表](docs/验收归档/第二阶段/checks.csv)分别列出原基准、订单中心和验收工具自测 |
| 查验基准 | [第一阶段验收记录](docs/验收归档/第一阶段/README.md)和[逐项结果表](docs/验收归档/第一阶段/checks.csv)列出本机测试、首次失败及复测范围 |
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

快速验证会重建界面，执行验收工具自测，随后核对 271 项自动化和两组原片界面检查。终端打印每组结果，明细保存在本地 artifacts 下。完整回归请依次运行 `.\verify-baseline.cmd --mode full`、`.\verify-orders.cmd` 和 `.\verify-dossier.cmd`。订单专项验证 10 万笔模拟订单，证据专项在独立小样本库中执行双工位原片归档、补证、审批和离线核验。三条命令都要重建界面，请等前一条结束再运行下一条。

需要打开产品时运行 `.\start.cmd`，在启动窗口所示的本地地址初始化管理员和岗位账号。主管首次进入「管理后台 → 订单中心 → 模拟经营」，确认工位空闲后可生成数据。查找 `MO-00000001` 即可核对五斤苹果发出、三斤退回的样例。请勿使用真实个人信息。

## 协作约定

main 保留通过核验的改动，develop 用于日常集成。提交标题使用中文。v1.2.0 固定在最初交付的提交，后续修复另行提交。开发依赖、现场配置、账号凭据和工作台数据留在受控环境中。仓库里的演练图片、录像和日志用于复现历史测试。
