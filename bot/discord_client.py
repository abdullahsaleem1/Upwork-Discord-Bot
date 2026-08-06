import discord
import logging
import asyncio
import json
import os
import re
from pathlib import Path
from datetime import datetime

from utils.text_sanitizer import sanitize_skill_list, strip_upwork_highlight_markers

logger = logging.getLogger(__name__)

class UpworkDiscordBot:
    def __init__(self, token, channel_mappings, config_path: str = "config.json", category_name: str = "upwork"):
        self.token = token
        self.channel_mappings = channel_mappings # Dict: {keyword: channel_id}
        self.config_path = str(config_path)
        self.category_name = (category_name or "upwork").strip().lower()

        # Config is updated from multiple async entry points (startup sync + channel-create event).
        # A lock keeps config.json writes serialized even though we already use atomic file replace.
        self._config_lock = asyncio.Lock()

        # We only need guild/category/channel metadata and the ability to post messages.
        # Avoid privileged intents (e.g. message_content) to keep setup simpler and safer.
        intents = discord.Intents.default()
        intents.guilds = True
        self.client = discord.Client(intents=intents)
        self._setup_events()

    def _get_default_guild(self) -> discord.Guild | None:
        if not self.client.guilds:
            return None
        return self.client.guilds[0]

    def _get_category(self, guild: discord.Guild) -> discord.CategoryChannel | None:
        try:
            for category in guild.categories:
                if (category.name or "").strip().lower() == self.category_name:
                    return category
        except Exception:
            return None
        return None

    def _derive_keyword_from_channel_name(self, channel_name: str) -> str | None:
        if not channel_name:
            return None

        # Channels are treated as the "source of truth" for keywords, because it's
        # easier for admins to create/rename channels than to edit JSON files.
        # We sanitize the derived keyword to keep it predictable and safe to store.
        name = channel_name.strip().lower()
        if name.startswith("upwork-"):
            name = name[len("upwork-"):]

        # Discord channel names are typically dash-separated; convert to spaces
        name = name.replace("-", " ")
        # Replace any other non-alphanumeric chars with spaces
        name = re.sub(r"[^a-z0-9 ]+", " ", name)
        # Collapse whitespace
        name = re.sub(r"\s+", " ", name).strip()

        if not name:
            return None
        if len(name) > 50:
            name = name[:50].rstrip()
        return name

    def _load_config(self) -> dict:
        config_file = Path(self.config_path)
        with config_file.open('r', encoding='utf-8') as f:
            return json.load(f)

    def _save_config_atomic(self, config: dict) -> None:
        config_file = Path(self.config_path)
        tmp_file = config_file.with_suffix(config_file.suffix + ".tmp")
        tmp_file.parent.mkdir(parents=True, exist_ok=True)
        with tmp_file.open('w', encoding='utf-8') as f:
            json.dump(config, f, indent=2)
        os.replace(tmp_file, config_file)

    def _keyword_exists(self, config: dict, keyword: str) -> bool:
        queries = config.get('search_queries', [])
        kw_norm = keyword.strip().lower()
        for item in queries:
            if isinstance(item, dict) and str(item.get('keyword', '')).strip().lower() == kw_norm:
                return True
        return False

    def _setup_events(self):
        @self.client.event
        async def on_ready():
            logger.info(f"Discord Bot logged in as {self.client.user}")

        @self.client.event
        async def on_guild_channel_create(channel: discord.abc.GuildChannel):
            try:
                # Only handle standard text channels
                if not isinstance(channel, discord.TextChannel):
                    return

                # Only watch channels created under the configured category
                if not channel.category or (channel.category.name or "").strip().lower() != self.category_name:
                    return

                keyword = self._derive_keyword_from_channel_name(channel.name)
                if not keyword:
                    return

                async with self._config_lock:
                    config = self._load_config()
                    if self._keyword_exists(config, keyword):
                        return

                    config.setdefault('search_queries', [])
                    config['search_queries'].append({
                        'keyword': keyword,
                        'channel_id': str(channel.id)
                    })
                    self._save_config_atomic(config)

                # Update in-memory mapping so posting works immediately
                self.channel_mappings[keyword] = str(channel.id)
                logger.info(f"[CONFIG] Added keyword from new channel #{channel.name}: {keyword}")

                # Optional confirmation message
                try:
                    await channel.send(f"Added keyword: {keyword}")
                except Exception:
                    pass

            except Exception as e:
                logger.error(f"Failed to sync new channel to config: {e}", exc_info=True)

    async def sync_keywords_from_category(self) -> dict[str, str]:
        """Scan existing text channels under the configured category and merge them into config.json.

        This enables the workflow where config.json keywords are deleted but Discord channels remain.
        """
        guild = self._get_default_guild()
        if not guild:
            logger.warning("Discord bot is not in any guilds; cannot sync keywords from category.")
            return {}

        category = self._get_category(guild)
        if not category:
            logger.info(f"No Discord category named '{self.category_name}' found in guild '{guild.name}'; skipping startup keyword sync.")
            return {}

        discovered: dict[str, str] = {}
        for channel in category.text_channels:
            keyword = self._derive_keyword_from_channel_name(channel.name)
            if not keyword:
                continue
            discovered[keyword] = str(channel.id)

        if not discovered:
            logger.info(f"No eligible text channels found under category '{self.category_name}'; skipping startup keyword sync.")
            return {}

        changed = False
        async with self._config_lock:
            config = self._load_config()

            queries = config.get('search_queries', [])
            if not isinstance(queries, list):
                queries = []
                config['search_queries'] = queries

            for keyword, channel_id in discovered.items():
                kw_norm = keyword.strip().lower()
                existing_obj = None
                for item in queries:
                    if not isinstance(item, dict):
                        continue
                    if str(item.get('keyword', '')).strip().lower() == kw_norm:
                        existing_obj = item
                        break

                if existing_obj is None:
                    queries.append({'keyword': keyword, 'channel_id': channel_id})
                    changed = True
                else:
                    if str(existing_obj.get('channel_id', '')).strip() != channel_id:
                        existing_obj['channel_id'] = channel_id
                        changed = True

            if changed:
                self._save_config_atomic(config)

        # Update in-memory mapping so posting works immediately
        self.channel_mappings.update(discovered)
        logger.info(f"[CONFIG] Startup sync discovered {len(discovered)} keyword channel(s) under category '{self.category_name}'.")
        return discovered

    async def start(self, timeout: int = 60):
        """Start the Discord bot in the background and wait until it is ready.

        Returns True when logged in, False on timeout or login failure so the
        orchestrator can degrade gracefully instead of hanging forever.
        """
        self._login_task = asyncio.create_task(self.client.start(self.token))
        elapsed = 0
        while not self.client.is_ready():
            if elapsed >= timeout:
                logger.error(f"Discord login timed out after {timeout}s; check DISCORD_TOKEN.")
                return False
            if self._login_task.done():
                exc = self._login_task.exception()
                logger.error(f"Discord login failed: {exc}")
                return False
            await asyncio.sleep(1)
            elapsed += 1
        return True

    async def ensure_keywords_channels(self, keywords):
        """
        Ensure a channel exists for each keyword.
        Returns a dictionary mapping keyword to channel ID.
        """
        if not self.client.guilds:
            logger.error("Bot is not in any Discord servers. Please invite the bot to your server first.")
            return {}

        # This bot is designed for a single-server setup, so we pick the first guild.
        # If you run it in multiple servers, you'd typically add a guild selector.
        guild = self.client.guilds[0]
        logger.info(f"Checking channels in server: {guild.name}")

        category = self._get_category(guild)
        if not category:
            logger.warning(
                f"Discord category '{self.category_name}' not found in guild '{guild.name}'. "
                "Channels will be created at the guild root."
            )
        
        updated_mappings = {}
        
        for keyword in keywords:
            # Check existing mapping
            channel_id = self.channel_mappings.get(keyword)
            channel = None
            
            if channel_id and channel_id != "000000000000000000":
                try:
                    channel = self.client.get_channel(int(channel_id))
                except Exception:
                    channel = None
            
            if not channel:
                # Try to find by name
                safe_name = f"upwork-{keyword.lower().replace(' ', '-')}"
                if category:
                    channel = discord.utils.get(category.text_channels, name=safe_name)
                if not channel:
                    channel = discord.utils.get(guild.text_channels, name=safe_name)
                
                if not channel:
                    try:
                        logger.info(f"Creating new channel for keyword: {keyword}")
                        channel = await guild.create_text_channel(
                            name=safe_name,
                            topic=f"Auto-generated for Upwork keyword: {keyword}",
                            category=category
                        )
                    except discord.Forbidden:
                        logger.error(f"❌ Permission Denied: Bot needs 'Manage Channels' to create #{safe_name}")
                        continue
                    except Exception as e:
                        logger.error(f"❌ Failed to create channel #{safe_name}: {e}")
                        continue
            
            if channel:
                updated_mappings[keyword] = str(channel.id)
                self.channel_mappings[keyword] = str(channel.id) # Update internal state

        return updated_mappings

    async def _retry_on_429(self, coro_factory, what: str, max_retries: int = 3):
        """Call an async Discord operation, retrying when rate limited (429)."""
        for attempt in range(max_retries):
            try:
                return await coro_factory()
            except discord.HTTPException as e:
                if e.status == 429:
                    retry_after = getattr(e, 'retry_after', 2)
                    logger.warning(
                        f"Discord rate limited during {what}; retrying in {retry_after:.1f}s "
                        f"(attempt {attempt + 1}/{max_retries})"
                    )
                    await asyncio.sleep(max(0, retry_after))
                    continue
                raise
        logger.error(f"Discord rate limit persisted during {what}; giving up.")
        return None

    async def post_job(self, keyword, job_data):
        """Post a job to the mapped channel and create a thread"""
        channel_id = self.channel_mappings.get(keyword)
        if not channel_id:
            logger.warning(f"No channel mapping found for keyword: {keyword}")
            return

        channel = self.client.get_channel(int_id := int(channel_id))
        if not channel:
            logger.error(f"Could not find Discord channel with ID: {channel_id}")
            return

        title = strip_upwork_highlight_markers(job_data.get('title', '')) or "Untitled job"
        description = strip_upwork_highlight_markers(job_data.get('description', ''))
        skills = sanitize_skill_list(job_data.get('skills', []), limit=5)
        client = job_data.get('client', {}) or {}
        detected_at = datetime.now().strftime('%H:%M')

        # The main channel message is intentionally short: embeds have practical size limits,
        # and keeping the channel readable matters more than posting the full description.
        embed = discord.Embed(
            title=f"🚀 New Job: {title}",
            url=job_data.get('url', ''),
            description=(description[:300] + "...") if len(description) > 300 else description,
            color=discord.Color.green(),
            timestamp=datetime.now()
        )
        embed.add_field(name="💰 Budget", value=job_data.get('budget', ''), inline=True)
        embed.add_field(name="📊 Level", value=job_data.get('level', ''), inline=True)
        embed.add_field(name="🕒 Posted", value=job_data.get('posted', ''), inline=True)
        embed.add_field(name="🕐 Detected", value=f"{detected_at} (24h)", inline=True)
        embed.add_field(name="📋 Proposals", value=job_data.get('proposals', 'N/A'), inline=True)
        embed.add_field(name="🛠️ Skills", value=", ".join(skills) if skills else "N/A", inline=False)

        # Client Info
        client_info = (
            f"{client.get('payment_verified', 'Unknown')}\n"
            f"📍 Location: {client.get('location', 'Unknown')}\n"
            f"💸 Spent: {client.get('total_spent', 'N/A')}"
        )
        embed.add_field(name="👤 Client Info", value=client_info, inline=False)

        embed.set_footer(text=f"Keyword Source: {keyword}")

        try:
            # Send main message
            message = await self._retry_on_429(lambda: channel.send(embed=embed), "channel send")
            if message is None:
                return None

            # Thread keeps the keyword channel clean while still preserving the full payload
            # (description + metadata) for anyone who wants to dig in.
            thread_name = f"Details: {title[:80]}"
            thread = await self._retry_on_429(
                lambda: message.create_thread(name=thread_name, auto_archive_duration=60),
                "thread creation",
            )
            if thread is None:
                logger.warning("Thread creation failed; job posted without thread.")
                return message

            # Post full details in thread
            full_details = (
                f"**Full Job Description**:\n"
                f"{description}\n\n"
                f"**Job Details**:\n"
                f"- Type: {job_data.get('job_type', '')}\n"
                f"- Experience Level: {job_data.get('level', '')}\n"
                f"- Duration: {job_data.get('duration', '')}\n"
                f"- Proposals: {job_data.get('proposals', '')}\n"
                f"- Budget: {job_data.get('budget', '')}\n\n"
                f"**Client Details**:\n"
                f"- Payment: {client.get('payment_verified', 'Unknown')}\n"
                f"- Location: {client.get('location', 'Unknown')}\n"
                f"- Total Spent: {client.get('total_spent', 'N/A')}\n"
                f"- Total Hires: {client.get('total_hires', 'N/A')}\n"
                f"- Jobs Posted: {client.get('jobs_posted', 'N/A')}\n"
                f"- Hire Rate: {client.get('hire_rate', 'N/A')}\n"
                f"- Member Since: {client.get('member_since', 'N/A')}\n\n"
                f"**Apply**: {job_data.get('url', '')}"
            )

            # Message limit check (2000 chars)
            if len(full_details) > 1900:
                parts = [full_details[i:i + 1900] for i in range(0, len(full_details), 1900)]
                for part in parts:
                    await self._retry_on_429(lambda: thread.send(part), "thread send")
            else:
                await self._retry_on_429(lambda: thread.send(full_details), "thread send")

            logger.info(f"✅ Posted job to Discord: {title} (Thread: {thread_name})")
            return message

        except Exception as e:
            logger.error(f"Failed to post job to Discord: {e}")
            return None

    async def close(self):
        if self.client.is_closed():
            return
        await self.client.close()
