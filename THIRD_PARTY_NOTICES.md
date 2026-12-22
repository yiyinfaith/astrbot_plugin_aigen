# 第三方许可与版权说明

本项目以 GNU Affero General Public License v3.0 发布（见 [LICENSE](LICENSE)）。以下开源项目的组件与设计在遵循其原许可证的前提下被整合或改写并入本插件。

## astrbot_plugin_office_assistant

- 仓库：https://github.com/Clhikari/astrbot_plugin_office_assistant
- 作者：Clhikari
- 许可：GNU AGPL-3.0（与本插件相同）
- 使用范围：整合其 v1.9.2 的本地 Office/PDF 引擎核心（`office_engine/`），包括文档结构化模型（`document_core/`、`domain/document/`、`domain/workbook/`、`shared_contracts/`）、Node 结构化 Word/PPT 渲染器（`office_engine/word_renderer_js/`）、`OfficeGenerator`、`PDFConverter`、`PreviewGenerator` 与受控 Excel 脚本模板。
- 改动与重写：移除了原插件的被动文件拦截、持久化工作区及主会话 Hook；将其重构为 AIGen 统一的「📄 生文件设置」模块（`file_router.py`、`file_inputs.py`、`file_local_tools.py`、`file_api_manager.py`），新增模型内置沙盒工具与本地工具双模式切换、独立模型接口配置、AIGen WebUI 模型计费与多轮 Token 累加结算、交互式 `/生文件` → `/设置` → `/生成` 录入流程，以及统一的 `generate_file` LLM 函数工具。

## astrbot_plugin_portrayal

- 仓库：https://github.com/Zhalstar/astrbot_plugin_portrayal
- 作者：饰乐
- 许可：GNU AGPL-3.0（与本插件相同）
- 使用范围：v1.1.7 的五个内置提示词（`_conf_schema.json` 中 `text_settings.prompt_list` 的默认值），以及「读取群聊记录 → 由模型分析」的功能设计与材料文案（`chat_history.py`）。
- 改动与重写：提示词改为本插件的单行预设格式，「找对象」重新整理了编号；聊天记录读取、模型调用、画像保存均已重写，并接入 AIGen 的配置、计费与统计。

## 前端第三方依赖

- `views/admin/vendor/` 下的前端库版权与许可说明见 [views/admin/vendor/NOTICE.md](views/admin/vendor/NOTICE.md)。
