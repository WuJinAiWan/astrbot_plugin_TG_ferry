"""Telegram UserBot 聊天转发插件。

把 telethon_userbot 平台收到的群聊 / 私聊消息，转发到 WebUI 里勾选的会话（UMO）。
"""

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

from .i18n import t  # noqa: F401  # 保留给后续多语言文案使用

SOURCE_PLATFORM_NAME = "telethon_userbot"

MAX_TEXT_LENGTH = 3000


class MyPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

    # ---------------- 配置读取 ----------------

    def _target_umos(self) -> list[str]:
        """读取在 WebUI 中勾选的转发目标会话（UMO 列表）。

        值来源于 `_conf_schema.json` 的 `sessions` 字段，形如
        `platform_id:MessageType:session_id`，可直接传给 context.send_message。
        """
        raw = self.config.get("sessions") or []
        return [str(item).strip() for item in raw if str(item).strip()]

    def _channel_enabled(self, channel: str) -> bool:
        """channels 配置项控制转发哪些会话类型：`private` / `group`。"""
        return channel in (self.config.get("channels") or [])

    # ---------------- 内容组装 ----------------

    @staticmethod
    def _format_forward_text(event: AstrMessageEvent, is_group: bool) -> str:
        """把事件拼成一条带来源信息的文本。

        用 get_message_outline() 而不是 get_message_str()，这样图片等非文本
        消息会以 [图片] 之类的占位符保留下来；空消息返回空字符串。
        """
        content = (event.get_message_outline() or "").strip()
        if not content:
            return ""

        sender = event.get_sender_name() or event.get_sender_id() or "未知用户"
        if is_group:
            group = getattr(event.message_obj, "group", None)
            group_label = (
                getattr(group, "group_name", None)
                or event.get_group_id()
                or "未知群组"
            )
            header = f"[群聊][{group_label}] {sender}: "
        else:
            header = f"[私聊] {sender}: "

        text = header + content
        if len(text) > MAX_TEXT_LENGTH:
            text = text[:MAX_TEXT_LENGTH] + "…(内容过长已截断)"
        return text

    # ---------------- 转发 ----------------

    async def _forward(self, event: AstrMessageEvent, *, is_group: bool) -> None:
        if event.get_platform_name() != SOURCE_PLATFORM_NAME:
            return
        if not self._channel_enabled("group" if is_group else "private"):
            return

        # UserBot 会收到自己发出的消息，这里直接跳过，避免转发回环
        self_id = event.get_self_id()
        if self_id and event.get_sender_id() == self_id:
            return

        text = self._format_forward_text(event, is_group)
        if not text:
            return

        source_umo = event.unified_msg_origin
        # 不回发给来源会话，避免“自己转发给自己”
        targets = [umo for umo in self._target_umos() if umo != source_umo]
        if not targets:
            return

        sent = 0
        for umo in targets:
            try:
                ok = await self.context.send_message(
                    umo,
                    MessageChain().message(text),
                )
            except Exception as exc:  # UMO 格式不合法 / 平台发送异常
                logger.warning(f"[TG_ferry] 转发到 {umo} 失败: {exc}")
                continue
            if ok:
                sent += 1
            else:
                logger.warning(f"[TG_ferry] 未找到 {umo} 对应的平台实例，转发失败")

        if sent:
            logger.info(f"[TG_ferry] 已转发到 {sent} 个会话 <- {source_umo}")

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def group_message(self, event: AstrMessageEvent):
        await self._forward(event, is_group=True)

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def private_message(self, event: AstrMessageEvent):
        await self._forward(event, is_group=False)

    async def terminate(self):
        """Run optional cleanup when AstrBot unloads or disables this plugin."""
