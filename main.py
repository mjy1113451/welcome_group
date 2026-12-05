from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star, register
from astrbot.api import logger
from astrbot.api.message_components import At, Plain
import inspect
import json
import os
import re
import time
import traceback
from datetime import datetime
from pathlib import Path

@register("welcome_group", "User", "QQ群新人入群自动欢迎插件", "1.0.5", "https://github.com/mjy1113451/welcome_group")
class WelcomePlugin(Star):
    # AstrBot 插件配置界面（_conf_schema.json）中的全局配置项及其默认值
    _ASTRBOT_CONFIG_DEFAULTS = {
        "global_enabled": False,
        "global_welcome_message": "欢迎 {at} 加入本群！当前时间：{time}",
        "global_leave_message": "{user_id} 离开了本群。",
        "global_kick_message": "{user_id} 被移出了本群。",
        "llm_enabled": False,
        "llm_provider_id": "",
    }

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        try:
            from astrbot.api.star import StarTools
            self.data_dir = StarTools.get_data_dir() / "welcome_group"
        except ImportError:
            self.data_dir = Path(os.getcwd()) / "data" / "welcome_group"

        if not self.data_dir.exists():
            self.data_dir.mkdir(parents=True, exist_ok=True)

        self.config_path = self.data_dir / "config.json"
        # AstrBot 注入的插件配置（旧版本不传时为 None）
        self.astrbot_config = config if isinstance(config, dict) else None
        self.config = self.load_config()
        self._apply_astrbot_config()

    def _apply_astrbot_config(self):
        """合并 AstrBot 插件配置界面中的全局配置。

        旧版 __init__ 只接收 context，AstrBot 传入 config 时触发 TypeError 后配置被丢弃，
        导致在插件配置界面开启全局模式后实际不生效、bot 不发欢迎语。
        仅当界面值偏离默认值（即用户显式修改过）时才覆盖本地配置，
        避免界面默认值把通过命令开启的群/全局配置覆盖掉。
        """
        if not self.astrbot_config:
            return
        for key, default in self._ASTRBOT_CONFIG_DEFAULTS.items():
            if key in self.astrbot_config and self.astrbot_config[key] != default:
                self.config[key] = self.astrbot_config[key]

    def _get_default_config(self):
        return {
            "default_message": "欢迎 {at} 加入本群！当前时间：{time}",
            "default_leave_message": "{user_id} 离开了本群。",
            "default_kick_message": "{user_id} 被移出了本群。",
            "global_enabled": False,
            "global_welcome_message": "欢迎 {at} 加入本群！当前时间：{time}",
            "global_leave_message": "{user_id} 离开了本群。",
            "global_kick_message": "{user_id} 被移出了本群。",
            "groups": {},
            "llm_enabled": False,
            "llm_provider_id": ""
        }

    def load_config(self):
        default_config = self._get_default_config()
        if self.config_path.exists():
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                # 兼容旧版配置文件：补充缺失的默认字段
                for key, value in default_config.items():
                    if key not in saved:
                        saved[key] = value
                return saved
            except Exception as e:
                logger.error(f"加载配置文件失败: {e}")
                return default_config
        return default_config

    def save_config(self):
        # 同步全局配置到 AstrBot 插件配置，保证命令修改与配置界面一致且可持久化
        if self.astrbot_config is not None:
            for key in self._ASTRBOT_CONFIG_DEFAULTS:
                if key in self.astrbot_config:
                    self.astrbot_config[key] = self.config.get(key, self.astrbot_config[key])
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=4, ensure_ascii=False)
        except Exception as e:
            logger.error(f"保存配置文件失败: {e}")
        if self.astrbot_config is not None:
            saver = getattr(self.astrbot_config, "save_config", None)
            if callable(saver):
                try:
                    saver()
                except Exception as e:
                    logger.error(f"同步 AstrBot 插件配置失败: {e}")

    # ==================== LLM 消息生成 ====================

    async def _generate_message_with_llm(self, event: AstrMessageEvent, prompt: str) -> str | None:
        """使用 LLM 生成消息文案"""
        try:
            provider_id = self.config.get("llm_provider_id", "")
            if not provider_id:
                # 尝试获取当前聊天的 provider
                umo = event.unified_msg_origin
                provider_id = await self.context.get_current_chat_provider_id(umo=umo)

            if not provider_id:
                logger.warning("WelcomePlugin: 未配置 LLM provider")
                return None

            llm_resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                system_prompt="你是一个QQ群管理助手，请根据用户的要求生成合适的群消息文案。回复要简洁、自然、友好。只返回文案内容，不要添加任何其他解释。"
            )

            if llm_resp and llm_resp.completion_text:
                return llm_resp.completion_text.strip()
            return None
        except Exception as e:
            logger.error(f"WelcomePlugin: LLM 生成失败: {e}")
            return None

    async def _get_message_template(self, event: AstrMessageEvent, message_type: str, fallback: str) -> str:
        """获取消息模板，优先使用 LLM 生成（如果启用）"""
        if self.config.get("llm_enabled", False):
            prompts = {
                "welcome": "请为QQ群生成一条简短的入群欢迎消息，要求友好、热情。只返回消息内容。",
                "leave": "请为QQ群生成一条简短的退群通知消息，要求礼貌、温和。只返回消息内容。",
                "kick": "请为QQ群生成一条简短的被踢通知消息，要求正式、简洁。只返回消息内容。"
            }
            prompt = prompts.get(message_type, "")
            if prompt:
                generated = await self._generate_message_with_llm(event, prompt)
                if generated:
                    return generated
        return fallback

    # ==================== 入群欢迎 ====================

    def _resolve_welcome(self, group_id: str) -> tuple:
        """解析欢迎语模板和是否启用。
        返回 (template, enabled, source) 三元组：
        - source 为 "group" / "global" / "disabled"
        """
        group_config = self.config["groups"].get(group_id)
        # 1. 群级配置优先
        if group_config:
            if group_config.get("enabled", False):
                template = group_config.get("message") or self.config.get(
                    "global_welcome_message", self.config["default_message"]
                )
                return template, True, "group"
        # 2. 全局配置
        if self.config.get("global_enabled", False):
            template = self.config.get(
                "global_welcome_message", self.config["default_message"]
            )
            return template, True, "global"
        return "", False, "disabled"

    def _resolve_leave(self, group_id: str) -> tuple:
        """解析退群模板。返回 (template, enabled, source)"""
        group_config = self.config["groups"].get(group_id)
        if group_config:
            if group_config.get("leave_enabled", False):
                template = group_config.get("leave_message") or self.config.get(
                    "global_leave_message", self.config["default_leave_message"]
                )
                return template, True, "group"
        if self.config.get("global_enabled", False):
            template = self.config.get(
                "global_leave_message", self.config["default_leave_message"]
            )
            return template, True, "global"
        return "", False, "disabled"

    def _resolve_kick(self, group_id: str) -> tuple:
        """解析被踢模板。返回 (template, enabled, source)"""
        group_config = self.config["groups"].get(group_id)
        if group_config:
            if group_config.get("kick_enabled", False):
                template = group_config.get("kick_message") or self.config.get(
                    "global_kick_message", self.config["default_kick_message"]
                )
                return template, True, "group"
        if self.config.get("global_enabled", False):
            template = self.config.get(
                "global_kick_message", self.config["default_kick_message"]
            )
            return template, True, "global"
        return "", False, "disabled"

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_group_increase(self, event: AstrMessageEvent):
        """处理新人入群事件"""
        try:
            raw = self._get_raw_message(event)
            if raw is None:
                return

            # 获取 post_type，兼容 dict 和 Event 对象
            post_type = self._get_dict_value(raw, "post_type")
            notice_type = self._get_dict_value(raw, "notice_type")

            if post_type != "notice" or notice_type != "group_increase":
                return

            group_id = str(self._get_dict_value(raw, "group_id", ""))
            user_id = self._get_dict_value(raw, "user_id")
            self_id = self._get_dict_value(raw, "self_id")

            if str(user_id) == str(self_id):
                return

            welcome_template, enabled, source = self._resolve_welcome(group_id)
            if not enabled:
                return

            time_str = self._parse_time(raw)

            # 尝试使用 LLM 生成消息
            llm_message = None
            if self.config.get("llm_enabled", False):
                llm_message = await self._generate_message_with_llm(
                    event,
                    f"请为新成员 {user_id} 生成一条简短的入群欢迎消息，要求友好、热情。只返回消息内容。"
                )

            # 使用 LLM 生成的消息或模板
            processed = self._render_template(llm_message or welcome_template, user_id, time_str)

            onebot = self._is_onebot_platform(event, group_id)
            message_list = self._build_onebot_message(processed, user_id, allow_at=onebot)

            logger.info(f"WelcomePlugin: 准备发送入群欢迎 -> 群 {group_id} 用户 {user_id} (来源: {source}, OneBot: {onebot})")

            await self._send_group_msg(event, group_id, message_list)

        except Exception as e:
            logger.error(f"WelcomePlugin: 处理入群事件失败: {e}")

    # ==================== 退群 / 被踢 ====================

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_group_decrease(self, event: AstrMessageEvent):
        """处理退群 / 被踢出群事件"""
        try:
            raw = self._get_raw_message(event)
            if raw is None:
                return

            # 获取 post_type，兼容 dict 和 Event 对象
            post_type = self._get_dict_value(raw, "post_type")
            notice_type = self._get_dict_value(raw, "notice_type")

            if post_type != "notice" or notice_type != "group_decrease":
                return

            sub_type = self._get_dict_value(raw, "sub_type", "")

            # 机器人自己被踢，无法发消息，仅记录日志
            if sub_type == "kick_me":
                logger.info(f"WelcomePlugin: 机器人被踢出群 {self._get_dict_value(raw, 'group_id')}，操作者: {self._get_dict_value(raw, 'operator_id')}")
                return

            group_id = str(self._get_dict_value(raw, "group_id", ""))
            user_id = self._get_dict_value(raw, "user_id")

            if sub_type == "leave":
                template, enabled, source = self._resolve_leave(group_id)
                if not enabled:
                    return
                log_label = "退群"
            elif sub_type == "kick":
                template, enabled, source = self._resolve_kick(group_id)
                if not enabled:
                    return
                log_label = "被踢"
            else:
                return

            time_str = self._parse_time(raw)

            # 尝试使用 LLM 生成消息
            llm_message = None
            if self.config.get("llm_enabled", False):
                llm_message = await self._generate_message_with_llm(
                    event,
                    f"请为用户 {user_id} 生成一条简短的{log_label}通知消息，要求礼貌。只返回消息内容。"
                )

            # 使用 LLM 生成的消息或模板
            processed = self._render_template(llm_message or template, user_id, time_str)

            onebot = self._is_onebot_platform(event, group_id)
            message_list = self._build_onebot_message(processed, user_id, allow_at=onebot)

            logger.info(f"WelcomePlugin: 准备发送{log_label}通知 -> 群 {group_id} 用户 {user_id} (来源: {source}, OneBot: {onebot})")

            await self._send_group_msg(event, group_id, message_list)

        except Exception as e:
            logger.error(f"WelcomePlugin: 处理退群/被踢事件失败: {e}")

    # ==================== 指令入口 ====================

    @filter.command_group("welcome")
    def welcome_group_cmd(self):
        """群欢迎/退群/踢人通知插件管理"""
        pass

    # ---- 入群欢迎指令 ----

    @welcome_group_cmd.command("set", "设置当前群欢迎语")
    async def set_welcome(self, event: AstrMessageEvent, message: str = ""):
        """设置入群欢迎语。例如: /welcome set 欢迎 {at} 加入本群！"""
        if not event.message_obj.group_id:
            yield event.plain_result("请在群聊中使用此指令。")
            return

        group_id = str(event.message_obj.group_id)
        group_config = self._ensure_group(group_id)

        if message.strip():
            group_config["enabled"] = True
            group_config["message"] = message.strip()
            self.save_config()
            yield event.plain_result(f"已设置本群入群欢迎语为：\n{message}")
        else:
            group_config["enabled"] = False
            group_config["message"] = ""
            self.save_config()
            yield event.plain_result("已重置为全局默认欢迎语")

    @welcome_group_cmd.command("on")
    async def enable_welcome(self, event: AstrMessageEvent):
        """开启当前群的入群欢迎功能"""
        group_id = event.message_obj.group_id
        if not group_id:
            yield event.plain_result("请在群聊中使用此指令。")
            return

        self._ensure_group(group_id)
        self.config["groups"][group_id]["enabled"] = True
        self.save_config()
        yield event.plain_result("本群入群欢迎功能已开启。")

    @welcome_group_cmd.command("off")
    async def disable_welcome(self, event: AstrMessageEvent):
        """关闭当前群的入群欢迎功能"""
        group_id = event.message_obj.group_id
        if not group_id:
            yield event.plain_result("请在群聊中使用此指令。")
            return

        if group_id in self.config["groups"]:
            self.config["groups"][group_id]["enabled"] = False
            self.save_config()
        yield event.plain_result("本群入群欢迎功能已关闭。")

    @welcome_group_cmd.command("test", "测试入群欢迎提示")
    async def test_welcome(self, event: AstrMessageEvent):
        """测试发送当前群的入群欢迎语"""
        async for result in self._run_test(
            event,
            template_field="message",
            default_key="default_message",
            log_label="欢迎",
            llm_prompt="入群欢迎",
            llm_tone="友好、热情",
            resolver=self._resolve_welcome,
        ):
            yield result

    # ---- 退群通知指令 ----

    @welcome_group_cmd.command("leave", "设置退群提示")
    async def set_leave(self, event: AstrMessageEvent, message: str = ""):
        """设置退群提示语。例如: /welcome leave {user_id} 离开了本群"""
        if not event.message_obj.group_id:
            yield event.plain_result("请在群聊中使用此指令。")
            return

        group_id = str(event.message_obj.group_id)
        group_config = self._ensure_group(group_id)

        if message.strip():
            group_config["leave_enabled"] = True
            group_config["leave_message"] = message.strip()
            self.save_config()
            yield event.plain_result(f"已设置本群退群通知语为：\n{message}")
        else:
            group_config["leave_enabled"] = False
            group_config["leave_message"] = ""
            self.save_config()
            yield event.plain_result("已禁用退群提示")

    @welcome_group_cmd.command("kick", "设置被踢提示")
    async def set_kick(self, event: AstrMessageEvent, message: str = ""):
        """设置被踢提示语。例如: /welcome kick {user_id} 被移出了本群"""
        if not event.message_obj.group_id:
            yield event.plain_result("请在群聊中使用此指令。")
            return

        group_id = str(event.message_obj.group_id)
        group_config = self._ensure_group(group_id)

        if message.strip():
            group_config["kick_enabled"] = True
            group_config["kick_message"] = message.strip()
            self.save_config()
            yield event.plain_result(f"已设置本群被踢通知语为：\n{message}")
        else:
            group_config["kick_enabled"] = False
            group_config["kick_message"] = ""
            self.save_config()
            yield event.plain_result("已禁用被踢提示")

    @welcome_group_cmd.command("test_leave", "测试退群通知")
    async def test_leave(self, event: AstrMessageEvent):
        """测试发送当前群的退群通知"""
        async for result in self._run_test(
            event,
            template_field="leave_message",
            default_key="default_leave_message",
            log_label="退群",
            llm_prompt="退群通知",
            llm_tone="礼貌",
            resolver=self._resolve_leave,
        ):
            yield result

    @welcome_group_cmd.command("test_kick", "测试被踢通知")
    async def test_kick(self, event: AstrMessageEvent):
        """测试发送当前群的被踢通知"""
        async for result in self._run_test(
            event,
            template_field="kick_message",
            default_key="default_kick_message",
            log_label="被踢",
            llm_prompt="被踢通知",
            llm_tone="正式、简洁",
            resolver=self._resolve_kick,
        ):
            yield result

    # ---- LLM 配置指令 ----

    @welcome_group_cmd.command("llm")
    async def toggle_llm(self, event: AstrMessageEvent):
        """开启/关闭 LLM 自动生成消息功能"""
        current = self.config.get("llm_enabled", False)
        self.config["llm_enabled"] = not current
        self.save_config()
        status = "开启" if not current else "关闭"
        yield event.plain_result(f"LLM 自动生成消息功能已{status}。")

    @welcome_group_cmd.command("llm_provider", "设置 LLM 模型供应商 ID")
    async def set_llm_provider(self, event: AstrMessageEvent, provider_id: str = ""):
        """设置 LLM 模型供应商 ID。例如: /welcome llm_provider openai_gpt4"""
        if not provider_id.strip():
            yield event.plain_result("请提供 provider ID。\n使用 /welcome llm_list 查看可用的 provider。")
            return
        self.config["llm_provider_id"] = provider_id.strip()
        self.save_config()
        yield event.plain_result(f"已设置 LLM provider 为: {provider_id.strip()}")

    @welcome_group_cmd.command("llm_list")
    async def list_llm_providers(self, event: AstrMessageEvent):
        """列出所有可用的 LLM provider"""
        try:
            providers = self.context.get_all_providers()
            if not providers:
                yield event.plain_result("没有可用的 LLM provider。请先在 AstrBot 中配置。")
                return

            lines = ["可用的 LLM provider："]
            for p in providers:
                lines.append(f"- {p.id}")
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            yield event.plain_result(f"获取 provider 列表失败: {e}")

    # ---- 全局配置指令 ----
    # issue #48: 维护者拍板改为独立顶层命令，降低 /welcome global_xxx 的记忆负担。
    # 原 /welcome global / global_set / global_leave / global_kick 分别对应
    # /global_switch /global_welcome /global_leave /global_kick。

    @filter.command("global_switch", "开启/关闭全局欢迎/通知模式")
    async def toggle_global(self, event: AstrMessageEvent):
        """开启/关闭全局模式。
        全局模式开启后，未单独配置过的群将使用全局模板发送欢迎/退群/被踢通知。
        """
        current = self.config.get("global_enabled", False)
        self.config["global_enabled"] = not current
        self.save_config()
        status = "开启" if not current else "关闭"
        yield event.plain_result(f"全局模式已{status}。")

    @filter.command("global_welcome", "设置全局入群欢迎语")
    async def set_global_welcome(self, event: AstrMessageEvent, message: str = ""):
        """设置全局入群欢迎语。例如: /global_welcome 欢迎 {at} 加入！"""
        if not message.strip():
            yield event.plain_result("请提供欢迎语内容。")
            return
        self.config["global_welcome_message"] = message.strip()
        self.save_config()
        yield event.plain_result(f"已设置全局入群欢迎语为：\n{message}")

    @filter.command("global_leave", "设置全局退群提示")
    async def set_global_leave(self, event: AstrMessageEvent, message: str = ""):
        """设置全局退群提示。例如: /global_leave {user_id} 离开了本群"""
        if not message.strip():
            yield event.plain_result("请提供提示内容。")
            return
        self.config["global_leave_message"] = message.strip()
        self.save_config()
        yield event.plain_result(f"已设置全局退群提示为：\n{message}")

    @filter.command("global_kick", "设置全局被踢提示")
    async def set_global_kick(self, event: AstrMessageEvent, message: str = ""):
        """设置全局被踢提示。例如: /global_kick {user_id} 被移出了本群"""
        if not message.strip():
            yield event.plain_result("请提供提示内容。")
            return
        self.config["global_kick_message"] = message.strip()
        self.save_config()
        yield event.plain_result(f"已设置全局被踢提示为：\n{message}")

    @welcome_group_cmd.command("status", "查看当前群配置状态")
    async def show_status(self, event: AstrMessageEvent):
        """查看全局模式、当前群配置和当前生效的模板来源"""
        if not event.message_obj.group_id:
            yield event.plain_result("此指令只能在群聊中使用。")
            return

        group_id = str(event.message_obj.group_id)
        global_on = self.config.get("global_enabled", False)

        welcome_t, welcome_enabled, welcome_src = self._resolve_welcome(group_id)
        leave_t, leave_enabled, leave_src = self._resolve_leave(group_id)
        kick_t, kick_enabled, kick_src = self._resolve_kick(group_id)

        def _trunc(t: str) -> str:
            return f"{t[:50]}{'...' if len(t) > 50 else ''}"

        lines = [
            f"全局模式: {'开启' if global_on else '关闭'}",
            f"全局欢迎语: {_trunc(self.config.get('global_welcome_message', ''))}",
            f"全局退群语: {_trunc(self.config.get('global_leave_message', ''))}",
            f"全局被踢语: {_trunc(self.config.get('global_kick_message', ''))}",
            "",
            f"本群 (群 {group_id}) 当前生效配置:",
            f"- 欢迎: {'开启' if welcome_enabled else '关闭'} (来源: {welcome_src})",
            f"  模板: {_trunc(welcome_t)}",
            f"- 退群: {'开启' if leave_enabled else '关闭'} (来源: {leave_src})",
            f"  模板: {_trunc(leave_t)}",
            f"- 被踢: {'开启' if kick_enabled else '关闭'} (来源: {kick_src})",
            f"  模板: {_trunc(kick_t)}",
        ]
        yield event.plain_result("\n".join(lines))

    # ==================== 工具方法 ====================

    @staticmethod
    def _get_raw_message(event: AstrMessageEvent):
        """兼容不同 event 类型获取 raw_message"""
        if hasattr(event, 'raw_message') and event.raw_message:
            return event.raw_message
        elif hasattr(event, 'message_obj') and hasattr(event.message_obj, 'raw_message'):
            return event.message_obj.raw_message
        return None

    @staticmethod
    def _get_dict_value(data, key, default=None):
        """从 dict 或类 dict 对象中获取值"""
        if isinstance(data, dict):
            return data.get(key, default)
        elif hasattr(data, 'get'):
            return data.get(key, default)
        elif hasattr(data, key):
            return getattr(data, key)
        return default

    @staticmethod
    def _parse_time(raw: dict) -> str:
        """将 OneBot 事件中的 time 字段转为格式化字符串"""
        event_time = WelcomePlugin._get_dict_value(raw, "time", time.time())
        try:
            return datetime.fromtimestamp(event_time).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _ensure_group(self, group_id: str):
        """确保群配置条目存在"""
        if group_id not in self.config["groups"]:
            self.config["groups"][group_id] = {
                "enabled": False,
                "message": "",
                "leave_enabled": False,
                "leave_message": "",
                "kick_enabled": False,
                "kick_message": ""
            }
        return self.config["groups"][group_id]

    @staticmethod
    def _is_onebot_platform(event: AstrMessageEvent, group_id: str) -> bool:
        """判断当前平台是否支持 OneBot 群发语义（issue #50）。

        QQ 官方机器人等非 OneBot 平台：client 无 send_group_msg 或 group_id 为 openid（非数字），
        应走框架通用发送路径并将 At 降级为纯文本。
        """
        bot = getattr(event, "bot", None)
        return bool(
            bot is not None
            and hasattr(bot, "send_group_msg")
            and str(group_id or "").isdigit()
        )

    # 兼容中文输入法常见的全角括号（｛at｝）及括号内空格，统一收敛为半角 {var}，
    # 避免用户在不同输入法状态下设置的模板变量未被替换。
    _PLACEHOLDER_PATTERN = re.compile(r"[{｛]\s*(at|time|user_id)\s*[}｝]")

    @classmethod
    def _normalize_placeholders(cls, template) -> str:
        """把全角/带空格的模板变量统一为半角 {var} 形式"""
        text = template if isinstance(template, str) else str(template)
        return cls._PLACEHOLDER_PATTERN.sub(lambda m: "{" + m.group(1) + "}", text)

    @classmethod
    def _render_template(cls, template, user_id, time_str: str) -> str:
        """统一替换模板变量，返回仍由 _build_onebot_message 处理 {at} 的文本"""
        text = cls._normalize_placeholders(template)
        return text.replace("{time}", time_str).replace("{user_id}", str(user_id))

    @classmethod
    def _build_onebot_message(cls, template: str, user_id, allow_at: bool = True) -> list:
        """构建 AstrBot 消息组件列表。

        issue #50：allow_at=False（非 OneBot 平台）时把 {at} 降级为纯文本 @<id>——
        At(qq=...) 在官方机器人出站会被静默丢弃（_parse_to_qqofficial 仅序列化 Plain/Image 等）。
        """
        template = cls._normalize_placeholders(template)
        if "{at}" in template and allow_at:
            parts = template.split("{at}")
            message_list = []
            for i, part in enumerate(parts):
                if part:
                    message_list.append(Plain(part))
                if i < len(parts) - 1:
                    message_list.append(At(qq=user_id))
            return message_list
        if "{at}" in template:
            template = template.replace("{at}", f"@{user_id}")
        return [Plain(template)]

    @classmethod
    def _get_event_self_id(cls, event: AstrMessageEvent):
        """获取事件所属机器人账号的 self_id，用于多账号场景的消息路由"""
        raw = cls._get_raw_message(event)
        self_id = cls._get_dict_value(raw, "self_id") if raw is not None else None
        if self_id in (None, ""):
            getter = getattr(event, "get_self_id", None)
            if callable(getter):
                self_id = getter()
        return self_id

    @staticmethod
    def _supports_keyword(func, keyword: str) -> bool:
        """判断可调用对象是否接受指定关键字参数（显式声明或 **kwargs）"""
        try:
            params = inspect.signature(func).parameters
        except (TypeError, ValueError):
            # 无法获取签名时按不支持处理，避免传入未知参数导致调用失败
            return False
        if keyword in params:
            return True
        return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

    @staticmethod
    def _get_wrapped_client(bot):
        """获取适配器包装对象底层的 OneBot client（若存在）"""
        for attr in ("client", "bot"):
            client = getattr(bot, attr, None)
            if client is not None and client is not bot:
                return client
        return None

    @classmethod
    def _send_group_msg_supports_self_id(cls, bot) -> bool:
        """同时校验包装层与底层 client 的 send_group_msg 是否支持 self_id。

        适配器包装层的 send_group_msg 常见 *args/**kwargs 转发，仅看包装层签名会误判；
        底层 client 若可获取，也需确认其签名接受 self_id。
        """
        if not cls._supports_keyword(bot.send_group_msg, "self_id"):
            return False
        client = cls._get_wrapped_client(bot)
        if client is None:
            return True
        client_method = getattr(client, "send_group_msg", None)
        if client_method is None:
            return True
        return cls._supports_keyword(client_method, "self_id")

    @classmethod
    async def _send_group_msg(cls, event: AstrMessageEvent, group_id: str, message_list: list):
        """发送群消息。

        优先走框架 event.send：
        - 直接 await 不经过 respond.stage，因此不会注入 Reply 组件（issue #39 的 retcode=1400）；
        - 框架负责各平台消息格式转换与多账号 self_id 路由（issue #50）。
        框架发送异常时再兜底直连 OneBot API，避免欢迎语被静默丢弃。
        """
        if hasattr(event, 'send'):
            try:
                await event.send(MessageChain(message_list))
                logger.info(f"WelcomePlugin: 发送消息成功 -> 群 {group_id}")
                return
            except Exception as e:
                logger.warning(f"WelcomePlugin: 框架发送失败，尝试直连 OneBot API -> 群 {group_id}: {e}")
                logger.error(traceback.format_exc())

        bot = getattr(event, 'bot', None)
        if not (bot and hasattr(bot, 'send_group_msg') and str(group_id).isdigit()):
            logger.warning("WelcomePlugin: 无法获取 bot 对象或 send 方法")
            return
        try:
            # 将消息组件转为 OneBot JSON 格式
            raw_messages = []
            for comp in message_list:
                if hasattr(comp, 'toDict'):
                    raw_messages.append(comp.toDict())
                elif isinstance(comp, dict):
                    # 校验 dict 段必须包含 type 和 data 字段，否则跳过并记录告警
                    if 'type' in comp and 'data' in comp:
                        raw_messages.append(comp)
                    else:
                        logger.warning(
                            f"WelcomePlugin: 跳过非法消息段 dict={comp!r}，缺少 type 或 data"
                        )
                else:
                    # 未知类型退化为纯文本（best-effort，不抛错以保证消息至少能发送）
                    raw_messages.append({"type": "text", "data": {"text": str(comp)}})
            if not raw_messages:
                logger.error(f"WelcomePlugin: 消息段全部非法，跳过发送 -> 群 {group_id}")
                return
            # 多账号接入同一个 aiocqhttp 适配器时必须带 self_id，否则可能路由到错误账号；
            # 但部分适配器的 send_group_msg 不接受该参数，需同时校验包装层与底层 client 签名。
            kwargs = {}
            self_id = cls._get_event_self_id(event)
            if self_id not in (None, "") and cls._send_group_msg_supports_self_id(bot):
                kwargs["self_id"] = self_id
            try:
                await bot.send_group_msg(group_id=int(group_id), message=raw_messages, **kwargs)
            except TypeError as e:
                # 包装层签名带 **kwargs 但底层 client 不接受 self_id 时，退化为不带该参数重试一次
                if "self_id" in kwargs and "self_id" in str(e):
                    logger.warning(
                        f"WelcomePlugin: 适配器底层不接受 self_id，改为不带该参数重试 -> 群 {group_id}: {e}"
                    )
                    retry_kwargs = dict(kwargs)
                    retry_kwargs.pop("self_id", None)
                    await bot.send_group_msg(group_id=int(group_id), message=raw_messages, **retry_kwargs)
                    logger.info(f"WelcomePlugin: 直连发送消息成功(无 self_id) -> 群 {group_id}")
                    return
                raise
            logger.info(f"WelcomePlugin: 直连发送消息成功 -> 群 {group_id} (self_id: {kwargs.get('self_id')})")
        except Exception as e:
            logger.error(f"WelcomePlugin: 发送消息失败: {e}")
            logger.error(traceback.format_exc())

    async def _run_test(self, event: AstrMessageEvent, template_field: str, default_key: str, log_label: str, llm_prompt: str, llm_tone: str, resolver=None):
        """测试命令的公共实现：读取模板 -> LLM 生成（可选）-> 构建消息 -> 发送

        resolver: 可选的 (group_id) -> (template, enabled, source) 解析器，
                  传入时使用与真实事件相同的优先级（群配置 > 全局 > 跳过）
        """
        group_id = event.message_obj.group_id
        if not group_id:
            yield event.plain_result("请在群聊中使用此指令。")
            return

        if resolver:
            template, enabled, source = resolver(str(group_id))
            if not enabled:
                yield event.plain_result(f"该群未开启{log_label}功能（来源: {source}）。")
                return
        else:
            template = self.config["groups"].get(str(group_id), {}).get(
                template_field, self.config.get(default_key, "")
            )
            if not template:
                yield event.plain_result("未找到模板，请先通过 /welcome set 等命令配置。")
                return

        user_id = event.get_sender_id()
        time_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        llm_message = None
        if self.config.get("llm_enabled", False):
            llm_message = await self._generate_message_with_llm(
                event,
                f"请为用户 {user_id} 生成一条简短的{llm_prompt}消息，要求{llm_tone}。只返回消息内容。",
            )

        processed = self._render_template(llm_message or template, user_id, time_str)

        onebot = self._is_onebot_platform(event, str(group_id))
        message_list = self._build_onebot_message(processed, user_id, allow_at=onebot)
        try:
            await self._send_group_msg(event, str(group_id), message_list)
        except Exception as e:
            logger.error(f"WelcomePlugin: 测试{log_label}消息发送失败: {e}")
            yield event.plain_result("测试失败: " + str(e))
