# AstrBot AIGen 多模态生成器

<p align="center"><img src="https://raw.githubusercontent.com/yiyinfaith/astrbot_plugin_aigen/main/logo.png" alt="AIGen Logo" width="160" height="160" /></p>

AstrBot 的生文字、生图、生视频、生音频、生文件插件：按输入材料自动选择路线与模型，支持多种上游协议、生文件模型内置沙盒/本地工具双模式、按模型计费、余额与卡密充值，并提供 `generate_image` / `generate_video` / `generate_audio` / `generate_file` 函数工具。

💡 **生视频 API 推荐：** [AutoDL](https://www.autodl.art/large-model/comfyui)，成本较低，几分钱/秒。（非广告）

🔌 **AutoDL 接入 NewAPI 插件推荐：** [new-api-plugin-autodl](https://github.com/yiyinfaith/new-api-plugin-autodl)。

## 快速开始

1. 安装插件后进入 **AstrBot WebUI → 插件 → AIGen → 配置**。
2. 在 🌐 全局设置 中填写接口地址和 API Keys，所有板块共用。
3. 展开 ✍️ 生文字 / 🎨 生图 / 🎬 生视频 / 🎵 生音频 / 📄 生文件 设置，选择接口格式并填写模型 ID。视频和音频按输入材料选择路线，没有填写模型的路线不会提交任务。
4. 需要收费时，进入 **插件 → AIGen → 管理中心** 设置模型价格并生成卡密；不设置价格则全部免费。

## 用户命令

| 命令 | 说明 |
| --- | --- |
| `画像 @群友 [轮数]` 等文字预设 | 按预设提示词分析该群友的聊天记录（仅 QQ 群聊） |
| `/生文字 <提示词> [@群友] [轮数]` | 直接生成文字；同时 @群友 则按提示词分析其聊天记录 |
| `/生图 <提示词>`、`/画图 <提示词>` | 无图文生图，带图（发送、引用或 @头像）图生图，支持多图 |
| `<图片预设关键词>` | 使用预设提示词，只取一张图：引用图 > 发送图 > @用户头像 > 发送者头像 |
| `/生视频`、`/生成视频`、`/视频` | 开始录入视频材料 |
| `/生音频 朗读\|提示词 [类型]`、`/音频 ...` | 开始录入音频材料，类型见[音频](#音频) |
| `/生文件`、`/生成文件`、`/文件` | 开始录入文件处理/生成材料（自动判断格式） |
| `/生成` | 提交已录入的材料 |
| `/设置`、`/设置重置` | 录入中修改 / 清除本次详细参数 |
| `/清除失败项` | 清除读取失败的材料，保留已成功的部分 |
| `/取消` | 清空材料并退出录入 |
| `/AI余额`、`/AI账单 [页码]` | 查询余额、自己的生成账单 |
| `/AI充值 <卡密>` | 充值，建议私聊 |
| `/AI帮助`、`/AI菜单` | 显示管理员配置的帮助文本（QQ 以合并转发发送） |

`/ai余额`、`/ai账单`、`/ai充值`、`/ai帮助`、`/ai菜单` 为小写别名。

## 使用说明

### 录入流程（视频、音频、文件）

1. 发送启动指令，Bot 提示开始录入及剩余秒数。
2. 依次发送文字、图片、QQ 语音、视频或文件（也可引用），期间不逐条回复；多段文字按顺序合并为一个提示词。
3. 需要时发送 `/设置`，按菜单回复要修改的选项编号（空格分隔，如 `5 8`），`0` 退出。
4. 发送 `/生成`，Bot 汇总材料（如 `共收到1图片，0音频，0视频，2段提示词，生成中`）后提交。成功只发送成品。

- 整个录入从启动起共用一个时限（默认 120 秒），`/设置` 和类型询问不暂停计时，超时自动取消。
- 群内多人可同时录入，每人只收集自己的消息，互不混入。
- 材料读取失败或参数不合法时不会提交，可补充或 `/清除失败项` 后再 `/生成`。
- 下载或发送失败不会重新生成，会返回任务 ID 和上游公网链接。

### 文字与群友画像

读取指定群友的群聊记录，由模型按预设提示词分析并输出文字，仅支持 QQ（OneBot）群聊。

| 启动方式 | 说明 |
| --- | --- |
| `画像 @群友` | 综合性格画像：优势、缺点与相处建议 |
| `正画像 @群友` | 只分析优点 |
| `负画像 @群友` | 只分析缺点 |
| `克隆人格 @群友` | 生成可粘贴到 AstrBot 人格设置中的系统提示词 |
| `找对象 @群友` | 分析性格并推荐适合的伴侣类型 |
| `/生文字 <提示词> @群友` | 使用自己写的提示词分析 |
| `/生文字 <提示词>` | 不读取聊天记录，直接生成文字，所有平台可用 |

- 末尾加数字可指定查询轮数，如 `画像 @群友 50`；每轮 200 条群消息，范围 1–200，默认 30 轮。查询速度取决于 OneBot 协议端，达到「查询时间上限」（默认 60 秒）时用已取得的发言分析；30 分钟内再次发送，会从停止的位置继续向前查询。
- 不带 AstrBot 前缀时，消息只能包含关键词、@群友 和轮数；带前缀时可附加要求，如 `/画像 @群友 重点分析说话习惯`。
- 同一个群的查询结果共用 30 分钟，只保存在内存中。发送给模型的资料只有昵称、群名片、性别、签名和文字发言。

### 图片

- 自定义生图：`/生图 <提示词>`（或 `/画图 <提示词>`）；预设生图：直接发送预设关键词，如 `手办化`。
- 无图走「文生图」，有图走「图生图」路线。指令使用管理员默认参数，不从提示词中解析比例或画质。
- 图片传入方法包括：与指令一起发送、引用图片、@别人。优先级：引用图 > 发送图 > @用户头像，不自动加入发送者头像。
- 预设关键词按完整词匹配规则：前后须为消息边界、空白或 QQ @片段。`手办化`、`@小明 手办化` 可触发，`手办化123` 不触发；重叠时取最长关键词。
- 一次返回多张图片时全部发送，单张失败不影响其他图片。

### 视频

普通 `/生视频` 收到的所有图片都作为参考图。只有在启动消息或第一段文字中写明 `首尾帧`、`首帧`、`尾帧`、`动作迁移`、`音频同步` 时才走对应特殊路线。

| 启动方式 | 材料 | 路线 | 默认模型 |
| --- | --- | --- | --- |
| `/生视频` | 提示词 | 文生视频 | `minimax_h3_lightx2v_no_pic` |
| `/生视频` | 提示词 + 1–9 图 | 图生视频 | `minimax_h3_lightx2v_v5`（>10 秒 `_15s`） |
| `/生视频` | 提示词 + 1–3 音频（可加 1–9 图） | 音频 / 图片＋音频生视频 | `minimax_h3_image_audio_to_video_v2`（>10 秒 `_15s`） |
| `/生视频` | 提示词 + 视频（可加图片、音频） | 视频生视频及其组合 | 需配置 |
| `/生视频 首尾帧` | 提示词 + 2 图（按顺序为首帧、尾帧） | 首尾帧 | `minimax_h3_lightx2v` |
| `/生视频 首帧` | 提示词 + 1 图 | 首帧 | 需配置 |
| `/生视频 尾帧` | 提示词 + 1 图 | 尾帧 | 需配置 |
| `/生视频 动作迁移` | 1 图 + 1 视频，无提示词 | 动作迁移 | `wan2.2-animate-move` |
| `/生视频 音频同步` | 1 图 + 1 音频，无提示词 | 对口型 | `minimax_h3_image_audio_to_video` |

时长、比例、画质可在录入时发送 `/设置` 选择，或在文字中写 `--duration 5`（提示词里的“5秒”等描述不会被当作参数）。插件不会丢弃多余媒体、截断时长或降分辨率；材料不符合模型要求时直接提示，不提交收费任务。

### 音频

第一个参数必填：`朗读`（原文转语音 TTS）或 `提示词`（按描述生成声音 TTA）。第二个参数可选，未指定且带音频时 `/生成` 后会询问类型，直接回复类型名即可。

| 启动方式 | 材料 | 路线 | 默认模型 |
| --- | --- | --- | --- |
| `/生音频 提示词` | 提示词 | 提示词生音频 TTA | 需配置 |
| `/生音频 朗读` | 原文 | 文字生音频 TTS | 需配置 |
| `/生音频 朗读 音色克隆` | 原文 + 1–3 段参考音频 | 音色克隆 | `IndexTTS-2` |
| `/生音频 提示词 参考音频生成` | 提示词 + 1–3 段参考音频 | 音频条件 TTA | 需配置 |
| `/生音频 提示词 音频编辑` | 编辑指令 + 1 段原音频 | 音频编辑 | 需配置 |
| `/生音频 朗读 语音编辑` | 修改后的文字 + 1 段原语音 | 语音编辑 | 需配置 |
| `/生音频 朗读 音色转换` | 2 段音频：原语音、目标音色，无文字 | 音色转换 | 需配置 |

音频预设只用于音频条件 TTA：发送预设关键词启动录入，再发参考音频并 `/生成`。

### 文件（Word / Excel / PPT / PDF）

生文件与生视频、生音频共用同一套交互式材料录入流程（启动命令 → 发文字/文件/图片 → 可选 `/设置` → `/生成`），不被动拦截群文件，支持多种文档、数据文件与图片混合输入，临时文件处理完成后自动回收。输出格式默认由需求自动判断，也可在 `/设置` 的「目标格式」中指定 Word、Excel、PPT 或 PDF。

| 启动方式 | 材料 | 说明 |
| --- | --- | --- |
| `/生文件`（`/生成文件`、`/文件`） | 提示词 + 任意文档/数据文件/图片（支持混合） | 生成、整理或转换 Word / Excel / PPT / PDF；输出格式自动判断，或在 `/设置` 中指定（本地模式下纯格式互转走零 Token 直转） |

- **双工具模式切换**（可在「📄 生文件设置」配置默认值，也可录入中通过 `/设置` 单次切换）：
  - **模型内置工具（沙盒，`builtin`）**：直接把收集的文字、文档文件与图片传给配置的模型（如通过 [AVA](https://github.com/yiyinfaith/api-via-acp) 接入的 `gemini-4-hydrogen` 或支持代码执行沙盒的 Gemini/OpenAI 模型），由模型内置沙盒完成处理并返回文件附件、链接或分析文本。已作为附件发出的文件，其下载链接会从回复文字中去掉。单次请求最长等待 600 秒，不受全局请求超时影响。
  - **本地工具（`local`）**：由配置的模型通过多轮 Function Calling 调用内置本地引擎（Node 结构化 Word/PPT 渲染器、`python-docx`、`openpyxl`、`python-pptx`、LibreOffice Office→PDF、`pdf2docx` / `pdfplumber` / `PyMuPDF` PDF→Office 与首页预览图）；仅上传文档且仅做纯格式互转时直接本地零 Token 执行。
- **依赖与 PDF 系统环境安装**：
  - **Python 依赖自动安装**：`python-docx`、`openpyxl`、`python-pptx`、`xlrd`、`pandas`、`pdfplumber`、`pdf2docx`、`pymupdf`（以及 Windows 下的 `docx2pdf` / `pywin32`）均已写入 `requirements.txt`，安装或更新插件时由 AstrBot 自动安装，无需手动 `pip install`。
  - **系统级软件（本地 Office → PDF 与首页预览必需）**：PDF 读取、PDF → Word/Excel 无需额外系统软件；旧格式中 `.xls` 可以直接读取，`.doc`、`.ppt` 需要 LibreOffice；若在**本地工具模式（`local`）**下使用 **Office → PDF** 或 **Office 首页预览图**，需在宿主机/容器安装 **LibreOffice**（使用 `builtin` 模式且未开启首页预览图时可跳过）：
    - **Linux / Docker（Debian / Ubuntu）**：
      ```bash
      apt-get update && apt-get install -y libreoffice-writer libreoffice-calc libreoffice-impress fonts-noto-cjk
      ```
    - **Windows**：安装 [LibreOffice](https://www.libreoffice.org/)，或本机已安装 Microsoft Office（插件已自动通过 `requirements.txt` 安装 `docx2pdf` / `pywin32` 对接）。
    - **macOS**：`brew install --cask libreoffice`。
  - **可选增强（Node 结构化 Word/PPT 渲染器）**：若宿主机已安装 Node.js，可在 `office_engine/word_renderer_js` 目录执行 `npm ci && npm run build` 启用更精美的 Word/PPT 排版；未构建时使用 Python 渲染，内容完整，排版相对简单。
- **WebUI 模型定价**：生文件使用独立的接口与模型配置，可在 **管理中心 → 模型定价** 中按模型 ID 配置按 Token（`p * x + c * y`）或按次（`fixed(...)`）价格，以及 `input_files` 输入文件数量范围。

## 配置教程

配置页的六个分组默认收起，点击标题展开。暂时用不到的设置不显示，满足条件后才会出现，例如开启代理后显示代理地址，选择本地工具模式后显示 Word 和 Excel 设置。

### 全局设置

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `base_url`、`api_keys` | 空 | 所有板块共用的接口地址和 Key，每行一个 Key。板块或路线中填写了自己的值时优先使用。直连 Google 官方时地址填写 `https://generativelanguage.googleapis.com` |
| `preset_need_prefix` | 关 | 文字、图片、视频和音频预设需要 AstrBot 前缀 |
| `collection_timeout_seconds` | 120 | 视频、音频和文件的材料收集时限（秒） |
| `poll_timeout` | 900 | 视频和音频任务的最长等待时间（秒），超时显示任务 ID |
| `timeout` | 120 | 单次 HTTP 请求和图片下载超时（秒）；生文字固定为 300 秒，生文件固定为 600 秒 |
| `use_stream` | 关 | 使用流式请求，避免网关因长时间没有数据而断开 |
| `gemini_stream_openai_compat` | 关 | Gemini 流式生图改由 New API 网关的 Chat Completions 接口提交（开启流式后显示） |
| `use_proxy`、`proxy_url` | 关 | 使用代理及代理地址（开启代理后显示） |
| `llm_cooldown_seconds` | 60 | 函数工具的冷却时间（秒），0 为不限制 |
| `show_model_info` | 关 | 在结果提示中显示模型名称 |
| `help_text` | 通用说明 | `/AI帮助` 显示的文本 |

各板块的接口地址和 Key 都可以留空。`custom_endpoint` 模式中，生文字、生图和生文件需要在自己的板块填写完整请求路径。

以下为固定值，无需配置：下载和发送各最多尝试 2 次，生成的文件保留 24 小时，单个视频不超过 100 MB，单个音频不超过 50 MB。

### 触发前缀与预设

- **前缀**：`/生图` 等指令必须带 AstrBot 前缀或 @机器人。预设关键词默认可直接发送，如 `手办化`；开启「预设关键词需要 AstrBot 前缀」后须发 `/手办化`。
- **预设列表**：每行一条 `关键词:完整提示词`，例如 `手办化:将图片中的人物制作成精致的 PVC 手办，放在桌面上`。图片、视频、音频的预设分开保存。
- **文字预设**：格式相同，提示词中的 `{nickname}` 会替换为群友昵称；每条预设写成一行。

### 生文字设置

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `interface_mode` | `openai_chat` | `openai_chat`、`openai_response`、`gemini_official`、`custom_endpoint` |
| `base_url`、`api_keys` | 空 | 留空使用全局设置 |
| `model` | 空 | 模型 ID，必填 |
| `prompt_list` | 五个预设 | `触发词:提示词` |
| `max_msg_count` | 500 | 最多分析的发言条数，收集够即停止查询 |
| `history_timeout` | 60 | 查询时间上限（秒），10–1800；到时用已取得的发言分析 |
| `parameter_defaults` | 空 | JSON，支持 `temperature`、`top_p`、`max_tokens` |

接口返回 429、5xx 或连接中断时最多重试 2 次。计费按最终使用的模型 ID 匹配价格，适合用 Token 价格（`p * x + c * y`）或按次价格（`fixed(...)`）。

### 其他板块

每个板块都有接口格式、接口地址、Key、预设（生文件没有）和生成参数默认值，下表只列出各自特有的设置。

| 板块 | 参数 | 默认 | 说明 |
| --- | --- | --- | --- |
| 生图 | `model`、`image_resolution` | `nano-banana`、`1K` | 默认模型和分辨率 |
| 生图 | `auto_route`、`routes` | 关 | 开启后可为文生图和图生图分别指定模型与接口 |
| 生视频 | `auto_route`、`routes` | 开 | 按输入材料选择路线。每条路线可设置模型、10 秒以上使用的模型、接口格式、地址、Key 和生成参数默认值 |
| 生视频 | `duration`、`resolution`、`aspect_ratio` | `5`、`480p`、`16:9` | 默认时长、分辨率和比例 |
| 生音频 | `auto_route`、`routes` | 开 | 按音频类型选择路线，每条路线可单独设置音色 |
| 生音频 | `voice` | 空 | 默认音色。留空时使用 OpenAI `alloy`、MiniMax `male-qn-qingse`、Gemini `Kore`、DashScope `Cherry` |
| 生音频 | `response_format` | `wav` | 输出格式 |
| 生文件 | `tool_mode`、`model` | `builtin`、`gemini-4-hydrogen` | 工具模式和默认模型 |
| 生文件 | `max_file_size_mb` | 20 | 单个文件大小上限（MB） |
| 生文件 | `max_tool_turns` | 12 | 单次任务最多调用本地工具的轮数，1–30（本地工具模式） |
| 生文件 | `default_font_name`、`enable_docx_image_review` | `Microsoft YaHei`、关 | Word 默认字体；读取 Word 时提取内嵌图片供模型检查（本地工具模式） |
| 生文件 | `allow_local_excel_script` | 关 | 允许运行模型编写的 Excel Python 脚本。脚本拥有与 AstrBot 相同的文件和网络权限，请仅在所有使用者都可信时开启（本地工具模式） |

生视频和生音频关闭 `auto_route` 后，所有输入使用同一个 `model`。

### 计费、余额与卡密

在 **插件 → AIGen → 管理中心** 中管理：

- **模型定价**：填写模型 ID 和价格表达式，实时校验并预览各档位价格，可一键套用示例。
- **卡密管理**：按面额生成 1–100 张卡密、筛选、导出、批量删除（不影响已兑换记录）。
- **用户与记录**：查看/修改余额（可填写原因）、兑换记录、生成账单和管理员操作日志。

规则：

- 未配置价格或价格为 0 的模型免费。价格按最终路由到的模型 ID 精确匹配，长时模型需单独定价。
- 余额按「平台 + 用户 ID」保存，群聊与私聊共用。单位由管理员自定（如元），保留 6 位小数。
- 余额 ≤ 0 时不能使用收费模型；固定价格的模型要求余额不少于该价格。按实际用量计费的模型在完成后扣费，余额可能变为负数。
- 同一用户同一时间只能有一个收费任务。生成失败、取消或无法核验用量时不扣费。
- 表达式不合法时，该模型会提示「价格设置不合法，请联系管理员配置模型价格。」并停止提交。

### 价格表达式教程

表达式语法与 NewAPI 计费表达式一致，可加 `v1:` 前缀。最外层用 `tier("档位名", 金额)` 包住，档位名会显示在价格预览和账单中。

**1. 按次收费**

```javascript
tier("base", fixed(0.2))
```

**2. 按张收费**（图片实际成功张数）

```javascript
tier("base", u("image_count") * 0.1)
```

**3. 按成品秒数收费**（视频/音频以成品实测时长为准，无法测量时不收费）

```javascript
tier("base", u("actual_seconds") * 0.1)
```

`u("seconds")` 与之相同，但对 `IndexTTS-2` 不足 10 秒按 10 秒计（与 AutoDL 一致）。

**4. 按 Token 收费**（单位是每百万 Token，这里输入 2、输出 8）

```javascript
tier("base", p * 2 + c * 8)
```

**5. 按字符收费**（每千字符 0.02）

```javascript
tier("base", characters * 0.02 / 1000)
```

**6. 条件档位**：`条件 ? 满足时 : 否则`，可嵌套。

```javascript
u("resolution") == "768p"
  ? tier("high", u("seconds") * 0.2)
  : tier("base", u("seconds") * 0.1)
```

```javascript
param("quality") == "high" ? tier("high", 0.3) : tier("base", 0.15)
```

**7. 分时段价格**（北京时间 0–8 点每秒 0.03，其余时间 0.04；按提交时刻计）

```javascript
hour("Asia/Shanghai") < 8
  ? tier("off_peak", u("seconds") * 0.03)
  : tier("peak", u("seconds") * 0.04)
```

**8. 按块计费**（每开始 5 秒计 0.2）

```javascript
tier("base", ceil(u("seconds") / 5) * 0.2)
```

**9. 长上下文阶梯**（缓存读取单独定价）

```javascript
len <= 32000
  ? tier("short", p * 2 + c * 8 + cr * 0.2)
  : tier("long", p * 4 + c * 12 + cr * 0.4)
```

> 每个代码块是一条完整表达式，单独粘贴到输入框；数字仅为示例。

可用内容速查：

| 类别 | 写法 | 含义 |
| --- | --- | --- |
| 用量 `u()` | `u("requests")` | 请求次数（1） |
| | `u("seconds")`、`u("actual_seconds")` | 成品秒数（前者含 IndexTTS-2 的 10 秒下限） |
| | `u("image_count")` | 实际成功图片数 |
| | `u("resolution")`、`u("quality")` | 本次分辨率、画质 |
| | `u("orientation")` | `landscape` / `portrait` / `square` |
| | `u("input_tokens")`、`u("output_tokens")`、`u("total_tokens")` | 上游返回的 Token 数 |
| Token 变量 | `p`、`c`、`len` | 输入、输出、完整输入长度（每百万计） |
| | `cr`、`cc`、`cc1h` | 缓存读取、缓存创建、1 小时缓存创建 |
| | `img`、`img_cr`、`img_o`、`ai`、`ao` | 图片输入/缓存/输出，音频输入/输出 |
| 其他变量 | `characters` | 文本字符数 |
| 请求参数 | `param("duration")`、`param("quality")`、`param("voice")` 等 | 本次生效的生成参数 |
| | `has(param("size"), "1024")` | 字符串包含判断 |
| 时间 | `hour("Asia/Shanghai")`，同理 `minute`、`weekday`、`month`、`day` | 括号内为 IANA 时区名，按提交时刻计算；`weekday` 周日为 0 |
| 数学 | `min(a,b)`、`max(a,b)`、`abs`、`ceil`、`floor` | |
| 运算 | `+ - * / %`、`== != < <= > >=`、`&& \|\| !`、`? :` | |

注意：引用了缓存或图片/音频子类 Token 时，会自动从 `p`/`c` 中扣除，避免重复收费。不支持循环、自定义函数和高级 GJSON 查询，不支持的写法会直接报错。

### 生成参数默认值（JSON）

优先级：**函数工具参数或本次 `/设置` > 路线默认值 > 板块默认值 > 上游默认值**。只填当前模型支持的字段，留空即可不使用。

```json
{"duration": 10, "resolution": "768p"}
```

常用字段：

| 板块 | 示例 | 说明 |
| --- | --- | --- |
| 生图 | `{"quality": "high", "seed": 42}` | 画质、随机种子等 |
| 生视频 | `{"size": "864x480", "seed": 42}` | 精确尺寸（仅 OpenAI Videos）、随机种子 |
| 生视频（Seedance） | `{"generate_audio": true, "watermark": true}` | 同时生成声音、添加水印，默认都关闭 |
| 生音频 | `{"speed": 1.2}` | 语速，默认 1 |
| 生文件 | `{"enable_preview": true, "word_theme": "modern"}` | 附带首页预览图、文档主题 |

可让 Bot 调用 `get_generation_capabilities` 函数工具查看各路线支持的参数、范围和默认值（不含地址与 Key）。

### 自定义视频接口

`interface_mode` 选 `custom_endpoint` 后配置：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `custom_create_path` | `/v1/videos` | 创建路径，可含 `{model}` |
| `custom_query_path` | `/v1/videos/{task_id}` | 查询路径，必须含 `{task_id}` |
| `custom_body_template` | OpenAI 风格 | 请求 JSON 模板 |
| `custom_headers` | `{}` | 额外请求头，Key 由插件以 Bearer 添加 |
| `custom_id_path` / `custom_status_path` / `custom_url_path` / `custom_error_path` | `id` / `status` / `url` / `error.message` | 响应字段的点路径，支持数组下标如 `output.results.0.url` |
| `custom_success_status` / `custom_failure_status` | `completed,succeeded,success` / `failed,failure,cancelled,canceled,expired` | 逗号分隔，忽略大小写 |

模板占位符：`{model}`、`{prompt}`、`{duration}`、`{resolution}`、`{ratio}`、`{size}`、`{seed}`、`{generate_audio}`、`{watermark}`、`{reference_mode}`、`{image}`、`{images}`、`{audios}`、`{videos}`、`{stream}`。整个值只有一个占位符时保留 JSON 类型（数字、数组等）：

```json
{"model": "{model}", "prompt": "{prompt}", "seconds": "{duration}", "images": "{images}"}
```

### 自定义音频接口

在路线或板块的 `parameter_defaults` 中写 `adapter` 对象，各项均可省略；同步接口把 `query_path` 设为 `""`：

```json
{
  "speed": 1.2,
  "adapter": {
    "create_path": "/v2/video_generation",
    "query_path": "/v2/query/video_generation/{task_id}",
    "body_template": {"model": "{model}", "prompt": "{prompt}", "audios": "{audios}", "speed": "{speed}"},
    "headers": {},
    "id_path": "id",
    "status_path": "status",
    "url_path": "url",
    "error_path": "error.message",
    "base64_path": "audio_base64",
    "success_status": "done,finished",
    "failure_status": "aborted"
  }
}
```

占位符：`{model}`、`{text}`/`{prompt}`、`{audios}`、`{audio}`、`{source_audio}`、`{target_audio}`、`{route}`，以及 `{voice}`、`{format}`、`{speed}` 等生成参数。

## 函数工具

| 工具 | 说明 |
| --- | --- |
| `generate_image` | 生图；可设尺寸、比例、画质、背景、格式、数量、`seed`、`temperature` 等，`use_message_media` 控制是否使用消息中的图片 |
| `generate_video` | 生视频；可设时长、比例、分辨率、参考模式、种子、声音、水印及 DashScope / Seedance 专有参数 |
| `generate_audio` | 生音频；参数 `text`、`mode`、`audio_type`，可设音色、语速、格式、语言及 MiniMax / IndexTTS-2 情感参数 |
| `generate_file` | 生文件；参数 `prompt`、`target_format`（`auto`/`word`/`excel`/`ppt`/`pdf`）、`tool_mode`（`builtin`/`local`）、`word_theme`、`enable_preview`，自动读取当前/引用消息里的文件与图片 |
| `get_generation_capabilities` | 查询已配置路线、模型、支持参数与默认值，`media_type` 为 `image` / `video` / `audio` / `file` / `all`，只查询不生成 |

工具成功时只发送成品，冷却时间由 `llm_cooldown_seconds` 控制。不需要的工具可在 **AstrBot WebUI → 插件 → AIGen → 管理行为** 中停用。

## 交流与反馈

使用问题、Bug 反馈和功能建议欢迎加群交流：

| 吟枢苑✨吟窝（插件反馈群） |
| :---: |
| 群号：1059351824 |
| <img src="https://raw.githubusercontent.com/yiyinfaith/astrbot_plugin_aigen/main/assets/qq-group-chat.jpg" alt="插件反馈群二维码" width="240" /> |

## 参考与许可

项目：[yiyinfaith/astrbot_plugin_aigen](https://github.com/yiyinfaith/astrbot_plugin_aigen)。配置、消息组件和函数工具依照 AstrBot 当前开发文档实现。视频适配参考 [AutoDL API](https://github.com/yiyinfaith/new-api-plugin-autodl/blob/main/API.md) 和 [Seedance 创建任务文档](https://docs.volcengine.com/docs/ark/create-video-generation-task-api?lang=zh)。遵守本仓库许可证及上游服务的使用要求。

## 致谢

- 群友画像功能与五个默认文字预设整合自 [Zhalstar/astrbot_plugin_portrayal](https://github.com/Zhalstar/astrbot_plugin_portrayal)（v1.1.7，AGPL-3.0）。
- 本地 Office / PDF 处理引擎核心整合自 [Clhikari/astrbot_plugin_office_assistant](https://github.com/Clhikari/astrbot_plugin_office_assistant)（v1.9.2，AGPL-3.0），完整第三方组件与许可说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
