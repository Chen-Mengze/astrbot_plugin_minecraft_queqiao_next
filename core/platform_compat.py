"""AstrBot 平台适配兼容层：把 QQ 官方机器人的差异收敛到一处。

AstrBot 4.30 起，QQ 官方适配器（``qq_official`` / ``qq_official_webhook``）
与 OneBot（``aiocqhttp``）在插件可感知的层面有三处不同：

1. **主动消息默认按 Markdown 发送**。4.30 移除了「主动消息使用 Markdown」
   平台开关，插件只能通过 ``MessageChain.use_markdown(False)`` 强制纯文本。
   本插件转发的游戏聊天是纯文本，若按 Markdown 渲染会被吞掉方括号等字符。
2. **群聊主动推送依赖适配器内存里的会话场景缓存**。适配器只有在收到过该
   会话的消息后才把 ``scene`` 记为 ``group``；插件重启后缓存为空，此时
   ``send_by_session`` 会静默跳过（群）或误走频道接口。需要在发送前补登记。
3. **发送者 ID 是 openid 而非 QQ 号**，昵称为空时直接展示 openid 既长又
   无法辨认；错误则以 QQ 业务错误码返回，需要翻译成可执行的排障提示。

本模块只做纯逻辑判定与转换，不持有运行时状态、不 import 本插件其它模块
（``constants`` 除外），便于离线测试。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .constants import (
    MESSAGE_TYPE_FRIEND,
    MESSAGE_TYPE_GROUP,
    PLATFORM_AIOCQHTTP,
    PLATFORM_QQ_OFFICIAL,
    PLATFORM_QQ_OFFICIAL_WEBHOOK,
    QQ_OFFICIAL_PLATFORMS,
)

# QQ openid 形如 32 位十六进制串；只认这种形态，避免把普通昵称误判成 ID
_OPENID_RE = re.compile(r"^[0-9A-Fa-f]{24,64}$")

# QQ 官方发送接口的业务错误码 -> (原因, 处理建议, 该会话冷却秒数)。
# 冷却用于避免对同一会话持续撞击明确失败（如无主动消息权限），同时抑制日志
# 刷屏；0 表示不冷却（重试有意义或只影响单条消息）。
_QQ_ERROR_HINTS: dict[str, tuple[str, str, float]] = {
    "40034100": (
        "主动消息超出频控",
        "QQ 官方限制群聊主动消息（约 20 条/分钟、1000 条/天），"
        "已暂停向该会话推送，稍后自动恢复；高频场景建议改用 @机器人 触发被动回复",
        60.0,
    ),
    "40034105": (
        "机器人无主动消息权限",
        "在手机 QQ 的群设置中开启「机器人主动在群聊内发言」，"
        "并确认开放平台已通过主动消息审核",
        600.0,
    ),
    "40034101": (
        "机器人不在目标群",
        "请先把机器人加入该群；若目标是频道，请确认子频道 ID 正确",
        600.0,
    ),
    "40054003": (
        "机器人不是群成员",
        "请先把机器人加入该群",
        600.0,
    ),
    "40054002": (
        "机器人被禁言",
        "等待禁言解除，或联系群管理员调整机器人权限",
        300.0,
    ),
    "40034128": (
        "被动回复窗口或次数超限",
        "被动回复仅在收到消息后 60 分钟内有效（群聊 5 次、私聊 4 次），"
        "请让群友 @机器人 后再试",
        60.0,
    ),
    "40054005": (
        "消息被去重",
        "同一 msg_id + msg_seq 不能重复发送；本条已跳过，不会自动重发",
        0.0,
    ),
    "40034006": (
        "消息内容被平台判定违规",
        "请调整转发内容后重试；可临时关闭对应的转发类型",
        0.0,
    ),
    "40034004": (
        "富媒体转存失败",
        "图片上传失败，可关闭 forward_image_from_mc，"
        "或改用可公网访问的图床地址",
        30.0,
    ),
    "40054010": (
        "平台不允许消息中包含 URL",
        "QQ 官方拒绝消息中的 URL；请关闭图片转发或改用图床/内置 HTTP 转存",
        30.0,
    ),
    "40034005": (
        "回复所用的 msg_id 已过期",
        "已按主动消息降级处理；若仍失败请检查主动消息额度",
        0.0,
    ),
    "304103": (
        "回复所用的 msg_id 已过期",
        "已按主动消息降级处理；若仍失败请检查主动消息额度",
        0.0,
    ),
    "304023": (
        "主动消息审核中",
        "消息已被平台受理，等待审核结果，无需重发",
        0.0,
    ),
}

_QQ_GENERIC_HINT = (
    "请确认机器人已入群、群设置已开启「机器人主动在群聊内发言」，"
    "且目标会话 UMO 正确（可在目标会话发送 mc sid 获取）"
)


@dataclass(frozen=True)
class SendErrorInfo:
    """一次发送失败的可读解释。

    属性:
        code: QQ 业务错误码；无法识别时为空串。
        reason: 简短原因（用于日志标题）。
        hint: 可执行的排障建议。
        cooldown: 建议对该会话静默的秒数；0 表示不静默。
    """

    code: str
    reason: str
    hint: str
    cooldown: float = 0.0

    def describe(self) -> str:
        """拼成一行日志文本，例如 ``[40034105] 机器人无主动消息权限：...``。"""
        title = f"[{self.code}] {self.reason}" if self.code else self.reason
        return f"{title}：{self.hint}" if self.hint else title


def is_qq_official(platform: str | None) -> bool:
    """判断平台适配器名是否属于 QQ 官方机器人（两种接入方式）。"""
    return str(platform or "").strip().lower() in QQ_OFFICIAL_PLATFORMS


def parse_umo(umo: str | None) -> tuple[str, str, str] | None:
    """把 ``platform_id:MessageType:session_id`` 拆成三段，非法时返回 None。

    这里只做结构拆分，不校验平台实例是否存在。``session_id`` 中不包含冒号
    （QQ 号、群号、openid、频道 ID 均如此），因此限制最大拆分次数是安全的。
    """
    parts = str(umo or "").strip().split(":", 2)
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[1], parts[2]


def group_session_key(session_id: str) -> str:
    """取群会话的真实 ID（丢弃隔离对话追加的「发送者_」前缀）。

    与 AstrBot 适配器 ``session_id.rsplit("_", 1)[-1]`` 的口径保持一致，
    保证补登记场景缓存时用的键与适配器查询时用的键相同。
    """
    return str(session_id or "").rsplit("_", 1)[-1]


def guess_scene(message_type: str, session_key: str) -> str | None:
    """推断 QQ 官方适配器所需的会话场景。

    ``GroupMessage`` 同时用于 QQ 群与频道子频道：群 ID 为 openid（十六进制），
    频道 ID 为纯数字，据此区分。私聊统一为 ``friend``。
    """
    if message_type == MESSAGE_TYPE_GROUP:
        return "channel" if str(session_key or "").isdigit() else "group"
    if message_type == MESSAGE_TYPE_FRIEND:
        return "friend"
    return None


def looks_like_openid(value: str | None) -> bool:
    """判断字符串是否像 QQ openid（24~64 位十六进制）。"""
    return bool(_OPENID_RE.fullmatch(str(value or "").strip()))


def display_sender(
    platform: str | None, name: str | None, sender_id: str | None
) -> str:
    """生成转发到游戏内的发送者显示名。

    - 有可读昵称时直接用昵称；
    - QQ 官方且昵称为空（或昵称本身就是 openid）时，退化为
      ``用户<openid 前 6 位>``，避免把 32 位 openid 原样刷进游戏聊天；
    - 其它平台保持原有行为：昵称优先，空则用发送者 ID。
    """
    text = str(name or "").strip()
    if text and not (is_qq_official(platform) and looks_like_openid(text)):
        return text
    if is_qq_official(platform) and sender_id:
        return f"用户{str(sender_id).strip()[:6]}"
    return text or str(sender_id or "").strip() or "未知"


def force_plain_text(chain: object) -> None:
    """让消息链按纯文本发送（仅 QQ 官方等支持该标记的平台生效）。

    AstrBot 4.30 起主动消息默认走 Markdown，而本插件转发的是游戏纯文本，
    必须显式关闭；``use_markdown`` 不存在时静默跳过，兼容未来 API 调整。
    """
    use_markdown = getattr(chain, "use_markdown", None)
    if callable(use_markdown):
        try:
            use_markdown(False)
        except Exception:
            # 标记失败不应阻断发送；最坏结果是平台按默认格式渲染
            pass


def resolve_platform_name(platform_adapter: object | None) -> str:
    """读取平台适配器的元数据名称，读不到时返回空串。"""
    if platform_adapter is None:
        return ""
    meta_getter = getattr(platform_adapter, "meta", None)
    if not callable(meta_getter):
        return ""
    try:
        meta = meta_getter()
    except Exception:
        return ""
    return str(getattr(meta, "name", "") or "")


def seed_scene(platform_adapter: object, umo: str) -> bool:
    """给 QQ 官方适配器补登记会话场景，返回是否写入。

    QQ 官方适配器的场景缓存只在收到消息时写入；插件重启后，MC → QQ 的主动
    推送会因缓存为空而被静默跳过（群）或误走频道接口。发送前调用
    ``remember_session_scene`` 补登记即可恢复，属于对适配器内部状态的
    最小兼容垫片：方法不存在或平台不是 QQ 官方时一律返回 False。
    """
    name = resolve_platform_name(platform_adapter)
    if name and not is_qq_official(name):
        return False
    parsed = parse_umo(umo)
    if parsed is None:
        return False
    _, message_type, session_id = parsed
    scene = guess_scene(message_type, group_session_key(session_id))
    if scene is None:
        return False
    remember = getattr(platform_adapter, "remember_session_scene", None)
    if not callable(remember):
        return False
    key = group_session_key(session_id)
    try:
        remember(key, scene)
    except Exception:
        return False
    return True


def _extract_qq_code(exc: BaseException) -> str:
    """从异常里提取已登记过的 QQ 业务错误码，取不到返回空串。"""
    for attr in ("code", "status_code", "err_code", "retcode"):
        value = getattr(exc, attr, None)
        text = str(value) if value is not None else ""
        if text in _QQ_ERROR_HINTS:
            return text
    message = str(exc)
    for code in _QQ_ERROR_HINTS:
        if code in message:
            return code
    return ""


def classify_send_error(
    exc: BaseException, platform: str | None = None
) -> SendErrorInfo:
    """把发送异常翻译成可读原因与处理建议。

    只识别 QQ 官方的已知业务码；其它平台或未知错误给出通用建议，绝不猜测
    是否可重试——调用方一律不自动重发，避免重复投递。
    """
    code = _extract_qq_code(exc)
    if code:
        reason, hint, cooldown = _QQ_ERROR_HINTS[code]
        return SendErrorInfo(code=code, reason=reason, hint=hint, cooldown=cooldown)
    if is_qq_official(platform):
        return SendErrorInfo(
            code="",
            reason="QQ 官方消息发送失败",
            hint=_QQ_GENERIC_HINT,
        )
    return SendErrorInfo(
        code="",
        reason="消息发送失败",
        hint="请检查平台适配器是否在线，以及目标会话 UMO 是否正确",
    )


def session_summary(
    umo: str,
    platform: str | None,
    message_type: str | None = None,
    group_id: str | None = None,
    sender_id: str | None = None,
    sender_name: str | None = None,
) -> str:
    """生成 ``/mc sid`` 的会话信息文本（纯文本，可直接发到任意平台）。

    面向「配置 target_sessions」这一实际动作：把 UMO、平台、群 ID、发送者
    一并列出，QQ 官方额外提示 openid 与主动消息限制。
    """
    parsed = parse_umo(umo)
    platform_id = parsed[0] if parsed else ""
    resolved_type = message_type or (parsed[1] if parsed else "")
    resolved_group = group_id or (
        group_session_key(parsed[2]) if parsed and parsed[1] == MESSAGE_TYPE_GROUP else ""
    )
    lines = [
        "📍 当前会话信息",
        f"平台：{platform or '未知'}",
        f"平台实例 ID：{platform_id or '未知'}",
        f"消息类型：{resolved_type or '未知'}",
    ]
    if resolved_group:
        lines.append(f"群/子频道 ID：{resolved_group}")
    lines.append(f"发送者：{display_sender(platform, sender_name, sender_id)}")
    if sender_id:
        lines.append(f"发送者 ID：{sender_id}")
    lines.append(f"UMO：{umo}")
    if is_qq_official(platform):
        lines.append(
            "提示：把上面的 UMO 填入「目标会话」即可接收游戏消息；"
            "QQ 官方群聊需群主开启「机器人主动在群聊内发言」，"
            "主动消息有额度限制（约 20 条/分钟、1000 条/天）"
        )
    else:
        lines.append("提示：把上面的 UMO 填入服务器的「目标会话」列表即可")
    return "\n".join(lines)


__all__ = [
    "MESSAGE_TYPE_FRIEND",
    "MESSAGE_TYPE_GROUP",
    "PLATFORM_AIOCQHTTP",
    "PLATFORM_QQ_OFFICIAL",
    "PLATFORM_QQ_OFFICIAL_WEBHOOK",
    "SendErrorInfo",
    "classify_send_error",
    "display_sender",
    "force_plain_text",
    "group_session_key",
    "guess_scene",
    "is_qq_official",
    "looks_like_openid",
    "parse_umo",
    "resolve_platform_name",
    "seed_scene",
    "session_summary",
]
