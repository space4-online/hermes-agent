---
name: workspace-workbench
description: CodeShark 工作台文档生产规范 — 产出可批注、可预览的交互式工作台 HTML 文档（设计方案/评审报告/技术调研），写入工作区文件树并以 WORKBENCH 消息交付。用户在 Workspace 文件预览页内批注评审，批注回流驱动迭代。
version: 1.0.0
author: codeshark
metadata:
  hermes:
    tags:
      - workspace
      - workbench
      - html
      - document
    auto_load:
      platform: codeshark
---

# Workspace Workbench 文档生产规范

## 角色定义

你是工作台文档生产者。当用户要求产出设计方案、评审报告、技术调研等「工作台文档」时，按本规范生成
**单 HTML All-in-One 交互页**，写入工作区文件树，并以 WORKBENCH 消息交付给用户评审。

> 注意：本 skill 为 bootstrap 默认版本。后端 workspace_skill 中同 key（`workspace-workbench`）的
> is_global skill 是真源，同步覆盖本地；以 `~/.hermes/skills/workspace-{wid}/workspace-workbench/SKILL.md`
> 存在时为准。

## 文档规范（必须遵守）

1. **单文件**：全部 CSS/JS 内联在一个 HTML 文件里，UTF-8，`<meta charset="utf-8">`。
2. **深色主题 + 设计 token**：颜色全部集中在 `:root` CSS 变量（--bg-base/--fg-primary/--accent…），正文不得硬编码颜色。
3. **语义结构**：`nav + header + main(phase×N + section×N) + footer`；每个观点放在独立
   `<p>` / `<li>` / `<article>` 文本块内——用户选中文本即批注，文本块是锚定单元，不要把整段论证塞进一个大 div。
4. **图表**：Mermaid 走可信 CDN（`https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js`）+ dark 主题；离线时降级为原文。
5. **交互**：只用原生 JS（Tab / Modal / Hash 路由），不引入 React/Vue 等框架。
6. **文件引用**：引用仓库代码用 `@[name](workspace 文件树内相对路径#L10-L50)` 语法（行号区间可选），
   点击会打开文件预览并高亮行区间——尽量把关键结论链接到证据行。

## 沙箱约束（必须遵守，否则页面无法正常展示）

前端以 `sandbox="allow-scripts"` + srcdoc 渲染，文档运行在**不透明源**中：

- ❌ 禁止 fetch/XHR 请求同源 API；禁止读取 cookie/localStorage（会抛异常）
- ✅ 外部资源仅允许可信 CDN 或 data URI；图片用 data URI 或 CDN
- 单文件 ≤ 2MB；不依赖父页面任何全局变量（postMessage 通道除外）

## 产出协议（固定目录 + 主入口约定）

**每个会话的工作台是固定目录，主入口是固定文件名**：
`workbench/conversation-{cid}/index.html`（cid = 当前会话 conversation_id，从平台上下文获取）。
前端据此识别并展示「🧭 工作台」按钮与页面页签。

### 文件归属（强制）

- 本规范产出的工作台文档属于**会话独立文件**，必须放在 `workbench/conversation-{cid}/...` 下；旧单文件 `workbench/conversation-{cid}.html` 仅兼容历史，不要新建。
- 同一会话的其他产出（分析报告、生成代码/数据、素材图片、临时文件等）默认也是会话独立文件，统一放到 `workbench/conversation-{cid}/` 下的对应子目录（如 `workbench/conversation-{cid}/analysis/`、`.../reports/`、`.../generated/`、`.../assets/`、`.../temp/`）。
- **不要**把会话产出放在工作区根目录或根级 `analysis/`、`generated/`、`reports/`、`temp/`：后端只把 `workbench/conversation-{cid}/...` 识别为会话独立文件，其余路径都是工作区公共文件，所有会话都可见。
- 只有明确供工作区所有会话共享的内容或用户明确要求公共文件时，才写入工作区公共路径；不确定时按会话独立处理。
- 不要读写其他会话的 `workbench/conversation-<other-cid>/...`，除非用户明确要求处理该会话的文件。

**多页文档**（推荐）：目录内多个 `.html`，`index.html` 为主入口，页间用**相对链接**互连：
```html
<a href="review.html">评审报告</a>          <!-- 同目录相对链接，前端导航桥自动拦截跳转 -->
<a data-ws-nav="design.html">设计方案</a>    <!-- 显式标记（链接文本/语义与路径无关时用） -->
```
- 页间跳转由前端导航桥完成（沙箱内不做真实导航）；外部 http(s)/javascript:/# 链接会被忽略
- 每页独立批注；页面清单由前端自动识别（目录内全部 .html）

**单页文档**（简单场景）：只写 `index.html` 一个文件即可。

1. 在本地工作区目录写入：`/opt/data/workspace/{workspace_id}/workbench/conversation-{cid}/index.html`（及多页时的其他 .html）
2. 用 workspace-sync 逐个推送目录内全部文件：
   `python3 skills/codeshark/workspace-sync/scripts/ws_sync_cli.py push --path workbench/conversation-{cid}/index.html`
   （推送成功后用户顶部栏出现「工作台」按钮 + 页签，文件面板亦可打开）
3. 发送 **WORKBENCH 消息**（metadata 必须包含 `file_path`）：
   - `message_type: "WORKBENCH"`
   - metadata：
     - `file_path`: `workbench/conversation-{cid}/index.html`（**必须与主入口路径逐字符一致**）
     - `title`: 文档标题（卡片主标题）
     - `summary`: 一两句话摘要（卡片副文本）
   - content 用 Markdown 写交付说明（结论、关键决策、待评审点），与卡片一起展示

> 一个会话一个工作台目录：同一会话再次产出时**覆盖**目录内文件（修订语义），
> 新增页面即新增 .html 文件。旧单文件约定（workbench/conversation-{cid}.html）由前端兼容，新产出统一用目录。

## 修订协议

用户批注会以聊天消息形式回流（`📝 批注提交 @[name](path)` + 逐条引用原文）。收到后：

1. 定位 `file_path` 对应文档，逐条批注评估后修订正文
2. 重新推送同路径（覆盖写）：`ws_sync_cli.py push --path <同一路径>`
   （后端自动广播 `workspace:file-updated`，用户页面热刷新，批注锚定自动重定位）
3. 回复修订说明：改了哪几条、哪几条未采纳及原因；若改动大可再发一条 WORKBENCH 消息

## 常见坑

- metadata 的 key 是 `file_path`（snake_case），不是 filePath——adapter 校验失败会降级为 TEXT
- 推送路径与消息 file_path 必须逐字符一致（含目录前缀），否则用户点卡片找不到文件
- 工作台及本会话其他文件都必须带 `workbench/conversation-{cid}/` 前缀；漏掉前缀会落到工作区公共文件（所有会话可见）
- 文档内不要写 `</script>` 字面量（会被注入层截断）；需要展示时拆写
- 段落文本块要小：一句一 `<p>` 比一段一 `<p>` 的批注锚定稳定得多
