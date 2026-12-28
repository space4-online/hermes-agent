"""
CodeShark workspace platform adapter.

Connects CodeShark backend to Hermes gateway using the standard Platform Adapter
pattern — equivalent to DingTalk/Feishu/Telegram adapters but with HTTP push
as the transport layer.

Message flow:
  1. Backend POST /incoming → adapter receives user message
  2. Adapter emits MessageEvent → gateway routes to SessionStore → AIAgent
  3. Agent produces reply → Adapter.send() → POST to backend Bot API

Requires:
  - aiohttp (already available in the gateway)
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime
from typing import Any, Dict, Optional

try:
    from aiohttp import web
    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False
    web = None  # type: ignore[assignment]

try:
    import aiohttp
    AIOHTTP_CLIENT_AVAILABLE = True
except ImportError:
    AIOHTTP_CLIENT_AVAILABLE = False
    aiohttp = None  # type: ignore[assignment]

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageType,
    SendResult,
)

logger = logging.getLogger(__name__)

# Defaults
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8645
# 幂等缓存：记录已处理的 message_id，防止后端重复推送
_DEDUP_CACHE_MAX = 2000
_DEDUP_TTL_SECONDS = 300  # 5 分钟


class CodesharkAdapter(BasePlatformAdapter):
    """CodeShark workspace platform adapter.

    消息接收：后端 POST /incoming 推送用户消息到此 adapter
    消息回复：调用后端 Bot API POST /v2/workspace/bot/{wid}/messages
    流式回复：GatewayStreamConsumer 先 send 建一条消息，再 edit_message 原地更新正文
    """

    # 支持编辑已发送消息（流式输出原地更新）
    SUPPORTS_MESSAGE_EDITING = True
    # 后端 workspace_message.content 为 MySQL TEXT(65535 bytes)，预留 UTF-8 中文膨胀空间
    MAX_MESSAGE_LENGTH = 16000

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform.CODESHARK)
        extra = config.extra or {}

        # HTTP 服务端配置（接收后端推送）
        self._host = str(extra.get("host", os.getenv("CODESHARK_ADAPTER_HOST", DEFAULT_HOST)))
        self._port = int(extra.get("port", os.getenv("CODESHARK_ADAPTER_PORT", str(DEFAULT_PORT))))
        self._secret = str(extra.get("secret", os.getenv("CODESHARK_ADAPTER_SECRET", "")))

        # 多后端配置（backends dict + 旧版单 backend 兼容）
        backends = extra.get("backends", {})
        if backends:
            # 新配置：backends.dev / backends.prod
            self._backends: Dict[str, Dict[str, str]] = {}
            for env_name, env_cfg in backends.items():
                self._backends[env_name] = {
                    "bot_api_url": str(env_cfg.get("bot_api_url", "")),
                    "bot_api_key": str(env_cfg.get("bot_api_key", "")),
                }
            # 默认 backend = 第一个
            self._default_env = extra.get("default_env", list(self._backends.keys())[0])
        else:
            # 旧配置兼容：bot_api_url / bot_api_key 在 extra 顶层 → 包装为 "default" backend
            legacy_url = str(extra.get("bot_api_url", os.getenv("CODESHARK_BOT_API_URL", "")))
            legacy_key = str(extra.get("bot_api_key", os.getenv("CODESHARK_BOT_API_KEY", "")))
            self._backends = {
                "default": {"bot_api_url": legacy_url, "bot_api_key": legacy_key},
            }
            self._default_env = "default"

        # 旧属性兼容（供外部代码可能引用）
        self._bot_api_url = self._backends[self._default_env]["bot_api_url"]
        self._bot_api_key = self._backends[self._default_env]["bot_api_key"]

        # aiohttp 运行时
        self._app = None
        self._runner = None
        self._site = None
        self._http_session: Optional[Any] = None

        # 幂等去重缓存：{message_id: timestamp}
        self._dedup_cache: Dict[str, float] = {}

        # Skill 同步状态：{workspace_id: {lastSync: timestamp, skills: [skillKey, ...]}}
        self._skill_sync_state: Dict[str, dict] = {}
        self._skill_state_file = os.path.join(os.getenv("HERMES_HOME", os.path.expanduser("~/.hermes")), "workspace_skill_state.json")

        # 零信任代理令牌：每条消息携带，Agent 用完后丢弃
        self._delegation_token: Optional[str] = None
        self._delegation_expires: float = 0
        # 当前令牌对应的发送者 userId（用于令牌过期时刷新）
        self._delegation_user_id: Optional[int] = None

        # 工作区 → 后端环境映射：{workspace_id: env_name}
        # 进程重启后由后续消息重建
        self._backend_for_workspace: Dict[str, str] = {}

    # ────────────────────────────────────────────────────────────
    # Backend routing
    # ────────────────────────────────────────────────────────────

    def _get_backend(self, workspace_id: str, env_hint: Optional[str] = None) -> Dict[str, str]:
        """返回 workspace_id 对应的 backend 配置。

        优先级：env_hint > 已记录的 workspace 映射 > default_env
        """
        env = env_hint or self._backend_for_workspace.get(workspace_id) or self._default_env
        if env not in self._backends:
            env = self._default_env
        return self._backends[env]

    # ────────────────────────────────────────────────────────────
    # Source building
    # ────────────────────────────────────────────────────────────

    def _build_source(
        self,
        chat_id: str,
        chat_name: Optional[str] = None,
        chat_type: str = "dm",
        user_id: Optional[str] = None,
        user_name: Optional[str] = None,
        message_id: Optional[str] = None,
    ):
        """构建 SessionSource 用于 session 路由和上下文管理。"""
        return self.build_source(
            chat_id=chat_id,
            chat_name=chat_name,
            chat_type=chat_type,
            user_id=user_id,
            user_name=user_name,
            message_id=message_id,
        )

    # ────────────────────────────────────────────────────────────
    # Lifecycle
    # ────────────────────────────────────────────────────────────

    async def connect(self) -> bool:
        """启动 HTTP 端点，接收后端推送的用户消息。"""
        if not AIOHTTP_AVAILABLE:
            logger.error("[Codeshark] aiohttp not installed, cannot start adapter")
            return False

        try:
            self._app = web.Application()
            self._app.router.add_post("/incoming", self._handle_incoming)
            self._app.router.add_get("/health", self._handle_health)

            self._runner = web.AppRunner(self._app)
            await self._runner.setup()
            self._site = web.TCPSite(self._runner, self._host, self._port)
            await self._site.start()

            # 初始化 HTTP 客户端（用于 Bot API 回复）
            if AIOHTTP_CLIENT_AVAILABLE:
                self._http_session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=30)
                )

            self._mark_connected()
            self._load_skill_state()
            logger.info(
                "[Codeshark] Adapter listening on http://%s:%d",
                self._host, self._port,
            )
            return True

        except Exception as e:
            logger.error("[Codeshark] Failed to start adapter: %s", e)
            return False

    # ────────────────────────────────────────────────────────────
    # Workspace skill sync
    # ────────────────────────────────────────────────────────────

    def _load_skill_state(self) -> None:
        """从磁盘加载 skill 同步缓存。"""
        try:
            if os.path.exists(self._skill_state_file):
                with open(self._skill_state_file, "r") as f:
                    self._skill_sync_state = json.load(f)
                logger.info("[Codeshark] Loaded skill sync state: %d workspace(s)", len(self._skill_sync_state))
        except Exception:
            self._skill_sync_state = {}

    def _save_skill_state(self) -> None:
        """持久化 skill 同步缓存到磁盘。"""
        try:
            os.makedirs(os.path.dirname(self._skill_state_file), exist_ok=True)
            with open(self._skill_state_file, "w") as f:
                json.dump(self._skill_sync_state, f)
        except Exception as e:
            logger.warning("[Codeshark] Failed to save skill state: %s", e)

    async def _sync_workspace_skills(self, workspace_id: str, full: bool = False) -> None:
        """从后端同步 workspace skill 到 Agent 本地 skills 目录。

        full=True:  全量拉取（首次 session 或 /sync-skill 命令）
        full=False: 增量拉取（使用上次 serverTime）
        """
        backend = self._get_backend(workspace_id)
        bot_api_url = backend["bot_api_url"]
        bot_api_key = backend["bot_api_key"]
        if not bot_api_url or not bot_api_key:
            logger.warning("[Codeshark] Skill sync skipped: bot_api_url or bot_api_key not configured for workspace %s", workspace_id)
            return

        state = self._skill_sync_state.get(workspace_id, {})
        since = 0 if full else state.get("lastSync", 0)

        try:
            # 调用后端 API — 按 workspace 路由到对应后端
            api_base = bot_api_url.rstrip("/")
            url = f"{api_base}/v2/workspace/{workspace_id}/bot/skills?since={since}"

            headers = {"X-Bot-Api-Key": bot_api_key}
            async with self._http_session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    logger.warning("[Codeshark] Skill sync failed: HTTP %s", resp.status)
                    return
                data = await resp.json()

            changes = data.get("data", {}).get("skills", [])
            server_time = data.get("data", {}).get("serverTime", 0)

            if not changes:
                logger.debug("[Codeshark] Skill sync: wid=%s no changes", workspace_id)
                return

            # 写入/删除本地 SKILL.md 文件
            skill_dir = os.path.join(
                os.getenv("HERMES_HOME", os.path.expanduser("~/.hermes")),
                "skills", f"workspace-{workspace_id}",
            )
            os.makedirs(skill_dir, exist_ok=True)

            for sk in changes:
                skill_key = sk.get("skillKey", "")
                if not skill_key:
                    continue
                # 每个 skill 一个目录，SKILL.md 为索引文件
                # 这样 scan_skill_commands → iter_skill_index_files 才能发现
                skill_subdir = os.path.join(skill_dir, skill_key)
                path = os.path.join(skill_subdir, "SKILL.md")

                if sk.get("action") == "delete":
                    if os.path.exists(skill_subdir):
                        import shutil
                        shutil.rmtree(skill_subdir)
                        logger.info("[Codeshark] Skill deleted: wid=%s key=%s", workspace_id, skill_key)
                else:
                    skill_md = sk.get("skillMd", "")
                    if skill_md:
                        os.makedirs(skill_subdir, exist_ok=True)
                        with open(path, "w", encoding="utf-8") as f:
                            f.write(skill_md)
                        logger.info("[Codeshark] Skill upserted: wid=%s key=%s", workspace_id, skill_key)

            # 增量注册到 Hermes skill 系统
            try:
                from agent.skill_commands import scan_skill_commands
                scan_skill_commands()
            except Exception:
                pass

            # 更新缓存
            skill_keys = [s.get("skillKey") for s in changes if s.get("action") != "delete"]
            self._skill_sync_state[workspace_id] = {
                "lastSync": server_time if server_time > 0 else int(time.time()),
                "skills": skill_keys,
            }
            self._save_skill_state()

            logger.info(
                "[Codeshark] Skill sync done: wid=%s upserted=%d deleted=%d",
                workspace_id,
                sum(1 for s in changes if s.get("action") != "delete"),
                sum(1 for s in changes if s.get("action") == "delete"),
            )

        except Exception as e:
            logger.error("[Codeshark] Skill sync error: wid=%s err=%s", workspace_id, e)

    async def disconnect(self) -> None:
        """停止 HTTP 端点。"""
        self._mark_disconnected()
        if self._http_session:
            await self._http_session.close()
            self._http_session = None
        if self._site:
            await self._site.stop()
            self._site = None
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        self._app = None
        logger.info("[Codeshark] Adapter stopped")

    # ────────────────────────────────────────────────────────────
    # Incoming message handler
    # ────────────────────────────────────────────────────────────

    async def _handle_incoming(self, request: "web.Request") -> "web.Response":
        """处理后端推送的用户消息。

        请求体:
            {
                "workspace_id": 123,
                "message_id": 456,
                "sender_id": "78",
                "sender_name": "张三",
                "content": "@Hermes 帮我分析代码",
                "message_type": "TEXT",
                "reply_to_id": null
            }
        """
        try:
            # 读取请求体
            body_bytes = await request.read()
            body_text = body_bytes.decode("utf-8")

            # HMAC 验签
            if self._secret:
                signature = request.headers.get("X-Signature", "")
                expected = hmac.new(
                    self._secret.encode("utf-8"),
                    body_bytes,
                    hashlib.sha256,
                ).hexdigest()
                if not hmac.compare_digest(signature, expected):
                    logger.warning("[Codeshark] Invalid signature, rejecting request")
                    return web.json_response({"ok": False, "error": "invalid signature"}, status=403)

            body = json.loads(body_text)

            # 幂等去重
            message_id = str(body.get("message_id", ""))
            if message_id and self._is_duplicate(message_id):
                logger.debug("[Codeshark] Duplicate message_id=%s, skipping", message_id)
                return web.json_response({"ok": True, "deduplicated": True})

            # 解析消息字段
            workspace_id = str(body.get("workspace_id", ""))
            conversation_id = str(body.get("conversation_id", ""))
            sender_id = str(body.get("sender_id", ""))
            sender_name = str(body.get("sender_name", sender_id))
            content = str(body.get("content", ""))
            message_type_raw = str(body.get("message_type", "TEXT")).upper()

            # 记录 workspace 所属环境（由后端在推送消息中声明）
            env_hint = body.get("env")
            if env_hint:
                self._backend_for_workspace[workspace_id] = str(env_hint)

            if not workspace_id or not content:
                return web.json_response(
                    {"ok": False, "error": "missing workspace_id or content"}, status=400
                )

            # 去除 @Hermes 前缀（保留实际指令内容）
            text = self._strip_mention(content)

            # 零信任代理令牌：从消息中提取，用于后续 API 调用
            self._delegation_token = body.get("delegation_token")
            self._delegation_expires = body.get("delegation_expires", 0)
            try:
                self._delegation_user_id = int(sender_id) if str(sender_id).isdigit() else None
            except (ValueError, TypeError):
                self._delegation_user_id = None

            # Skill 同步：后台异步执行，不阻塞消息处理链路
            # - 首次 session：全量拉取
            # - 后续消息：增量拉取（基于 lastSync serverTime）
            is_first = workspace_id not in self._skill_sync_state
            if is_first:
                logger.info("[Codeshark] First session for workspace %s, full sync", workspace_id)
            asyncio.create_task(self._sync_workspace_skills(workspace_id, full=is_first))

            # /sync-skill 命令：强制全量刷新
            if text.strip() == "/sync-skill":
                await self._sync_workspace_skills(workspace_id, full=True)
                return web.json_response({
                    "ok": True,
                    "message": "Skills synced",
                    "skills": self._skill_sync_state.get(workspace_id, {}).get("skills", []),
                })

            # 构造 MessageEvent
            # chat_id 格式: codeshark:{wid}[:{cid}]（conversation_id 可选，向后兼容）
            from gateway.platforms.base import MessageEvent
            _chat_id = f"codeshark:{workspace_id}"
            if conversation_id:
                _chat_id = f"codeshark:{workspace_id}:{conversation_id}"
            source = self._build_source(
                chat_id=_chat_id,
                chat_name=f"Workspace {workspace_id}",
                chat_type="group",
                user_id=sender_id,
                user_name=sender_name,
                message_id=message_id,
            )

            # 注入 workspace 上下文
            workspace_dir = f"/opt/data/workspace/{workspace_id}"
            backend = self._get_backend(workspace_id, env_hint)
            api_url = backend["bot_api_url"]
            api_key = backend["bot_api_key"]
            sync_base = (
                f"python3 skills/codeshark/workspace-sync/scripts/ws_sync_cli.py"
                f" --api-base-url {api_url}"
                f" --api-key {api_key}"
                f" --workspace-id {workspace_id}"
            )
            cid = conversation_id or "<cid>"
            cid_hint = (
                f"Conversation ID: {conversation_id}. "
                if conversation_id
                else f"Conversation ID: not provided — resolve it via GET /api/v2/workspace/{workspace_id}/conversations before writing conversation files. "
            )
            channel_prompt = (
                f"Workspace {workspace_id}. {cid_hint}"
                f"Work dir: {workspace_dir}/. Use relative paths inside this dir for all file ops. "
                f"On start: {sync_base} init. "
                f"After write_file: {sync_base} push --path <relative-path>.\n"
                "Workspace file scope rule (MUST follow):\n"
                "- Every workspace file belongs to one of two scopes: workspace PUBLIC files or "
                "CONVERSATION-PRIVATE files. The backend classifies a path as conversation-private ONLY when "
                f"it is under `workbench/conversation-{cid}/...` (legacy single file "
                f"`workbench/conversation-{cid}.html` is also treated as conversation-private; do not create new legacy flat files). "
                "All other paths are workspace-public and visible to every conversation.\n"
                "- Default rule: anything you generate for the current request/conversation is conversation-private. "
                f"Write it under `workbench/conversation-{cid}/...` — e.g. "
                f"`workbench/conversation-{cid}/index.html` for workbench docs, and "
                f"`workbench/conversation-{cid}/analysis/...`, `workbench/conversation-{cid}/reports/...`, "
                f"`workbench/conversation-{cid}/generated/...`, `workbench/conversation-{cid}/temp/...`, "
                f"`workbench/conversation-{cid}/assets/...` for other outputs. "
                "Do NOT put conversation-private outputs in the workspace root or shared directories such as "
                "`analysis/`, `generated/`, `reports/`, `temp/` at the workspace root.\n"
                "- Use workspace-public paths (workspace root or shared dirs) ONLY when the content is explicitly "
                "meant for workspace-wide/team sharing or the user explicitly asks for a public file. "
                "If unsure, treat the file as conversation-private.\n"
                "- Never read, create, or modify another conversation's directory (`workbench/conversation-<other-cid>/...`) "
                "unless the user explicitly asks for that conversation's file. When editing an existing workspace file, "
                "keep its existing path; when pushing, pass the exact relative path and preserve the scope prefix."
            )
            event = MessageEvent(
                text=text,
                message_type=MessageType.TEXT,
                source=source,
                message_id=message_id,
                timestamp=datetime.now(),
                channel_prompt=channel_prompt,
            )

            # 触发 gateway 消息处理流程
            await self.handle_message(event)

            return web.json_response({"ok": True})

        except json.JSONDecodeError:
            return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
        except Exception as e:
            logger.error("[Codeshark] Error handling incoming message: %s", e, exc_info=True)
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_health(self, request: "web.Request") -> "web.Response":
        """健康检查端点。"""
        return web.json_response({
            "status": "ok",
            "platform": "codeshark",
            "connected": self.is_connected,
        })

    # ────────────────────────────────────────────────────────────
    # Send (reply to backend via Bot API)
    # ────────────────────────────────────────────────────────────

    # ── 合法的 messageType 白名单 ──
    _VALID_MESSAGE_TYPES = frozenset({
        "TEXT", "FILE", "ERROR", "TASK_EVENT",
        "AGENT_PROGRESS", "SYSTEM_NOTICE", "CARD", "WORKBENCH",
    })

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """通过 Bot API 发送回复消息到后端。

        chat_id 格式: "codeshark:{workspace_id}"

        metadata 约定（统一格式协议）：
          - message_type: 从 metadata 中提取，默认为 "TEXT"
          - content_format: "markdown"（Hermes 默认）| "plain" | "json" | "card"
          - card_type: CARD 消息的卡片类型（status/task/analysis/result）
          - 其他字段：透传给前端对应渲染组件
        """
        try:
            # 解析 workspace_id 和 conversation_id
            # chat_id 格式: codeshark:{wid} 或 codeshark:{wid}:{cid}
            _parts = chat_id.split(":") if ":" in chat_id else [chat_id]
            workspace_id = _parts[1] if len(_parts) >= 2 else _parts[0]
            conversation_id = _parts[2] if len(_parts) >= 3 else None

            # 路由到正确的后端
            backend = self._get_backend(workspace_id)
            bot_api_url = backend["bot_api_url"]
            bot_api_key = backend["bot_api_key"]
            if not bot_api_url:
                logger.warning("[Codeshark] bot_api_url not configured for workspace %s", workspace_id)
                return SendResult(success=False, error="bot_api_url not configured")

            # ── 平台消息格式化（一站式：去内部块 + 转 ASCII）──
            raw_len = len(content)
            raw_preview = content[:100].replace("\n", "\\n")
            logger.info(
                "[Codeshark] send() raw=%d chars, preview: %s...",
                raw_len, raw_preview,
            )
            try:
                content = self._format_for_platform(content)
            except Exception as fmt_err:
                logger.error("[Codeshark] _format_for_platform failed: %s", fmt_err, exc_info=True)
            clean_preview = content[:100].replace("\n", "\\n") if content else "(empty)"
            logger.info(
                "[Codeshark] send() clean=%d chars, preview: %s...",
                len(content), clean_preview,
            )

            # ── 从 metadata 中提取 message_type ──
            out_meta = dict(metadata) if metadata else {}

            message_type = out_meta.pop("message_type", "TEXT")
            if message_type not in self._VALID_MESSAGE_TYPES:
                logger.warning(
                    "[Codeshark] Unknown message_type=%s, fallback to TEXT",
                    message_type,
                )
                message_type = "TEXT"

            # ── 设置默认 content_format ──
            if "content_format" not in out_meta:
                if message_type == "CARD":
                    out_meta["content_format"] = "card"
                else:
                    out_meta["content_format"] = "markdown"

            # ── CARD 类型校验：必须有 card_type ──
            if message_type == "CARD" and "card_type" not in out_meta:
                logger.warning(
                    "[Codeshark] CARD message missing card_type, fallback to TEXT"
                )
                message_type = "TEXT"
                out_meta["content_format"] = "markdown"

            # ── WORKBENCH 类型校验：必须有 file_path（工作台文档在工作区文件树内的相对路径）──
            if message_type == "WORKBENCH":
                if "file_path" not in out_meta:
                    logger.warning(
                        "[Codeshark] WORKBENCH message missing file_path, fallback to TEXT"
                    )
                    message_type = "TEXT"
                else:
                    out_meta.setdefault("content_format", "markdown")

            payload = {
                "senderType": "HERMES",
                "senderId": "hermes",
                "content": content,
                "messageType": message_type,
                "metadata": json.dumps(out_meta, ensure_ascii=False) if out_meta else None,
            }
            if reply_to:
                try:
                    payload["replyToId"] = int(reply_to)
                except (ValueError, TypeError):
                    pass

            # 构造 Bot API URL（按 workspace 路由到对应后端）
            _api_base = bot_api_url.rstrip('/')
            _cid = conversation_id or f"default-{workspace_id}"
            url = f"{_api_base}/v2/workspace/{workspace_id}/conversation/{_cid}/messages"
            headers = {
                "Content-Type": "application/json",
                "X-Bot-Api-Key": bot_api_key,
            }
            if self._delegation_token:
                headers["X-Bot-Proxy-Token"] = self._delegation_token

            if not self._http_session or self._http_session.closed:
                logger.warning("[Codeshark] HTTP session not available for send()")
                return SendResult(success=False, error="HTTP session unavailable")

            for attempt in range(2):
                async with self._http_session.post(url, json=payload, headers=headers) as resp:
                    if resp.status == 401 and attempt == 0 and self._delegation_token:
                        # 令牌过期，用 Bot 身份续期后重试一次
                        new_token = await self._refresh_delegation_token(_api_base, bot_api_key)
                        if new_token:
                            self._delegation_token = new_token
                            headers["X-Bot-Proxy-Token"] = new_token
                            continue
                    if resp.status == 200:
                        data = await resp.json()
                        msg_id = str(data.get("data", {}).get("id", ""))
                        return SendResult(success=True, message_id=msg_id)
                    body = await resp.text()
                    logger.warning(
                        "[Codeshark] Bot API returned %d | wid=%s body=%s",
                        resp.status, workspace_id, body[:200],
                    )
                    return SendResult(success=False, error=f"HTTP {resp.status}")
            return SendResult(success=False, error="send retry exhausted")

        except Exception as e:
            logger.error("[Codeshark] send() failed: %s", e, exc_info=True)
            return SendResult(success=False, error=str(e))

    async def _refresh_delegation_token(self, api_base: str, bot_api_key: str) -> Optional[str]:
        """用 Bot 身份刷新零信任代理令牌（10 分钟过期）。"""
        if self._delegation_user_id is None or not self._http_session or self._http_session.closed:
            return None
        refresh_url = f"{api_base}/v2/workspace/bot/delegation/refresh"
        refresh_headers = {"Content-Type": "application/json", "X-Bot-Api-Key": bot_api_key}
        try:
            async with self._http_session.post(
                    refresh_url, json={"userId": int(self._delegation_user_id)},
                    headers=refresh_headers) as r:
                if r.status == 200:
                    data = await r.json()
                    return data.get("data", {}).get("delegation_token")
        except Exception as e:
            logger.debug("[Codeshark] delegation refresh failed: %s", e)
        return None

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,
    ) -> SendResult:
        """流式输出：原地更新已存在的后端消息正文（不新增消息）。

        GatewayStreamConsumer 通过本方法把逐步累积的 token 写回同一条 workspace_message，
        后端更新 DB 后经 SSE 推送 message_update 事件，前端实现打字机式逐段渲染。
        """
        try:
            _parts = chat_id.split(":") if ":" in chat_id else [chat_id]
            workspace_id = _parts[1] if len(_parts) >= 2 else _parts[0]
            conversation_id = _parts[2] if len(_parts) >= 3 else None

            backend = self._get_backend(workspace_id)
            bot_api_url = backend["bot_api_url"]
            bot_api_key = backend["bot_api_key"]
            if not bot_api_url:
                logger.warning("[Codeshark] bot_api_url not configured for workspace %s", workspace_id)
                return SendResult(success=False, error="bot_api_url not configured")

            try:
                content = self._format_for_platform(content)
            except Exception as fmt_err:
                logger.error("[Codeshark] edit_message format failed: %s", fmt_err, exc_info=True)

            payload = {"content": content}
            _api_base = bot_api_url.rstrip('/')
            _cid = conversation_id or f"default-{workspace_id}"
            url = f"{_api_base}/v2/workspace/{workspace_id}/conversation/{_cid}/messages/{message_id}/edit"
            headers = {
                "Content-Type": "application/json",
                "X-Bot-Api-Key": bot_api_key,
            }
            if self._delegation_token:
                headers["X-Bot-Proxy-Token"] = self._delegation_token

            if not self._http_session or self._http_session.closed:
                return SendResult(success=False, error="HTTP session unavailable")

            for attempt in range(2):
                async with self._http_session.post(url, json=payload, headers=headers) as resp:
                    if resp.status == 401 and attempt == 0 and self._delegation_token:
                        new_token = await self._refresh_delegation_token(_api_base, bot_api_key)
                        if new_token:
                            self._delegation_token = new_token
                            headers["X-Bot-Proxy-Token"] = new_token
                            continue
                    if resp.status == 200:
                        return SendResult(success=True, message_id=str(message_id))
                    body = await resp.text()
                    logger.warning(
                        "[Codeshark] edit_message returned %d | wid=%s mid=%s body=%s",
                        resp.status, workspace_id, message_id, body[:200],
                    )
                    return SendResult(success=False, error=f"HTTP {resp.status}")
            return SendResult(success=False, error="edit_message retry exhausted")

        except Exception as e:
            logger.error("[Codeshark] edit_message() failed: %s", e, exc_info=True)
            return SendResult(success=False, error=str(e))

    # ────────────────────────────────────────────────────────────
    # Abstract method: get_chat_info
    # ────────────────────────────────────────────────────────────

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        """返回 workspace 基本信息。"""
        _parts = chat_id.split(":") if ":" in chat_id else [chat_id]
        workspace_id = _parts[1] if len(_parts) >= 2 else _parts[0]
        conversation_id = _parts[2] if len(_parts) >= 3 else None
        info = {
            "name": f"Workspace {workspace_id}",
            "type": "group",
            "platform": "codeshark",
        }
        if conversation_id:
            info["name"] = f"Workspace {workspace_id} / Conv {conversation_id}"
        return info

    # ────────────────────────────────────────────────────────────
    # Text normalization
    # ────────────────────────────────────────────────────────────

    @staticmethod
    def _format_for_platform(text: str) -> str:
        """Post-process agent output before delivering to the Codeshark frontend.

        All platform-specific formatting lives here, at the adapter boundary.
        Agent internal processing stays clean.
        """
        if not text:
            return text
        import re

        # ── 1. Strip <tool_calls>...<invoke>...</invoke>...</tool_calls> ──
        text = re.sub(
            r"<tool_calls>\s*(?:<invoke[^>]*>.*?</invoke>\s*)*</tool_calls>",
            "", text, flags=re.DOTALL,
        )
        # Standalone invoke blocks
        text = re.sub(r"<invoke[^>]*>.*?</invoke>", "", text, flags=re.DOTALL)

        # ── 2. Strip reasoning lines (💭 prefix) ──
        # Remove lines starting with 💭 and their continuation (until blank line)
        text = re.sub(r"💭[^\n]*(?:\n(?!\n|💭)[^\n]*)*", "", text)

        # ── 3. Replace typographic characters with ASCII ──
        for typo, ascii_char in [
            ("“", '"'),   # "
            ("”", '"'),   # "
            ("‘", "'"),   # '
            ("’", "'"),   # '
            ("–", "--"),  # –
            ("—", "---"), # —
            ("…", "..."), # …
        ]:
            text = text.replace(typo, ascii_char)

        # ── 4. Clean up ──
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    # ────────────────────────────────────────────────────────────
    # Internal helpers
    # ────────────────────────────────────────────────────────────

    def _strip_mention(self, content: str) -> str:
        """去除 @Hermes/@hermes 前缀，保留实际指令。"""
        text = content.strip()
        for prefix in ("@Hermes ", "@hermes ", "@Hermes\n", "@hermes\n"):
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
                break
        # 仅有 @Hermes 无后续内容时，当作打招呼
        if text in ("@Hermes", "@hermes"):
            text = "你好"
        return text

    def _is_duplicate(self, message_id: str) -> bool:
        """检测是否为重复推送（幂等缓存）。"""
        now = time.time()

        # 清理过期条目
        if len(self._dedup_cache) > _DEDUP_CACHE_MAX:
            expired = [k for k, v in self._dedup_cache.items() if now - v > _DEDUP_TTL_SECONDS]
            for k in expired:
                del self._dedup_cache[k]

        if message_id in self._dedup_cache:
            return True
        self._dedup_cache[message_id] = now
        return False
