import asyncio
import io
import os
import re

import discord
import httpx
from dotenv import load_dotenv
from playwright.async_api import async_playwright

load_dotenv()

# ============================================================
# Constants
# ============================================================

THREADS_REGEX = re.compile(
    r'https?://(www\.)?threads\.(net|com)/@[^\s/]+/post/[a-zA-Z0-9_\-]+(\?[^\s]*)?'
)

GOTO_TIMEOUT_MS = 8000
VIDEO_DOWNLOAD_LIMIT = 8 * 1024 * 1024  # 8 MB — Discord attachment limit
MAX_CONCURRENT_SCRAPES = 3
# Max time (seconds) to poll for a video URL after detecting video elements.
VIDEO_POLL_TIMEOUT = 3.0
VIDEO_POLL_INTERVAL = 0.5

USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36'
)

# ============================================================
# Discord client initialization
# ============================================================

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

# ============================================================
# Browser lifecycle
# ============================================================

_playwright = None
_browser = None
_browser_lock = asyncio.Lock()
_scrape_semaphore = asyncio.Semaphore(MAX_CONCURRENT_SCRAPES)


async def ensure_browser():
    global _playwright, _browser
    async with _browser_lock:
        if _playwright is None:
            _playwright = await async_playwright().start()
        if _browser is None or not _browser.is_connected():
            _browser = await _playwright.chromium.launch(headless=True)
        return _browser


# ============================================================
# Threads metadata scraper
# ============================================================

_SCRAPE_JS = """
() => {
    const getMeta = (attribute, name) => {
        const el = document.head.querySelector(`meta[${attribute}="${name}"]`);
        return el?.getAttribute('content')?.trim() || null;
    };

    const candidateVideos = Array.from(document.querySelectorAll('video'));
    const videoPlayerMarkers = Array.from(document.querySelectorAll('[role="group"], [aria-label]'))
        .filter(el => (el.getAttribute('aria-label') || '').toLowerCase().includes('video player'));

    let author = null;
    const rawTitle = getMeta('property', 'og:title');
    if (rawTitle) {
        author = rawTitle.replace(/ on Threads.*$/, '').trim();
    }

    return {
        author,
        description:
            getMeta('property', 'og:description') ||
            getMeta('name', 'description') ||
            null,
        image:
            getMeta('property', 'og:image') ||
            getMeta('name', 'twitter:image') ||
            null,
        video:
            getMeta('property', 'og:video') ||
            getMeta('property', 'og:video:url') ||
            getMeta('name', 'twitter:player:stream') ||
            (candidateVideos[0]?.getAttribute('src')) ||
            null,
        videoCount: Math.max(
            candidateVideos.length,
            videoPlayerMarkers.length > 0 ? 1 : 0,
        ),
    };
}
"""


async def _block_resources(route):
    await route.abort()


async def scrape_threads(url: str) -> dict:
    async with _scrape_semaphore:
        b = await ensure_browser()
        context = await b.new_context(user_agent=USER_AGENT)

        video_urls: list[str] = []

        async def intercept_video(route):
            video_urls.append(route.request.url)
            await route.abort()

        await context.route(
            re.compile(r'\.mp4(\?|$)', re.IGNORECASE),
            intercept_video,
        )
        await context.route(
            re.compile(r'\.(png|jpg|jpeg|gif|webp|svg|woff2?|ttf|otf|css)(\?.*)?$', re.IGNORECASE),
            _block_resources,
        )

        page = await context.new_page()
        try:
            await page.goto(url, wait_until='domcontentloaded', timeout=GOTO_TIMEOUT_MS)

            # Wait for React to inject OG meta tags instead of a fixed networkidle timeout.
            try:
                await page.wait_for_selector(
                    'meta[property="og:title"][content]', timeout=3000,
                )
            except Exception:
                pass

            metadata: dict = await page.evaluate(_SCRAPE_JS)

            # Only wait for video if video elements were detected but no URL yet.
            if metadata.get('videoCount', 0) > 0 and not video_urls and not metadata.get('video'):
                await page.evaluate('window.scrollTo(0, document.body.scrollHeight / 2)')
                elapsed = 0.0
                while not video_urls and elapsed < VIDEO_POLL_TIMEOUT:
                    await asyncio.sleep(VIDEO_POLL_INTERVAL)
                    elapsed += VIDEO_POLL_INTERVAL

            # Prefer intercepted CDN URL (actual video file) over og:video meta tag.
            metadata['finalVideoUrl'] = (video_urls[0] if video_urls else None) or metadata.get('video') or None
            return metadata

        finally:
            await page.close()
            await context.close()


# ============================================================
# Discord event handlers
# ============================================================

@client.event
async def on_ready():
    print(f'[bot] Logged in as {client.user}')
    try:
        await ensure_browser()
        print('[bot] Browser ready')
    except Exception as e:
        print(f'[bot] Browser launch failed: {e}')


@client.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    match = THREADS_REGEX.search(message.content)
    if not match:
        return

    original_url = match.group(0)
    has_more_urls = THREADS_REGEX.search(message.content, match.end()) is not None

    target_url = re.sub(r'\?.*$', '', original_url)
    target_url = re.sub(r'(www\.)?threads\.(net|com)', 'www.threads.net', target_url)

    suppress_task = None
    me = message.guild.me if message.guild else None
    if me and message.channel.permissions_for(me).manage_messages:
        async def suppress():
            await asyncio.sleep(1.5)
            try:
                await message.suppress_embeds(True)
            except Exception:
                pass
        suppress_task = asyncio.create_task(suppress())

    reacted = False
    try:
        await message.add_reaction('⏳')
        reacted = True
    except Exception:
        pass

    try:
        print(f'[scrape] {target_url}')
        data = await scrape_threads(target_url)

        author = data.get('author') or 'unknown'
        has_video = bool(data.get('finalVideoUrl'))
        has_image = bool(data.get('image'))
        media = 'video' if has_video else ('image' if has_image else 'text')
        print(f'[scrape] done | author={author} | type={media}')

        embed = discord.Embed(color=0x000000, url=target_url)
        embed.set_footer(
            text='Threads',
            icon_url='https://upload.wikimedia.org/wikipedia/commons/thumb/c/c2/Threads_Logo.png/1200px-Threads_Logo.png',
        )
        embed.timestamp = discord.utils.utcnow()

        if data.get('author'):
            embed.set_author(name=data['author'], url=target_url)

        if data.get('description'):
            desc = data['description']
            if len(desc) > 500:
                desc = desc[:497] + '...'
            embed.description = desc

        if data.get('image'):
            if data.get('finalVideoUrl'):
                embed.set_thumbnail(url=data['image'])
            else:
                embed.set_image(url=data['image'])

        webhook = None
        thread_kwarg = {}
        if message.guild:
            try:
                if isinstance(message.channel, discord.Thread):
                    thread_kwarg['thread'] = message.channel
                    webhook_channel = message.channel.parent
                else:
                    webhook_channel = message.channel

                webhooks = await webhook_channel.webhooks()
                webhook = next(
                    (w for w in webhooks if w.user and w.user.id == client.user.id),
                    None,
                )
                if not webhook:
                    avatar_bytes = await client.user.display_avatar.read()
                    webhook = await webhook_channel.create_webhook(
                        name='Threads Preview',
                        avatar=avatar_bytes,
                    )
            except Exception as e:
                print(f'[bot] webhook error: {e}')

        final_content = message.content.replace(original_url, f'<{target_url}>').strip()

        files: list[discord.File] = []
        if data.get('finalVideoUrl'):
            try:
                video_headers = {
                    'User-Agent': USER_AGENT,
                    'Referer': 'https://www.threads.net/',
                }
                async with httpx.AsyncClient(follow_redirects=True, timeout=30, headers=video_headers) as http:
                    async with http.stream('GET', data['finalVideoUrl']) as resp:
                        content_length = int(resp.headers.get('content-length', 0))
                        if not resp.is_success or (content_length > 0 and content_length > VIDEO_DOWNLOAD_LIMIT):
                            print(f'[video] too large ({content_length // 1024} KB) | fallback=link')
                            final_content += f'\n[View video]({data["finalVideoUrl"]})'
                        else:
                            chunks = []
                            total = 0
                            async for chunk in resp.aiter_bytes(chunk_size=64 * 1024):
                                total += len(chunk)
                                if total > VIDEO_DOWNLOAD_LIMIT:
                                    break
                                chunks.append(chunk)
                            if total <= VIDEO_DOWNLOAD_LIMIT:
                                files.append(
                                    discord.File(io.BytesIO(b''.join(chunks)), filename='threads_video.mp4')
                                )
                                print(f'[video] attached ({total // 1024} KB)')
                            else:
                                print(f'[video] too large ({total // 1024} KB) | fallback=link')
                                final_content += f'\n[View video]({data["finalVideoUrl"]})'
            except Exception as e:
                print(f'[video] download failed: {e} | fallback=link')
                final_content += f'\n[View video]({data["finalVideoUrl"]})'

        send_kwargs = dict(
            content=final_content or None,
            embeds=[embed],
            files=files,
        )

        if webhook:
            if suppress_task:
                suppress_task.cancel()

            member = message.guild.get_member(message.author.id)
            display_name = member.display_name if member else message.author.name
            await webhook.send(
                **send_kwargs,
                **thread_kwarg,
                username=display_name,
                avatar_url=message.author.display_avatar.url,
            )
            print(f'[bot] sent via webhook | channel={message.channel}')
            if not has_more_urls:
                try:
                    await message.delete()
                except Exception as e:
                    print(f'[bot] delete failed: {e}')
        else:
            await message.reply(**send_kwargs, mention_author=False)
            print(f'[bot] sent via reply | channel={message.channel}')

    except Exception as err:
        print(f'[bot] scrape failed: {err}')
        try:
            await message.reply(content=target_url, mention_author=False)
        except Exception:
            pass
    finally:
        if reacted:
            try:
                await message.remove_reaction('⏳', client.user)
            except Exception:
                pass


# ============================================================
# Entry point
# ============================================================

async def main():
    token = os.environ.get('DISCORD_TOKEN')
    if not token:
        raise SystemExit(
            'DISCORD_TOKEN environment variable is required. '
            'Copy .env.example to .env and fill it in.'
        )
    try:
        async with client:
            await client.start(token)
    finally:
        if _browser:
            await _browser.close()
        if _playwright:
            await _playwright.stop()


if __name__ == '__main__':
    asyncio.run(main())
