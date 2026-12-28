# ShipPilot · 农特产品电商发货留证与退货风控系统

**当前源码、服务器与 Windows x64 安装包统一为 WH1 1.8.0。** [打开云端工作台](https://api.hazelsight.work/)或按[安装与样本复核指南](docs/第七阶段样本库与客户端.md)在本机演练。主管可在「管理后台 → 业务样本库」载入 12 张模拟图。风控员独立复标，主管处理分歧并逐次确认送检。云端固定请求 6.3 Astra 极高推理。

**真实硬件尚未接入，真实仓库尚未验收。** 本版使用模拟设备和隔离订单，未接通正式电商交易、库存或退款。新安装默认关闭云端识别。服务器配置凭据后，调用会消耗供应商额度。识别结果不改变售后责任、运费或退款。

本轮没有真实业务照片。原有 4,770 项与新增 163 项均通过，详见[第七阶段验收记录](docs/验收归档/第七阶段/README.md)及[4,933 项清单](docs/验收归档/第七阶段/checks.csv)。真实模型对合成图的结果不能用于估计仓库识别率。远程访问请用 HTTPS，公网 HTTP 测试收到服务商备案提示。

## 从哪里开始

| 目标 | 入口 |
| --- | --- |
| 在已有网站的服务器部署 | 按[部署与运维手册](docs/服务器部署与运维.md)完成只读预检、首次初始化、域名验证、证书和岗位验收 |
| 试用 辅助核对 | 参照[云端识别与人工复核](docs/云端识别与人工复核.md)，用四张内置样例演练选图、核对编号、查验外观、超时处理和人工纠正 |
| 走完 1.4.0 证据交接 | 按[从订单查原片，按售后单核对证据](docs/订单原片与售后证据.md)完成一张新单，核对下载及撤回结果 |
| 熟悉订单中心 | 按下方步骤准备源码环境，使用单独的 Windows 测试用户登录，参照[订单中心与模拟经营](docs/订单中心与模拟经营.md)复现五个岗位交接和八种售后场景 |
| 体验原片查验 | 使用单独交付的 1.8.0 Windows x64 安装包，按[岗位操作手册](docs/全链路试运行与交接.md)完成单机演练 |
| 接手开发 | 先看[接口、数据库和恢复说明](docs/全链路开发与复验.md)，再按下方步骤配置环境 |
| 核对历史 | [1.2.0 交付源码](https://github.com/aiden-web3qa/ShipPilot/tree/v1.2.0)保留 3,760 个原始文件。[历次开发说明](HISTORY.md)按版本介绍早期功能 |
| 查验云端识别 | [第六阶段说明](docs/第六阶段云端识别验收.md)与[原始 4,770 项结果](docs/验收归档/第六阶段/README.md)列出基准图、指标算法与用量口径 |
| 查验部署基准 | [第五阶段验收记录](docs/验收归档/第五阶段/README.md)和[逐项结果表](docs/验收归档/第五阶段/checks.csv)列明服务器测试、费用控制及待现场确认的项目 |
| 查验识别基准 | [第四阶段验收记录](docs/验收归档/第四阶段/README.md)及[逐项结果表](docs/验收归档/第四阶段/checks.csv)分别说明软件回归、真实云端小样测试和现场限制 |
| 查验证据基准 | [第三阶段验收记录](docs/验收归档/第三阶段/README.md)和[逐项结果表](docs/验收归档/第三阶段/checks.csv)列出 4,163 项历史检查 |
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

快速验证会重建界面，执行验收工具自测，随后核对 271 项自动化和两组原片界面检查。结果保存在本地 `artifacts` 下。完整复测时依次运行以下命令，等待每一步通过后再继续。订单专项使用 10 万笔模拟订单，云端专项使用隔离的模拟接口，无需密钥。

~~~powershell
.\verify-baseline.cmd --mode full
.\verify-orders.cmd
.\verify-dossier.cmd
.\verify-advice.cmd
.\verify-hosting.cmd
.\.venv\Scripts\python.exe -B -u -m tools.verify_recognition
.\.venv\Scripts\python.exe -B -u -m tools.verify_samples
~~~

需要打开产品时运行 `.\start.cmd`，在启动窗口所示的本地地址初始化管理员和岗位账号。主管首次进入「管理后台 → 订单中心 → 模拟经营」，确认工位空闲后可生成数据。查找 `MO-00000001` 即可核对五斤苹果发出、三斤退回的样例。请勿使用真实个人信息。

## 协作约定

main 保留通过核验的改动，develop 用于日常集成。提交标题使用中文。v1.2.0 固定在最初交付的提交，后续修复另行提交。开发依赖、现场配置、账号凭据和工作台数据留在受控环境中。仓库里的演练图片、录像和日志用于复现历史测试。
