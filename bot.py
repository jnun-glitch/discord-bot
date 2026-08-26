"""ScratchAI Discord Bot – modularer Loader.

Phase 1: Monolith in core/-Module und cogs/ aufgeteilt.
Events & Orchestrierung bleiben hier; Fachlogik liegt in core/, Commands in cogs/.
"""
import sys
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BOT_DIR))

import discord
from discord import app_commands
from discord.ext import commands

from core.config import DISCORD_TOKEN, WEBAPP_URL
from core.logging import logger
from core.db import init_db, get_guild_config
from core.ai import _init_ai_sync, _ai_recovery_loop
from core.modes import _mode_check
from core.roles import PROTECTED_ROLE_NAMES, STAFF_ROLE_HIERARCHY, ensure_staff_channels, apply_channel_permissions
from core.channelnames import find_channel
from core.linking import poll_pending_links
from core.tasks import reminder_check_loop, member_snapshot_loop, backup_loop, heartbeat_loop
from core.views import TicketView, WelcomeRoleView, SchematicsPanel, SupportView, RulesGateView
from core.messaging import handle_message
from core.images import make_welcome_card_async
from core.callback import start_callback_server
from cogs.dashboard import start_dashboard
from threading import Thread

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

COGS = [
    'cogs.verify',
    'cogs.tickets',
    'cogs.community',
    'cogs.ai',
    'cogs.moderation',
    'cogs.admin',

    'cogs.fun',

    'cogs.music',

    'cogs.serverconfig',

    'cogs.stats',

    'cogs.schematics',

    'cogs.automod',
    'cogs.giveaways',
    'cogs.reactionroles',
    'cogs.rulesgate',
    'cogs.audit',
    'cogs.msgconfig',
    'cogs.afk',
    'cogs.counting',
    'cogs.tags',
    'cogs.userinfo',
    'cogs.birthdays',
    'cogs.vcprotect',
    'cogs.permlock',
    'cogs.nuke',
    'cogs.inv',
    'cogs.un',
    'cogs.dashboard',
    'cogs.help',
    'cogs.info',
    'cogs.levelroles',
    'cogs.private_vc',
    'cogs.starboard',
    'cogs.mcstatus',
]

class ScratchBot(commands.Bot):
    async def setup_hook(self):
        for cog in COGS:
            try:
                await self.load_extension(cog)
                logger.info(f'Cog geladen: {cog}')
            except Exception as e:
                logger.error(f'Cog {cog} fehlgeschlagen: {e}')
        await self._sync_commands()

    async def _sync_commands(self):
        """Sync slash commands on startup with rate-limit protection."""
        import time
        import pathlib
        lock_file = pathlib.Path(__file__).parent / '.sync_lock'
        now = time.time()
        try:
            if lock_file.exists():
                last = float(lock_file.read_text().strip())
                if now - last < 60:
                    logger.info('Skipping sync (last sync < 1min ago)')
                    return
        except Exception as e:
            logger.warning(f'Sync-Lock lesen fehlgeschlagen: {e}')
        try:
            synced = await self.tree.sync()
            lock_file.write_text(str(now))
            logger.info(f'{len(synced)} Slash Commands synced')
        except Exception as e:
            logger.error(f'Sync failed: {e}')


bot = ScratchBot(command_prefix=['/', '>', '!'], intents=intents)
bot.tree.interaction_check = _mode_check


# ── Events ─────────────────────────────────────────────────────────────────────
@bot.event
async def on_ready():
    logger.info(f'Bot logged in as {bot.user} (ID: {bot.user.id})')
    logger.info(f'Guilds: {len(bot.guilds)}')
    if not hasattr(bot, '_db_initialized'):
        init_db()
        bot._db_initialized = True
    bot.add_view(TicketView(0, 0))
    bot.add_view(WelcomeRoleView())
    bot.add_view(SchematicsPanel())
    bot.add_view(SupportView())
    bot.add_view(RulesGateView())
    try:
        from cogs.private_vc import PrivateVCPanelView
        bot.add_view(PrivateVCPanelView(bot))
    except Exception as e:
        logger.warning(f'Private-VC-Panel-View nicht registriert: {e}')
    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.playing,
            name='Scratch GameDev AI | /help'
        )
    )
    Thread(target=_init_ai_sync, daemon=True).start()
    logger.info('AI systems loading in background...')
    # Staff-Kanäle sicherstellen (staff-movements + bad-word-log)
    for g in bot.guilds:
        try:
            created = await ensure_staff_channels(g)
            if created:
                logger.info(f'Staff-Kanäle erstellt in {g.name}: {created}')
        except Exception as e:
            logger.warning(f'ensure_staff_channels fehlgeschlagen für {g.name}: {e}')
    # Bot-Rollen-Hierarchie reparieren (403 bei Rollenvergabe vermeiden)
    for g in bot.guilds:
        try:
            from core.roles import ensure_bot_role_hierarchy
            moved = await ensure_bot_role_hierarchy(g)
            if moved:
                logger.info(f'Bot-Rollen-Hierarchie repariert in {g.name}: {moved}')
            else:
                bot_top = g.me.top_role
                member = discord.utils.get(g.roles, name='Member')
                logger.info(
                    f'Bot-Rolle Check in {g.name}: Bot-Top `{bot_top.name}` Position {bot_top.position}, '
                    f'Member Position {member.position if member else None}'
                )
        except Exception as e:
            logger.warning(f'ensure_bot_role_hierarchy fehlgeschlagen für {g.name}: {e}')
    # Kanal-Berechtigungen konsistent setzen
    for g in bot.guilds:
        try:
            changed = await apply_channel_permissions(g)
            if changed:
                logger.info(f'Berechtigungen aktualisiert in {g.name}: {len(changed)} Kanäle')
        except Exception as e:
            logger.warning(f'apply_channel_permissions fehlgeschlagen für {g.name}: {e}')
    # Auto-Recovery starten
    bot.loop.create_task(_ai_recovery_loop(bot))
    logger.info('AI recovery loop started...')
    if WEBAPP_URL:
        if not hasattr(bot, '_link_task') or bot._link_task.done():
            bot._link_task = bot.loop.create_task(poll_pending_links(bot))
            logger.info('Link polling started...')
    else:
        logger.info('Link polling skipped (no WEBAPP_URL)')
    if not hasattr(bot, '_reminder_task') or bot._reminder_task.done():
        bot._reminder_task = bot.loop.create_task(reminder_check_loop(bot))
        logger.info('Reminder loop started...')
    if not hasattr(bot, '_snapshot_task') or bot._snapshot_task.done():
        bot._snapshot_task = bot.loop.create_task(member_snapshot_loop(bot))
        logger.info('Member snapshot loop started...')
    if not hasattr(bot, '_backup_task') or bot._backup_task.done():
        bot._backup_task = bot.loop.create_task(backup_loop(bot))
        logger.info('Auto-Backup loop started...')
    if not hasattr(bot, '_heartbeat_task') or bot._heartbeat_task.done():
        bot._heartbeat_task = bot.loop.create_task(heartbeat_loop(bot))
        logger.info('Heartbeat loop started...')
    # Dashboard starten
    if not hasattr(bot, '_dashboard_started'):
        Thread(target=start_dashboard, args=(bot,), daemon=True).start()
        bot._dashboard_started = True
    # Neue Updates automatisch in die updates-Kanäle posten
    try:
        from core.updates import get_pending_commits_async, post_updates_to_channels
        pending = await get_pending_commits_async(15)
        if pending:
            channels = await post_updates_to_channels(bot, pending)
            logger.info(f'{len(pending)} Updates in {channels} updates-Kanäle gepostet')
        else:
            logger.info('Keine neuen Updates zu posten.')
    except Exception as e:
        logger.warning(f'Update-Post beim Start fehlgeschlagen: {e}')
    logger.info('Bot ready! All systems online.')


# ── Auto-Role + Welcome Message ──────────────────────────────────────────────
@bot.event
async def on_member_join(member):
    logger.info(f'Member joined: {member} in {member.guild.name}')

    # Bot-Hinzufügung im Updates-Kanal loggen (wie Staff-Movements)
    if member.bot:
        try:
            from datetime import datetime, timezone
            updates_ch = find_channel(member.guild, 'updates')
            if updates_ch:
                # Wer hat den Bot hinzugefügt? (Audit-Log)
                added_by = None
                try:
                    async for entry in member.guild.audit_logs(limit=10, action=discord.AuditLogAction.bot_add):
                        if entry.target.id == member.id:
                            added_by = entry.user
                            break
                except Exception as e:
                    logger.warning(f'Bot-Add: Audit-Log abrufen fehlgeschlagen: {e}')
                name_str = f'{member.name}' if member.discriminator == '0' else f'{member.name}#{member.discriminator}'
                embed = discord.Embed(
                    title='🤖 Bot hinzugefügt',
                    description=f'**{name_str}** wurde zum Server hinzugefügt.',
                    color=discord.Color.blue(),
                    timestamp=datetime.now(timezone.utc)
                )
                embed.set_thumbnail(url=member.display_avatar.url)
                embed.add_field(name='Bot-ID', value=str(member.id), inline=True)
                embed.add_field(name='Account erstellt', value=f'<t:{int(member.created_at.timestamp())}:R>', inline=True)
                if added_by:
                    embed.set_footer(text=f'Hinzugefügt von {added_by.display_name}')
                await updates_ch.send(embed=embed)
        except Exception as e:
            logger.warning(f'Bot-Add-Logging fehlgeschlagen: {e}')

    # Rules Gate: Neue User bekommen die Member-Rolle erst nach Regeln-Akzeptanz
    gate_active = False
    try:
        from core.db import get_rules_gate
        gate = get_rules_gate(member.guild.id)
        gate_active = bool(gate.get('enabled'))
    except Exception as e:
        logger.warning(f'Rules-Gate-Check fehlgeschlagen für {member.guild.name}: {e}')

    member_role = discord.utils.get(member.guild.roles, name='Member')
    if member_role and not gate_active:
        try:
            await member.add_roles(member_role, reason='Auto-Role on join')
            logger.info(f'Auto-Role @Member given to {member}')
        except Exception as e:
            logger.error(f'Auto-Role failed: {e}')
    elif gate_active:
        logger.info(f'Rules Gate aktiv: {member} bekommt Member-Rolle erst nach Regeln-Akzeptanz')
    welcome_ch = None
    try:
        cfg = get_guild_config(member.guild.id)
        if cfg.get('welcome_channel_id'):
            welcome_ch = member.guild.get_channel(int(cfg['welcome_channel_id']))
    except Exception as e:
        logger.warning(f'Welcome-Channel-Lookup fehlgeschlagen: {e}')
    if welcome_ch is None:
        welcome_ch = find_channel(member.guild, 'willkommen')
    if welcome_ch:
        member_count = member.guild.member_count
        from core.db import format_msg
        title = format_msg(member.guild.id, 'welcome_title',
                           name=member.display_name, mention=member.mention,
                           server=member.guild.name, count=member_count)
        desc = format_msg(member.guild.id, 'welcome_desc',
                          name=member.display_name, mention=member.mention,
                          server=member.guild.name, count=member_count)
        embed = discord.Embed(
            title=title,
            description=desc,
            color=discord.Color.green()
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(name='Member', value=f'#{member_count}', inline=True)
        embed.add_field(name='Tipps', value='/help für alle Commands', inline=True)
        embed.set_footer(text=f'Willkommen beim # {member_count} Mitglied!')
        try:
            await welcome_ch.send(embed=embed)
            card = await make_welcome_card_async(member, member_count, member.guild.name)
            if card:
                await welcome_ch.send(file=discord.File(card, filename='welcome.png'))
            roles_msg = format_msg(member.guild.id, 'welcome_roles_msg',
                                   name=member.display_name, mention=member.mention,
                                   server=member.guild.name, count=member_count)
            view = WelcomeRoleView()
            await welcome_ch.send(roles_msg, view=view)
        except Exception as e:
            logger.error(f'Welcome message failed: {e}')


# ── Owner-Protect: Auto-Invite wenn Owner gekickt wird ────────────────────────
@bot.event
async def on_member_remove(member):
    from core.config import OWNER_ID
    if member.id != OWNER_ID:
        return

    guild = member.guild
    logger.warning(f'OWNER kicked from {guild.name}! Creating invite...')

    try:
        # Create instant invite (max 7 days, 1 use)
        channel = guild.text_channels[0]
        invite = await channel.create_invite(max_age=604800, max_uses=1, reason='Owner-Protect: Auto-Invite')

        # Try to DM the owner
        try:
            user = await bot.fetch_user(OWNER_ID)
            await user.send(
                f'⚠️ **Du wurdest aus {guild.name} gekickt!**\n\n'
                f'🔗 **Hier ist ein neuer Invite:**\n{invite.url}\n\n'
                f'Link gültig für 7 Tage oder 1 Nutzung.'
            )
            logger.info(f'Owner-Protect: Invite DM gesendet an {user}')
        except Exception as e:
            logger.error(f'Owner-Protect: DM fehlgeschlagen: {e}')

    except Exception as e:
        logger.error(f'Owner-Protect: Invite erstellen fehlgeschlagen: {e}')


# ── Rollen-Schutz + Staff-Movements ────────────────────────────────────────────
@bot.event
async def on_member_update(before, after):
    if before.roles == after.roles:
        return

    added_roles = set(after.roles) - set(before.roles)
    removed_roles = set(before.roles) - set(after.roles)

    # Nur 1 Rolle pro Aktion erlaubt
    changed = added_roles | removed_roles
    assignable = {r for r in changed if not r.is_bot_managed() and r.name != '@everyone'}
    if len(assignable) > 1:
        try:
            for role in assignable:
                if role in added_roles:
                    await after.remove_roles(role, reason='Staff-Movements: Nur 1 Rolle pro Aktion erlaubt')
                elif role in removed_roles:
                    await after.add_roles(role, reason='Staff-Movements: Nur 1 Rolle pro Aktion erlaubt')
        except Exception as e:
            logger.warning(f'Staff-Movements: Rollen-Reset fehlgeschlagen: {e}')
        log_ch = find_channel(after.guild, 'staff-movements')
        if log_ch:
            embed = discord.Embed(
                title='⛔ Rollen-Änderung abgelehnt',
                description=f'{after.mention}: Nur **eine Rolle** pro Aktion erlaubt.\nÄnderung wurde rückgängig gemacht.',
                color=discord.Color.red()
            )
            await log_ch.send(embed=embed)
        return

    # Audit-Log: Wer hat die Änderung durchgeführt?
    changer = None
    try:
        async for entry in after.guild.audit_logs(limit=10, action=discord.AuditLogAction.member_role_update):
            if entry.target.id == after.id:
                changer = entry.user
                break
    except Exception as e:
        logger.warning(f'Staff-Movements: Audit-Log abrufen fehlgeschlagen: {e}')

    # Staff-Movements: Rollenänderung loggen (Promoted / Demoted)
    try:
        log_ch = find_channel(after.guild, 'staff-movements')
        if log_ch and (added_roles or removed_roles):
            for role in added_roles:
                if role.is_bot_managed() or role.name == '@everyone':
                    continue
                old_highest = max((r for r in before.roles if r != before.guild.default_role and not r.is_bot_managed()),
                                  key=lambda r: r.position, default=None)
                if old_highest and old_highest.name.lower() == role.name.lower():
                    continue
                old_name = old_highest.name if old_highest else '@everyone'
                embed = discord.Embed(
                    title='⬆️ Promoted',
                    description=f'{after.mention} wurde von **{old_name}** zu **{role.name}** befördert.',
                    color=discord.Color.green()
                )
                embed.set_thumbnail(url=after.display_avatar.url)
                if changer and not changer.bot:
                    embed.set_footer(text=f'Von {changer.display_name}')
                await log_ch.send(embed=embed)
            for role in removed_roles:
                if role.is_bot_managed() or role.name == '@everyone':
                    continue
                new_highest = max((r for r in after.roles if r != after.guild.default_role and not r.is_bot_managed()),
                                  key=lambda r: r.position, default=None)
                new_name = new_highest.name if new_highest else '@everyone'
                embed = discord.Embed(
                    title='⬇️ Demoted',
                    description=f'{after.mention} wurde von **{role.name}** zu **{new_name}** degradiert.',
                    color=discord.Color.red()
                )
                embed.set_thumbnail(url=after.display_avatar.url)
                if changer and not changer.bot:
                    embed.set_footer(text=f'Von {changer.display_name}')
                await log_ch.send(embed=embed)
    except Exception as e:
        logger.warning(f'Staff-Movements: Log-Embed senden fehlgeschlagen: {e}')

    if not added_roles:
        return

    # Hierarchie-Prüfung: Changer darf keine höhere Rolle vergeben als seine eigene
    if changer and not changer.bot and not changer.guild_permissions.administrator:
        changer_highest_pos = max((r.position for r in changer.roles if r != changer.guild.default_role), default=0)
        for role in added_roles:
            if role.position >= changer_highest_pos:
                try:
                    await after.remove_roles(role, reason='Staff-Movements: Hierarchie-Verletzung')
                except Exception as e:
                    logger.warning(f'Staff-Movements: Rolle nicht entfernt: {e}')
                log_ch = find_channel(after.guild, 'staff-movements')
                if log_ch:
                    embed = discord.Embed(
                        title='⛔ Rollen-Änderung abgelehnt',
                        description=f'{changer.mention} kann **{role.name}** nicht vergeben – die eigene Rolle ist nicht hoch genug.',
                        color=discord.Color.red()
                    )
                    await log_ch.send(embed=embed)
                return

    # Geschützte Rollen: Nur Admins/Owner dürfen diese vergeben
    for role in added_roles:
        if role.name in PROTECTED_ROLE_NAMES:
            log_ch = find_channel(after.guild, 'admin-log')
            try:
                async for entry in after.guild.audit_logs(limit=5, action=discord.AuditLogAction.member_role_update):
                    if entry.target.id == after.id:
                        if entry.user.bot or entry.user.guild_permissions.administrator:
                            return
                        try:
                            await after.remove_roles(role, reason='Rollen-Schutz: Nur Admins dürfen geschützte Rollen vergeben')
                            if log_ch:
                                embed = discord.Embed(
                                    title='🛡️ Rollen-Schutz',
                                    description=f'{entry.user.mention} hat {after.mention} die Rolle **{role.name}** gegeben.\nRolle wurde entfernt (kein Admin).',
                                    color=discord.Color.orange()
                                )
                                await log_ch.send(embed=embed)
                        except Exception as e:
                            logger.warning(f'Rollen-Schutz: Rolle {role.name} entfernen fehlgeschlagen: {e}')
                        return
            except Exception as e:
                logger.warning(f'Rollen-Schutz: Audit-Log abrufen fehlgeschlagen: {e}')


@bot.event
async def on_message_edit(before, after):
    if before.author.bot:
        return
    await bot.process_commands(after)


@bot.event
async def on_message_delete(message):
    if message.author.bot:
        return
    if not message.guild:
        return
    log_ch = find_channel(message.guild, 'admin-log')
    if log_ch and message.content:
        embed = discord.Embed(
            title='Nachricht gelöscht',
            description=message.content[:1000],
            color=discord.Color.red(),
            timestamp=message.created_at
        )
        embed.set_author(name=f'{message.author} ({message.author.id})')
        embed.add_field(name='Channel', value=message.channel.mention, inline=True)
        try:
            await log_ch.send(embed=embed)
        except Exception as e:
            logger.warning(f'Delete-Log: Embed senden fehlgeschlagen: {e}')


@bot.event
async def on_message(message):
    await handle_message(bot, message)


# ── Error Handler ──────────────────────────────────────────────────────────────
_error_handler_active = set()


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    iid = interaction.id
    if iid in _error_handler_active:
        return
    _error_handler_active.add(iid)
    try:
        logger.error(f'Command error: {error}')
        if interaction.response.is_done():
            return
        from core.db import format_msg
        guild_id = interaction.guild_id or 0
        safe_msg = format_msg(guild_id, 'error_msg')
        if isinstance(error, app_commands.CommandOnCooldown):
            safe_msg = format_msg(guild_id, 'cooldown_msg', seconds=f'{error.retry_after:.1f}')
        elif isinstance(error, app_commands.MissingPermissions):
            safe_msg = format_msg(guild_id, 'no_perm_msg')
        elif isinstance(error, app_commands.BotMissingPermissions):
            safe_msg = format_msg(guild_id, 'bot_missing_perm_msg')
        await interaction.response.send_message(safe_msg, ephemeral=True)
    except Exception as e:
        logger.error(f'Error-Handler selbst fehlgeschlagen: {e}')
    finally:
        _error_handler_active.discard(iid)


# ── Bot starten ────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    if not DISCORD_TOKEN:
        logger.warning('DISCORD_TOKEN not set - bot will not start')
    else:
        Thread(target=start_callback_server, args=(5681,), daemon=True).start()
        bot.run(DISCORD_TOKEN)
