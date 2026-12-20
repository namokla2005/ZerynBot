"""
Cog: Leveling (v2)
"""
import sys, os, time, math, random, logging
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

log = logging.getLogger("BotV2.Leveling")

import discord
from discord.ext import commands, tasks
from discord import app_commands
import checks
import config

from database import (
    async_is_module_enabled,
    async_get_leveling_settings,
    async_get_user_level,
    async_update_user_xp,
    async_add_user_xp,
    async_get_level_roles,
    async_get_top_users,
    async_get_user_rank,
    async_reset_user_xp,
    async_get_guild_settings
)
from i18n import tr
try:
    from emojis import e, embed_title, clean_title
except (ImportError, ModuleNotFoundError):
    from bot.emojis import e, embed_title, clean_title



def calc_level_from_xp(xp: int) -> int:
    return math.floor(0.1 * math.sqrt(xp))

def calc_xp_for_level(level: int) -> int:
    return int((level / 0.1) ** 2)


async def apply_level_roles(member, roles_to_add, roles_to_remove) -> list:
    """Gán role mới TRƯỚC, chỉ gỡ role cũ khi đã gán được ít nhất một role mới.

    Bản cũ gỡ role cũ trước rồi `except: pass`, nên nếu role mới nằm trên top role
    của bot (hoặc bot thiếu Manage Roles) thì user mất role cũ mà không nhận được gì.
    Trả về danh sách role đã gán thành công để nơi gọi biết có được phép gỡ role cũ.
    """
    me = getattr(member.guild, "me", None)
    if not me or not getattr(me.guild_permissions, "manage_roles", False):
        log.warning("[Leveling] Bỏ qua đổi role: bot thiếu Manage Roles tại %s", member.guild.id)
        return []

    added = []
    add_attempted = bool(roles_to_add)
    for role in roles_to_add:
        if role >= me.top_role:
            log.warning(
                "[Leveling] Bỏ qua role %s: cao hơn/xấp xỉ top role của bot tại %s",
                getattr(role, "id", role), member.guild.id,
            )
            continue
        try:
            await member.add_roles(role, reason="Level Up")
            added.append(role)
        except Exception as exc:
            log.warning("[Leveling] Không gán được role %s: %s", getattr(role, "id", role), exc)

    if add_attempted and not added:
        log.warning("[Leveling] Không gán được role mới nào — giữ nguyên role cũ cho %s", member.id)
        return []

    removable = [r for r in roles_to_remove if r < me.top_role]
    if removable:
        try:
            await member.remove_roles(*removable, reason="Level Up (remove old)")
        except Exception as exc:
            log.warning("[Leveling] Không gỡ được role cũ: %s", exc)
    return added


class Leveling(commands.Cog):
    """Hệ thống Leveling / XP cho người dùng."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.voice_xp_task.start()

    def cog_unload(self):
        self.voice_xp_task.cancel()

    async def _handle_level_up(self, member: discord.Member, old_level: int, new_level: int, settings: dict, current_channel=None):
        if new_level <= old_level:
            return
            
        guild = member.guild
        
        # Level Roles — only milestones whose role still exists on Discord count.
        level_roles = await async_get_level_roles(str(guild.id))
        valid_roles = {}
        for lvl, role_id_str in level_roles.items():
            try:
                lvl_int = int(lvl)
                role = guild.get_role(int(role_id_str))
            except (TypeError, ValueError):
                continue
            if role is not None:
                valid_roles[lvl_int] = role

        earned_roles = {lvl: role for lvl, role in valid_roles.items() if lvl <= new_level}

        def _has_role(role) -> bool:
            rid = getattr(role, "id", None)
            return any(
                (getattr(r, "id", r) == rid) if rid is not None else (r == role)
                for r in getattr(member, "roles", [])
            )

        stack_rewards = settings.get("stack_rewards", 0)
        roles_to_add = []

        if stack_rewards == 1:
            for role in earned_roles.values():
                if not _has_role(role):
                    roles_to_add.append(role)
            if roles_to_add:
                await apply_level_roles(member, roles_to_add, [])
        elif earned_roles:
            highest_lvl = max(earned_roles)
            target_role = earned_roles[highest_lvl]
            lower_roles = [
                role for lvl, role in earned_roles.items()
                if lvl != highest_lvl and _has_role(role)
            ]
            if _has_role(target_role):
                # Replacement already confirmed on the member; safe to drop lower tiers.
                if lower_roles:
                    await apply_level_roles(member, [], lower_roles)
            else:
                added = await apply_level_roles(member, [target_role], [])
                replacement_ready = any(
                    (getattr(r, "id", r) == getattr(target_role, "id", None)) if getattr(target_role, "id", None) is not None else (r == target_role)
                    for r in added
                )
                if replacement_ready and lower_roles:
                    await apply_level_roles(member, [], lower_roles)
                
        # Announcement
        channel_id = settings.get("announce_channel_id")
        channel = None
        if channel_id == "current":
            channel = current_channel
        elif channel_id:
            channel = guild.get_channel(int(channel_id))
            
        if channel:
            default_announce = f"{e('zb_levelup')} Chúc mừng {{user}} đã đạt cấp **{{level}}**!"
            msg_template = settings.get("announce_message") or default_announce
            msg = msg_template.replace("{user}", member.mention).replace("{user_name}", member.name).replace("{level}", str(new_level)).replace("{server}", guild.name)
            try:
                await channel.send(msg)
            except Exception:
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
            
        guild_id = str(message.guild.id)
        if not await async_is_module_enabled(guild_id, "leveling"):
            return
            
        settings = await async_get_leveling_settings(guild_id)
        now = time.time()
        low, high = settings.get("message_xp_min", 15), settings.get("message_xp_max", 25)
        if any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in (low, high)) or low > high:
            log.warning("[Leveling] Invalid message XP configuration for guild %s; award skipped", guild_id)
            return
        xp_gain = random.randint(low, high)
        result = await async_add_user_xp(
            guild_id, str(message.author.id), xp_gain,
            level_from_xp=calc_level_from_xp, last_message_at=now, message_cooldown=60,
        )
        if result is None:
            return
        old_level, new_level = result["old_level"], result["level"]
        
        if new_level > old_level:
            await self._handle_level_up(message.author, old_level, new_level, settings, current_channel=message.channel)

    @tasks.loop(seconds=90)
    async def voice_xp_task(self):
        """
        Quét và cấp Voice XP định kỳ mỗi 90s.
        Yêu cầu nghiêm ngặt:
        - Phòng thoại phải có ít nhất 2 THÀNH VIÊN NGƯỜI THẬT (không tính bot).
        - Cả 2 người phải đang active (không self_mute, không self_deaf, không server mute/deaf, không afk).
        - Bỏ qua kênh AFK của server (guild.afk_channel).
        - Quét cả guild.voice_channels và guild.stage_channels.
        """
        for guild in self.bot.guilds:
            try:
                guild_id = str(guild.id)

                if not await async_is_module_enabled(guild_id, "leveling"):
                    continue

                # Lấy danh sách tất cả các kênh thoại (voice + stage), bỏ qua AFK channel
                all_vcs = list(guild.voice_channels) + list(getattr(guild, "stage_channels", []))
                if guild.afk_channel:
                    all_vcs = [vc for vc in all_vcs if vc.id != guild.afk_channel.id]

                if not all_vcs:
                    continue

                settings = await async_get_leveling_settings(guild_id)
                voice_xp_gain = settings.get("voice_xp", 10)
                if type(voice_xp_gain) is not int or not 0 <= voice_xp_gain <= 2**63 - 1:
                    log.warning("[Leveling] Invalid voice XP configuration for guild %s; award skipped", guild_id)
                    continue
                if voice_xp_gain == 0:
                    continue

                now = time.time()
                eligible: list[discord.Member] = []

                for vc in all_vcs:
                    # Lọc danh sách các thành viên người thật đang active trong kênh
                    active_humans = [
                        m for m in vc.members
                        if not m.bot
                        and m.voice is not None
                        and m.voice.channel == vc
                        and not m.voice.self_mute
                        and not m.voice.self_deaf
                        and not m.voice.mute
                        and not m.voice.deaf
                        and not m.voice.afk
                    ]

                    # Bắt buộc phải có từ 2 người thật active trở lên mới cấp XP
                    if len(active_humans) >= 2:
                        eligible.extend(active_humans)

                if not eligible:
                    continue

                for member in eligible:
                    user_data = await async_get_user_level(guild_id, str(member.id))
                    last_voice_at = user_data.get("last_voice_xp_at", 0)

                    if now - last_voice_at < 80:  # buffer 10s dưới interval 90s
                        continue

                    result = await async_add_user_xp(
                        guild_id, str(member.id), voice_xp_gain,
                        level_from_xp=calc_level_from_xp, last_voice_xp_at=now,
                    )
                    new_level, old_level = result["level"], result["old_level"]

                    if new_level > old_level:
                        target_ch = member.voice.channel if (member.voice and member.voice.channel) else None
                        await self._handle_level_up(member, old_level, new_level, settings, current_channel=target_ch)
            except Exception as e:
                log.warning(f"[Leveling] voice_xp_task lỗi ở guild {getattr(guild, 'id', '?')}: {e}")
                continue

    @voice_xp_task.before_loop
    async def before_voice_xp_task(self):
        await self.bot.wait_until_ready()

    # ─── Commands ─────────────────────────────────────────────────────────────

    @commands.hybrid_command(name="rank", description="Xem cấp độ và XP của bạn hoặc người khác")
    @app_commands.describe(member="Người dùng cần xem")
    @commands.guild_only()
    async def rank(self, ctx: commands.Context, member: discord.Member = None):
        await ctx.defer()
        
        member = member or ctx.author
        guild_id = str(ctx.guild.id)
        settings = await async_get_guild_settings(guild_id)

        if member.bot:
            return await ctx.send(tr(settings, "leveling.bot_no_level"))
            
        if not await async_is_module_enabled(guild_id, "leveling"):
            return await ctx.send(tr(settings, "leveling.disabled"))

        user_data = await async_get_user_level(guild_id, str(member.id))
        rank_pos = await async_get_user_rank(guild_id, str(member.id))
        
        xp = user_data["xp"]
        level = user_data["level"]
        
        next_level_xp = calc_xp_for_level(level + 1)
        prev_level_xp = calc_xp_for_level(level)
        
        # Try to generate rank card
        try:
            try:
                from bot.card_generator import generate_rank_card
            except (ImportError, ModuleNotFoundError):
                from card_generator import generate_rank_card
            buf = await generate_rank_card(member, xp, level, rank_pos, next_level_xp, prev_level_xp)
            if buf:
                file = discord.File(fp=buf, filename="rank.png")
                return await ctx.send(file=file)
        except Exception as e:
            import logging
            logging.getLogger("BotV2").warning(f"[Leveling] Rank card error: {e}")

        # Fallback to embed
        embed = discord.Embed(title=embed_title("zb_rank", tr(settings, "leveling.rank_title", user=member.display_name)), color=config.COLOR_INFO)
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(name="Rank", value=f"#{rank_pos}", inline=True)
        embed.add_field(name="Level", value=f"{level}", inline=True)
        
        progress = xp - prev_level_xp
        total_needed = next_level_xp - prev_level_xp
        pct = int((progress / total_needed) * 100) if total_needed > 0 else 100
        
        bar_len = 20
        filled = int((pct / 100) * bar_len)
        bar = f"[{'█' * filled}{'░' * (bar_len - filled)}]"
        
        embed.add_field(name="XP", value=f"{xp} / {next_level_xp}\n`{bar}` {pct}%", inline=False)
        embed.set_footer(text=tr(settings, "leveling.nhan_tin_chat_xp_dam"))
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="leaderboard", aliases=["lb"], description="Bảng xếp hạng cấp độ của server")
    @commands.guild_only()
    async def leaderboard(self, ctx: commands.Context):
        guild_id = str(ctx.guild.id)
        settings = await async_get_guild_settings(guild_id)

        if not await async_is_module_enabled(guild_id, "leveling"):
            return await ctx.send(tr(settings, "leveling.disabled"))
            
        top_users = await async_get_top_users(guild_id, 10)
        
        if not top_users:
            return await ctx.send(tr(settings, "leveling.no_xp"))
            
        embed = discord.Embed(title=embed_title("zb_leaderboard", tr(settings, "leveling.leaderboard_title", server=ctx.guild.name)), color=config.COLOR_INFO)
        if ctx.guild.icon:
            embed.set_thumbnail(url=ctx.guild.icon.url)
            
        desc = ""
        for i, u in enumerate(top_users):
            member = ctx.guild.get_member(int(u["user_id"]))
            name = member.mention if member else f"<@{u['user_id']}>"
            
            medal = "🏅"
            if i == 0: medal = "🥇"
            elif i == 1: medal = "🥈"
            elif i == 2: medal = "🥉"
            
            desc += f"{medal} **#{i+1}** | {name} • **Lvl {u['level']}** ({u['xp']} XP)\n"
            
        embed.description = desc
        await ctx.send(embed=embed)

    # P0: check phải nằm trên TỪNG lệnh con — discord.py không cho lệnh con thừa
    # hưởng check của group (core.py::can_run chỉ duyệt `self.checks`).
    @commands.hybrid_group(name="xp", description="Quản lý XP người dùng")
    @app_commands.default_permissions(administrator=True)
    @checks.admin_only()
    async def xp(self, ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            s = await async_get_guild_settings(str(ctx.guild.id))
            await ctx.send(tr(s, "leveling.xp_usage"))

    @xp.command(name="add", description="Cộng thêm XP thưởng cho một người dùng")
    @app_commands.describe(member="Người dùng", amount="Số lượng XP cần cộng thêm")
    @app_commands.default_permissions(administrator=True)
    @checks.admin_only()
    async def xp_add(self, ctx: commands.Context, member: discord.Member, amount: int):
        s = await async_get_guild_settings(str(ctx.guild.id))
        if amount <= 0:
            return await ctx.send(tr(s, "leveling.xp_add_negative"))

        guild_id = str(ctx.guild.id)
        result = await async_add_user_xp(guild_id, str(member.id), amount, level_from_xp=calc_level_from_xp)
        new_xp, new_level = result["xp"], result["level"]
        await ctx.send(tr(s, "leveling.xp_add_success", amount=amount, mention=member.mention, new_xp=new_xp, level=new_level))

    @xp.command(name="set", description="Thiết lập XP cho một người dùng")
    @app_commands.describe(member="Người dùng", amount="Số lượng XP mới")
    @app_commands.default_permissions(administrator=True)
    @checks.admin_only()
    async def xp_set(self, ctx: commands.Context, member: discord.Member, amount: int):
        s = await async_get_guild_settings(str(ctx.guild.id))
        if amount < 0:
            return await ctx.send(tr(s, "leveling.xp_negative"))
            
        guild_id = str(ctx.guild.id)
        new_level = calc_level_from_xp(amount)
        await async_update_user_xp(guild_id, str(member.id), amount, new_level)
        
        await ctx.send(tr(s, "leveling.xp_set_success", mention=member.mention, amount=amount, level=new_level))

    @xp.command(name="reset", description="Khôi phục XP của một người dùng về 0")
    @app_commands.describe(member="Người dùng")
    @app_commands.default_permissions(administrator=True)
    @checks.admin_only()
    async def xp_reset(self, ctx: commands.Context, member: discord.Member):
        s = await async_get_guild_settings(str(ctx.guild.id))
        guild_id = str(ctx.guild.id)
        await async_reset_user_xp(guild_id, str(member.id))
        await ctx.send(tr(s, "leveling.xp_reset_success", mention=member.mention))

async def setup(bot: commands.Bot):
    await bot.add_cog(Leveling(bot))
