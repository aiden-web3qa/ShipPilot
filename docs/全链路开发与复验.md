# 1.2.0 原片接入、验货与恢复复验

本轮把两个独立试录入口接入带账号的常规工作台。每笔采集仍用隔离交易生成签收原件，工位再把复核后的证据集送到同一 WH1 原件库。原有发货、退货业务演练、跨岗交接和工程联调入口保留。运行时使用隔离标签和模拟交易，外部平台订单、退款及真实库存未接通。

## 1　从页面追到数据库

| 操作 | 实现位置 | 可观察结果 |
| --- | --- | --- |
| 打开原片面板 | `console/Workbench.vue`、`ChainDesk.vue`、`ChainFiles.vue`，`pilot/identity.py`、`chain_api.py` | 登录身份决定可用工位。ST-03 对应 shipping，RC-02 对应 returns，中央查验对应 manage。绑定节点再按设备所属站点限制 |
| 清点和采集 | `pilot/chain_work.py`、`live_service.py`、`rc_service.py` | 清点只返回设备数量、匹配结果和问题码。采集重新校验设备代次，生成双路 TS、抓帧、称重轨迹、签名及回执 |
| 退货复称 | `pilot/intake_process.py`、`intake_scale.py`、`intake_media.py` | 复扫、外观、开箱、分项称量和最终展示的事件位置与视频对应。分项状态为 LOCKED 或 ABSENT。现场缺少配置或设备时禁止混用模拟读数 |
| 工位保存 | `pilot/chain_queue.py` | 本机 `chain/queue.sqlite3` 中 job 保存当前作业，command 保存命令摘要，history 登记操作和结果。原始文件位于 `chain/jobs/<attempt>/source/attempts/<attempt>`，拆包附件位于同笔作业的 `intake` |
| 原件归集 | `pilot/unified_hub.py`、`unified_proof.py`、`net_hub.py` | 现有 `network.sqlite3` 首次写入时在事务中增建 unified_record 和 unified_piece。未完成记录不进入已收台账。相同工位和编号、采集编号、签收回执均有唯一性约束 |
| 恢复与比对 | `pilot/dr_archive_db.py`、`dr_audit.py` | 已收原件和未完成分片都计入备份核对。恢复先隔离，核对独立清单，再激活并重新配对 |
| 统一安装 | `pilot/delivery.py`、`delivery_wizard.py`、`__main__.py` | 单机使用本机原件库，中央机工作台读取部署的 Hub，联网工位从 Station 读取配对身份，通过 TLS 上传 |

## 2　接口和状态

工作台只监听本机回环，使用登录 Cookie 和当前用户头。写请求带 `X-Workbench: 1`、JSON 正文、规范 UUID v4 的 `command_id`，前端使用相同的幂等键。请求结果不明时复用原命令。换人、换目标或改内容后沿用同一命令号会被拒绝。

| 请求 | 用途与关键字段 |
| --- | --- |
| GET `/chain/state` | station 取 ST-03、RC-02 或 central，可附完整 parcel 精确查询。工位优先列未完结，中央按签收时间倒序，最多 100 条 |
| POST `/chain/actions` | 每个动作传 station、action、command_id。inventory 清点设备。capture 新增 parcel 和 mode，显式选 SIMULATED 或 HARDWARE。其余动作指明 attempt |
| confirm、cancel | 实物确认还要携带本次 prompt_id。一次确认只推进一步。取消后保留已生成文件 |
| inspect、approve | inspect 限 RC-02，传 condition、note、ice_present 和 other_present。approve 保存最终 condition 与 note，发货两项传空串。异常说明必填，最多 160 个可打印字符 |
| reject、archive、retry、verify | reject 隔离已采集但核对不符的实物，archive 登记中断或阻断记录，retry 仅适用于待传，verify 限中央主管 |
| GET `/chain/file` | 参数为 station、attempt、name。只读取清单成员和对应的临时 MP4 查看副本。逐件校验文件摘要，拒绝越权访问与目录穿越 |
| POST `/v1/original` | 配对工位通过已固定证书的 WH1 TLS 连接发 begin、part、rewind、finish，按 256 KiB 分片续传。此入口不提供台账浏览或下载 |

发货采集成功后进入 REVIEW。退货须先到 CAPTURED，经 INSPECTING 进入 REVIEW，才能确认提交。工位验过原签名、散列和附件后建立传输副本。中央再次核对来源、回执、分项轨迹、事件约束和文件摘要，完成后返回整包摘要和接收时间，工位才把 PENDING 改为 SYNCED。读回和下载不依赖临时预览副本。

退货原签收材料可能含预设拆包或验货字段。新流程保留这些签名材料，以 `intake/result.json` 读取补拍和分项实测，以 `chain.json` 读取最终提交意见。原签收人、当前岗位账号和提交人分属不同记录。隔离编号用于同件查询，系统不会仅凭编号认定两次实物相同。

## 3　故障处置和验证条件

- 进程重启时，采集、验货和等待确认中的记录转入 INTERRUPTED。未收到上传确认时保留待传状态和同一 attempt。传输前、恢复后都不重新开箱。人工隔离和后台线程同时结束时，必须保留已确认的隔离结果。
- 同一工位离线多次提交相同命令，只能出现一笔作业。中央已写入但工位未收到回执时，再传完全一致的清单应返回原回执，改变内容应拦截。只有未完成文件允许从分片边界恢复。
- 现场拆包视频单路最多 150 秒、256 MiB。分项需要锁重前后回零，重量合计误差绝对值不得超过 2 克。实物硬件的时延、长时录像占用和最大吞吐量仍待现场测量。采集机按视频帧复核，中央通过文件散列、称重和时序数据复核。
- 中央库以新版表结构归集，旧版的备份检查器不识别新表。版本回退演练覆盖切换、原有待传业务和旧回执。现场如已有新版原件，先停写保全所有数据，保持新版可读环境，不允许借回退把新版原片清空。

## 4　开发环境复验

在 Windows x64 项目目录准备好项目锁定的 Python 3.12、Node.js、PostgreSQL、ffprobe、Chrome 和 Playwright 依赖。使用独立临时目录，保留项目原有的测试数据库与媒体路径配置。先生成正式前端，再执行新增自动化与浏览器流程。

~~~powershell
npm.cmd run build
.\.venv\Scripts\python.exe -B -m pytest -q -W error tests/chain_queue.py tests/intake_process.py tests/unified_hub.py tests/chain_network.py
.\.venv\Scripts\python.exe -B -m tools.chain_walk
~~~

浏览器脚本使用临时仓库和三个独立角色，检查收件原片、拆包录像、缺件判断、附件读取及下载校验。故障界面脚本可用 `CHAIN_MOCK_VIDEO` 指向本地合成 MP4 后运行 `node tests/chain-ui.cjs`，完成后清除该变量。该分支仅复现界面异常，不计作后端联调。

原有回归分成仓库产品 2,850 项、双工位工具 90 项与原退货工具 243 项。界面 390 项独立比对，新增界面另计。完整记录随验收包保存。所有自动化数据和库均为受控试验样本。多电脑联机、真实秤和双镜头、现场断电与班组签认仍需单列复验。
