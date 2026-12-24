# 项目约定

本文件记录本项目的开发与协作约定，后续约定按序号逐条追加。

## 第一条：AGENTS.md 必须使用中文

本项目的 `AGENTS.md` 文件必须使用中文进行描述：

- 文件正文（标题、说明、列表、表格等）全部使用中文；
- 后续对本文件的任何新增、修改和补充，同样保持中文描述；
- 代码标识符、命令、路径、专有名词等可保留原文，不作强行翻译。

## 第二条：工作中同步更新 AGENTS.md

开发过程中要及时把新的约定、重要决定与变更同步写入本文件：

- 每次产生新的协作约定、技术决定或流程变更，都在本文件中按序号追加或更新对应条目；

## 第三条：OCR 服务与解析路径

- OCR 服务由用户自行管理和提供 OpenAI 兼容接口；库、验证脚本与服务都不自动启动或停止模型服务，由用户自行管理资源。远端 OCR 会接收待识别文件内容，README 需保留隐私提示。
- 库入口 `convert` 增加 `pdf_mode="auto|native|ocr"`（默认 `auto`）；有文本层的非扫描 PDF 优先走混合原生快速路径，不可用页或异常回退官方 OCR。
- HTML 输出中的 LaTeX 公式使用 MathML 渲染（`latex2mathml`）；Markdown 输出保留原始 `$...$` / `$$...$$`。
- 跨页表格合并使用 `docparser/postprocess/table_merge.py` 的规则（参考 MinerU/DocVortex）；PDF 与 Word 复用同一套规则；默认不启用 LLM cell-merge。
- PDF 跨页表格合并对齐 DocVortex 官方判定：按 caption/footnote、宽度容差和行列结构判断，不因续表首行“像表头”而拒绝；只有 Word 相邻表路径保留严格的表头一致性保护。
- PDF 原生路径按 MinerU high 风格实现：PP-DocLayoutV4 全页版面 + DocVortex 0.9.0 原生 PDF 文本/表格恢复 + 1234 VLM 公式/复杂表兜底；DocVortex 只使用 PDF 原语，不使用其完整 `PdfModel`/渲染 worker；环境固定 `numpy<2.4` 以保持 PaddleX 兼容。
- PaddlePaddle 依赖拆分：`requirements.txt` 只包含公共依赖；CPU 环境在安装公共依赖后安装 `paddlepaddle==3.3.1`；当前唯一已验证的 GPU 环境使用 `requirements-gpu-cu129.txt`（引用公共依赖，并从飞桨官方 cu129 源安装 `paddlepaddle-gpu==3.3.1`）。不预拆其他 CUDA 版本，不将 CPU/GPU 包混装；PaddleOCR/PaddleX 3.8 不兼容 `paddlepaddle-gpu==2.6.2`。
- Word 原生路径（`doc`/`docx`/`docm`/`dotx`/`rtf`/`odt`）为内嵌图片增加单图版面预判：复用 PP-DocLayoutV4，只有高置信度且表格区域面积占比达到阈值的 `table` 图片才交给完整 PaddleOCR-VL OCR 并替换原图片 Markdown；普通 `image`/`chart` 保留原图；模型/OCR 失败时保留图片，不中断 Word 解析。该路径不引入 LibreOffice，复用 DocVortex 与现有版面/OCR 组件。
- FastAPI 同步转换服务位于 `docparser/service/`，无状态、纯同步实现，接口前缀 `/api/v1`；同步入口 `POST /api/v1/convert` 直接返回原始 HTML/Markdown 字符串，不创建任务数据库、任务队列、TTL 或结果文件；转换由服务侧固定数量的独立 worker 进程池执行（默认 `max_concurrent_requests=2`，每个 worker 只有一份在原生 PDF 与 PaddleOCR-VL 之间共享的版面模型，PaddleOCR-VL 管线懒加载，父进程不预热）；`VL2DOC_SERVICE__API_KEY` 鉴权仅作用于 `/api/v1/*`，`/`、`/healthz`、`/readyz` 保持开放。
- 根目录 `.env` 是库、服务和验证脚本共用的默认配置，`.env.local` 是本机覆盖文件且被 `.gitignore` 忽略；配置由 `pydantic-settings` 加载，优先级为初始化参数 > 系统环境变量 > `.env.local` > `.env` > 模型默认值。变量使用 `VL2DOC_` 前缀和 `__` 分组，例如 `VL2DOC_SERVICE__HOST`、`VL2DOC_OCR__SERVER_URL`、`VL2DOC_ENGINE__TABLE_MERGE`；字段由 pydantic 模型校验，不写自定义 TOML/.env 解析器。FastAPI 的 `/` 提供同源静态上传前端（`docparser/service/static/index.html`），只上传并预览 HTML（写入沙箱 iframe 的 `srcdoc`），不提供下载按钮、不使用 Blob/object URL/`download` 属性、不轮询任务接口。
- 每次转换请求支持 `keep_images` 参数（默认 `true`）：`false` 时只在最终 Markdown/HTML 中移除图片引用与图片资源，跳过 data URI 内联；不改动文字、表格、公式 OCR 或解析流程，Word 已转成 `TableBlock` 的表格图片内容保留；`extract_seals` 不影响该过滤语义。库入口、`_render_outputs`、FastAPI 表单、worker/进程池和上传界面均需透传该参数。
- 最终 Markdown 输出中的 HTML 表格在输出层做精简（`docparser/output/tables.py`）：只保留 `table`/`thead`/`tbody`/`tfoot`/`tr`/`th`/`td` 结构标签和 `colspan`/`rowspan` 属性，其余标签仅保留文本内容（`<br>` 转为空格，脚本/样式标签整体移除）；代码块中的 HTML 与表格外内容不动，单个表格清洗失败保留原 HTML；只处理最终 Markdown（`_render_outputs` 在渲染 HTML 之后执行），HTML 输出、解析和表格合并流程不变。
- PDF 原生路径的版面模型预热约定：`docparser.converters.pdf_native.warm_up_layout_model()` 负责加载并常驻 PP-DocLayoutV4，`is_layout_model_loaded()` 仅用于测试/调试查询；FastAPI 服务在启动阶段为每个 worker 子进程各自预热版面模型，预热失败拒绝启动；每个 worker 只有一份 PP-DocLayoutV4，由原生 PDF 与 PaddleOCR-VL 共用，`restructure()` 使用无模型多页重组管线、不创建完整管线或第二份模型；PaddleOCR-VL 管线在各 worker 首次 OCR 请求时创建；`VL2DOC_ENGINE__DEVICE` 未指定时本地模型使用 CPU（库调用每进程提醒一次，服务启动时提醒一次），显式 GPU 才启用 GPU、不可用时报错，远端 OCR 不受本地设备配置影响、`native` 后端本地 VL 跟随该设备；父进程不加载版面模型，`/readyz` 以 worker 池就绪状态与 OCR 服务发现（包含 API Key）为准。PP-DocLayoutV4 可能输出 `seal` 标签；PDF 原生路径将 `seal`/`header_image`/`footer_image` 按图片块处理，不从印章框内重复抽取表格文字，`seal` 与 OCR 路径一样受 `extract_seals` 控制（默认隐藏、`True` 时保留）。
- 运行时数据与验证产物约定：同步服务不创建 `var/`、`uploads/`、`results/`、`jobs.db` 等任务运行目录或文件（已有历史目录保留、不自动删除）；端到端报告 `tests/validation_reports/` 不提交到版本库；仓库不附带真实样例基线，`tests/run_validation.py --save-baseline` 只用于本地或公开合成样本，覆盖已有基线需显式传 `--overwrite-baseline`。
- 上述约定涉及的默认值、接口与配置变更，实施时同步更新 README、设计规格与验证脚本。

## 第四条：纯同步无状态服务与前端约定

- 服务只保留同步转换入口 `POST /api/v1/convert`（`output_format=html|md`，直接返回原始 HTML/Markdown 字符串）以及 `/`、`/healthz`、`/readyz`、`/api/v1/formats`；不提供任务提交、任务状态、进度轮询、取消、删除、历史或结果下载接口。
- 服务不落盘保存上传文件与转换结果，不创建 SQLite、任务队列、后台任务 worker 线程、TTL 或任何结果附件；请求期间在内存中保存上传字节与结果字符串，响应结束后释放。请求在转换完成后一次性返回，客户端断开或超时不会产生后台任务。同步转换使用的独立 worker 进程池不保存任务状态或结果。
- `max_concurrent_requests` 只限制同时进行的同步转换数量，超出的请求等待空槽，不建立持久队列，也不写任务记录；进程池大小等于该值，每个 worker 使用本进程独有的版面模型与 PaddleOCR-VL 管线执行 `docparser.convert`，同一 worker 内原生 PDF 与 OCR 共用一份版面模型，不共享引擎串行锁。
- 前端 `docparser/service/static/index.html` 只做上传与 HTML 预览，不生成任何下载附件；页面不包含 HTML/Markdown 下载按钮、Blob/object URL、`download` 属性和 `/api/v1/jobs` 轮询逻辑。
- 接口错误约定：401 鉴权失败、400 空上传或输入非法、413 超过上传上限、415 不支持格式、422 参数非法、503 OCR 服务或运行环境不可用、500 其他服务端异常；响应不返回堆栈，不返回 `job_id`、文件路径或下载附件头。
- 服务启动的 lifespan 只做转换 worker 进程池启动/预热（每个 worker 调用 `warm_up_layout_model()`，预热失败拒绝启动），不初始化数据库、不创建任务目录、不启动维护线程；`/readyz` 检查 worker 池就绪状态与 OCR 服务（发现请求使用 `VL2DOC_OCR__API_KEY`）。

## 第五条：worker 进程池与表格/图片规则

- 默认 `max_concurrent_requests=2`；服务创建同等数量的 `spawn` 独立转换 worker 进程，每个 worker 持有一份由原生 PDF 与 PaddleOCR-VL 共用的版面模型和一条懒加载的 PaddleOCR-VL 管线（OCR 管线在首次 OCR 请求时创建），父进程不加载模型；常驻内存与启动预热时间随并发数增加，GPU 部署时显存占用也随 worker 数增加，设为 `1` 时退化为单 worker。进程池未就绪或损坏时 `/readyz` 与转换请求返回 503，直到服务重启。
- PDF 原生路径只有 `table` 块在原生恢复失败、HTML 无效或所有 `<td>`/`<th>` 去掉空白后无有效文字时，才强制走 VLM 表格识别兜底；独立 `image`/`chart` 块保留图片、不做 OCR；Word 内嵌图片按第三条的单图版面预判规则处理。
- 表格内图片按 DocVortex `NativeTableResult.cells` 的单元格几何插回对应 `<td>`，并加入 `imgs_in_doc` 随 HTML 内联为 data URI，不再追加重复的独立图片块；单元格几何不可用、映射失败或 `table` 走 VLM 兜底时保留原独立图片块，不丢图。

## 第六条：本地模型设备与模型生命周期

- `VL2DOC_ENGINE__DEVICE` 只影响本机的 Paddle 模型：未配置、为空或只含空白时使用 CPU；库调用在每个进程首次解析设备时提醒一次，服务则由主进程启动时输出一次默认 CPU 提醒、worker 不重复；显式 `cpu` 不再输出运行时提醒，服务启动时输出一条 INFO 设备提示，显式 GPU 同样在服务启动时输出 INFO 设备提示；只有显式配置 `gpu:0` 之类的值才启用 GPU，此时设备不可用会抛错并中止预热/初始化，不静默回退 CPU；不支持 macOS MPS/Metal。
- 每个 worker 进程只加载一份 `PP-DocLayoutV4`，由原生 PDF 路径与 PaddleOCR-VL 管线（`_bind_shared_layout_model()`）共用，父进程不加载模型；`warm_up_layout_model()` 是唯一预热入口，`is_layout_model_loaded()` 只读查询，模型在进程生命周期内常驻、不卸载。
- `PaddleOCRVL` 管线懒加载；`restructure()` 使用 `_create_restructure_pipeline()` 的无模型多页重组管线，不创建完整 OCR 管线或第二份版面模型。
- 远端 OCR（`vllm-server`、`sglang-server`、`fastdeploy-server`、`mlx-vlm-server`、`llama-cpp-server`）的识别在远端服务执行，不受 `VL2DOC_ENGINE__DEVICE` 影响；`VL2DOC_OCR__BACKEND=native` 时本地 VL 跟随该设备。仓库 `.env` 的默认后端是 macOS 的 `mlx-vlm-server`，Ubuntu 等部署应在 `.env.local` 覆盖为实际使用的远端后端或 `native`。
- 每个 worker 各占一份模型，worker 数（`max_concurrent_requests`）增加时内存/显存随之增长；GPU 显存不足时设为 `1`，多个 worker 共用配置指定的 GPU，项目不做自动多卡分配。

## 第七条：服务控制台日志与解析进度

- `python -m docparser.service` 默认配置控制台日志：保留 Uvicorn 日志、项目 WARNING/ERROR、PaddleX 的 `Creating model` 提示、一条本地模型设备提示，以及 PDF 解析的逐页进度；隐藏 `Model files already exist`、Paddle C++ glog `TransDataType`、`No ccache found`、`min_pixels`/`max_pixels` 等第三方噪声。库调用不修改全局 logging/warnings。
- `VL2DOC_SERVICE__VERBOSE_LOGS=true` 恢复项目 INFO 与 Paddle/PaddleX 详细日志；默认 `false`。
- 解析进度只在控制台输出：交互式终端由 worker 使用 `tqdm` 显示单行页级进度条；非 TTY 环境只输出开始和完成摘要，不逐页打印；不新增任务状态、进度查询或轮询接口；OCR 路径保留分块识别，按返回的逐页结果回调进度。
