# vl2doc

把 PDF、图片、Word、Excel、PowerPoint 和常见文本文件转成 HTML（默认）或 Markdown 字符串。既能作为 Python 库调用 `docparser.convert()`，也能启动一个 FastAPI 同步转换服务。

解析和识别主要交给 PaddleOCR；vl2doc 负责格式判断、PDF 路线选择、HTML/Markdown 输出、图片内联、公式渲染、跨页表格合并和对外接口。

当前项目不提供 pip 包。需要 Python 3.12，克隆仓库后从根目录导入 `docparser` 使用。

## 安装

创建虚拟环境后安装运行依赖：

```bash
python -m pip install -r requirements.txt
```

开发、测试和代码检查：

```bash
python -m pip install -r requirements-dev.txt
```

`requirements.txt` 中的版本按当前验证环境固定。PaddleOCR-VL 使用远程推理时，需要
`paddlex[ocr,genai-client]`；PDF 原生路径使用 `docvortex==0.9.0` 和
`numpy>=1.24,<2.4`。如果 DocVortex 不可用，原生 PDF 路径会回退到官方 OCR 路径。

OCR 服务使用 OpenAI 兼容的 VL 识别接口，服务地址、模型名、后端和并发参数统一在
`.env` 中配置。本项目不会启动、停止或下载 OCR 模型，需要先在 OCR 服务侧
准备兼容模型。

其他可选工具：

- 旧版 Office、ODF、RTF 需要 LibreOffice（`soffice` 或 `libreoffice`）；macOS 上的
  `doc`、`rtf`、`odt` 还可以用系统 `textutil` 兜底。
- 如果本机通过代理访问 `127.0.0.1`，请自行配置 `NO_PROXY` / `no_proxy`。

## 配置

配置由 `pydantic-settings` 从根目录 `.env` 和可选的 `.env.local` 加载：

优先级从高到低：`ProjectConfig` 初始化参数 > 系统环境变量 > `.env.local` > `.env` > 模型默认值。
`.env` 已提交到仓库，包含全部默认值和空 API Key；`.env.local` 用于本机覆盖，已被
`.gitignore` 忽略。不要把真实密钥写进 `.env`，需要覆盖时写 `.env.local`。两个文件都
不存在时使用 pydantic 模型的默认值；修改配置后需要重启服务或重新创建 Engine。

变量使用 `VL2DOC_` 前缀和 `__` 分组：

```dotenv
VL2DOC_SERVICE__HOST=127.0.0.1
VL2DOC_SERVICE__PORT=8000
VL2DOC_SERVICE__MAX_UPLOAD_MB=256
VL2DOC_SERVICE__MAX_CONCURRENT_REQUESTS=2
VL2DOC_SERVICE__API_KEY=

VL2DOC_OCR__SERVER_URL=http://127.0.0.1:1234
VL2DOC_OCR__MODEL_NAME=
VL2DOC_OCR__BACKEND=mlx-vlm-server
VL2DOC_OCR__PIPELINE_VERSION=v1.8
VL2DOC_OCR__MAX_CONCURRENCY=8
VL2DOC_OCR__API_KEY=

VL2DOC_ENGINE__USE_DOC_POSTPROCESS=false
VL2DOC_ENGINE__TABLE_MERGE=true
```

`VL2DOC_SERVICE__*`：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `VL2DOC_SERVICE__HOST` | `127.0.0.1` | 监听地址 |
| `VL2DOC_SERVICE__PORT` | `8000` | 监听端口 |
| `VL2DOC_SERVICE__MAX_UPLOAD_MB` | `256` | 上传大小上限，单位 MiB；必须 >= 1 |
| `VL2DOC_SERVICE__MAX_CONCURRENT_REQUESTS` | `2` | 同时转换数和 worker 进程数；必须 >= 1 |
| `VL2DOC_SERVICE__API_KEY` | 空 | 留空关闭鉴权；设置后保护 `/api/v1/*`，可用 Bearer 或 `X-API-Key` |

`VL2DOC_OCR__*`：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `VL2DOC_OCR__SERVER_URL` | `http://127.0.0.1:1234` | OpenAI 兼容 OCR/VL 服务地址；可写 base、`/v1` 或 `/v1/models` |
| `VL2DOC_OCR__MODEL_NAME` | 空 | 模型 id；留空时请求 `{base}/models` 自动发现，优先含 `paddleocr` 的模型 |
| `VL2DOC_OCR__BACKEND` | `mlx-vlm-server` | 识别后端：`native`、`vllm-server`、`sglang-server`、`fastdeploy-server`、`mlx-vlm-server`、`llama-cpp-server` |
| `VL2DOC_OCR__PIPELINE_VERSION` | `v1.8` | 管线版本：`v1`、`v1.5`、`v1.6`、`v1.8` |
| `VL2DOC_OCR__MAX_CONCURRENCY` | `8` | OCR 并发数；必须为正整数 |
| `VL2DOC_OCR__API_KEY` | 空 | 可选 OCR 服务 API Key；用于推理和模型发现 |

`VL2DOC_ENGINE__*`：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `VL2DOC_ENGINE__USE_DOC_POSTPROCESS` | `false` | 是否启用官方文档级后处理（可能联网下载模型） |
| `VL2DOC_ENGINE__TABLE_MERGE` | `true` | 是否启用项目跨页表格合并覆盖 |

配置由 pydantic 校验，端口、上传上限、并发数和布尔值非法时会抛 `ValidationError`。
系统代理变量 `NO_PROXY`/`no_proxy` 由用户自行配置，不属于项目配置。

## 使用

```python
from docparser import convert

with open("demo.pdf", "rb") as f:
    data = f.read()

html = convert(data, "demo.pdf")
md = convert(data, "demo.pdf", output_format="md")
```

```python
convert(
    file_data,
    file_name=None,
    *,
    output_format="html",   # "html" 或 "md"
    max_pages=None,         # 仅 PDF；正整数表示只处理前 N 页
    extract_seals=False,    # 仅图片/PDF 的 OCR 路径；True 时保留印章图片
    pdf_mode="auto",        # 仅 PDF："auto"、"native" 或 "ocr"
) -> str
```

- `file_data`：`bytes`、`bytearray`、`memoryview` 或二进制文件对象。
- `file_name`：可选的原文件名，用于扩展名判断；魔数能判断的格式可以省略。
- 返回的 HTML/Markdown 是自包含字符串，图片以内联 data URI 输出。
- 空输入、不支持格式、非法参数、损坏文件或缺转换工具会抛出 `ValueError`；
  类型不对抛出 `TypeError`；OCR 服务不可用或推理失败抛出 `RuntimeError`。

### PDF 处理路线

- `auto`（默认）：先读取 PDF 文本层，抽样判断是文本页还是扫描/乱码页。文本页先走
  原生路径，失败再回退 OCR；扫描页直接走 OCR。
- `native`：走 PP-DocLayoutV4 版面检测 + DocVortex 原生文本/表格恢复。DocVortex
  不可用或整篇处理失败时回退 OCR。
- `ocr`：直接走 PaddleOCR-VL 官方 OCR 路径。

原生路径会先用版面模型找文本、表格、公式和图片，再读取 PDF 中的文本层。只有
`table` 块需要 VLM 兜底、公式识别失败、或者原生文本覆盖率太低等情况下，才会裁图
调用 VLM 或回退 OCR。独立的 `image` / `chart` 块会保留为图片，不做 OCR。表格内的
图片会按 DocVortex 的单元格几何放回对应 `<td>`；几何不可用或映射失败时保留为
表格后的独立图片，不丢图。

`pdf_mode="auto"` / `"native"` 首次加载 PP-DocLayoutV4 时需要下载或从缓存读取模型；
模型第一次调用后会在当前进程内常驻。

模块划分和调用链见 [docs/architecture.md](docs/architecture.md)。

## 支持格式

| 类别 | 扩展名 | 处理方式 |
|---|---|---|
| 图片 | png jpg jpeg webp gif bmp tiff tif | PaddleOCR-VL |
| PDF | pdf | `pdf_mode` 控制原生路径或 OCR |
| Word | docx docm dotx | 官方 `doc2md_convert` |
| 旧版 Word | doc | LibreOffice（macOS 可用 `textutil`）→ docx |
| Excel | xlsx xlsm xltx xltm | 官方 `doc2md_convert` |
| 旧版 Excel | xls xlt | LibreOffice → xlsx |
| PowerPoint | pptx pptm potx | 官方 `doc2md_convert` |
| 旧版 PowerPoint | ppt | LibreOffice → pptx |
| 文本表格 | csv tsv | 转为 Markdown 表格 |
| 纯文本 | txt text | 按空行分段 |
| Markdown | md markdown mdx | 原样传递 |
| HTML | html htm shtml | 清洗后取 body 内的 HTML |
| 其他办公格式 | rtf odt ods odp | LibreOffice（`doc`/`rtf`/`odt` 可用 `textutil`）→ 现代 Office 格式 |

服务接口返回的格式列表以 `GET /api/v1/formats` 为准。

## 输出说明

- **HTML**：完整的 HTML 文档，带内联样式；Markdown 转 HTML 后做安全清洗，移除脚本、
  事件属性、危险标签和不安全 URL。
- **公式**：HTML 中的 LaTeX 公式会转成 MathML；非法或不适合当公式的 `$...$` 保留
  为文本。Markdown 保留原始公式定界符。
- **图片**：转为 data URI 内联，不依赖外部文件。
- **表格**：PDF 跨页表格默认使用项目内的规则合并；Word 相邻拆分表也会按同一套规则
  合并。可以在 `.env` 中将 `VL2DOC_ENGINE__TABLE_MERGE=false` 关闭 PDF
  表格合并覆盖。
- **印章**：OCR 路径默认隐藏 `seal` 图片；`extract_seals=True` 时保留。PP-DocLayoutV4
  标签集中没有 `seal`，所以 PDF 原生路径不会自动隐藏印章。

## FastAPI 同步服务

启动：

```bash
python -m docparser.service
```

监听地址和端口来自 `.env` 的 `VL2DOC_SERVICE__*`，修改后重启服务。

服务只做同步转换：`POST /api/v1/convert` 在本次请求里完成转换并返回字符串，不创建
任务数据库、队列、历史记录或结果文件。服务启动时会创建进程池；每个 worker 启动时
预热 PP-DocLayoutV4 版面模型，PaddleOCR-VL 管线在该 worker 第一次 OCR 请求时创建。
`max_concurrent_requests` 同时控制并发槽位和 worker 数量，默认 2。每个 worker 各占
一份模型内存，所以不要把并发开得过大。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 上传与 HTML 预览页面，只做预览，不提供下载 |
| POST | `/api/v1/convert?output_format=html\|md` | 同步转换，直接返回 HTML 或 Markdown 字符串 |
| GET | `/api/v1/formats` | 支持格式、`pdf_modes`、结果格式和上传上限 |
| GET | `/healthz` | 存活检查 |
| GET | `/readyz` | worker 池就绪且 OCR 可发现时返回 200，否则 503 |

`POST /api/v1/convert` 使用 `multipart/form-data`：

- 查询参数 `output_format`：`html`（默认）或 `md`。
- 表单字段 `file`（必填）、`pdf_mode`、`max_pages`、`extract_seals`。
- 上传大小按 `max_upload_mb`（MiB）限制，超过返回 413。
- 返回 `text/html; charset=utf-8` 或 `text/markdown; charset=utf-8`，不返回任务 id、
  文件路径或下载附件头。

```bash
curl -sS -o result.html \
  -F "file=@sample.pdf" \
  "http://127.0.0.1:8000/api/v1/convert?output_format=html"

curl -sS -F "file=@sample.pdf" -F "pdf_mode=auto" -F "max_pages=5" \
  "http://127.0.0.1:8000/api/v1/convert?output_format=md"
```

在 `.env` 中配置非空 `VL2DOC_SERVICE__API_KEY` 后，`/api/v1/*` 需要 `Authorization: Bearer <key>`
或 `X-API-Key: <key>`；`/`、`/healthz`、`/readyz`、`/docs` 和 `/openapi.json` 不受该
Key 保护。业务错误通常返回 `{"detail": "..."}`；422 参数校验沿用 FastAPI 的格式，
`detail` 可能是列表。常见状态码：400 输入错误、413 上传过大、415 格式不支持、
422 参数错误、401 鉴权失败、503 OCR/worker 池不可用、500 其他错误。

如果要把服务开放给不受信客户端，请在前面加反向代理并限制请求体大小、并发和超时；
不要把默认配置直接暴露到公网。

## 测试与验证

```bash
python -m pytest -q
python -m ruff check .
python -m ruff format --check docparser tests
```

单元测试使用合成 PDF 和替身，不访问网络、不加载真实模型。端到端验证需要自己准备
素材目录和可用的 OCR 服务：

```bash
python tests/run_validation.py --pic-dir /path/to/samples --rounds 1 --pdf-pages 2
python tests/run_validation.py --pic-dir /path/to/samples --rounds 3 --timeout 1800
```

验证结果默认写到 `tests/validation_reports/`（已被 `.gitignore` 忽略）。如果某个
HTML 必须检查公式渲染，可以额外传 `--formula-required FILE`。`--save-baseline` 会把
第 1 轮的结构期望写到 `tests/fixtures/expected/`；已有同名基线时需要同时传
`--overwrite-baseline` 才会覆盖。仓库不附带真实样例基线，请不要把私有文档名或私有
文档内容提交到公开仓库。

## 已知限制与注意事项

- 输出是语义流式 HTML/Markdown，不还原页面坐标和原版式。
- 图片、扫描 PDF 或 OCR 路径需要可用的 VLM/OCR 服务；使用远程服务时，文件内容会
  发送到 `VL2DOC_OCR__SERVER_URL` 配置的服务，请自行确认数据是否需要外发。
- PP-DocLayoutV4 每个 worker 各加载一份；并发数和内存占用一起增长。服务在模型
  下载或预热失败时拒绝启动。
- PDF 原生路径依赖 `paddlex==3.8.0`、`docvortex==0.9.0` 的内部接口，升级后可能
  回退为官方 OCR 或表格后的独立图片；此时应更新适配和测试。
- `table` 块没有有效原生文字时才会走 VLM 表格识别；独立图片不做 OCR。Word 路径
  不套用 PDF 的表格图片规则。
- 旧版 Office/ODF 依赖外部 LibreOffice；没有工具时会返回明确错误。
- 服务没有任务持久化、取消、进度轮询和结果下载接口。客户端断开后，本次 worker
  转换可能已经完成，但结果不会写入磁盘。

## 许可证与第三方组件

本项目使用 [MIT License](LICENSE)。下列上游项目、组件或参考项目的版权归其原作者
所有，具体条款以各自仓库中的许可证为准：

| 项目 / 组件 | 本项目中的用途 | 许可证 / 条款 | 项目地址 |
|---|---|---|---|
| PaddleOCR | 官方文档识别、表格与 PDF 处理能力 | Apache License 2.0 | <https://github.com/PaddlePaddle/PaddleOCR> |
| PaddleX | 版面检测、PaddleOCR-VL 管线与版面模型 | Apache License 2.0 | <https://github.com/PaddlePaddle/PaddleX> |
| PaddlePaddle | 推理运行时 | Apache License 2.0 | <https://github.com/PaddlePaddle/Paddle> |
| DocVortex 0.9.0 | 原生 PDF 文本、表格几何与表格恢复原语 | MIT | <https://github.com/myhloli/DocVortex> |
| MinerU 3.4.4 | 原生 PDF 思路与跨页表格合并实现改编来源 | MinerU Open Source License（基于 Apache License 2.0，并带附加条款） | <https://github.com/opendatalab/MinerU> |
| LibreOffice | 旧版 Office / ODF 文件的可选转换工具 | Mozilla Public License 2.0 | <https://www.libreoffice.org/> |

`docparser/postprocess/table_merge.py` 包含改编自 MinerU 3.4.4 和 DocVortex 0.9.0
的代码，并做了项目内接口和 HTML 处理适配；上游版权及完整许可证文本位于：

- [licenses/MinerU-LICENSE.md](licenses/MinerU-LICENSE.md)
- [licenses/Apache-2.0.txt](licenses/Apache-2.0.txt)
- [licenses/DocVortex-LICENSE.md](licenses/DocVortex-LICENSE.md)

若 MinerU 或 DocVortex 的在线服务标识或商业条款适用于你的部署方式，请按对应许可证
要求执行。其他 Python 依赖（如 `python-docx`、`openpyxl`、`markdown-it-py`、
`latex2mathml`、`Pillow`、`pypdfium2`、`BeautifulSoup`、`FastAPI` 等）的许可证
信息以各自发行包为准。
