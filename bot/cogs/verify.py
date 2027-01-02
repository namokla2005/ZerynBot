"""
Cog: Verify Gate (V2)
=====================
Xác thực thành viên trước khi vào server (chế độ hard gate).

- Verify Mode: **button** — thành viên bấm nút "Tôi đã đọc nội quy & Xác thực"
  (dùng emoji `zb_verified`) để nhận vai trò xác thực.
- Gate Level: **hard** — thành viên mới chỉ thấy kênh `#xac-thuc` (kênh verify).
  Bot lưu snapshot overrides (cho vai trò pending) để khôi phục nguyên trạng khi tắt.
- Anti-Raid / Anti-Nuke được tích hợp trong cog `automod.py`, không nằm ở đây.

Yêu cầu quyền: `manage_roles` (gán vai trò), `manage_channels` (gate hard).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import json
import logging

import discord
from discord import app_commands
from discord.ext import commands

import checks
from database import (
    async_get_guild_settings,
    async_get_verify_settings,
    async_is_module_enabled,
    async_upsert_verify_settings,
)
from i18n import t, tr

try:
    from emojis import e, embed_title, partial
except (ImportError, ModuleNotFoundError):
    from bot.emojis import e, embed_title, partial

log = logging.getLogger("BotV2.Verify")

# ─── Custom ID cho button verify (bền vững qua restart) ─────────────────────────
VERIFY_BUTTON_ID = "zb_verify_button"


# ═════════════════════════════════════════════════════════════════════════════
# ─── Helpers serialization PermissionOverwrite (cho snapshot overrides) ──────
# ═════════════════════════════════════════════════════════════════════════════
def _serialize_overwrite(overwrite: discord.PermissionOverwrite | None) -> dict | None:
    """
    Chuyển PermissionOverwrite thành dict {perm_name: bool} chỉ chứa quyền được set.
    Các quyền có value None (không set) được bỏ qua.
    """
    if overwrite is None:
        return None
    data = {}
    for key, value in overwrite:
        if value is not None:
            # bool(False) = False (deny); bool(True) = True (allow)
            data[str(key)] = bool(value)
    return data or None


def _deserialize_overwrite(data: dict | None) -> discord.PermissionOverwrite | None:
    if not data:
        return None
    return discord.PermissionOverwrite(**data)


def _load_saved_overrides(raw: str) -> list:
    if isinstance(raw, list):
        return raw
    try:
        data = json.loads(raw or "[]")
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


# ═════════════════════════════════════════════════════════════════════════════
# ─── Verify Button (View) ─────────────────────────────────────────────────────
# ═════════════════════════════════════════════════════════════════════════════
class VerifyView(discord.ui.View):
    """View chứa một nút xác thực duy nhất.

    Nhan nut duoc luu VINH VIEN vao payload tin nhan khi panel duoc gui, nen muon theo
    ngon ngu cua server thi `guild_settings` PHAI duoc truyen vao luc goi — khong the
    doi ve sau. `bot.add_view()` (dang ky persistent) khong gui payload nao, dung
    label mac dinh cua ngon ngu nen (vi).
    """

    def __init__(self, bot, guild_settings: dict | None = None):
        super().__init__(timeout=None)
        self.bot = bot
        if guild_settings is not None:
            self.children[0].label = tr(guild_settings, "verify.nut_xac_thuc")

    @discord.ui.button(
        label=t("verify.nut_xac_thuc"),
        style=discord.ButtonStyle.success,
        emoji=partial("zb_verified", "✅"),
        custom_id=VERIFY_BUTTON_ID,
    )
    async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        gs = await async_get_guild_settings(str(interaction.guild.id)) if interaction.guild else None
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(tr(gs, "verify.lenh_nay_chi_dung_trong"), ephemeral=True)
            return

        if not await async_is_module_enabled(str(guild.id), "verify"):
            await interaction.response.send_message(
                tr(gs, "verify.module_verify_dang_tat"), ephemeral=True
            )
            return

        try:
            s = await async_get_verify_settings(str(guild.id))
        except Exception as exc:  # bảo hiểm nếu DB lỗi
            log.error(f"[Verify] DB error in button: {exc}")
            await interaction.response.send_message(tr(gs, "verify.da_xay_ra_loi_khi"), ephemeral=True)
            return

        if not int(s.get("enabled", 0)):
            await interaction.response.send_message(
                tr(gs, "verify.tinh_nang_xac_thuc_da"), ephemeral=True
            )
            return

        member = interaction.user
        if member.bot:
            await interaction.response.send_message(tr(gs, "verify.ban_la_bot_khong_can"), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        added = []
        removed = []
        verified_ok = True

        # 1. Gán vai trò verified
        verified_role_id = s.get("verified_role_id")
        if verified_role_id:
            role = guild.get_role(int(verified_role_id))
            if role is None:
                verified_ok = False
            elif role not in member.roles:
                try:
                    await member.add_roles(role, reason=f"Verified via button ({interaction.user})")
                    added.append(role.name)
                except discord.Forbidden:
                    verified_ok = False
                    log.warning(f"[Verify] Missing perms to add role {role.name} in {guild.name}")
                except Exception as exc:
                    verified_ok = False
                    log.warning(f"[Verify] Failed to add role {role.name}: {exc}")

        if not verified_ok:
            await interaction.followup.send(
                tr(gs, "verify.khong_the_gan_vai_tro"), ephemeral=True
            )
            return

        # 2. Gỡ vai trò pending
        pending_role_id = s.get("pending_role_id")
        if pending_role_id:
            role = guild.get_role(int(pending_role_id))
            if role and role in member.roles:
                try:
                    await member.remove_roles(role, reason="Verified via button")
                    removed.append(role.name)
                except discord.Forbidden:
                    log.warning(f"[Verify] Missing perms to remove role {role.name}")
                except Exception as exc:
                    log.warning(f"[Verify] Failed to remove role {role.name}: {exc}")

        # 3. Nếu hard gate: dọn overwrite của member trên các kênh (nếu có dùng member-level).
        #    Với cơ chế pending-role, ai rời pending là được mở lại toàn quyền truyền thống.

        # 4. Log
        await _log_verify(interaction, s, added, removed)

        ok_emoji = e("zb_verified", "✅")
        await interaction.followup.send(
            tr(gs, "verify.xac_thuc_thanh_cong_chuc", ok_emoji=ok_emoji, display_name=member.display_name),
            ephemeral=True,
        )


async def _log_verify(interaction: discord.Interaction, s: dict, added: list, removed: list):
    """Gửi log xác thực tới kênh log nếu được cấu hình."""
    log_channel_id = s.get("log_channel_id")
    if not log_channel_id:
        return
    channel = interaction.guild.get_channel(int(log_channel_id))
    if not isinstance(channel, discord.TextChannel):
        return

    desc = tr(s, "verify.nguoi_dung", mention=interaction.user.mention, p3=interaction.user.id)
    if added:
        desc += f"\n**Đã thêm:** {', '.join(added)}"
    if removed:
        desc += f"\n**Đã gỡ:** {', '.join(removed)}"

    embed = discord.Embed(
        title=embed_title("zb_verified", "✅ Xác thực thành viên"),
        description=desc,
        color=discord.Color.green(),
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"Guild: {interaction.guild.name}")
    try:
        await channel.send(embed=embed)
    except discord.Forbidden:
        log.warning(f"[Verify] Missing perms to send log to {channel.name}")


# ═════════════════════════════════════════════════════════════════════════════
# ─── Cog Verify ───────────────────────────────────────────────────────────────
# ═════════════════════════════════════════════════════════════════════════════
class Verify(commands.Cog, name="Verify"):
    """Xác thực thành viên trước khi vào server."""

    def __init__(self, bot):
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        if not ctx.guild:
            return False
        # Disabling must remain available to restore hard-gate overrides/pending roles.
        # Existing manage_roles checks on the command still apply.
        if getattr(getattr(ctx, "command", None), "name", None) == "disable":
            return True
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        if not await async_is_module_enabled(str(ctx.guild.id), "verify"):
            await ctx.send(tr(gs, "verify.module_verify_dang_tat"), ephemeral=True)
            return False
        return True

    # ─── Group /verify ───────────────────────────────────────────────────────
    # P0: check PHẢI gắn trên từng lệnh con — discord.py không cho lệnh con thừa
    # hưởng check của group (core.py::Command.can_run chỉ duyệt `self.checks`),
    # nên trước đây bất kỳ ai cũng gọi được `/verify disable` hay `@Bot verify ...`.
    @commands.hybrid_group(name="verify", description="Cấu hình Verify Gate (Xác thực thành viên)")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_group(self, ctx: commands.Context):
        """Group lệnh cấu hình Verify."""
        if ctx.invoked_subcommand is None:
            await self._show_status(ctx)

    # ─── /verify status ──────────────────────────────────────────────────────
    @verify_group.command(name="status", description="Xem trạng thái Verify Gate")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_status(self, ctx: commands.Context):
        await self._show_status(ctx)

    async def _show_status(self, ctx: commands.Context):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        guild_id = str(ctx.guild.id)
        s = await async_get_verify_settings(guild_id)
        enabled = bool(int(s.get("enabled", 0)))
        hide = bool(int(s.get("hide_channels", 1)))

        ch = ctx.guild.get_channel(int(s["channel_id"])) if s.get("channel_id") else None
        vr = ctx.guild.get_role(int(s["verified_role_id"])) if s.get("verified_role_id") else None
        pr = ctx.guild.get_role(int(s["pending_role_id"])) if s.get("pending_role_id") else None

        total_overrides = len(_load_saved_overrides(s.get("saved_overrides", "[]")))

        status_emoji = e("zb_seen", "🟢") if enabled else e("zb_off", "🔴")
        embed = discord.Embed(
            title=embed_title("zb_verified", "🔐 Verify Gate"),
            color=discord.Color.green() if enabled else discord.Color.dark_grey(),
            timestamp=discord.utils.utcnow(),
        )
        state_label = tr(gs, "verify.state_bat") if enabled else tr(gs, "verify.state_tat")
        embed.add_field(
            name=tr(gs, "verify.trang_thai"),
            value=f"{status_emoji} {state_label} ({'hard gate' if hide else 'soft'})",
            inline=False,
        )
        embed.add_field(
            name=tr(gs, "verify.kenh_xac_thuc"),
            value=ch.mention if ch else tr(gs, "verify.chua_dat"),
            inline=True,
        )
        embed.add_field(
            name=tr(gs, "verify.vai_tro_da_xac_thuc"),
            value=vr.mention if vr else tr(gs, "verify.chua_dat"),
            inline=True,
        )
        embed.add_field(
            name=tr(gs, "verify.vai_tro_cho"),
            value=pr.mention if pr else tr(gs, "verify.chua_dat"),
            inline=True,
        )
        embed.add_field(
            name=tr(gs, "verify.kenh_log"),
            value=(
                ctx.guild.get_channel(int(s["log_channel_id"])).mention
                if s.get("log_channel_id")
                and isinstance(ctx.guild.get_channel(int(s["log_channel_id"])), discord.TextChannel)
                else tr(gs, "verify.chua_dat")
            ),
            inline=True,
        )
        embed.add_field(
            name=tr(gs, "verify.che_do_an_kenh"),
            value=tr(gs, "verify.bat") if hide else tr(gs, "verify.tat"),
            inline=True,
        )
        embed.add_field(
            name="Snapshot overrides",
            value=tr(gs, "verify.kenh", total_overrides=total_overrides),
            inline=True,
        )
        # Footer truoc day ep ngon ngu "vi" (tham so cung cap vao tr()) nen luon ra
        # tieng Viet ke ca khi guild dat en/zh/es. `s` o day la verify-settings (khong
        # co cot `language`) => phai doc guild settings rieng de lay ngon ngu hien thi.
        gs = await async_get_guild_settings(guild_id)
        embed.set_footer(text=tr(gs, "common.requested_by", user=ctx.author.display_name), icon_url=ctx.author.display_avatar.url)
        await ctx.send(embed=embed)

    # ─── /verify enable ──────────────────────────────────────────────────────
    @verify_group.command(name="enable", description="BẬT Verify Gate (hard gate — chỉ thấy kênh xác thực)")
    @commands.max_concurrency(1, per=commands.BucketType.guild)
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_enable(self, ctx: commands.Context):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        guild_id = str(ctx.guild.id)
        s = await async_get_verify_settings(guild_id)

        if not s.get("channel_id"):
            await ctx.send(tr(gs, "verify.hay_dat_kenh_xac_thuc"), ephemeral=True)
            return

        # A previous enable or incomplete disable still owns these originals.
        if _load_saved_overrides(s.get("saved_overrides")):
            await self._show_status(ctx)
            return

        # Tạo vai trò pending nếu chưa có
        pending_role = None
        if s.get("pending_role_id"):
            pending_role = ctx.guild.get_role(int(s["pending_role_id"]))
        if pending_role is None:
            pending_role = await self._ensure_pending_role(ctx)
            if pending_role is None:
                await ctx.send(tr(gs, "verify.khong_tao_duoc_vai_tro"), ephemeral=True)
                return
            await async_upsert_verify_settings(guild_id, pending_role_id=str(pending_role.id))

        # Áp hard gate: snapshot + set overwrite cho pending role trên mọi kênh
        ch = ctx.guild.get_channel(int(s["channel_id"]))
        if not isinstance(ch, discord.TextChannel):
            await ctx.send(tr(gs, "verify.kenh_xac_thuc_khong_hop"), ephemeral=True)
            return

        count, errors = await self._apply_hard_gate(ctx, pending_role, ch)
        if not count:
            # Không kênh nào đổi được → xoá snapshot gốc vừa ghi để lần enable sau không kẹt.
            await async_upsert_verify_settings(guild_id, saved_overrides="[]")
            await ctx.send(tr(gs, "common.error_occurred"), ephemeral=True)
            return

        await async_upsert_verify_settings(
            guild_id,
            enabled=1,
            hide_channels=1,
            saved_overrides=json.dumps(count, ensure_ascii=False),
        )

        if errors:
            await ctx.send(
                tr(gs, "verify.da_bat_verify_gate_hard", len=len(count), errors=errors),
                ephemeral=True,
            )
        else:
            await ctx.send(
                tr(gs, "verify.da_bat_verify_gate_hard_2", mention=ch.mention),
                ephemeral=True,
            )

    # ─── /verify disable ─────────────────────────────────────────────────────
    @verify_group.command(name="disable", description="TẮT Verify Gate và khôi phục overrides")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_disable(self, ctx: commands.Context):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        guild_id = str(ctx.guild.id)
        s = await async_get_verify_settings(guild_id)

        restore_count, restore_failed = await self._restore_gate(ctx)

        # Gỡ vai trò pending khỏi mọi thành viên
        removed_members = 0
        remove_failed = 0
        pending_role_id = s.get("pending_role_id")
        if pending_role_id:
            role = ctx.guild.get_role(int(pending_role_id))
            if role:
                members = [m for m in ctx.guild.members if role in m.roles]
                for m in members:
                    try:
                        await m.remove_roles(role, reason="Verify disabled")
                        removed_members += 1
                    except discord.Forbidden:
                        remove_failed += 1
                        log.warning(
                            "[Verify] Không gỡ được pending role khỏi %s trong %s",
                            m.id, ctx.guild.name,
                        )
                    except Exception as exc:
                        remove_failed += 1
                        log.warning(
                            "[Verify] Lỗi gỡ pending role khỏi %s: %s", m.id, exc
                        )

        # Nếu còn kênh khôi phục lỗi, giữ snapshot để lần disable sau thử lại;
        # xoá snapshot chỉ khi mọi kênh đã được xử lý.
        saved_overrides = "[]" if restore_failed == 0 else s.get("saved_overrides", "[]")
        await async_upsert_verify_settings(
            guild_id, enabled=0, hide_channels=0, saved_overrides=saved_overrides
        )
        if restore_failed or remove_failed:
            log.warning(
                "[Verify] disable không trọn vẹn tại guild %s: restore_failed=%d, remove_failed=%d",
                guild_id, restore_failed, remove_failed,
            )

        await ctx.send(
            tr(gs, "verify.da_tat_verify_gate_da", restore_count=restore_count, removed_members=removed_members),
            ephemeral=True,
        )

    # ─── /verify channel ─────────────────────────────────────────────────────
    @verify_group.command(name="channel", description="Đặt kênh xác thực (nơi gửi nút bấm)")
    @app_commands.describe(channel="Kênh dùng làm kênh xác thực")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_channel(self, ctx: commands.Context, channel: discord.TextChannel = None):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        guild_id = str(ctx.guild.id)
        cid = str(channel.id) if channel else None
        await async_upsert_verify_settings(guild_id, channel_id=cid)
        if channel:
            await ctx.send(tr(gs, "verify.da_dat_kenh_xac_thuc", mention=channel.mention), ephemeral=True)
        else:
            await ctx.send(tr(gs, "verify.hay_chi_dinh_kenh"), ephemeral=True)

    # ─── /verify role ────────────────────────────────────────────────────────
    @verify_group.command(name="role", description="Đặt vai trò thành viên đã xác thực")
    @app_commands.describe(role="Vai trò được gán sau khi bấm nút xác thực")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_role(self, ctx: commands.Context, role: discord.Role = None):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        guild_id = str(ctx.guild.id)
        if role is not None:
            member = getattr(ctx, "author", None) or getattr(ctx, "user", None)
            member_top = getattr(getattr(member, "top_role", None), "position", -1)
            is_owner = getattr(member, "id", None) == getattr(ctx.guild, "owner_id", None)
            bot_top = getattr(getattr(ctx.guild, "me", None), "top_role", None)
            bot_top_pos = getattr(bot_top, "position", -1)
            invalid = (
                role.is_default()
                or role.managed
                or role.position >= bot_top_pos
                or (not is_owner and role.position >= member_top)
            )
            if invalid:
                await ctx.send(tr(gs, "verify.vai_tro_khong_hop_le"), ephemeral=True)
                return
        rid = str(role.id) if role else None
        await async_upsert_verify_settings(guild_id, verified_role_id=rid)
        if role:
            await ctx.send(tr(gs, "verify.da_dat_vai_tro_xac", mention=role.mention), ephemeral=True)
        else:
            await ctx.send(tr(gs, "verify.hay_chi_dinh_vai_tro"), ephemeral=True)

    # ─── /verify pending ─────────────────────────────────────────────────────
    @verify_group.command(name="pending", description="Đặt vai trò chờ (pending) cho thành viên mới")
    @app_commands.describe(role="Vai trò đại diện cho thành viên chưa xác thực")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_pending(self, ctx: commands.Context, role: discord.Role = None):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        guild_id = str(ctx.guild.id)
        rid = str(role.id) if role else None
        await async_upsert_verify_settings(guild_id, pending_role_id=rid)
        if role:
            await ctx.send(tr(gs, "verify.da_dat_vai_tro_cho", mention=role.mention), ephemeral=True)
        else:
            await ctx.send(tr(gs, "verify.hay_chi_dinh_vai_tro"), ephemeral=True)

    # ─── /verify hide ────────────────────────────────────────────────────────
    @verify_group.command(name="hide", description="Bật/tắt chế độ ẩn kênh (hard gate)")
    @app_commands.rename(state="che_do")
    @app_commands.describe(state="Bật (hard — chỉ thấy kênh xác thực) hoặc Tắt (soft)")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_hide(self, ctx: commands.Context, state: str):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        val = state.strip().lower()
        hide = val in ("on", "bật", "true", "1", "yes")
        await async_upsert_verify_settings(str(ctx.guild.id), hide_channels=1 if hide else 0)
        if hide:
            await ctx.send(
                tr(gs, "verify.da_bat_che_do_hard"),
                ephemeral=True,
            )
        else:
            await ctx.send(
                tr(gs, "verify.da_tat_che_do_an"),
                ephemeral=True,
            )

    # ─── /verify text ────────────────────────────────────────────────────────
    @verify_group.command(name="text", description="Đặt nội dung thông điệp xác thực")
    @app_commands.describe(content="Nội dung (hỗ trợ {server})")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_text(self, ctx: commands.Context, content: str):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        await async_upsert_verify_settings(str(ctx.guild.id), verify_text=content)
        await ctx.send(tr(gs, "verify.da_dat_noi_dung_xac"), ephemeral=True)

    # ─── /verify button ──────────────────────────────────────────────────────
    @verify_group.command(name="button", description="Đặt nhãn nút xác thực")
    @app_commands.describe(label="Chữ hiển thị trên nút")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_button(self, ctx: commands.Context, label: str):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        await async_upsert_verify_settings(str(ctx.guild.id), button_label=label)
        await ctx.send(tr(gs, "verify.da_dat_nhan_nut", label=label), ephemeral=True)

    # ─── /verify panel ───────────────────────────────────────────────────────
    @verify_group.command(name="panel", description="Gửi bảng xác thực (nút bấm) vào kênh xác thực")
    @app_commands.default_permissions(manage_roles=True)
    @checks.manage_roles_only()
    async def verify_panel(self, ctx: commands.Context):
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        guild_id = str(ctx.guild.id)
        s = await async_get_verify_settings(guild_id)

        if not s.get("channel_id"):
            await ctx.send(tr(gs, "verify.hay_dat_kenh_xac_thuc_2"), ephemeral=True)
            return

        ch = ctx.guild.get_channel(int(s["channel_id"]))
        if not isinstance(ch, discord.TextChannel):
            await ctx.send(tr(gs, "verify.kenh_xac_thuc_khong_hop"), ephemeral=True)
            return

        text = (s.get("verify_text") or "Chào mừng đến với **{server}**! Bấm nút bên dưới để xác thực.").replace(
            "{server}", ctx.guild.name
        )
        label = s.get("button_label") or tr(s, "verify.nut_xac_thuc")

        embed = discord.Embed(
            title=embed_title("zb_verified", "🔐 Xác thực thành viên"),
            description=text,
            color=discord.Color.brand_green(),
            timestamp=discord.utils.utcnow(),
        )
        embed.set_footer(text=f"{ctx.guild.name} • {ctx.author.display_name}", icon_url=ctx.author.display_avatar.url)

        # Nút xác thực dùng nhãn động từ cấu hình
        view = VerifyView(self.bot, gs)
        view.children[0].label = label

        try:
            await ch.send(embed=embed, view=view)
            await ctx.send(tr(gs, "verify.da_gui_bang_xac_thuc", mention=ch.mention), ephemeral=True)
        except discord.Forbidden:
            await ctx.send(tr(gs, "verify.bot_thieu_quyen_gui_tin"), ephemeral=True)
        except Exception as exc:
            log.error(f"[Verify] panel send error: {exc}")
            await ctx.send(tr(gs, "verify.khong_gui_duoc_bang_xac"), ephemeral=True)

    # ─── Listener: on_member_join (hard gate) ───────────────────────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        guild_id = str(member.guild.id)
        if not await async_is_module_enabled(guild_id, "verify"):
            return
        try:
            s = await async_get_verify_settings(guild_id)
        except Exception as exc:
            log.error(f"[Verify] on_member_join DB error: {exc}")
            return

        if not int(s.get("enabled", 0)):
            return
        if not int(s.get("hide_channels", 1)):
            return

        # Thành viên đã có vai trò xác thực → bỏ qua
        verified_role_id = s.get("verified_role_id")
        if verified_role_id:
            vr = member.guild.get_role(int(verified_role_id))
            if vr and vr in member.roles:
                return

        pending_role_id = s.get("pending_role_id")
        if pending_role_id:
            pr = member.guild.get_role(int(pending_role_id))
            if pr:
                try:
                    await member.add_roles(pr, reason="Verify gate: member joined")
                except discord.Forbidden:
                    log.warning(f"[Verify] Missing perms to add pending role to {member} in {member.guild.name}")
                except Exception as exc:
                    log.warning(f"[Verify] add pending role failed: {exc}")

    # ─── Hard gate helpers ───────────────────────────────────────────────────
    async def _ensure_pending_role(self, ctx: commands.Context) -> discord.Role | None:
        """Tạo vai trò chờ (pending) nếu chưa tồn tại."""
        name = "Chưa xác thực"
        try:
            role = await ctx.guild.create_role(
                name=name,
                reason="Verify gate setup",
                colour=discord.Color.dark_grey(),
            )
            # Đặt vai trò ngay trên @everyone để tránh giẫm lên vai trò thường
            try:
                await role.edit(position=1, reason="Verify gate setup")
            except discord.Forbidden:
                pass
            return role
        except discord.Forbidden:
            log.warning(f"[Verify] Missing perms to create pending role in {ctx.guild.name}")
            return None
        except Exception as exc:
            log.warning(f"[Verify] create pending role failed: {exc}")
            return None

    async def _apply_hard_gate(self, ctx: commands.Context, pending_role: discord.Role, verify_channel: discord.TextChannel):
        """
        Snapshot overwrites hiện tại của pending role trên mọi kênh, sau đó:
        - Kênh verify: cho phép `view_channel`.
        - Các kênh khác: chặn `view_channel`.
        Trả về (list_snapshot_đã_áp_dụng, số kênh lỗi).

        An toàn khi crash: TOÀN BỘ snapshot được ghi vào DB một lần TRƯỚC khi sửa
        quyền kênh đầu tiên (chỉ 1 lần ghi bất kể số kênh), nên tiến trình dừng
        giữa chừng vẫn khôi phục được. Sau vòng lặp, verify_enable ghi lại danh
        sách kênh đã đổi thành công; nếu không kênh nào đổi được thì xoá snapshot.
        """
        guild = ctx.guild
        guild_id = str(guild.id)
        errors = 0

        # Pass 1: chỉ ĐỌC overwrite hiện tại — chưa thay đổi quyền nào.
        plan = []
        for channel in guild.channels:
            try:
                current = channel.overwrites_for(pending_role)
                snapshot = {
                    "channel_id": str(channel.id),
                    "target_id": str(pending_role.id),
                    "overwrite": _serialize_overwrite(current),
                }
                updated = discord.PermissionOverwrite(**(snapshot["overwrite"] or {}))
                updated.view_channel = channel.id == verify_channel.id
                plan.append((channel, snapshot, updated))
            except Exception as exc:
                errors += 1
                log.warning(f"[Verify] gate snapshot error on {getattr(channel, 'name', channel)}: {exc}")

        if plan:
            # Pass 2a: ghi snapshot gốc của tất cả kênh (1 lần duy nhất). Ghi TRƯỚC là an
            # toàn: nếu crash trước khi kênh nào bị sửa thì snapshot chứa đúng overwrite
            # gốc hiện tại → _restore_gate chỉ áp lại cùng giá trị (idempotent, vô hại);
            # còn nếu crash sau khi đã sửa thì đã có snapshot để khôi phục.
            await async_upsert_verify_settings(
                guild_id,
                saved_overrides=json.dumps([snap for _, snap, _ in plan], ensure_ascii=False),
            )

        applied = []
        for channel, snapshot, updated in plan:
            # Pass 2b: sửa quyền; kênh nào lỗi thì loại khỏi danh sách áp dụng.
            try:
                await channel.set_permissions(
                    pending_role, overwrite=updated,
                    reason="Verify gate: allow verify channel" if updated.view_channel
                    else "Verify gate: hide non-verify channels",
                )
                applied.append(snapshot)
            except discord.Forbidden:
                errors += 1
                log.warning(f"[Verify] Missing perms on channel {getattr(channel, 'name', channel)}")
            except Exception as exc:
                errors += 1
                log.warning(f"[Verify] gate error on {getattr(channel, 'name', channel)}: {exc}")

        return applied, errors

    async def _restore_gate(self, ctx: commands.Context) -> tuple[int, int]:
        """
        Khôi phục overwrites từ snapshot đã lưu trong DB.

        Mỗi entry phải khôi phục đúng role đã snapshot (`target_id`). Nếu role đó
        không còn, bỏ qua kênh — TUYỆT ĐỐI không fallback `@everyone`, vì
        `set_permissions(@everyone, overwrite=None)` sẽ xoá overwrite thật của
        @everyone và biến kênh riêng tư thành công khai.

        Trả về (số kênh khôi phục thành công, số kênh lỗi quyền/exception).
        """
        guild_id = str(ctx.guild.id)
        s = await async_get_verify_settings(guild_id)
        snapshots = _load_saved_overrides(s.get("saved_overrides", "[]"))

        restored = 0
        failed = 0
        for entry in snapshots:
            try:
                channel = ctx.guild.get_channel(int(entry["channel_id"]))
            except (KeyError, TypeError, ValueError):
                failed += 1
                continue
            if channel is None:
                continue

            target = None
            target_id = entry.get("target_id")
            if target_id:
                try:
                    target = ctx.guild.get_role(int(target_id))
                except (TypeError, ValueError):
                    target = None
            # Snapshot cũ (trước bản vá) không có target_id: chỉ dùng pending role
            # nếu nó vẫn tồn tại. Không có pending role thì bỏ qua.
            if not target_id and s.get("pending_role_id"):
                target = ctx.guild.get_role(int(s["pending_role_id"]))
            if target is None:
                log.warning(
                    "[Verify] Bỏ qua khôi phục kênh %s: role đích không còn tồn tại",
                    entry.get("channel_id"),
                )
                continue

            try:
                original = _deserialize_overwrite(entry.get("overwrite"))
                await channel.set_permissions(
                    target,
                    overwrite=original,
                    reason="Verify gate: restore overrides",
                )
                restored += 1
            except discord.Forbidden:
                failed += 1
                log.warning(f"[Verify] Missing perms to restore channel {entry.get('channel_id')}")
            except Exception as exc:
                failed += 1
                log.warning(f"[Verify] restore error on {entry.get('channel_id')}: {exc}")

        return restored, failed


async def setup(bot):
    await bot.add_cog(Verify(bot))
    # Đăng ký persistent view để nút xác thực vẫn hoạt động sau khi bot restart.
    bot.add_view(VerifyView(bot))
