import aiohttp
import asyncio
import logging
import re

from typing import Callable, Awaitable, List
from dataclasses import dataclass

from src.core.base import MigrationContext

logger = logging.getLogger(__name__)

@dataclass
class HistoricalEmoji:
    id: int
    name: str
    animated: bool = False
    recovery_url: str | None = None

EMOJI_PATTERN = re.compile(
    r'<(a?):([A-Za-z0-9_]{2,32}):(\d+)>'
)

async def discover_historical_emojis(context):

    reader = context.discord_reader

    if not hasattr(reader, "fetch_global_message_history"):
        return []

    discovered = {}

    logger.info("Scanning backup message history for historical emojis...")

    async for message in reader.fetch_global_message_history():
        content = getattr(message, "content", "") or ""

        for animated, name, emoji_id in EMOJI_PATTERN.findall(content):
            emoji_id = int(emoji_id)

            if emoji_id not in discovered:
                discovered[emoji_id] = HistoricalEmoji(
                    id=emoji_id,
                    name=name,
                    animated=bool(animated),
                )
            elif animated:
                discovered[emoji_id].animated = True

    existing = await reader.get_emojis()
    existing_ids = {int(e.id) for e in existing}
    historical = [emoji for emoji_id, emoji in discovered.items() if emoji_id not in existing_ids]

    logger.info("Found %d historical emojis absent from server_assets.", len(historical))

    return historical


async def download_historical_emoji(emoji_id: int, animated: bool) -> bytes:

    extensions = ["gif", "webp"] if animated else ["webp", "png"]

    last_error = None

    timeout = aiohttp.ClientTimeout(total=20)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        for extension in extensions:
            url = f"https://cdn.discordapp.com/emojis/{emoji_id}.{extension}"

            try:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.read()
                        if data:
                            return data
                    else:
                        last_error = f"HTTP {response.status}"

            except Exception as exc:
                last_error = exc

    raise RuntimeError(f"Could not recover Discord emoji {emoji_id}: {last_error}")

async def sync_assets_state(context: MigrationContext):
    """
    Scans Fluxer for emojis and stickers matching Discord names and updates state file mappings.
    """
    logger.info("Synchronizing asset mappings (emojis/stickers) with Fluxer...")
    discord_emojis = await context.discord_reader.get_emojis()
    discord_stickers = await context.discord_reader.get_stickers()
    
    fluxer_emojis = await context.fluxer_writer.client.get_guild_emojis(context.config.fluxer_server_id)
    fluxer_stickers = await context.fluxer_writer.client.get_guild_stickers(context.config.fluxer_server_id)
    
    # Build name -> id maps and ID sets for Fluxer for fast lookup
    fluxer_emoji_map = {e.get("name"): e.get("id") for e in fluxer_emojis if e.get("name")}
    fluxer_sticker_map = {s.get("name"): s.get("id") for s in fluxer_stickers if s.get("name")}
    fluxer_emoji_ids = {str(e.get("id")) for e in fluxer_emojis}
    fluxer_sticker_ids = {str(s.get("id")) for s in fluxer_stickers}
    
    updates = 0
    removals = 0
    
    # 1. Verify and Sync Emojis
    for emoji in discord_emojis:
        discord_id = str(emoji.id)
        fluxer_id = context.state.get_fluxer_emoji_id(discord_id)
        
        if fluxer_id:
            if str(fluxer_id) not in fluxer_emoji_ids:
                context.state.remove_emoji_mapping(discord_id)
                removals += 1
        elif emoji.name in fluxer_emoji_map:
            context.state.set_emoji_mapping(discord_id, fluxer_emoji_map[emoji.name])
            updates += 1
                
    # 2. Verify and Sync Stickers
    for sticker in discord_stickers:
        discord_id = str(sticker.id)
        fluxer_id = context.state.get_fluxer_sticker_id(discord_id)
        
        if fluxer_id:
            if str(fluxer_id) not in fluxer_sticker_ids:
                context.state.remove_sticker_mapping(discord_id)
                removals += 1
        elif sticker.name in fluxer_sticker_map:
            context.state.set_sticker_mapping(discord_id, fluxer_sticker_map[sticker.name])
            updates += 1
                
    if updates > 0 or removals > 0:
        logger.info(f"Asset sync: {updates} mapped, {removals} stale mappings removed")


async def migrate_emojis(context: MigrationContext, progress_callback: Callable[[str, str, int, int], Awaitable[None]] | None = None, types_to_include: List[str] = ["Emoji", "Sticker"], force: bool = False) -> dict[str, dict[str, str]]:
    """Copies custom emojis and stickers.
    
    Args:
        force: If True, skip state cache and re-copy even if already migrated.
        
    Returns:
        A dictionary containing dicts of cloned asset names to their new IDs by type: {"Emoji": {"name": "id", ...}, "Sticker": {"name": "id", ...}}
    """
    objs = []
    if "Emoji" in types_to_include:
        emojis = await context.discord_reader.get_emojis()
        objs.extend([(e, "Emoji") for e in emojis])
        historical_emojis = await discover_historical_emojis(context)
        objs.extend([(emoji, "Emoji") for emoji in historical_emojis])
    if "Sticker" in types_to_include:
        stickers = await context.discord_reader.get_stickers()
        objs.extend([(s, "Sticker") for s in stickers])
        
    if not force:
        objs = [(obj, obj_type) for obj, obj_type in objs if not (
            context.state.get_fluxer_emoji_id(str(obj.id)) if obj_type == "Emoji" else context.state.get_fluxer_sticker_id(str(obj.id))
        )]
        fluxer_emojis = await context.fluxer_writer.client.get_guild_emojis(context.config.fluxer_server_id)
        fluxer_stickers = await context.fluxer_writer.client.get_guild_stickers(context.config.fluxer_server_id)

        existing_emoji_ids = {str(e["id"]) for e in fluxer_emojis}
        existing_sticker_ids = {str(s["id"]) for s in fluxer_stickers}

        filtered_objs = []

        for obj, obj_type in objs:
            if obj_type == "Emoji":
                mapped_id = context.state.get_fluxer_emoji_id(str(obj.id))
                if mapped_id and str(mapped_id) in existing_emoji_ids:
                    continue
            else:
                mapped_id = context.state.get_fluxer_sticker_id(str(obj.id))
                if mapped_id and str(mapped_id) in existing_sticker_ids:
                    continue

            filtered_objs.append((obj, obj_type))

        objs = filtered_objs

    total = len(objs)
    cloned_assets: dict[str, dict[str, str]] = {"Emoji": {}, "Sticker": {}}
    
    logger.info(f"Migrating {total} assets to Fluxer (Types: {', '.join(types_to_include)})...")

    for idx, (obj, obj_type) in enumerate(objs):
        if not context.is_running:
            logger.warning("Asset migration interrupted.")
            break
            
        try:
            if obj_type == "Emoji":
                logger.debug(f"Migrating emoji: {obj.name}")
                img_data = await context.discord_reader.download_emoji(obj)
                fluxer_id = await context.fluxer_writer.create_emoji(
                    name=obj.name,
                    image_bytes=img_data
                )
                if isinstance(obj, HistoricalEmoji):
                    img_data = await download_historical_emoji(obj.id, obj.animated)
                else:
                    img_data = await context.discord_reader.download_emoji(obj)

                    if not img_data:
                        img_data = await download_historical_emoji(obj.id, getattr(obj, "animated", False))

                if not img_data: raise RuntimeError("Emoji image is empty")

                logger.info("Uploading historical emoji '%s' (Discord ID: %s, animated: %s)", obj.name, obj.id, obj.animated)

                fluxer_id = await context.fluxer_writer.create_emoji(name = obj.name, image_bytes = img_data)

                if fluxer_id:
                    context.state.set_emoji_mapping(str(obj.id), fluxer_id)
                    cloned_assets["Emoji"][obj.name] = fluxer_id
                    logger.info("Uploaded historical emoji '%s': Discord ID %s -> Fluxer ID %s", obj.name, obj.id, fluxer_id)
            else:
                logger.debug(f"Migrating sticker: {obj.name}")
                img_data = await context.discord_reader.download_sticker(obj)
                fluxer_id = await context.fluxer_writer.create_sticker(
                    name=obj.name,
                    image_bytes=img_data
                )
                if fluxer_id:
                    context.state.set_sticker_mapping(str(obj.id), fluxer_id)
                    cloned_assets["Sticker"][obj.name] = fluxer_id
        except Exception as e:
            logger.error(f"Error downloading/uploading {obj_type.lower()} {obj.name}: {e}")
        
        if progress_callback: await progress_callback(obj.name, obj_type, idx + 1, total)
        
    return cloned_assets
