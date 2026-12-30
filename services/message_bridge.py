"""消息桥：MC 事件 ↔ 外部会话 的双向转发。

关键设计：
- `target_sessions`（UMO 列表）是绑定关系的锚点，同时决定两个方向的目标
- 外部 → MC 转发后，该内容在抑制窗口内从 MC 回传时不再转发，避免回声刷屏
- 富文本 `raw_message` 可能是 JSON 文本组件，转发前必须剥离为纯文本
"""

import json
import re
import time
from typing import Any

from astrbot.api import logger

from ..core.constants import (
    ECHO_SUPPRESS_WINDOW,
    MARK_TEXT_OK,
    PLUGIN_NAME,
    QUIET_ITEM_ACHIEVEMENT,
    QUIET_ITEM_CHAT,
    QUIET_ITEM_DEATH,
    QUIET_ITEM_JOIN_LEAVE,
    prefix_matches,
    strip_prefix,
)
from ..core.models import QueQiaoEvent
from ..core.models_config import ServerConfig

# MC 传统格式化代码（§a 等）与文本组件都可能混在消息里
_FORMAT_CODE_RE = re.compile(r"§[0-9a-fk-orA-FK-OR]")


def strip_formatting(text: str) -> str:
    """剥离 MC 格式化代码。"""
    return _FORMAT_CODE_RE.sub("", text)


def component_to_text(raw: str) -> str:
    """把可能为 JSON 文本组件的字符串还原为纯文本。

    非原版服务端的 `raw_message` 可能是 {"text":"Hello","color":"light_purple"}
    这类形态，若直接转发到 QQ 会出现花括号，因此这里递归提取 text 字段。
    """
    if not raw:
        return ""

    stripped = raw.strip()
    if not stripped.startswith(("{", "[", '"')):
        return strip_formatting(stripped)

    try:
        data = json.loads(stripped)
    except ValueError:
        return strip_formatting(stripped)

    def _extract(node: object) -> str:
        if isinstance(node, str):
            return node
        if isinstance(node, list):
            return "".join(_extract(item) for item in node)
        if isinstance(node, dict):
            parts: list[str] = []
            if "text" in node:
                parts.append(str(node["text"]))
            if "extra" in node:
                parts.append(_extract(node["extra"]))
            if "with" in node:
                parts.append(_extract(node["with"]))
            return "".join(parts)
        return ""

    return strip_formatting(_extract(data)) or strip_formatting(stripped)


def _session_key(umo: str) -> str:
    """把 UMO 归一化为「适配器:消息类型:群号」。

    群聊 UMO 的会话 ID 可能是「执行 /sid 的用户QQ_群号」（同一群每个成员
    都不同），群号才是会话本身；匹配前丢弃发送者前缀，否则只有配置时
    那个成员的消息能转发。非该结构（私聊、无冒号）原样返回。
    """
    text = str(umo or "").strip()
    parts = text.rsplit(":", 2)
    if len(parts) != 3:
        return text
    platform, message_type, session_id = parts
    return f"{platform}:{message_type}:{session_id.rsplit('_', 1)[-1]}"


class MessageBridge:
    """负责 MC 事件到外部会话的格式化与发送。"""

    def __init__(self, context, translator=None, session_sender=None) -> None:
        self.context = context
        # 本地翻译器（插件侧把鹊桥英文/翻译键转中文），None 表示未启用
        self._translator = translator
        # 统一发送器（QQ 官方纯文本标记 / 场景补登记 / 错误码翻译）；
        # None 时退回本模块的直发实现，供离线测试单独构造
        self.session_sender = session_sender
        self._configs: dict[str, ServerConfig] = {}
        # 归一化会话键（适配器:消息类型:群号）-> [(server_name, config)]，
        # 用于外部消息反查目标服务器
        self._session_to_servers: dict[str, list[tuple[str, ServerConfig]]] = {}
        # (server_name, content) -> 转发时间，用于回声抑制
        self._recently_forwarded: dict[tuple[str, str], float] = {}

    def register_server(self, config: ServerConfig) -> None:
        """注册服务器并建立目标会话的反向索引。"""
        self._configs[config.server_name] = config
        for umo in config.target_sessions:
            entries = self._session_to_servers.setdefault(_session_key(umo), [])
            if all(sid != config.server_name for sid, _ in entries):
                entries.append((config.server_name, config))

    def clear(self) -> None:
        """清空已注册服务器索引，供配置热重载前重置使用。"""
        self._configs.clear()
        self._session_to_servers.clear()
        self._recently_forwarded.clear()

    def servers_for_session(self, umo: str) -> list[tuple[str, ServerConfig]]:
        """查询某会话绑定的服务器列表（按「适配器:消息类型:群号」匹配）。"""
        return list(self._session_to_servers.get(_session_key(umo), []))

    # ---- 回声抑制 ----

    def mark_forwarded(self, server_name: str, content: str) -> None:
        """记录一条刚刚转发到 MC 的内容。"""
        self._recently_forwarded[(server_name, content)] = time.time()

    def _is_echo(self, server_name: str, content: str) -> bool:
        """判断该内容是否为刚刚转发出去的回声。"""
        key = (server_name, content)
        stamp = self._recently_forwarded.get(key)
        if stamp is None:
            return False
        del self._recently_forwarded[key]
        return (time.time() - stamp) < ECHO_SUPPRESS_WINDOW

    # ---- MC → 外部 ----

    @staticmethod
    def quiet_item_for_event(event: QueQiaoEvent) -> str | None:
        """事件对应的免打扰项目 key（覆盖不到的事件返回 None，不受免打扰影响）。"""
        if event.is_chat:
            return QUIET_ITEM_CHAT
        if event.is_join or event.is_quit:
            return QUIET_ITEM_JOIN_LEAVE
        if event.is_death:
            return QUIET_ITEM_DEATH
        if event.is_achievement:
            return QUIET_ITEM_ACHIEVEMENT
        return None

    def should_forward(self, config: ServerConfig, event: QueQiaoEvent) -> bool:
        """依据事件类型与配置判断是否需要转发。"""
        if event.is_chat:
            return config.forward_chat_to_astrbot
        if event.is_join or event.is_quit:
            return config.forward_join_leave_to_astrbot
        if event.is_death:
            return config.forward_death_to_astrbot
        if event.is_achievement:
            return config.forward_achievement_to_astrbot
        return False

    def format_event(self, config: ServerConfig, event: QueQiaoEvent) -> str:
        """把事件渲染为转发文本。"""
        player = event.player_name or "未知"

        if event.is_chat:
            message = component_to_text(event.raw_message) or component_to_text(
                event.message
            )
            return self._format_chat(config, player, message)

        # 多台服务器指向同一会话时必须能区分来源：
        # 进出/死亡/成就统一前置 `[{display_label}]`（display_name → 默认值 → server_name）
        if event.is_join:
            return f"[{config.display_label}] 🟢 {player} 加入了服务器"
        if event.is_quit:
            return f"[{config.display_label}] 🔴 {player} 离开了服务器"
        if event.is_death:
            if config.enable_local_translation and self._translator is not None:
                text = self._translator.translate_death(event.death) or "死亡"
            else:
                # text 可能是未格式化模板（%s占位），render_text 做参数填充
                text = event.death.render_text or "死亡"
            return f"[{config.display_label}] 💀 {text}"
        if event.is_achievement:
            # 本地翻译开启：直接翻成就名（display_name），固定拼接玩家名
            if config.enable_local_translation and self._translator is not None:
                name = self._translator.translate_achievement(event.achievement)
                if name:
                    return f"[{config.display_label}] 🏆 {player} 达成了成就 {name}"
                return f"[{config.display_label}] 🏆 {player} 达成了成就"
            # display_text 可能为空（未开翻译 + 服务端仅给 key），
            # 此时退到 display_name，最差也能给出成就 key，避免无信息量的「达成成就」
            text = event.achievement.display_text or event.achievement.display_name
            if not text:
                return f"[{config.display_label}] 🏆 {player} 达成了成就"

            # 补玩家名：开启翻译时整句已含玩家名（`X has made the advancement [Y]`），
            # 未开启时只降级到 display.title，那里**只有成就名**。
            # 故先判重，避免出现 `X X has made the advancement [Y]`。
            if event.player_name and event.player_name not in text:
                return f"[{config.display_label}] 🏆 {player} 达成了成就 {text}"
            return f"[{config.display_label}] 🏆 {text}"
        return ""

    @staticmethod
    def _format_chat(config: ServerConfig, player: str, message: str) -> str:
        """按聊天格式模板渲染。

        {display_name} 取显示名称：display_name 留空时用 display_name_default（默认 MC），
        两者都显式留空才输出空串（无前缀）；均不回退 server_name。
        """
        return config.forward_chat_format.format(
            player=player, message=message, display_name=config.server_label
        )

    async def forward_event(
        self, server_name: str, config: ServerConfig, event: QueQiaoEvent
    ) -> bool:
        """把 MC 事件转发到该服务器配置的所有目标会话。"""
        if not self.should_forward(config, event):
            return False

        targets = config.target_sessions
        if not targets:
            return False

        # 免打扰时段：命中勾选类型时不发到外部会话。事件本身已在
        # main._on_queqiao_event 里记入终端日志与指标，静音只拦「发出去」这一步
        quiet_item = self.quiet_item_for_event(event)
        if quiet_item is not None and config.quiet_suppresses(quiet_item):
            logger.debug(
                f"[{PLUGIN_NAME}][{server_name}] 免打扰时段，静音转发: {quiet_item}"
            )
            return False

        # 聊天消息需先经过回声抑制：外部发到 MC 的内容会原样回传为聊天事件
        if event.is_chat and self._is_echo(server_name, event.message.strip()):
            logger.debug(f"[{PLUGIN_NAME}][{server_name}] 抑制回声消息: {event.message}")
            return False

        content = self.format_event(config, event)
        if not content:
            return False

        sent_count = 0
        for umo in targets:
            if await self._send(umo, content, scope=server_name):
                sent_count += 1
        if sent_count:
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 游戏消息 → 外部会话: {content} "
                f"(已发送 {sent_count}/{len(targets)} 个会话)"
            )
        return sent_count > 0

    async def _send(
        self,
        umo: str,
        content: str,
        scope: str = "",
    ) -> bool:
        """向指定会话发送文本消息。"""
        if self.session_sender is not None:
            return await self.session_sender.send(umo, content, scope=scope)

        # 无发送器时的兜底（离线测试或独立复用）：保持最小实现
        if not content:
            return False
        try:
            from astrbot.api.event import MessageChain
            from astrbot.api.message_components import Plain

            from ..core.platform_compat import force_plain_text

            chain = MessageChain(chain=[Plain(text=content)])
            force_plain_text(chain)
            await self.context.send_message(umo, chain)
            return True
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 发送消息到会话 {umo} 失败: {exc}")
            return False

    # ---- 外部 → MC ----

    def should_relay(self, config: ServerConfig, text: str) -> bool:
        """判断外部消息是否应转发到 MC（按前缀过滤）。

        与 AI 前缀不同：转发前缀留空表示**全部转发**，
        因此这里不能用 `prefix_matches` 的「空即不匹配」语义。
        """
        prefix = config.auto_forward_prefix
        if not prefix:
            return True
        return prefix_matches(prefix, text)

    def strip_relay_prefix(self, config: ServerConfig, text: str) -> str:
        """去掉转发前缀。"""
        return strip_prefix(config.auto_forward_prefix, text)

    # ---- 转发回执 ----

    async def mark_relayed(self, event: Any, config: ServerConfig) -> None:
        """转发成功后按 `mark_option` 给出回执。

        - `text`：回复一条 ✅ 文本
        - `none`：不提醒

        回执属于「锦上添花」，任何失败都只记 debug 日志，绝不影响转发结果。
        """
        if config.mark_option == "none":
            return
        await self._mark_text(event)

    async def _mark_text(self, event: Any) -> bool:
        """回复一条 ✅ 文本作为转发回执。"""
        try:
            from astrbot.api.event import MessageChain
            from astrbot.api.message_components import Plain

            chain = MessageChain(chain=[Plain(text=MARK_TEXT_OK)])
            await event.send(chain)
            return True
        except Exception as exc:
            logger.debug(f"[{PLUGIN_NAME}] 转发回执发送失败: {exc}")
            return False
