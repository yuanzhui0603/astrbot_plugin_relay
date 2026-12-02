"""astrbot_plugin_relay —— 跨会话传话 + 审核 + 限流 + 记忆连通

功能概览
--------
1. /传话 私|群 <号码> <内容>   把一个会话的话，定向送到另一个私聊或群
2. 送达前检查：黑名单、群主开关、群成员身份、目标可达性
3. 内容先过一遍 LLM 审核（提示词可改），拦住炸群、辱骂、骚扰
4. 每人每天对同一目标：私聊 5 次 / 群聊 10 次（可改），每次回执剩余次数
5. 次数用完：私聊可选择直接告诉对方 QQ 号；群聊提示去群里说
6. 群主/管理员可关闭本群的「被传话」「传话出去」开关
7. /记忆绑定：把两个会话绑成一组，互相能看到最近的对话
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime

from astrbot import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_type import MessageType

PLUGIN_NAME = "astrbot_plugin_relay"

# data/plugins/astrbot_plugin_relay/main.py -> data/
_DATA_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "plugin_data",
)

DEFAULT_CONFIG = {
    # 审核
    "moderation_enabled": True,
    "moderation_provider_id": "",  # 留空 = 用当前默认模型
    "moderation_prompt": (
        "你是一个传话内容审核员。用户想把下面这句话通过机器人转告给另一个人或群。\n"
        "请判断这句话是否属于以下任一情况：\n"
        "1) 辱骂、人身攻击、歧视；\n"
        "2) 广告刷屏、拉人进群、诈骗、诱导转账；\n"
        "3) 色情、暴力、违法犯罪内容；\n"
        "4) 恶意骚扰（连续骚扰、恐吓、人肉、开盒）；\n"
        "5) 试图操纵机器人去轰炸别人（例如让对方疯狂发消息）。\n"
        "正常聊天、问候、约时间、转达事情都不算违规。\n"
        "只输出一行 JSON，不要解释：{\"allow\": true 或 false, \"reason\": \"简短原因\"}"
    ),
    # 额度
    "quota_private": 5,
    "quota_group": 10,
    # 次数用完后是否给出对方 QQ
    "give_qq_when_exhausted": True,
    # 最长传话字数
    "max_length": 300,
    # 是否允许自然语言触发（“去告诉主人 …”）
    "natural_trigger": False,
    # 自然语言触发的关键词
    "natural_keywords": ["去告诉主人", "告诉主人", "跟主人说", "转告主人"],
    # 传话前缀
    "relay_prefix": "【传话】",
    # 记忆连通保留条数
    "memory_keep": 40,
}

DEFAULT_STATE = {
    "counters": {},   # {"2026-12-02": {"123|private:456": 2}}
    "sessions": {},   # {umo: {"in": true, "out": true}}
    "blacklist": {"private": [], "group": []},
    "binds": {},      # {umo: "group:123"}
    "shared": {},     # {"group:123": [[ts, name, text], ...]}
}


class RelayPlugin(Star):
    """跨会话传话插件"""

    def __init__(self, context: Context, config=None):
        self.context = context
        base = _DATA_ROOT
        self.data_dir = os.path.join(base, PLUGIN_NAME)
        os.makedirs(self.data_dir, exist_ok=True)
        self.cfg_path = os.path.join(self.data_dir, "config.json")
        self.state_path = os.path.join(self.data_dir, "state.json")
        self.acfg = config if isinstance(config, dict) else getattr(self, "config", None)
        self.cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        # 旧版本写在插件目录里的 config.json 仍然兼容
        self.cfg.update(self._load_json(self.cfg_path, {}))
        # 后台可视化配置优先
        if isinstance(self.acfg, dict):
            for k in DEFAULT_CONFIG:
                if k in self.acfg and self.acfg[k] is not None:
                    self.cfg[k] = self.acfg[k]
        self.state = self._load_json(self.state_path, DEFAULT_STATE)
        for k, v in DEFAULT_CONFIG.items():
            self.cfg.setdefault(k, v)
        for k, v in DEFAULT_STATE.items():
            self.state.setdefault(k, v)

    # ------------------------------------------------------------------ 存储
    @staticmethod
    def _load_json(path: str, default: dict) -> dict:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[relay] 读取 {path} 失败: {e}")
        return json.loads(json.dumps(default))

    def _save_state(self) -> None:
        try:
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[relay] 保存状态失败: {e}")

    def _save_cfg(self) -> None:
        # 同步到 AstrBot 后台配置（WebUI 可见）
        if isinstance(self.acfg, dict):
            try:
                for k, v in self.cfg.items():
                    self.acfg[k] = v
                save = getattr(self.acfg, "save_config", None)
                if callable(save):
                    save()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[relay] 写回后台配置失败: {e}")
        try:
            with open(self.cfg_path, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[relay] 保存配置失败: {e}")

    # ------------------------------------------------------------------ 工具
    @staticmethod
    def _today() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    @staticmethod
    def _umo_parts(umo: str):
        parts = str(umo).split(":")
        if len(parts) >= 3:
            return parts[0], parts[1], ":".join(parts[2:])
        return "aiocqhttp", "FriendMessage", ""

    def _target_umo(self, event: AstrMessageEvent, ttype: str, tid: str) -> str:
        prefix = self._umo_parts(event.unified_msg_origin)[0]
        mtype = "GroupMessage" if ttype == "group" else "FriendMessage"
        return f"{prefix}:{mtype}:{tid}"

    @staticmethod
    def _args(event: AstrMessageEvent) -> list[str]:
        text = (event.message_str or "").strip()
        if not text:
            return []
        parts = text.replace("\u3000", " ").split()
        return parts[1:] if len(parts) > 1 else []

    @staticmethod
    def _norm_type(raw: str) -> str | None:
        raw = raw.strip().lower()
        if raw in ("私", "私聊", "private", "p", "好友"):
            return "private"
        if raw in ("群", "群聊", "group", "g"):
            return "group"
        return None

    def _quota_key(self, sender: str, ttype: str, tid: str) -> str:
        return f"{sender}|{ttype}:{tid}"

    def _get_count(self, key: str) -> int:
        return int(self.state["counters"].get(self._today(), {}).get(key, 0))

    def _inc_count(self, key: str) -> int:
        day = self._today()
        self.state["counters"].setdefault(day, {})
        self.state["counters"][day][key] = self._get_count(key) + 1
        # 清理旧数据（只保留今天）
        for old in list(self.state["counters"].keys()):
            if old != day:
                self.state["counters"].pop(old, None)
        self._save_state()
        return self.state["counters"][day][key]

    def _session_flag(self, umo: str, direction: str) -> bool:
        conf = self.state["sessions"].get(umo) or {}
        return bool(conf.get(direction, True))

    async def _is_group_member(self, event: AstrMessageEvent, gid: str, uid: str) -> bool:
        bot = getattr(event, "bot", None)
        if bot is None:
            return True
        try:
            await bot.call_action(
                "get_group_member_info", group_id=int(gid), user_id=int(uid), no_cache=True
            )
            return True
        except Exception as e:  # noqa: BLE001
            logger.info(f"[relay] 群成员校验失败 {gid}/{uid}: {e}")
            return False

    async def _target_exists(self, event: AstrMessageEvent, ttype: str, tid: str) -> tuple[bool, str]:
        bot = getattr(event, "bot", None)
        if bot is None:
            return True, ""
        try:
            if ttype == "group":
                await bot.call_action("get_group_info", group_id=int(tid))
            else:
                await bot.call_action("get_stranger_info", user_id=int(tid))
            return True, ""
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            logger.info(f"[relay] 目标不可达 {ttype}:{tid} -> {msg}")
            if ttype == "group":
                return False, "群不存在或机器人不在该群"
            if "not friend" in msg.lower() or "好友" in msg:
                return False, "对方设置了陌生人限制或未添加好友"
            return False, "账号设置或账号异常"

    async def _source_label(self, event: AstrMessageEvent, src_is_group: bool, src_gid: str) -> str:
        """生成“谁、从哪里”的说明"""
        if not src_is_group:
            return "私聊"
        name = ""
        bot = getattr(event, "bot", None)
        if bot is not None and src_gid:
            try:
                info = await bot.call_action("get_group_info", group_id=int(src_gid))
                name = str(info.get("group_name") or "")
            except Exception:  # noqa: BLE001
                name = ""
        return f"群「{name}」({src_gid})" if name else f"群 {src_gid}"

    async def _moderate(self, event: AstrMessageEvent, content: str) -> tuple[bool, str]:
        if not self.cfg.get("moderation_enabled", True):
            return True, ""
        prov = None
        pid = (self.cfg.get("moderation_provider_id") or "").strip()
        try:
            if pid:
                prov = self.context.get_provider_by_id(pid)
            if prov is None:
                prov = self.context.get_using_provider()
        except Exception:  # noqa: BLE001
            prov = None
        if prov is None:
            logger.warning("[relay] 无可用模型，跳过内容审核")
            return True, ""
        try:
            resp = await prov.text_chat(
                prompt=content,
                system_prompt=self.cfg["moderation_prompt"],
            )
            raw = (resp.completion_text or "").strip()
            data = self._extract_json(raw)
            if data is None:
                low = raw.lower()
                allow = not any(k in low for k in ("false", "禁止", "违规", "不允许", "拦截"))
                return allow, raw[:40]
            allow = bool(data.get("allow", True))
            return allow, str(data.get("reason", ""))[:60]
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[relay] 审核调用失败，放行: {e}")
            return True, ""

    @staticmethod
    def _extract_json(text: str):
        begin = text.find("{")
        end = text.rfind("}")
        if begin < 0 or end <= begin:
            return None
        try:
            return json.loads(text[begin : end + 1])
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ 传话
    @filter.command("传话")
    async def relay(self, event: AstrMessageEvent):
        """跨会话传话：/传话 私|群 <号码> <内容>"""
        args = self._args(event)
        if not args or args[0] in ("帮助", "help", "?"):
            yield event.plain_result(self._help_text())
            return

        ttype = self._norm_type(args[0])
        if ttype is None or len(args) < 3:
            yield event.plain_result("格式：/传话 私|群 <号码> <内容>\n例：/传话 群 123456789 该开会了")
            return

        tid = args[1]
        if not tid.isdigit():
            if tid.startswith("群") and tid[1:].isdigit():
                ttype, tid = "group", tid[1:]
            else:
                yield event.plain_result("目标号码必须是纯数字 QQ 号或群号")
                return
        content = " ".join(args[2:]).strip()
        ok, msg = await self._do_relay(event, ttype, tid, content)
        yield event.plain_result(msg)

    async def _do_relay(
        self, event: AstrMessageEvent, ttype: str, tid: str, content: str
    ) -> tuple[bool, str]:
        sender = str(event.get_sender_id())
        sender_name = str(event.get_sender_name() or sender)
        src_is_group = event.get_message_type() == MessageType.GROUP_MESSAGE
        src_gid = str(event.get_group_id() or "")

        if not content:
            return False, "传话内容不能为空"
        if len(content) > int(self.cfg["max_length"]):
            return False, f"内容太长（限 {self.cfg['max_length']} 字）"

        target_umo = self._target_umo(event, ttype, tid)
        # 不能传给自己所在会话
        if target_umo == event.unified_msg_origin:
            return False, "目标就是当前会话，不用传话。"

        # 1. 目标黑名单
        bl = self.state["blacklist"].get(ttype, [])
        if tid in [str(x) for x in bl]:
            return False, "该目标在管理员黑名单里，无法传话。"

        # 2. 目标会话是否允许被传话（群主/管理员设置）
        if not self._session_flag(target_umo, "in"):
            return False, "对方已关闭「接收传话」功能。"

        # 3. 来源会话是否允许向外传话
        if not self._session_flag(event.unified_msg_origin, "out"):
            return False, "当前会话已关闭「向外传话」功能。"

        # 4. 群目标：发送者必须真的在那个群里（按 QQ 号校验）
        if ttype == "group":
            if not sender.isdigit():
                return False, "无法识别你的 QQ 号，不能向群传话。"
            if not await self._is_group_member(event, tid, sender):
                return False, "你不在目标群里，不能往那个群传话。"

        # 5. 目标可达性
        exists, reason = await self._target_exists(event, ttype, tid)
        if not exists:
            return False, f"传话失败：{reason}"

        # 6. 额度
        key = self._quota_key(sender, ttype, tid)
        used = self._get_count(key)
        limit = int(self.cfg["quota_group"] if ttype == "group" else self.cfg["quota_private"])
        if used >= limit:
            if ttype == "private":
                if self.cfg.get("give_qq_when_exhausted", True):
                    return False, (
                        f"今天给 TA 的私信传话次数用完了（{limit}/{limit}）。\n"
                        f"TA 的 QQ：{tid}\n你可以直接加 TA 聊。"
                    )
                return False, f"今天给 TA 的私信传话次数用完了（{limit}/{limit}），明天再来吧。"
            return False, (
                f"今天往这个群传话的次数用完了（{limit}/{limit}）。\n"
                f"群号：{tid}\n你可以自己进群说。"
            )

        # 7. 内容审核
        allow, why = await self._moderate(event, content)
        if not allow:
            logger.info(f"[relay] 拦截 {sender}->{ttype}:{tid}: {why}")
            return False, f"这条传话被判定为不当内容，已拦截。原因：{why or '不符合规范'}"

        # 8. 发送
        prefix = self.cfg.get("relay_prefix", "【传话】")
        src_label = await self._source_label(event, src_is_group, src_gid)
        body = (
            f"{prefix}传话人：{sender_name}（{sender}）\n"
            f"来源：{src_label}\n"
            f"————内容————\n{content}"
        )
        try:
            sent = await self.context.send_message(
                target_umo, MessageChain([Plain(body)])
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"[relay] 发送失败 {target_umo}: {e}")
            return False, "传话失败：账号设置或账号异常"

        if sent is False:
            return False, "传话失败：账号设置或账号异常"

        # 9. 计数 + 回执
        now_used = self._inc_count(key)
        remain = max(0, limit - now_used)
        label = f"群 {tid}" if ttype == "group" else f"{tid}"
        return True, f"✅ 已传话给 {label}。今天剩余次数：{remain}/{limit}"

    # ------------------------------------------------------------------ 管理命令
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("传话额度")
    async def set_quota(self, event: AstrMessageEvent):
        """/传话额度 私 5 群 10"""
        args = self._args(event)
        if not args:
            yield event.plain_result(
                f"当前额度：私聊 {self.cfg['quota_private']} 次/天，群聊 {self.cfg['quota_group']} 次/天\n"
                "修改：/传话额度 私 5 群 10"
            )
            return
        i = 0
        changed = []
        while i + 1 < len(args):
            t = self._norm_type(args[i])
            if t and args[i + 1].isdigit():
                n = int(args[i + 1])
                if t == "private":
                    self.cfg["quota_private"] = n
                else:
                    self.cfg["quota_group"] = n
                changed.append(f"{'私聊' if t == 'private' else '群聊'}={n}")
                i += 2
            else:
                i += 1
        if changed:
            self._save_cfg()
            yield event.plain_result("已更新额度：" + "，".join(changed))
        else:
            yield event.plain_result("没看懂，格式：/传话额度 私 5 群 10")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("传话开关")
    async def toggle_give_qq(self, event: AstrMessageEvent):
        """/传话开关 给号 开|关"""
        args = self._args(event)
        if not args:
            yield event.plain_result(
                f"次数用完后是否给出对方QQ：{'开' if self.cfg['give_qq_when_exhausted'] else '关'}\n"
                "修改：/传话开关 给号 开"
            )
            return
        val = args[-1].lower()
        on = val in ("开", "on", "true", "1", "是")
        off = val in ("关", "off", "false", "0", "否")
        if not (on or off):
            yield event.plain_result("最后一位请写 开 或 关")
            return
        self.cfg["give_qq_when_exhausted"] = on
        self._save_cfg()
        yield event.plain_result("已设置：次数用完后" + ("会给出对方QQ号" if on else "不再给出对方QQ号"))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("传话黑名单")
    async def blacklist_cmd(self, event: AstrMessageEvent):
        """/传话黑名单 添加|删除 私|群 <号>  /传话黑名单 查看"""
        args = self._args(event)
        if not args or args[0] in ("查看", "list"):
            bl = self.state["blacklist"]
            yield event.plain_result(
                f"私聊黑名单：{', '.join(map(str, bl['private'])) or '（空）'}\n"
                f"群黑名单：{', '.join(map(str, bl['group'])) or '（空）'}"
            )
            return
        if len(args) < 3:
            yield event.plain_result("格式：/传话黑名单 添加|删除 私|群 <号码>")
            return
        action, ttype, tid = args[0], self._norm_type(args[1]), args[2]
        if ttype is None or not tid.isdigit():
            yield event.plain_result("格式：/传话黑名单 添加|删除 私|群 <号码>")
            return
        bl = self.state["blacklist"].setdefault(ttype, [])
        bl = [str(x) for x in bl]
        if action in ("添加", "add"):
            if tid not in bl:
                bl.append(tid)
        elif action in ("删除", "del", "remove"):
            bl = [x for x in bl if x != tid]
        else:
            yield event.plain_result("动作只能是 添加 或 删除")
            return
        self.state["blacklist"][ttype] = bl
        self._save_state()
        yield event.plain_result(f"已更新 {'私聊' if ttype == 'private' else '群'} 黑名单：{', '.join(bl) or '（空）'}")

    @filter.command("传话设置")
    async def session_toggle(self, event: AstrMessageEvent):
        """/传话设置 入 开|关  /传话设置 出 开|关（群主或管理员）"""
        args = self._args(event)
        umo = event.unified_msg_origin
        if not args:
            conf = self.state["sessions"].get(umo) or {}
            yield event.plain_result(
                f"本会话设置：\n接收传话：{'开' if conf.get('in', True) else '关'}\n"
                f"向外传话：{'开' if conf.get('out', True) else '关'}\n"
                "修改：/传话设置 入 关 或 /传话设置 出 关"
            )
            return
        if len(args) < 2:
            yield event.plain_result("格式：/传话设置 入|出 开|关")
            return
        direction = "in" if args[0] in ("入", "接收", "in") else ("out" if args[0] in ("出", "发送", "out") else None)
        val = args[1].lower()
        on = val in ("开", "on", "true", "1", "是")
        off = val in ("关", "off", "false", "0", "否")
        if direction is None or not (on or off):
            yield event.plain_result("格式：/传话设置 入|出 开|关")
            return
        # 群聊：群主、群管理员、机器人管理员都可以；私聊：只有机器人管理员
        if event.get_message_type() == MessageType.GROUP_MESSAGE:
            if not event.is_admin():
                if not await self._is_group_owner_or_admin(event):
                    yield event.plain_result("只有群主、群管理员或机器人管理员能改这个设置。")
                    return
        elif not event.is_admin():
            yield event.plain_result("只有机器人管理员能改私聊的设置。")
            return

        conf = self.state["sessions"].setdefault(umo, {})
        conf[direction] = on
        self._save_state()
        yield event.plain_result(
            f"已设置本会话{'接收传话' if direction == 'in' else '向外传话'}：{'开' if on else '关'}"
        )

    async def _is_group_owner_or_admin(self, event: AstrMessageEvent) -> bool:
        """群主(owner) 和 群管理员(admin) 都算"""
        bot = getattr(event, "bot", None)
        gid = event.get_group_id()
        uid = event.get_sender_id()
        if bot is None or gid is None or uid is None:
            logger.info("[relay] 无法获取 bot/群号/QQ号，拒绝权限判断")
            return False
        try:
            info = await bot.call_action(
                "get_group_member_info", group_id=int(gid), user_id=int(uid), no_cache=True
            )
            if isinstance(info, dict) and isinstance(info.get("data"), dict):
                info = info["data"]
            role = str((info or {}).get("role", "")).lower()
            logger.info(f"[relay] 群 {gid} 成员 {uid} 角色={role}")
            return role in ("owner", "admin")
        except Exception as e:  # noqa: BLE001
            logger.info(f"[relay] 查询群成员角色失败 {gid}/{uid}: {e}")
            return False

    # ------------------------------------------------------------------ 记忆连通
    @filter.command("记忆绑定")
    async def memory_bind(self, event: AstrMessageEvent):
        """/记忆绑定 私|群 <号码>  —— 把当前会话和另一个会话绑成一组"""
        args = self._args(event)
        if not args or len(args) < 2:
            yield event.plain_result("格式：/记忆绑定 私|群 <号码>\n例：/记忆绑定 群 123456789")
            return
        ttype, tid = self._norm_type(args[0]), args[1]
        if ttype is None or not tid.isdigit():
            yield event.plain_result("格式：/记忆绑定 私|群 <号码>")
            return
        if not event.is_admin():
            yield event.plain_result("只有管理员能绑定记忆会话。")
            return
        key = f"{ttype}:{tid}"
        src = event.unified_msg_origin
        dst = self._target_umo(event, ttype, tid)
        self.state["binds"][src] = key
        self.state["binds"][dst] = key
        self.state["shared"].setdefault(key, [])
        self._save_state()
        yield event.plain_result(f"已绑定记忆：当前会话 ↔ {'群' if ttype == 'group' else '私聊'} {tid}")

    @filter.command("记忆解绑")
    async def memory_unbind(self, event: AstrMessageEvent):
        """/记忆解绑"""
        removed = self.state["binds"].pop(event.unified_msg_origin, None)
        self._save_state()
        yield event.plain_result("已解绑。" if removed else "当前会话没有绑定记忆。")

    @filter.command("记忆查看")
    async def memory_view(self, event: AstrMessageEvent):
        """/记忆查看 —— 看绑定关系和最近的共享记录"""
        umo = event.unified_msg_origin
        key = self.state["binds"].get(umo)
        if not key:
            yield event.plain_result("当前会话没有绑定记忆。用 /记忆绑定 私|群 <号码> 绑定。")
            return
        logs = self.state["shared"].get(key, [])[-8:]
        lines = [f"记忆组：{key}", f"绑定会话数：{sum(1 for v in self.state['binds'].values() if v == key)}", ""]
        for ts, name, text in logs:
            t = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
            lines.append(f"[{t}] {name}: {text[:60]}")
        yield event.plain_result("\n".join(lines) if logs else "\n".join(lines + ["（暂无共享记录）"]))

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def record_memory_private(self, event: AstrMessageEvent):
        self._record(event)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def record_memory_group(self, event: AstrMessageEvent):
        self._record(event)

    def _record(self, event: AstrMessageEvent) -> None:
        """记录绑定会话的消息，供跨会话记忆使用"""
        umo = event.unified_msg_origin
        key = self.state["binds"].get(umo)
        if not key:
            return
        text = (event.message_str or "").strip()
        if not text:
            return
        bucket = self.state["shared"].setdefault(key, [])
        name = str(event.get_sender_name() or event.get_sender_id())
        bucket.append([int(time.time()), name, text[:200]])
        keep = int(self.cfg.get("memory_keep", 40))
        if len(bucket) > keep:
            del bucket[: len(bucket) - keep]
        self._save_state()

    @filter.on_llm_request()
    async def inject_memory(self, event: AstrMessageEvent, req):
        """把绑定会话最近的对话注入系统提示，实现记忆连通"""
        key = self.state["binds"].get(event.unified_msg_origin)
        if not key:
            return
        logs = self.state["shared"].get(key, [])[-int(self.cfg.get("memory_keep", 40)):]
        if not logs:
            return
        lines = []
        for ts, name, text in logs:
            t = datetime.fromtimestamp(ts).strftime("%H:%M")
            lines.append(f"[{t}] {name}: {text}")
        block = (
            "\n\n【跨会话共享记忆】以下是与你绑定的其他会话最近的对话，"
            "回答时可以自然参考，但不要机械复述：\n" + "\n".join(lines)
        )
        try:
            req.system_prompt = (req.system_prompt or "") + block
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 帮助
    def _help_text(self) -> str:
        return (
            "【传话插件】\n"
            "/传话 私|群 <号码> <内容>   定向传话\n"
            "/记忆绑定 私|群 <号码>      两个会话共享记忆\n"
            "/记忆解绑   /记忆查看\n"
            "/传话设置 入|出 开|关        群主/群管理员可关本群收/发传话\n"
            "管理员命令：\n"
            "/传话额度 私 5 群 10\n"
            "/传话开关 给号 开|关\n"
            "/传话黑名单 添加|删除 私|群 <号码>"
        )
