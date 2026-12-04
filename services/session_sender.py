"""统一的外部会话发送器：屏蔽各消息平台的发送差异。

本插件有两条「主动发消息」的链路：

- 游戏事件 → 目标会话（``MessageBridge.forward_event``）
- 服务器连通/连接失败通知（``main._send_text_to_sessions``）

两条链路都必须处理 QQ 官方机器人的三件事：主动消息默认 Markdown、群聊
主动推送依赖会话场景缓存、业务错误码需要翻译。这三点统一收敛在本模块，
业务代码不再直接调用 ``context.send_message``。

失败处理原则：**绝不自动重发**。主动消息超时/限流时平台可能已经投递，
重发会造成重复刷屏；已知的「该会话持续失败」错误（无权限、非群成员、
频控）按错误码给出的时长冷却该会话，冷却期内静默跳过并只记一条日志。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable

from astrbot.api import logger
from astrbot.api.star import Context

from ..core.constants import PLUGIN_NAME
from ..core.platform_compat import (
    SendErrorInfo,
    classify_send_error,
    force_plain_text,
    is_qq_official,
    parse_umo,
    resolve_platform_name,
    seed_scene,
)


class SessionSender:
    """向 unified_msg_origin 主动发送文本/图片，并收敛平台差异。"""

    def __init__(
        self, context: Context, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """初始化发送器。

        参数:
            context: AstrBot 的 ``Context``，用于解析平台实例与发送消息。
            clock: 单调时钟，测试可注入以验证冷却逻辑。
        """
        self.context = context
        self._clock = clock
        # 会话 UMO -> 冷却截止时间 / 冷却原因
        self._blocked_until: dict[str, float] = {}
        self._block_reason: dict[str, str] = {}
        # 已补登记过场景的 UMO，仅用于避免重复写适配器内部缓存
        self._scene_primed: set[str] = set()
        # 已提示过场景补登记失败的 UMO，避免每次发送都刷同一条警告
        self._scene_warned: set[str] = set()

    # ---- 平台与会话 ----

    def _platform_adapter(self, umo: str) -> object | None:
        """按 UMO 的平台实例 ID 找到适配器；找不到返回 None。"""
        parsed = parse_umo(umo)
        if parsed is None:
            return None
        getter = getattr(self.context, "get_platform_inst", None)
        if not callable(getter):
            return None
        try:
            return getter(parsed[0])
        except Exception:
            return None

    def platform_of(self, umo: str) -> str:
        """返回该会话的平台适配器名（如 ``qq_official``），未知时为空串。"""
        return resolve_platform_name(self._platform_adapter(umo))

    def prime_targets(self, umos: Iterable[str]) -> int:
        """为全部目标会话补登记 QQ 官方发送场景，返回成功补登记的会话数。

        插件启动/热重载后调用一次：QQ 官方适配器的群场景缓存只在收到消息时
        写入，若不补登记，重启后的 MC → QQ 主动推送会被适配器静默跳过。
        """
        checked = 0
        qq_targets = 0
        seeded = 0
        for umo in umos:
            text = str(umo or "").strip()
            if not text:
                continue
            checked += 1
            platform = self.platform_of(text)
            if not is_qq_official(platform):
                continue
            qq_targets += 1
            if self._prime_scene(text, platform):
                seeded += 1
        if qq_targets:
            logger.info(
                f"[{PLUGIN_NAME}] QQ 官方目标会话场景预置：{seeded}/{qq_targets} 成功"
                f"（共检查 {checked} 个会话）"
            )
            if seeded < qq_targets:
                logger.warning(
                    f"[{PLUGIN_NAME}] 有 {qq_targets - seeded} 个 QQ 官方目标会话"
                    "未能预置发送场景：请确认平台实例 ID 正确且适配器已启用；"
                    "否则重启后的首次主动推送可能被平台适配器跳过"
                )
        return seeded

    def _prime_scene(self, umo: str, platform: str | None = None) -> bool:
        """确保 QQ 官方适配器知道该会话是群、频道还是私聊。"""
        if umo in self._scene_primed:
            return True
        adapter = self._platform_adapter(umo)
        if adapter is None:
            return False
        name = platform or resolve_platform_name(adapter)
        if not is_qq_official(name):
            return False
        if not seed_scene(adapter, umo):
            return False
        self._scene_primed.add(umo)
        return True

    # ---- 冷却 ----

    def blocked_remaining(self, umo: str) -> float:
        """返回该会话剩余冷却秒数；0 表示可发送。"""
        until = self._blocked_until.get(umo)
        if until is None:
            return 0.0
        remaining = until - self._clock()
        if remaining <= 0:
            self._clear_block(umo)
            return 0.0
        return remaining

    def _block(self, umo: str, info: SendErrorInfo) -> None:
        """按错误建议时长冷却该会话，并记录原因供排障。"""
        if info.cooldown <= 0:
            return
        self._blocked_until[umo] = self._clock() + info.cooldown
        self._block_reason[umo] = info.describe()

    def _clear_block(self, umo: str) -> None:
        """解除会话冷却（发送成功或冷却自然到期时调用）。"""
        self._blocked_until.pop(umo, None)
        self._block_reason.pop(umo, None)

    def reset(self) -> None:
        """清空冷却与场景预置状态，供配置热重载时调用。"""
        self._blocked_until.clear()
        self._block_reason.clear()
        self._scene_primed.clear()
        self._scene_warned.clear()

    # ---- 发送 ----

    def _build_chain(
        self, content: str, images: list | None
    ) -> object | None:
        """构建纯文本优先的消息链；构建失败返回 None。"""
        try:
            from astrbot.api.event import MessageChain
            from astrbot.api.message_components import Plain

            components: list = []
            if content:
                components.append(Plain(text=content))
            if images:
                components.extend(images)
            if not components:
                return None
            chain = MessageChain(chain=components)
            # QQ 官方 4.30 起主动消息默认 Markdown，游戏聊天必须强制纯文本
            force_plain_text(chain)
            return chain
        except Exception:
            logger.warning(f"[{PLUGIN_NAME}] 构建发送消息链失败", exc_info=True)
            return None

    async def send(
        self,
        umo: str,
        content: str,
        images: list | None = None,
        scope: str = "",
    ) -> bool:
        """向指定会话发送一条消息，返回是否成功交给平台适配器。

        参数:
            umo: 目标会话的 unified_msg_origin。
            content: 纯文本内容；可为空（仅发图片）。
            images: 已构建的图片组件列表。
            scope: 日志前缀里的服务器名，便于多服排障。
        """
        text = str(umo or "").strip()
        prefix = f"[{PLUGIN_NAME}]" + (f"[{scope}]" if scope else "")
        if not text or (not content and not images):
            return False

        remaining = self.blocked_remaining(text)
        if remaining > 0:
            logger.debug(
                f"{prefix} 会话 {text} 处于发送冷却（剩余 {remaining:.0f} 秒，"
                f"{self._block_reason.get(text, '原因未知')}），跳过本条"
            )
            return False

        platform = self.platform_of(text)
        primed = self._prime_scene(text, platform)
        if is_qq_official(platform) and not primed and text not in self._scene_warned:
            self._scene_warned.add(text)
            logger.warning(
                f"{prefix} QQ 官方会话 {text} 的场景补登记失败："
                "主动推送可能被平台适配器跳过（请检查平台实例 ID 与适配器状态）"
            )

        chain = self._build_chain(content, images)
        if chain is None:
            return False

        try:
            result = await self.context.send_message(text, chain)
        except Exception as exc:
            info = classify_send_error(exc, platform)
            message = f"{prefix} 向会话 {text} 发送失败：{info.describe()}"
            if info.code == "304023":
                # 审核受理不是失败：平台已接收消息，按成功计数并解除旧冷却
                logger.info(message)
                self._clear_block(text)
                return True
            self._block(text, info)
            if info.code:
                logger.error(message)
            else:
                logger.error(message, exc_info=True)
            return False

        # AstrBot 找不到平台实例时返回 False；老版本可能返回 None，按成功处理
        if result is False:
            logger.warning(
                f"{prefix} 会话 {text} 未找到匹配的平台实例，消息未发送"
                "（请检查平台实例 ID 与 UMO 是否一致）"
            )
            return False

        self._clear_block(text)
        return True
