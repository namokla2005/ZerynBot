"""
ticket.py — Discord Bot Cog for Ticket System.
Handles ticket creation, permission overwrites, and deletion.
Uses global on_interaction listener to dynamically route button clicks.
"""
import asyncio
import os
import sys
import logging
import discord
from discord.ext import commands

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import database as db
from i18n import tr
try:
    from emojis import e, partial, embed_title, clean_title
except (ImportError, ModuleNotFoundError):
    from bot.emojis import e, partial, embed_title, clean_title

log = logging.getLogger("BotV2.Ticket")


class Ticket(commands.Cog, name="Tickets"):
    """🎫 Lệnh và sự kiện Ticket System."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Tuần tự hóa khởi tạo ticket theo (guild_id, user_id, button_id).
        self._ticket_locks: dict[tuple, asyncio.Lock] = {}
        # Trạng thái khởi tạo treo: kênh đã tạo nhưng bảng đóng chưa gửi xong.
        self._pending_tickets: dict[tuple, dict] = {}
        # Khóa theo channel_id trong lúc đóng ticket để chặn 2 người bấm cùng lúc.
        self._closing_channels: set[str] = set()

    def _get_ticket_lock(self, key: tuple) -> asyncio.Lock:
        lock = self._ticket_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._ticket_locks[key] = lock
        return lock

    async def _send_ticket_panel(self, channel, member, btn_data, support_roles, settings):
        """Gửi bảng chào + nút đóng vào kênh ticket (dùng chung cho tạo mới và thử lại)."""
        embed = discord.Embed(
            title=embed_title("zb_cat_tickets", tr(settings, "ticket.welcome_title", label=btn_data['label'])),
            description=tr(settings, "ticket.welcome_desc", user=member.mention),
            color=0x5865F2
        )
        embed.add_field(name=tr(settings, "ticket.creator"), value=member.mention, inline=True)
        if support_roles:
            embed.add_field(name=tr(settings, "ticket.support_team"), value=", ".join(r.mention for r in support_roles), inline=True)
        embed.set_footer(text=tr(settings, "ticket.footer"))

        close_view = discord.ui.View(timeout=None)
        close_btn = discord.ui.Button(
            label=tr(settings, "ticket.close_btn"),
            style=discord.ButtonStyle.danger,
            emoji=partial("zb_lock", "🔒"),
            custom_id="ticket:close"
        )
        close_view.add_item(close_btn)

        mentions = f"{member.mention}"
        if support_roles:
            mentions += " " + " ".join(r.mention for r in support_roles)

        await channel.send(content=mentions, embed=embed, view=close_view)

    async def cog_before_invoke(self, ctx: commands.Context):
        if not ctx.guild:
            return
        enabled = await db.async_is_module_enabled(str(ctx.guild.id), "tickets")
        if not enabled:
            settings = await db.async_get_guild_settings(str(ctx.guild.id))
            await ctx.send(tr(settings, "ticket.disabled"))
            raise commands.CommandError("Module disabled")

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        """Global listener to handle ticket buttons without needing persistent views registration."""
        if interaction.type != discord.InteractionType.component:
            return

        custom_id = interaction.data.get("custom_id", "")
        
        # ─── Ticket Button Click ──────────────────────────────────────────────
        if custom_id.startswith("ticket:btn:"):
            try:
                btn_id = int(custom_id.split(":")[-1])
            except ValueError:
                return

            # Check if module is enabled
            guild = interaction.guild
            if not guild:
                return
            
            guild_id = str(guild.id)
            settings = await db.async_get_guild_settings(guild_id)

            enabled = await db.async_is_module_enabled(guild_id, "tickets")
            if not enabled:
                await interaction.response.send_message(
                    tr(settings, "ticket.disabled"), ephemeral=True
                )
                return

            await interaction.response.defer(ephemeral=True)

            # Retrieve button settings
            btn_data = await db.async_get_ticket_button(btn_id)
            if not btn_data:
                await interaction.followup.send(
                    tr(settings, "ticket.btn_unavailable"), ephemeral=True
                )
                return

            category_id = int(btn_data["category_id"])
            category = guild.get_channel(category_id)
            if not category or not isinstance(category, discord.CategoryChannel):
                await interaction.followup.send(
                    tr(settings, "ticket.category_not_found"), ephemeral=True
                )
                return

            member = interaction.user

            # Add support roles overwrites if configured (handles single or comma-separated list)
            support_role_id_str = btn_data.get("support_role_id")
            support_roles = []
            if support_role_id_str:
                role_ids = [int(rid.strip()) for rid in support_role_id_str.split(",") if rid.strip().isdigit()]
                for rid in role_ids:
                    r = guild.get_role(rid)
                    if r:
                        support_roles.append(r)

            clean_username = "".join(c for c in member.name.lower() if c.isalnum() or c in "-_")
            clean_btn_label = "".join(c for c in btn_data["label"].lower() if c.isalnum() or c in "-_")
            channel_name = f"ticket-{clean_username}-{clean_btn_label}"[:100]

            key = (guild_id, str(member.id), btn_id)
            async with self._get_ticket_lock(key):
                # ─── Retry: kênh đã tạo ở lần trước nhưng bảng đóng chưa gửi ──
                pending = self._pending_tickets.get(key)
                if pending:
                    pending_channel = guild.get_channel(int(pending["channel_id"]))
                    if pending_channel is None:
                        fetcher = getattr(guild, "fetch_channel", None)
                        if fetcher is not None:
                            try:
                                pending_channel = await fetcher(int(pending["channel_id"]))
                            except discord.NotFound:
                                pending_channel = None
                            except Exception:
                                pending_channel = None
                    if pending_channel is not None:
                        try:
                            await self._send_ticket_panel(
                                pending_channel, member, btn_data, support_roles, settings
                            )
                        except Exception as e:
                            # Vẫn giữ bản ghi + ID kênh để lần bấm sau thử lại tiếp.
                            await interaction.followup.send(
                                tr(settings, "ticket.panel_error", ch=pending_channel.mention, error=str(e)),
                                ephemeral=True,
                            )
                            return
                        pending["panel_sent"] = True
                        if not pending.get("open_recorded"):
                            pending["open_recorded"] = True
                            self.bot.dispatch("ticket_action", guild, member, "open", pending_channel.name)
                        self._pending_tickets.pop(key, None)
                        await interaction.followup.send(
                            tr(settings, "ticket.created_success", ch=pending_channel.mention),
                            ephemeral=True,
                        )
                        return
                    # Phòng đã mất: bỏ trạng thái treo rồi tạo lại từ đầu.
                    self._pending_tickets.pop(key, None)

                # ─── Duplicate ticket check ──────────────────────────────────
                existing = discord.utils.get(
                    category.channels,
                    name=channel_name
                )
                if existing:
                    await interaction.followup.send(
                        tr(settings, "ticket.already_exists", ch=existing.mention), ephemeral=True
                    )
                    return

                # Setup Overwrites
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    member: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, read_message_history=True, attach_files=True
                    ),
                    guild.me: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, read_message_history=True, manage_channels=True
                    )
                }
                for r in support_roles:
                    overwrites[r] = discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, read_message_history=True, attach_files=True
                    )

                try:
                    ticket_channel = await guild.create_text_channel(
                        name=channel_name,
                        category=category,
                        overwrites=overwrites,
                        topic=f"Ticket: {member.name} (ID: {member.id}) | {btn_data['label']}"
                    )
                except Exception as e:
                    await interaction.followup.send(
                        tr(settings, "ticket.create_error", error=str(e)), ephemeral=True
                    )
                    return

                # Lưu ID kênh cùng trạng thái khởi tạo trước khi gửi bảng:
                # nếu gửi lỗi, lần bấm lại sẽ hoàn tất bảng trên đúng kênh này.
                self._pending_tickets[key] = {
                    "channel_id": str(ticket_channel.id),
                    "panel_sent": False,
                    "open_recorded": False,
                }
                try:
                    await self._send_ticket_panel(
                        ticket_channel, member, btn_data, support_roles, settings
                    )
                except Exception as e:
                    await interaction.followup.send(
                        tr(settings, "ticket.panel_error", ch=ticket_channel.mention, error=str(e)),
                        ephemeral=True,
                    )
                    return

                pending = self._pending_tickets[key]
                pending["panel_sent"] = True
                # P2: dùng key ổn định ("open") thay vì chuỗi đã dịch để thống kê không
                # phụ thuộc ngôn ngữ (xem stats.py::on_ticket_action).
                if not pending.get("open_recorded"):
                    pending["open_recorded"] = True
                    self.bot.dispatch('ticket_action', guild, member, "open", channel_name)
                self._pending_tickets.pop(key, None)
                await interaction.followup.send(
                    tr(settings, "ticket.created_success", ch=ticket_channel.mention), ephemeral=True
                )

        # ─── Ticket Close Button Click ────────────────────────────────────────
        elif custom_id == "ticket:close":
            await interaction.response.defer(ephemeral=True)
            guild = interaction.guild
            channel = interaction.channel
            member = interaction.user
            if not guild or not channel:
                return

            settings = await db.async_get_guild_settings(str(guild.id))
            if not await db.async_is_module_enabled(str(guild.id), "tickets"):
                await interaction.followup.send(tr(settings, "ticket.disabled"), ephemeral=True)
                return

            # Verify it is a ticket channel
            if not channel.name.startswith("ticket-"):
                await interaction.followup.send(
                    tr(settings, "ticket.only_in_ticket_ch"), ephemeral=True
                )
                return

            # Permissions check
            # Allowed: Admin, Manage Channels, or Creator (matching ID in topic)
            is_allowed = False
            if member.guild_permissions.administrator or member.guild_permissions.manage_channels:
                is_allowed = True
            else:
                topic = channel.topic or ""
                if f"(ID: {member.id})" in topic:
                    is_allowed = True

            if not is_allowed:
                await interaction.followup.send(
                    tr(settings, "ticket.no_close_perm"), ephemeral=True
                )
                return

            channel_key = str(channel.id)
            if channel_key in self._closing_channels:
                await interaction.followup.send(
                    tr(settings, "ticket.close_in_progress"), ephemeral=True
                )
                return

            self._closing_channels.add(channel_key)
            try:
                try:
                    await channel.send(tr(settings, "ticket.closing_notice"))
                except Exception as e:
                    log.warning(f"[Ticket] Error sending closing notice: {e}")
                await asyncio.sleep(5)

                delete_failed = False
                try:
                    await channel.delete(reason=f"Ticket closed by {member.name}")
                except discord.NotFound:
                    # Kênh đã bị xóa trước đó — coi như đóng thành công.
                    pass
                except Exception as e:
                    log.warning(f"[Ticket] Error deleting channel: {e}")
                    delete_failed = True
                    await interaction.followup.send(
                        tr(settings, "ticket.delete_error", error=str(e)), ephemeral=True
                    )

                # Chỉ phát sự kiện close sau khi Discord xác nhận đã xóa kênh.
                if not delete_failed:
                    self.bot.dispatch('ticket_action', guild, member, "close", channel.name)
            finally:
                # Giải phóng khóa để chủ ticket có thể thử lại nếu xóa thất bại.
                self._closing_channels.discard(channel_key)


async def setup(bot: commands.Bot):
    await bot.add_cog(Ticket(bot))

