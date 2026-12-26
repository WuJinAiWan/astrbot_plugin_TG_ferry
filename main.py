"""Telegram UserBot 聊天转发插件。

把 telethon_userbot 平台收到的群聊 / 私聊消息，转发到 WebUI 里勾选的会话（UMO）。
"""
import asyncio
import enum
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

from .i18n import t  # noqa: F401  # 保留给后续多语言文案使用

SOURCE_PLATFORM_NAME = "telethon_userbot"
MAX_TEXT_LENGTH = 3000
class UnreadState(enum.Enum):
    """消息的未读状态。"""

    UNREAD = "unread"
    READ = "read"
    UNKNOWN = "unknown"


class MyPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._pending_tasks: set[asyncio.Task] = set()

    def _target_umos(self) -> list[str]:
        """读取在 WebUI 中勾选的转发目标会话（UMO 列表）。"""
        raw = self.config.get("sessions") or []
        return [str(item).strip() for item in raw if str(item).strip()]

    def _channel_enabled(self, channel: str) -> bool:
        """channels 配置项控制转发哪些会话类型：`private` / `group`。"""
        return channel in (self.config.get("channels") or [])

    def _forward_self(self) -> bool:
        """forwardSelf 配置项：是否转发本账号自己发出的消息。"""
        return bool(self.config.get("forwardSelf", True))

    def _unread_check_delay(self) -> float:
        """未读判定延迟（秒）。<= 0 表示关闭未读判断，总是转发。"""
        try:
            delay = float(self.config.get("unread_check_delay") or 0.0)
        except (TypeError, ValueError):
            logger.warning(
                "[TG_ferry] unread_check_delay 配置值非法，按 3.0 秒处理"
            )
            return 3.0
        return max(delay, 0.0)

    def _forward_when_unknown(self) -> bool:
        """查不到已读状态时是否仍然转发。"""
        return bool(self.config.get("forward_when_unread_unknown", False))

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

    @staticmethod
    def _coerce_int(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _peer_key(peer: Any) -> tuple[str, int] | None:
        """把 Peer 归一化成 (类型名, id)，用于匹配 dialog.peer。"""
        if peer is None:
            return None
        for field in ("user_id", "chat_id", "channel_id"):
            peer_id = getattr(peer, field, None)
            if peer_id is not None:
                key = MyPlugin._coerce_int(peer_id)
                if key is not None:
                    return (field, key)
        return None

    async def _check_unread(self, client: Any, peer: Any, message_id: int) -> UnreadState:
        """查询消息是否仍未被本账号读过。"""
        if client is None or peer is None:
            return UnreadState.UNKNOWN

        try:
            from telethon.tl.functions.messages import GetPeerDialogsRequest
        except Exception:
            logger.warning(
                "[TG_ferry] 未能导入 telethon，无法判断未读状态（请确认已安装 telethon）"
            )
            return UnreadState.UNKNOWN

        try:
            result = await client(GetPeerDialogsRequest(peers=[peer]))
        except Exception as exc:
            logger.warning(f"[TG_ferry] 查询会话已读状态失败: {exc}")
            return UnreadState.UNKNOWN

        dialogs = getattr(result, "dialogs", None) or []
        if not dialogs:
            logger.warning("[TG_ferry] 查询已读状态未返回会话数据，按未知处理")
            return UnreadState.UNKNOWN

        wanted = self._peer_key(peer)
        dialog = None
        for candidate in dialogs:
            if wanted is not None and self._peer_key(
                getattr(candidate, "peer", None)
            ) == wanted:
                dialog = candidate
                break
        if dialog is None:
            # 只请求了一个 peer，正常情况下 dialogs 只有一项
            dialog = dialogs[0] if len(dialogs) == 1 else None
        if dialog is None:
            logger.warning("[TG_ferry] 未能从返回结果中定位到目标会话，按未知处理")
            return UnreadState.UNKNOWN

        read_inbox_max_id = self._coerce_int(
            getattr(dialog, "read_inbox_max_id", None)
        )
        if read_inbox_max_id is None:
            logger.warning("[TG_ferry] 会话已读游标缺失，按未知处理")
            return UnreadState.UNKNOWN

        if message_id > read_inbox_max_id:
            return UnreadState.UNREAD
        return UnreadState.READ

    async def _send_to_targets(
        self, text: str, targets: list[str], source_umo: str
    ) -> int:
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
                logger.warning(
                    f"[TG_ferry] 未找到 {umo} 对应的平台实例，转发失败"
                )
        if sent:
            logger.info(f"[TG_ferry] 已转发到 {sent} 个会话 <- {source_umo}")
        return sent

    async def _delayed_forward(self,*,delay: float,client: Any,peer: Any,message_id: int | None,text: str,targets: list[str],source_umo: str,) -> None:
        """延迟后判定未读，仍未读才转发。"""
        try:
            if delay > 0:
                await asyncio.sleep(delay)

            if message_id is None:
                state = UnreadState.UNKNOWN
            else:
                state = await self._check_unread(client, peer, message_id)

            if state is UnreadState.READ:
                logger.info(
                    f"[TG_ferry] 消息已被读过，跳过转发 <- {source_umo} "
                    f"(msg_id={message_id})"
                )
                return
            if state is UnreadState.UNKNOWN and not self._forward_when_unknown():
                logger.warning(
                    f"[TG_ferry] 未读状态未知且未开启 forward_when_unread_unknown，"
                    f"跳过转发 <- {source_umo} (msg_id={message_id})"
                )
                return

            await self._send_to_targets(text, targets, source_umo)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"[TG_ferry] 延迟转发任务异常 <- {source_umo}")

    async def _handle(self, event: AstrMessageEvent, *, is_group: bool) -> None:
        if event.get_platform_name() != SOURCE_PLATFORM_NAME:
            return
        if not self._channel_enabled("group" if is_group else "private"):
            return

        raw_message = getattr(event.message_obj, "raw_message", None)
        # 本账号发出的消息（UserBot 出站事件）用 raw.out 判断才可靠：
        # 适配器把 self_id 写成 username 而 sender.user_id 是数字 id，二者不可比。
        is_outgoing = bool(getattr(raw_message, "out", False))
        if is_outgoing and not self._forward_self():
            return

        text = self._format_forward_text(event, is_group)
        if not text:
            return

        source_umo = event.unified_msg_origin
        # 不回发给来源会话，避免“自己转发给自己”
        targets = [umo for umo in self._target_umos() if umo != source_umo]
        if not targets:
            return

        delay = self._unread_check_delay()
        # 自己发出的消息没有“未读入站”的概念，delay=0 也直接转发
        if is_outgoing or delay <= 0:
            await self._send_to_targets(text, targets, source_umo)
            return
        # 快照全部所需数据后再延迟，避免事件对象被回收后取不到
        peer = getattr(raw_message, "peer_id", None) or getattr(event, "peer", None)
        message_id = self._coerce_int(getattr(raw_message, "id", None))
        client = getattr(event, "client", None)

        task = asyncio.create_task(
            self._delayed_forward(
                delay=delay,
                client=client,
                peer=peer,
                message_id=message_id,
                text=text,
                targets=targets,
                source_umo=source_umo,
            )
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def group_message(self, event: AstrMessageEvent):
        await self._handle(event, is_group=True)

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def private_message(self, event: AstrMessageEvent):
        await self._handle(event, is_group=False)

    async def terminate(self):
        """卸载插件时取消尚未执行完的延迟转发任务。"""
        tasks = list(self._pending_tasks)
        self._pending_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            logger.info(f"[TG_ferry] 已取消 {len(tasks)} 个未完成的转发任务")
