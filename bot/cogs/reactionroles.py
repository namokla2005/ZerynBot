import asyncio
import logging
import re
import discord
from discord.ext import commands
import database as db
from i18n import tr

log = logging.getLogger("BotV2.ReactionRoles")

class ReactionRoles(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # One event loop: check/add has no await, so admission is atomic and never queues.
        self._button_inflight = set()

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        data = interaction.data
        if (interaction.type != discord.InteractionType.component
                or not isinstance(data, dict) or data.get("component_type") != 2
                or interaction.guild is None or interaction.user.bot
                or interaction.message is None):
            return
        custom_id = data.get("custom_id")
        if not isinstance(custom_id, str):
            return
        match = re.fullmatch(r"rr:([1-9][0-9]{0,19}):([1-9][0-9]{0,19})", custom_id)
        if match is None:
            return
        # ACK before settings, binding queries, or Discord REST. An expired ACK
        # must never cause a role mutation (nor a second initial response).
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except (discord.HTTPException, discord.InteractionResponded):
            return

        settings = {}
        values = {}
        try:
            async with asyncio.timeout(20):
                settings = await db.async_get_guild_settings(str(interaction.guild.id))
                key, values = await self._toggle_button(interaction, *match.groups())
        except discord.Forbidden:
            key = "reactionroles.button_forbidden"
        except discord.NotFound:
            key = "reactionroles.button_unavailable"
        except Exception:
            log.warning("Reaction role button failed in guild %s", interaction.guild.id, exc_info=True)
            key = "reactionroles.button_error"
        # Exactly one followup attempt: failure here must not repeat the toggle.
        try:
            await interaction.followup.send(tr(settings, key, **values), ephemeral=True)
        except discord.HTTPException:
            log.debug("Reaction role button followup unavailable", exc_info=True)

    async def _toggle_button(self, interaction, panel_id, item_id):
        guild = interaction.guild
        if not await db.async_is_module_enabled(str(guild.id), "reactionroles"):
            return "reactionroles.button_disabled", {}
        role_id = await db.async_get_reaction_role_button(
            panel_id, item_id, str(guild.id), str(interaction.channel_id),
            str(interaction.message.id))
        # The scoped resolver can expose its joined row; only role_id is authority here.
        if isinstance(role_id, dict):
            role_id = role_id.get("role_id")
        role = guild.get_role(int(role_id)) if role_id else None
        dangerous = (
            "administrator", "manage_guild", "manage_roles", "manage_channels", "manage_webhooks",
            "kick_members", "ban_members", "moderate_members", "manage_messages", "manage_threads",
            "manage_nicknames", "mute_members", "deafen_members", "move_members", "mention_everyone",
            "manage_events", "manage_expressions", "view_audit_log",
        )
        if (role is None or role.is_default() or role.managed
                or (role.tags and (role.tags.bot_id is not None or role.tags.integration_id is not None))
                or any(getattr(role.permissions, name, False) for name in dangerous)):
            return "reactionroles.button_unavailable", {}
        me = guild.me
        if me is None or not me.guild_permissions.manage_roles or me.top_role <= role:
            return "reactionroles.button_forbidden", {}
        lock_key = (guild.id, interaction.user.id, role.id)
        if lock_key in self._button_inflight or len(self._button_inflight) >= 64:
            return "reactionroles.button_busy", {}
        self._button_inflight.add(lock_key)
        try:
            # Never toggle from interaction.user or the potentially stale member cache.
            member = await guild.fetch_member(interaction.user.id)
            if member.bot:
                return "reactionroles.button_unavailable", {}
            if any(held.id == role.id for held in member.roles):
                await member.remove_roles(role, reason="Reaction Role Button")
                key = "reactionroles.button_removed"
            else:
                await member.add_roles(role, reason="Reaction Role Button")
                key = "reactionroles.button_added"
            return key, {"role": role.mention}
        finally:
            self._button_inflight.discard(lock_key)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        # Ignore bots
        if payload.member and payload.member.bot:
            return

        # Check if reaction is in a guild
        if not payload.guild_id:
            return
        if not await db.async_is_module_enabled(str(payload.guild_id), "reactionroles"):
            return

        emoji_str = str(payload.emoji)
        
        # Check database for this reaction role
        role_id = await db.async_get_reaction_role_item(str(payload.message_id), emoji_str)
        if not role_id:
            return
            
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return
            
        role = guild.get_role(int(role_id))
        if not role:
            return
            
        member = payload.member
        if not member:
            member = guild.get_member(payload.user_id)
            if not member:
                return
                
        try:
            await member.add_roles(role, reason="Reaction Role Add")
        except discord.Forbidden:
            log.warning(f"Reaction Roles: Missing permissions to add role {role.name} in {guild.name}")
        except Exception as e:
            log.warning(f"Reaction Roles: Failed to add role. {e}")

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        # Check if reaction is in a guild
        if not payload.guild_id:
            return
        if not await db.async_is_module_enabled(str(payload.guild_id), "reactionroles"):
            return

        emoji_str = str(payload.emoji)
        
        # Check database for this reaction role
        role_id = await db.async_get_reaction_role_item(str(payload.message_id), emoji_str)
        if not role_id:
            return
            
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return
            
        role = guild.get_role(int(role_id))
        if not role:
            return
            
        member = guild.get_member(payload.user_id)
        if not member:
            return
            
        if member.bot:
            return
            
        try:
            await member.remove_roles(role, reason="Reaction Role Remove")
        except discord.Forbidden:
            log.warning(f"Reaction Roles: Missing permissions to remove role {role.name} in {guild.name}")
        except Exception as e:
            log.warning(f"Reaction Roles: Failed to remove role. {e}")

async def setup(bot):
    await bot.add_cog(ReactionRoles(bot))
