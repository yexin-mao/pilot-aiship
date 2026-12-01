# Pilot Aiship 航运账单助手

本地网页接收航运邮件、PDF、图片、Excel 或 Word，以及可选的已有账单 JSON。后端用题目指定的 OCR 识别 PDF 和图片，用 Python 与 LangChain 调用 DeepSeek 抽取字段，再生成可下载的账单操作 JSON。

我对工作流编排、人工复核、财务系统集成、故障恢复和业务落地的思考记录在 [《航运账单助手 Harness 工程设计与业务技术改进》](<航运账单助手 Harness 工程设计与业务技术改进.md>)。

## 启动与演示

需要 Python 3.11 或更新版本，以及 `uv`。进入项目根目录运行：

```bash
uv sync --locked
uv run uvicorn freight_agent.main:app --host 127.0.0.1 --port 8000
```

打开 [本地工作台](http://127.0.0.1:8000/)，依次点击「载入演示文件」和「处理账单」。页面应显示一条 `UPDATE`，将 Handling Charge 从 USD 35 更新到 USD 40，沿用付款方式 `PP`，并以 Origin Agent 的视角标为应付 `AP`。可以在结果页下载账单 JSON 和带原文位置的审计记录。

内置演示使用固定的 OCR 和模型响应，启动后即可运行。把演示下载的结果作为已有账单，用同一封演示邮件再次提交，预期得到 `NO_CHANGE`。首次联调真实 OCR 和 DeepSeek 时，优先用下文的合成样例。

## 页面截图

### 打开工作台

![航运账单助手上传页面](docs/screenshots/start.jpg)

### 提交演示材料后的结果

![演示账单处理结果显示更新金额为 USD 40](docs/screenshots/result.jpg)

## 处理流程

1. FastAPI 接收文件及可选的旧账单。格式解析保留邮件附件路径、PDF 页码、表格行号等来源。
2. LangChain 调用 DeepSeek 提取候选费用，包括单据信息、交易双方、费用明细和 `extraction_details`。后者保存运输编号、费用计算信息、收付款双方、改单目标和引句。程序核验金额列、改单字段和收付款角色，并依据明确原文补齐漏项。
3. 账单规则按顺序匹配旧记录，区分重复识别和独立费用行，再决定新增、更新、无变更或待复核。
4. 网页显示题目格式的结果，另可下载带原文和出处的审计记录。解析中途失败也会留存已读内容和失败阶段。

## 处理自己的文件

非演示文件使用真实服务。如果根目录没有 `.env`，运行 `cp .env.example .env`。填写相应配置后重启服务。

| 配置项 | 用途 |
|---|---|
| `DEEPSEEK_API_KEY` | DeepSeek 平台密钥，在本地填写。 |
| `DEEPSEEK_MODEL` | 抽取模型，默认 `deepseek-flash`。 |
| `ACCOUNTING_ENTITY` | 当前公司的账务主体，可留空。匹配到的旧账单可以提供主体。主体无法确定时，AR/AP 留空。 |
| `ACCOUNTING_ENTITY_ALIASES` | 当前公司的其他写法，用 `\|` 分隔。 |
| `OCR_PUBLIC_BASE_URL` | OCR 服务能访问到的本应用地址，例如 HTTPS 反向代理的公开起点。网页在本机运行时，OCR 服务需要一个能访问本应用的地址。 |
| `OCR_ENDPOINT` | 默认是题目提供的 `https://gateway.pltplt.com/ai/process`。 |
| `LIBREOFFICE_BIN` | 旧版 DOC 使用 LibreOffice 转换。程序尝试查找本机可执行文件，也可以在此填写 `soffice` 的绝对路径。 |
| `FREIGHT_AUDIT_DIR` | 原文留存目录，默认是项目下的 `.audit/`。 |

Python 后端只在识别期间保留该 PDF 或图片的临时下载路径。OCR 请求会把路径传给题目提供的服务，调用结束后路径失效。临时文件存在服务进程中，因此接入时使用单个 Uvicorn worker。只处理邮件正文或 Office 材料时，可以留空 OCR 下载地址。

XLS 和 XLSX 会读取各工作表的非空行，保留工作表名、行号和单元格位置。公式使用文件中已有的计算结果。DOC 和 DOCX 会读取段落与表格，并保留段落号或表格行号。四种格式都可独立上传，也可作为 EML 附件递归解析。旧版 DOC 需要安装 [LibreOffice](https://help.libreoffice.org/latest/en-US/text/shared/guide/start_parameters.html) 供后台转换。

### 本地联调真实 OCR

没有公网地址时，可以为 OCR 文件下载路由开一个临时 HTTPS 转发。下面的本地转发器只接受带令牌的 OCR 下载请求，网页和处理接口仍从 `127.0.0.1:8000` 打开。

```bash
uv run python scripts/ocr_download_relay.py --port 8765 --app-port 8000
```

在另一个终端用 `cloudflared` 启动 [Cloudflare Quick Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)。

```bash
cloudflared tunnel --url http://127.0.0.1:8765
```

也可用 [localhost.run 的免账号方式](https://localhost.run/docs/faq#i-dont-want-to-use-an-ssh-key)启动转发。

```bash
ssh -o ServerAliveInterval=30 -R 80:127.0.0.1:8765 nokey@localhost.run
```

把终端分配的 HTTPS 地址填入 `.env` 的 `OCR_PUBLIC_BASE_URL` 后重启应用。保持本地转发器和选用的隧道运行，然后照常在网页上传本地 PDF 或图片。隧道地址变化时，更新 `.env` 并重启应用。

上传 `samples/synthetic-debit-note.pdf` 可用合成 PDF 验证真实 OCR 和字段提取。也可同时上传 `samples/synthetic-amendment-live.eml` 和 `samples/existing_bills.json`，验证 OCR、DeepSeek 和旧账单匹配。合成改单实测返回 `UPDATE`、USD 40、`PP` 和 `AP`。可对照 [合成改单响应](samples/synthetic-amendment-live-result.json)。

文本 PDF 在调用指定 OCR 后还会提取可复制的页面文字，作为单据头、费用明细和合计字段的原文证据。`samples/full-field-debit-note.pdf` 是包含题目要求字段的模拟样例，可用来核对「处理详情」中的数量、单价、小计、税额和总计。识别出的值和页码引用同时保留在标准 JSON 的 `audit_trail.ai_reasoning` 中。

图片识别使用题目指定 OCR 返回的内容。如果已识别的费用缺少币种等关键字段，对应字段留空，费用进入待复核。

`POST /api/process` 接收 `multipart/form-data` 的 `file` 和可选 `existing_bills`。账单文件是 JSON 对象数组，每条记录包括单据信息及费用明细，可参考 `samples/existing_bills.json`。成功响应是按题目标准格式返回的账单操作数组，包括 `CREATE`、`UPDATE`、`NO_CHANGE` 与 `PENDING_REVIEW`。原始费用名、来源和引句写入 `audit_trail.ai_reasoning`。待复核属于业务结果。文件或 JSON 无法读取时返回 422，外部调用失败时返回 502，缺少调用配置时返回 503。

### 在网页上验证处理和原文留存

1. 打开 `http://127.0.0.1:8000`，点击「载入演示文件」和「处理账单」，核对 `UPDATE`、USD 40、`PP` 和 `AP`。
2. 点击「下载 JSON」查看题目要求的账单操作。点击「下载原文记录」，核对 `source_blocks` 里的完整解析文本、文件来源和位置。原文记录独立保存在本地，也包含本次结果和处理状态。
3. 刷新页面后上传 `samples/full-field-debit-note.pdf`，用真实服务验证。核对单据 `DN-202609-002`、数量 2、单价 USD 20、金额和小计 USD 40、税额 USD 4、总计 USD 44。账务主体未知时，这笔费用会进入待复核。

### 原题样例实测

把题目提供的原件放到项目根目录下的 `笔试题AIAGENT/`，按文件逐个上传。测试时没有上传已有账单，也没有设置 `ACCOUNTING_ENTITY`。运行结果会随 OCR 和模型输出变化，下面是 2026-12-01 的实际结果。

| 原题样例 | 接口结果 | 复核项 |
| --- | --- | --- |
| PDF 示例账单 1 | HTTP 200，1 条 `PENDING_REVIEW` | 原文证据、记账主体或收付款方向 |
| PDF 示例账单 2 | HTTP 200，3 条 `PENDING_REVIEW` | 原文证据、记账主体或收付款方向 |
| 图片示例 | HTTP 200，2 条 `PENDING_REVIEW` | 币种、原文证据、记账主体或收付款方向 |
| PRE-ALERT 邮件 | HTTP 200，1 条 `PENDING_REVIEW` | 解析了邮件及两份 PDF 附件。结果缺币种和可确认的收付方向 |

PDF 示例账单 1 首次 OCR 成功，DeepSeek 回包缺少一个闭合括号，接口报 502。修复后用同一次真实 OCR 回包复跑解析、DeepSeek 提取和账单决策，返回了上表结果。`PENDING_REVIEW` 表示已得到处理结果，财务仍需确认表中列出的字段。

仓库提供合成演示、页面截图和配置模板。原题文件、本地 `.env` 及含解析原文的 `.audit/` 只保存在本机。

## 回归测试与设计考虑

```bash
uv run pytest
```

- **真实文件与固定响应并用。** 用真实 EML 验证附件解析，用固定响应验证 OCR 请求格式和关键账单结果。
- **字段证据可追查。** 结果保留原始费用名、文件位置和原文引句。后端会核对金额的表格列或文字标签，再执行账单规则。
- **按明确变更更新。** 对匹配的旧账单逐字段比较，只应用有原文依据的目标值。将结果应用到旧账单后再处理来信，应返回 `NO_CHANGE`。
- **把歧义留给复核。** 匹配多笔、找不到改单目标、金额冲突或账务主体无法确定时，输出 `PENDING_REVIEW` 和原因。
- **保留 OCR 的实际读数。** 如果主要匹配字段只在 `0/O`、`1/I` 这类字符上不同，暂缓生成新增或更新操作，请财务按来源复核。
- **按公司视角判断 AR/AP。** 对同一笔收付款，付款方是 `AP`，收款方是 `AR`。系统保留这个判断的来源。
- **按十进制处理金额。** 使用 `Decimal` 校验金额及合计，并在 JSON 里输出数字。无法提取的字段使用 `null`。

回归测试覆盖四种 Office 格式的独立上传和 EML 附件路径。要在新的环境里完整跑完 DOC 用例，需要让 `soffice` 可执行。原题邮件附件用例在本地存在原题 EML 时运行。
