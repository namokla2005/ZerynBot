"""
Cog: Temporary Voice Channels (Join-to-Create Voice Hub)
Features:
- Instant temporary private voice channel creation on joining Hub.
- Automatic channel owner management & permissions.
- In-channel Interactive Discord UI Buttons (Lock/Unlock, Limit, Rename, Kick).
- Zero-resource cleanup: automatically deletes voice channel when 0 members remain.
"""
import sys, os, asyncio
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import discord
from discord.ext import commands, tasks
from discord import app_commands
from datetime import datetime, timezone
import config
from database import (
    async_get_guild_settings, async_is_module_enabled,
    async_get_tempvoice_settings, async_add_active_temp_channel,
    async_remove_active_temp_channel, async_get_active_temp_channel,
    async_update_temp_channel_lock, get_active_temp_channels
)
from i18n import tr
try:
    from emojis import e, partial, embed_title, clean_title
except (ImportError, ModuleNotFoundError):
    from bot.emojis import e, partial, embed_title, clean_title



class RenameVoiceModal(discord.ui.Modal):
    def __init__(self, channel: discord.VoiceChannel, settings: dict):
        super().__init__(title=tr(settings, "tempvoice.modal_rename_title"))
        self.channel = channel
        self.settings = settings
        self.new_name = discord.ui.TextInput(
            label=tr(settings, "tempvoice.modal_rename_label"),
            placeholder=tr(settings, "tempvoice.modal_rename_placeholder"),
            min_length=1,
            max_length=50,
            required=True
        )
        self.add_item(self.new_name)

    async def on_submit(self, interaction: discord.Interaction):
        gs = await _authorize_modal(interaction, self.channel)
        if gs is None:
            return
        try:
            await self.channel.edit(name=self.new_name.value)
            await interaction.response.send_message(
                tr(self.settings, "tempvoice.renamed_success", name=self.new_name.value),
                ephemeral=True
            )
        except Exception as e:
            await interaction.response.send_message(tr(gs, "tempvoice.loi", e=e), ephemeral=True)


class LimitVoiceModal(discord.ui.Modal):
    def __init__(self, channel: discord.VoiceChannel, settings: dict):
        super().__init__(title=tr(settings, "tempvoice.modal_limit_title"))
        self.channel = channel
        self.settings = settings
        self.limit_input = discord.ui.TextInput(
            label=tr(settings, "tempvoice.modal_limit_label"),
            placeholder=tr(settings, "tempvoice.khong_gioi_han"),
            min_length=1,
            max_length=2,
            required=True
        )
        self.add_item(self.limit_input)

    async def on_submit(self, interaction: discord.Interaction):
        gs = await _authorize_modal(interaction, self.channel)
        if gs is None:
            return
        try:
            val = int(self.limit_input.value)
            if val < 0 or val > 99:
                await interaction.response.send_message(tr(self.settings, "tempvoice.invalid_limit"), ephemeral=True)
                return
            await self.channel.edit(user_limit=val)
            await interaction.response.send_message(
                tr(self.settings, "tempvoice.limit_success", limit=val if val > 0 else "∞"),
                ephemeral=True
            )
        except ValueError:
            await interaction.response.send_message(tr(self.settings, "tempvoice.invalid_number"), ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"❌ {e}", ephemeral=True)


class TempVoiceControlView(discord.ui.View):
    """Bảng điều khiển kênh voice tạm — view bền vững (persistent), không giữ state.

    Trước đây view giữ `channel`/`owner` trong instance và KHÔNG được đăng ký với
    `bot.add_view`, nên sau mỗi lần restart (kể cả watchdog tự restart khi mất mạng)
    các nút trên bảng điều khiển trở thành "interaction failed".

    Giờ kênh + chủ phòng được tra từ DB theo người bấm, nhờ vậy nút sống qua restart.
    """

    def __init__(self):
        super().__init__(timeout=None)

    @staticmethod
    async def _resolve(interaction: discord.Interaction):
        """Trả về (channel, owner_id, settings); channel=None nếu không hợp lệ."""
        settings = await async_get_guild_settings(str(interaction.guild.id)) if interaction.guild else {}
        if not interaction.guild:
            return None, None, settings
        enabled = await async_is_module_enabled(str(interaction.guild.id), "tempvoice")
        tv_settings = await async_get_tempvoice_settings(str(interaction.guild.id))
        if not enabled or not tv_settings.get("enabled"):
            await interaction.response.send_message(
                tr(settings, "common.module_disabled", module="TempVoice"), ephemeral=True
            )
            return None, None, settings

        channel = None
        voice_state = getattr(interaction.user, "voice", None)
        if voice_state and voice_state.channel:
            channel = voice_state.channel
        elif isinstance(interaction.channel, discord.VoiceChannel):
            channel = interaction.channel

        if channel is None:
            await interaction.response.send_message(
                tr(settings, "tempvoice.must_be_in_voice"), ephemeral=True
            )
            return None, None, settings

        # A panel belongs to the voice-channel message where it was posted. Never
        # redirect an old panel to a different room just because its owner moved.
        if interaction.channel is None or interaction.channel.id != channel.id:
            await interaction.response.send_message(
                tr(settings, "tempvoice.not_owner"), ephemeral=True
            )
            return None, None, settings

        active = await async_get_active_temp_channel(str(channel.id))
        if (not active or str(active.get("guild_id")) != str(interaction.guild.id)
                or channel.guild.id != interaction.guild.id):
            await interaction.response.send_message(
                tr(settings, "tempvoice.not_owner"), ephemeral=True
            )
            return None, None, settings

        return channel, str(active.get("owner_id") or ""), settings

    @staticmethod
    async def _authorize(interaction: discord.Interaction, owner_id: str, settings: dict) -> bool:
        """Chỉ chủ phòng (hoặc Admin) được dùng nút."""
        if owner_id == str(interaction.user.id):
            return True
        perms = getattr(interaction.user, "guild_permissions", None)
        if perms and perms.administrator:
            return True
        await interaction.response.send_message(
            tr(settings, "tempvoice.not_owner"), ephemeral=True
        )
        return False

    def _localize(self, settings: dict):
        """Gán nhãn nút theo ngôn ngữ server tại thời điểm bấm."""
        self.toggle_lock.label = tr(settings, "tempvoice.btn_lock_toggle")
        self.set_limit.label = tr(settings, "tempvoice.btn_limit")
        self.rename.label = tr(settings, "tempvoice.btn_rename")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return True  # phân quyền chi tiết trong từng nút (theo DB, không theo state)

    @discord.ui.button(label="Lock / Unlock", style=discord.ButtonStyle.primary, emoji=partial("zb_lock", "🔒"), custom_id="tv_lock")
    async def toggle_lock(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, owner_id, s = await self._resolve(interaction)
        if channel is None:
            return
        if not await self._authorize(interaction, owner_id, s):
            return

        guild = channel.guild
        owner = guild.get_member(int(owner_id)) if owner_id.isdigit() else None

        overwrites = channel.overwrites_for(guild.default_role)
        is_currently_locked = (overwrites.connect is False)

        new_lock = not is_currently_locked
        overwrites.connect = None if not new_lock else False
        await channel.set_permissions(guild.default_role, overwrite=overwrites)

        # Luôn cho phép owner kết nối (kể cả sau restart, owner lấy từ DB)
        if owner is not None:
            owner_ov = channel.overwrites_for(owner)
            owner_ov.connect = True
            await channel.set_permissions(owner, overwrite=owner_ov)

        await async_update_temp_channel_lock(str(channel.id), 1 if new_lock else 0)

        self._localize(s)
        msg = tr(s, "tempvoice.locked") if new_lock else tr(s, "tempvoice.unlocked")
        button.emoji = "🔓" if new_lock else partial("zb_lock", "🔒")
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="Limit", style=discord.ButtonStyle.secondary, emoji="👥", custom_id="tv_limit")
    async def set_limit(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, owner_id, s = await self._resolve(interaction)
        if channel is None:
            return
        if not await self._authorize(interaction, owner_id, s):
            return
        await interaction.response.send_modal(LimitVoiceModal(channel, s))

    @discord.ui.button(label="Rename", style=discord.ButtonStyle.secondary, emoji="✏️", custom_id="tv_rename")
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel, owner_id, s = await self._resolve(interaction)
        if channel is None:
            return
        if not await self._authorize(interaction, owner_id, s):
            return
        await interaction.response.send_modal(RenameVoiceModal(channel, s))


async def _authorize_modal(interaction, original_channel):
    """A modal is stale UI: reload toggles, tracking and ownership at submission."""
    channel, owner_id, settings = await TempVoiceControlView._resolve(interaction)
    if channel is None:
        return None
    if channel.id != original_channel.id or channel.guild.id != original_channel.guild.id:
        await interaction.response.send_message(tr(settings, "tempvoice.not_owner"), ephemeral=True)
        return None
    if not await TempVoiceControlView._authorize(interaction, owner_id, settings):
        return None
    return settings


class TempVoice(commands.Cog):
    """Module quản lý Kênh Voice Tạm Thời (Join-to-Create Voice Hub)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._creating_lock = set()
        self._deleting_lock = set()
        self._cleanup_cursor = 0
        # Phòng đã tạo nhưng ghi DB thất bại / chưa xác nhận được: giữ ID để dọn ở vòng sau.
        self._pending_tracking = {}

    async def _reconcile_failed_tracking(self, channel, guild_id: str, owner_id: str) -> bool:
        """Sau khi INSERT tempvoice_active lỗi: đối chiếu trạng thái lưu thật.

        Trả True nếu bản ghi thực sự đã có (tiếp tục bình thường). Nếu chưa có mà
        phòng vừa tạo còn trống thì thu hồi đúng phòng đó. Không xác nhận được
        hoặc phòng còn người thì giữ ID lại để vòng quét sau thử lại.
        """
        channel_id = str(channel.id)
        try:
            existing = await async_get_active_temp_channel(channel_id)
        except Exception as exc:
            print(f"[TempVoice] Cannot confirm tracking for {channel_id}: {exc}")
            self._pending_tracking[channel_id] = (str(guild_id), str(owner_id))
            return False

        if existing:
            # Bản ghi đã ghi được dù lệnh báo lỗi.
            self._pending_tracking.pop(channel_id, None)
            return True

        if getattr(channel, "members", []):
            # Phòng đang có người: không xóa, giữ ID để vòng quét sau xử lý tiếp.
            self._pending_tracking[channel_id] = (str(guild_id), str(owner_id))
            return False

        try:
            await channel.delete(reason="TempVoice: revoke untracked room after tracking failure")
        except discord.NotFound:
            pass
        except Exception as exc:
            print(f"[TempVoice] Cannot revoke untracked room {channel_id}: {exc}")
            self._pending_tracking[channel_id] = (str(guild_id), str(owner_id))
        return False

    async def _retry_pending_tracking(self):
        """Một lượt thử lại cho các phòng tạo xong nhưng chưa xác nhận được tracking."""
        if not self._pending_tracking:
            return
        guilds = {str(g.id): g for g in self.bot.guilds}
        for channel_id, (guild_id, owner_id) in list(self._pending_tracking.items()):
            guild = guilds.get(str(guild_id))
            if guild is None:
                continue
            try:
                if await async_get_active_temp_channel(channel_id):
                    self._pending_tracking.pop(channel_id, None)
                    continue
            except Exception:
                continue  # DB vẫn lỗi — để vòng quét sau.
            try:
                channel = guild.get_channel(int(channel_id))
                if channel is None:
                    try:
                        channel = await guild.fetch_channel(int(channel_id))
                    except discord.NotFound:
                        self._pending_tracking.pop(channel_id, None)
                        continue
                if getattr(channel, "members", []):
                    # Phòng còn người: thử ghi lại tracking để không mất khả năng dọn.
                    try:
                        await async_add_active_temp_channel(channel_id, str(guild_id), str(owner_id))
                        self._pending_tracking.pop(channel_id, None)
                    except Exception:
                        pass
                    continue
                try:
                    await channel.delete(reason="TempVoice: retry revoke untracked room")
                except discord.NotFound:
                    pass
                await async_remove_active_temp_channel(channel_id)
                self._pending_tracking.pop(channel_id, None)
            except Exception as exc:
                print(f"[TempVoice] Retry pending tracking {channel_id} failed: {exc}")

    async def cog_load(self):
        self.cleanup_empty_channels.start()

    def cog_unload(self):
        self.cleanup_empty_channels.cancel()

    @tasks.loop(seconds=60)
    async def cleanup_empty_channels(self):
        """One bounded, rotating retry batch on the bot loop; DB rows survive reloads."""
        try:
            await self._retry_pending_tracking()
            pending = []
            for guild in self.bot.guilds:
                rows = await asyncio.to_thread(get_active_temp_channels, str(guild.id))
                pending.extend((guild, row) for row in rows)
            pending.sort(key=lambda item: (str(item[0].id), str(item[1]["channel_id"])))
            if not pending:
                self._cleanup_cursor = 0
                return
            start = self._cleanup_cursor % len(pending)
            count = min(25, len(pending))
            self._cleanup_cursor = (start + count) % len(pending)
            for offset in range(count):
                guild, row = pending[(start + offset) % len(pending)]
                channel_id = str(row["channel_id"])
                try:
                    channel = guild.get_channel(int(channel_id))
                    if channel is None:
                        # Cache absence is NOT proof of deletion. Confirm with REST.
                        try:
                            channel = await guild.fetch_channel(int(channel_id))
                        except discord.NotFound:
                            await async_remove_active_temp_channel(channel_id)
                            continue
                    await self._delete_empty_channel(channel)
                except Exception as exc:
                    print(f"[TempVoice] Cleanup retry {channel_id} failed: {exc}")
        except Exception as exc:
            # A DB outage must not permanently stop the maintenance loop.
            print(f"[TempVoice] Cleanup scan failed: {exc}")

    @cleanup_empty_channels.before_loop
    async def before_cleanup_empty_channels(self):
        await self.bot.wait_until_ready()

    async def cog_check(self, ctx: commands.Context) -> bool:
        if not ctx.guild:
            return False
        return await async_is_module_enabled(str(ctx.guild.id), "tempvoice")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # app_commands.Group không gọi cog_check; thiếu check này thì tắt module
        # vẫn dùng được /voice ...
        if not interaction.guild:
            return False
        if not await async_is_module_enabled(str(interaction.guild.id), "tempvoice"):
            settings = await async_get_guild_settings(str(interaction.guild.id))
            await interaction.response.send_message(
                tr(settings, "common.module_disabled", module="TempVoice"), ephemeral=True
            )
            return False
        return True

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        """Kênh voice tạm bị xóa từ ngoài (dashboard/admin) -> gỡ theo dõi còn sót."""
        if not isinstance(channel, discord.VoiceChannel):
            return
        try:
            await async_remove_active_temp_channel(str(channel.id))
        except Exception as exc:
            print(f"[TempVoice] Error clearing tracking for deleted channel {channel.id}: {exc}")

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if member.bot or not member.guild:
            return

        guild = member.guild
        # Cleanup is independent of both creation toggles, including after disable.
        if before.channel and before.channel != after.channel:
            await self._delete_empty_channel(before.channel)

        if not await async_is_module_enabled(str(guild.id), "tempvoice"):
            return
        tv_settings = await async_get_tempvoice_settings(str(guild.id))
        if not tv_settings.get("enabled"):
            return

        hub_id = tv_settings.get("hub_channel_id")

        # 1. Thành viên vào kênh Hub -> Tạo kênh voice tạm
        if after.channel and str(after.channel.id) == hub_id and member.id not in self._creating_lock:
            self._creating_lock.add(member.id)
            try:
                cat_id = tv_settings.get("category_id")
                category = guild.get_channel(int(cat_id)) if cat_id and cat_id.isdigit() else after.channel.category
                
                template = tv_settings.get("name_template") or "🔊 Phòng của {user}"
                ch_name = template.replace("{user}", member.display_name).replace("{user_name}", member.name)
                limit = tv_settings.get("default_limit", 0)

                # Overwrites ban đầu
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(connect=True, speak=True),
                    member: discord.PermissionOverwrite(connect=True, speak=True, manage_channels=True, move_members=True)
                }

                new_voice = await guild.create_voice_channel(
                    name=ch_name,
                    category=category,
                    user_limit=limit,
                    overwrites=overwrites,
                    reason=f"TempVoice: Tạo phòng riêng cho {member.display_name}"
                )

                try:
                    await async_add_active_temp_channel(str(new_voice.id), str(guild.id), str(member.id))
                except Exception as write_exc:
                    print(f"[TempVoice] Error saving active channel {new_voice.id}: {write_exc}")
                    if not await self._reconcile_failed_tracking(new_voice, str(guild.id), str(member.id)):
                        return

                await member.move_to(new_voice)

                # Gửi bảng điều khiển nút bấm
                s = await async_get_guild_settings(str(guild.id))
                embed = discord.Embed(
                    title=embed_title("zb_tempvoice", tr(s, "tempvoice.panel_title", name=new_voice.name)),
                    description=tr(s, "tempvoice.panel_desc", user=member.mention),
                    color=0x5865F2,
                    timestamp=datetime.now(timezone.utc)
                )
                embed.set_footer(text=tr(s, "tempvoice.panel_footer"))
                view = TempVoiceControlView()
                view._localize(s)
                try:
                    await new_voice.send(embed=embed, view=view)
                except Exception:
                    pass

            except Exception as e:
                print(f"[TempVoice] Error creating voice channel: {e}")
            finally:
                self._creating_lock.discard(member.id)

    async def _delete_empty_channel(self, channel):
        """Keep the durable row on failure; only a successful DELETE/404 removes it."""
        channel_id = str(channel.id)
        if channel_id in self._deleting_lock:
            return
        self._deleting_lock.add(channel_id)
        try:
            if not await async_get_active_temp_channel(channel_id) or channel.members:
                return
            try:
                await channel.delete(reason="TempVoice: empty channel cleanup")
            except discord.NotFound:
                pass
            await async_remove_active_temp_channel(channel_id)
        except Exception as exc:
            print(f"[TempVoice] Error deleting empty voice channel: {exc}")
        finally:
            self._deleting_lock.discard(channel_id)

    # ─── Slash Commands for TempVoice ──────────────────────────────────────────
    voice_group = app_commands.Group(name="voice", description="Lệnh điều khiển phòng Voice cá nhân")

    @voice_group.command(name="lock", description="Khóa phòng voice (chỉ người được mời mới vào được)")
    async def voice_lock(self, interaction: discord.Interaction):
        s = await async_get_guild_settings(str(interaction.guild.id))
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(tr(s, "tempvoice.must_be_in_voice"), ephemeral=True)
            return
        ch = interaction.user.voice.channel
        active = await async_get_active_temp_channel(str(ch.id))
        if not active or (active["owner_id"] != str(interaction.user.id) and not interaction.user.guild_permissions.administrator):
            await interaction.response.send_message(tr(s, "tempvoice.not_owner"), ephemeral=True)
            return

        overwrites = ch.overwrites_for(interaction.guild.default_role)
        overwrites.connect = False
        await ch.set_permissions(interaction.guild.default_role, overwrite=overwrites)
        await async_update_temp_channel_lock(str(ch.id), 1)
        await interaction.response.send_message(tr(s, "tempvoice.locked"), ephemeral=True)

    @voice_group.command(name="unlock", description="Mở khóa phòng voice cho mọi người tham gia")
    async def voice_unlock(self, interaction: discord.Interaction):
        s = await async_get_guild_settings(str(interaction.guild.id))
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(tr(s, "tempvoice.must_be_in_voice"), ephemeral=True)
            return
        ch = interaction.user.voice.channel
        active = await async_get_active_temp_channel(str(ch.id))
        if not active or (active["owner_id"] != str(interaction.user.id) and not interaction.user.guild_permissions.administrator):
            await interaction.response.send_message(tr(s, "tempvoice.not_owner"), ephemeral=True)
            return

        overwrites = ch.overwrites_for(interaction.guild.default_role)
        overwrites.connect = None
        await ch.set_permissions(interaction.guild.default_role, overwrite=overwrites)
        await async_update_temp_channel_lock(str(ch.id), 0)
        await interaction.response.send_message(tr(s, "tempvoice.unlocked"), ephemeral=True)

    @voice_group.command(name="limit", description="Giới hạn số người được vào phòng")
    @app_commands.describe(limit="Số lượng tối đa (0 = Không giới hạn, tối đa 99)")
    async def voice_limit(self, interaction: discord.Interaction, limit: int):
        s = await async_get_guild_settings(str(interaction.guild.id))
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(tr(s, "tempvoice.must_be_in_voice"), ephemeral=True)
            return
        if limit < 0 or limit > 99:
            await interaction.response.send_message(tr(s, "tempvoice.invalid_limit"), ephemeral=True)
            return
        ch = interaction.user.voice.channel
        active = await async_get_active_temp_channel(str(ch.id))
        if not active or (active["owner_id"] != str(interaction.user.id) and not interaction.user.guild_permissions.administrator):
            await interaction.response.send_message(tr(s, "tempvoice.not_owner"), ephemeral=True)
            return

        await ch.edit(user_limit=limit)
        await interaction.response.send_message(tr(s, "tempvoice.limit_success", limit=limit if limit > 0 else "∞"), ephemeral=True)

    @voice_group.command(name="rename", description="Đổi tên phòng voice của bạn")
    @app_commands.describe(name="Tên mới cho phòng voice")
    async def voice_rename(self, interaction: discord.Interaction, name: str):
        s = await async_get_guild_settings(str(interaction.guild.id))
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(tr(s, "tempvoice.must_be_in_voice"), ephemeral=True)
            return
        ch = interaction.user.voice.channel
        active = await async_get_active_temp_channel(str(ch.id))
        if not active or (active["owner_id"] != str(interaction.user.id) and not interaction.user.guild_permissions.administrator):
            await interaction.response.send_message(tr(s, "tempvoice.not_owner"), ephemeral=True)
            return

        await ch.edit(name=name[:50])
        await interaction.response.send_message(tr(s, "tempvoice.renamed_success", name=name[:50]), ephemeral=True)


async def setup(bot: commands.Bot):
    # Đăng ký view bền vững: bắt buộc để nút trên bảng điều khiển hoạt động sau
    # khi bot restart (discord.py định tuyến component theo custom_id đã đăng ký).
    bot.add_view(TempVoiceControlView())
    await bot.add_cog(TempVoice(bot))
