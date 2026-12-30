"""astrbot_plugin_minecraft_queqiao_next — AstrBot 插件

通过鹊桥模组连接 Minecraft 服务器，实现群服消息互通与服务器管理。
配置结构参照 astrbot_plugin_minecraft_adapter，连接层改用鹊桥 V2 协议。
"""

import asyncio
import contextlib
import re
import shutil
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.star.filter.command import GreedyStr

from .core.constants import (
    CONNECT_FAIL_NOTIFY_DELAY_MAX,
    CONNECT_FAIL_NOTIFY_DELAY_MIN,
    DEFAULT_QUIET_HOURS_END,
    DEFAULT_QUIET_HOURS_START,
    LEGACY_PLUGIN_DATA_DIR,
    PLUGIN_DATA_DIR,
    PLUGIN_NAME,
    QUIET_HOURS_ITEM_KEYS,
    QUIET_ITEM_CONNECT,
    QUIET_ITEM_CONNECT_FAIL,
)
from .core.models import QueQiaoEvent
from .core.models_config import ServerConfig, _to_bool, _to_int, _to_str
from .core.platform_compat import display_sender, session_summary
from .core.server_manager import ServerManager
from .handlers.commands import CommandHandler, parse_direct_address
from .services.binding import BindingService
from .services.connect_watch import ConnectWatch
from .services.message_bridge import MessageBridge
from .services.metrics import MetricsCollector
from .services.monitor import MonitorCollector
from .services.panel_prefs import PanelPrefsStore
from .services.renderer import InfoRenderer
from .services.session_sender import SessionSender
from .services.slp_ping import parse_host_port
from .services.terminal_log import TerminalLogStore
from .services.translator import Translator
from .services.web_api import WebApiController

DEFAULT_TIMEOUT = 30


def _migrate_legacy_data_dir(
    data_dir: Path, legacy_dir: Path | None = None
) -> None:
    """把旧插件名的数据目录内容复制到新数据目录（只复制、不删除旧目录）。

    插件更名后 AstrBot 会给出一个全新的空数据目录，旧目录里的绑定、面板偏好、
    终端日志与监控采样不会自动跟过来；首次启动复制一次即可，旧目录保留以便回滚。
    只在新目录不存在或为空时执行，避免覆盖升级后已产生的新数据。

    参数:
        data_dir: 新数据目录（PLUGIN_DATA_DIR 对应）。
        legacy_dir: 旧数据目录；缺省取新目录同级的 LEGACY_PLUGIN_DATA_DIR，
            测试可注入临时路径。
    """
    # 旧插件走同一套 get_data_dir 规则，其数据目录必为新目录的同级兄弟；
    # 直接拼同级路径而不是再调 get_data_dir，避免无旧数据时凭空建出空目录
    legacy = (
        data_dir.parent / LEGACY_PLUGIN_DATA_DIR
        if legacy_dir is None
        else legacy_dir
    )
    if legacy == data_dir:
        return
    try:
        if not legacy.exists():
            return
        if data_dir.exists() and any(data_dir.iterdir()):
            return
        shutil.copytree(legacy, data_dir, dirs_exist_ok=True)
    except OSError as exc:
        logger.warning(
            f"[{PLUGIN_NAME}] ⚠️ 迁移旧数据目录 {legacy} 失败，继续启动: {exc}"
        )
        return
    logger.info(f"[{PLUGIN_NAME}] 已从旧数据目录 {legacy} 复制数据到 {data_dir}")


@register(
    PLUGIN_NAME,
    "Chen-Mengze",
    "通过鹊桥模组连接 Minecraft 服务器，实现群服消息互通与服务器管理",
    "v0.11.0",
    "https://github.com/Chen-Mengze/astrbot_plugin_minecraft_queqiao_next",
)
class MinecraftQueQiaoPlugin(Star):
    """Minecraft 鹊桥互通主插件类。"""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config

        data_dir = Path(StarTools.get_data_dir(PLUGIN_DATA_DIR))
        _migrate_legacy_data_dir(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        self._data_dir = data_dir

        self.server_manager = ServerManager()
        self.binding_service = BindingService(data_dir)
        self.translator = Translator()
        # 外部会话发送统一走 SessionSender：QQ 官方主动消息的纯文本标记、
        # 群场景补登记与业务错误码翻译都收敛在那里
        self.session_sender = SessionSender(context)
        self.message_bridge = MessageBridge(
            context, self.translator, self.session_sender
        )
        self.renderer = InfoRenderer()
        self.metrics = MetricsCollector()
        self.terminal_logs = TerminalLogStore(data_dir)
        self.monitor = MonitorCollector(data_dir, self.server_manager)
        self.panel_prefs = PanelPrefsStore(data_dir)
        self.command_handler = CommandHandler(
            self.server_manager, self.binding_service, self.renderer
        )
        self.command_handler.attach_bridge(self.message_bridge)
        self.command_handler.attach_monitor(self.monitor)

        self._configs: dict[str, ServerConfig] = {}
        # 连通通知的「真启动」判定：断线期间探测服务端端口，区分重启与抖动
        self.connect_watch = ConnectWatch()
        self.web_api = WebApiController(
            context,
            self.server_manager,
            self.binding_service,
            self.metrics,
            self._configs,
            self.terminal_logs,
            self.monitor,
            self.panel_prefs,
            self,
        )
        self.web_api.register_routes()
        self._init_task: asyncio.Task | None = None

    # ---- 生命周期 ----

    async def initialize(self) -> None:
        """加载配置并启动所有服务器连接（由 AstrBot 在加载插件后调用）。"""
        if not self.config.get("enabled", True):
            logger.info(f"[{PLUGIN_NAME}] 插件已禁用")
            return

        self.binding_service.load()
        self.terminal_logs.load()
        logger.info(
            f"[{PLUGIN_NAME}] 终端日志目录: {self._data_dir / 'terminal_logs'}"
        )

        await self._apply_runtime_config()

    async def _apply_runtime_config(self) -> None:
        """按当前 self.config 构建服务器实例并启动连接。

        供 initialize() 与配置热重载（reload_config）共用；调用方需保证
        先清空旧的运行时状态（self._configs / message_bridge 索引）。
        """
        raw_servers = self.config.get("mc_servers", []) or []
        if not isinstance(raw_servers, list) or not raw_servers:
            logger.warning(f"[{PLUGIN_NAME}] 未配置任何服务器")
            return

        any_text2image = False
        for entry in raw_servers:
            if not isinstance(entry, dict) or not entry.get("enabled", True):
                continue

            config = ServerConfig.from_dict(entry)
            if not config.server_name:
                logger.warning(f"[{PLUGIN_NAME}] 跳过 server_name 为空的服务器配置")
                continue
            if config.server_name in self._configs:
                logger.warning(
                    f"[{PLUGIN_NAME}] server_name 重复，后者被忽略: {config.server_name}"
                )
                await self._notify_duplicate_server(config)
                continue

            self._configs[config.server_name] = config
            self.message_bridge.register_server(config)
            self.server_manager.add(
                config,
                on_event=self._make_event_handler(config.server_name),
                on_connect=self._make_connect_handler(config.server_name),
                on_disconnect=self._make_disconnect_handler(config.server_name),
                on_reconnect=self._make_reconnect_handler(config.server_name),
                on_connect_fail=self._make_connect_fail_handler(config.server_name),
            )

            if config.custom_cmd_list:
                self.command_handler.register_custom_commands(
                    config.server_name, config.custom_cmd_list
                )

            any_text2image = any_text2image or config.text2image
            logger.info(
                f"[{PLUGIN_NAME}] 已配置服务器: {config.server_name} "
                f"({'反向' if config.is_reverse else '正向'})"
            )

        self.renderer.enabled = any_text2image

        if not self._configs:
            logger.warning(f"[{PLUGIN_NAME}] 没有可用的服务器配置")
            return

        # QQ 官方适配器的群场景缓存只在收到消息时写入，重启后为空会导致
        # MC → QQ 的主动推送被适配器静默跳过；启动前统一补登记
        self.session_sender.prime_targets(
            umo
            for config in self._configs.values()
            for umo in config.target_sessions
        )

        await self.server_manager.start_all()
        # 性能监控（TPS/延迟）采集任务：仅对启用了监控的服务器启动
        self.monitor.start(self._configs)
        logger.info(
            f"[{PLUGIN_NAME}] 插件已初始化，共 {len(self._configs)} 台服务器"
        )

    async def _stop_runtime(self) -> None:
        """停止所有运行时连接与监听（不触碰 self.config）。"""
        self.connect_watch.close()
        self.session_sender.reset()
        await self.server_manager.stop_all()
        await self.monitor.stop()

    # 面板「功能设置」维护的纯逻辑开关：就地更新运行时配置即可生效，无需
    # 热重载（热重载会断开全部连接、重启监控采集，代价与收益不匹配）。
    # 键名与 ServerConfig 属性一一对应；消息转发字段在 conf 里位于
    # message 子对象，Web API 侧先展平再交给本方法。
    SOFT_CONFIG_KEYS = (
        "enable_local_translation",
        "forward_chat_to_astrbot",
        "forward_chat_format",
        "forward_join_leave_to_astrbot",
        "forward_death_to_astrbot",
        "forward_achievement_to_astrbot",
        "auto_forward_prefix",
        "target_sessions",
        "terminal_days",
        "notify_on_connect",
        "notify_on_connect_format",
        "notify_on_connect_fail",
        "notify_on_connect_fail_format",
        "connect_fail_notify_delay",
        "slp_address",
        "quiet_hours_enabled",
        "quiet_hours_start",
        "quiet_hours_end",
        "quiet_hours_items",
    )
    # 布尔型软配置键 → (解析失败时的兜底默认值)，与 _conf_schema.json 默认一致
    _SOFT_BOOL_DEFAULTS = {
        "enable_local_translation": False,
        "forward_chat_to_astrbot": True,
        "forward_join_leave_to_astrbot": False,
        "forward_death_to_astrbot": False,
        "forward_achievement_to_astrbot": False,
        "notify_on_connect": False,
        "notify_on_connect_fail": False,
        "quiet_hours_enabled": False,
    }

    def apply_soft_config(self, server_name: str, fields: dict) -> bool:
        """把「不影响连接」的开关就地写入运行时配置，返回是否命中实例。

        未命中（服务器未启用 / 无运行时实例）返回 False，调用方退回完整
        热重载，保证磁盘配置与运行态一致。
        """
        config = self._configs.get(str(server_name or "").strip())
        if config is None or not isinstance(fields, dict):
            return False
        applied = False
        for key in self.SOFT_CONFIG_KEYS:
            if key not in fields:
                continue
            if key in self._SOFT_BOOL_DEFAULTS:
                setattr(config, key, _to_bool(fields.get(key), self._SOFT_BOOL_DEFAULTS[key]))
            elif key == "target_sessions":
                if isinstance(fields.get("target_sessions"), list):
                    config.target_sessions = [
                        str(x).strip() for x in fields["target_sessions"] if str(x).strip()
                    ]
                elif fields.get("target_sessions") is None:
                    config.target_sessions = []
                else:
                    # 类型不合法（如字符串）不应用，避免破坏运行时列表
                    continue
            elif key == "terminal_days":
                # 互通终端加载天数（每台服务器独立）：0~30 钳制
                config.terminal_days = max(
                    0, min(30, _to_int(fields.get(key), config.terminal_days))
                )
            elif key == "connect_fail_notify_delay":
                # 断连静默期（秒，每台服务器独立）：0~3600 钳制
                config.connect_fail_notify_delay = max(
                    CONNECT_FAIL_NOTIFY_DELAY_MIN,
                    min(
                        CONNECT_FAIL_NOTIFY_DELAY_MAX,
                        _to_int(fields.get(key), config.connect_fail_notify_delay),
                    ),
                )
            elif key in ("quiet_hours_start", "quiet_hours_end"):
                # 免打扰时段：留空回落到默认时刻，避免运行时出现「静默期永不生效」
                fallback = (
                    DEFAULT_QUIET_HOURS_START
                    if key == "quiet_hours_start"
                    else DEFAULT_QUIET_HOURS_END
                )
                setattr(config, key, _to_str(fields.get(key), fallback).strip() or fallback)
            elif key == "quiet_hours_items":
                # 免打扰项目：只认已知 key（其余丢弃），顺序固定；非列表不应用
                raw_items = fields.get(key)
                if not isinstance(raw_items, list):
                    continue
                selected = {
                    str(item).strip() for item in raw_items if str(item).strip()
                }
                config.quiet_hours_items = [
                    known for known in QUIET_HOURS_ITEM_KEYS if known in selected
                ]
            else:
                setattr(config, key, str(fields.get(key) or "").strip())
            applied = True
        if not applied:
            return False
        changed = [key for key in self.SOFT_CONFIG_KEYS if key in fields]
        logger.info(
            f"[{PLUGIN_NAME}][{config.server_name}] 面板更新开关（免重载）: "
            f"{', '.join(changed)}"
        )
        return True

    async def reload_config(self) -> None:
        """热重载配置：按 self.config 当前值重建全部运行时。

        配置已由调用方写入磁盘与内存（self.config）；此处断开旧连接、
        清空索引后重新应用，使服务器列表/条目/开关的改动全部生效。
        """
        logger.info(f"[{PLUGIN_NAME}] 配置已更新，正在热重载...")
        await self._stop_runtime()
        self._configs.clear()
        self.message_bridge.clear()
        self.renderer.enabled = False
        await self._apply_runtime_config()
        logger.info(f"[{PLUGIN_NAME}] 配置热重载完成")

    async def terminate(self) -> None:
        """插件卸载时清理所有连接。"""
        logger.info(f"[{PLUGIN_NAME}] 正在关闭...")

        if self._init_task and not self._init_task.done():
            self._init_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._init_task

        await self._stop_runtime()
        logger.info(f"[{PLUGIN_NAME}] 已关闭")

    async def _notify_duplicate_server(self, config: ServerConfig) -> None:
        """server_name 重复被忽略时，把告警发到该配置的目标会话。

        仅日志告警容易被忽略；把「配置被忽略」直接发进目标会话，
        让用户知道这台服务器没有启用以及原因。发送失败只告警不中断。
        """
        if not config.target_sessions:
            return
        await self._send_text_to_sessions(
            config,
            f"⚠️ 配置告警：server_name「{config.server_name}」"
            "与已有服务器重复，本服务器的配置已被忽略、未启用。"
            "请修改本服务器的 server_name（需与鹊桥 config.yml 的 "
            "server_name 一致），否则本服务器不会启用。",
        )

    async def _notify_server_online(self, server_name: str) -> None:
        """服务器连通后按配置向目标会话发送「服务器已启动」通知。

        每次连接建立都会触发（含断线重连、插件热重载后重新连上），因此发送前
        先用 connect_watch 判定这次重连背后服务器是否真的启动过：短时断连
        （隧道抖动、服务端卡顿、热重载）不发通知，避免「服务器已启动」误报。
        开关关闭或未配置目标会话时静默跳过。发送失败只告警，不影响连接本身。
        """
        watch = getattr(self, "connect_watch", None)
        real_start, basis, downtime = (
            watch.verdict(server_name) if watch is not None else (True, "", 0.0)
        )
        config = self._configs.get(server_name)
        if config is None or not config.notify_on_connect:
            return
        if not real_start:
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 断线 {downtime:.0f} 秒后重连，"
                f"判定为连接抖动（依据 {basis}），跳过启动通知"
            )
            return
        # 免打扰时段：连通通知可单独静音（夜里重连不打扰）
        if config.quiet_suppresses(QUIET_ITEM_CONNECT):
            return
        sent = await self._send_text_to_sessions(
            config, config.render_connect_notice()
        )
        if sent:
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 已向 {sent}/"
                f"{len(config.target_sessions)} 个会话发送服务器启动通知"
                f"（依据 {basis or 'unknown'}，断线 {downtime:.0f} 秒）"
            )

    async def _notify_server_fail(self, server_name: str) -> None:
        """连接失败时按配置向目标会话发送「连接失败」通知。

        由 QueQiaoClient 保证：断连持续超过「断连静默期」仍未恢复才回调一次
        （期间连回则完全不通知），同一轮故障只触发一次，重新连上后下一轮故障
        会再次通知；开关关闭或未配置目标会话时跳过。
        """
        config = self._configs.get(server_name)
        if config is None or not config.notify_on_connect_fail:
            return
        # 免打扰时段：连接失败通知可单独静音
        if config.quiet_suppresses(QUIET_ITEM_CONNECT_FAIL):
            return
        sent = await self._send_text_to_sessions(
            config, config.render_connect_fail_notice()
        )
        if sent:
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 已向 {sent}/"
                f"{len(config.target_sessions)} 个会话发送连接失败通知"
            )

    async def _send_text_to_sessions(self, config: ServerConfig, text: str) -> int:
        """向该服务器的全部目标会话发送一条纯文本，返回成功会话数。

        单会话失败只记警告并继续，不影响其余会话与连接本身。QQ 官方的纯文本
        标记、场景补登记与错误码翻译由 SessionSender 统一处理。
        """
        if not text or not config.target_sessions:
            return 0

        # 单元测试/独立调用可能只提供 context 而未构造发送器，就地补一个
        sender = getattr(self, "session_sender", None) or SessionSender(
            self.context
        )
        sent = 0
        for umo in config.target_sessions:
            if await sender.send(umo, text, scope=config.server_name):
                sent += 1
        return sent

    # ---- 事件回调构造 ----

    def _make_event_handler(self, server_name: str):
        async def _handler(event: QueQiaoEvent) -> None:
            await self._on_queqiao_event(server_name, event)

        return _handler

    def _make_connect_handler(self, server_name: str):
        async def _handler() -> None:
            logger.info(f"[{PLUGIN_NAME}][{server_name}] 连接就绪")
            self.metrics.record_event(
                "conn", server_name, "连接恢复", {"event": "connected"}
            )
            self.terminal_logs.append(server_name, "conn", "🟢 连接恢复")
            await self._notify_server_online(server_name)

        return _handler

    def _make_disconnect_handler(self, server_name: str):
        async def _handler(reason: str) -> None:
            logger.warning(f"[{PLUGIN_NAME}][{server_name}] 连接断开: {reason}")
            self.metrics.record_event(
                "conn", server_name, f"连接断开: {reason}", {"reason": reason}
            )
            self.terminal_logs.append(server_name, "conn", f"🔴 连接断开: {reason}")
            # 断线即开始探测服务端是否还在响应，供下次连上时判定真启动/抖动
            watch = getattr(self, "connect_watch", None)
            if watch is not None:
                watch.outage_started(server_name, self._slp_target(server_name))

        return _handler

    def _slp_target(self, server_name: str) -> tuple[str, int] | None:
        """取该服务器配置的状态探测地址，未配置或非法时返回 None。"""
        config = self._configs.get(server_name)
        if config is None:
            return None
        return parse_host_port(config.slp_address)

    def _make_connect_fail_handler(self, server_name: str):
        async def _handler(reason: str) -> None:
            # QueQiaoClient 侧已做两道收敛：断连静默期内连回不回调、同一轮
            # 故障只回调一次；已连接后断线的终端记录由 disconnect 回调负责，
            # 这里不再重复写同义终端行，只补日志并按配置发通知
            logger.warning(f"[{PLUGIN_NAME}][{server_name}] 连接失败: {reason}")
            await self._notify_server_fail(server_name)

        return _handler

    def _make_reconnect_handler(self, server_name: str):
        async def _handler(attempt: int, stage: str) -> None:
            # 重连调度事件：达上限与进行中分开呈现。用 "conn" 类型走
            # metrics 历史 + SSE（不在 events_by_type 白名单，不污染统计口径）
            if stage == "上限":
                self.metrics.record_event(
                    "conn",
                    server_name,
                    f"已达重连上限（第 {attempt} 次），停止重连",
                    {"attempt": attempt, "stage": stage},
                )
                self.terminal_logs.append(
                    server_name, "conn", f"⛔ 已达重连上限（第 {attempt} 次），停止重连"
                )
                logger.error(
                    f"[{PLUGIN_NAME}][{server_name}] 重连次数已达上限 "
                    f"({attempt})，停止重连"
                )
                return

            stage_text = "低频重试" if stage == "低频" else "退避重试"
            self.metrics.record_event(
                "conn",
                server_name,
                f"第 {attempt} 次重连（{stage_text}）",
                {"attempt": attempt, "stage": stage},
            )
            self.terminal_logs.append(
                server_name, "conn", f"🔁 第 {attempt} 次重连（{stage_text}）"
            )
            logger.warning(
                f"[{PLUGIN_NAME}][{server_name}] 第 {attempt} 次重连（{stage_text}）"
            )

        return _handler

    # ---- MC 事件处理 ----

    async def _on_queqiao_event(self, server_name: str, event: QueQiaoEvent) -> None:
        """处理来自鹊桥的事件：记录指标与终端日志后转发到目标会话。"""
        config = self._configs.get(server_name)
        if config is None:
            return

        # 记录事件指标与持久化终端日志（网页未打开期间同样记录）；
        # 同时写入 AstrBot 主日志，便于在控制台直接观察互通动态
        if event.is_chat:
            self.metrics.record_event(
                "chat",
                server_name,
                f"<{event.player_name}> {event.message}",
                {"player": event.player_name, "message": event.message},
            )
            self.terminal_logs.append(
                server_name, "chat", f"<{event.player_name}> {event.message}"
            )
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 游戏内聊天: "
                f"<{event.player_name}> {event.message}"
            )
        elif event.is_join:
            self.metrics.record_event(
                "join",
                server_name,
                f"玩家 {event.player_name} 加入了游戏",
                {"player": event.player_name},
            )
            self.terminal_logs.append(
                server_name, "join", f"玩家 {event.player_name} 加入了游戏"
            )
            logger.info(f"[{PLUGIN_NAME}][{server_name}] 玩家 {event.player_name} 加入了游戏")
        elif event.is_quit:
            self.metrics.record_event(
                "quit",
                server_name,
                f"玩家 {event.player_name} 离开了游戏",
                {"player": event.player_name},
            )
            self.terminal_logs.append(
                server_name, "quit", f"玩家 {event.player_name} 离开了游戏"
            )
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 玩家 {event.player_name} 离开了游戏"
            )
        elif event.is_death:
            if config.enable_local_translation:
                death_text = self.translator.translate_death(event.death)
            else:
                # text 可能是未格式化模板（%s占位），render_text 做参数填充
                death_text = event.death.render_text or "死亡"
            self.metrics.record_event(
                "death",
                server_name,
                f"玩家 {event.player_name} {death_text}",
                {"player": event.player_name, "death": death_text},
            )
            self.terminal_logs.append(
                server_name, "death", f"玩家 {event.player_name} {death_text}"
            )
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 玩家 {event.player_name} {death_text}"
            )
        elif event.is_achievement:
            # display_text 可能为空（未开翻译 + 服务端仅给 key），
            # 与 message_bridge.format_event 保持一致：退到 display_name，
            # 最差也能给出成就 key，避免无信息量的「达成成就」；
            # 本地翻译开启时直接翻译成就名（整句 display_text 由转发层处理）
            if config.enable_local_translation:
                ach_text = self.translator.translate_achievement(event.achievement)
            else:
                ach_text = (
                    event.achievement.display_text
                    or event.achievement.display_name
                    or "达成成就"
                )
            self.metrics.record_event(
                "achievement",
                server_name,
                f"玩家 {event.player_name} 达成了成就 {ach_text}",
                {"player": event.player_name, "achievement": ach_text},
            )
            self.terminal_logs.append(
                server_name,
                "achievement",
                f"玩家 {event.player_name} 达成了成就 {ach_text}",
            )
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 玩家 {event.player_name} "
                f"达成了成就 {ach_text}"
            )
        elif event.is_command:
            self.metrics.record_event(
                "command",
                server_name,
                f"<{event.player_name}> 执行指令: {event.command}",
                {"player": event.player_name, "command": event.command},
            )
            self.terminal_logs.append(
                server_name, "command", f"<{event.player_name}> 执行指令: {event.command}"
            )
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 玩家 {event.player_name} "
                f"执行指令: {event.command}"
            )

        if await self.message_bridge.forward_event(server_name, config, event):
            self.metrics.record_relay_to_ast(server_name)

    # ---- 命令组 ----

    @filter.command_group("mc")
    def mc_group(self):
        """Minecraft 服务器管理命令"""
        pass

    @mc_group.command("help")
    async def cmd_help(self, event: AstrMessageEvent):
        """显示帮助信息"""
        yield event.plain_result(self.command_handler.help_text())

    @mc_group.command("status")
    async def cmd_status(self, event: AstrMessageEvent, target: str = ""):
        """查看服务器状态（可指定数字编号或 host:port 地址直连查询）"""
        if target and not target.isdigit():
            addr = parse_direct_address(target)
            if addr is None:
                yield event.plain_result(
                    "❌ 目标格式无效：应为数字编号（如 1）或服务器地址"
                    "（如 127.0.0.1:25565）"
                )
                return
            yield event.plain_result(
                await self.command_handler.handle_direct_status(*addr)
            )
            return
        server, hint = self.command_handler._resolve_target(event, target)
        if server is None:
            yield event.plain_result(hint or "❌ 无法确定目标服务器")
            return
        yield event.plain_result(await self.command_handler.handle_status(event, server.server_name))

    @mc_group.command("list")
    async def cmd_list(self, event: AstrMessageEvent, target: str = ""):
        """查看在线玩家列表（可指定数字编号或 host:port 地址直连查询）"""
        if target and not target.isdigit():
            addr = parse_direct_address(target)
            if addr is None:
                yield event.plain_result(
                    "❌ 目标格式无效：应为数字编号（如 1）或服务器地址"
                    "（如 127.0.0.1:25565）"
                )
                return
            yield event.plain_result(
                await self.command_handler.handle_direct_list(*addr)
            )
            return
        server, hint = self.command_handler._resolve_target(event, target)
        if server is None:
            yield event.plain_result(hint or "❌ 无法确定目标服务器")
            return
        yield event.plain_result(await self.command_handler.handle_list(event, server.server_name))

    @mc_group.command("player")
    async def cmd_player(self, event: AstrMessageEvent, player_id=GreedyStr):
        """查看玩家信息

        可在最前面加数字编号指定目标服务器（多服），仅一台时可省略。
        """
        target, rest = self.command_handler._split_optional_target(str(player_id))
        if target is not None:
            server, hint = self.command_handler._resolve_target(event, target)
        else:
            server, hint = self.command_handler._select_target(event)
        if not rest:
            yield event.plain_result("❌ 请提供玩家ID")
            return
        if server is None:
            yield event.plain_result(hint or "❌ 无法确定目标服务器")
            return
        yield event.plain_result(
            await self.command_handler.handle_player(event, server.server_name, rest)
        )

    @mc_group.command("cmd")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_execute(self, event: AstrMessageEvent, command=GreedyStr):
        """远程执行服务器指令

        可在最前面加数字编号指定目标服务器（多服），仅一台时可省略。
        """
        target, rest = self.command_handler._split_optional_target(str(command))
        if target is not None:
            server, hint = self.command_handler._resolve_target(event, target)
        else:
            server, hint = self.command_handler._select_target(event)
        if not rest:
            yield event.plain_result("❌ 请提供要执行的指令")
            return
        if server is None:
            yield event.plain_result(hint or "❌ 无法确定目标服务器")
            return
        yield event.plain_result(
            await self.command_handler.handle_cmd(event, server.server_name, rest)
        )

    @mc_group.command("say")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_say(self, event: AstrMessageEvent, content=GreedyStr):
        """向游戏内广播消息

        可在最前面加数字编号指定目标服务器（多服），仅一台时可省略。
        """
        target, rest = self.command_handler._split_optional_target(str(content))
        if target is not None:
            server, hint = self.command_handler._resolve_target(event, target)
        else:
            server, hint = self.command_handler._select_target(event)
        if not rest:
            yield event.plain_result("❌ 请提供要广播的内容")
            return
        if server is None:
            yield event.plain_result(hint or "❌ 无法确定目标服务器")
            return
        yield event.plain_result(
            await self.command_handler.handle_say(event, server.server_name, rest)
        )

    @mc_group.command("bind")
    async def cmd_bind(self, event: AstrMessageEvent, game_id: str):
        """绑定游戏ID"""
        yield event.plain_result(await self.command_handler.handle_bind(event, game_id))

    @mc_group.command("unbind")
    async def cmd_unbind(self, event: AstrMessageEvent):
        """解除绑定"""
        yield event.plain_result(await self.command_handler.handle_unbind(event))

    @mc_group.command("servers")
    async def cmd_servers(self, event: AstrMessageEvent):
        """查看服务器列表与连接状态"""
        yield event.plain_result(await self.command_handler.handle_servers(event))

    @mc_group.command("sid")
    async def cmd_sid(self, event: AstrMessageEvent):
        """查看当前会话的 UMO 与平台信息（用于填写目标会话）"""
        umo = event.unified_msg_origin
        lines = [
            session_summary(
                umo=umo,
                platform=event.get_platform_name() or "",
                group_id=event.get_group_id(),
                sender_id=event.get_sender_id(),
                sender_name=event.get_sender_name(),
            )
        ]
        remaining = self.session_sender.blocked_remaining(umo)
        if remaining > 0:
            lines.append(f"⚠️ 该会话当前处于发送冷却，剩余 {remaining:.0f} 秒")
        yield event.plain_result("\n".join(lines))

    # ---- 消息监听：外部 → MC 转发与自定义指令 ----

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """处理外部消息：自定义指令匹配与转发到 MC。

        不要用 `is_at_or_wake_command` 短路：QQ 回复/转发 Bot 消息时客户端
        会自动附带 @Bot（AstrBot 唤醒判定会因此标记唤醒命令），若在此 return，
        这类回复内容将永远无法转发到游戏。空消息（无文本）由下方统一过滤。
        """
        umo = event.unified_msg_origin
        text = event.get_message_str().strip()
        if not text:
            return

        # 自定义指令：仅在会话绑定的服务器上匹配
        for server_name, config in self.message_bridge.servers_for_session(umo):
            actual = self.command_handler.match_custom_command(server_name, text)
            if actual:
                instance = self.server_manager.get(server_name)
                if instance is None:
                    continue
                output = await instance.execute_command(actual)
                reply = (
                    f"✅ 已执行：{actual}\n{output}".rstrip()
                    if output is not None
                    else f"❌ 执行失败：{actual}"
                )
                yield event.plain_result(reply)
                event.stop_event()
                return

        # 转发到 MC
        if await self._relay_to_minecraft(event, umo, text):
            event.stop_event()

    @staticmethod
    def _extract_reply_mention(
        event: AstrMessageEvent, config: ServerConfig
    ) -> str | None:
        """从「回复消息」的被引用文本解析游戏玩家名。

        QQ 群友回复 Bot 转发的游戏消息时，AstrBot 事件链携带 Reply 组件，
        其 message_str 为被引用消息的纯文本（由 forward_chat_format 渲染，
        形如 `[MC]Player_A: 1`）。按该服务器的 forward_chat_format 结构生成
        解析正则：player 段须为合法 Minecraft 玩家名（3-16 位字母/数字/
        下划线），格式含 display_name 段时还须与服务器显示名一致（防止把
        QQ 聊天等其它回复误判为游戏消息）。解析成功返回玩家名，转发时在
        游戏内显示 `@玩家名`；失败返回 None（不加 @，转发照常）。
        """
        try:
            from astrbot.api.message_components import Reply
        except Exception:
            return None
        components = event.get_messages() or []
        reply = next((comp for comp in components if isinstance(comp, Reply)), None)
        if reply is None:
            return None
        referenced = (getattr(reply, "message_str", "") or "").strip()
        if not referenced:
            return None

        # 占位符 → 捕获组，其余字面部分转义后整体匹配
        pattern = re.escape(config.forward_chat_format)
        pattern = pattern.replace(re.escape("{display_name}"), r"(?P<display>.*?)")
        pattern = pattern.replace(
            re.escape("{player}"), r"(?P<player>[A-Za-z0-9_]{3,16})"
        )
        pattern = pattern.replace(re.escape("{message}"), r"(?P<msg>.*)")
        match = re.fullmatch(pattern, referenced, re.DOTALL)
        if not match:
            return None
        if (
            "display" in match.groupdict()
            and match.group("display") != config.server_label
        ):
            return None
        return match.group("player")

    async def _relay_to_minecraft(
        self, event: AstrMessageEvent, umo: str, text: str
    ) -> bool:
        """把外部会话消息按前缀规则转发到绑定的 MC 服务器。"""
        targets = self.message_bridge.servers_for_session(umo)
        if not targets:
            logger.debug(f"[{PLUGIN_NAME}] 会话 {umo} 未绑定任何服务器，跳过转发")
            return False

        relayed = False
        platform = event.get_platform_name() or ""
        # QQ 官方发送者 ID 是 openid；昵称为空时缩短展示，避免长串 openid
        # 直接刷进游戏聊天
        sender = display_sender(
            platform, event.get_sender_name(), event.get_sender_id()
        )
        platform_label = platform or "未知"

        for server_name, config in targets:
            if not self.message_bridge.should_relay(config, text):
                continue

            instance = self.server_manager.get(server_name)
            if instance is None or not instance.connected:
                logger.warning(
                    f"[{PLUGIN_NAME}][{server_name}] 服务器未连接，"
                    f"跳过该消息的转发: {text[:60]}"
                )
                continue

            # 文本部分（供回声抑制与格式占位符使用）
            content = self.message_bridge.strip_relay_prefix(config, text)
            if not content:
                continue

            message = content
            # 回复 Bot 转发的游戏消息时，被引用文本可反解出游戏玩家名，
            # 在游戏内显示 `@玩家名`（回声抑制仍以 content 为准，不含 @）
            mention = self._extract_reply_mention(event, config)
            if mention:
                message = f"@{mention} {message}"

            formatted = config.broadcast_format.format(
                # {platform} 先经平台名称映射（platform_names，如 aiocqhttp→QQ）；
                # 未配置或未命中时原样保留
                platform=config.platform_display_name(platform_label),
                sender=sender,
                message=message,
                # {display_name} 取显示名称（留空用默认值，默认 MC）；{server_name} 始终为原始 ID
                display_name=config.server_label,
                server_name=server_name,
            )
            sent = await instance.client.broadcast(formatted, config.broadcast_color)
            if not sent:
                logger.warning(
                    f"[{PLUGIN_NAME}][{server_name}] 群消息转发到游戏失败: "
                    f"[{config.platform_display_name(platform_label)}]{sender}: {message[:60]}"
                )
                continue
            # 记录以防止该消息从游戏回传时形成回声
            self.message_bridge.mark_forwarded(server_name, content)
            self.metrics.record_relay_to_mc(server_name)
            relayed = True
            # QQ → 游戏方向的转发同时写入互通终端，与游戏事件同流展示
            self.terminal_logs.append(
                server_name,
                "qq_chat",
                f"[{config.platform_display_name(platform_label)}]{sender}: {message}",
            )
            logger.info(
                f"[{PLUGIN_NAME}][{server_name}] 群消息 → 游戏: "
                f"[{config.platform_display_name(platform_label)}]{sender}: {message}"
            )
            # 转发成功后按 mark_option 给出回执（text 文本回复 / none 不提醒）
            await self.message_bridge.mark_relayed(event, config)

        return relayed
